"""Tests for issue claim detection (coord/claim.py)."""

from __future__ import annotations

import pytest

from coord.claim import (
    Claim,
    adopt_remote_branch_claim,
    claim_message,
    claim_remedy_hint,
    find_work_claim,
    has_active_branch_followup,
    has_active_followup,
    has_active_work_followup,
    superseding_work_row,
    tracked_work_like_assignment,
)
from coord.models import Assignment, Board


# ── Helpers ────────────────────────────────────────────────────────────────


def _active(
    *,
    issue: int,
    repo: str = "api",
    machine: str = "laptop",
    branch: str | None = "issue-{n}-fix",
    aid: str = "abc",
    type_: str = "work",
    review_of: str | None = None,
) -> Assignment:
    return Assignment(
        machine_name=machine,
        repo_name=repo,
        issue_number=issue,
        issue_title="test",
        status="running",
        branch=(branch.replace("{n}", str(issue)) if branch else None),
        assignment_id=aid,
        type=type_,
        review_of_assignment_id=review_of,
    )


# ── find_work_claim ─────────────────────────────────────────────────────────


def test_no_claim_returns_none_when_board_empty_and_no_remote_branch() -> None:
    board = Board()
    claim = find_work_claim(
        16, "api", "acme/api", board, branch_lookup=lambda repo, n: []
    )
    assert claim is None


def test_board_claim_detected_when_active_assignment_matches() -> None:
    board = Board(active=[_active(issue=16, machine="server", aid="srv-1")])
    claim = find_work_claim(
        16, "api", "acme/api", board, branch_lookup=lambda repo, n: []
    )
    assert claim is not None
    assert claim.source == "board"
    assert claim.machine_name == "server"
    assert claim.assignment_id == "srv-1"
    assert claim.branch == "issue-16-fix"


def test_board_claim_ignores_other_repo() -> None:
    board = Board(active=[_active(issue=16, repo="other")])
    claim = find_work_claim(
        16, "api", "acme/api", board, branch_lookup=lambda repo, n: []
    )
    assert claim is None


def test_board_claim_ignores_other_issue() -> None:
    board = Board(active=[_active(issue=99)])
    claim = find_work_claim(
        16, "api", "acme/api", board, branch_lookup=lambda repo, n: []
    )
    assert claim is None


def test_remote_branch_claim_detected_when_board_clean() -> None:
    board = Board()
    claim = find_work_claim(
        16, "api", "acme/api", board,
        branch_lookup=lambda repo, n: ["issue-16-add-thing"],
    )
    assert claim is not None
    assert claim.source == "remote_branch"
    assert claim.branch == "issue-16-add-thing"


def test_board_claim_takes_priority_over_remote() -> None:
    """Board claim is cheaper to detect and more specific — return it first."""
    board = Board(active=[_active(issue=16, machine="server")])
    claim = find_work_claim(
        16, "api", "acme/api", board,
        branch_lookup=lambda repo, n: ["issue-16-something"],
    )
    assert claim is not None
    assert claim.source == "board"


def test_branch_lookup_receives_repo_github_and_issue_number() -> None:
    seen: list[tuple[str, int]] = []

    def lookup(repo, n):
        seen.append((repo, n))
        return []

    find_work_claim(42, "api", "acme/api", Board(), branch_lookup=lookup)
    assert seen == [("acme/api", 42)]


# ── claim_message ───────────────────────────────────────────────────────────


def test_claim_message_for_board_includes_machine_and_branch() -> None:
    msg = claim_message(Claim(
        issue_number=16, repo_name="api", source="board",
        machine_name="server", assignment_id="srv-1", branch="issue-16-fix",
    ))
    assert "#16" in msg
    assert "api" in msg
    assert "server" in msg
    assert "srv-1" in msg
    assert "issue-16-fix" in msg


def test_claim_message_for_board_handles_missing_fields() -> None:
    msg = claim_message(Claim(
        issue_number=16, repo_name="api", source="board",
        machine_name=None, assignment_id=None, branch=None,
    ))
    # Doesn't crash, doesn't include "by None" or empty parens
    assert "#16" in msg
    assert "None" not in msg
    assert "()" not in msg


def test_claim_message_for_remote_branch() -> None:
    msg = claim_message(Claim(
        issue_number=16, repo_name="api", source="remote_branch",
        branch="issue-16-foo",
    ))
    assert "#16" in msg
    assert "remote branch" in msg
    assert "issue-16-foo" in msg


# ── claim_remedy_hint (#3103) ────────────────────────────────────────────────
# A board claim (dead session) and a remote_branch claim (leftover branch) need
# genuinely different remedies — `coord diagnose` can only clear the former.


def test_claim_remedy_hint_for_board_names_diagnose() -> None:
    hint = claim_remedy_hint(
        Claim(issue_number=100, repo_name="api", source="board", branch="issue-100-x"),
        "api", 100,
    )
    assert "coord diagnose api 100" in hint


def test_claim_remedy_hint_for_remote_branch_names_branch_delete_not_diagnose() -> None:
    hint = claim_remedy_hint(
        Claim(
            issue_number=122, repo_name="coord-portal", source="remote_branch",
            branch="issue-122-gate-a-amend-portal-epic-client-identity",
        ),
        "coord-portal", 122,
    )
    assert "git push origin --delete issue-122-gate-a-amend-portal-epic-client-identity" in hint
    # #3103: naming the wrong remedy is worse than naming none — `coord
    # diagnose` inspects board stages and cannot clear a remote_branch claim,
    # so it must not be offered here at all.
    assert "coord diagnose" not in hint


# ── adopt_remote_branch_claim (#3347) ────────────────────────────────────────
# A `remote_branch` claim means real, finished Work-stage output exists with
# no board row to attach it to (#611's branch-backfill sweep needs an
# EXISTING row and is a no-op here). Adopting it as a `done` work assignment
# lets the normal review/smoke auto-dispatch loop pick it up, instead of
# `coord assign` refusing outright and `coord drive` reading that refusal as
# a dispatch failure to retry and then block on.


def test_adopt_remote_branch_claim_builds_a_done_work_assignment() -> None:
    claim = Claim(
        issue_number=967, repo_name="vimcode", source="remote_branch",
        branch="issue-967-macos-textmetrics-hit-drift",
    )
    assignment = adopt_remote_branch_claim(
        claim,
        machine_name="macmini",
        repo_name="vimcode",
        issue_number=967,
        issue_title="macOS TextMetrics hit-test drift",
        required_gates=["review", "merge"],
        driven_by="drive:vimcode#967",
    )
    assert assignment.status == "done"
    assert assignment.type == "work"
    assert assignment.branch == "issue-967-macos-textmetrics-hit-drift"
    assert assignment.machine_name == "macmini"
    assert assignment.repo_name == "vimcode"
    assert assignment.issue_number == 967
    assert assignment.issue_title == "macOS TextMetrics hit-test drift"
    # #951: the same default a normal finished work row gets, so the
    # existing review/smoke auto-dispatch loop admits this row too.
    assert assignment.review_state == "pending"
    assert assignment.required_gates == ["review", "merge"]
    assert assignment.driven_by == "drive:vimcode#967"
    assert assignment.dispatched_at is not None
    assert assignment.finished_at is not None


def test_adopt_remote_branch_claim_id_is_deterministic() -> None:
    """A stable id (not the `save_board` fallback, which never mutates a
    thin client's in-memory copy) so a caller can report it immediately
    after `write_board`, and so re-adopting the same issue upserts the same
    row instead of piling up duplicates."""
    claim = Claim(issue_number=42, repo_name="api", source="remote_branch", branch="issue-42-x")
    a1 = adopt_remote_branch_claim(
        claim, machine_name="m", repo_name="api", issue_number=42, issue_title="t",
    )
    a2 = adopt_remote_branch_claim(
        claim, machine_name="m", repo_name="api", issue_number=42, issue_title="t",
    )
    assert a1.assignment_id == a2.assignment_id
    assert a1.assignment_id


def test_adopt_remote_branch_claim_rejects_a_board_source_claim() -> None:
    """Adoption only makes sense for a claim with nothing on the board —
    calling it on a `source="board"` claim would silently paper over a real
    duplicate-dispatch race instead of refusing it."""
    claim = Claim(
        issue_number=7, repo_name="api", source="board",
        machine_name="server", assignment_id="old-1",
    )
    with pytest.raises(ValueError):
        adopt_remote_branch_claim(
            claim, machine_name="m", repo_name="api", issue_number=7, issue_title="t",
        )


def test_adopt_remote_branch_claim_defaults_required_gates_to_empty() -> None:
    claim = Claim(issue_number=1, repo_name="api", source="remote_branch", branch="issue-1-x")
    assignment = adopt_remote_branch_claim(
        claim, machine_name="m", repo_name="api", issue_number=1, issue_title="t",
    )
    assert assignment.required_gates == []


def test_adopt_remote_branch_claim_defaults_type_to_work() -> None:
    claim = Claim(issue_number=1, repo_name="api", source="remote_branch", branch="issue-1-x")
    assignment = adopt_remote_branch_claim(
        claim, machine_name="m", repo_name="api", issue_number=1, issue_title="t",
    )
    assert assignment.type == "work"


def test_adopt_remote_branch_claim_honours_explicit_assignment_type() -> None:
    """#3347 review (non-blocking): the adopted row's `type` must match what
    THIS dispatch attempt would actually have used — plan-only or a labelled
    epic's `dispatch_type` — not always a hardcoded "work", since type-keyed
    guards elsewhere (e.g. #1314's epic auto-close guard) read this field."""
    claim = Claim(issue_number=1, repo_name="api", source="remote_branch", branch="issue-1-x")
    assignment = adopt_remote_branch_claim(
        claim, machine_name="m", repo_name="api", issue_number=1, issue_title="t",
        assignment_type="epic-decompose",
    )
    assert assignment.type == "epic-decompose"
    assert assignment.driven_by is None


# ── tracked_work_like_assignment (#4463) ────────────────────────────────────


def test_tracked_work_like_assignment_finds_matching_work_row() -> None:
    work = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="work-1", type="work", status="done",
        branch="issue-16-fix", dispatched_at=1.0,
    )
    board = Board(active=[], completed=[work])

    found = tracked_work_like_assignment(board, "api", 16, "issue-16-fix")

    assert found is work


def test_tracked_work_like_assignment_ignores_size_triage_row() -> None:
    """A `size-triage` row is the issue's ONLY board row, but it is not
    work-like — it must not count as "already tracked" (#4463)."""
    triage = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="triage-1", type="size-triage", status="done",
        branch="issue-16-size-triage-thing", dispatched_at=1.0,
    )
    board = Board(active=[], completed=[triage])

    found = tracked_work_like_assignment(board, "api", 16, "issue-16-fix")

    assert found is None


def test_tracked_work_like_assignment_ignores_a_different_branch() -> None:
    """A work-like row exists for the issue, but on a DIFFERENT branch
    than the one being asked about — it is real work, just not a claim on
    this specific branch (#4463)."""
    work = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="work-1", type="work", status="done",
        branch="issue-16-an-older-attempt", dispatched_at=1.0,
    )
    board = Board(active=[], completed=[work])

    found = tracked_work_like_assignment(board, "api", 16, "issue-16-fix")

    assert found is None


def test_tracked_work_like_assignment_counts_done_row_with_no_branch_yet() -> None:
    """A work row can finish `status=done` with `branch=None` before the
    #611/#1083 backfill sweep fills it in. It must still count as a claim
    on ANY branch for the issue, conservatively — otherwise the same work
    gets adopted a second time in that window (#4463 review)."""
    work = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="work-1", type="work", status="done",
        branch=None, dispatched_at=1.0,
    )
    board = Board(active=[], completed=[work])

    found = tracked_work_like_assignment(board, "api", 16, "issue-16-fix")

    assert found is work


def test_tracked_work_like_assignment_matches_test_author_and_mock_author() -> None:
    for type_ in ("test-author", "mock-author", "epic-decompose"):
        a = Assignment(
            machine_name="m", repo_name="api", issue_number=16, issue_title="t",
            assignment_id=f"{type_}-1", type=type_, status="done",
            branch="issue-16-fix", dispatched_at=1.0,
        )
        board = Board(active=[], completed=[a])

        assert tracked_work_like_assignment(board, "api", 16, "issue-16-fix") is a


# ── has_active_followup ─────────────────────────────────────────────────────


def test_has_active_followup_finds_in_flight_review() -> None:
    board = Board(active=[
        _active(issue=16, type_="review", review_of="work-1", aid="rev-1"),
    ])
    assert has_active_followup(
        board, of_assignment_id="work-1", assignment_type="review"
    )


def test_has_active_followup_distinguishes_type() -> None:
    """A review in flight should NOT block a smoke dispatch."""
    board = Board(active=[
        _active(issue=16, type_="review", review_of="work-1"),
    ])
    assert not has_active_followup(
        board, of_assignment_id="work-1", assignment_type="smoke"
    )


def test_has_active_followup_distinguishes_target_assignment() -> None:
    """A review of one work assignment shouldn't block reviews of another."""
    board = Board(active=[
        _active(issue=16, type_="review", review_of="work-1"),
    ])
    assert not has_active_followup(
        board, of_assignment_id="work-2", assignment_type="review"
    )


def test_has_active_followup_returns_false_for_none_target() -> None:
    """No work assignment ID → can't dedupe; allow the dispatch."""
    board = Board(active=[_active(issue=16, type_="review", review_of=None)])
    assert not has_active_followup(
        board, of_assignment_id=None, assignment_type="review"
    )


# ── Integration: dispatch_review / dispatch_smoke respect the dedupe ────────


def test_dispatch_review_skipped_when_followup_already_active() -> None:
    """When a review for the same work assignment is in flight, skip."""
    from coord.config import Config, ReviewsConfig
    from coord.models import Machine, Repo
    from coord.review import dispatch_review

    repo = Repo(name="api", github="acme/api", depends_on=[], default_branch="main")
    cfg = Config(
        repos=[repo],
        machines=[
            Machine(name="laptop", host="laptop.tail", repos=["api"],
                    repo_paths={"api": "/w"}, capabilities=[]),
            Machine(name="server", host="server.tail", repos=["api"],
                    repo_paths={"api": "/s"}, capabilities=[]),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
    )

    completed = Assignment(
        machine_name="laptop", repo_name="api", issue_number=16,
        issue_title="X", status="done", branch="issue-16-fix",
        assignment_id="work-1", type="work",
    )
    existing_review = _active(
        issue=16, type_="review", review_of="work-1", aid="rev-existing"
    )
    board = Board(active=[existing_review])

    class _Client:
        def __init__(self):
            self.calls = 0

        def post(self, url, *, json, timeout):
            self.calls += 1
            raise AssertionError("should not be called when deduped")

    client = _Client()
    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    assert client.calls == 0


def test_dispatch_smoke_skipped_when_followup_already_active() -> None:
    from coord.config import Config, SmokeRule, SmokeTestsConfig
    from coord.models import Machine, Repo
    from coord.smoke import dispatch_smoke

    repo = Repo(name="api", github="acme/api", depends_on=[], default_branch="main")
    cfg = Config(
        repos=[repo],
        machines=[
            Machine(name="laptop", host="laptop.tail", repos=["api"],
                    repo_paths={"api": "/w"}, capabilities=["gtk"]),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            capability_rules=[SmokeRule(files=["src/"], requires=["gtk"])],
        ),
    )

    completed = Assignment(
        machine_name="laptop", repo_name="api", issue_number=16,
        issue_title="X", status="done", branch="issue-16-fix",
        assignment_id="work-1", type="work",
    )
    existing_smoke = _active(
        issue=16, type_="smoke", review_of="work-1", aid="smoke-existing"
    )
    board = Board(active=[existing_smoke])

    class _Client:
        def post(self, url, *, json, timeout):
            raise AssertionError("should not be called when deduped")

    result = dispatch_smoke(
        completed, board, cfg,
        http_client=_Client(),
        diff_lookup=lambda repo, branch: ["src/main.c"],
    )
    assert result is None


# ── Claim filtering by status and type ────────────────────────────────────


def test_failed_assignment_does_not_block_claim() -> None:
    failed = _active(issue=42, aid="old-fail")
    failed.status = "failed"
    board = Board(active=[failed])
    claim = find_work_claim(42, "api", "acme/api", board, branch_lookup=lambda *a: [])
    assert claim is None


def test_plan_assignment_does_not_block_claim() -> None:
    plan = _active(issue=42, type_="plan", aid="plan-1")
    board = Board(active=[plan])
    claim = find_work_claim(42, "api", "acme/api", board, branch_lookup=lambda *a: [])
    assert claim is None


def test_review_assignment_does_not_block_claim() -> None:
    review = _active(issue=42, type_="review", aid="rev-1", review_of="work-1")
    board = Board(active=[review])
    claim = find_work_claim(42, "api", "acme/api", board, branch_lookup=lambda *a: [])
    assert claim is None


def test_smoke_assignment_does_not_block_claim() -> None:
    smoke = _active(issue=42, type_="smoke", aid="smoke-1", review_of="work-1")
    board = Board(active=[smoke])
    claim = find_work_claim(42, "api", "acme/api", board, branch_lookup=lambda *a: [])
    assert claim is None


def test_chat_assignment_does_not_block_claim() -> None:
    """#1059: a "Chat about issue" session (#628) is read-only/diagnostic —
    a stale one left on an issue must not permanently wedge a real dispatch
    (reproduced against issue #1041's dangling Gate-A claim)."""
    chat = _active(issue=42, type_="chat", aid="chat-1")
    board = Board(active=[chat])
    claim = find_work_claim(42, "api", "acme/api", board, branch_lookup=lambda *a: [])
    assert claim is None


def test_troubleshoot_assignment_does_not_block_claim() -> None:
    """#1059: "troubleshoot" is the legacy predecessor of "chat" (#628) —
    same read-only/advisory-only treatment in coord/issue_store.py, same
    exemption here."""
    troubleshoot = _active(issue=42, type_="troubleshoot", aid="ts-1")
    board = Board(active=[troubleshoot])
    claim = find_work_claim(42, "api", "acme/api", board, branch_lookup=lambda *a: [])
    assert claim is None


def test_running_work_assignment_still_blocks_claim() -> None:
    work = _active(issue=42, type_="work", aid="work-1")
    board = Board(active=[work])
    claim = find_work_claim(42, "api", "acme/api", board, branch_lookup=lambda *a: [])
    assert claim is not None
    assert claim.source == "board"


# ── has_active_work_followup (#459) ─────────────────────────────────────────


def test_has_active_work_followup_detects_running_work() -> None:
    """A running work assignment for the same issue blocks review dispatch."""
    board = Board(active=[_active(issue=16, repo="api", type_="work", aid="work-2")])
    assert has_active_work_followup(board, repo_name="api", issue_number=16)


def test_has_active_work_followup_detects_conflict_fix() -> None:
    """A running conflict-fix for the same issue also blocks review dispatch."""
    board = Board(active=[_active(issue=16, repo="api", type_="conflict-fix", aid="cf-1")])
    assert has_active_work_followup(board, repo_name="api", issue_number=16)


def test_has_active_work_followup_ignores_other_issue() -> None:
    board = Board(active=[_active(issue=99, repo="api", type_="work", aid="work-x")])
    assert not has_active_work_followup(board, repo_name="api", issue_number=16)


def test_has_active_work_followup_ignores_other_repo() -> None:
    board = Board(active=[_active(issue=16, repo="other", type_="work", aid="work-y")])
    assert not has_active_work_followup(board, repo_name="api", issue_number=16)


def test_has_active_work_followup_ignores_review_type() -> None:
    """An active review should not trigger the work-followup guard."""
    board = Board(active=[
        _active(issue=16, repo="api", type_="review", review_of="work-1", aid="rev-1"),
    ])
    assert not has_active_work_followup(board, repo_name="api", issue_number=16)


def test_has_active_work_followup_ignores_failed_work() -> None:
    """A failed work assignment is not 'active' — should not block."""
    failed = _active(issue=16, repo="api", type_="work", aid="work-bad")
    failed.status = "failed"
    board = Board(active=[failed])
    assert not has_active_work_followup(board, repo_name="api", issue_number=16)


def test_has_active_work_followup_returns_false_for_empty_board() -> None:
    assert not has_active_work_followup(Board(), repo_name="api", issue_number=16)


# ── Integration: dispatch_review respects the work-followup guard (#459) ────


def test_dispatch_review_skipped_when_active_work_rewriting_branch() -> None:
    """dispatch_review returns None when a work assignment is actively running
    for the same issue, even if the completed assignment has no review yet."""
    from coord.config import Config, ReviewsConfig
    from coord.models import Machine, Repo
    from coord.review import dispatch_review

    repo = Repo(name="api", github="acme/api", depends_on=[], default_branch="main")
    cfg = Config(
        repos=[repo],
        machines=[
            Machine(name="laptop", host="laptop.tail", repos=["api"],
                    repo_paths={"api": "/w"}, capabilities=[]),
            Machine(name="server", host="server.tail", repos=["api"],
                    repo_paths={"api": "/s"}, capabilities=[]),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
    )

    completed = Assignment(
        machine_name="laptop", repo_name="api", issue_number=16,
        issue_title="X", status="done", branch="issue-16-fix",
        assignment_id="work-1", type="work",
    )
    # A coord-bounce fix (work type) is actively rewriting the branch.
    active_fix = _active(issue=16, repo="api", type_="work", aid="work-2")
    board = Board(active=[active_fix])

    class _Client:
        def post(self, url, *, json, timeout):
            raise AssertionError("should not POST a review while fix is live")

    result = dispatch_review(
        completed, board, cfg,
        http_client=_Client(),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    # #1627: the guard names itself on the assignment so a caller (the
    # `coord review` CLI, chiefly) can report why instead of guessing —
    # and points at the phantom-row remedy (`coord diagnose`) since a dead
    # fix worker leaving status=running behind looks identical to this.
    assert completed.review_dispatch_reason is not None
    assert "actively rewriting the branch" in completed.review_dispatch_reason
    assert "coord diagnose api 16" in completed.review_dispatch_reason


def test_dispatch_review_proceeds_when_no_active_work() -> None:
    """dispatch_review proceeds normally when there's no active work for the issue."""
    from unittest.mock import patch
    from coord.config import Config, ReviewsConfig
    from coord.models import Machine, Repo
    from coord.review import dispatch_review

    repo = Repo(name="api", github="acme/api", depends_on=[], default_branch="main")
    cfg = Config(
        repos=[repo],
        machines=[
            Machine(name="laptop", host="laptop.tail", repos=["api"],
                    repo_paths={"api": "/w"}, capabilities=[]),
            Machine(name="server", host="server.tail", repos=["api"],
                    repo_paths={"api": "/s"}, capabilities=[]),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
    )

    completed = Assignment(
        machine_name="laptop", repo_name="api", issue_number=16,
        issue_title="X", status="done", branch="issue-16-fix",
        assignment_id="work-1", type="work",
    )
    board = Board()  # No active assignments — review should proceed.

    posted: list[dict] = []

    class _Client:
        def post(self, url, *, json, timeout):
            posted.append(json)

            class _Resp:
                def raise_for_status(self):
                    pass
                def json(self):
                    return {"assignment_id": "rev-new"}
            return _Resp()

    result = dispatch_review(
        completed, board, cfg,
        http_client=_Client(),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is not None
    assert posted, "expected an HTTP POST to dispatch the review"


# ── merged-branch filter: stale merged branches don't block work ─────────────
# A fully-merged issue-N-* branch (e.g. a PR head not auto-deleted) must NOT be
# treated as an active claim — otherwise it blocks new work on the issue forever
# (the chat→work block on a long-merged branch).


def _gh_stub(default_branch: str, ahead_by: dict[str, int]):
    """github_ops._gh stub: serves the repo default branch and per-head compare
    `ahead_by` based on the API path (`_gh("api", "<path>")`)."""
    import json

    def _fake(*args, **kwargs):
        path = args[1] if len(args) > 1 else ""
        if "/compare/" in path:
            head = path.split("...", 1)[1]
            return json.dumps({"ahead_by": ahead_by.get(head, 1)})
        return json.dumps({"default_branch": default_branch})

    return _fake


def test_drop_merged_branches_drops_fully_merged(monkeypatch) -> None:
    import coord.claim as claim_mod

    monkeypatch.setattr("coord.github_ops._gh", _gh_stub("main", {"issue-9-done": 0}))
    assert claim_mod._drop_merged_branches("acme/api", ["issue-9-done"]) == []


def test_drop_merged_branches_keeps_unmerged(monkeypatch) -> None:
    import coord.claim as claim_mod

    monkeypatch.setattr("coord.github_ops._gh", _gh_stub("main", {"issue-9-live": 3}))
    assert claim_mod._drop_merged_branches("acme/api", ["issue-9-live"]) == [
        "issue-9-live"
    ]


def test_drop_merged_branches_keeps_on_compare_error(monkeypatch) -> None:
    import json

    import coord.claim as claim_mod

    def _fake(*a, **k):
        if "/compare/" in a[1]:
            raise RuntimeError("gh down")
        return json.dumps({"default_branch": "main"})

    monkeypatch.setattr("coord.github_ops._gh", _fake)
    assert claim_mod._drop_merged_branches("acme/api", ["issue-9-x"]) == ["issue-9-x"]


def test_drop_merged_branches_keeps_when_default_unknown(monkeypatch) -> None:
    import coord.claim as claim_mod

    def _boom(*a, **k):
        raise RuntimeError("gh down")

    monkeypatch.setattr("coord.github_ops._gh", _boom)
    assert claim_mod._drop_merged_branches("acme/api", ["issue-9-x"]) == ["issue-9-x"]


def test_drop_merged_branches_drops_squash_merged_branch(monkeypatch) -> None:
    """#3103: a squash merge lands the PR's content as a NEW commit on the
    default branch — the branch's own commits are never ancestors of it, so
    `ahead_by` stays nonzero forever even though the work fully landed. The
    branch must still be dropped once `pr_is_merged` (GitHub's own PR state,
    not commit ancestry) confirms the merge.
    """
    import coord.claim as claim_mod
    from coord import github_ops

    # Ancestry alone would keep this branch forever (ahead_by never 0 for a
    # squash merge) — assert the stub proves that, then assert pr_is_merged
    # overrides it.
    monkeypatch.setattr(
        "coord.github_ops._gh", _gh_stub("main", {"issue-122-amend": 3})
    )
    monkeypatch.setattr(github_ops, "pr_is_merged", lambda repo, b: True)
    assert claim_mod._drop_merged_branches("acme/portal", ["issue-122-amend"]) == []


def test_drop_merged_branches_keeps_branch_when_pr_open_and_ahead(monkeypatch) -> None:
    """No regression: an active branch with an open (or absent) PR, and still
    ahead of default, remains a claim."""
    import coord.claim as claim_mod
    from coord import github_ops

    monkeypatch.setattr(
        "coord.github_ops._gh", _gh_stub("main", {"issue-122-live": 2})
    )
    monkeypatch.setattr(github_ops, "pr_is_merged", lambda repo, b: False)
    assert claim_mod._drop_merged_branches("acme/portal", ["issue-122-live"]) == [
        "issue-122-live"
    ]


def test_find_work_claim_skips_squash_merged_remote_branch(monkeypatch) -> None:
    """End-to-end repro of #3103: a squash-merged Gate-A amend branch must not
    permanently claim the tracking issue just because it's still "ahead" by
    commit ancestry."""
    import json

    from coord import github_ops

    def _fake(*args, **kwargs):
        path = args[1]
        if "matching-refs" in path:
            return json.dumps(
                [{"ref": "refs/heads/issue-122-gate-a-amend-portal-epic"}]
            )
        if "/compare/" in path:
            return json.dumps({"ahead_by": 4})  # never 0 for a squash merge
        return json.dumps({"default_branch": "main"})

    monkeypatch.setattr("coord.github_ops._gh", _fake)
    monkeypatch.setattr(github_ops, "pr_is_merged", lambda repo, b: True)
    assert find_work_claim(122, "coord-portal", "acme/portal", Board()) is None


def test_find_work_claim_skips_merged_remote_branch(monkeypatch) -> None:
    """End-to-end: a fully-merged issue-N-* branch must NOT claim the issue."""
    import json

    def _fake(*args, **kwargs):
        path = args[1]
        if "matching-refs" in path:
            return json.dumps([{"ref": "refs/heads/issue-319-old"}])
        if "/compare/" in path:
            return json.dumps({"ahead_by": 0})  # fully merged
        return json.dumps({"default_branch": "main"})

    monkeypatch.setattr("coord.github_ops._gh", _fake)
    # No branch_lookup override → exercises _default_branch_lookup + the filter.
    assert find_work_claim(319, "api", "acme/api", Board()) is None


def test_find_work_claim_still_blocks_unmerged_remote_branch(monkeypatch) -> None:
    """An unmerged issue-N-* branch still claims the issue (no regression)."""
    import json

    def _fake(*args, **kwargs):
        path = args[1]
        if "matching-refs" in path:
            return json.dumps([{"ref": "refs/heads/issue-319-active"}])
        if "/compare/" in path:
            return json.dumps({"ahead_by": 2})  # unmerged work
        return json.dumps({"default_branch": "main"})

    monkeypatch.setattr("coord.github_ops._gh", _fake)
    claim = find_work_claim(319, "api", "acme/api", Board())
    assert claim is not None
    assert claim.branch == "issue-319-active"


def test_list_matching_remote_branches_includes_merged_and_unmerged(monkeypatch) -> None:
    """#3376: `list_matching_remote_branches` is the UNFILTERED lookup
    `any_matching_branch_merged` needs — unlike `_default_branch_lookup`
    (claim detection), it must NOT drop a branch just because it merged."""
    import json

    import coord.claim as claim_mod

    def _fake(*args, **kwargs):
        path = args[1]
        if "matching-refs" in path:
            return json.dumps([
                {"ref": "refs/heads/issue-500-done"},
                {"ref": "refs/heads/issue-500-followup"},
            ])
        return "{}"

    monkeypatch.setattr("coord.github_ops._gh", _fake)
    assert claim_mod.list_matching_remote_branches("acme/api", 500) == [
        "issue-500-done", "issue-500-followup",
    ]


def test_list_matching_remote_branches_empty_on_gh_error(monkeypatch) -> None:
    import coord.claim as claim_mod

    def _boom(*a, **k):
        raise RuntimeError("gh down")

    monkeypatch.setattr("coord.github_ops._gh", _boom)
    assert claim_mod.list_matching_remote_branches("acme/api", 500) == []


def _gh_stub_with_matching_refs(branches, default_branch, ahead_by):
    """Like `_gh_stub`, but also answers the `matching-refs` lookup
    `list_matching_remote_branches` makes first — `_gh_stub` alone only
    covers `/compare/` and `default_branch`, which is all `_drop_merged_
    branches` (given an already-known branch list) ever needed."""
    import json

    def _fake(*args, **kwargs):
        path = args[1] if len(args) > 1 else ""
        if "matching-refs" in path:
            return json.dumps([{"ref": f"refs/heads/{b}"} for b in branches])
        if "/compare/" in path:
            head = path.split("...", 1)[1]
            return json.dumps({"ahead_by": ahead_by.get(head, 1)})
        return json.dumps({"default_branch": default_branch})

    return _fake


def test_any_matching_branch_merged_true_when_pr_merged(monkeypatch) -> None:
    """#3376: the `branch_merged` predicate `coord.dispatch_liveness.
    github_issue_liveness_fetcher` needs — a merged `issue-N-*` branch must
    read `True` even though `_default_branch_lookup`'s own filtered list
    would come back empty for the same input."""
    import coord.claim as claim_mod
    from coord import github_ops

    monkeypatch.setattr(
        "coord.github_ops._gh",
        _gh_stub_with_matching_refs(["issue-9-done"], "main", {"issue-9-done": 0}),
    )
    # #4061: "merged" for this guard is decided by a confirmed merged PR,
    # never bare `ahead_by == 0` ancestry — mock the PR state explicitly.
    monkeypatch.setattr(github_ops, "pr_is_merged", lambda repo, b: True)
    assert claim_mod.any_matching_branch_merged("acme/api", 9) is True


def test_any_matching_branch_merged_false_when_unmerged(monkeypatch) -> None:
    import coord.claim as claim_mod

    monkeypatch.setattr(
        "coord.github_ops._gh",
        _gh_stub_with_matching_refs(["issue-9-live"], "main", {"issue-9-live": 3}),
    )
    assert claim_mod.any_matching_branch_merged("acme/api", 9) is False


def test_any_matching_branch_merged_false_when_no_branch_exists(monkeypatch) -> None:
    """No `issue-N-*` branch on the remote at all — nothing to have merged,
    must not be confused with "merged" (fail toward NOT refusing dispatch)."""
    import json

    import coord.claim as claim_mod

    def _fake(*args, **kwargs):
        if "matching-refs" in args[1]:
            return json.dumps([])
        return "{}"

    monkeypatch.setattr("coord.github_ops._gh", _fake)
    assert claim_mod.any_matching_branch_merged("acme/api", 9) is False


def test_any_matching_branch_merged_false_on_gh_error(monkeypatch) -> None:
    import coord.claim as claim_mod

    def _boom(*a, **k):
        raise RuntimeError("gh down")

    monkeypatch.setattr("coord.github_ops._gh", _boom)
    assert claim_mod.any_matching_branch_merged("acme/api", 9) is False


def test_any_matching_branch_merged_scoped_branch_ignores_merged_siblings(
    monkeypatch,
) -> None:
    """#3436/#3442: reproduces vimcode#1156's shape — a zero-commit
    `issue-{N}-*` review-leg branch (cut from the default-branch tip, never
    diverged, no PR of its own) alongside the one real, unmerged work
    branch. A caller that names the ACTUAL branch in play must get an
    answer scoped to just that branch, not "did anything for this issue
    ever merge" — and #3442: the issue-scoped fallback (no ``branch=``)
    must ALSO see past a review-leg sibling now, since it's the fallback a
    plain `coord assign` (nothing dispatched yet, no branch to scope to)
    actually hits.

    #4061: the review-leg sibling sitting at `ahead_by == 0` with no PR is
    exactly the zero-commit-residue shape this guard must NOT read as
    merged, scoped-branch ask or not — an explicit ask about that exact
    branch gets the same answer as the issue-scoped fallback now that
    ancestry alone no longer counts.
    """
    import coord.claim as claim_mod

    monkeypatch.setattr(
        "coord.github_ops._gh",
        _gh_stub_with_matching_refs(
            ["issue-1156-review-fix-1", "issue-1156-real-work"],
            "main",
            {"issue-1156-review-fix-1": 0, "issue-1156-real-work": 5},
        ),
    )
    # No branch named: falls back to the issue-scoped check, which now
    # excludes the review-leg sibling as not-evidence-of-anything (#3442)
    # and finds the real work branch unmerged.
    assert claim_mod.any_matching_branch_merged("acme/api", 1156) is False
    # Scoped to the real, unmerged work branch: must NOT report merged.
    assert claim_mod.any_matching_branch_merged(
        "acme/api", 1156, branch="issue-1156-real-work"
    ) is False
    # Scoped to the review-leg sibling itself: still NOT merged (#4061) — it
    # has no merged PR, and `ahead_by == 0` alone no longer counts.
    assert claim_mod.any_matching_branch_merged(
        "acme/api", 1156, branch="issue-1156-review-fix-1"
    ) is False


def test_any_matching_branch_merged_issue_scoped_ignores_review_and_smoke_legs(
    monkeypatch,
) -> None:
    """#3442: vimcode#523/#526's exact shape — an `issue-{N}-review-*` leg
    branch (and an `issue-{N}-smoke-*` leg branch) at `ahead_by == 0`,
    alongside the real, unmerged work branch. `any_matching_branch_merged`
    with no *branch* (the `coord assign`/dispatch-liveness fallback that
    trips before any branch is known) must refuse to treat either leg as
    evidence the issue's real work merged."""
    import coord.claim as claim_mod

    monkeypatch.setattr(
        "coord.github_ops._gh",
        _gh_stub_with_matching_refs(
            [
                "issue-523-review-track-a-phase-0b-wire-board-actio",
                "issue-523-smoke-track-a-phase-0b-wire-board-action",
                "issue-523-track-a-phase-0b-wire-board-actions-to-p",
            ],
            "develop",
            {
                "issue-523-review-track-a-phase-0b-wire-board-actio": 0,
                "issue-523-smoke-track-a-phase-0b-wire-board-action": 2,
                "issue-523-track-a-phase-0b-wire-board-actions-to-p": 2,
            },
        ),
    )
    assert claim_mod.any_matching_branch_merged("acme/vimcode", 523) is False


def test_any_matching_branch_merged_issue_scoped_ignores_gate_b_leg(
    monkeypatch,
) -> None:
    """#3442 review follow-up: a milestone tracking issue with a completed
    Gate B verdict (`coord.gate_b`'s dispatch is `type="review"`, doesn't
    pin `target_branch`, and mints its own throwaway
    `issue-{N}-gate-b-...` branch exactly like a `[review]`/`[smoke]`
    leg) sitting at `ahead_by == 0` alongside the real, unmerged
    milestone work branch. `any_matching_branch_merged` with no *branch*
    (the `coord assign`/dispatch-liveness fallback that trips before any
    branch is known — the exact path a fresh dispatch on a tracking issue
    hits) must not treat the gate-b leg as evidence the real work
    merged."""
    import coord.claim as claim_mod

    monkeypatch.setattr(
        "coord.github_ops._gh",
        _gh_stub_with_matching_refs(
            [
                "issue-900-gate-b-ms-900-milestone-verdict",
                "issue-900-track-a-phase-1-milestone-work",
            ],
            "develop",
            {
                "issue-900-gate-b-ms-900-milestone-verdict": 0,
                "issue-900-track-a-phase-1-milestone-work": 3,
            },
        ),
    )
    assert claim_mod.any_matching_branch_merged("acme/vimcode", 900) is False


def test_any_matching_branch_merged_issue_scoped_ignores_size_triage_leg(
    monkeypatch,
) -> None:
    """#3975: quadraui#2304's exact shape — a zero-commit
    `issue-{N}-size-triage-*` branch (cut from the default branch's tip by
    the read-only size-triage leg) sitting at `ahead_by == 0`, with no real
    work branch dispatched yet. `any_matching_branch_merged` with no
    *branch* (the dispatch-liveness fallback a re-queued Work dispatch
    hits right after the triage leg says `proceed`) must not read the
    triage branch as "this issue's work already merged" — that misread is
    exactly what refused the Work dispatch in the incident."""
    import coord.claim as claim_mod

    monkeypatch.setattr(
        "coord.github_ops._gh",
        _gh_stub_with_matching_refs(
            ["issue-2304-size-triage-shared-app-layer-2a-widgetid"],
            "develop",
            {"issue-2304-size-triage-shared-app-layer-2a-widgetid": 0},
        ),
    )
    assert claim_mod.any_matching_branch_merged("acme/vimcode", 2304) is False


def test_any_matching_branch_merged_false_for_zero_commit_work_leg_residue(
    monkeypatch,
) -> None:
    """#4061: quadraui#2539's exact shape — a `type="work"` leg (not an
    observer-leg tag) that premise-refused, leaving its `issue-{N}-*`
    branch sitting at the base's tip with no PR ever opened. `ahead_by ==
    0` alone must not read this as "already merged" — that misread
    permanently refused every later dispatch for the issue, requiring a
    refile even though nothing had ever landed."""
    import coord.claim as claim_mod
    from coord import github_ops

    monkeypatch.setattr(
        "coord.github_ops._gh",
        _gh_stub_with_matching_refs(
            ["issue-2539-shared-remove-the-slot-extra-api-and-col"],
            "develop",
            {"issue-2539-shared-remove-the-slot-extra-api-and-col": 0},
        ),
    )
    monkeypatch.setattr(github_ops, "pr_is_merged", lambda repo, b: False)
    # Issue-scoped fallback (no branch dispatched yet, e.g. a plain `coord
    # assign` right after `clear-refusal`):
    assert claim_mod.any_matching_branch_merged("acme/vimcode", 2539) is False
    # Scoped to the exact residue branch (a retry/requeue that already
    # knows its own branch name):
    assert claim_mod.any_matching_branch_merged(
        "acme/vimcode", 2539, branch="issue-2539-shared-remove-the-slot-extra-api-and-col"
    ) is False


def test_any_matching_branch_merged_true_for_squash_merged_branch(monkeypatch) -> None:
    """#4061: a GENUINELY merged branch must still refuse dispatch — squash
    merges never bring `ahead_by` to 0 (#3103), so a confirmed merged PR is
    the only signal this guard needs, and it must still fire."""
    import coord.claim as claim_mod
    from coord import github_ops

    monkeypatch.setattr(
        "coord.github_ops._gh",
        _gh_stub_with_matching_refs(
            ["issue-122-amend"], "main", {"issue-122-amend": 3}  # never 0, squash
        ),
    )
    monkeypatch.setattr(github_ops, "pr_is_merged", lambda repo, b: True)
    assert claim_mod.any_matching_branch_merged(
        "acme/portal", 122, branch="issue-122-amend"
    ) is True
    assert claim_mod.any_matching_branch_merged("acme/portal", 122) is True


def test_is_observer_leg_branch_matches_review_scoped_review_smoke_and_gate_b() -> None:
    """#3442/#3975: the exact prefixes review/smoke/gate-b/size-triage legs
    mint, and nothing else — a bare `issue-N-review` (no trailing content)
    and the slugified `issue-N-review-...`/`issue-N-scoped-review-...`/
    `issue-N-smoke-...`/`issue-N-gate-b-...`/`issue-N-size-triage-...` shapes
    all match; an unrelated branch, or one that merely CONTAINS "review"
    past the issue-number prefix, must not."""
    import coord.claim as claim_mod

    assert claim_mod._is_observer_leg_branch("issue-9-review", 9) is True
    assert claim_mod._is_observer_leg_branch("issue-9-review-fix-1", 9) is True
    assert claim_mod._is_observer_leg_branch(
        "issue-9-scoped-review-sealed-path", 9
    ) is True
    assert claim_mod._is_observer_leg_branch("issue-9-smoke-track-a", 9) is True
    assert claim_mod._is_observer_leg_branch(
        "issue-9-gate-b-ms-9-milestone-verdict", 9
    ) is True
    assert claim_mod._is_observer_leg_branch(
        "issue-9-size-triage-shared-app-layer", 9
    ) is True
    assert claim_mod._is_observer_leg_branch("issue-9-real-work", 9) is False
    assert claim_mod._is_observer_leg_branch(
        "issue-9-reviewer-onboarding", 9
    ) is False


# ── #1553: has_active_work_followup keys on the EFFECTIVE issue ─────────────


def test_has_active_work_followup_keys_on_for_issue_number() -> None:
    """A slice fix booked under a tracking issue guards the CHILD, not the epic.

    `coord acceptance author <repo> <tracking> --issue N` records
    `issue_number = <tracking>` (the whole milestone's slices share one
    branch/PR) and `for_issue_number = N`. The guard must follow the child.
    """
    fix = _active(issue=1120, repo="api", type_="work", aid="fix-1124")
    fix.for_issue_number = 1124
    board = Board(active=[fix])
    assert has_active_work_followup(board, repo_name="api", issue_number=1124)


def test_has_active_work_followup_does_not_block_the_tracking_issue() -> None:
    """A child's slice fix must not block review dispatch on the epic itself."""
    fix = _active(issue=1120, repo="api", type_="work", aid="fix-1124")
    fix.for_issue_number = 1124
    board = Board(active=[fix])
    assert not has_active_work_followup(board, repo_name="api", issue_number=1120)


def test_has_active_work_followup_does_not_block_a_sibling_child() -> None:
    """#1553's cross-child stall: two children's slices share one issue_number.

    Before the effective-issue keying, an in-flight fix for child #1124 made
    the guard fire for child #1125 too (both rows carry issue_number 1120),
    silently stalling review dispatch for an unrelated issue.
    """
    fix = _active(issue=1120, repo="api", type_="work", aid="fix-1124")
    fix.for_issue_number = 1124
    board = Board(active=[fix])
    assert not has_active_work_followup(board, repo_name="api", issue_number=1125)


def test_has_active_work_followup_unchanged_for_ordinary_work() -> None:
    """No `for_issue_number` → identical behaviour to before #1553."""
    board = Board(active=[_active(issue=16, repo="api", type_="work", aid="w")])
    assert has_active_work_followup(board, repo_name="api", issue_number=16)
    assert not has_active_work_followup(board, repo_name="api", issue_number=17)


# ── #1819: has_active_branch_followup / superseding_work_row ────────────────


def _work_row(
    *, aid: str, branch: str, at: float, repo: str = "api",
    status: str = "done", type_: str = "work",
) -> Assignment:
    return Assignment(
        machine_name="m", repo_name=repo, issue_number=16, issue_title="t",
        assignment_id=aid, type=type_, status=status, branch=branch,
        dispatched_at=at,
    )


def test_has_active_branch_followup_sees_a_sibling_rows_smoke() -> None:
    """#1819: the shape the row-keyed dedupe missed — one branch, two work
    rows (the fix-round shape), a smoke in flight for the OTHER row."""
    board = Board(active=[
        _active(issue=16, type_="smoke", review_of="work-1", branch="issue-16-fix"),
    ])
    # Row-keyed: "work-2 has no smoke" → waves a duplicate through.
    assert not has_active_followup(
        board, of_assignment_id="work-2", assignment_type="smoke"
    )
    # Branch-keyed: the branch is already being tested.
    assert has_active_branch_followup(
        board, repo_name="api", branch="issue-16-fix", assignment_type="smoke"
    )


def test_has_active_branch_followup_distinguishes_branch_repo_and_type() -> None:
    board = Board(active=[
        _active(issue=16, type_="smoke", review_of="work-1", branch="issue-16-fix"),
    ])
    assert not has_active_branch_followup(
        board, repo_name="api", branch="issue-99-other", assignment_type="smoke"
    )
    assert not has_active_branch_followup(
        board, repo_name="other-repo", branch="issue-16-fix", assignment_type="smoke"
    )
    assert not has_active_branch_followup(
        board, repo_name="api", branch="issue-16-fix", assignment_type="review"
    )


def test_has_active_branch_followup_false_for_no_branch() -> None:
    """A branchless row can't be deduped on a branch — allow the dispatch."""
    board = Board(active=[
        _active(issue=16, type_="smoke", review_of="work-1", branch="issue-16-fix"),
    ])
    assert not has_active_branch_followup(
        board, repo_name="api", branch=None, assignment_type="smoke"
    )


def test_superseding_work_row_finds_the_later_row_on_the_same_branch() -> None:
    old = _work_row(aid="w1", branch="issue-16-fix", at=100.0)
    new = _work_row(aid="w2", branch="issue-16-fix", at=200.0)
    board = Board(completed=[old, new])

    assert superseding_work_row(board, old) is new
    assert superseding_work_row(board, new) is None


def test_superseding_work_row_ignores_other_branches_and_repos() -> None:
    row = _work_row(aid="w1", branch="issue-16-fix", at=100.0)
    other_branch = _work_row(aid="w2", branch="issue-17-fix", at=200.0)
    other_repo = _work_row(aid="w3", branch="issue-16-fix", at=200.0, repo="tui")
    board = Board(completed=[row, other_branch, other_repo])

    assert superseding_work_row(board, row) is None


def test_superseding_work_row_ignores_failed_later_rows() -> None:
    """A failed fix round produced nothing — the earlier row still authored
    the branch."""
    old = _work_row(aid="w1", branch="issue-16-fix", at=100.0)
    failed = _work_row(aid="w2", branch="issue-16-fix", at=200.0, status="failed")
    board = Board(completed=[old, failed])

    assert superseding_work_row(board, old) is None


def test_superseding_work_row_ignores_advisory_later_rows() -> None:
    """A `--fix-of` round that lands zero commits ("already fixed", or a
    graceful usage-limit exit) is `status=advisory` — the real, documented
    terminal status for a work-like assignment with nothing pushed
    (`_ZERO_COMMIT_TYPES` in coord/agent.py). It must not supersede the row
    it was fixing: an advisory row is itself never a valid Test-stage
    dispatch target (`dispatch_smoke` requires `status == "done"`), so
    treating it as superseding would leave the branch with NO dispatch
    target at all."""
    old = _work_row(aid="w1", branch="issue-16-fix", at=100.0)
    advisory = _work_row(aid="w2", branch="issue-16-fix", at=200.0, status="advisory")
    board = Board(completed=[old, advisory])

    assert superseding_work_row(board, old) is None


def test_superseding_work_row_ignores_refused_policy_later_rows() -> None:
    """#2234: a `--fix-of` round whose worker exits 0-commit citing a
    standing repo-rule prohibition is `status=refused_policy` — drawn from
    the same `_ZERO_COMMIT_TYPES` gate as `advisory` in coord/agent.py's
    `_reap`. It must not supersede the row it was fixing, for the identical
    reason `advisory` doesn't: a `refused_policy` row is itself never a
    valid Test-stage dispatch target (`dispatch_smoke` requires `status ==
    "done"`), so treating it as superseding would leave the branch with NO
    dispatch target at all."""
    old = _work_row(aid="w1", branch="issue-16-fix", at=100.0)
    refused = _work_row(
        aid="w2", branch="issue-16-fix", at=200.0, status="refused_policy"
    )
    board = Board(completed=[old, refused])

    assert superseding_work_row(board, old) is None


def test_superseding_work_row_ignores_refused_premise_later_rows() -> None:
    """#3164: sibling of ``test_superseding_work_row_ignores_refused_policy_
    later_rows`` above for the ``refused_premise`` verdict — a `--fix-of`
    round whose worker exits 0-commit having investigated and refuted the
    issue's own premise is `status=refused_premise`, drawn from the same
    `_ZERO_COMMIT_TYPES` gate as `advisory`/`refused_policy`. It must not
    supersede the row it was fixing, for the identical reason: a
    `refused_premise` row is itself never a valid Test-stage dispatch target
    (`dispatch_smoke` requires `status == "done"`), so treating it as
    superseding would leave the branch with NO dispatch target at all."""
    old = _work_row(aid="w1", branch="issue-16-fix", at=100.0)
    refused = _work_row(
        aid="w2", branch="issue-16-fix", at=200.0, status="refused_premise"
    )
    board = Board(completed=[old, refused])

    assert superseding_work_row(board, old) is None


def test_superseding_work_row_ignores_non_work_types() -> None:
    """The review and smoke of a branch are not its author."""
    row = _work_row(aid="w1", branch="issue-16-fix", at=100.0)
    review = _work_row(aid="r1", branch="issue-16-fix", at=200.0, type_="review")
    smoke = _work_row(aid="s1", branch="issue-16-fix", at=300.0, type_="smoke")
    board = Board(completed=[row], active=[review, smoke])

    assert superseding_work_row(board, row) is None


def test_superseding_work_row_breaks_dispatched_at_ties_deterministically() -> None:
    """Two rows stamped in the same second must still order stably, or BOTH
    would read as superseded (or neither) and the dedupe would flap."""
    a = _work_row(aid="aaa", branch="issue-16-fix", at=100.0)
    b = _work_row(aid="bbb", branch="issue-16-fix", at=100.0)
    board = Board(completed=[a, b])

    assert superseding_work_row(board, a) is b
    assert superseding_work_row(board, b) is None


def test_superseding_work_row_none_for_branchless_row() -> None:
    row = _work_row(aid="w1", branch="issue-16-fix", at=100.0)
    row.branch = None
    board = Board(completed=[row])

    assert superseding_work_row(board, row) is None


# ── #4089: review_covers counts a scoped re-review's covered leg ──────────────


def _rev(**kw) -> Assignment:
    base = dict(
        machine_name="m", repo_name="r", issue_number=1, issue_title="[review] t",
        assignment_id="rev", status="running", type="review",
    )
    base.update(kw)
    return Assignment(**base)


def test_review_covers_matches_either_field() -> None:
    from coord.claim import review_covers

    assert review_covers(_rev(review_of_assignment_id="w"), "w")
    assert review_covers(
        _rev(review_of_assignment_id="old", review_scoped_work_id="w"), "w",
    )
    assert not review_covers(_rev(review_of_assignment_id="old"), "w")
    assert not review_covers(_rev(review_of_assignment_id="w", type="smoke"), "w")
    assert not review_covers(_rev(review_of_assignment_id="w"), None)


def test_review_covers_dead_reviews_only_when_asked() -> None:
    from coord.claim import review_covers

    dead = _rev(review_scoped_work_id="w", status="failed")
    assert review_covers(dead, "w")
    assert not review_covers(dead, "w", include_dead=False)


# ── #4328: review_covers_head widens identity with an exact-commit match ──


def test_review_covers_head_matches_by_identity() -> None:
    """Plain identity coverage (the `review_covers` case) still counts."""
    from coord.claim import review_covers_head

    leg = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-a", status="done", type="work",
    )
    assert review_covers_head(_rev(review_of_assignment_id="leg-a"), leg)
    assert not review_covers_head(_rev(review_of_assignment_id="other"), leg)
    assert not review_covers_head(_rev(review_of_assignment_id="leg-a"), None)


def test_review_covers_head_matches_a_different_leg_sharing_the_same_commit() -> None:
    """#4328: a leg dispatched to address a Test failure that needed no code
    change at all shares its predecessor's exact head under a DIFFERENT
    assignment id. A review that approved that commit already covers it,
    even though `review_of_assignment_id` names the earlier leg."""
    from coord.claim import review_covers_head

    approved_leg = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-a", status="done", type="work",
    )
    review = _rev(
        review_of_assignment_id="leg-a",
        review_verdict="approve",
        review_head_sha="deadbeef",
    )
    newest_leg = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-b", status="done", type="work",
        # Retried the Test gate without pushing a new commit — same head.
        test_head_sha="deadbeef",
    )

    assert review_covers_head(review, newest_leg)
    # Sanity: the review also covers the leg it directly named, by identity.
    assert review_covers_head(review, approved_leg)


def test_review_covers_head_rejects_a_genuinely_different_commit() -> None:
    """A different leg with a DIFFERENT recorded head is not covered just
    because some review approved the issue at some earlier point."""
    from coord.claim import review_covers_head

    review = _rev(
        review_of_assignment_id="leg-a",
        review_verdict="approve",
        review_head_sha="deadbeef",
    )
    newest_leg = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-b", status="done", type="work",
        test_head_sha="f00dcafe",
    )

    assert not review_covers_head(review, newest_leg)


def test_review_covers_head_rejects_when_either_sha_is_missing() -> None:
    from coord.claim import review_covers_head

    leg_no_sha = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-b", status="done", type="work", test_head_sha=None,
    )
    review_no_sha = _rev(review_of_assignment_id="leg-a", review_head_sha=None)
    leg_with_sha = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-c", status="done", type="work", test_head_sha="abc123",
    )
    review_with_sha = _rev(review_of_assignment_id="leg-a", review_head_sha="abc123")

    assert not review_covers_head(review_with_sha, leg_no_sha)
    assert not review_covers_head(review_no_sha, leg_with_sha)


def test_has_active_followup_sees_an_in_flight_scoped_review() -> None:
    from coord.claim import has_active_followup

    board = Board(active=[
        _rev(review_of_assignment_id="old", review_scoped_work_id="w"),
    ])
    assert has_active_followup(board, of_assignment_id="w", assignment_type="review")
    assert not has_active_followup(board, of_assignment_id="w", assignment_type="smoke")


# ── #4111: a review can never cover a leg dispatched after it finished ──────


def test_review_covers_rejects_leg_dispatched_after_review_finished() -> None:
    """Belt-and-braces guard: even when `review_scoped_work_id` names a leg,
    a review that already finished before that leg was even dispatched does
    not cover it — whatever the (mis-stamped) field claims."""
    from coord.claim import review_covers

    leg_b = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-b", status="done", type="work",
        dispatched_at=200.0, finished_at=250.0,
    )
    review = _rev(
        review_of_assignment_id="leg-a",
        review_scoped_work_id="leg-b",
        status="done",
        finished_at=100.0,  # finished BEFORE leg_b was even dispatched
    )
    board = Board(active=[], completed=[leg_b, review])

    # Without a board the plain id match still reports "covers" — every
    # existing caller that has no board handy keeps its old behaviour.
    assert review_covers(review, "leg-b")
    # With the board, the timestamp mismatch is caught.
    assert not review_covers(review, "leg-b", board=board)


def test_review_covers_accepts_leg_dispatched_before_review_finished() -> None:
    """The guard must not reject the ordinary, correct shape: a review that
    finished AFTER the leg it names was dispatched genuinely covers it."""
    from coord.claim import review_covers

    leg_b = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-b", status="done", type="work",
        dispatched_at=100.0, finished_at=150.0,
    )
    review = _rev(
        review_of_assignment_id="leg-a",
        review_scoped_work_id="leg-b",
        status="done",
        finished_at=200.0,  # finished AFTER leg_b was dispatched
    )
    board = Board(active=[], completed=[leg_b, review])

    assert review_covers(review, "leg-b", board=board)


def test_has_active_followup_rejects_leg_dispatched_after_review_finished() -> None:
    """#4111 regression: review R reviews leg A and requests changes; fix
    leg B is dispatched (and finishes) after R's finish time. `R` naming `B`
    in `review_scoped_work_id` (the observed mis-stamp) must not make
    `has_active_followup`/`review_covers` read as "B already reviewed"."""
    from coord.claim import has_active_followup

    leg_b = Assignment(
        machine_name="m", repo_name="r", issue_number=1, issue_title="t",
        assignment_id="leg-b", status="done", type="work",
        dispatched_at=200.0, finished_at=250.0,
    )
    review_r = _rev(
        review_of_assignment_id="leg-a",
        review_scoped_work_id="leg-b",
        status="done",
        finished_at=100.0,
    )
    board = Board(active=[review_r], completed=[leg_b])

    assert not has_active_followup(
        board, of_assignment_id="leg-b", assignment_type="review"
    )


def test_dispatch_review_dispatches_despite_stale_scoped_stamp_on_finished_review() -> None:
    """#4111 regression, end to end: a finished review R (request-changes of
    leg A) carries a `review_scoped_work_id` stamped onto fix leg B, which was
    dispatched only after R finished. `coord review B` (`dispatch_review`)
    must still dispatch a real review for B instead of refusing it as
    "already covered by scoped review"."""
    from coord.config import Config, ReviewsConfig
    from coord.models import Machine, Repo
    from coord.review import dispatch_review

    repo = Repo(name="api", github="acme/api", depends_on=[], default_branch="main")
    cfg = Config(
        repos=[repo],
        machines=[
            Machine(name="laptop", host="laptop.tail", repos=["api"],
                    repo_paths={"api": "/w"}, capabilities=[]),
            Machine(name="server", host="server.tail", repos=["api"],
                    repo_paths={"api": "/s"}, capabilities=[]),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
    )

    leg_a = Assignment(
        machine_name="laptop", repo_name="api", issue_number=16,
        issue_title="X", status="done", branch="issue-16-fix-1",
        assignment_id="leg-a", type="work",
        dispatched_at=0.0, finished_at=50.0,
    )
    review_r = _active(
        issue=16, type_="review", review_of="leg-a", aid="review-r",
    )
    review_r.status = "done"
    review_r.finished_at = 100.0
    review_r.review_verdict = "request-changes"
    # The observed #4111 mis-stamp: names leg B, which doesn't exist (and
    # isn't dispatched) until 100 seconds AFTER review_r already finished.
    review_r.review_scoped_work_id = "leg-b"

    leg_b = Assignment(
        machine_name="laptop", repo_name="api", issue_number=16,
        issue_title="X", status="done", branch="issue-16-fix",
        assignment_id="leg-b", type="work",
        dispatched_at=200.0, finished_at=250.0,
    )
    board = Board(active=[], completed=[leg_a, review_r, leg_b])

    class _Response:
        status_code = 202

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"id": "review-s"}

    class _Client:
        def __init__(self) -> None:
            self.calls: list = []

        def post(self, url, *, json, timeout):
            self.calls.append((url, json))
            return _Response()

    client = _Client()
    result = dispatch_review(
        leg_b, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 1, "url": "u", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )
    assert result is not None, leg_b.review_dispatch_reason
    assert result.assignment_id == "review-s"
    assert result.type == "review"
    assert len(client.calls) == 1


def test_whole_board_upsert_never_attaches_review_scoped_work_id_across_rows(
    coord_db,
) -> None:
    """#4111: `save_board()`'s `COALESCE(excluded.review_scoped_work_id,
    assignments.review_scoped_work_id)` must only ever fill in a value for
    the exact row it was written for (keyed by `assignment_id`) — a later
    whole-board snapshot that also carries a DIFFERENT, newly-dispatched
    scoped review must never stamp that scoped review's leg onto an
    earlier, unrelated review row still sitting at `review_scoped_work_id
    =NULL`."""
    from coord.state import build_board, save_board

    review_r = _active(
        issue=16, type_="review", review_of="leg-a", aid="review-r",
    )
    review_r.status = "done"
    review_r.finished_at = 100.0
    review_r.review_verdict = "request-changes"
    assert review_r.review_scoped_work_id is None

    # First save: only review_r exists, with no scoped leg.
    save_board(Board(active=[], completed=[review_r]))

    # A later pass dispatches a genuinely NEW scoped review for leg-b,
    # under its own, distinct assignment_id, and saves the whole board
    # again — review_r's in-memory object is unchanged (still carries
    # review_scoped_work_id=None).
    review_s = _active(
        issue=16, type_="review", review_of="leg-a", aid="review-s",
    )
    review_s.review_scoped_work_id = "leg-b"
    save_board(Board(active=[review_s], completed=[review_r]))

    board = build_board()
    stored_r = board.find_by_id("review-r")
    stored_s = board.find_by_id("review-s")
    assert stored_r is not None and stored_s is not None
    assert stored_r.review_scoped_work_id is None
    assert stored_s.review_scoped_work_id == "leg-b"


def test_superseded_review_gap_catches_mis_stamped_scoped_review() -> None:
    """#4111 acceptance: `coord diagnose --stage review` (no `--reset`) must
    report this shape as unhealthy rather than healthy. It reads through
    `coord.review.superseded_review_gap`, which itself goes through
    `review_covers` — the same belt-and-braces guard this module's own
    `review_covers` tests exercise directly."""
    from coord.review import superseded_review_gap

    leg_a = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="leg-a", status="done", type="work",
        dispatched_at=0.0, finished_at=50.0,
    )
    review_r = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="review-r", status="done", type="review",
        review_of_assignment_id="leg-a", review_verdict="request-changes",
        dispatched_at=90.0, finished_at=100.0,
        # The observed mis-stamp: names leg-b, dispatched only below, AFTER
        # review-r already finished.
        review_scoped_work_id="leg-b",
    )
    leg_b = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="leg-b", status="done", type="work",
        dispatched_at=200.0, finished_at=250.0,
    )
    board = Board(active=[], completed=[leg_a, review_r, leg_b])

    gap = superseded_review_gap(board, "api", 16)
    assert gap is not None
    newest, latest = gap
    assert newest.assignment_id == "leg-b"
    assert latest.assignment_id == "review-r"


def test_superseded_review_gap_sees_no_gap_when_the_newest_leg_shares_the_approved_commit() -> None:
    """#4328: the newest leg is a DIFFERENT assignment id than the one the
    approving review named, but shares its exact head — a Test-failure
    retry that needed no code change at all. `coord.merge_queue.
    head_already_approved` (#4002's dispatch gate) already treats that
    commit as approved; `superseded_review_gap` must agree and not report
    a gap that would only ever recommend a `coord review` call #4002
    refuses, wedging the item."""
    from coord.review import superseded_review_gap

    leg_a = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="leg-a", status="done", type="work",
        dispatched_at=0.0, finished_at=50.0,
    )
    review_r = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="review-r", status="done", type="review",
        review_of_assignment_id="leg-a", review_verdict="approve",
        review_head_sha="deadbeef",
        dispatched_at=90.0, finished_at=100.0,
    )
    leg_b = Assignment(
        machine_name="m", repo_name="api", issue_number=16, issue_title="t",
        assignment_id="leg-b", status="done", type="work",
        dispatched_at=200.0, finished_at=250.0,
        test_head_sha="deadbeef",
    )
    board = Board(active=[], completed=[leg_a, review_r, leg_b])

    assert superseded_review_gap(board, "api", 16) is None
