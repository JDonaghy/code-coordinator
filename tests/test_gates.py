"""Tests for coord.gates (#1657) — `coord gates <repo> <issue>`'s read-only
core: the raw board-column dump plus the live review/test/merge gate
decision, including #1479 staleness.
"""

from __future__ import annotations

import json

import pytest

from coord import merge_queue as mq
from coord.config import Config, PipelineConfig, ReviewsConfig
from coord.gates import (
    HUMAN_REQUIRED_BLOCKED,
    REVIEW_REQUIRED,
    SKIPPED_BLOCKED,
    SMOKE_REQUIRED,
    build_gate_report,
    format_gate_report,
    report_to_dict,
)
from coord.models import Assignment, Board, Machine, Repo


@pytest.fixture
def config() -> Config:
    return Config(
        repos=[Repo(name="api", github="acme/api", default_branch="main")],
        machines=[Machine(name="precision", host="precision.tailnet", repos=["api"])],
    )


def _work(
    *,
    aid: str = "w1",
    issue: int = 42,
    branch: str | None = "issue-42-foo",
    status: str = "done",
    test_state: str | None = None,
    test_reason: str | None = None,
    test_head_sha: str | None = None,
    test_base_sha: str | None = None,
    test_patch_id: str | None = None,
    test_toolchain: str | None = None,
    test_confirmation: str | None = None,
    review_state: str | None = None,
    review_verdict: str | None = None,
    required_gates: list[str] | None = None,
    dispatched_at: float | None = 1.0,
    mode: str | None = None,
) -> Assignment:
    return Assignment(
        machine_name="precision",
        repo_name="api",
        issue_number=issue,
        issue_title="t",
        assignment_id=aid,
        type="work",
        status=status,
        branch=branch,
        test_state=test_state,
        test_reason=test_reason,
        test_head_sha=test_head_sha,
        test_base_sha=test_base_sha,
        test_patch_id=test_patch_id,
        test_toolchain=test_toolchain,
        test_confirmation=test_confirmation,
        review_state=review_state,
        review_verdict=review_verdict,
        required_gates=required_gates or [],
        dispatched_at=dispatched_at,
        mode=mode,
    )


def _review(
    of_aid: str,
    *,
    aid: str = "r1",
    issue: int = 42,
    verdict: str | None = "approve",
    review_head_sha: str | None = None,
    review_patch_id: str | None = None,
    dispatched_at: float | None = 2.0,
) -> Assignment:
    return Assignment(
        machine_name="dellserver",
        repo_name="api",
        issue_number=issue,
        issue_title="t",
        assignment_id=aid,
        type="review",
        status="done",
        review_of_assignment_id=of_aid,
        review_verdict=verdict,
        review_head_sha=review_head_sha,
        review_patch_id=review_patch_id,
        dispatched_at=dispatched_at,
    )


def _slice_test_author(
    *,
    aid: str = "ta1",
    tracking_issue: int = 1537,
    for_issue: int = 1544,
    status: str = "done",
    branch: str | None = "issue-1537-oracle-loop",
    dispatched_at: float | None = 1.0,
) -> Assignment:
    """A `test-author` row booked to the milestone's tracking issue but
    attributed (#1553's `for_issue_number`) to the child issue it's really
    for — the shape `coord acceptance author` dispatches."""
    return Assignment(
        machine_name="precision",
        repo_name="api",
        issue_number=tracking_issue,
        issue_title="[test-author] slice",
        assignment_id=aid,
        type="test-author",
        status=status,
        branch=branch,
        for_issue_number=for_issue,
        dispatched_at=dispatched_at,
    )


class FakeGh:
    """Stub gh_ops — returns fixed SHAs/patch-ids, records calls made."""

    def __init__(
        self, *, branch_sha="branchsha", base_sha="basesha", patch_id="patchid",
        compare_files: list[str] | None = None,
        merge_base: str | None = None, base_ahead: int = 0,
    ):
        self.branch_sha = branch_sha
        self.base_sha = base_sha
        self.patch_id = patch_id
        self.compare_files = compare_files
        self.merge_base = merge_base
        self.base_ahead = base_ahead
        self.sha_calls: list[tuple[str, str]] = []
        self.patch_calls: list[tuple[str, str, str]] = []
        self.compare_calls: list[tuple[str, str, str]] = []
        self.divergence_calls: list[tuple[str, str, str]] = []

    def get_branch_sha(self, repo: str, branch: str) -> str | None:
        self.sha_calls.append((repo, branch))
        return self.branch_sha if branch != "main" else self.base_sha

    def get_branch_patch_id(self, repo: str, base: str, branch: str) -> str | None:
        self.patch_calls.append((repo, base, branch))
        return self.patch_id

    def get_compare_files(self, repo: str, base: str, head: str) -> list[str] | None:
        self.compare_calls.append((repo, base, head))
        return self.compare_files

    def get_base_divergence(
        self, repo: str, head: str, base: str,
    ) -> tuple[str, int] | None:
        """#3899's merge-base probe. ``merge_base=None`` (the default, and so
        every pre-#3899 test in this file) answers "couldn't ask", which the
        base-moved note treats as silence — the same opt-in convention the
        other optional ``gh_ops`` reads use."""
        self.divergence_calls.append((repo, head, base))
        if self.merge_base is None:
            return None
        return self.merge_base, self.base_ahead

    def get_compare_diff(self, repo: str, base: str, head: str) -> str | None:
        """Synthesize unified-diff text for ``self.compare_files``, one block
        per path whose content line embeds *head* — so two calls with
        different *head* values (e.g. the review's recorded SHA vs. the
        branch's current SHA) produce diff blocks that differ for exactly
        those paths, matching what `_review_delta_is_ancillary_only`
        (#3707) expects from a real `gh api compare` diff."""
        self.compare_calls.append((repo, base, head))
        if self.compare_files is None:
            return None
        return "".join(
            f"diff --git a/{path} b/{path}\n-old\n+{head}\n" for path in self.compare_files
        )


# ── raw column dump ─────────────────────────────────────────────────────────

class TestRows:
    def test_no_assignments_found(self, config: Config) -> None:
        board = Board(active=[], completed=[])
        report = build_gate_report(board, config, "api", 42)
        assert report.rows == []
        assert report.decisions == []
        assert any("no assignments found" in n for n in report.notes)

    def test_row_dump_matches_assignment_columns(self, config: Config) -> None:
        work = _work(
            test_state="passed", test_reason="headless smoke",
            test_toolchain="rustc 1.95.0",
            review_state="done", review_verdict="approve",
        )
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)
        assert len(report.rows) == 1
        row = report.rows[0]
        assert row.assignment_id == "w1"
        assert row.type == "work"
        assert row.status == "done"
        assert row.branch == "issue-42-foo"
        assert row.test_state == "passed"
        assert row.test_reason == "headless smoke"
        assert row.test_toolchain == "rustc 1.95.0"
        assert row.review_state == "done"
        assert row.review_verdict == "approve"
        assert row.review_of_assignment_id is None

    def test_row_dump_toolchain_defaults_to_none_for_a_historical_verdict(
        self, config: Config
    ) -> None:
        """#1629: a verdict recorded before this field existed must render as
        unknown (None), not break the report."""
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)
        assert report.rows[0].test_toolchain is None

    def test_row_dump_surfaces_workflow_mode(self, config: Config) -> None:
        """#3686 (remainder of #3681): an opted-in (`coord:workflow`) Work
        leg's row reports `mode="workflow"`, both in the dataclass and in
        the JSON `coord gates --json` shape — not just stored, but actually
        readable off the board."""
        work = _work(mode="workflow")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)
        assert report.rows[0].mode == "workflow"
        assert report_to_dict(report)["rows"][0]["mode"] == "workflow"
        assert "mode=workflow" in format_gate_report(report)

    def test_row_dump_normal_leg_reports_single_mode(self, config: Config) -> None:
        """A normal (non-opted-in) Work leg's row reports `mode="single"` —
        the #3681 default — in both the dataclass and the JSON shape."""
        work = _work(mode="single")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)
        assert report.rows[0].mode == "single"
        assert report_to_dict(report)["rows"][0]["mode"] == "single"
        assert "mode=single" in format_gate_report(report)

    def test_row_dump_pre_3681_row_normalizes_to_single(self, config: Config) -> None:
        """A row predating the `mode` column (Assignment.mode is None) must
        still read as "single" off the gate report — never left as the raw
        None, which would be a third place this normalization could drift
        from coord.state.load_assignment_mode's documented default."""
        work = _work(mode=None)
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)
        assert report.rows[0].mode == "single"

    def test_rows_scoped_to_repo_and_issue(self, config: Config) -> None:
        matching = _work(aid="w1", issue=42)
        other_issue = _work(aid="w2", issue=99)
        other_repo = Assignment(
            machine_name="m", repo_name="shared", issue_number=42,
            issue_title="t", assignment_id="w3", type="work",
        )
        board = Board(active=[], completed=[matching, other_issue, other_repo])
        report = build_gate_report(board, config, "api", 42)
        assert [r.assignment_id for r in report.rows] == ["w1"]

    def test_rows_sorted_chronologically(self, config: Config) -> None:
        first = _work(aid="w1", dispatched_at=5.0)
        second = _work(aid="fix-w1", dispatched_at=1.0)
        board = Board(active=[], completed=[first, second])
        report = build_gate_report(board, config, "api", 42)
        assert [r.assignment_id for r in report.rows] == ["fix-w1", "w1"]

    def test_repo_not_in_config_still_dumps_rows(self) -> None:
        # A board row whose repo_name is real, but coordinator.yml doesn't
        # (yet, or anymore) carry that repo — the raw columns must still be
        # readable even though the live gate decision can't be computed.
        bare_config = Config(repos=[], machines=[])
        work = _work()
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, bare_config, "api", 42)
        assert len(report.rows) == 1
        assert report.decisions == []
        assert any("not in coordinator.yml" in n for n in report.notes)

    def test_no_work_like_assignment_leaves_decision_empty(self, config: Config) -> None:
        review = _review("ghost")
        board = Board(active=[], completed=[review])
        report = build_gate_report(board, config, "api", 42)
        assert len(report.rows) == 1
        assert report.decisions == []
        assert any("no work-like assignment" in n for n in report.notes)

    def test_size_triage_only_assignment_reports_no_review_stage(
        self, config: Config
    ) -> None:
        """#3975: a size-triage leg is dispatched with `type="review"` only
        to reuse `coord.agent`'s read-only deny-list for that type — it is
        not a code review. An issue with no work dispatched yet and only a
        size-triage leg on the board must not have `coord gates` present
        that leg as the issue's review stage: no "review" `GateDecision`
        (already true — `review` isn't in `WORK_LIKE_TYPES`, so the
        work-like gate above bails first) AND the raw row itself must not
        render `[review]`, which is what actually misled quadraui#2304."""
        triage = Assignment(
            machine_name="precision",
            repo_name="api",
            issue_number=42,
            issue_title="[size-triage] t",
            assignment_id="triage-1",
            type="review",
            status="running",
            review_target="size-triage-42",
            branch="main",
        )
        board = Board(active=[triage], completed=[])
        report = build_gate_report(board, config, "api", 42)
        assert len(report.rows) == 1
        assert report.rows[0].type == "size-triage"
        assert report.decisions == []
        assert not any(d.gate == "review" for d in report.decisions)
        assert any("no work-like assignment" in n for n in report.notes)
        assert "[review]" not in format_gate_report(report)
        assert "[size-triage]" in format_gate_report(report)

    def test_winner_with_no_branch_leaves_decision_empty(self, config: Config) -> None:
        work = _work(branch=None)
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)
        assert report.decisions == []
        assert any("no branch" in n for n in report.notes)

    def test_winner_picks_most_recently_dispatched_work_row(self, config: Config) -> None:
        # A bounce/fix chain: two work-like rows on the same issue — the gate
        # decision must track the most recent one's branch, not the first.
        original = _work(aid="w1", branch="issue-42-orig", dispatched_at=1.0)
        fix = _work(aid="fix-w1", branch="issue-42-fix", dispatched_at=2.0)
        board = Board(active=[], completed=[original, fix])
        report = build_gate_report(board, config, "api", 42)
        assert report.branch == "issue-42-fix"


# ── #1730: oracle-loop slice attribution (for_issue_number) ─────────────────

class TestSliceAttribution:
    """#1553 taught the TUI to resolve `for_issue_number` when attributing an
    oracle-loop slice's work to its child issue; `coord gates` never got the
    same fix, so it reported "no assignments found" for a child issue with a
    finished, reviewed, PR-open slice in flight (#1730)."""

    def test_finds_slice_by_the_child_issue_it_is_for(self, config: Config) -> None:
        ta = _slice_test_author(tracking_issue=1537, for_issue=1544)
        board = Board(active=[], completed=[ta])

        report = build_gate_report(board, config, "api", 1544)

        assert [r.assignment_id for r in report.rows] == ["ta1"]
        assert report.notes == []  # no "no assignments found"

    def test_still_finds_it_when_queried_by_the_tracking_issue(self, config: Config) -> None:
        # Do not "fix" this by moving the row to the child — the tracking
        # issue must keep finding its own rows too.
        ta = _slice_test_author(tracking_issue=1537, for_issue=1544)
        board = Board(active=[], completed=[ta])

        report = build_gate_report(board, config, "api", 1537)

        assert [r.assignment_id for r in report.rows] == ["ta1"]

    def test_does_not_leak_into_an_unrelated_child(self, config: Config) -> None:
        ta = _slice_test_author(tracking_issue=1537, for_issue=1544)
        board = Board(active=[], completed=[ta])

        report = build_gate_report(board, config, "api", 1999)

        assert report.rows == []
        assert any("no assignments found" in n for n in report.notes)

    def test_ordinary_assignment_with_no_for_issue_number_is_unchanged(
        self, config: Config
    ) -> None:
        work = _work(aid="w1", issue=42)
        board = Board(active=[], completed=[work])

        report = build_gate_report(board, config, "api", 42)

        assert [r.assignment_id for r in report.rows] == ["w1"]
        row = report.rows[0]
        assert row.issue_number == 42
        assert row.for_issue_number is None

    def test_row_carries_both_the_booked_and_for_issue_numbers(self, config: Config) -> None:
        ta = _slice_test_author(tracking_issue=1537, for_issue=1544)
        board = Board(active=[], completed=[ta])

        report = build_gate_report(board, config, "api", 1544)

        row = report.rows[0]
        assert row.issue_number == 1537
        assert row.for_issue_number == 1544

    def test_format_makes_the_two_numbers_legible(self, config: Config) -> None:
        ta = _slice_test_author(tracking_issue=1537, for_issue=1544)
        board = Board(active=[], completed=[ta])
        report = build_gate_report(board, config, "api", 1544)

        text = format_gate_report(report)

        assert "booked_to=#1537" in text
        assert "for=#1544" in text

    def test_format_omits_attribution_suffix_for_ordinary_rows(self, config: Config) -> None:
        work = _work(aid="w1", issue=42)
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)

        assert "booked_to=" not in format_gate_report(report)


# ── gate decision ────────────────────────────────────────────────────────────

class TestDecision:
    def test_review_and_test_pass_merge_ready(self, config: Config) -> None:
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is True
        assert by_gate["test"].ok is True
        assert by_gate["merge"].ok is True
        assert by_gate["merge"].reason is None
        assert any("CI checks" in n for n in report.notes)

    def test_review_not_approved_blocks_merge(self, config: Config) -> None:
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])  # no review at all
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].required is True
        assert by_gate["review"].ok is False
        assert by_gate["merge"].ok is False
        assert by_gate["merge"].reason == REVIEW_REQUIRED

    def test_smoke_missing_blocks_merge(self, config: Config) -> None:
        work = _work(test_state=None)  # never tested
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["test"].required is True
        assert by_gate["test"].ok is False
        assert by_gate["test"].anchor is None  # MISSING, not STALE
        assert by_gate["merge"].reason == SMOKE_REQUIRED

    def test_smoke_failed_blocks_merge_with_the_recorded_reason(
        self, config: Config,
    ) -> None:
        """#4406: a work row carrying ``test_state="failed"`` — a real,
        persisted verdict, e.g. from ``coord test <aid> --fail --reason
        "..."`` — must block the Test gate with THAT reason, never with the
        "no verdict recorded" wording reserved for a row that was never
        tested at all. Before the fix, the aggregator's smoke-verdict loop
        only recognised ``"passed"``/``"skipped"`` as terminal and silently
        skipped a ``"failed"`` row straight to the SMOKE_MISSING fallback."""
        work = _work(
            test_state="failed",
            test_reason="environmental: 3600s wall-clock timeout under heavy "
            "host load, not a code defect",
        )
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["test"].required is True
        assert by_gate["test"].ok is False
        assert by_gate["test"].reason is not None
        assert "no verdict recorded" not in by_gate["test"].reason
        assert "environmental: 3600s wall-clock timeout" in by_gate["test"].reason
        assert by_gate["merge"].reason == SMOKE_REQUIRED

    def test_running_row_with_finished_test_leg_says_not_yet_recorded(
        self, config: Config,
    ) -> None:
        """#4385: a Test leg that has finished on its agent but not yet been
        reaped leaves the work row at ``running`` and the gate at MISSING.
        The report must say the verdict is still on its way to the work row,
        and that the leg's own empty columns are not where it lands, rather
        than leave "no verdict recorded" beside a leg row reading
        ``test_state=None`` (the shape that read as a lost write)."""
        import time

        now = time.time()
        work = _work(test_state="running", dispatched_at=now - 60)
        review = _review("w1", verdict="approve", dispatched_at=now - 50)
        leg = Assignment(
            machine_name="precision",
            repo_name="api",
            issue_number=42,
            issue_title="[smoke] t",
            assignment_id="leg1",
            type="smoke",
            status="done",
            branch="issue-42-foo",
            review_of_assignment_id="w1",
            dispatched_at=now - 30,
        )
        board = Board(active=[], completed=[work, review, leg])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["test"].ok is False
        assert by_gate["merge"].reason == SMOKE_REQUIRED
        notes = [n for n in report.notes if "not recorded YET" in n]
        assert len(notes) == 1
        assert "leg1 (status=done)" in notes[0]
        assert "onto w1" in notes[0]
        assert "`coord test <leg> --passed` does not clear this gate" in notes[0]

        text = format_gate_report(report)
        assert "[smoke] leg1" in text
        assert "(Test leg — the gate reads w1)" in text
        assert "not recorded YET" in text

    def test_never_tested_row_gets_no_in_flight_note(self, config: Config) -> None:
        """#4385: the in-flight note is only for a row at ``running`` with a
        Test leg on it — a genuinely missing verdict keeps the plain
        refusal."""
        work = _work(test_state=None)
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        assert not [n for n in report.notes if "not recorded YET" in n]
        assert "(Test leg" not in format_gate_report(report)

    def test_base_move_alone_does_not_stale_1479(self, config: Config) -> None:
        """#3443: the verdict was recorded against an old base SHA and the
        base has since moved, but the branch's own head/patch-id are
        CONFIRMED unchanged — no rebase happened, so the base move alone
        must not stale a `passed` verdict (see
        ``test_stale_base_names_1479_and_shas_when_branch_also_moved``
        below for the case where the branch DID move). Superseded
        ``test_stale_base_names_1479_and_shas``, which asserted the
        opposite (the #3443 bug itself) before this fix."""
        work = _work(
            test_state="passed", test_reason="headless smoke",
            test_head_sha="branchsha", test_base_sha="oldbase",
        )
        review = _review("w1", verdict="approve", review_head_sha="branchsha")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(branch_sha="branchsha", base_sha="newbase", patch_id="samepatch")
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        by_gate = {d.gate: d for d in report.decisions}
        test_decision = by_gate["test"]
        assert test_decision.ok is True
        assert by_gate["merge"].reason != SMOKE_REQUIRED
        # gh_ops was actually consulted for both the branch and the base —
        # the #3443 spare is a POSITIVE confirmation, not a skipped check.
        assert ("acme/api", "issue-42-foo") in gh.sha_calls
        assert ("acme/api", "main") in gh.sha_calls

    def test_stale_base_names_1479_and_shas_when_branch_also_moved(
        self, config: Config,
    ) -> None:
        # #1479: the verdict was recorded against an old base SHA; the base
        # has since moved, AND the branch itself was rebased (its head moved
        # too) — #3443 spares a base move alone, so this needs both to still
        # exercise the stale-verdict report.
        work = _work(
            test_state="passed", test_reason="headless smoke",
            test_head_sha="branchsha-old", test_base_sha="oldbase",
        )
        # review_head_sha matches the CURRENT (post-rebase) branch head, so
        # the review gate stays fresh and only the test/smoke gate is under
        # test here.
        review = _review("w1", verdict="approve", review_head_sha="branchsha-new")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(
            branch_sha="branchsha-new", base_sha="newbase", patch_id="samepatch",
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        by_gate = {d.gate: d for d in report.decisions}
        test_decision = by_gate["test"]
        assert test_decision.ok is False
        assert test_decision.anchor == "base"
        assert test_decision.recorded_sha == "oldbase"
        assert test_decision.current_sha == "newbase"
        assert "#1479" not in (test_decision.reason or "")  # reason is merge_queue's own wording
        assert by_gate["merge"].reason == SMOKE_REQUIRED
        # gh_ops was actually consulted for both the branch and the base.
        assert ("acme/api", "issue-42-foo") in gh.sha_calls
        assert ("acme/api", "main") in gh.sha_calls

    def test_base_moved_note_names_both_shas_and_the_distance(
        self, config: Config,
    ) -> None:
        """#3899: the verdict was recorded against base `A` and `main` is now
        at `B` — the Test decision carries a base-moved note naming both,
        plus how far the base moved past the branch point."""
        work = _work(
            test_state="passed", test_reason="headless smoke",
            test_head_sha="branchsha", test_base_sha="a1a1a1a1a1a1",
        )
        review = _review("w1", verdict="approve", review_head_sha="branchsha")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(
            branch_sha="branchsha", base_sha="b2b2b2b2b2b2", patch_id="samepatch",
            merge_base="a1a1a1a1a1a1", base_ahead=3,
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        test_decision = {d.gate: d for d in report.decisions}["test"]
        # The note is informational — it does not flip the gate.
        assert test_decision.required is True
        assert test_decision.ok is True
        note = test_decision.base_moved_note
        assert note is not None
        assert "a1a1a1a" in note   # the base the Test stage built against
        assert "b2b2b2b" in note   # where `main` is now
        assert "3 commits" in note
        # Anchored on the RECORDED test-time branch tip, not the live head.
        assert ("acme/api", "branchsha", "main") in gh.divergence_calls
        # Flows through the machine-readable surface too.
        assert report_to_dict(report)["decisions"][1]["base_moved_note"] == note

    def test_single_commit_base_move_reads_singular(self, config: Config) -> None:
        work = _work(
            test_state="passed", test_head_sha="branchsha",
            test_base_sha="a1a1a1a1a1a1",
        )
        review = _review("w1", verdict="approve", review_head_sha="branchsha")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(
            branch_sha="branchsha", base_sha="b2b2b2b2b2b2", patch_id="samepatch",
            merge_base="a1a1a1a1a1a1", base_ahead=1,
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        note = {d.gate: d for d in report.decisions}["test"].base_moved_note
        assert note is not None
        assert "1 commit " in note

    def test_no_note_when_the_base_has_not_moved(self, config: Config) -> None:
        """#3899: the branch point IS the base's current tip — the Test stage
        and GitHub CI build the same tree, so there is nothing to say."""
        work = _work(
            test_state="passed", test_head_sha="branchsha",
            test_base_sha="b2b2b2b2b2b2",
        )
        review = _review("w1", verdict="approve", review_head_sha="branchsha")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(
            branch_sha="branchsha", base_sha="b2b2b2b2b2b2", patch_id="samepatch",
            merge_base="b2b2b2b2b2b2", base_ahead=0,
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        test_decision = {d.gate: d for d in report.decisions}["test"]
        assert test_decision.ok is True
        assert test_decision.base_moved_note is None

    def test_no_note_when_the_divergence_read_cannot_answer(
        self, config: Config,
    ) -> None:
        """A probe that came back empty is "couldn't ask", never "the base is
        where the test left it" — so no note, same fail-open posture as every
        other optional ``gh_ops`` read in this module."""
        work = _work(
            test_state="passed", test_head_sha="branchsha",
            test_base_sha="a1a1a1a1a1a1",
        )
        review = _review("w1", verdict="approve", review_head_sha="branchsha")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(
            branch_sha="branchsha", base_sha="b2b2b2b2b2b2", patch_id="samepatch",
            merge_base=None,
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        assert {d.gate: d for d in report.decisions}["test"].base_moved_note is None

    def test_no_note_without_a_recorded_test_time_branch_anchor(
        self, config: Config,
    ) -> None:
        """No ``test_head_sha`` means there is no record of WHICH tree was
        tested, so the merge-base of "the tested tree" is unanswerable — the
        divergence probe is never even spent."""
        work = _work(test_state="passed", test_head_sha=None, test_base_sha=None)
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(merge_base="a1a1a1a1a1a1", base_ahead=5)
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        test_decision = {d.gate: d for d in report.decisions}["test"]
        assert test_decision.ok is True
        assert test_decision.base_moved_note is None
        assert gh.divergence_calls == []

    def test_base_moved_note_renders_under_the_passing_test_line(
        self, config: Config,
    ) -> None:
        work = _work(
            test_state="passed", test_head_sha="branchsha",
            test_base_sha="a1a1a1a1a1a1",
        )
        review = _review("w1", verdict="approve", review_head_sha="branchsha")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(
            branch_sha="branchsha", base_sha="b2b2b2b2b2b2", patch_id="samepatch",
            merge_base="a1a1a1a1a1a1", base_ahead=2,
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)
        out = format_gate_report(report)

        lines = out.splitlines()
        passed_idx = next(i for i, ln in enumerate(lines) if "test   : passed" in ln)
        assert "BASE MOVED" in lines[passed_idx + 1]
        assert "b2b2b2b" in lines[passed_idx + 1]

    def test_no_note_when_the_test_gate_is_already_blocked(
        self, config: Config,
    ) -> None:
        """A refusing Test gate already says what it is refusing on (#1479's
        STALE line is frequently this very base move, seen through a gate
        that DOES act on it). The note exists for the silent case."""
        work = _work(test_state=None)  # never tested
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(merge_base="a1a1a1a1a1a1", base_ahead=4)
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        test_decision = {d.gate: d for d in report.decisions}["test"]
        assert test_decision.ok is False
        assert test_decision.base_moved_note is None

    def test_stale_branch_content_change(self, config: Config) -> None:
        # Branch content changed (patch-id differs) since the test ran —
        # anchor="branch", not "base".
        work = _work(
            test_state="passed",
            test_head_sha="oldbranchsha", test_base_sha="basesha",
            test_patch_id="oldpatch",
        )
        review = _review("w1", verdict="approve", review_head_sha="newbranchsha",
                          review_patch_id="newpatch")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(branch_sha="newbranchsha", base_sha="basesha", patch_id="newpatch")
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        by_gate = {d.gate: d for d in report.decisions}
        test_decision = by_gate["test"]
        assert test_decision.ok is False
        assert test_decision.anchor == "branch"
        assert test_decision.recorded_sha == "oldbranchsha"
        assert test_decision.current_sha == "newbranchsha"

    def test_gates_disabled_merge_ready_with_no_evidence(self, config: Config) -> None:
        config.reviews = ReviewsConfig(enabled=False)
        config.pipeline = PipelineConfig(default_gates=["merge"])
        work = _work(test_state=None)  # never tested — but gate is off
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].required is False
        assert by_gate["test"].required is False
        assert by_gate["merge"].ok is True

    def test_review_verdict_unparseable_reported_distinctly(self, config: Config) -> None:
        """#1956: a review row that finished (status='done') with NO
        parseable verdict must be reported distinctly from a review that
        simply hasn't run yet (test_review_not_approved_blocks_merge above)
        — needs operator recovery, not another dispatched review."""
        work = _work(test_state="passed")
        review = _review("w1", verdict=None)  # status="done" per `_review`'s default
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is False
        assert by_gate["review"].verdict_unparseable is True
        assert "r1" in by_gate["review"].reason
        assert "coord report-result" in by_gate["review"].reason
        assert "--verdict-source recovered" in by_gate["review"].reason
        assert by_gate["merge"].ok is False
        assert by_gate["merge"].reason == REVIEW_REQUIRED

    def test_review_not_approved_without_verdict_row_is_not_unparseable(
        self, config: Config,
    ) -> None:
        """The ordinary 'no review dispatched at all' case (no review row on
        the board) must NOT be misreported as verdict_unparseable — that flag
        is specifically for a review row that FINISHED with a NULL verdict."""
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])  # no review row at all
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is False
        assert by_gate["review"].verdict_unparseable is False
        assert by_gate["review"].reason == "review required but not approved"

    def test_review_request_changes_is_not_unparseable(self, config: Config) -> None:
        """A review that genuinely requested changes (a real, present verdict)
        must not be misreported as the #1956 defect either."""
        work = _work(test_state="passed")
        review = _review("w1", verdict="request-changes")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is False
        assert by_gate["review"].verdict_unparseable is False

    def test_gh_ops_none_skips_live_lookups_fail_open(self, config: Config) -> None:
        # #1479-review: without gh_ops, `evaluate_smoke_verdict`'s staleness
        # comparison has no live SHAs to compare against, so the recorded
        # test verdict is trusted as-is (the pre-#1479 fail-open convention,
        # unchanged by #2085 — smoke staleness is a separate question from
        # review staleness and this test still pins its behaviour).
        work = _work(
            test_state="passed",
            test_head_sha="branchsha", test_base_sha="oldbase",
        )
        review = _review("w1", verdict="approve", review_head_sha="branchsha")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=None)

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["test"].ok is True
        # #2085: `has_approved_review` no longer fails OPEN when it cannot
        # confirm the branch's current head — and without `gh_ops`, this
        # `entry.branch_head_sha` is never populated (see the "populate the
        # freshness anchors LIVE" block above, guarded on `gh_ops is not
        # None`) even though the review DOES carry a `review_head_sha`. A
        # `coord gates` run with no live GitHub access can no longer report
        # "merge READY" for something `coord merge --dry-run` (which always
        # has `gh_ops`) would refuse — the exact board-vs-gate disagreement
        # #2085 traces to this same fail-open shape at other call sites.
        assert by_gate["merge"].ok is False
        assert by_gate["merge"].reason == "review_required"
        # #2704: the review gate's OWN reason must not fabricate "not
        # approved" for a branch head this report could never confirm —
        # exactly the `coord gates`/`coord drive-queue diagnose` surface the
        # issue's incident report quotes verbatim.
        assert by_gate["review"].reason == mq.UNKNOWN_BRANCH_HEAD_REASON
        assert report.target_branch == "main"  # falls back, no milestone lookup

    def test_unknown_head_reason_not_fabricated_as_not_approved(self, config: Config) -> None:
        """#2704 regression, dedicated: `build_gate_report` must consult
        `ApprovalScan.unknown_head` (via `scan_approved_reviews`) instead of
        collapsing every `has_approved_review() is False` into the generic
        "review required but not approved" — the literal repro from the
        issue body (`coord drive-queue diagnose` printing that reason for
        every board row whose branch head could not be read)."""
        work = _work(test_state="passed")
        # Review DID capture a head SHA to compare, but this report has no
        # gh_ops — entry.branch_head_sha is never populated, so the scan
        # cannot confirm OR refute freshness: unknown, not refused.
        review = _review("w1", verdict="approve", review_head_sha="branchsha")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=None)

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is False
        assert by_gate["review"].reason == mq.UNKNOWN_BRANCH_HEAD_REASON
        assert by_gate["review"].reason != "review required but not approved"
        assert by_gate["review"].verdict_unparseable is False

    def test_ancillary_only_rebase_delta_reports_merge_ready(self) -> None:
        """#3707: `build_gate_report` threads the repo's configured
        `ancillary_files` through to `scan_approved_reviews` — a rebase
        whose live compare shows only an ancillary-file delta reports
        the review (and merge) gate READY despite the patch-id mismatch,
        exactly like `coord merge` would."""
        repo_cfg = Repo(
            name="api", github="acme/api", default_branch="main",
            ancillary_files=["CHANGELOG.md", "README.md"],
        )
        config = Config(
            repos=[repo_cfg],
            machines=[Machine(name="precision", host="precision.tailnet", repos=["api"])],
        )
        work = _work(test_state="passed")
        review = _review(
            "w1", verdict="approve",
            review_head_sha="oldsha", review_patch_id="patchid-old",
        )
        board = Board(active=[], completed=[work, review])
        gh_ops = FakeGh(
            branch_sha="newsha", patch_id="patchid-new",
            compare_files=["CHANGELOG.md"],
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh_ops)

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is True
        assert by_gate["merge"].ok is True

    def test_mixed_rebase_delta_still_blocks_merge(self) -> None:
        """A rebase delta that touches even one non-ancillary file is not
        exempt — the review gate stays BLOCKED, same as before #3707."""
        repo_cfg = Repo(
            name="api", github="acme/api", default_branch="main",
            ancillary_files=["CHANGELOG.md"],
        )
        config = Config(
            repos=[repo_cfg],
            machines=[Machine(name="precision", host="precision.tailnet", repos=["api"])],
        )
        work = _work(test_state="passed")
        review = _review(
            "w1", verdict="approve",
            review_head_sha="oldsha", review_patch_id="patchid-old",
        )
        board = Board(active=[], completed=[work, review])
        gh_ops = FakeGh(
            branch_sha="newsha", patch_id="patchid-new",
            compare_files=["CHANGELOG.md", "src/main.py"],
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh_ops)

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is False
        assert by_gate["merge"].ok is False


# ── UAT gate, registry-walked (#3273, S-5 of #3261) ─────────────────────────
#
# Before this slice `coord gates` never asked about UAT at all — it could
# print "merge READY" for an entry `coord merge` would refuse outright on
# `uat_required`, and a repo that opted out of UAT (no uat_preview/
# uat_live_preview, or an exempt issue) got no line and no reason at all.
# These pin the fix: the gate is walked from `coord.pipeline.GATE_REGISTRY`,
# so it always appears, with an explicit reason on every "won't run" branch.

class TestUatGateDecision:
    def test_uat_not_in_default_gates_is_reported_not_required_with_reason(
        self, config: Config,
    ) -> None:
        # This fixture's `config.pipeline.default_gates` (the PipelineConfig
        # default) has no "uat" at all — the overwhelming common case today.
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert "uat" in by_gate  # never silently omitted
        assert by_gate["uat"].required is False
        assert by_gate["uat"].ok is True
        assert "effective gate list" in (by_gate["uat"].reason or "")

    def test_uat_in_gates_but_repo_not_opted_in_reports_specific_reason(
        self, config: Config,
    ) -> None:
        config.pipeline = PipelineConfig(default_gates=["test", "review", "uat", "merge"])
        # `config`'s "api" repo has neither uat_preview nor uat_live_preview.
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["uat"].required is False
        assert "uat_preview" in by_gate["uat"].reason
        assert "uat_live_preview" in by_gate["uat"].reason
        # Not being required, UAT must not be what a green merge is hiding.
        assert by_gate["merge"].ok is True

    def test_uat_exempt_issue_reports_exempt_reason(self, config: Config) -> None:
        from coord.uat_checks import UatCheckConfig

        config.repos = [
            Repo(
                name="api", github="acme/api", default_branch="main",
                uat_preview="https://preview.example/{branch}",
                uat_checks=UatCheckConfig(exempt_issues=frozenset({42})),
            ),
        ]
        config.pipeline = PipelineConfig(default_gates=["test", "review", "uat", "merge"])
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["uat"].required is False
        assert "exempt" in by_gate["uat"].reason
        assert by_gate["merge"].ok is True

    def test_uat_required_and_missing_blocks_merge_with_uat_required(
        self, config: Config,
    ) -> None:
        config.repos = [
            Repo(
                name="api", github="acme/api", default_branch="main",
                uat_preview="https://preview.example/{branch}",
            ),
        ]
        config.pipeline = PipelineConfig(default_gates=["test", "review", "uat", "merge"])
        work = _work(test_state="passed")  # no uat_state recorded at all
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["uat"].required is True
        assert by_gate["uat"].ok is False
        assert "uat verdict" in by_gate["uat"].reason
        # The whole point of #3273: a gate this module never used to ask
        # about now actually blocks the merge decision, by name.
        assert by_gate["merge"].ok is False
        assert by_gate["merge"].reason == "uat_required"

    def test_uat_passed_merge_ready(self, config: Config) -> None:
        config.repos = [
            Repo(
                name="api", github="acme/api", default_branch="main",
                uat_preview="https://preview.example/{branch}",
            ),
        ]
        config.pipeline = PipelineConfig(default_gates=["test", "review", "uat", "merge"])
        work = _work(test_state="passed")
        work.uat_state = "passed"
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["uat"].required is True
        assert by_gate["uat"].ok is True
        assert by_gate["merge"].ok is True

    def test_format_gate_report_renders_uat_blocked_line(self, config: Config) -> None:
        config.repos = [
            Repo(
                name="api", github="acme/api", default_branch="main",
                uat_preview="https://preview.example/{branch}",
            ),
        ]
        config.pipeline = PipelineConfig(default_gates=["test", "review", "uat", "merge"])
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        text = format_gate_report(report)
        assert "uat" in text
        assert "BLOCKED" in text
        assert "merge  : BLOCKED — uat_required" in text

    def test_format_gate_report_renders_uat_not_required_reason(
        self, config: Config,
    ) -> None:
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        text = format_gate_report(report)
        assert "uat" in text
        assert "not required" in text


# ── apply-verdict gate (#3236) ──────────────────────────────────────────────
#
# `coord gates` must be able to tell "merged, not yet applied" apart from
# "applied" apart from "apply-failed" for a terraform-flavored --hold-after
# entry — reading through the SAME `coord.drive_queue.apply_gate_status`
# `coord drive-queue list`/`status` renders through (#2096: one question,
# one answer), never a second, independently-derived reading.

class TestApplyGate:
    def test_no_drive_queue_entry_means_no_apply_decision_at_all(
        self, config: Config, coord_db,
    ) -> None:
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert "apply" not in by_gate

    def test_a_non_gated_drive_queue_entry_reports_no_apply_decision(
        self, config: Config, coord_db,
    ) -> None:
        from coord.state import enqueue_drive_queue

        enqueue_drive_queue("api", 42, hold_after=False)
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert "apply" not in by_gate

    def test_a_fired_gate_with_no_verdict_reports_merged_not_applied(
        self, config: Config, coord_db,
    ) -> None:
        from coord.drive_queue import HOLD_FIRED
        from coord.state import enqueue_drive_queue, update_drive_queue_entry

        enqueue_drive_queue(
            "api", 42, hold_after=True, hold_reason="terraform apply",
        )
        update_drive_queue_entry("api", 42, hold_state=HOLD_FIRED)
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["apply"].required is True
        assert by_gate["apply"].ok is False
        assert by_gate["apply"].state == "merged_not_applied"
        assert "not yet applied" in by_gate["apply"].reason

    def test_a_bare_release_with_no_verdict_still_reads_unapplied(
        self, config: Config, coord_db,
    ) -> None:
        """#2096: a bare `coord drive-queue resume` (no recorded verdict)
        must NOT be reported as "applied" — that would be exactly the
        unconfirmed-success shape #3236 exists to close."""
        from coord.drive_queue import HOLD_RELEASED
        from coord.state import enqueue_drive_queue, update_drive_queue_entry

        enqueue_drive_queue("api", 42, hold_after=True, hold_reason="terraform apply")
        update_drive_queue_entry("api", 42, hold_state=HOLD_RELEASED)
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["apply"].ok is False
        assert by_gate["apply"].state == "merged_not_applied"
        assert "without a recorded apply verdict" in by_gate["apply"].reason

    def test_an_applied_verdict_reports_ok(self, config: Config, coord_db) -> None:
        from coord.drive_queue import APPLY_APPLIED, HOLD_FIRED
        from coord.state import enqueue_drive_queue, update_drive_queue_entry

        enqueue_drive_queue("api", 42, hold_after=True, hold_reason="terraform apply")
        update_drive_queue_entry("api", 42, hold_state=HOLD_FIRED)
        update_drive_queue_entry(
            "api", 42, apply_verdict=APPLY_APPLIED, apply_verdict_reason="clean run",
        )
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["apply"].ok is True
        assert by_gate["apply"].state == "applied"
        assert "clean run" in by_gate["apply"].reason

    def test_an_apply_failed_verdict_reports_not_ok(self, config: Config, coord_db) -> None:
        from coord.drive_queue import APPLY_FAILED, HOLD_FIRED
        from coord.state import enqueue_drive_queue, update_drive_queue_entry

        enqueue_drive_queue("api", 42, hold_after=True, hold_reason="terraform apply")
        update_drive_queue_entry("api", 42, hold_state=HOLD_FIRED)
        update_drive_queue_entry(
            "api", 42, apply_verdict=APPLY_FAILED, apply_verdict_reason="state locked",
        )
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["apply"].ok is False
        assert by_gate["apply"].state == "apply_failed"
        assert "state locked" in by_gate["apply"].reason

    def test_format_renders_merged_not_applied_apply_failed_and_applied(
        self, config: Config, coord_db,
    ) -> None:
        from coord.drive_queue import APPLY_APPLIED, HOLD_FIRED
        from coord.state import enqueue_drive_queue, update_drive_queue_entry

        enqueue_drive_queue("api", 42, hold_after=True, hold_reason="terraform apply")
        update_drive_queue_entry("api", 42, hold_state=HOLD_FIRED)
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())
        text = format_gate_report(report)
        assert "apply  : MERGED, NOT APPLIED" in text

        update_drive_queue_entry(
            "api", 42, apply_verdict=APPLY_APPLIED, apply_verdict_reason="ok",
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())
        text = format_gate_report(report)
        assert "apply  : applied" in text
        assert "MERGED, NOT APPLIED" not in text


# ── merge-queue latched state (#3445) ────────────────────────────────────────
# `mq.live_gate_entry` (used for the review/test/registry gates above) is a
# SYNTHETIC, never-persisted QueuedMerge — it always reads state=PENDING, so
# it was blind to a latched CONFLICT/HUMAN_REQUIRED/SKIPPED row. These tests
# cover the REAL, persisted `merge_queue` table read this issue adds.

class TestMergeQueueHumanRequired:
    def test_no_merge_queue_entry_means_no_merge_queue_line(
        self, config: Config, coord_db,
    ) -> None:
        work = _work(test_state=None)
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert "merge_queue" not in by_gate
        assert by_gate["merge"].reason == SMOKE_REQUIRED

    def test_pending_merge_queue_entry_does_not_override_smoke_required(
        self, config: Config, coord_db,
    ) -> None:
        work = _work(test_state=None)
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        mq.save_queue([
            mq.QueuedMerge(
                assignment_id="w1", repo_name="api", repo_github="acme/api",
                branch="issue-42-foo", target_branch="main", issue_number=42,
                issue_title="t", state=mq.PENDING,
            )
        ])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["merge_queue"].state == "PENDING"
        assert by_gate["merge_queue"].ok is True
        assert by_gate["merge"].reason == SMOKE_REQUIRED
        assert "merge-queue : PENDING" in format_gate_report(report)

    def test_human_required_entry_outranks_smoke_required(
        self, config: Config, coord_db,
    ) -> None:
        # #3445 repro (vimcode#523/#526): smoke never ran (test_state=None)
        # AND the merge-queue entry already latched HUMAN_REQUIRED — a
        # stale-rebase worker refused to push a non-content-preserving
        # rebase. Clearing the smoke gate cannot unstick that, so it must be
        # the merge gate's HEADLINE reason, not "smoke_required".
        work = _work(test_state=None)
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        mq.save_queue([
            mq.QueuedMerge(
                assignment_id="w1", repo_name="api", repo_github="acme/api",
                branch="issue-42-foo", target_branch="main", issue_number=42,
                issue_title="t", state=mq.HUMAN_REQUIRED,
                error=(
                    "stale-rebase worker refused to push: rebase was not "
                    "content-preserving — manual resolution required"
                ),
                last_attempt=1_700_000_000.0,
            )
        ])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        mq_decision = by_gate["merge_queue"]
        assert mq_decision.state == "HUMAN_REQUIRED"
        assert mq_decision.ok is False
        assert "stale-rebase worker refused to push" in mq_decision.reason
        assert "--override-human-required" in mq_decision.reason

        merge = by_gate["merge"]
        assert merge.ok is False
        assert merge.reason != SMOKE_REQUIRED
        assert merge.reason.startswith(HUMAN_REQUIRED_BLOCKED)
        assert "HUMAN_REQUIRED" in merge.reason

        text = format_gate_report(report)
        assert "HUMAN_REQUIRED" in text
        assert "stale-rebase worker refused to push" in text
        assert "--override-human-required" in text
        assert "merge-queue : HUMAN_REQUIRED" in text
        assert "smoke_required" not in text

    def test_human_required_with_no_recorded_error_still_reports(
        self, config: Config, coord_db,
    ) -> None:
        """A HUMAN_REQUIRED entry with no `error` text at all (shouldn't
        normally happen, but the reader must not crash or go silent)."""
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        mq.save_queue([
            mq.QueuedMerge(
                assignment_id="w1", repo_name="api", repo_github="acme/api",
                branch="issue-42-foo", target_branch="main", issue_number=42,
                issue_title="t", state=mq.HUMAN_REQUIRED,
            )
        ])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert "no reason recorded" in by_gate["merge_queue"].reason
        assert "latched time unknown" in by_gate["merge_queue"].reason
        assert by_gate["merge"].reason.startswith(HUMAN_REQUIRED_BLOCKED)

    def test_human_required_with_unrecognized_error_says_reason_unrecorded(
        self, config: Config, coord_db,
    ) -> None:
        """A HUMAN_REQUIRED entry whose `error` is leftover text matching no
        latch reason (a stale `CI running: ...` message) must not be quoted
        as if it were the reason the entry latched."""
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        mq.save_queue([
            mq.QueuedMerge(
                assignment_id="w1", repo_name="api", repo_github="acme/api",
                branch="issue-42-foo", target_branch="main", issue_number=42,
                issue_title="t", state=mq.HUMAN_REQUIRED,
                error="CI running: build, test (ubuntu-latest)",
                last_attempt=1_700_000_000.0,
            )
        ])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        reason = {d.gate: d for d in report.decisions}["merge_queue"].reason
        assert reason.splitlines()[0] == (
            "latch reason unrecorded (last error: "
            "CI running: build, test (ubuntu-latest))"
        )
        assert "latch reason unrecorded" in format_gate_report(report)

    def test_human_required_with_retry_cap_marker_quotes_the_reason(
        self, config: Config, coord_db,
    ) -> None:
        """A retry-cap latch carries its own recorded reason, which is shown
        verbatim rather than flagged as unrecorded."""
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        entry = mq.QueuedMerge(
            assignment_id="w1", repo_name="api", repo_github="acme/api",
            branch="issue-42-foo", target_branch="main", issue_number=42,
            issue_title="t", state=mq.CONFLICT,
            error="Pull request #7 is not mergeable",
        )
        mq.mark_conflict_retry_cap_latch(entry)
        mq.save_queue([entry])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        reason = {d.gate: d for d in report.decisions}["merge_queue"].reason
        assert reason.splitlines()[0].startswith(mq.CONFLICT_RETRY_CAP_PREFIX)
        assert "latch reason unrecorded" not in reason

    def test_skipped_entry_also_outranks_smoke_required(
        self, config: Config, coord_db,
    ) -> None:
        """#3445 review: SKIPPED is the sibling terminal, needs-attention
        state to HUMAN_REQUIRED (unlike CONFLICT, which self-heals via
        `dispatch_conflict_fix`) — it must outrank `smoke_required` as the
        merge gate's headline reason too, not just HUMAN_REQUIRED."""
        work = _work(test_state=None)
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        mq.save_queue([
            mq.QueuedMerge(
                assignment_id="w1", repo_name="api", repo_github="acme/api",
                branch="issue-42-foo", target_branch="main", issue_number=42,
                issue_title="t", state=mq.SKIPPED,
                error="closed as duplicate of #99",
            )
        ])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        mq_decision = by_gate["merge_queue"]
        assert mq_decision.state == "SKIPPED"
        assert mq_decision.ok is False

        merge = by_gate["merge"]
        assert merge.ok is False
        assert merge.reason != SMOKE_REQUIRED
        assert merge.reason.startswith(SKIPPED_BLOCKED)
        assert "SKIPPED" in merge.reason

        text = format_gate_report(report)
        assert "merge-queue : SKIPPED" in text
        assert "smoke_required" not in text

    def test_conflict_entry_does_not_outrank_smoke_required(
        self, config: Config, coord_db,
    ) -> None:
        """CONFLICT is excluded from the headline override on purpose — it
        self-heals via a `coord merge --only` retry (`dispatch_conflict_fix`,
        #1474), so `smoke_required` stays the accurate headline reason."""
        work = _work(test_state=None)
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        mq.save_queue([
            mq.QueuedMerge(
                assignment_id="w1", repo_name="api", repo_github="acme/api",
                branch="issue-42-foo", target_branch="main", issue_number=42,
                issue_title="t", state=mq.CONFLICT,
                error="merge conflict in foo.py",
            )
        ])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["merge_queue"].state == "CONFLICT"
        assert by_gate["merge_queue"].ok is False
        assert by_gate["merge"].reason == SMOKE_REQUIRED

    def test_multiple_rows_for_same_issue_picks_first_match_in_list_order(
        self, config: Config, coord_db,
    ) -> None:
        """#3445 review: when more than one `merge_queue` row matches
        `(repo_name, issue_number)` and none matches the winning work row's
        assignment id, `coord gates` must pick the SAME row every other
        `merge_queue` consumer would — `coord.drive_state._merge_entry`
        takes the first match in list order (oldest/lowest id), not the most
        recent, so this mirrors that instead of silently disagreeing with
        `coord drive-queue block-log`/`coord status`/`_decide_merge` about
        which row is "the" entry for this issue."""
        work = _work(test_state=None)
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        mq.save_queue([
            mq.QueuedMerge(
                assignment_id="stale-aid", repo_name="api", repo_github="acme/api",
                branch="issue-42-old-branch", target_branch="main", issue_number=42,
                issue_title="t", state=mq.HUMAN_REQUIRED,
                error="first (older) row — left behind by a retarget",
            ),
            mq.QueuedMerge(
                assignment_id="other-stale-aid", repo_name="api", repo_github="acme/api",
                branch="issue-42-newer-branch", target_branch="main", issue_number=42,
                issue_title="t", state=mq.PENDING,
                error="second (newer) row",
            ),
        ])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        by_gate = {d.gate: d for d in report.decisions}
        mq_decision = by_gate["merge_queue"]
        # Neither row's assignment_id matches the winning work row ("w1"),
        # so the fallback-by-assignment-id narrowing never kicks in — the
        # first (oldest) row in insertion order wins.
        assert mq_decision.assignment_id == "stale-aid"
        assert mq_decision.state == "HUMAN_REQUIRED"
        assert "first (older) row" in mq_decision.reason


# ── is_interactive enrichment (#748/#632: not an Assignment dataclass field) ─

class TestIsInteractive:
    def test_backfills_from_assignments_table(self, config: Config, coord_db) -> None:
        from coord.state import _mark_assignment_interactive_local, save_board

        work = _work()
        board = Board(active=[], completed=[work])
        save_board(board)
        _mark_assignment_interactive_local("w1")

        report = build_gate_report(board, config, "api", 42)
        assert report.rows[0].is_interactive is True

    def test_none_when_row_not_persisted(self, config: Config, coord_db) -> None:
        work = _work()
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)
        assert report.rows[0].is_interactive is None


# ── formatting / JSON round-trip ────────────────────────────────────────────

class TestFormatting:
    def test_format_includes_stale_wording(self, config: Config) -> None:
        """#3443: the branch must also have moved (a rebase) — a base move
        alone, with the branch head confirmed unchanged, no longer stales
        the verdict at all, so this has nothing to render as STALE."""
        work = _work(
            test_state="passed",
            test_head_sha="branchsha-old", test_base_sha="oldbase",
        )
        review = _review("w1", verdict="approve", review_head_sha="branchsha-new")
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(
            branch_sha="branchsha-new", base_sha="newbase", patch_id="samepatch",
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)

        text = format_gate_report(report)
        assert "STALE" in text
        assert "#1479" in text
        assert "oldbase"[:7] in text
        assert "newbase"[:7] in text
        assert "BLOCKED" in text

    def test_format_shows_error_not_blocked_for_unparseable_verdict(
        self, config: Config,
    ) -> None:
        """#1956: rendered as 'ERROR', never 'BLOCKED' — 'BLOCKED' reads
        identically to 'not yet reviewed'/'requested changes', exactly the
        ambiguity #1956 reports."""
        work = _work(test_state="passed")
        review = _review("w1", verdict=None)
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        text = format_gate_report(report)
        assert "review : ERROR" in text
        assert "review : BLOCKED" not in text
        assert "coord report-result" in text

    def test_format_shows_verdict_source_when_present(self, config: Config) -> None:
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        review.verdict_source = "recovered"
        review.verdict_source_reason = "REVIEW_VERDICT header missing, recovered from transcript"
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        text = format_gate_report(report)
        assert "verdict_source=recovered" in text
        assert "recovered from transcript" in text

    def test_format_omits_verdict_source_line_when_none(self, config: Config) -> None:
        """The overwhelming common case (verdict_source=None, meaning
        'agent') must not print noise on every ordinary row."""
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        text = format_gate_report(report)
        assert "verdict_source" not in text

    def test_format_omits_verdict_source_line_when_explicitly_agent(
        self, config: Config,
    ) -> None:
        """#1956 review follow-up: `issue_store._persist_verdict_source`
        always stamps the literal string "agent" (never leaves the column
        NULL) on every `coord report-result --verdict` call going forward —
        so the "quiet common case" from the test above must also hold when
        `verdict_source` is the explicit string "agent", not just `None`,
        or every ordinary review row would print noise post-#1956."""
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        review.verdict_source = "agent"
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        text = format_gate_report(report)
        assert "verdict_source" not in text

    def test_format_shows_toolchain_and_falls_back_to_unknown(self, config: Config) -> None:
        with_toolchain = _work(test_state="passed", test_toolchain="rustc 1.95.0")
        board = Board(active=[], completed=[with_toolchain])
        report = build_gate_report(board, config, "api", 42)
        assert "test_toolchain=rustc 1.95.0" in format_gate_report(report)

        no_toolchain = _work(test_state="passed")
        board2 = Board(active=[], completed=[no_toolchain])
        report2 = build_gate_report(board2, config, "api", 42)
        assert "test_toolchain=unknown" in format_gate_report(report2)

    def test_format_annotates_an_unconfirmed_pass(self, config: Config) -> None:
        """#3357: grocery-list#36's exact shape — `test_state="passed"` with
        nothing on the summary line saying nobody actually observed a run."""
        work = _work(test_state="passed", test_confirmation="unconfirmed")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)

        text = format_gate_report(report)
        assert "test   : passed (recorded on w1) (UNCONFIRMED — suite never ran)" in text

    def test_format_annotates_a_native_unverified_pass(self, config: Config) -> None:
        """#3455 review: a claimed pass from a machine that only declares
        the bare (non-native) side of a required capability (e.g. a
        WSL-hosted `windows` machine) must render distinctly from both a
        plain pass and an UNCONFIRMED one — never a silent, unqualified
        "passed"."""
        work = _work(test_state="passed", test_confirmation="native_unverified")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)

        text = format_gate_report(report)
        assert "test   : passed (recorded on w1) (NOT NATIVELY VERIFIED — #3455)" in text

    def test_format_never_reports_passed_for_a_fresh_baseline_red_skip(
        self, config: Config,
    ) -> None:
        """#4532: a baseline-red (#2170) classification is a statement
        about the TEST MACHINE's own merge-base, not the branch —
        `coord.merge_queue.evaluate_smoke_verdict` now reports it
        `ok=False`/`SMOKE_BASELINE_RED_INCONCLUSIVE` even below the #3386
        streak limit, so `coord gates` must never print "test : passed"
        for it, with or without a suffix."""
        work = _work(test_state="skipped", test_confirmation="baseline_red")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)

        text = format_gate_report(report)
        assert "test   : passed" not in text
        assert "test   : BLOCKED" in text
        assert "INCONCLUSIVE" in text
        assert "#4532" in text

    def test_format_blocks_after_the_consecutive_baseline_red_streak_limit(
        self, config: Config,
    ) -> None:
        """#3386 (item 3 of #3378): `coord gates` reuses
        `coord.merge_queue.evaluate_smoke_verdict` for its own live decision
        (#2096: one question, one answer), so once a repo has crossed the
        consecutive baseline-red streak limit, the SAME inconclusive row
        from the test above must instead render with the harder #3386
        repo-wide BLOCKED wording — never a silent pass, no matter how
        fresh this particular skip is."""
        from coord.state import BASELINE_RED_STREAK_LIMIT, record_baseline_red_classification

        for _ in range(BASELINE_RED_STREAK_LIMIT):
            record_baseline_red_classification("api")

        work = _work(test_state="skipped", test_confirmation="baseline_red")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)

        text = format_gate_report(report)
        assert "test   : BLOCKED" in text
        assert "#3386" in text
        assert "merge  : BLOCKED" in text

    def test_format_does_not_annotate_a_confirmed_pass(self, config: Config) -> None:
        """A REAL confirmed pass, or a row that never went through the #2464
        confirmation path at all (test_confirmation=None), must render
        exactly as it did before #3357 — no noise on the common case."""
        confirmed = _work(test_state="passed", test_confirmation="confirmed")
        board = Board(active=[], completed=[confirmed])
        report = build_gate_report(board, config, "api", 42)
        text = format_gate_report(report)
        assert "test   : passed (recorded on w1)" in text
        assert "UNCONFIRMED" not in text
        assert "baseline-red" not in text
        assert "NATIVELY VERIFIED" not in text

        never_asked = _work(test_state="passed")
        board2 = Board(active=[], completed=[never_asked])
        report2 = build_gate_report(board2, config, "api", 42)
        text2 = format_gate_report(report2)
        assert "test   : passed (recorded on w1)" in text2
        assert "UNCONFIRMED" not in text2

    def test_report_to_dict_carries_test_confirmation(self, config: Config) -> None:
        work = _work(test_state="passed", test_confirmation="unconfirmed")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, config, "api", 42)
        payload = report_to_dict(report)
        assert payload["rows"][0]["test_confirmation"] == "unconfirmed"

    def test_report_to_dict_is_json_serializable(self, config: Config) -> None:
        work = _work(test_state="passed", test_toolchain="node 20.11.0")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        payload = report_to_dict(report)
        # Must round-trip through json.dumps with no dataclass instances left.
        text = json.dumps(payload)
        reloaded = json.loads(text)
        assert reloaded["repo_name"] == "api"
        assert reloaded["issue_number"] == 42
        assert len(reloaded["rows"]) == 2
        # #3273 (S-5 of #3261): review/test/merge plus the registry-backed
        # "uat" gate, walked from `coord.pipeline.GATE_REGISTRY` — not
        # silently omitted just because this fixture's repo has no
        # uat_preview/uat_live_preview configured.
        assert len(reloaded["decisions"]) == 4
        assert reloaded["rows"][0]["test_toolchain"] == "node 20.11.0"

    def test_never_mutates_board_or_calls_write_seams(
        self, config: Config, monkeypatch,
    ) -> None:
        """Read-only guarantee: build_gate_report must never call
        save_board/save_queue — the whole point of #1657 (see the sibling
        #coord-diagnose-writes issue this explicitly calls out)."""
        import coord.state as state_mod
        import coord.merge_queue as mq_mod

        def _boom(*a, **k):
            raise AssertionError("build_gate_report must never write")

        monkeypatch.setattr(state_mod, "save_board", _boom, raising=False)
        monkeypatch.setattr(mq_mod, "save_queue", _boom, raising=False)

        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        build_gate_report(board, config, "api", 42, gh_ops=FakeGh())


# ── #2024: `coord gates` vs the driver — same branch, two different rows ────


class TestFixRoundTestGateAttribution:
    """The #2024 reading gap, live on JDonaghy/vimcode#635 (2026-08-08).

    A `--fix-of` round is a NEW work row on the SAME branch, carrying its own
    empty ``test_state``. The merge gate is branch-scoped by design (#1819: a
    Test run measures the ``(branch, base)`` pair), so it is satisfied by the
    PARENT's verdict and ``coord gates`` printed a bare ``test : passed`` —
    while ``coord drive`` and ``dispatch_pending_reviews``, which gate on the
    CURRENT row's own verdict, correctly held on ``test=-``. Neither reading
    was wrong; the summary was silent about which row it described, and that
    silence is what turned a blocked pipeline into an invisible one (25
    minutes, then 160).
    """

    def _fix_chain(self):
        """work (test passed) → review request-changes → fix round, untested,
        all on ONE branch."""
        parent = _work(aid="8965c04", test_state="passed", dispatched_at=1.0)
        review = _review("8965c04", aid="b4f2741", verdict="request-changes",
                         dispatched_at=2.0)
        fix = _work(aid="78cfb47", test_state=None, dispatched_at=3.0)
        fix.review_of_assignment_id = "8965c04"
        fix.review_iteration = 1
        return parent, review, fix

    def test_test_decision_names_the_row_that_supplied_the_verdict(
        self, config: Config,
    ) -> None:
        parent, review, fix = self._fix_chain()
        review.review_verdict = "approve"  # so only the TEST gate is at issue
        board = Board(active=[], completed=[parent, review, fix])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        test = {d.gate: d for d in report.decisions}["test"]
        assert test.ok is True
        # The verdict is the PARENT's, and the report now says so.
        assert test.assignment_id == "8965c04"

    def test_note_states_the_current_row_has_no_verdict_of_its_own(
        self, config: Config,
    ) -> None:
        parent, review, fix = self._fix_chain()
        review.review_verdict = "approve"
        board = Board(active=[], completed=[parent, review, fix])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        note = next((n for n in report.notes if "#2024" in n), None)
        assert note is not None, report.notes
        assert "8965c04" in note      # where the verdict came from
        assert "78cfb47" in note      # the row the driver is actually gating on
        assert "coord test 78cfb47 --passed" in note

    def test_no_note_when_the_current_row_carries_its_own_verdict(
        self, config: Config,
    ) -> None:
        """The ordinary case — every round tested — must stay quiet, or the
        note becomes noise nobody reads."""
        parent, review, fix = self._fix_chain()
        review.review_verdict = "approve"
        fix.test_state = "passed"
        board = Board(active=[], completed=[parent, review, fix])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        assert not any("#2024" in n for n in report.notes)

    def test_no_note_on_a_single_row_issue(self, config: Config) -> None:
        work = _work(test_state="passed")
        review = _review("w1", verdict="approve")
        board = Board(active=[], completed=[work, review])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        assert not any("#2024" in n for n in report.notes)

    def test_format_prints_the_row_the_verdict_was_recorded_on(
        self, config: Config,
    ) -> None:
        parent, review, fix = self._fix_chain()
        review.review_verdict = "approve"
        board = Board(active=[], completed=[parent, review, fix])
        report = build_gate_report(board, config, "api", 42, gh_ops=FakeGh())

        text = format_gate_report(report)
        assert "test   : passed (recorded on 8965c04)" in text


class _FakeGhWithGateA(FakeGh):
    """#3202: adds the two OPTIONAL ``GhOps`` methods
    ``_gate_a_exempt_note_for_winner`` needs (``get_issue``, ``get_repo_file``)
    on top of :class:`FakeGh`'s SHA/patch-id stubs — every other ``FakeGh``
    use in this file predates both, so this is a separate subclass rather
    than adding them to the shared stub (which would be an unrelated
    behaviour change for every other test in this file)."""

    def __init__(self, *, milestone_number: int | None, files: dict[str, str]):
        super().__init__()
        self.milestone_number = milestone_number
        self.files = files

    def get_issue(self, repo: str, issue_number: int) -> dict:
        if self.milestone_number is None:
            return {}
        return {"milestone": {"number": self.milestone_number}}

    def get_repo_file(self, repo: str, path: str, branch: str = "develop") -> str:
        if path not in self.files:
            raise RuntimeError(f"404: {path}")
        return self.files[path]


class TestGateAExemptNote:
    """#3202: ``coord gates`` surfacing a milestone that carries a Gate-A
    contract AND exempts one or more issues from the acceptance-slice gate —
    one of the two "where a milestone [is] already in that state" surfaces
    the issue names, alongside the pre-dispatch guard
    (``coord.milestone_dispatch.issue_oracle_ready``)."""

    def _config_with_driver(self) -> Config:
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        return Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[Machine(name="precision", host="precision.tailnet", repos=["api"])],
            acceptance=AcceptanceConfig(
                drivers={"api": AcceptanceDriverConfig(kind="cli-pytest", run="pytest")}
            ),
        )

    def test_note_appended_when_milestone_exempts_issues(self) -> None:
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        gh = _FakeGhWithGateA(
            milestone_number=5,
            files={
                "tests/acceptance/ms-5/manifest.yml": "exempt: [2, 3]\n",
                "tests/acceptance/ms-5/contract.md": "**B1** x\n**B2** y\n",
            },
        )
        report = build_gate_report(board, self._config_with_driver(), "api", 42, gh_ops=gh)
        note = next((n for n in report.notes if "3202" in n), None)
        assert note is not None, report.notes
        assert "ms-5" in note
        assert "2 declared behaviours" in note

    def test_no_note_when_manifest_has_no_exempt_list(self) -> None:
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        gh = _FakeGhWithGateA(
            milestone_number=5,
            files={"tests/acceptance/ms-5/manifest.yml": "tests: {}\n"},
        )
        report = build_gate_report(board, self._config_with_driver(), "api", 42, gh_ops=gh)
        assert not any("3202" in n for n in report.notes)

    def test_no_note_when_repo_has_no_acceptance_driver(self, config: Config) -> None:
        """The cheap short-circuit: a repo with no acceptance driver
        configured never even fetches the issue's milestone."""
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])

        def _refuse_get_issue(*_a, **_k):
            raise AssertionError("must not fetch the issue at all")

        gh = _FakeGhWithGateA(milestone_number=5, files={})
        gh.get_issue = _refuse_get_issue  # type: ignore[assignment]
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)
        assert not any("3202" in n for n in report.notes)

    def test_no_note_when_gh_ops_lacks_get_repo_file(self) -> None:
        """A plain ``FakeGh`` (every other test in this file) has neither
        optional method — must degrade to a silent no-op, not an
        ``AttributeError``."""
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        report = build_gate_report(
            board, self._config_with_driver(), "api", 42, gh_ops=FakeGh(),
        )
        assert not any("3202" in n for n in report.notes)

    def test_no_note_when_gh_ops_is_none(self) -> None:
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, self._config_with_driver(), "api", 42, gh_ops=None)
        assert not any("3202" in n for n in report.notes)


class _FakeGhWithExemptDep(_FakeGhWithGateA):
    """#3212: adds the third OPTIONAL ``GhOps`` method
    ``_exempt_dependency_notes_for_winner`` needs (``issue_is_closed``) on
    top of ``_FakeGhWithGateA``'s ``get_issue``/``get_repo_file`` stubs."""

    def __init__(
        self, *, milestone_number: int | None, files: dict[str, str],
        closed_issues: frozenset[int] = frozenset(),
    ) -> None:
        super().__init__(milestone_number=milestone_number, files=files)
        self.closed_issues = closed_issues

    def issue_is_closed(self, repo: str, issue_number: int) -> bool:
        return issue_number in self.closed_issues


class TestExemptDependencyNote:
    """#3212: ``coord gates`` surfacing an ``exempt:`` entry whose
    justification names another issue as covering it (``covered_by:``, or a
    plain entry's inline ``#M`` comment) when that promise is unmet — the
    format-converter ms-1 incident one hop further: #6 was exempted "covered
    by #2", #2 merged with zero spec files, and nothing ever re-checked
    that. Sibling to :class:`TestGateAExemptNote` above."""

    def _config_with_driver(self) -> Config:
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        return Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[Machine(name="precision", host="precision.tailnet", repos=["api"])],
            acceptance=AcceptanceConfig(
                drivers={"api": AcceptanceDriverConfig(kind="cli-pytest", run="pytest")}
            ),
        )

    def test_note_appended_when_covering_issue_still_open(self) -> None:
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        gh = _FakeGhWithExemptDep(
            milestone_number=1,
            files={
                "tests/acceptance/ms-1/manifest.yml": (
                    "exempt:\n  - 6  # One-page UI -- covered by the harness #2 stands up\n"
                ),
            },
            closed_issues=frozenset(),  # #2 never closed
        )
        report = build_gate_report(board, self._config_with_driver(), "api", 42, gh_ops=gh)
        note = next((n for n in report.notes if "3212" in n), None)
        assert note is not None, report.notes
        assert "#6" in note and "#2" in note
        assert "has not landed" in note

    def test_no_note_when_covering_issue_closed(self) -> None:
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        gh = _FakeGhWithExemptDep(
            milestone_number=1,
            files={
                "tests/acceptance/ms-1/manifest.yml": (
                    "exempt:\n  - 6  # One-page UI -- covered by the harness #2 stands up\n"
                ),
            },
            closed_issues=frozenset({2}),
        )
        report = build_gate_report(board, self._config_with_driver(), "api", 42, gh_ops=gh)
        assert not any("3212" in n for n in report.notes)

    def test_no_note_when_exempt_entry_names_no_dependency(self) -> None:
        """A bare `exempt: [6]` with no comment naming another issue has
        nothing to check — must not fabricate a dependency out of thin air."""
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        gh = _FakeGhWithExemptDep(
            milestone_number=1,
            files={"tests/acceptance/ms-1/manifest.yml": "exempt: [6]\n"},
            closed_issues=frozenset(),
        )
        report = build_gate_report(board, self._config_with_driver(), "api", 42, gh_ops=gh)
        assert not any("3212" in n for n in report.notes)

    def test_no_note_when_gh_ops_lacks_issue_is_closed(self) -> None:
        """`_FakeGhWithGateA` (used by every #3202 test above) has neither
        this method — must degrade to a silent no-op, never an
        ``AttributeError``, and must never fall back to a live `gh` call."""
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        gh = _FakeGhWithGateA(
            milestone_number=1,
            files={
                "tests/acceptance/ms-1/manifest.yml": (
                    "exempt:\n  - 6  # covered by #2\n"
                ),
            },
        )
        report = build_gate_report(board, self._config_with_driver(), "api", 42, gh_ops=gh)
        assert not any("3212" in n for n in report.notes)

    def test_no_note_when_gh_ops_is_none(self) -> None:
        work = _work(test_state="passed")
        board = Board(active=[], completed=[work])
        report = build_gate_report(board, self._config_with_driver(), "api", 42, gh_ops=None)
        assert not any("3212" in n for n in report.notes)


class TestStaleApproveNextAction:
    """#3948: `coord gates`'s printed output is `format_gate_report(report)`
    plus the `next_action`/`next_action_reason` line `coord.entry_truth.
    reconcile_entry` derives from that SAME report (see `coord.commands.
    gates.gates`). A stale approve — the approving review's own recorded
    `review_patch_id` no longer matching the live current patch-id, while
    its `review_head_sha` still matches the live branch head (so
    `scan_approved_reviews`'s #1475 SHA-match fast path reports it approved
    without ever comparing patch-ids) — must make that combined output name
    the stale review, never read "all gates clear; merge-side facts raise
    no refusal" with `next_action: merge`.
    """

    def test_stale_approve_names_the_review_not_all_clear(self, config: Config) -> None:
        from coord.entry_truth import NEXT_ACTION_DISPATCH_REVIEW, reconcile_entry

        work = _work(test_state="passed")
        review = _review(
            "w1", verdict="approve", review_head_sha="branchsha",
            review_patch_id="old-patch-id",
        )
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(branch_sha="branchsha", patch_id="live-patch-id")
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)
        truth = reconcile_entry(board, config, "api", 42, gh_ops=gh, report=report)

        # The raw gate report itself is unaffected (#1475's existing
        # SHA-match rule is still what `coord merge` acts on today) — the
        # staleness is additive, surfaced only through `next_action`.
        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is True

        output = (
            format_gate_report(report)
            + f"\nnext_action: {truth.next_action}  ({truth.next_action_reason})\n"
        )
        assert truth.next_action == NEXT_ACTION_DISPATCH_REVIEW
        assert "r1" in output
        assert "review_stale" in output
        assert "all gates clear" not in output

    def test_fresh_approve_still_reports_all_clear(self, config: Config) -> None:
        """The mirror case: the approving review's `review_patch_id` DOES
        match the live current patch-id — a genuinely fresh approval, not a
        stale one — so the combined output must still reach the ordinary
        "all gates clear" `merge` line."""
        from coord.entry_truth import NEXT_ACTION_MERGE, reconcile_entry

        work = _work(test_state="passed")
        review = _review(
            "w1", verdict="approve", review_head_sha="branchsha",
            review_patch_id="patchid",
        )
        board = Board(active=[], completed=[work, review])
        gh = FakeGh(branch_sha="branchsha", patch_id="patchid")
        report = build_gate_report(board, config, "api", 42, gh_ops=gh)
        truth = reconcile_entry(board, config, "api", 42, gh_ops=gh, report=report)

        output = (
            format_gate_report(report)
            + f"\nnext_action: {truth.next_action}  ({truth.next_action_reason})\n"
        )
        assert truth.next_action == NEXT_ACTION_MERGE
        assert "all gates clear" in output

    def test_ancillary_only_rebase_carried_forward_reports_all_clear(self) -> None:
        """#3948 review: the approving review's `review_head_sha` does NOT
        match the live branch head (a rebase moved the commit), so this
        does not take the #1475 SHA-match fast path `review_stale` is
        scoped to. `scan_approved_reviews`'s #3707 ancillary-only exemption
        carries the approval forward anyway — same as `coord.gates.
        build_gate_report`'s own `review`/`merge` gate decisions in
        `test_ancillary_only_rebase_delta_reports_merge_ready` above.
        `review_stale` must stay `False` and the combined output must still
        read "all gates clear", not name a stale review."""
        from coord.entry_truth import NEXT_ACTION_MERGE, reconcile_entry

        repo_cfg = Repo(
            name="api", github="acme/api", default_branch="main",
            ancillary_files=["CHANGELOG.md", "README.md"],
        )
        config = Config(
            repos=[repo_cfg],
            machines=[Machine(name="precision", host="precision.tailnet", repos=["api"])],
        )
        work = _work(test_state="passed")
        review = _review(
            "w1", verdict="approve",
            review_head_sha="oldsha", review_patch_id="patchid-old",
        )
        board = Board(active=[], completed=[work, review])
        gh_ops = FakeGh(
            branch_sha="newsha", patch_id="patchid-new",
            compare_files=["CHANGELOG.md"],
        )
        report = build_gate_report(board, config, "api", 42, gh_ops=gh_ops)
        truth = reconcile_entry(board, config, "api", 42, gh_ops=gh_ops, report=report)

        by_gate = {d.gate: d for d in report.decisions}
        assert by_gate["review"].ok is True  # carried forward via #3707

        output = (
            format_gate_report(report)
            + f"\nnext_action: {truth.next_action}  ({truth.next_action_reason})\n"
        )
        assert truth.review_stale is False
        assert truth.next_action == NEXT_ACTION_MERGE
        assert "all gates clear" in output
