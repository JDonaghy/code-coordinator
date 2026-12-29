"""End-to-end test for the #4489/#4491 stacked-children chain: drives a
fake two-issue chain through "stack -> parent lands -> child lands",
connecting three pieces that are otherwise only tested in isolation
elsewhere in this repo:

- `coord.reconcile.reconcile_stacked_children` — the sweep that notices the
  parent merged and rebases the child onto the new base
  (`tests/test_reconcile_stacked_children_4491.py` stubs out the actual
  git mechanics it calls).
- The real `coord.merge_queue.apply_stacked_child_plan` rebase-onto-and-push
  (`tests/test_merge_queue_stack_rebase_4491.py` exercises this directly,
  never through the sweep).
- `coord.merge_queue.merge_gate_failures` — confirms the child's merge gate
  is held while the parent is unmerged, and clears (with the SAME approved
  review, reaffirmed rather than re-reviewed) once the sweep lands it.

Also pins the idempotency fix: a second tick after the land must derive no
further plan, even though nothing about the board's own `Assignment`
objects changed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coord import sql
from coord.config import Config, Repo
from coord.db import get_connection
from coord.merge_queue import MERGED, merge_gate_failures, merged_issue_keys
from coord.models import Assignment, Board
from coord.reconcile import reconcile_stacked_children
from coord.state import (
    enqueue_drive_queue,
    get_drive_queue_entry,
    save_board,
    update_drive_queue_entry,
)


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
    )


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.email", "t@t.com"], path)
    _git(["config", "user.name", "Test"], path)


def _rev_parse(path: Path, ref: str) -> str:
    return _git(["rev-parse", ref], path).stdout.strip()


def _build_chain(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Bare ``origin`` plus a local checkout with ``issue-10-parent``
    (one commit on ``main``, editing ``parent.txt``) and ``issue-11-child``
    (branched off it, one more commit on a SEPARATE file, ``child.txt``, so
    the later rebase onto ``main`` is conflict-free). Returns
    ``(checkout, origin, parent_sha, child_sha)``."""
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    checkout = tmp_path / "checkout"

    _init_repo(seed)
    (seed / "base.txt").write_text("base\n")
    _git(["add", "."], seed)
    _git(["commit", "-qm", "base"], seed)

    _git(["checkout", "-qb", "issue-10-parent"], seed)
    (seed / "parent.txt").write_text("parent work\n")
    _git(["add", "."], seed)
    _git(["commit", "-qm", "parent work"], seed)
    parent_sha = _rev_parse(seed, "HEAD")

    _git(["checkout", "-qb", "issue-11-child"], seed)
    (seed / "child.txt").write_text("child work\n")
    _git(["add", "."], seed)
    _git(["commit", "-qm", "child work"], seed)
    child_sha = _rev_parse(seed, "HEAD")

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
    return checkout, origin, parent_sha, child_sha


class _FakeGhOps:
    """Never makes a real network call. `issue_is_closed`/`pr_is_merged`
    only matter for a parent NOT already caught by `merged_issue_keys` —
    this chain always is, so these just need to exist and answer "no"."""

    def get_issue_state(self, repo_github: str, issue_number: int) -> str:
        return "open"

    def issue_is_closed(self, repo_github: str, issue_number: int) -> bool:
        return False

    def pr_is_merged(self, repo_github: str, branch: str) -> bool:
        return False


class _FakeConfig:
    """`apply_stacked_child_plan` only ever calls `local_repo_dir(config,
    repo_name)` — the test injects that callable directly."""


@pytest.fixture(autouse=True)
def _isolated_coord_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("coord.state.COORD_DIR", tmp_path / "coord-state")


def test_stack_parent_lands_child_lands_without_a_new_review(
    tmp_path: Path, coord_db,
) -> None:
    checkout, origin, parent_sha, child_sha = _build_chain(tmp_path)

    config = Config(
        repos=[Repo(name="acme", github="acme/acme", default_branch="main")],
        machines=[],
    )

    parent = Assignment(
        machine_name="laptop", repo_name="acme", issue_number=10,
        issue_title="parent", status="done", assignment_id="parent-1",
        branch="issue-10-parent", type="work", dispatched_at=50.0,
    )
    child = Assignment(
        machine_name="laptop", repo_name="acme", issue_number=11,
        issue_title="child", status="done", assignment_id="child-1",
        branch="issue-11-child", type="work",
        stacked_on=f"acme#10@{parent_sha}", required_gates=["review"],
        dispatched_at=100.0,
    )
    review = Assignment(
        machine_name="laptop", repo_name="acme", issue_number=11,
        issue_title="review of child", status="done",
        assignment_id="review-1", type="review",
        review_of_assignment_id="child-1", review_verdict="approve",
        review_head_sha=child_sha,
    )
    board = Board(active=[], completed=[parent, child, review])
    # `_reaffirm_stacked_review`'s durable write (`record_review_reaffirm`)
    # looks the review assignment up in the `assignments` table by id, so
    # the board's in-memory objects need a real row to reaffirm against —
    # exactly as they would after the review worker's own dispatch.
    save_board(board)

    # The drive-queue row records the stack exactly as dispatch would have.
    enqueue_drive_queue("acme", 11)
    update_drive_queue_entry("acme", 11, stacked_on=f"acme#10@{parent_sha}")

    gh_ops = _FakeGhOps()

    def _gate_entry(branch_head_sha: str):
        from coord.merge_queue import QueuedMerge

        return QueuedMerge(
            assignment_id="child-1", repo_name="acme", repo_github="acme/acme",
            branch="issue-11-child", target_branch="main", issue_number=11,
            issue_title="child", required_gates=["review"],
            stacked_on=f"acme#10@{parent_sha}", branch_head_sha=branch_head_sha,
        )

    # --- Stacked: the merge gate holds on the unlanded parent. ---
    failures = merge_gate_failures(
        _gate_entry(child_sha), config, board, gh_ops=gh_ops,
    )
    assert any(f.gate == "stacked_parent" for f in failures)

    # --- Parent lands: record a real MERGED row, same as the live queue
    # would once `coord merge` actually lands it. ---
    conn = get_connection()
    sql.execute(
        conn,
        "INSERT INTO merge_queue (assignment_id, repo_name, repo_github, branch, "
        "target_branch, issue_number, issue_title, state) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("parent-1", "acme", "acme/acme", "issue-10-parent", "main", 10,
         "parent", MERGED),
    )
    conn.commit()
    assert ("acme", 10) in merged_issue_keys()

    # `main` fast-forwards to the parent's own commit, PLUS one more
    # unrelated commit (another sibling merged afterward) — so rebasing the
    # child onto `main`'s new tip genuinely replays its commit onto a NEW
    # parent, rather than a no-op "already there" rebase.
    _git(["checkout", "-qb", "main-landed", parent_sha], checkout)
    (checkout / "sibling.txt").write_text("another sibling landed too\n")
    _git(["add", "."], checkout)
    _git(["commit", "-qm", "sibling work"], checkout)
    _git(["push", "origin", "main-landed:refs/heads/main"], checkout)

    def _local_repo_dir(cfg, repo_name):
        return checkout

    actions = reconcile_stacked_children(
        board, config, gh_ops=gh_ops, local_repo_dir=_local_repo_dir,
    )
    assert any("land acme#11" in a for a in actions)

    # The drive-queue row's own `stacked_on` is now cleared — authoritative,
    # not the Assignment's frozen value.
    row = get_drive_queue_entry("acme", 11)
    assert row is not None
    assert row.get("stacked_on") == ""

    # The branch now carries exactly the child's own commit over `main`,
    # never the parent's (dropped by `git rebase --onto`).
    _git(["fetch", "origin"], checkout)
    count = _git(
        ["rev-list", "--count", "origin/main..origin/issue-11-child"], checkout,
    ).stdout.strip()
    assert count == "1"
    new_child_sha = _git(["rev-parse", "origin/issue-11-child"], checkout).stdout.strip()
    assert new_child_sha != child_sha

    # --- The review was reaffirmed onto the new head, not discarded — the
    # merge gate clears with the SAME approval, no new Work/Review leg. ---
    assert review.review_head_sha == new_child_sha

    failures_after_land = merge_gate_failures(
        _gate_entry(new_child_sha), config, board, gh_ops=gh_ops,
    )
    assert failures_after_land == []

    # --- Idempotency: a second tick, with the row's `stacked_on` now
    # genuinely cleared, must derive and apply no further plan — not a
    # repeat "land" against a branch that already merged, and not a
    # pointless fetch+rebase+force-push loop forever. ---
    second_actions = reconcile_stacked_children(
        board, config, gh_ops=gh_ops, local_repo_dir=_local_repo_dir,
    )
    assert second_actions == []
