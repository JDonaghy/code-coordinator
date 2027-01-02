"""Tests for #241: type="conflict-fix" auto-rebase on merge conflict.

Covers:
- Conflict classification (rebaseable / human / unknown)
- Briefing assembly
- Machine selection (prefer worker's machine, fallback to any idle)
- Dispatcher integration with the board
- Reconcile hook: conflict-fix done → merge entry re-enqueued
- Reconcile hook: conflict-fix failed → merge entry HUMAN_REQUIRED
- #2555: sealed-author (test-author/mock-author) conflict resolution — a
  manifest.yml-only collision auto-heals; a conflict reaching outside
  manifest.yml refuses and escalates to a human.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from coord.config import Config, PipelineConfig, ReviewsConfig
from coord.conflict_fix import (
    ALL_CANDIDATES_PAUSED,
    ALL_CANDIDATES_UNREACHABLE,
    ALREADY_UPSTREAM_MARKER,
    ASSIGN_POST_FAILED,
    BASE_SYNC_FIX_SYSTEM_PROMPT,
    BASE_SYNC_FIX_TITLE_PREFIX,
    BASE_SYNC_MISMATCH_MARKER,
    CONFLICT_FIX_SYSTEM_PROMPT,
    NO_MACHINE_CONFIGURED,
    REWORD_COMMIT_FIX_SYSTEM_PROMPT,
    REWORD_COMMIT_FIX_TITLE_PREFIX,
    REWORD_MISMATCH_MARKER,
    SEALED_CONFLICT_FIX_TITLE_PREFIX,
    SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT,
    SEALED_SCOPE_STUCK_MARKER,
    SEMANTIC_CONFLICT_SYSTEM_PROMPT,
    SEMANTIC_STUCK_MARKER,
    SESSION_ENDS_ON_TURN_END_RULE,
    STALE_REBASE_FIX_SYSTEM_PROMPT,
    STALE_REBASE_FIX_TITLE_PREFIX,
    STALE_REBASE_MISMATCH_MARKER,
    already_upstream_verdict_in_text,
    base_sync_mismatch_verdict_in_text,
    build_base_sync_fix_briefing,
    build_conflict_fix_briefing,
    build_reword_commit_briefing,
    build_sealed_manifest_conflict_briefing,
    build_stale_rebase_briefing,
    describe_conflict_fix_decline,
    detect_premature_wait,
    dispatch_conflict_fix,
    looks_like_premature_wait,
    pick_conflict_fix_machine,
    reword_mismatch_verdict_in_text,
    select_conflict_fix_machine,
    sealed_conflict_could_touch_manifest,
    sealed_conflict_is_manifest_only,
    sealed_scope_verdict_in_text,
    stale_rebase_mismatch_verdict_in_text,
)
from coord.merge_queue import (
    CI_STALE_PREFIX,
    CONFLICT,
    HUMAN_REQUIRED,
    MERGED,
    PENDING,
    QueuedMerge,
    classify_conflict,
    is_rebase_refusal,
)
from coord.models import Assignment, Board, Machine, Repo
from coord.network import StatusResult


# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def repo() -> Repo:
    return Repo(name="api", github="acme/api", default_branch="main", test_command="pytest")


@pytest.fixture
def two_machine_config(repo: Repo) -> Config:
    return Config(
        repos=[repo],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                repos=["api"], repo_paths={"api": "/work/api"},
            ),
            Machine(
                name="server", host="server.tail",
                repos=["api"], repo_paths={"api": "/srv/api"},
            ),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=False),
    )


def _entry(
    *, error: str | None = "Merge conflict in foo.py", assignment_type: str = "work",
) -> QueuedMerge:
    return QueuedMerge(
        assignment_id="abc123",
        repo_name="api",
        repo_github="acme/api",
        branch="issue-1-fix",
        target_branch="main",
        issue_number=1,
        issue_title="Fix the thing",
        state=CONFLICT,
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        error=error,
        assignment_type=assignment_type,
    )


# ── Classification ──────────────────────────────────────────────────────────


class TestClassifyConflict:
    @pytest.mark.parametrize("msg", [
        "Merge conflict in src/foo.py",
        "merge conflict",
        "could not be rebased",
        "branch is not up to date with the base branch",
        "non-fast-forward update rejected",
        "PR is behind the base branch",
        # #276: the actual phrasing gh pr merge returns when base has moved.
        "Pull request #273 is not mergeable: the merge commit cannot be cleanly created.",
        "X PR is not mergeable",
        # #1467: GitHub's actual wording for a branch carrying a merge
        # commit — previously unmatched by any signal (only "could not be
        # rebased" existed), so this fell through to "unknown" and #241's
        # conflict-fix worker was never dispatched.
        "GraphQL: This branch can't be rebased (mergePullRequest)",
        "This branch cannot be rebased due to conflicts",
    ])
    def test_rebaseable(self, msg: str) -> None:
        assert classify_conflict(msg) == "rebaseable"

    @pytest.mark.parametrize("msg", [
        "required status check 'ci' has not passed",
        "Required review required",
        "permission denied",
        "Pushes to this protected branch are restricted",
        "branch protection rule blocks force-push",
    ])
    def test_human(self, msg: str) -> None:
        assert classify_conflict(msg) == "human"

    def test_branch_policy_block_is_human_not_rebaseable(self) -> None:
        """#2475: GitHub's wording when a required status check can never
        report (its source CI job was deleted while still required) also
        contains "not mergeable" — a _REBASEABLE_SIGNALS entry — so without
        a specific _HUMAN_SIGNALS match this fell through and was
        misclassified "rebaseable", dispatching a conflict-fix worker that
        could never succeed (#2009's 38-turn thrash: 38 dispatches over ~7
        hours before a human intervened).
        """
        msg = (
            "Pull request #2471 is not mergeable: the base branch policy "
            "prohibits the merge."
        )
        assert classify_conflict(msg) == "human"

    def test_unknown(self) -> None:
        assert classify_conflict("some other error") == "unknown"
        assert classify_conflict("") == "unknown"
        assert classify_conflict(None) == "unknown"


class TestIsRebaseRefusal:
    """#1467: is_rebase_refusal() isolates the "branch can't be rebased"
    wording from the broader "rebaseable" classification — the one failure
    mode where GitHub's own mergeable field lies (reports MERGEABLE even
    though a --rebase merge is refused), so reconcile_conflict_entries needs
    a narrower signal than classify_conflict() to avoid the #1467 park/
    unpark loop."""

    @pytest.mark.parametrize("msg", [
        "GraphQL: This branch can't be rebased (mergePullRequest)",
        "This branch cannot be rebased due to conflicts",
        "THIS BRANCH CAN'T BE REBASED",
    ])
    def test_true_for_rebase_refusal_wording(self, msg: str) -> None:
        assert is_rebase_refusal(msg) is True

    @pytest.mark.parametrize("msg", [
        "Merge conflict in src/foo.py",
        "could not be rebased",
        "Pull request #273 is not mergeable",
        "required status check 'ci' has not passed",
        "some other error",
        "",
        None,
    ])
    def test_false_for_everything_else(self, msg) -> None:
        assert is_rebase_refusal(msg) is False


# ── Briefing ────────────────────────────────────────────────────────────────


class TestBuildBriefing:
    def test_contains_steps(self) -> None:
        briefing = build_conflict_fix_briefing(
            entry=_entry(), repo_path="/work/api", test_command="pytest -x",
        )
        assert "git fetch origin" in briefing
        # #1694: NO `git checkout` step.  The agent dispatches this worker
        # with `target_branch=entry.branch`, so its worktree already comes up
        # on `issue-1-fix`; the old step 3 only ever ran in the shared base
        # checkout (step 1 was `cd <repo_path>`) and left it parked there,
        # which is the state #1693 has to refuse and #1694 has to clear.
        # See tests/test_base_checkout_restore.py for the guard.
        assert "git pull --rebase origin main" in briefing
        assert "git push --force-with-lease origin issue-1-fix" in briefing
        assert "pytest -x" in briefing

    def test_includes_error_context(self) -> None:
        briefing = build_conflict_fix_briefing(
            entry=_entry(error="Merge conflict in api/models.py"),
            repo_path="/work/api",
            test_command=None,
        )
        assert "Merge conflict in api/models.py" in briefing

    def test_warns_against_semantic_conflicts(self) -> None:
        briefing = build_conflict_fix_briefing(
            entry=_entry(), repo_path="/work/api", test_command="pytest",
        )
        assert "semantic" in briefing.lower()
        assert "DO NOT" in briefing or "do not" in briefing.lower()

    def test_no_test_command_falls_back(self) -> None:
        briefing = build_conflict_fix_briefing(
            entry=_entry(), repo_path="/work/api", test_command=None,
        )
        assert "no test command configured" in briefing


# ── #3349: checks_stale rebase (no expected conflict) ───────────────────────


class TestBuildStaleRebaseBriefing:
    def test_contains_pure_rebase_steps_and_patch_id_check(self) -> None:
        briefing = build_stale_rebase_briefing(
            entry=_entry(error=f"{CI_STALE_PREFIX} checks predate the current base"),
            repo_path="/work/api", test_command="pytest -x",
        )
        assert "git fetch origin" in briefing
        assert "git pull --rebase origin main" in briefing
        assert "git push --force-with-lease origin issue-1-fix" in briefing
        assert "patch-id" in briefing.lower()
        assert "pytest -x" in briefing

    def test_refuses_to_guess_on_conflict_or_mismatch(self) -> None:
        briefing = build_stale_rebase_briefing(
            entry=_entry(), repo_path="/work/api", test_command="pytest",
        )
        assert "DO NOT" in briefing or "do not" in briefing.lower()
        assert STALE_REBASE_MISMATCH_MARKER in briefing

    def test_contains_already_upstream_check_and_marker(self) -> None:
        """#3462: the briefing must check patch-equivalence against the
        target BEFORE rebasing (`git merge-tree`) and AFTER rebasing (an
        empty `git rev-list`/`git diff`), and emit a marker distinct from
        `STALE_REBASE_MISMATCH_MARKER` when the branch turns out to already
        be upstream — a patch-id mismatch caused by the branch being
        superseded, not by a genuine overlapping edit."""
        briefing = build_stale_rebase_briefing(
            entry=_entry(error=f"{CI_STALE_PREFIX} checks predate the current base"),
            repo_path="/work/api", test_command="pytest -x",
        )
        # Pre-rebase check: merge-tree against the target's tree.
        assert "git merge-tree --write-tree origin/main HEAD" in briefing
        assert "git rev-parse origin/main^{tree}" in briefing
        # Post-rebase check: no commits ahead, or an empty diff.
        assert "git rev-list origin/main..HEAD" in briefing
        assert "git diff origin/main HEAD" in briefing
        # The distinct marker, not the plain mismatch one, for this verdict.
        assert ALREADY_UPSTREAM_MARKER in briefing
        assert "already upstream" in briefing.lower()

    def test_includes_error_context(self) -> None:
        briefing = build_stale_rebase_briefing(
            entry=_entry(error=f"{CI_STALE_PREFIX} checks predate develop@abcd"),
            repo_path="/work/api", test_command=None,
        )
        assert f"{CI_STALE_PREFIX} checks predate develop@abcd" in briefing

    def test_no_test_command_falls_back(self) -> None:
        briefing = build_stale_rebase_briefing(
            entry=_entry(), repo_path="/work/api", test_command=None,
        )
        assert "no test command configured" in briefing


class TestStaleRebaseMismatchVerdictInText:
    def test_true_when_marker_present(self) -> None:
        assert stale_rebase_mismatch_verdict_in_text(
            f"STATUS: rebasing\nSTUCK: {STALE_REBASE_MISMATCH_MARKER} "
            "patch-id before abc123, after def456 differ"
        ) is True

    def test_false_when_absent(self) -> None:
        assert stale_rebase_mismatch_verdict_in_text("STATUS: pushed\n") is False
        assert stale_rebase_mismatch_verdict_in_text(None) is False
        assert stale_rebase_mismatch_verdict_in_text("") is False

    def test_false_for_ordinary_semantic_marker(self) -> None:
        assert stale_rebase_mismatch_verdict_in_text(
            "STUCK: coord:conflict=semantic src/foo.py:1-9 — contradictory"
        ) is False

    def test_false_for_already_upstream_marker(self) -> None:
        """#3462: the two markers are distinct verdicts about the same
        underlying patch-id difference — `stale_rebase_mismatch_verdict_
        in_text` must NOT also fire on `ALREADY_UPSTREAM_MARKER`."""
        assert stale_rebase_mismatch_verdict_in_text(
            f"STUCK: {ALREADY_UPSTREAM_MARKER} — merge-tree matches target, "
            "branch adds nothing"
        ) is False


class TestAlreadyUpstreamVerdictInText:
    def test_true_when_marker_present(self) -> None:
        assert already_upstream_verdict_in_text(
            f"STATUS: rebasing\nSTUCK: {ALREADY_UPSTREAM_MARKER} — merge-tree "
            "matches target, branch adds nothing"
        ) is True

    def test_false_when_absent(self) -> None:
        assert already_upstream_verdict_in_text("STATUS: pushed\n") is False
        assert already_upstream_verdict_in_text(None) is False
        assert already_upstream_verdict_in_text("") is False

    def test_false_for_stale_rebase_mismatch_verdict_in_text(self) -> None:
        """Detects the mismatch marker; already_upstream_verdict_in_text
        must not, since it's the twin verdict for the same log shape."""
        assert already_upstream_verdict_in_text(
            f"STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before abc123, "
            "after def456 differ"
        ) is False

    def test_false_for_ordinary_semantic_marker(self) -> None:
        assert already_upstream_verdict_in_text(
            "STUCK: coord:conflict=semantic src/foo.py:1-9 — contradictory"
        ) is False


# ── #4050: base-sync fix (a SEMANTIC conflict with the CI merge ref) ──────


class TestBuildBaseSyncFixBriefing:
    def test_contains_rebase_step_full_gate_set_and_mismatch_marker(self) -> None:
        briefing = build_base_sync_fix_briefing(
            entry=_entry(error="required check E0063 failing on the merge ref"),
            repo_path="/work/api", build_command="cargo build", test_command="pytest -x",
        )
        assert "git fetch origin" in briefing
        assert "git rebase origin/main" in briefing
        assert "git push --force-with-lease origin issue-1-fix" in briefing
        assert "cargo build" in briefing
        assert "pytest -x" in briefing
        assert BASE_SYNC_MISMATCH_MARKER in briefing

    def test_no_build_command_omits_it_but_keeps_test_command(self) -> None:
        briefing = build_base_sync_fix_briefing(
            entry=_entry(), repo_path="/work/api",
            build_command=None, test_command="pytest",
        )
        assert "cargo build" not in briefing
        assert "pytest" in briefing

    def test_no_test_command_falls_back(self) -> None:
        briefing = build_base_sync_fix_briefing(
            entry=_entry(), repo_path="/work/api",
            build_command=None, test_command=None,
        )
        assert "no test command configured" in briefing

    def test_includes_error_context(self) -> None:
        briefing = build_base_sync_fix_briefing(
            entry=_entry(error="E0063: missing field `loaded_row_start`"),
            repo_path="/work/api", build_command=None, test_command="pytest",
        )
        assert "E0063: missing field `loaded_row_start`" in briefing


class TestBaseSyncMismatchVerdictInText:
    def test_true_when_marker_present(self) -> None:
        assert base_sync_mismatch_verdict_in_text(
            f"STATUS: rebased\nSTUCK: {BASE_SYNC_MISMATCH_MARKER} — full gate "
            "set already passes on the rebased tree, nothing reproduces"
        ) is True

    def test_false_when_absent(self) -> None:
        assert base_sync_mismatch_verdict_in_text("STATUS: pushed\n") is False
        assert base_sync_mismatch_verdict_in_text(None) is False
        assert base_sync_mismatch_verdict_in_text("") is False

    def test_false_for_stale_rebase_mismatch_verdict(self) -> None:
        assert base_sync_mismatch_verdict_in_text(
            f"STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before abc123, "
            "after def456 differ"
        ) is False


# ── #3522: reword-commit (issue_resolution_closing_keyword_in_commit) ──────


class TestBuildRewordCommitBriefing:
    def test_contains_message_only_steps_and_fingerprint_checks(self) -> None:
        briefing = build_reword_commit_briefing(
            entry=_entry(
                error=(
                    "a commit message on this branch contains a closing "
                    "keyword for #1, but this PR is marked "
                    "`ISSUE_RESOLUTION: partial`"
                ),
            ),
            repo_path="/work/api",
            test_command="pytest -x",
        )
        assert "git fetch origin" in briefing
        assert "git push --force-with-lease origin issue-1-fix" in briefing
        assert "patch-id" in briefing.lower()
        assert "Refs" in briefing
        assert "#1" in briefing
        # Message-only: never a `git pull --rebase` (that's the content
        # rebase briefings' job) — this one uses `git rebase -i`/`reword`.
        assert "git rebase -i" in briefing or "git commit --amend" in briefing

    def test_refuses_to_guess_on_conflict_or_mismatch(self) -> None:
        briefing = build_reword_commit_briefing(
            entry=_entry(), repo_path="/work/api", test_command="pytest",
        )
        assert "DO NOT" in briefing or "do not" in briefing.lower()
        assert REWORD_MISMATCH_MARKER in briefing

    def test_includes_error_context(self) -> None:
        briefing = build_reword_commit_briefing(
            entry=_entry(error="Reason: ISSUE_RESOLUTION reword needed for #1"),
            repo_path="/work/api",
            test_command=None,
        )
        assert "ISSUE_RESOLUTION reword needed for #1" in briefing


class TestRewordMismatchVerdictInText:
    def test_true_when_marker_present(self) -> None:
        assert reword_mismatch_verdict_in_text(
            f"STATUS: rewording\nSTUCK: {REWORD_MISMATCH_MARKER} "
            "patch-id before abc123, after def456 differ"
        ) is True

    def test_false_when_absent(self) -> None:
        assert reword_mismatch_verdict_in_text("STATUS: pushed\n") is False
        assert reword_mismatch_verdict_in_text(None) is False
        assert reword_mismatch_verdict_in_text("") is False

    def test_false_for_ordinary_semantic_marker(self) -> None:
        assert reword_mismatch_verdict_in_text(
            "STUCK: coord:conflict=semantic src/foo.py:1-9 — contradictory"
        ) is False

    def test_false_for_stale_rebase_mismatch_marker(self) -> None:
        """Distinct verdicts for distinct dispatch kinds — must not
        cross-match."""
        assert reword_mismatch_verdict_in_text(
            f"STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before abc123, "
            "after def456 differ"
        ) is False


class TestDispatchRewordCommit:
    def test_uses_the_narrower_briefing_and_title(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3522: `reword_commit=True` sends the reword-commit system
        prompt/title, not the ordinary conflict-fix one — the worker gets
        narrower authorization (message-only, no content change)."""
        client = _FakeHTTPClient({"id": "fix-id-reword"})
        entry = _entry(
            error=(
                "a commit message on this branch contains a closing "
                "keyword for #1, but this PR is marked "
                "`ISSUE_RESOLUTION: partial`"
            ),
        )
        result = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", reword_commit=True,
        )
        assert result is not None
        assert result.issue_title.startswith(REWORD_COMMIT_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] != CONFLICT_FIX_SYSTEM_PROMPT
        assert "patch-id" in payload["briefing"].lower()

    def test_skips_the_sealed_author_branch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """The #3502 `ISSUE_RESOLUTION:` gate only ever fires for
        `CLOSES_ISSUE_TYPES` (today: `work`) entries, mutually exclusive
        with the sealed-path author types — but even if asked for one, the
        reword briefing (not the sealed-manifest one) must win."""
        client = _FakeHTTPClient({"id": "fix-id-reword-sealed"})
        entry = _entry(assignment_type="test-author")
        result = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", reword_commit=True,
        )
        assert result is not None
        assert result.issue_title.startswith(REWORD_COMMIT_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] != SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT

    def test_retry_cap_blocks_second_dispatch_on_recurrence(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Same retry-cap machinery as every other flavour: a second
        reword block recurring with the identical error after a prior
        conflict-fix attempt does not dispatch again — escalates instead."""
        board = Board()
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        entry = _entry()
        client = _FakeHTTPClient({"id": "would-not-fire"})
        result = dispatch_conflict_fix(
            entry, board, two_machine_config,
            http_client=client, reword_commit=True,
        )
        assert result is None
        assert client.calls == []

    def test_no_double_dispatch_while_one_is_already_active(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.active.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title=f"{REWORD_COMMIT_FIX_TITLE_PREFIX} Fix the thing",
            assignment_id="running-fix-1", status="running",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        entry = _entry()
        client = _FakeHTTPClient({"id": "would-not-fire"})
        result = dispatch_conflict_fix(
            entry, board, two_machine_config,
            http_client=client, prefer_machine="laptop", reword_commit=True,
        )
        assert result is None
        assert client.calls == []


# ── #4563: the mergeable pre-check every conflict-fix dispatcher consults ──


class TestDispatchRefusesAConfirmedMergeablePr:
    def test_mergeable_true_declines_the_ordinary_dispatch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Acceptance: a PR with `mergeable=yes` is never dispatched a
        conflict-fix — through the real `dispatch_conflict_fix` entry
        point, not just the standalone `may_dispatch_conflict_fix`
        predicate."""
        client = _FakeHTTPClient({"id": "would-not-fire"})
        decline_reason_out: list[str] = []
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", mergeable=True,
            decline_reason_out=decline_reason_out,
        )
        assert result is None
        assert client.calls == []
        assert decline_reason_out
        assert "mergeable" in decline_reason_out[0].lower()

    def test_mergeable_false_still_dispatches(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A confirmed real conflict (`mergeable=False`) is unaffected —
        the ordinary conflict-fix leg still runs."""
        client = _FakeHTTPClient({"id": "fix-mergeable-false"})
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", mergeable=False,
        )
        assert result is not None
        assert client.calls

    def test_mergeable_unknown_still_dispatches(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """`mergeable=None` (not yet known) fails open, same as every
        other caller that never passes the kwarg at all."""
        client = _FakeHTTPClient({"id": "fix-mergeable-none"})
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", mergeable=None,
        )
        assert result is not None
        assert client.calls

    def test_mergeable_true_does_not_gate_stale_rebase_dispatch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """`stale_rebase=True` addresses a stale CI read, not a content
        conflict — a confirmed-mergeable PR must not block it."""
        client = _FakeHTTPClient({"id": "fix-stale-rebase"})
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
            stale_rebase=True, mergeable=True,
        )
        assert result is not None
        assert client.calls


# ── #2555: sealed-author (test-author/mock-author) conflict resolution ─────


class TestBuildSealedManifestBriefing:
    def test_authorizes_manifest_yml_only(self) -> None:
        briefing = build_sealed_manifest_conflict_briefing(
            entry=_entry(assignment_type="test-author"),
            repo_path="/work/api",
            test_command="pytest -x",
        )
        assert "manifest.yml" in briefing
        assert "additively" in briefing.lower() or "additive" in briefing.lower()
        assert "git fetch origin" in briefing
        assert "git pull --rebase origin main" in briefing
        assert "git push --force-with-lease origin issue-1-fix" in briefing
        assert "pytest -x" in briefing

    def test_forbids_everything_else_under_sealed_tree(self) -> None:
        briefing = build_sealed_manifest_conflict_briefing(
            entry=_entry(assignment_type="mock-author"),
            repo_path="/work/api",
            test_command="pytest",
        )
        assert "test body" in briefing.lower()
        assert "contract.md" in briefing

    def test_names_the_sealed_scope_marker(self) -> None:
        briefing = build_sealed_manifest_conflict_briefing(
            entry=_entry(assignment_type="test-author"),
            repo_path="/work/api",
            test_command="pytest",
        )
        assert SEALED_SCOPE_STUCK_MARKER in briefing

    def test_no_test_command_falls_back(self) -> None:
        briefing = build_sealed_manifest_conflict_briefing(
            entry=_entry(assignment_type="test-author"),
            repo_path="/work/api",
            test_command=None,
        )
        assert "no test command configured" in briefing


class TestSealedScopeVerdictInText:
    def test_true_when_marker_present(self) -> None:
        assert sealed_scope_verdict_in_text(
            f"STATUS: rebasing\nSTUCK: {SEALED_SCOPE_STUCK_MARKER} "
            "tests/acceptance/ms-4/audit.rs:1-9 — test body conflict"
        ) is True

    def test_false_when_absent(self) -> None:
        assert sealed_scope_verdict_in_text("STATUS: pushed\n") is False
        assert sealed_scope_verdict_in_text(None) is False
        assert sealed_scope_verdict_in_text("") is False

    def test_false_for_ordinary_semantic_marker(self) -> None:
        """A plain `coord:conflict=semantic` verdict must NOT also read as a
        sealed-scope verdict — the two markers are deliberately distinct so
        the (not sealed-aware) semantic-escalation path never fires for a
        sealed-author entry's refusal."""
        assert sealed_scope_verdict_in_text(
            "STUCK: coord:conflict=semantic src/foo.py:1-9 — contradictory"
        ) is False


class TestSealedConflictIsManifestOnly:
    def test_true_for_single_manifest_file(self) -> None:
        assert sealed_conflict_is_manifest_only(
            ["tests/acceptance/ms-4/manifest.yml"]
        ) is True

    def test_true_for_multiple_milestone_manifests(self) -> None:
        assert sealed_conflict_is_manifest_only([
            "tests/acceptance/ms-4/manifest.yml",
            "tests/acceptance/ms-5/manifest.yml",
        ]) is True

    def test_false_when_any_file_is_not_manifest(self) -> None:
        assert sealed_conflict_is_manifest_only([
            "tests/acceptance/ms-4/manifest.yml",
            "tests/acceptance/ms-4/audit_test.rs",
        ]) is False

    def test_false_for_empty_list(self) -> None:
        assert sealed_conflict_is_manifest_only([]) is False

    def test_false_for_non_manifest_filename_ending_similarly(self) -> None:
        assert sealed_conflict_is_manifest_only(
            ["tests/acceptance/ms-4/other_manifest.yml"]
        ) is False

    def test_true_for_a_per_issue_fragment(self) -> None:
        """#2543: a manifest.d/<issue>.yml fragment is also a "manifest"
        file the sealed conflict-fix branch is authorized to touch."""
        assert sealed_conflict_is_manifest_only(
            ["tests/acceptance/ms-4/manifest.d/944.yml"]
        ) is True

    def test_true_for_fragment_alongside_legacy_manifest(self) -> None:
        assert sealed_conflict_is_manifest_only([
            "tests/acceptance/ms-4/manifest.yml",
            "tests/acceptance/ms-4/manifest.d/944.yml",
        ]) is True

    def test_false_for_a_non_manifest_file_inside_manifest_d(self) -> None:
        assert sealed_conflict_is_manifest_only(
            ["tests/acceptance/ms-4/manifest.d/README.md"]
        ) is False


class TestSealedConflictCouldTouchManifest:
    """#2555 review fix: the notify.py gate must key off "does a manifest.yml
    appear anywhere in the branch's whole diff", not "is the whole diff
    nothing but manifest.yml" — the latter rejects the realistic mixed
    shape (manifest.yml + a newly authored spec file) outright."""

    def test_true_for_single_manifest_file(self) -> None:
        assert sealed_conflict_could_touch_manifest(
            ["tests/acceptance/ms-4/manifest.yml"]
        ) is True

    def test_true_when_manifest_accompanied_by_other_sealed_files(self) -> None:
        """The realistic #132/#2555 shape: the branch's own diff also
        contains the spec file it authored alongside its manifest.yml
        edit — this must NOT be rejected as "not manifest-only"."""
        assert sealed_conflict_could_touch_manifest([
            "tests/acceptance/ms-4/manifest.yml",
            "tests/acceptance/ms-4/new_spec.rs",
        ]) is True

    def test_false_when_no_manifest_present(self) -> None:
        assert sealed_conflict_could_touch_manifest(
            ["tests/acceptance/ms-4/audit_test.rs"]
        ) is False

    def test_false_for_empty_list(self) -> None:
        assert sealed_conflict_could_touch_manifest([]) is False

    def test_false_for_non_manifest_filename_ending_similarly(self) -> None:
        assert sealed_conflict_could_touch_manifest(
            ["tests/acceptance/ms-4/other_manifest.yml"]
        ) is False

    def test_true_when_a_per_issue_fragment_is_present(self) -> None:
        """#2543: the common case going forward — a JIT slice's own diff
        plus its manifest.d/<issue>.yml fragment, no shared manifest.yml
        at all."""
        assert sealed_conflict_could_touch_manifest([
            "tests/acceptance/ms-4/manifest.d/944.yml",
            "tests/acceptance/ms-4/new_spec.rs",
        ]) is True


class TestDispatchSealedAuthorBranch:
    def test_test_author_entry_gets_sealed_briefing(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        client = _FakeHTTPClient({"id": "fix-sealed-1"})
        result = dispatch_conflict_fix(
            _entry(assignment_type="test-author"),
            Board(),
            two_machine_config,
            http_client=client,
            prefer_machine="laptop",
        )
        assert result is not None
        assert result.issue_title.startswith(SEALED_CONFLICT_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] == SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT
        assert "manifest.yml" in payload["briefing"]
        assert payload["issue_title"].startswith(SEALED_CONFLICT_FIX_TITLE_PREFIX)

    def test_mock_author_entry_gets_sealed_briefing(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        client = _FakeHTTPClient({"id": "fix-sealed-2"})
        result = dispatch_conflict_fix(
            _entry(assignment_type="mock-author"),
            Board(),
            two_machine_config,
            http_client=client,
            prefer_machine="laptop",
        )
        assert result is not None
        _, payload = client.calls[0]
        assert payload["system_prompt"] == SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT

    def test_plain_work_entry_keeps_ordinary_briefing(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A default `assignment_type="work"` entry must be unaffected by
        #2555 — it keeps the ordinary conflict-fix briefing, which is never
        authorized to touch tests/acceptance/**."""
        client = _FakeHTTPClient({"id": "fix-plain-1"})
        result = dispatch_conflict_fix(
            _entry(assignment_type="work"),
            Board(),
            two_machine_config,
            http_client=client,
            prefer_machine="laptop",
        )
        assert result is not None
        assert not result.issue_title.startswith(SEALED_CONFLICT_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] == CONFLICT_FIX_SYSTEM_PROMPT

    def test_default_entry_assignment_type_is_work(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """`QueuedMerge.assignment_type` defaults to "work" for entries
        enqueued before #1077 added the field — must not be mistaken for a
        sealed-author entry."""
        client = _FakeHTTPClient({"id": "fix-plain-2"})
        dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
        )
        _, payload = client.calls[0]
        assert payload["system_prompt"] == CONFLICT_FIX_SYSTEM_PROMPT

    def test_deny_commands_unchanged_for_sealed_branch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """gh and force-push stay denied for the sealed resolver too — the
        narrow authorization is only for editing manifest.yml, not for the
        harness-level command denials every conflict-fix worker gets."""
        client = _FakeHTTPClient({"id": "fix-sealed-3"})
        dispatch_conflict_fix(
            _entry(assignment_type="test-author"), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
        )
        _, payload = client.calls[0]
        deny = payload.get("deny_commands", [])
        assert "Bash(gh *)" in deny
        assert "Bash(git push --force *)" in deny

    def test_audit_row_flags_sealed_author(
        self, two_machine_config: Config, coord_db, monkeypatch, tmp_path,
    ) -> None:
        monkeypatch.setenv("COORD_CONFIG", str(tmp_path / "nonexistent.yml"))
        client = _FakeHTTPClient({"id": "fix-sealed-4"})
        result = dispatch_conflict_fix(
            _entry(assignment_type="mock-author"), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
        )
        assert result is not None
        row = coord_db.execute(
            "SELECT * FROM audit_log WHERE tier='operational'"
        ).fetchone()
        details = json.loads(row["details_json"])
        assert details["sealed_author"] is True


# ── Machine selection ───────────────────────────────────────────────────────


class TestPickMachine:
    def test_prefers_worker_machine_when_idle(self, two_machine_config: Config) -> None:
        board = Board()
        machine = pick_conflict_fix_machine(
            "api", board, two_machine_config, prefer_machine="laptop",
        )
        assert machine is not None
        assert machine.name == "laptop"

    def test_falls_back_to_idle_when_preferred_busy(
        self, two_machine_config: Config,
    ) -> None:
        board = Board()
        board.active.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=99, issue_title="x",
            status="running",
        ))
        machine = pick_conflict_fix_machine(
            "api", board, two_machine_config, prefer_machine="laptop",
        )
        assert machine is not None
        assert machine.name == "server"

    def test_returns_none_when_no_machine_handles_repo(self) -> None:
        cfg = Config(
            repos=[Repo(name="api", github="a/b")],
            machines=[Machine(name="m", host="h", repos=["other"])],
        )
        assert pick_conflict_fix_machine("api", Board(), cfg) is None

    def test_without_status_fetcher_a_dead_idle_machine_still_wins(
        self, two_machine_config: Config,
    ) -> None:
        """Pins down the OLD (pre-#3353) default behaviour as still intact:
        with no liveness signal supplied at all, "idle" is the only
        criterion — exactly like #3353's root cause on unfixed `main`. This
        is not the bug fix; it is the backward-compatibility half of it."""
        board = Board()
        board.active.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            status="running",
        ))
        machine = pick_conflict_fix_machine("api", board, two_machine_config)
        assert machine is not None
        assert machine.name == "server"


# ── #3353: liveness-aware machine selection ─────────────────────────────────


def _status_fetcher(reachable: set[str]):
    """Fake `status_fetcher`: online for every machine in *reachable*,
    unreachable (network timeout) for everyone else."""

    def _fetch(machine, timeout=None):  # noqa: ARG001 — matches fetch_status's shape
        if machine.name in reachable:
            return StatusResult(data={"assignments": []})
        return StatusResult(error="timeout")

    return _fetch


class TestLivenessAwareMachineSelection:
    """#3353: machine selection asked "is this machine busy?" and never "is
    it alive?" — a machine with zero `pending`/`running` assignments reads
    as idle regardless of whether its agent answers at all, so a box that
    had been down for 18 hours was picked AHEAD of a healthy one further
    down `coordinator.yml`'s machine list (root cause: the old picker's
    only exclusion was a `busy` set derived from board rows).

    Every test below fails against unfixed `main`: `pick_conflict_fix_machine`
    there has no `status_fetcher` parameter at all, and its fallback branch
    for "everyone busy" is `candidates[0]` — the config's declaration order
    — never anything liveness-derived.
    """

    def test_idle_but_unreachable_loses_to_busy_but_alive(
        self, two_machine_config: Config,
    ) -> None:
        """The exact #986 shape: the only repo-capable machines are (a)
        busy (laptop) and (b) unreachable (server, idle). Selection must
        not return the unreachable one."""
        board = Board()
        board.active.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            status="running",
        ))
        pick = select_conflict_fix_machine(
            "api", board, two_machine_config,
            status_fetcher=_status_fetcher({"laptop"}),
        )
        assert pick.machine is not None
        assert pick.machine.name == "laptop"

    def test_all_candidates_unreachable_is_distinguished_from_no_machine(
        self, two_machine_config: Config,
    ) -> None:
        """A capacity stall ("everyone's busy") and a liveness problem
        ("nobody answers") must not collapse into one ambiguous `None` —
        the caller needs to be able to tell them apart (#3353 item 4)."""
        pick = select_conflict_fix_machine(
            "api", Board(), two_machine_config,
            status_fetcher=_status_fetcher(set()),
        )
        assert pick.machine is None
        assert pick.reason == ALL_CANDIDATES_UNREACHABLE
        assert set(pick.unreachable) == {"laptop", "server"}

    def test_no_capable_machine_keeps_its_own_distinct_reason(self) -> None:
        cfg = Config(
            repos=[Repo(name="api", github="a/b")],
            machines=[Machine(name="m", host="h", repos=["other"])],
        )
        pick = select_conflict_fix_machine(
            "api", Board(), cfg, status_fetcher=_status_fetcher(set()),
        )
        assert pick.machine is None
        assert pick.reason == NO_MACHINE_CONFIGURED
        assert pick.reason != ALL_CANDIDATES_UNREACHABLE

    def test_preferred_machine_unreachable_falls_through_to_a_live_one(
        self, two_machine_config: Config,
    ) -> None:
        pick = select_conflict_fix_machine(
            "api", Board(), two_machine_config,
            prefer_machine="laptop",
            status_fetcher=_status_fetcher({"server"}),
        )
        assert pick.machine is not None
        assert pick.machine.name == "server"

    def test_a_flapping_unpolled_machine_is_not_treated_as_dead(
        self, two_machine_config: Config,
    ) -> None:
        """The mirror-image half of #3353: when no liveness signal is
        available at all (the "unknown"/flapping case — no `status_fetcher`
        opted in), a candidate must not be excluded as though it were
        confirmed dead. `select_conflict_fix_machine` without
        `status_fetcher` behaves exactly like the pre-#3353 picker: "idle"
        alone is enough."""
        board = Board()
        board.active.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            status="running",
        ))
        pick = select_conflict_fix_machine("api", board, two_machine_config)
        assert pick.machine is not None
        assert pick.machine.name == "server"
        assert pick.reason == ""


# ── #3599: cordon-aware machine selection ───────────────────────────────────
#
# This picker used to consult neither `paused_set()` nor the cordon store at
# all (see tests/test_release_roll_between_legs_2854.py's own history) — a
# mechanical-conflict rebase is NEW work for whichever machine it lands on,
# so unlike the review/fix/smoke pickers there was never a #2240 "tail of an
# in-flight leg" argument for exempting it from a release cordon to begin
# with.


class TestCordonAwareMachineSelection:
    def test_a_wholly_cordoned_fleet_waits_instead_of_picking_a_machine(
        self, two_machine_config: Config,
    ) -> None:
        from coord.machine_pause import local_set_cordon

        for name in ("laptop", "server"):
            local_set_cordon(name, target_version="0.5.598")

        pick = select_conflict_fix_machine("api", Board(), two_machine_config)
        assert pick.machine is None
        assert pick.reason == ALL_CANDIDATES_PAUSED
        assert pick.reason != ALL_CANDIDATES_UNREACHABLE, (
            "a cordon is a bounded, self-clearing wait, not an agent/"
            "network problem — the two must stay distinguishable"
        )

    def test_a_partially_cordoned_fleet_routes_to_the_uncordoned_host(
        self, two_machine_config: Config,
    ) -> None:
        from coord.machine_pause import local_set_cordon

        local_set_cordon("laptop", target_version="0.5.598")

        pick = select_conflict_fix_machine(
            "api", Board(), two_machine_config, prefer_machine="laptop",
        )
        assert pick.machine is not None
        assert pick.machine.name == "server"

    def test_an_explicit_pause_is_reported_under_the_same_reason_as_a_cordon(
        self, two_machine_config: Config,
    ) -> None:
        from coord.machine_pause import local_pause

        for name in ("laptop", "server"):
            local_pause(name)

        pick = select_conflict_fix_machine("api", Board(), two_machine_config)
        assert pick.machine is None
        assert pick.reason == ALL_CANDIDATES_PAUSED

    def test_a_cordoned_machine_is_filtered_out_before_the_busy_fallback(
        self, two_machine_config: Config,
    ) -> None:
        """Pre-#3599, "no liveness signal at all" fell all the way back to
        `candidates[0]` (config order) even if that machine was busy. A
        cordoned machine must never be reachable through that fallback
        either — it is removed from `candidates` entirely, before busy/
        liveness ranking ever runs."""
        from coord.machine_pause import local_set_cordon

        local_set_cordon("laptop", target_version="0.5.598")
        board = Board()
        board.active.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            status="running",
        ))

        pick = select_conflict_fix_machine("api", board, two_machine_config)
        assert pick.machine is not None
        assert pick.machine.name == "server", (
            "server is busy but not cordoned — it must still be preferred "
            "over the cordoned laptop, even though laptop is idle"
        )


# ── Dispatch ────────────────────────────────────────────────────────────────


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


class _FakeHTTPClient:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, *, json: dict, timeout: float) -> _FakeHTTPResponse:
        self.calls.append((url, json))
        return _FakeHTTPResponse(self._payload)


class TestDispatch:
    def test_appends_to_board_and_sends_payload(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        client = _FakeHTTPClient({"id": "fix-id-1"})
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=client, prefer_machine="laptop", now=99.0,
        )
        assert result is not None
        assert result.type == "conflict-fix"
        assert result.machine_name == "laptop"
        assert result.branch == "issue-1-fix"
        assert result.review_of_assignment_id == "abc123"
        assert result.dispatched_at == 99.0
        assert board.active == [result]

        assert len(client.calls) == 1
        url, payload = client.calls[0]
        assert "laptop.tail" in url
        assert payload["type"] == "conflict-fix"
        assert payload["system_prompt"] == CONFLICT_FIX_SYSTEM_PROMPT
        assert payload["review_target"] == "issue-1-fix"
        # #1694: `branch` must carry the repo's real default/merge-target
        # branch (`entry.target_branch`), NOT the work branch — otherwise it
        # is indistinguishable from `target_branch` below and Part A/B's
        # `branch == default_branch` short-circuit silently no-ops.
        assert payload["branch"] == "main"
        assert payload["target_branch"] == "issue-1-fix"
        assert payload["repo_path"] == "/work/api"

    def test_stamps_dispatch_head_sha_anchor_on_stored_assignment_only(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3871: the dispatched Assignment's STORED briefing must carry
        the pre-dispatch branch HEAD SHA, round-tripping through
        `dispatched_branch_head_sha` exactly as the real completion hook
        (`coord.reconcile.on_conflict_fix_done`) reads it back — and the
        briefing actually SENT to the worker (`payload["briefing"]`) must
        stay byte-for-byte unmodified, since the worker is never told
        about this anchor."""
        from coord.conflict_fix import dispatched_branch_head_sha

        entry = _entry()
        entry.branch_head_sha = "abc123"
        client = _FakeHTTPClient({"id": "fix-id-2"})

        result = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
        )

        assert result is not None
        assert dispatched_branch_head_sha(result.briefing) == "abc123"

        _, payload = client.calls[0]
        assert payload["briefing"] == result.briefing.split(
            "\n\nConflict-fix dispatch anchor",
        )[0]
        assert "Conflict-fix dispatch anchor" not in payload["briefing"]

    def test_dispatch_head_sha_anchor_unknown_when_branch_head_sha_unset(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A dispatch with no live SHA available at dispatch time (the
        common case for every reconcile-dispatched conflict-fix, since
        `QueuedMerge.branch_head_sha` is transient and only backfilled in
        `coord.merge_queue.process()`) stamps the literal `unknown`
        placeholder, which `dispatched_branch_head_sha` must treat as "no
        anchor" rather than a real SHA."""
        from coord.conflict_fix import dispatched_branch_head_sha

        entry = _entry()
        assert entry.branch_head_sha is None

        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=_FakeHTTPClient({"id": "fix-id-3"}),
            prefer_machine="laptop",
        )

        assert result is not None
        assert dispatched_branch_head_sha(result.briefing) is None

    def test_returns_none_if_already_in_flight(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.active.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="running",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
        )
        assert result is None

    def test_returns_none_when_http_fails(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        import httpx

        class _Failing:
            def post(self, url, *, json, timeout):
                raise httpx.ConnectError("offline")

        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config, http_client=_Failing(),
        )
        assert result is None

    def test_post_failure_after_a_successful_pick_reports_the_machine(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3353 review (round 2): the "flapping machine" the issue's
        Second half warns about — `laptop` passes its live probe during
        selection and then refuses the `/assign` POST moments later.

        `machine_pick_out` used to be appended to ONLY in the "no machine"
        and "no repo_path" branches, so a POST failure left it EMPTY and
        `coord merge`'s decline message read "no repo config matches this
        repo, or dispatch was declined before machine selection ran" —
        precisely backwards: selection ran and picked a machine. Fails
        against the previous round's code, where `pick_out == []` here.
        """
        import httpx

        class _Failing:
            def post(self, url, *, json, timeout):
                raise httpx.ConnectError("connection reset")

        pick_out: list = []
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=_Failing(),
            prefer_machine="laptop",
            status_fetcher=_status_fetcher({"laptop", "server"}),
            machine_pick_out=pick_out,
        )
        assert result is None
        assert len(pick_out) == 1, (
            "a POST failure after a successful pick reported no pick at all "
            "— the caller can only say 'selection never ran', which is wrong"
        )
        assert pick_out[0].reason == ASSIGN_POST_FAILED
        # The machine that actually refused is still attached, so the
        # caller can name it rather than describing a config problem.
        assert pick_out[0].machine is not None
        assert pick_out[0].machine.name == "laptop"

    def test_successful_dispatch_leaves_the_pick_sink_untouched(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """The sink is a DECLINE channel — a dispatch that actually landed
        must not append anything, or a caller reading it would report a
        failure reason for a success."""
        pick_out: list = []
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=_FakeHTTPClient({"id": "fix-ok-1"}),
            prefer_machine="laptop",
            status_fetcher=_status_fetcher({"laptop"}),
            machine_pick_out=pick_out,
        )
        assert result is not None
        assert pick_out == []

    def test_declined_dispatch_leaves_a_durable_audit_trace(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3353 item 3: the #986 regression — a conflict-fix that could
        not be dispatched used to leave NO assignment row, NO retry-cap
        consumption, and one ambiguous caller-side `click.echo` as its only
        trace, indistinguishable from "already in flight". This asserts the
        durable half directly: with every candidate confirmed unreachable,
        `dispatch_conflict_fix` must still write a greppable audit row
        naming the real reason, entirely independent of whichever of its
        several call sites triggered it."""
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            prefer_machine="laptop",
            status_fetcher=_status_fetcher(set()),
        )
        assert result is None

        row = coord_db.execute(
            "SELECT * FROM audit_log WHERE event_type='conflict_fix_dispatch_declined'"
        ).fetchone()
        assert row is not None, (
            "a declined conflict-fix dispatch left no audit trace at all — "
            "the exact #986 silent-failure shape"
        )
        details = json.loads(row["details_json"])
        assert details["reason"] == ALL_CANDIDATES_UNREACHABLE
        assert set(details["unreachable"]) == {"laptop", "server"}
        # Distinguishable from the retry-cap ("already in flight") outcome,
        # which is a totally different `event_type` (`conflict_human_required`,
        # `reason="retry_cap"`, written by the CALLER in
        # `coord/commands/merge.py`, not by this function) — never the same
        # row shape as a genuine machine-liveness problem.
        assert row["event_type"] != "conflict_human_required"

    def test_missing_repo_path_also_leaves_a_durable_audit_trace(
        self, repo: Repo, coord_db,
    ) -> None:
        """#3353 review (round 3): the "picked machine has no `repo_paths`
        entry for this repo" decline used to leave `pick.reason == ""`, so
        `_record_conflict_fix_machine_failure`'s `if pick.reason:` guard
        skipped it — the ONE decline shape still producing no durable
        trace at all, i.e. the silent failure item 3 exists to kill,
        surviving in a config-error branch. Fails against the round-2
        commit, where the audit table stays empty here."""
        from coord.conflict_fix import NO_REPO_PATH_CONFIGURED

        cfg = Config(
            repos=[repo],
            machines=[
                # Declares the repo under `repos:` but has no `repo_paths`
                # entry for it — a real `coordinator.yml` mismatch shape.
                Machine(name="laptop", host="laptop.tail", repos=["api"]),
            ],
            reviews=ReviewsConfig(enabled=True, auto_dispatch=False),
        )
        pick_out: list = []
        result = dispatch_conflict_fix(
            _entry(), Board(), cfg,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            prefer_machine="laptop",
            status_fetcher=_status_fetcher({"laptop"}),
            machine_pick_out=pick_out,
        )
        assert result is None

        row = coord_db.execute(
            "SELECT * FROM audit_log WHERE event_type='conflict_fix_dispatch_declined'"
        ).fetchone()
        assert row is not None, (
            "a conflict-fix declined for a missing repo_path left no audit "
            "trace — the same silent-failure shape as #986, via a config error"
        )
        assert json.loads(row["details_json"])["reason"] == NO_REPO_PATH_CONFIGURED
        # And the caller-facing reason names the machine and the real cause.
        assert pick_out[0].reason == NO_REPO_PATH_CONFIGURED
        detail = describe_conflict_fix_decline(pick_out)
        assert "repo_path" in detail
        assert "laptop" in detail

    def test_reachable_machine_present_dispatches_normally_with_status_fetcher(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Opting into liveness-checking must not regress the ordinary
        successful-dispatch path when a candidate IS reachable."""
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=_FakeHTTPClient({"id": "fix-live-1"}),
            prefer_machine="laptop",
            status_fetcher=_status_fetcher({"laptop"}),
        )
        assert result is not None
        assert result.machine_name == "laptop"
        assert coord_db.execute(
            "SELECT * FROM audit_log WHERE event_type='conflict_fix_dispatch_declined'"
        ).fetchone() is None

    def test_payload_includes_deny_commands(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """gh and force-push must be in the dispatch payload's deny_commands.

        Regression test for review of #243: CLAUDE.md claims `gh` is denied
        for conflict-fix workers but the payload had no deny_commands key.
        Enforcement was prompt-only; now it's enforced by the agent harness.
        """
        client = _FakeHTTPClient({"id": "fix-id-deny"})
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
        )
        assert result is not None
        _, payload = client.calls[0]
        deny = payload.get("deny_commands", [])
        assert "Bash(gh *)" in deny
        assert "Bash(git push --force *)" in deny
        assert "Bash(git push -f *)" in deny

    def test_payload_deny_commands_merge_with_repo_config(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Repo-level worker_permissions.deny entries are preserved alongside
        the conflict-fix-specific deny patterns (no clobbering)."""
        from coord.models import WorkerPermissionsConfig
        cfg = two_machine_config
        cfg.repos[0].worker_permissions = WorkerPermissionsConfig(
            deny=["Bash(rm -rf *)", "Bash(curl *)"],
        )
        client = _FakeHTTPClient({"id": "fix-id-merge"})
        dispatch_conflict_fix(
            _entry(), Board(), cfg, http_client=client, prefer_machine="laptop",
        )
        _, payload = client.calls[0]
        deny = payload["deny_commands"]
        assert "Bash(rm -rf *)" in deny
        assert "Bash(curl *)" in deny
        assert "Bash(gh *)" in deny
        assert "Bash(git push --force *)" in deny
        # Dedup: no repeats even if repo config happened to include one.
        assert len(deny) == len(set(deny))

    def test_payload_pins_target_branch_to_original(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#277: the dispatch payload must set ``target_branch`` to the
        original branch so the agent checks out that branch instead of
        deriving an orphan slug from ``[conflict-fix] <title>``."""
        client = _FakeHTTPClient({"id": "fix-id-tb"})
        dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
        )
        _, payload = client.calls[0]
        assert payload.get("target_branch") == _entry().branch

    def test_retry_cap_blocks_second_dispatch_when_prior_failed(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A conflict-fix in ``board.completed`` with status "failed" blocks a
        second dispatch — the retry cap is consumed by a genuine failure.

        (The original test used status="done", which #784 changed: a successful
        rebase should NOT consume the cap so a re-conflict gets another attempt.)
        """
        board = Board()
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        client = _FakeHTTPClient({"id": "would-not-fire"})
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config, http_client=client,
        )
        assert result is None
        assert client.calls == [], "HTTP should not be called when retry cap hit"

    def test_dispatch_writes_operational_audit_row(
        self, two_machine_config: Config, coord_db, monkeypatch, tmp_path,
    ) -> None:
        """#1038: a successful dispatch writes an operational-tier row
        (actor="daemon") alongside the business-tier "dispatched" row
        `record_dispatched_assignment` already writes regardless of caller."""
        monkeypatch.setenv("COORD_CONFIG", str(tmp_path / "nonexistent.yml"))
        board = Board()
        client = _FakeHTTPClient({"id": "fix-id-audit"})
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=client, prefer_machine="laptop",
        )
        assert result is not None

        op_rows = coord_db.execute(
            "SELECT * FROM audit_log WHERE tier='operational'"
        ).fetchall()
        assert len(op_rows) == 1
        assert op_rows[0]["category"] == "merge"
        assert op_rows[0]["event_type"] == "conflict_fix_dispatched"
        assert op_rows[0]["actor"] == "daemon"
        assert op_rows[0]["repo"] == "api"
        assert op_rows[0]["issue"] == 1
        assert op_rows[0]["assignment_id"] == result.assignment_id
        assert op_rows[0]["machine"] == "laptop"

        business_rows = coord_db.execute(
            "SELECT * FROM audit_log WHERE tier='business' AND category='dispatch'"
        ).fetchall()
        assert len(business_rows) == 1
        assert business_rows[0]["actor"] == "coordinator"

    def test_retry_cap_not_consumed_by_successful_fix(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A conflict-fix that completed successfully (status="done") must NOT
        block a second dispatch.

        #784: a successful rebase can be followed by a new conflict if other PRs
        merged in the meantime; that re-conflict deserves a fresh fix attempt.
        Only genuine failures (failed / advisory) consume the one-per-entry cap.
        """
        board = Board()
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="done",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        client = _FakeHTTPClient({"id": "fresh-fix"})
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config, http_client=client,
            prefer_machine="laptop",
        )
        assert result is not None, (
            "a successful prior fix must NOT block a new dispatch on re-conflict"
        )
        assert len(client.calls) == 1, "HTTP should have been called"

    def test_retry_cap_blocks_when_done_fix_precedes_identical_error(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#2475: a `done` conflict-fix that is immediately followed by the
        SAME merge failure text must consume the retry cap — the worker
        found nothing to rebase (no real content conflict), so a second
        dispatch would just repeat the same no-op forever (#2009's 38-turn
        thrash)."""
        board = Board()
        first_client = _FakeHTTPClient({"id": "prev-fix"})
        first = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=first_client, prefer_machine="laptop",
        )
        assert first is not None
        # Simulate the worker finishing successfully and the merge queue
        # retrying — same entry, same error (nothing was actually fixed).
        board.active.remove(first)
        first.status = "done"
        board.completed.append(first)

        second_client = _FakeHTTPClient({"id": "would-not-fire"})
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=second_client, prefer_machine="laptop",
        )
        assert result is None
        assert second_client.calls == [], (
            "HTTP should not be called when the identical failure recurs "
            "after a done conflict-fix"
        )

    def test_stale_rebase_uses_the_narrower_briefing_and_title(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#3349: `stale_rebase=True` sends the stale-rebase system prompt/
        title, not the ordinary conflict-fix one — the worker gets narrower
        authorization (pure rebase only, no conflict resolution)."""
        client = _FakeHTTPClient({"id": "fix-id-stale"})
        entry = _entry(error=f"{CI_STALE_PREFIX} checks predate the current base")
        result = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", stale_rebase=True,
        )
        assert result is not None
        assert result.issue_title.startswith(STALE_REBASE_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] != CONFLICT_FIX_SYSTEM_PROMPT
        assert "patch-id" in payload["briefing"].lower()

    def test_stale_rebase_skips_the_sealed_author_branch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A `checks_stale` block on a sealed-author (test-author/mock-author)
        row still gets the stale-rebase briefing, not the sealed-manifest
        one — a pure, content-preserving rebase can never violate the
        sealed-path rule (it makes no content changes at all when it
        succeeds), so there is nothing to special-case here."""
        client = _FakeHTTPClient({"id": "fix-id-stale-sealed"})
        entry = _entry(
            error=f"{CI_STALE_PREFIX} checks predate the current base",
            assignment_type="test-author",
        )
        result = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", stale_rebase=True,
        )
        assert result is not None
        assert result.issue_title.startswith(STALE_REBASE_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] != SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT

    def test_stale_rebase_retry_cap_blocks_second_dispatch_on_recurrence(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Same retry-cap machinery as the mechanical path: a second
        staleness block recurring with the identical error after a prior
        conflict-fix attempt does not dispatch again."""
        board = Board()
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        entry = _entry(error=f"{CI_STALE_PREFIX} checks predate the current base")
        client = _FakeHTTPClient({"id": "would-not-fire"})
        result = dispatch_conflict_fix(
            entry, board, two_machine_config,
            http_client=client, stale_rebase=True,
        )
        assert result is None
        assert client.calls == []

    def test_base_sync_fix_uses_the_base_sync_briefing_and_title(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """#4050: `base_sync_fix=True` sends the base-sync-fix system
        prompt/title, not the ordinary conflict-fix one -- the worker is
        told to rebase and fix exactly the breakage the base's move
        introduced, nothing broader."""
        client = _FakeHTTPClient({"id": "fix-id-base-sync"})
        entry = _entry(error="required check E0063 failing on the merge ref")
        result = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", base_sync_fix=True,
        )
        assert result is not None
        assert result.type == "conflict-fix"
        assert result.issue_title.startswith(BASE_SYNC_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] == BASE_SYNC_FIX_SYSTEM_PROMPT
        assert BASE_SYNC_MISMATCH_MARKER in payload["briefing"]
        assert "pytest" in payload["briefing"]

    def test_base_sync_fix_skips_the_sealed_author_branch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A sealed-author (test-author/mock-author) row still gets the
        base-sync-fix briefing, not the sealed-manifest one -- #4050's
        shape has nothing to do with a manifest.yml collision."""
        client = _FakeHTTPClient({"id": "fix-id-base-sync-sealed"})
        entry = _entry(assignment_type="test-author")
        result = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop", base_sync_fix=True,
        )
        assert result is not None
        assert result.issue_title.startswith(BASE_SYNC_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] != SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT

    def test_base_sync_fix_retry_cap_blocks_second_dispatch_on_recurrence(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Same retry-cap machinery as every other conflict-fix flavour: a
        base-sync fix that recurs against the identical error after a
        prior attempt does not dispatch again."""
        board = Board()
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        entry = _entry(error="required check E0063 failing on the merge ref")
        client = _FakeHTTPClient({"id": "would-not-fire"})
        result = dispatch_conflict_fix(
            entry, board, two_machine_config,
            http_client=client, base_sync_fix=True,
        )
        assert result is None
        assert client.calls == []


class TestDescribeConflictFixDeclineEarlyReturns:
    """#4520: `describe_conflict_fix_decline` used to render ONE ambiguous
    string ("no repo config matches this repo, or dispatch was declined
    before machine selection ran") for every early return in
    `dispatch_conflict_fix` that happens BEFORE machine selection ever
    runs. These assert each early-return path now reports a reason that
    actually NAMES that path, via the new `decline_reason_out` sink — and
    that none of them fall back to the old combined string.
    """

    _AMBIGUOUS_STRING = (
        "no repo config matches this repo, or dispatch was declined "
        "before machine selection ran"
    )

    def test_already_in_flight_names_the_assignment(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.active.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="running",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        decline_reason_out: list = []
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            decline_reason_out=decline_reason_out,
        )
        assert result is None
        detail = describe_conflict_fix_decline([], decline_reason_out)
        assert detail == "conflict-fix prev-fix already in flight"
        assert self._AMBIGUOUS_STRING not in detail

        row = coord_db.execute(
            "SELECT * FROM audit_log WHERE event_type='conflict_fix_dispatch_declined'"
        ).fetchone()
        assert row is not None, (
            "an already-in-flight decline left no audit trace — the exact "
            "#986 silent-failure shape this event type exists to close"
        )
        assert json.loads(row["details_json"])["reason"] == detail

    def test_retry_cap_reached_names_the_retry_cap(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        decline_reason_out: list = []
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            decline_reason_out=decline_reason_out,
        )
        assert result is None
        detail = describe_conflict_fix_decline([], decline_reason_out)
        assert detail == "retry cap reached (1/1)"
        assert self._AMBIGUOUS_STRING not in detail

        row = coord_db.execute(
            "SELECT * FROM audit_log WHERE event_type='conflict_fix_dispatch_declined'"
        ).fetchone()
        assert row is not None
        assert json.loads(row["details_json"])["reason"] == detail

    def test_no_repos_entry_names_the_repo(self, coord_db) -> None:
        cfg = Config(
            repos=[],
            machines=[Machine(name="laptop", host="laptop.tail", repos=["api"])],
            reviews=ReviewsConfig(enabled=True, auto_dispatch=False),
        )
        decline_reason_out: list = []
        result = dispatch_conflict_fix(
            _entry(), Board(), cfg,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            decline_reason_out=decline_reason_out,
        )
        assert result is None
        detail = describe_conflict_fix_decline([], decline_reason_out)
        assert detail == "no repos: entry for api"
        assert self._AMBIGUOUS_STRING not in detail

        row = coord_db.execute(
            "SELECT * FROM audit_log WHERE event_type='conflict_fix_dispatch_declined'"
        ).fetchone()
        assert row is not None
        assert json.loads(row["details_json"])["reason"] == detail

    def test_semantic_already_in_flight_names_the_assignment(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        board = Board()
        board.active.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-semantic", status="pending",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        decline_reason_out: list = []
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            semantic=True,
            decline_reason_out=decline_reason_out,
        )
        assert result is None
        detail = describe_conflict_fix_decline([], decline_reason_out)
        assert detail == "conflict-fix prev-semantic already in flight"
        assert self._AMBIGUOUS_STRING not in detail

    def test_semantic_escalation_already_spent_names_the_retry_cap(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.conflict_fix import SEMANTIC_FIX_TITLE_PREFIX

        board = Board()
        board.completed.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1,
            issue_title=f"{SEMANTIC_FIX_TITLE_PREFIX} x",
            assignment_id="prev-semantic", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        decline_reason_out: list = []
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            semantic=True,
            decline_reason_out=decline_reason_out,
        )
        assert result is None
        detail = describe_conflict_fix_decline([], decline_reason_out)
        assert detail.startswith("retry cap reached (1/1)")
        assert self._AMBIGUOUS_STRING not in detail

    def test_rework_guard_decline_names_the_live_reason_not_the_ambiguous_string(
        self, two_machine_config: Config, coord_db, monkeypatch,
    ) -> None:
        """The #4133 rework guard (`may_dispatch_rework`) is a FIFTH early
        return the same ambiguity bug covered — most commonly triggered by
        exactly the #4520 shape (the PR already merged or closed). It
        already carries its own specific, live-derived reason string; this
        asserts that string reaches the caller through `decline_reason_out`
        too, rather than being discarded in favour of the generic one.
        """
        monkeypatch.setattr(
            "coord.drive_queue.may_dispatch_rework",
            lambda *a, **k: (False, "api#1: PR for branch 'issue-1-fix' is "
                              "already merged or closed — refusing "
                              "conflict_fix dispatch"),
        )
        decline_reason_out: list = []
        result = dispatch_conflict_fix(
            _entry(), Board(), two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            decline_reason_out=decline_reason_out,
        )
        assert result is None
        detail = describe_conflict_fix_decline([], decline_reason_out)
        assert "already merged or closed" in detail
        assert self._AMBIGUOUS_STRING not in detail

    def test_old_callers_with_no_decline_reason_out_keep_the_old_wording(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """A caller that has not been migrated to pass `decline_reason_out`
        (every pre-#4520 call site) must see EXACTLY the pre-#4520 fallback
        — this change is additive, not a behaviour change for callers that
        don't opt in."""
        board = Board()
        board.active.append(Assignment(
            machine_name="server", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="prev-fix", status="running",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        pick_out: list = []
        result = dispatch_conflict_fix(
            _entry(), board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "would-not-fire"}),
            machine_pick_out=pick_out,
        )
        assert result is None
        assert pick_out == []
        assert describe_conflict_fix_decline(pick_out) == self._AMBIGUOUS_STRING


class TestAfterStaleRebaseMismatchEscalation:
    """#3444: a `stale-rebase-mismatch` verdict must escalate to the
    ORDINARY conflict-fix path — `dispatch_conflict_fix(...,
    after_stale_rebase_mismatch=True)` — not straight to HUMAN_REQUIRED.
    That flag changes nothing about the dispatched briefing/title (same as
    the plain `else` branch) — it only carves the just-failed stale-rebase
    attempt out of the retry cap, since that attempt never even tried a
    mechanical resolution.
    """

    def test_sends_the_ordinary_briefing_and_title(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        client = _FakeHTTPClient({"id": "fix-id-ordinary-after-mismatch"})
        entry = _entry(error=f"{CI_STALE_PREFIX} checks predate the current base")
        result = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
            after_stale_rebase_mismatch=True,
        )
        assert result is not None
        assert not result.issue_title.startswith(STALE_REBASE_FIX_TITLE_PREFIX)
        assert result.issue_title.startswith("[conflict-fix]")
        _, payload = client.calls[0]
        assert payload["system_prompt"] == CONFLICT_FIX_SYSTEM_PROMPT

    def test_a_failed_stale_rebase_attempt_does_not_consume_the_cap(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """The just-finished stale-rebase attempt is recorded on the board
        as a `[stale-rebase]`-titled conflict-fix row whose dispatch-time
        `Reason:` line is the SAME `entry.error` this escalation call
        carries (both dispatches read straight off `entry.error`) — without
        `ignore_stale_rebase_attempts`, the #2475 identical-error check
        would misread that as a recurring, already-failed mechanical
        attempt and block this escalation before it ever tries."""
        board = Board()
        error = f"{CI_STALE_PREFIX} checks predate the current base"
        board.completed.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title=f"{STALE_REBASE_FIX_TITLE_PREFIX} Fix the thing",
            assignment_id="stale-fix-1", status="done",
            type="conflict-fix", review_of_assignment_id="abc123",
            briefing=f"# Stale-CI rebase\nReason: {error}\n",
        ))
        entry = _entry(error=error)
        client = _FakeHTTPClient({"id": "fix-id-escalated"})
        result = dispatch_conflict_fix(
            entry, board, two_machine_config,
            http_client=client, prefer_machine="laptop",
            after_stale_rebase_mismatch=True,
        )
        assert result is not None
        assert len(client.calls) == 1

    def test_a_prior_ordinary_conflict_fix_failure_still_blocks(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """The carve-out is narrow: only stale-rebase-titled rows are
        ignored. A genuinely failed ORDINARY conflict-fix attempt for the
        same entry still consumes the cap exactly like any other retry."""
        board = Board()
        board.completed.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="[conflict-fix] Fix the thing",
            assignment_id="ordinary-fix-1", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        entry = _entry()
        client = _FakeHTTPClient({"id": "would-not-fire"})
        result = dispatch_conflict_fix(
            entry, board, two_machine_config,
            http_client=client, prefer_machine="laptop",
            after_stale_rebase_mismatch=True,
        )
        assert result is None
        assert client.calls == []

    def test_no_double_dispatch_while_a_conflict_fix_is_already_active(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """Acceptance: no double-dispatch while one is active, regardless
        of which flavor is running."""
        board = Board()
        board.active.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=1,
            issue_title="[conflict-fix] Fix the thing",
            assignment_id="running-fix-1", status="running",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        entry = _entry()
        client = _FakeHTTPClient({"id": "would-not-fire"})
        result = dispatch_conflict_fix(
            entry, board, two_machine_config,
            http_client=client, prefer_machine="laptop",
            after_stale_rebase_mismatch=True,
        )
        assert result is None
        assert client.calls == []


class TestHasPriorConflictFixIgnoresStaleRebaseAttempts:
    """Direct coverage of `has_prior_conflict_fix`'s
    `ignore_stale_rebase_attempts` carve-out (#3444)."""

    def test_failed_stale_rebase_row_ignored_when_flag_set(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1,
            issue_title=f"{STALE_REBASE_FIX_TITLE_PREFIX} x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="failed",
        ))
        assert has_prior_conflict_fix(
            board, "abc123", ignore_stale_rebase_attempts=True,
        ) is False

    def test_failed_stale_rebase_row_still_counts_by_default(self) -> None:
        """Every OTHER caller (default `ignore_stale_rebase_attempts=False`)
        is byte-for-byte unaffected."""
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1,
            issue_title=f"{STALE_REBASE_FIX_TITLE_PREFIX} x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="failed",
        ))
        assert has_prior_conflict_fix(board, "abc123") is True

    def test_failed_ordinary_row_still_counts_even_with_flag_set(self) -> None:
        """The carve-out is narrow: it names the stale-rebase title prefix
        specifically, not "any prior conflict-fix"."""
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1,
            issue_title="[conflict-fix] x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="failed",
        ))
        assert has_prior_conflict_fix(
            board, "abc123", ignore_stale_rebase_attempts=True,
        ) is True


class TestSemanticEscalationDisabled:
    """#2566: the predicate that lets HUMAN_REQUIRED messaging say *why*
    the tier-2 semantic escalation didn't run, rather than reading as
    though it ran and failed."""

    def test_true_when_config_is_none(self) -> None:
        """No config means no pipeline to check — treat escalation as
        unavailable, matching `_try_semantic_escalation`'s own treatment
        of a missing config/pipeline as "cannot escalate" (#2566 review:
        the two fallbacks must agree)."""
        from coord.conflict_fix import semantic_escalation_disabled
        assert semantic_escalation_disabled(None) is True

    def test_true_on_default_config(self, two_machine_config: Config) -> None:
        """`escalate_semantic_conflicts` defaults False (#1291 ships dark)."""
        from coord.conflict_fix import semantic_escalation_disabled
        assert semantic_escalation_disabled(two_machine_config) is True

    def test_false_when_flag_is_on(self, repo: Repo) -> None:
        from coord.conflict_fix import semantic_escalation_disabled
        cfg = Config(
            repos=[repo],
            machines=[Machine(
                name="laptop", host="laptop.tail",
                repos=["api"], repo_paths={"api": "/work/api"},
            )],
            reviews=ReviewsConfig(enabled=True, auto_dispatch=False),
            pipeline=PipelineConfig(escalate_semantic_conflicts=True),
        )
        assert semantic_escalation_disabled(cfg) is False


class TestHasPriorConflictFix:
    """Cover the retry-cap predicate directly so the cli.py guard is exercised."""

    def test_false_on_empty_board(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        assert has_prior_conflict_fix(Board(), "abc123") is False

    def test_false_when_assignment_id_is_none(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        assert has_prior_conflict_fix(Board(), None) is False

    def test_true_when_active_has_matching_conflict_fix(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.active.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1, issue_title="x",
            type="conflict-fix", review_of_assignment_id="abc123",
        ))
        assert has_prior_conflict_fix(board, "abc123") is True

    def test_true_when_completed_has_failed_conflict_fix(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1, issue_title="x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="failed",
        ))
        assert has_prior_conflict_fix(board, "abc123") is True

    def test_false_when_completed_has_successful_conflict_fix(self) -> None:
        """#784: a done (successful) fix does not block a second attempt."""
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1, issue_title="x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="done",
        ))
        assert has_prior_conflict_fix(board, "abc123") is False

    def test_false_when_successful_fix_precedes_a_different_error(self) -> None:
        """#2475: passing `current_error` doesn't change the #784 outcome
        when the new failure is genuinely different — only an IDENTICAL
        recurrence should consume the cap."""
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1, issue_title="x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="done",
            briefing="# Conflict fix\nReason: Merge conflict in foo.py\n",
        ))
        assert has_prior_conflict_fix(
            board, "abc123", current_error="Merge conflict in bar.py",
        ) is False

    def test_true_when_successful_fix_precedes_the_identical_error(self) -> None:
        """#2475: a `done` conflict-fix whose worker found nothing to
        rebase (because the real blocker was never a content conflict —
        e.g. a permanent branch-policy block, #2009) is followed by the
        merge queue retrying into the SAME failure text. That is not a
        fresh conflict (#784's carve-out), so it now consumes the retry cap
        just like a genuine failure would — otherwise the queue loops
        forever dispatching conflict-fix workers that can never help.
        """
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1, issue_title="x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="done",
            briefing=(
                "# Conflict fix: acme/api branch `issue-1-fix`\n\n"
                "The merge of `issue-1-fix` → `main` failed.\n"
                "Reason: Pull request #2471 is not mergeable: the base "
                "branch policy prohibits the merge.\n"
            ),
        ))
        assert has_prior_conflict_fix(
            board,
            "abc123",
            current_error=(
                "Pull request #2471 is not mergeable: the base branch "
                "policy prohibits the merge."
            ),
        ) is True

    def test_ignores_non_conflict_fix_types(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1, issue_title="x",
            type="review", review_of_assignment_id="abc123",
        ))
        assert has_prior_conflict_fix(board, "abc123") is False

    def test_ignores_other_merge_entries(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1, issue_title="x",
            type="conflict-fix", review_of_assignment_id="other-entry",
        ))
        assert has_prior_conflict_fix(board, "abc123") is False


class TestHasPriorConflictFixBaseShaAware:
    """#3859: `current_base_sha` lets a stale-rebase attempt's own failure
    be recognized as stale evidence once the base has moved again, instead
    of consuming the retry cap forever (quadraui#1961)."""

    def _failed_stale_rebase(self, *, dispatched_base_sha: str, status: str = "failed"):
        return Assignment(
            machine_name="m", repo_name="api", issue_number=1,
            issue_title=f"{STALE_REBASE_FIX_TITLE_PREFIX} x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status=status,
            briefing=(
                "# Stale-CI rebase\nReason: CI stale\n"
                f"Target base SHA: {dispatched_base_sha}\n"
            ),
        )

    def test_failed_attempt_against_a_now_stale_base_does_not_block(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(self._failed_stale_rebase(dispatched_base_sha="old-sha"))
        assert has_prior_conflict_fix(
            board, "abc123", current_base_sha="new-sha",
        ) is False

    def test_failed_attempt_against_the_still_current_base_blocks(self) -> None:
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(self._failed_stale_rebase(dispatched_base_sha="same-sha"))
        assert has_prior_conflict_fix(
            board, "abc123", current_base_sha="same-sha",
        ) is True

    def test_omitting_current_base_sha_keeps_the_pre_3859_behaviour(self) -> None:
        """A caller that doesn't pass `current_base_sha` is byte-for-byte
        unaffected — the failure still blocks forever, exactly as before."""
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(self._failed_stale_rebase(dispatched_base_sha="old-sha"))
        assert has_prior_conflict_fix(board, "abc123") is True

    def test_a_row_with_no_recoverable_base_sha_falls_back_unchanged(self) -> None:
        """A stale-rebase row dispatched before #3859 (no "Target base
        SHA:" line) has nothing for `current_base_sha` to compare against —
        it falls through to the base-SHA-blind rule, still blocking."""
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1,
            issue_title=f"{STALE_REBASE_FIX_TITLE_PREFIX} x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="failed", briefing="# Stale-CI rebase\nReason: CI stale\n",
        ))
        assert has_prior_conflict_fix(
            board, "abc123", current_base_sha="new-sha",
        ) is True

    def test_ordinary_conflict_fix_is_unaffected_by_current_base_sha(self) -> None:
        """The base-SHA gate is scoped to stale-rebase-titled rows only — an
        ordinary conflict-fix (a real content conflict) still blocks
        regardless of base movement."""
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.completed.append(Assignment(
            machine_name="m", repo_name="api", issue_number=1,
            issue_title="[conflict-fix] x",
            type="conflict-fix", review_of_assignment_id="abc123",
            status="failed",
            briefing="# Conflict fix\nReason: Merge conflict in foo.py\n",
        ))
        assert has_prior_conflict_fix(
            board, "abc123", current_base_sha="new-sha",
        ) is True

    def test_active_in_flight_still_blocks_regardless_of_base_sha(self) -> None:
        """A running/pending attempt always blocks duplicate dispatch — the
        base-SHA gate only ever applies to a CONCLUDED attempt's
        failed/advisory/done status."""
        from coord.conflict_fix import has_prior_conflict_fix
        board = Board()
        board.active.append(self._failed_stale_rebase(
            dispatched_base_sha="old-sha", status="running",
        ))
        assert has_prior_conflict_fix(
            board, "abc123", current_base_sha="new-sha",
        ) is True


# ── Reconcile hook ──────────────────────────────────────────────────────────


class TestReconcileHook:
    """Cover the conflict-fix completion path in `coord.reconcile`."""

    def _populate_queue(self, error: str = "Merge conflict") -> None:
        from coord import merge_queue as mq
        mq.save_queue([_entry(error=error)])

    def test_success_resets_entry_to_pending(self, coord_db) -> None:
        from coord import merge_queue as mq
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue()
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="done",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        _on_conflict_fix_done(fix, succeeded=True)

        entry = mq.load_queue()[0]
        assert entry.state == PENDING
        assert entry.error is None

    def test_failure_marks_human_required(self, coord_db) -> None:
        from coord import merge_queue as mq
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue(error="Merge conflict")
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        _on_conflict_fix_done(fix, succeeded=False)

        entry = mq.load_queue()[0]
        assert entry.state == HUMAN_REQUIRED
        assert "Manual rebase required" in (entry.error or "")

    def test_usage_limit_kill_gets_accurate_message(self, coord_db) -> None:
        """#1461 review finding 2: a conflict-fix worker killed by the
        account's usage limit did not fail to resolve anything — the parked
        HUMAN_REQUIRED entry must say "wait for the reset", not send the
        operator chasing a "manual rebase required" defect that isn't
        there."""
        from coord import merge_queue as mq
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue(error="Merge conflict")
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        _on_conflict_fix_done(
            fix, succeeded=False,
            agent_entry={
                "usage_limit_reason": "usage limit — resets 8:30pm (America/Chicago)",
            },
        )

        entry = mq.load_queue()[0]
        assert entry.state == HUMAN_REQUIRED
        assert "Manual rebase required" not in (entry.error or "")
        assert "usage limit — resets 8:30pm (America/Chicago)" in (entry.error or "")
        assert "wait for the reset" in (entry.error or "").lower()

    def test_noop_when_no_parent(self, coord_db) -> None:
        from coord.reconcile import _on_conflict_fix_done

        # Should not raise even if review_of_assignment_id is missing.
        _on_conflict_fix_done(
            Assignment(
                machine_name="m", repo_name="api", issue_number=1, issue_title="x",
                type="conflict-fix",
            ),
            succeeded=True,
        )

    def test_failure_posts_issue_comment(self, coord_db) -> None:
        """The coordinator posts a HUMAN_REQUIRED comment on failure.

        Replaces the worker's previous "post a comment on the issue"
        instruction (which contradicted the "don't use gh" rule). The
        comment is best-effort: the test asserts the post is attempted
        with the right repo/issue and a non-empty body.
        """
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue(error="Merge conflict in foo.py")
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        with patch("coord.github_ops.post_issue_comment") as post:
            _on_conflict_fix_done(fix, succeeded=False)
        post.assert_called_once()
        repo_arg, issue_arg, body_arg = post.call_args[0]
        assert repo_arg == "acme/api"
        assert issue_arg == 1
        assert "HUMAN_REQUIRED" in body_arg
        assert "fix-id" in body_arg
        assert "laptop" in body_arg

    def test_failure_swallows_github_post_errors(self, coord_db) -> None:
        """A failing gh post must not raise out of the reconcile hook."""
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue(error="Merge conflict")
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        with patch(
            "coord.github_ops.post_issue_comment",
            side_effect=RuntimeError("gh unauthenticated"),
        ):
            # Must not raise — comment posting is best-effort.
            _on_conflict_fix_done(fix, succeeded=False)

    def test_success_does_not_post_comment(self, coord_db) -> None:
        """Only failure triggers the HUMAN_REQUIRED comment."""
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue()
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="done",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        with patch("coord.github_ops.post_issue_comment") as post:
            _on_conflict_fix_done(fix, succeeded=True)
        post.assert_not_called()

    def test_clean_exit_with_semantic_marker_is_not_treated_as_success(
        self, two_machine_config: Config, coord_db, tmp_path,
    ) -> None:
        """#2565: a `claude -p` conflict-fix worker ends its turn (exit 0,
        agent status "done") the same way whether it fixed the conflict or
        gave up — it has no way to set its own exit code. A worker that
        diagnosed the conflict as SEMANTIC and gave up with the
        `coord:conflict=semantic` STUCK marker must not be treated as a
        success just because the caller passed `succeeded=True`: the entry
        must NOT be reset to PENDING (which would silently re-attempt the
        identical, already-diagnosed conflict) — it must land exactly where
        a `succeeded=False` semantic give-up already lands.
        """
        from coord import merge_queue as mq
        from coord.conflict_fix import SEMANTIC_STUCK_MARKER
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue()
        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {SEMANTIC_STUCK_MARKER} src/foo.py:1-9 — both sides "
            "rewrote parse_args() differently\n"
        )
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="done",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        # escalate_semantic_conflicts defaults off on two_machine_config, so
        # this lands on the same HUMAN_REQUIRED outcome a `succeeded=False`
        # semantic give-up would — never PENDING.
        _on_conflict_fix_done(
            fix, succeeded=True,
            agent_entry={"log_path": str(log)},
            board=Board(), config=two_machine_config,
        )

        entry = mq.load_queue()[0]
        assert entry.state != PENDING
        assert entry.state == HUMAN_REQUIRED
        assert "Manual rebase required" in (entry.error or "")

    def test_semantic_giveup_with_escalation_disabled_says_so(
        self, two_machine_config: Config, coord_db, tmp_path,
    ) -> None:
        """#2566: `pipeline.escalate_semantic_conflicts` ships dark (off by
        default) — #1291's tier-2 escalation is fully built but never
        fires on a stock config. When a conflict-fix worker gives up on a
        SEMANTIC conflict and there's nowhere to escalate to *because the
        flag is off*, both the parked entry's error and the GitHub comment
        must say so explicitly — not read as though escalation ran and
        failed, which is indistinguishable from every other conflict-fix
        give-up and sends operators re-deriving this exact gap.
        """
        from coord import merge_queue as mq
        from coord.conflict_fix import SEMANTIC_STUCK_MARKER
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue()
        log = tmp_path / "worker.log"
        log.write_text(
            f"STUCK: {SEMANTIC_STUCK_MARKER} src/foo.py:1-9 — both sides "
            "rewrote parse_args() differently\n"
        )
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="failed",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        with patch("coord.github_ops.post_issue_comment") as post:
            _on_conflict_fix_done(
                fix, succeeded=False,
                agent_entry={"log_path": str(log)},
                board=Board(), config=two_machine_config,
            )

        entry = mq.load_queue()[0]
        assert entry.state == HUMAN_REQUIRED
        assert "pipeline.escalate_semantic_conflicts is disabled" in (
            entry.error or ""
        )
        post.assert_called_once()
        body = post.call_args[0][2]
        assert "escalate_semantic_conflicts" in body
        assert "No tier-2 attempt was made" in body

    def test_clean_exit_without_marker_still_resets_to_pending(
        self, two_machine_config: Config, coord_db, tmp_path,
    ) -> None:
        """The common case — a real fix, no marker in the log — is
        unaffected by #2565's check: it still resets the entry to
        PENDING."""
        from coord import merge_queue as mq
        from coord.reconcile import _on_conflict_fix_done

        self._populate_queue()
        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebase started\nSTATUS: pushed\n")
        fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=1, issue_title="x",
            assignment_id="fix-id", status="done",
            type="conflict-fix", review_of_assignment_id="abc123",
        )
        _on_conflict_fix_done(
            fix, succeeded=True,
            agent_entry={"log_path": str(log)},
            board=Board(), config=two_machine_config,
        )

        entry = mq.load_queue()[0]
        assert entry.state == PENDING
        assert entry.error is None

    def test_notify_path_resets_entry_to_pending(self, coord_db) -> None:
        """coord notify must re-enqueue the parent merge entry when a
        conflict-fix worker completes — the bug that caused the Merge box
        to stay grey forever with no Go button (#291-area regression).

        post_transition is the notify code path; it must call
        on_conflict_fix_done so the queue state flips conflict → pending
        without needing a manual coord resume.
        """
        from coord import merge_queue as mq
        from coord.notify import post_transition, Transition, EVENT_COMPLETION

        self._populate_queue()

        transition = Transition(
            assignment_id="fix-id",
            machine_name="laptop",
            repo_name="api",
            issue_number=1,
            event=EVENT_COMPLETION,
            exit_code=0,
        )
        record = {
            "repo_github": "acme/api",
            "type": "conflict-fix",
            "review_of_assignment_id": "abc123",
        }
        entry = {
            "started_at": 1000.0,
            "finished_at": 1060.0,
            "branch": "issue-1-fix",
            "log_path": None,
        }
        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
        ):
            post_transition(transition, record, entry)

        queue = mq.load_queue()
        assert len(queue) == 1
        assert queue[0].state == PENDING, (
            "conflict-fix completion via notify should reset queue entry to PENDING"
        )
        assert queue[0].error is None

    def test_notify_path_semantic_marker_does_not_reset_to_pending(
        self, coord_db, tmp_path,
    ) -> None:
        """#2565: `coord notify` is the routinely-scheduled path (unlike
        the full `reconcile()`, which only `coord resume` calls), so its
        `post_transition` conflict-fix branch is where the bug actually
        bit: it called `on_conflict_fix_done(succeeded=True)` unconditionally
        on every clean exit, without ever reading the worker's own
        `coord:conflict=semantic` STUCK marker. Assert the marker now
        overrides the reported success here too.
        """
        from coord import merge_queue as mq
        from coord.conflict_fix import SEMANTIC_STUCK_MARKER
        from coord.notify import post_transition, Transition, EVENT_COMPLETION

        self._populate_queue()

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {SEMANTIC_STUCK_MARKER} src/foo.py:1-9 — both sides "
            "rewrote parse_args() differently\n"
        )

        transition = Transition(
            assignment_id="fix-id",
            machine_name="laptop",
            repo_name="api",
            issue_number=1,
            event=EVENT_COMPLETION,
            exit_code=0,
        )
        record = {
            "repo_github": "acme/api",
            "type": "conflict-fix",
            "review_of_assignment_id": "abc123",
        }
        entry = {
            "started_at": 1000.0,
            "finished_at": 1060.0,
            "branch": "issue-1-fix",
            "log_path": str(log),
        }
        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.github_ops.post_issue_comment"),
        ):
            post_transition(transition, record, entry)

        queue = mq.load_queue()
        assert len(queue) == 1
        assert queue[0].state == HUMAN_REQUIRED, (
            "a semantic give-up must never be reset to PENDING just because "
            "the worker exited cleanly"
        )
        assert "Manual rebase required" in (queue[0].error or "")


# ── #2555 end-to-end: additive manifest.yml collision merges with no human ─


class TestSealedConflictEndToEnd:
    """Drives the #2555 acceptance scenario: two acceptance-oracle slices
    (test-author/mock-author branches) collide on the SAME milestone
    `manifest.yml` — an additive, mechanical conflict per the file's own
    "one block per issue" rule. Covers both outcomes:

    - the sealed resolver lands the collision and the merge entry is ready
      to merge again with no operator involvement;
    - a conflict that reaches outside manifest.yml (a test body) is refused
      and the entry escalates to a human, exactly like any other
      conflict-fix failure.
    """

    def _populate_queue(self, entry: QueuedMerge) -> None:
        from coord import merge_queue as mq
        mq.save_queue([entry])

    def test_additive_manifest_collision_merges_without_a_human(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        # Slice B (this branch) collided with slice A's already-merged block
        # in the SAME milestone's manifest.yml — the exact coord-portal#132/
        # #129 shape described in #2555.
        entry = _entry(
            assignment_type="test-author",
            error="could not be rebased onto main",
        )
        self._populate_queue(entry)

        # 1. The stalled/#241 dispatch path picks the sealed-aware branch —
        #    the same `dispatch_conflict_fix` every caller (coord merge's
        #    #241 sweep, `coord notify`'s stalled-pipeline arm) already uses.
        client = _FakeHTTPClient({"id": "sealed-fix-1"})
        fix = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
        )
        assert fix is not None
        assert fix.issue_title.startswith(SEALED_CONFLICT_FIX_TITLE_PREFIX)
        _, payload = client.calls[0]
        assert payload["system_prompt"] == SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT
        assert "manifest.yml" in payload["briefing"]

        # 2. The dispatched worker rebases, resolves the manifest.yml
        #    conflict additively (keeping both issues' blocks), pushes, and
        #    exits 0 — simulated here as the reconcile hook's success path,
        #    the same hook every conflict-fix completion (real or test)
        #    goes through.
        from coord.reconcile import _on_conflict_fix_done
        from coord import merge_queue as mq

        fix.status = "done"
        _on_conflict_fix_done(fix, succeeded=True)

        # 3. No human touched anything: the merge entry is back to PENDING,
        #    exactly what `coord merge`'s next sweep needs to retry the
        #    merge — this IS "merges without a human" for the parts under
        #    this repo's control (the actual `gh pr merge` call is a wire
        #    call this test doesn't reach, same as every other reconcile-hook
        #    test in this file).
        landed = mq.load_queue()[0]
        assert landed.state == PENDING
        assert landed.error is None

    def test_conflict_reaching_a_test_body_refuses_and_escalates(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        """The same dispatch is attempted, but this time the conflict also
        touches a test body — outside the sealed resolver's authority. The
        worker refuses (STUCK with the sealed-scope marker) instead of
        guessing, and the entry escalates to HUMAN_REQUIRED exactly like any
        other conflict-fix failure — no silent guess at a sealed file."""
        entry = _entry(
            assignment_type="mock-author",
            error="could not be rebased onto main",
        )
        self._populate_queue(entry)

        client = _FakeHTTPClient({"id": "sealed-fix-2"})
        fix = dispatch_conflict_fix(
            entry, Board(), two_machine_config,
            http_client=client, prefer_machine="laptop",
        )
        assert fix is not None

        # The worker's own log carries the sealed-scope STUCK marker — used
        # here only to confirm the marker this dispatch's briefing documents
        # is exactly what `sealed_scope_verdict_in_text` recognizes; the
        # reconcile hook's own conflict-fix failure path (shared with every
        # other class of conflict-fix failure) is what actually parks the
        # entry, exercised via `succeeded=False` below.
        worker_log = (
            "STATUS: rebase started\n"
            f"STUCK: {SEALED_SCOPE_STUCK_MARKER} "
            "tests/acceptance/ms-4/audit_test.rs:10-22 — conflict is in a "
            "test body, not manifest.yml"
        )
        assert sealed_scope_verdict_in_text(worker_log) is True

        from coord.reconcile import _on_conflict_fix_done
        from coord import merge_queue as mq

        fix.status = "failed"
        _on_conflict_fix_done(fix, succeeded=False)

        parked = mq.load_queue()[0]
        assert parked.state == HUMAN_REQUIRED
        assert "Manual rebase required" in (parked.error or "")


# ── #3462: a real-git unit test for the merge-tree mechanism the ────────────
# stale-rebase briefing prescribes ───────────────────────────────────────────
#
# `build_stale_rebase_briefing` tells the WORKER to run these git commands
# itself — coord only reads the worker's resulting STUCK marker back from
# the transcript (see `TestBuildStaleRebaseBriefing` and
# `TestAlreadyUpstreamVerdictInText` above). This class proves the
# prescribed mechanism itself is sound against a real git repo: a branch
# whose commit is a strict subset of what already landed on the target
# (the quadraui#1174 reference case — same change merged through another
# issue, plus an extra test) is correctly identified as already-upstream,
# while a genuinely overlapping edit against the same base is not.


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
    )


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.email", "t@t.com"], path)
    _git(["config", "user.name", "Test"], path)


class TestAlreadyUpstreamMergeTreeMechanism:
    def test_superseded_branch_identified_as_already_upstream(
        self, tmp_path: Path,
    ) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        (repo / "README.md").write_text("hello\n")
        _git(["add", "README.md"], repo)
        _git(["commit", "-qm", "initial"], repo)

        # The branch: one commit adding foo.py (commit C).
        _git(["checkout", "-qb", "issue-branch"], repo)
        (repo / "foo.py").write_text("def bar():\n    return 1\n")
        _git(["add", "foo.py"], repo)
        _git(["commit", "-qm", "add bar()"], repo)

        # main: the SAME change lands via another issue, plus an extra test
        # — a strict superset of the branch's own diff.
        _git(["checkout", "-q", "main"], repo)
        (repo / "foo.py").write_text("def bar():\n    return 1\n")
        (repo / "test_foo.py").write_text(
            "from foo import bar\n\n\ndef test_bar():\n    assert bar() == 1\n"
        )
        _git(["add", "foo.py", "test_foo.py"], repo)
        _git(["commit", "-qm", "add bar() plus a test (landed via #other)"], repo)
        main_tree = _git(["rev-parse", "main^{tree}"], repo).stdout.strip()

        _git(["checkout", "-q", "issue-branch"], repo)
        merge_tree = _git(
            ["merge-tree", "--write-tree", "main", "HEAD"], repo,
        ).stdout.strip()

        assert merge_tree == main_tree, (
            "merge-tree of a strict-subset branch against its superseding "
            "target must equal the target's own tree — merging adds nothing"
        )

    def test_genuinely_overlapping_edit_not_identified_as_already_upstream(
        self, tmp_path: Path,
    ) -> None:
        repo = tmp_path / "repo"
        _init_repo(repo)
        (repo / "foo.py").write_text("def bar():\n    return 1\n")
        _git(["add", "foo.py"], repo)
        _git(["commit", "-qm", "initial"], repo)

        # The branch changes bar() one way.
        _git(["checkout", "-qb", "issue-branch"], repo)
        (repo / "foo.py").write_text("def bar():\n    return 2\n")
        _git(["add", "foo.py"], repo)
        _git(["commit", "-qm", "branch changes bar() to 2"], repo)

        # main independently changes the SAME line a DIFFERENT way — a
        # genuine overlapping edit, not a superseded branch.
        _git(["checkout", "-q", "main"], repo)
        (repo / "foo.py").write_text("def bar():\n    return 3\n")
        _git(["add", "foo.py"], repo)
        _git(["commit", "-qm", "main changes bar() to 3, unrelated to the branch"], repo)
        main_tree = _git(["rev-parse", "main^{tree}"], repo).stdout.strip()

        _git(["checkout", "-q", "issue-branch"], repo)
        result = subprocess.run(
            ["git", "merge-tree", "--write-tree", "main", "HEAD"],
            cwd=str(repo), capture_output=True, text=True,
        )
        # A genuine overlapping edit either reports a conflict (non-zero
        # exit, per git's own `merge-tree --write-tree` contract) or, if it
        # somehow resolves cleanly, must produce a tree that differs from
        # the target's own tree (the branch's change survives in the
        # result) — either way, NOT the already-upstream conclusion.
        if result.returncode == 0:
            assert result.stdout.strip() != main_tree
        else:
            assert "CONFLICT" in result.stderr or "CONFLICT" in result.stdout


# ── #4152: mechanical conflict regen via declared integration surfaces ─────


def _write_surface_scripts(path: Path) -> None:
    """Checked-in regen/check scripts for the fleets below — identical on
    every branch (never touched after the base commit), so they never
    themselves conflict; only the generated `derived.json` does."""
    (path / "regen.py").write_text(
        "data = open('source.txt').read()\n"
        "open('derived.json', 'w').write('COUNT=' + str(len(data)) + chr(10))\n"
    )
    (path / "check.py").write_text(
        "import sys\n"
        "data = open('source.txt').read()\n"
        "expected = 'COUNT=' + str(len(data)) + chr(10)\n"
        "actual = open('derived.json').read()\n"
        "sys.exit(0 if actual == expected else 1)\n"
    )


def _build_surface_fleet(tmp_path: Path, *, uncovered_conflict: bool = False) -> Path:
    """Bare ``origin`` plus a local checkout wired to it (the shape
    :func:`coord.conflict_fix.attempt_mechanical_surface_resolution`
    operates on): ``main`` and ``issue-1-fix`` diverge from a common base
    so that merging the branch into the (advanced) base conflicts ONLY in
    the mechanically-derived ``derived.json`` — ``source.txt`` touches
    non-overlapping lines on each side and merges cleanly on its own.

    ``uncovered_conflict=True`` instead makes BOTH branches touch the SAME
    line of ``source.txt`` too, so the conflict spills outside the one
    declared surface path.
    """
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    checkout = tmp_path / "checkout"

    def _regen(path: Path) -> None:
        data = (path / "source.txt").read_text()
        (path / "derived.json").write_text(f"COUNT={len(data)}\n")

    _init_repo(seed)
    (seed / "source.txt").write_text("alpha\nbeta\ngamma\n")
    _regen(seed)
    _write_surface_scripts(seed)
    _git(["add", "."], seed)
    _git(["commit", "-qm", "base"], seed)

    _git(["checkout", "-qb", "issue-1-fix"], seed)
    (seed / "source.txt").write_text(
        "alpha-feature\nbeta\ngamma\n" if uncovered_conflict
        else "alpha\nbeta\ngamma-feature\n"
    )
    _regen(seed)
    _git(["add", "."], seed)
    _git(["commit", "-qm", "feature change"], seed)

    _git(["checkout", "-q", "main"], seed)
    (seed / "source.txt").write_text("alpha-main\nbeta\ngamma\n")
    _regen(seed)
    _git(["add", "."], seed)
    _git(["commit", "-qm", "main advance"], seed)

    subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(origin)],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(checkout)],
        check=True, capture_output=True, text=True,
    )
    _git(["config", "user.email", "t@t.com"], checkout)
    _git(["config", "user.name", "Test"], checkout)
    return checkout


def _surface_config(checkout: Path, *, surfaces: list) -> Config:
    from coord.models import Repo as _Repo

    return Config(
        repos=[
            _Repo(
                name="api", github="acme/api", default_branch="main",
                integration_surfaces=surfaces,
            ),
        ],
        machines=[
            Machine(
                name="local", host="local.tail", repos=["api"],
                repo_paths={"api": str(checkout)},
            ),
        ],
    )


def _surface_entry() -> QueuedMerge:
    return QueuedMerge(
        assignment_id="fix-1", repo_name="api", repo_github="acme/api",
        branch="issue-1-fix", target_branch="main", issue_number=1,
        issue_title="Fix the thing", pr_number=42,
    )


class TestAttemptMechanicalSurfaceResolution:
    """End-to-end, real-git coverage of
    :func:`coord.conflict_fix.attempt_mechanical_surface_resolution` —
    the actual git mechanics (merge, take-the-base-side, regen, check,
    commit, push, re-confirm), not just the gating around it."""

    @pytest.fixture(autouse=True)
    def _isolated_coord_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(
            "coord.state.COORD_DIR", tmp_path / "coord-state",
        )

    def test_resolves_and_pushes_when_conflict_fully_covered(
        self, tmp_path: Path,
    ) -> None:
        from coord.conflict_fix import attempt_mechanical_surface_resolution
        from coord.models import IntegrationSurface

        checkout = _build_surface_fleet(tmp_path)
        config = _surface_config(checkout, surfaces=[
            IntegrationSurface(
                paths=["derived.json"], regen="python3 regen.py",
                check="python3 check.py",
            ),
        ])
        before = _git(["rev-parse", "origin/issue-1-fix"], checkout).stdout.strip()

        result = attempt_mechanical_surface_resolution(_surface_entry(), config)

        assert result.ok, result.detail
        _git(["fetch", "origin"], checkout)
        after = _git(["rev-parse", "origin/issue-1-fix"], checkout).stdout.strip()
        assert after != before
        # The worktree is cleaned up — no stale registration left behind.
        worktrees = _git(["worktree", "list"], checkout).stdout
        assert "conflict-fix-surface-worktrees" not in worktrees

    def test_success_cancels_a_stale_smoke_leg_on_the_same_branch(
        self, tmp_path: Path,
    ) -> None:
        """#3696: the push this resolver just made replaces whatever head
        `issue-1-fix` pointed at — a Test-stage leg still running against
        that now-gone commit must be cancelled, same as any other
        conflict-fix dispatch."""
        from coord.conflict_fix import attempt_mechanical_surface_resolution
        from coord.models import Assignment, Board, IntegrationSurface
        from coord.network import CancelResult
        from coord.state import load_board, save_board

        checkout = _build_surface_fleet(tmp_path)
        config = _surface_config(checkout, surfaces=[
            IntegrationSurface(
                paths=["derived.json"], regen="python3 regen.py",
                check="python3 check.py",
            ),
        ])
        stale_leg = Assignment(
            machine_name="local", repo_name="api", issue_number=1,
            issue_title="Test: Fix the thing", briefing="Smoke briefing.",
            assignment_id="smoke-3696", status="running",
            branch="issue-1-fix", dispatched_at=0.0, type="smoke",
        )
        save_board(Board(active=[stale_leg]))

        cancelled: list[str] = []
        with patch(
            "coord.network.cancel_assignment",
            side_effect=lambda machine, assignment_id, **kwargs: (
                cancelled.append(assignment_id) or CancelResult(ok=True, status="cancelled")
            ),
        ):
            result = attempt_mechanical_surface_resolution(_surface_entry(), config)

        assert result.ok, result.detail
        assert cancelled == ["smoke-3696"]
        # The pushed commit's tree genuinely satisfies the surface's own
        # `check` — merged source.txt plus a regenerated derived.json.
        show = _git(["show", "origin/issue-1-fix:source.txt"], checkout).stdout
        assert show == "alpha-main\nbeta\ngamma-feature\n"
        derived = _git(["show", "origin/issue-1-fix:derived.json"], checkout).stdout
        assert derived == f"COUNT={len(show)}\n"

    def test_declines_when_conflicted_path_not_covered(
        self, tmp_path: Path,
    ) -> None:
        from coord.conflict_fix import attempt_mechanical_surface_resolution
        from coord.models import IntegrationSurface

        checkout = _build_surface_fleet(tmp_path, uncovered_conflict=True)
        config = _surface_config(checkout, surfaces=[
            IntegrationSurface(
                paths=["derived.json"], regen="python3 regen.py",
                check="python3 check.py",
            ),
        ])
        before = _git(["rev-parse", "origin/issue-1-fix"], checkout).stdout.strip()

        result = attempt_mechanical_surface_resolution(_surface_entry(), config)

        assert not result.ok
        assert "source.txt" in result.detail
        _git(["fetch", "origin"], checkout)
        after = _git(["rev-parse", "origin/issue-1-fix"], checkout).stdout.strip()
        assert after == before, "a decline must never touch the real branch"
        # No leftover in-progress merge state in the base checkout either.
        status = _git(["status", "--porcelain"], checkout).stdout
        assert status == ""

    def test_declines_when_check_fails_after_regen(self, tmp_path: Path) -> None:
        from coord.conflict_fix import attempt_mechanical_surface_resolution
        from coord.models import IntegrationSurface

        checkout = _build_surface_fleet(tmp_path)
        config = _surface_config(checkout, surfaces=[
            IntegrationSurface(
                paths=["derived.json"], regen="python3 regen.py",
                check="python3 -c 'import sys; sys.exit(1)'",
            ),
        ])
        before = _git(["rev-parse", "origin/issue-1-fix"], checkout).stdout.strip()

        result = attempt_mechanical_surface_resolution(_surface_entry(), config)

        assert not result.ok
        assert "check command failed" in result.detail
        _git(["fetch", "origin"], checkout)
        after = _git(["rev-parse", "origin/issue-1-fix"], checkout).stdout.strip()
        assert after == before

    def test_declines_when_no_surfaces_declared(self, tmp_path: Path) -> None:
        from coord.conflict_fix import attempt_mechanical_surface_resolution

        checkout = _build_surface_fleet(tmp_path)
        config = _surface_config(checkout, surfaces=[])

        result = attempt_mechanical_surface_resolution(_surface_entry(), config)

        assert not result.ok
        assert "no integration_surfaces" in result.detail

    def test_declines_when_no_local_checkout(self, tmp_path: Path) -> None:
        from coord.conflict_fix import attempt_mechanical_surface_resolution
        from coord.models import IntegrationSurface

        config = Config(
            repos=[
                Repo(
                    name="api", github="acme/api", default_branch="main",
                    integration_surfaces=[
                        IntegrationSurface(
                            paths=["derived.json"], regen="true", check="true",
                        ),
                    ],
                ),
            ],
            machines=[
                Machine(
                    name="local", host="local.tail", repos=["api"],
                    repo_paths={"api": str(tmp_path / "nowhere")},
                ),
            ],
        )

        result = attempt_mechanical_surface_resolution(_surface_entry(), config)

        assert not result.ok
        assert "no local repo checkout" in result.detail

    def test_declines_when_config_is_none(self) -> None:
        from coord.conflict_fix import attempt_mechanical_surface_resolution

        result = attempt_mechanical_surface_resolution(_surface_entry(), None)

        assert not result.ok

    def test_regen_timeout_declines_without_raising(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A `regen`/`check` carrying `timeout=1800` is EXPECTED to time out
        occasionally (that's the whole reason the timeout is so generous) —
        this must decline exactly like a failing command, never propagate a
        `subprocess.TimeoutExpired` out of `attempt_mechanical_surface_
        resolution` and abort the whole merge tick."""
        from coord import conflict_fix as cf
        from coord.conflict_fix import attempt_mechanical_surface_resolution
        from coord.models import IntegrationSurface

        checkout = _build_surface_fleet(tmp_path)
        config = _surface_config(checkout, surfaces=[
            IntegrationSurface(
                paths=["derived.json"], regen="python3 regen.py",
                check="python3 check.py",
            ),
        ])
        before = _git(["rev-parse", "origin/issue-1-fix"], checkout).stdout.strip()

        real_run = cf.subprocess.run

        def _flaky_run(args, **kwargs):
            if kwargs.get("shell") and "regen.py" in args:
                raise subprocess.TimeoutExpired(cmd=args, timeout=1800)
            return real_run(args, **kwargs)

        monkeypatch.setattr(cf.subprocess, "run", _flaky_run)

        result = attempt_mechanical_surface_resolution(_surface_entry(), config)

        assert not result.ok
        assert "timed out" in result.detail
        _git(["fetch", "origin"], checkout)
        after = _git(["rev-parse", "origin/issue-1-fix"], checkout).stdout.strip()
        assert after == before, "a timeout decline must never touch the real branch"
        # No leftover in-progress merge state in the base checkout.
        status = _git(["status", "--porcelain"], checkout).stdout
        assert status == ""
        # No stale worktree registration left behind either.
        worktrees = _git(["worktree", "list"], checkout).stdout
        assert "conflict-fix-surface-worktrees" not in worktrees

    def test_worktree_add_oserror_declines_without_raising(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An `OSError` spawning `git worktree add` itself (not just a
        regen/check command) must also decline, not raise."""
        from coord import conflict_fix as cf
        from coord.conflict_fix import attempt_mechanical_surface_resolution
        from coord.models import IntegrationSurface

        checkout = _build_surface_fleet(tmp_path)
        config = _surface_config(checkout, surfaces=[
            IntegrationSurface(
                paths=["derived.json"], regen="python3 regen.py",
                check="python3 check.py",
            ),
        ])

        real_run = cf.subprocess.run

        def _flaky_run(args, **kwargs):
            if isinstance(args, list) and "worktree" in args and "add" in args:
                raise OSError("fork failed: resource temporarily unavailable")
            return real_run(args, **kwargs)

        monkeypatch.setattr(cf.subprocess, "run", _flaky_run)

        result = attempt_mechanical_surface_resolution(_surface_entry(), config)

        assert not result.ok
        assert "could not create worktree" in result.detail


class TestTryMechanicalSurfaceResolutionWiring:
    """Unit coverage of :func:`coord.merge_queue._try_mechanical_surface_
    resolution` — the gating + state-mutation glue `process()` calls at
    every real conflict site, exercised with a stubbed resolver so these
    don't re-pay the real-git cost the class above already does."""

    def test_success_moves_entry_back_to_pending_with_an_event(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord.conflict_fix import MechanicalSurfaceResolution
        from coord.merge_queue import _try_mechanical_surface_resolution

        entry = _entry(error=None)
        entry.state = CONFLICT
        monkeypatch.setattr(
            "coord.conflict_fix.attempt_mechanical_surface_resolution",
            lambda e, c: MechanicalSurfaceResolution(True, "resolved via derived.json"),
        )

        event = _try_mechanical_surface_resolution(
            entry, Config(repos=[], machines=[]), "merge conflict in derived.json",
        )

        assert event is not None
        assert event.kind == "conflict_resolved_mechanically"
        assert entry.state == PENDING
        assert entry.error is None

    def test_decline_leaves_entry_untouched(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord.conflict_fix import MechanicalSurfaceResolution
        from coord.merge_queue import _try_mechanical_surface_resolution

        entry = _entry(error="merge conflict in foo.py")
        entry.state = CONFLICT
        monkeypatch.setattr(
            "coord.conflict_fix.attempt_mechanical_surface_resolution",
            lambda e, c: MechanicalSurfaceResolution(False, "not covered"),
        )

        event = _try_mechanical_surface_resolution(
            entry, Config(repos=[], machines=[]), "merge conflict in foo.py",
        )

        assert event is None
        assert entry.state == CONFLICT
        assert entry.error == "merge conflict in foo.py"

    def test_never_attempted_for_a_non_rebaseable_error(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from coord.merge_queue import _try_mechanical_surface_resolution

        called = []
        monkeypatch.setattr(
            "coord.conflict_fix.attempt_mechanical_surface_resolution",
            lambda e, c: called.append(1),
        )

        event = _try_mechanical_surface_resolution(
            _entry(), Config(repos=[], machines=[]),
            "permission denied: protected branch",
        )

        assert event is None
        assert called == []

    def test_never_attempted_without_config(self) -> None:
        from coord.merge_queue import _try_mechanical_surface_resolution

        event = _try_mechanical_surface_resolution(
            _entry(), None, "merge conflict in foo.py",
        )

        assert event is None

    def test_success_re_anchors_entry_so_the_stale_sha_is_cleared(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A successful mechanical resolution force-pushes a brand-new
        commit onto `entry.branch` — the cached `branch_head_sha`/
        `branch_patch_id`/`target_branch_head_sha` from BEFORE that push
        must not survive, or the #821/#1475/#1479 staleness checks read
        "unchanged head" against a commit that no longer exists."""
        from coord.conflict_fix import MechanicalSurfaceResolution
        from coord.merge_queue import _try_mechanical_surface_resolution
        from tests.test_merge_queue import FakeGh

        entry = _entry(error=None)
        entry.state = CONFLICT
        entry.branch_head_sha = "stale-sha"
        entry.branch_patch_id = "stale-patch-id"
        entry.target_branch_head_sha = "stale-target-sha"
        monkeypatch.setattr(
            "coord.conflict_fix.attempt_mechanical_surface_resolution",
            lambda e, c: MechanicalSurfaceResolution(True, "resolved via derived.json"),
        )

        event = _try_mechanical_surface_resolution(
            entry, Config(repos=[], machines=[]), "merge conflict in derived.json",
            FakeGh(),
        )

        assert event is not None
        assert entry.state == PENDING
        # `FakeGh.get_branch_sha`/`get_branch_patch_id` both return `None`
        # by default — proving these were actually RE-FETCHED (and came
        # back empty) rather than left at their pre-push, now-stale values.
        assert entry.branch_head_sha is None
        assert entry.branch_patch_id is None
        assert entry.target_branch_head_sha is None

    def test_success_without_gh_ops_leaves_anchors_unrefreshed(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No *gh_ops* (the default) is a documented no-op for the re-anchor
        step — same fail-open convention as `live_anchor_entry` itself —
        not a crash."""
        from coord.conflict_fix import MechanicalSurfaceResolution
        from coord.merge_queue import _try_mechanical_surface_resolution

        entry = _entry(error=None)
        entry.state = CONFLICT
        entry.branch_head_sha = "stale-sha"
        monkeypatch.setattr(
            "coord.conflict_fix.attempt_mechanical_surface_resolution",
            lambda e, c: MechanicalSurfaceResolution(True, "resolved via derived.json"),
        )

        event = _try_mechanical_surface_resolution(
            entry, Config(repos=[], machines=[]), "merge conflict in derived.json",
        )

        assert event is not None
        assert entry.state == PENDING
        assert entry.branch_head_sha == "stale-sha"

    def test_resolver_exception_falls_through_without_raising(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Belt-and-suspenders: even though
        `attempt_mechanical_surface_resolution` guards every subprocess call
        it makes, an unexpected exception from it (or anything it calls)
        must still never escape into `process()` and abort the merge tick —
        it degrades to an ordinary decline."""
        from coord.merge_queue import _try_mechanical_surface_resolution

        entry = _entry(error="merge conflict in foo.py")
        entry.state = CONFLICT
        monkeypatch.setattr(
            "coord.conflict_fix.attempt_mechanical_surface_resolution",
            lambda e, c: (_ for _ in ()).throw(RuntimeError("unexpected")),
        )

        event = _try_mechanical_surface_resolution(
            entry, Config(repos=[], machines=[]), "merge conflict in foo.py",
        )

        assert event is None
        assert entry.state == CONFLICT
        assert entry.error == "merge conflict in foo.py"


# ── #3696: a dispatched conflict-fix cancels stale Test-stage legs ─────────


class TestDispatchConflictFixCancelsStaleSmokeLegs:
    """The rebase/force-push a conflict-fix performs replaces whatever head
    ``entry.branch`` currently points at — any Test-stage leg still
    ``running``/``pending`` against that branch was testing the commit this
    dispatch is about to replace. ``dispatch_conflict_fix`` must cancel it."""

    def _stale_smoke_leg(self, *, status: str = "running") -> Assignment:
        return Assignment(
            machine_name="server", repo_name="api", issue_number=1,
            issue_title="Test: Fix the thing",
            briefing="Smoke briefing.",
            assignment_id="smoke-3696", status=status,
            branch="issue-1-fix", dispatched_at=0.0, type="smoke",
        )

    def test_successful_dispatch_cancels_running_smoke_leg_on_same_branch(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        from coord.network import CancelResult

        cancelled: list[tuple[str, str]] = []

        def _fake_cancel(machine, assignment_id, **kwargs):
            cancelled.append((machine.name, assignment_id))
            return CancelResult(ok=True, status="cancelled")

        board = Board(active=[self._stale_smoke_leg()])
        client = _FakeHTTPClient({"id": "fix-id-3696"})
        with patch("coord.network.cancel_assignment", side_effect=_fake_cancel):
            result = dispatch_conflict_fix(
                _entry(), board, two_machine_config,
                http_client=client, prefer_machine="laptop",
            )

        assert result is not None
        assert cancelled == [("server", "smoke-3696")]

    def test_dispatch_leaves_unrelated_branch_smoke_legs_alone(
        self, two_machine_config: Config, coord_db,
    ) -> None:
        unrelated_leg = self._stale_smoke_leg()
        unrelated_leg.branch = "issue-999-other"
        board = Board(active=[unrelated_leg])
        client = _FakeHTTPClient({"id": "fix-id-3696b"})

        cancelled: list[str] = []
        with patch(
            "coord.network.cancel_assignment",
            side_effect=lambda machine, assignment_id, **kwargs: cancelled.append(
                assignment_id
            ),
        ):
            result = dispatch_conflict_fix(
                _entry(), board, two_machine_config,
                http_client=client, prefer_machine="laptop",
            )

        assert result is not None
        assert cancelled == []


# ── #3870: session-ends-on-turn-end prompt rule ─────────────────────────────


class TestSessionEndsOnTurnEndRule:
    """The quadraui#2034 leg rebased cleanly, launched the gate in the
    background, and ended its turn with "Waiting for the gate." — which
    ended the whole `-p` session before the push happened. Every worker-
    facing conflict-fix prompt must say explicitly that the session ends on
    turn end, so a worker doesn't repeat that shape."""

    def test_present_in_ordinary_conflict_fix_prompt(self) -> None:
        assert SESSION_ENDS_ON_TURN_END_RULE in CONFLICT_FIX_SYSTEM_PROMPT

    def test_present_in_semantic_escalation_prompt(self) -> None:
        assert SESSION_ENDS_ON_TURN_END_RULE in SEMANTIC_CONFLICT_SYSTEM_PROMPT

    def test_present_in_sealed_manifest_prompt(self) -> None:
        assert (
            SESSION_ENDS_ON_TURN_END_RULE in SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT
        )

    def test_present_in_stale_rebase_prompt(self) -> None:
        assert SESSION_ENDS_ON_TURN_END_RULE in STALE_REBASE_FIX_SYSTEM_PROMPT

    def test_present_in_reword_commit_prompt(self) -> None:
        assert SESSION_ENDS_ON_TURN_END_RULE in REWORD_COMMIT_FIX_SYSTEM_PROMPT

    def test_rule_calls_waiting_for_x_a_failure(self) -> None:
        lowered = SESSION_ENDS_ON_TURN_END_RULE.lower()
        assert "waiting for" in lowered
        assert "failure" in lowered

    def test_rule_tells_worker_to_push_before_final_message(self) -> None:
        lowered = SESSION_ENDS_ON_TURN_END_RULE.lower()
        assert "push" in lowered
        assert "before" in lowered


# ── final-message explanation for a leg that never pushed ──────────────────


class TestLooksLikePrematureWait:
    """A conflict-fix leg that provably didn't push gets its parked entry's
    text sharpened when its own final turn shows WHY: it backgrounded the
    gate and signed off waiting for it. Never a success/failure verdict of
    its own — `coord.reconcile._head_unmoved_verdict` owns that."""

    def test_true_for_a_backgrounded_gate_signoff(self) -> None:
        assert looks_like_premature_wait("Waiting for the gate.") is True

    def test_true_for_background_monitoring_phrasing(self) -> None:
        assert looks_like_premature_wait(
            "Running in the background, I'll wait for it to finish."
        ) is True

    def test_false_for_a_push_confirmation(self) -> None:
        assert looks_like_premature_wait(
            "### Summary\nRebased and pushed to origin/issue-1-fix."
        ) is False

    def test_false_for_a_sanctioned_stuck_giveup(self) -> None:
        """A worker that refused to guess and said so on a STUCK: line
        never pushed on purpose — a different shape, even when its wording
        happens to mention waiting."""
        assert looks_like_premature_wait(
            f"STUCK: {SEMANTIC_STUCK_MARKER} foo.py:1-9 — waiting for a "
            "human to decide which side wins"
        ) is False

    def test_false_for_none_or_empty(self) -> None:
        assert looks_like_premature_wait(None) is False
        assert looks_like_premature_wait("") is False


class TestDetectPrematureWait:
    def test_reads_local_log_file_plain_text(self, tmp_path) -> None:
        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebasing\nWaiting for the gate.\n")
        assert detect_premature_wait(log_path=str(log)) is True

    def test_local_log_file_with_sanctioned_giveup_is_false(self, tmp_path) -> None:
        log = tmp_path / "worker.log"
        log.write_text(f"STUCK: {SEMANTIC_STUCK_MARKER} foo.py:1-9\n")
        assert detect_premature_wait(log_path=str(log)) is False

    def test_reads_stream_json_log_and_uses_only_the_latest_turn(
        self, tmp_path,
    ) -> None:
        """An EARLIER turn announcing "pushing now" must not excuse a LATER
        turn that announces "waiting for the gate" and stops instead — only
        the latest assistant turn counts."""
        lines = [
            json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "text", "text": "STATUS: pushing now"},
                ]},
            }),
            json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "text", "text": "Waiting for the gate."},
                ]},
            }),
        ]
        log = tmp_path / "worker.log"
        log.write_text("\n".join(lines) + "\n")
        assert detect_premature_wait(log_path=str(log)) is True

    def test_stream_json_log_whose_last_turn_pushed_is_false(
        self, tmp_path,
    ) -> None:
        """The mirror case: an early "waiting for the tests" note followed
        by a real push must NOT read as a premature wait."""
        lines = [
            json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "text", "text": "Waiting for the tests."},
                ]},
            }),
            json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "text", "text": "Pushed with --force-with-lease."},
                ]},
            }),
        ]
        log = tmp_path / "worker.log"
        log.write_text("\n".join(lines) + "\n")
        assert detect_premature_wait(log_path=str(log)) is False

    def test_missing_log_and_no_host_is_false(self, tmp_path) -> None:
        assert detect_premature_wait(log_path=str(tmp_path / "nope.log")) is False

    def test_no_sources_is_false(self) -> None:
        assert detect_premature_wait() is False

    def test_falls_back_to_the_agent_log_endpoint(self) -> None:
        resp = MagicMock(text="Waiting for the gate.", raise_for_status=lambda: None)
        with patch("coord.conflict_fix.httpx.get", return_value=resp) as mock_get:
            assert detect_premature_wait(host="l", assignment_id="fix-1") is True
        assert "/logs/fix-1" in mock_get.call_args[0][0]

    def test_unreachable_agent_is_false(self) -> None:
        import httpx as _httpx

        with patch(
            "coord.conflict_fix.httpx.get",
            side_effect=_httpx.ConnectError("down"),
        ):
            assert detect_premature_wait(host="l", assignment_id="fix-1") is False
