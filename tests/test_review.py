"""Tests for adversarial code review dispatch (coord/review.py)."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from coord.comments import format_native_evidence
from coord.config import (
    Config,
    PipelineConfig,
    PrereviewGateConfig,
    ProviderDef,
    ProvidersConfig,
    ReviewsConfig,
    SmokeRule,
    SmokeTestsConfig,
    load,
)
from coord.merge_queue import QueuedMerge
from coord.models import Assignment, Board, Machine, Repo
from coord.review import (
    REVIEWER_SYSTEM_PROMPT,
    ReviewFindings,
    build_review_briefing,
    build_scoped_review_briefing,
    compute_resolution_delta,
    diff_is_native_visible,
    dispatch_pending_reviews,
    dispatch_review,
    dispatch_scoped_review,
    dispatch_scoped_reviews_for_queue,
    fetch_review_findings_from_github_many,
    maybe_scoped_review_for_completed_fix,
    native_evidence_capture_present,
    native_evidence_producer_available,
    native_evidence_comment_bodies,
    parse_review_from_log,
    pick_reviewer_machine,
    repo_focus_lines,
)


# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def repo() -> Repo:
    return Repo(name="api", github="acme/api", depends_on=[], default_branch="main")


@pytest.fixture
def two_machine_config(repo: Repo) -> Config:
    return Config(
        repos=[repo],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/work/api"},
            ),
            Machine(
                name="server", host="server.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/srv/api"},
            ),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
    )


@pytest.fixture
def one_machine_config(repo: Repo) -> Config:
    return Config(
        repos=[repo],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/work/api"},
            ),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
    )


def _completed_assignment(machine: str = "laptop", branch: str = "issue-1-fix") -> Assignment:
    return Assignment(
        machine_name=machine,
        repo_name="api",
        issue_number=1,
        issue_title="Fix the thing",
        briefing="Worker briefing",
        assignment_id="abc123",
        status="done",
        branch=branch,
        dispatched_at=0.0,
        finished_at=1.0,
        type="work",
    )


# ── Config parsing ──────────────────────────────────────────────────────────


def test_reviews_config_defaults_to_enabled(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.reviews.enabled is True   # enabled by default; set enabled: false to opt out
    assert cfg.reviews.auto_dispatch is True
    assert cfg.reviews.checklist == ["Check for platform-specific code in shared/cross-platform paths"]
    assert cfg.reviews.repo_overrides == {}


def test_reviews_config_can_be_disabled(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "reviews:\n  enabled: false\n"
    )
    cfg = load(p)
    assert cfg.reviews.enabled is False


def test_reviews_config_reuse_check_defaults_true(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.reviews.reuse_check is True


def test_reviews_config_reuse_check_can_be_disabled(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "reviews:\n  reuse_check: false\n"
    )
    cfg = load(p)
    assert cfg.reviews.reuse_check is False


def test_reviews_config_parses_all_fields(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: api
    github: acme/api
machines:
  - name: laptop
    host: laptop.tail
    repos: [api]
reviews:
  enabled: true
  auto_dispatch: false
  require_approval: true
  reviewer_prompt: |
    Focus on correctness.
  checklist:
    - "Did tests get added?"
    - "Stay in scope?"
  repo_overrides:
    api:
      - "Check no SQL injection."
"""
    )
    cfg = load(p)
    assert cfg.reviews.enabled is True
    assert cfg.reviews.auto_dispatch is False
    assert cfg.reviews.require_approval is True
    assert "Focus on correctness." in cfg.reviews.reviewer_prompt
    assert cfg.reviews.checklist == ["Did tests get added?", "Stay in scope?"]
    assert cfg.reviews.repo_overrides == {"api": ["Check no SQL injection."]}


def test_reviews_config_rejects_unknown_repo_override(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: api
    github: acme/api
machines:
  - name: laptop
    host: laptop.tail
    repos: [api]
reviews:
  enabled: true
  repo_overrides:
    ghost:
      - "this repo does not exist"
"""
    )
    from coord.config import ConfigError
    with pytest.raises(ConfigError, match="unknown repo: 'ghost'"):
        load(p)


# ── #3489: reviews.require_shared_scenario config parsing ──────────────────


def test_reviews_config_require_shared_scenario_defaults_empty(tmp_path: Path) -> None:
    """No ``reviews.require_shared_scenario`` in coordinator.yml must leave
    the mapping empty — no existing deployment sees any behavior change."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.reviews.require_shared_scenario == {}


def test_reviews_config_require_shared_scenario_parses_explicit_dir(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: quadraui
    github: acme/quadraui
machines:
  - name: laptop
    host: laptop.tail
    repos: [quadraui]
reviews:
  require_shared_scenario:
    quadraui: tests/conformance/scenarios
"""
    )
    cfg = load(p)
    assert cfg.reviews.require_shared_scenario == {
        "quadraui": "tests/conformance/scenarios"
    }


def test_reviews_config_require_shared_scenario_true_uses_default_dir(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: quadraui
    github: acme/quadraui
machines:
  - name: laptop
    host: laptop.tail
    repos: [quadraui]
reviews:
  require_shared_scenario:
    quadraui: true
"""
    )
    cfg = load(p)
    from coord.config import DEFAULT_SHARED_SCENARIO_DIR
    assert cfg.reviews.require_shared_scenario == {"quadraui": DEFAULT_SHARED_SCENARIO_DIR}


def test_reviews_config_require_shared_scenario_rejects_unknown_repo(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: api
    github: acme/api
machines:
  - name: laptop
    host: laptop.tail
    repos: [api]
reviews:
  require_shared_scenario:
    ghost: tests/conformance/scenarios
"""
    )
    from coord.config import ConfigError
    with pytest.raises(ConfigError, match="unknown repo: 'ghost'"):
        load(p)


def test_reviews_config_require_shared_scenario_rejects_empty_string(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: api
    github: acme/api
machines:
  - name: laptop
    host: laptop.tail
    repos: [api]
reviews:
  require_shared_scenario:
    api: ""
"""
    )
    from coord.config import ConfigError
    with pytest.raises(ConfigError, match="require_shared_scenario\\[api\\]"):
        load(p)


def test_reviews_config_provider_defaults_to_none(tmp_path: Path) -> None:
    """#1811 regression: no ``reviews.provider`` in coordinator.yml must leave
    ``cfg.reviews.provider`` as ``None`` — the review dispatch path then
    inherits ``repo.provider`` exactly as it did before this field existed.
    No existing deployment (none of which set this brand-new key) may see
    ANY behavior change."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.reviews.provider is None


def test_reviews_config_parses_provider(tmp_path: Path) -> None:
    """A ``reviews.provider`` naming a provider actually registered under
    ``providers.definitions`` parses cleanly and is recorded verbatim."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        """\
repos:
  - name: api
    github: acme/api
    provider: opencode
machines:
  - name: laptop
    host: laptop.tail
    repos: [api]
providers:
  definitions:
    opencode:
      type: opencode
reviews:
  provider: claude
"""
    )
    cfg = load(p)
    assert cfg.reviews.provider == "claude"
    assert cfg.repos[0].provider == "opencode"


def test_reviews_config_rejects_unknown_provider(tmp_path: Path) -> None:
    """#1811: an unknown ``reviews.provider`` name must be a config error at
    PARSE time — not a silent dispatch-time fallback (mirrors how #1796
    treats an unresolvable named provider as a hard refusal rather than a
    quiet default)."""
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "reviews:\n  provider: nonexistent-provider\n"
    )
    from coord.config import ConfigError
    with pytest.raises(ConfigError, match="unknown provider: 'nonexistent-provider'"):
        load(p)


# ── Machine selection ───────────────────────────────────────────────────────


def test_pick_reviewer_prefers_different_machine(two_machine_config: Config) -> None:
    board = Board()
    choice = pick_reviewer_machine("laptop", "api", board, two_machine_config)
    assert choice is not None
    assert choice.machine.name == "server"
    assert choice.same_as_worker is False


def test_pick_reviewer_falls_back_to_same_machine_when_only_one(
    one_machine_config: Config,
) -> None:
    board = Board()
    choice = pick_reviewer_machine("laptop", "api", board, one_machine_config)
    assert choice is not None
    assert choice.machine.name == "laptop"
    assert choice.same_as_worker is True
    assert "fresh but not on separate hardware" in choice.rationale


def test_pick_reviewer_returns_none_when_no_machine_handles_repo(
    repo: Repo,
) -> None:
    cfg = Config(
        repos=[repo],
        machines=[
            Machine(name="laptop", host="laptop.tail", repos=["other"], repo_paths={}),
        ],
        reviews=ReviewsConfig(enabled=True),
    )
    board = Board()
    assert pick_reviewer_machine("laptop", "api", board, cfg) is None


def test_pick_reviewer_picks_busy_different_machine_over_same_idle(
    two_machine_config: Config,
) -> None:
    # Both machines handle api; server is busy. We still prefer server (the
    # different machine) — independence outweighs queuing delay.
    board = Board(
        active=[
            Assignment(
                machine_name="server", repo_name="api", issue_number=99,
                issue_title="busy work", status="running",
                assignment_id="other",
            )
        ]
    )
    choice = pick_reviewer_machine("laptop", "api", board, two_machine_config)
    assert choice is not None
    assert choice.machine.name == "server"
    assert "currently busy" in choice.rationale


# ── Briefing construction ───────────────────────────────────────────────────


def test_briefing_includes_claude_md_and_checklist() -> None:
    cfg = ReviewsConfig(
        enabled=True,
        checklist=["Did tests get added?", "Any security issues?"],
        repo_overrides={"api": ["No SQL injection."]},
    )
    briefing = build_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Fix login",
        issue_body="Login is broken on Firefox.",
        branch="issue-7-fix-login",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=cfg,
        repo_claude_md="# CLAUDE.md\nDo not use raw SQL.",
    )
    assert "acme/api PR #42" in briefing
    assert "Fix login" in briefing
    assert "Login is broken on Firefox." in briefing
    assert "Do not use raw SQL." in briefing
    assert "Did tests get added?" in briefing
    assert "Any security issues?" in briefing
    assert "No SQL injection." in briefing
    # Reviewer must output structured verdict; coordinator posts the PR review.
    assert "REVIEW_VERDICT:" in briefing
    assert "gh pr review" not in briefing
    # No same-machine warning when the reviewer is on a different machine.
    assert "running on the same machine as the worker" not in briefing


# ── #3112: repo_focus_lines shared builder + worker's-own-claims section ────


def test_repo_focus_lines_empty_when_no_overrides() -> None:
    cfg = ReviewsConfig(repo_overrides={})
    assert repo_focus_lines(cfg, "api") == []


def test_repo_focus_lines_empty_for_repo_with_no_matching_override() -> None:
    cfg = ReviewsConfig(repo_overrides={"other": ["Some rule."]})
    assert repo_focus_lines(cfg, "api") == []


def test_repo_focus_lines_renders_heading_and_bullets() -> None:
    cfg = ReviewsConfig(repo_overrides={"api": ["Rule one.", "Rule two."]})
    lines = repo_focus_lines(cfg, "api")
    assert "### Repo-specific focus (api)" in lines
    assert "- Rule one." in lines
    assert "- Rule two." in lines


def _briefing_kwargs(**overrides) -> dict:
    base = dict(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Fix login",
        issue_body="Login is broken on Firefox.",
        branch="issue-7-fix-login",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=ReviewsConfig(),
        repo_claude_md=None,
    )
    base.update(overrides)
    return base


def test_briefing_no_worker_claims_section_when_absent() -> None:
    """Regression (#3112): no completion summary and no commit messages
    produces no dangling/empty 'worker's own claims' section."""
    briefing = build_review_briefing(**_briefing_kwargs())
    assert "Worker's own claims" not in briefing


# ── Stacked-row review diff base (#4489/#4490) ──────────────────────────────


def test_briefing_names_the_stacked_parent() -> None:
    """The briefing names the parent a stacked row is stacked on, in one
    line — the parent's own review stays authoritative for its part."""
    briefing = build_review_briefing(
        **_briefing_kwargs(stacked_on_parent="api#1645", diff_base_is_sha=True,
                           default_branch="deadbeef1234")
    )
    assert "stacked on api#1645" in briefing
    assert "its changes are reviewed there" in briefing


def test_briefing_omits_stacked_note_for_an_ordinary_row() -> None:
    briefing = build_review_briefing(**_briefing_kwargs())
    assert "stacked on" not in briefing


def test_briefing_sha_diff_base_not_prefixed_with_origin() -> None:
    """A stacked row's `default_branch` is the parent's recorded head SHA,
    not a branch name — the fallback git-command text must never prefix it
    with `origin/` (not a resolvable ref for a bare SHA)."""
    briefing = build_review_briefing(
        **_briefing_kwargs(
            pr_number=None, diff_text=None,
            default_branch="deadbeef1234", diff_base_is_sha=True,
        )
    )
    assert "origin/deadbeef1234" not in briefing
    assert "deadbeef1234" in briefing


def test_briefing_branch_diff_base_still_prefixed_with_origin() -> None:
    """Regression bar: an ordinary (non-stacked) row's fallback diff
    command still prefixes the real branch name with `origin/`, exactly
    like today — only a SHA diff base skips the prefix."""
    briefing = build_review_briefing(
        **_briefing_kwargs(pr_number=None, diff_text=None, default_branch="develop")
    )
    assert "origin/develop" in briefing


def test_briefing_unnarrowed_stacked_note_does_not_claim_child_only_diff() -> None:
    """When the caller couldn't narrow the diff (its compare-fetch for the
    parent's head failed or returned nothing), the stacked note must not
    claim the diff below is "only this issue's own commits" — that diff is
    actually the unnarrowed one, still carrying the parent's part."""
    briefing = build_review_briefing(
        **_briefing_kwargs(
            stacked_on_parent="api#1645", diff_base_is_sha=False,
            diff_narrowed=False, default_branch="develop",
        )
    )
    assert "stacked on api#1645" in briefing
    assert "only this issue's own commits" not in briefing
    assert "still includes api#1645's commits too" in briefing


def test_briefing_includes_worker_completion_summary() -> None:
    briefing = build_review_briefing(
        **_briefing_kwargs(
            completion_summary="Added a regression test observed RED before the fix.",
        )
    )
    assert "Worker's own claims" in briefing
    assert "Added a regression test observed RED before the fix." in briefing


# ── #3502: ISSUE_RESOLUTION marker instructions + worker-claim callout ─────


def test_briefing_always_instructs_reviewer_on_issue_resolution_marker() -> None:
    """Every briefing — not just ones with a worker claim — must ask the
    reviewer for their own `ISSUE_RESOLUTION:` judgment, since it's a
    SEPARATE question from `REVIEW_VERDICT:` (code quality vs. "does this
    actually fix the reported bug")."""
    briefing = build_review_briefing(**_briefing_kwargs())
    assert "ISSUE_RESOLUTION:" in briefing
    assert "partial" in briefing
    assert "investigation" in briefing


def test_briefing_and_system_prompt_never_require_a_pending_upstream_draft() -> None:
    """#3676: cross-repo gaps are filed by the coordinator from a worker's
    `BLOCKED_ON_UPSTREAM` marker. Neither the reviewer system prompt nor the
    per-review briefing may push the reviewer to demand a `PENDING_*` prose
    draft of the upstream issue — both must carry the rule saying so."""
    from coord.review import REVIEWER_SYSTEM_PROMPT, UPSTREAM_GAP_REVIEW_RULE

    briefing = build_review_briefing(**_briefing_kwargs())
    for text in (briefing, REVIEWER_SYSTEM_PROMPT):
        assert UPSTREAM_GAP_REVIEW_RULE in text
        assert "BLOCKED_ON_UPSTREAM" in text
    assert "never request changes because a `PENDING_*`" in UPSTREAM_GAP_REVIEW_RULE
    # The old example told the worker the gap had to be FILED by the time of
    # review ("not just drafted in a docs file") — the push toward drafts.
    assert "not just drafted in a docs file" not in briefing


def test_briefing_flags_workers_own_partial_claim() -> None:
    """#3502: when the worker's own completion summary already carries
    `ISSUE_RESOLUTION: partial`, the reviewer must see it called out
    explicitly, not buried in prose."""
    briefing = build_review_briefing(
        **_briefing_kwargs(
            completion_summary=(
                "Fixed the symptom.\n\n"
                "ISSUE_RESOLUTION: partial — root cause lives upstream, "
                "quadraui#999 filed."
            ),
        )
    )
    assert "worker marked this" in briefing
    assert "partial" in briefing
    assert "quadraui#999" in briefing


def test_briefing_does_not_flag_a_resolved_worker_claim() -> None:
    """No callout noise when the worker's own claim is the default
    'resolved' (no marker at all)."""
    briefing = build_review_briefing(
        **_briefing_kwargs(completion_summary="Fixed the bug outright.")
    )
    assert "worker marked this" not in briefing


def test_briefing_includes_worker_commit_messages() -> None:
    briefing = build_review_briefing(
        **_briefing_kwargs(
            commit_messages=[
                "Fix #804: guard ctrl-h backspace in insert mode\n\nObserved RED against unfixed develop.",
                "Address review nit",
            ],
        )
    )
    assert "Worker's own claims" in briefing
    assert "Fix #804: guard ctrl-h backspace in insert mode" in briefing
    assert "Address review nit" in briefing
    # #3112 fix-review: the commit *body* — not just its headline — must
    # survive into the briefing. This is the exact vimcode#804 scenario: the
    # "state the test was observed RED" claim lives in the body, and a
    # headline-only render silently drops it.
    assert "Observed RED against unfixed develop." in briefing


def test_briefing_commit_messages_are_capped_in_count_and_length() -> None:
    """Regression (#3112 fix-review): an unbounded number/size of commit
    messages must not blow up every future review's prompt. The newest
    messages are kept when capping the count."""
    many_commits = [f"Commit number {i}" for i in range(30)]
    huge_commit = "Huge commit\n\n" + ("x" * 5000)
    briefing = build_review_briefing(
        **_briefing_kwargs(commit_messages=[*many_commits, huge_commit])
    )
    # Only the newest MAX_COMMIT_MESSAGES are kept; the oldest are dropped
    # and a note says so.
    assert "Commit number 0" not in briefing
    assert "Commit number 29" in briefing
    assert "earlier commit message(s) omitted" in briefing
    # A single oversized message body is clamped, not embedded verbatim.
    assert "x" * 5000 not in briefing
    assert "[truncated]" in briefing


def test_briefing_worker_claims_survive_whitespace_only_inputs() -> None:
    """Regression (#3112): blank/whitespace-only summary and commit list
    entries must not fake a non-empty section."""
    briefing = build_review_briefing(
        **_briefing_kwargs(completion_summary="   ", commit_messages=["  ", ""])
    )
    assert "Worker's own claims" not in briefing


def test_briefing_carries_same_repo_override_text_worker_briefing_gets(
    tmp_path,
) -> None:
    """Black-box pair test (#3112): dispatch a work briefing and a review
    briefing for the same fixture repo/override and assert the rule string
    appears in both, sourced from the one shared builder."""
    from unittest.mock import MagicMock, patch

    from coord.config import Config
    from coord.dispatch import dispatch
    from coord.models import Machine, Proposal

    rule = "State that the new black-box test was observed RED against unfixed develop."
    cfg = Config(
        repos=[Repo(name="api", github="acme/api")],
        machines=[Machine(
            name="laptop", host="laptop.tailnet", repos=["api"],
            repo_paths={"api": str(tmp_path)},
        )],
        reviews=ReviewsConfig(repo_overrides={"api": [rule]}),
    )
    proposal = Proposal(
        id=1, machine_name="laptop", repo_name="api", issue_number=10,
        issue_title="Fix auth", rationale="best fit", briefing="Fix the auth module",
    )
    with patch("coord.dispatch.httpx.post") as mock_post:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, cfg)
        worker_briefing = mock_post.call_args.kwargs["json"]["briefing"]

    review_briefing = build_review_briefing(
        **_briefing_kwargs(reviews_cfg=cfg.reviews)
    )
    assert rule in worker_briefing
    assert rule in review_briefing


def test_briefing_fetches_claude_md_by_sha_instead_of_embedding() -> None:
    """#2818: when a review_head_sha is available, the briefing points the
    reviewer at `git show <sha>:CLAUDE.md` instead of embedding the full
    text — killing the unclamped second copy that used to sit in every
    review briefing's immutable prefix.
    """
    big_claude_md = "# CLAUDE.md\n" + ("Do not use raw SQL.\n" * 1000)
    briefing = build_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Fix login",
        issue_body="Login is broken on Firefox.",
        branch="issue-7-fix-login",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True),
        repo_claude_md=big_claude_md,
        review_head_sha="deadbeef1234",
    )
    assert "git show deadbeef1234:CLAUDE.md" in briefing
    # The full text must NOT be embedded — that's the whole point of #2818.
    assert "Do not use raw SQL." not in briefing
    assert len(briefing) < len(big_claude_md)


def test_briefing_falls_back_to_clamped_embed_without_sha() -> None:
    """#2818 fallback: when no review_head_sha is available (SHA fetch
    failed), the briefing still embeds CLAUDE.md directly — clamped to
    MAX_CLAUDE_MD_CHARS instead of the old unbounded embed.
    """
    from coord.refine_chat import MAX_CLAUDE_MD_CHARS

    big_claude_md = "# CLAUDE.md\n" + ("Do not use raw SQL.\n" * 1000)
    assert len(big_claude_md) > MAX_CLAUDE_MD_CHARS

    briefing = build_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Fix login",
        issue_body="Login is broken on Firefox.",
        branch="issue-7-fix-login",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True),
        repo_claude_md=big_claude_md,
        review_head_sha=None,
    )
    assert "git show" not in briefing
    assert "…[truncated]" in briefing
    assert "Do not use raw SQL." in briefing  # head of the file survives


def test_briefing_warns_when_same_machine() -> None:
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="Fix login", issue_body="",
        branch="issue-7", worker_machine="laptop", same_as_worker=True,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
    )
    assert "running on the same machine as the worker" in briefing


def test_briefing_warns_when_provider_same_as_worker() -> None:
    """#1811: when the resolved review provider matches the worker's own,
    the reviewer's own prompt must say so — mirroring the same_as_worker
    machine-co-location note. Provider co-location is a LARGER loss of
    independence than machine co-location (a fresh session removes shared
    context, but not shared blind spots)."""
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="Fix login", issue_body="",
        branch="issue-7", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        provider_same_as_worker=True, review_provider="opencode",
    )
    assert "same provider" in briefing
    assert "opencode" in briefing
    assert "shared model family" in briefing
    # Machine co-location note must stay independent of the provider one.
    assert "running on the same machine as the worker" not in briefing


def test_briefing_no_provider_note_when_providers_differ() -> None:
    """Sanity companion to the above: no co-location note when the reviewer's
    provider is NOT the same as the worker's."""
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="Fix login", issue_body="",
        branch="issue-7", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        provider_same_as_worker=False, review_provider="claude",
    )
    assert "same provider" not in briefing


def test_briefing_requires_the_three_finding_sections() -> None:
    """#1456: the #476 gate now fails closed, so an advisory-only
    request-changes is only recognisable from an explicitly-empty blocking
    section.  Both the briefing and REVIEWER_SYSTEM_PROMPT must ask for the
    headings — without them the gate is unreachable and every advisory review
    costs a full fix+re-review round."""
    from coord.review import REVIEWER_SYSTEM_PROMPT

    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="Fix login", issue_body="",
        branch="issue-7", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
    )
    for text in (briefing, REVIEWER_SYSTEM_PROMPT):
        assert "## Blocking findings" in text
        assert "## Non-blocking concerns" in text
        assert "## Nits" in text
    assert "None." in briefing


def test_self_reported_marker_rule_present_in_every_reviewer_surface() -> None:
    """#3838: the marker-trust branch in `classify_blocking_evidence` is only
    reachable if every surface the reviewer actually reads — the system
    prompt and both briefings — pins the same emit contract. All three pull
    the identical `SELF_REPORTED_MARKER_RULE` constant so they can't drift."""
    from coord.review import REVIEWER_SYSTEM_PROMPT, SELF_REPORTED_MARKER_RULE

    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="Fix login", issue_body="",
        branch="issue-7", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
    )
    scoped_briefing = build_scoped_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Add feature",
        branch="issue-7-fix",
        resolution_delta="-old resolution\n+new resolution\n",
        default_branch="main",
    )
    for text in (REVIEWER_SYSTEM_PROMPT, briefing, scoped_briefing):
        assert SELF_REPORTED_MARKER_RULE in text
        assert "LITERAL FIRST LINE" in text
        assert "COORD_ASSIGNMENT_ID" in text


def test_briefing_instructs_report_result_before_the_printed_block() -> None:
    """#1457: `build_review_briefing`'s own tail (shared by headless and
    interactive dispatch alike) must also ask for `coord report-result`
    ahead of the printed REVIEW_VERDICT block, gated on `$COORD_ASSIGNMENT_ID`
    so a headless reviewer — which never learns its own assignment id before
    dispatch — safely skips it and falls straight through to the always-
    required printed block."""
    from coord.review import REVIEWER_SYSTEM_PROMPT

    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="Fix login", issue_body="",
        branch="issue-7", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
    )
    for text in (briefing, REVIEWER_SYSTEM_PROMPT):
        assert "coord report-result" in text
        assert "COORD_ASSIGNMENT_ID" in text
        assert "belt and braces" in text


def test_briefing_uses_generic_checklist_when_none_configured() -> None:
    briefing = build_review_briefing(
        pr_number=1, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="b", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True, checklist=[]), repo_claude_md=None,
    )
    assert "Do tests pass?" in briefing
    assert "Did the worker stay within the assigned file scope?" in briefing


def test_briefing_falls_back_to_branch_diff_when_no_pr() -> None:
    briefing = build_review_briefing(
        pr_number=None, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
    )
    # Must fetch first and diff against origin/<base> — diffing bare local
    # `main` against a recently-cut branch on a stale agent checkout sweeps in
    # every PR merged since the local ref last moved (the #563 "bundled 5
    # issues" false positive). Always fetch + origin/<base>...origin/<branch>.
    assert "git fetch origin && git diff origin/main...origin/my-branch" in briefing
    assert "git diff main...my-branch" not in briefing
    assert "gh pr review" not in briefing


def test_briefing_no_pr_diff_uses_default_branch_not_hardcoded_main() -> None:
    """The no-PR diff base must follow ``default_branch`` (e.g. ``develop``),
    not a hardcoded ``main`` — otherwise develop-default repos diff against the
    wrong base."""
    briefing = build_review_briefing(
        pr_number=None, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        default_branch="develop",
    )
    assert "git diff origin/develop...origin/my-branch" in briefing
    assert "origin/main" not in briefing


def test_briefing_first_review_is_full_scope() -> None:
    """review_iteration=0 (default) reviews the whole PR — no incremental
    language."""
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
    )
    assert "re-review iteration" not in briefing
    assert "Run the project's test suite." in briefing


def test_briefing_re_review_is_incremental_and_nit_suppressing() -> None:
    """review_iteration>0 scopes the review to the fix delta and tells the
    reviewer not to raise new non-blocking nits on already-reviewed code
    (#476)."""
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        default_branch="main", review_iteration=3,
    )
    assert "re-review iteration 3" in briefing
    assert "do NOT re-review" in briefing.lower() or "not re-review" in briefing.lower()
    assert "Do NOT raise new non-blocking nits" in briefing
    # Points the reviewer at the fix delta, not the full PR diff.
    assert "git log --oneline origin/main...origin/my-branch" in briefing


def test_briefing_re_review_tells_reviewer_resolved_findings_are_settled() -> None:
    """#3148: a re-review's own "block ONLY for ... a previously-requested
    change that was not addressed" instruction used to be a trap — a
    worker-unfixable AC an earlier round explicitly approved-and-waived still
    read as an unresolved "previously-requested change" verbatim, forcing a
    mechanical re-block forever. The re-review instructions must now tell the
    reviewer that a `✅ RESOLVED` entry in the issue-context digest is
    settled, not still outstanding."""
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        default_branch="main", review_iteration=5,
    )
    assert "RESOLVED" in briefing
    assert "settled" in briefing.lower()


def test_briefing_embeds_diff_text_when_supplied() -> None:
    """#612: a supplied merge-base diff is embedded verbatim and the reviewer
    is told NOT to compute its own diff (a stale-base diff false-flags
    already-merged commits as deletions)."""
    diff = (
        "diff --git a/foo.py b/foo.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+added_line = 1\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
    )
    assert "## Diff to review (authoritative)" in briefing
    assert "added_line = 1" in briefing
    assert "Do NOT compute your own diff" in briefing
    # The "What to do" step 1 points at the embedded section, not a git command.
    assert "already fetched for you" in briefing


def test_briefing_no_diff_text_keeps_three_dot_fallback() -> None:
    """#612: with diff_text=None the existing three-dot ``git diff origin/``
    fallback instructions stand (no embedded diff section)."""
    briefing = build_review_briefing(
        pr_number=None, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=None,
    )
    assert "## Diff to review (authoritative)" not in briefing
    assert "git diff origin/main...origin/my-branch" in briefing


def test_briefing_no_sealed_paths_by_default() -> None:
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
    )
    assert "SEALED" not in briefing
    assert "Sealed paths" not in briefing


def test_briefing_sealed_paths_reminder_when_diff_untouched() -> None:
    """#944 sealing v1: when a repo has an acceptance driver, the reviewer
    always gets told the oracle is sealed — even if this diff doesn't touch
    it — so REQUEST-changes is the default reflex, not something it has to
    infer from the checklist alone."""
    diff = (
        "diff --git a/src/foo.py b/src/foo.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+added_line = 1\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=944, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
    )
    assert "## Sealed paths (do not touch)" in briefing
    assert "tests/acceptance/" in briefing
    assert "TAMPER DETECTED" not in briefing


def test_briefing_flags_tamper_when_diff_touches_sealed_path() -> None:
    diff = (
        "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
        "--- a/tests/acceptance/ms01/foo.rs\n"
        "+++ b/tests/acceptance/ms01/foo.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+cheated = True\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=944, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
    )
    assert "SEALED ORACLE TAMPER DETECTED" in briefing
    assert "tests/acceptance/" in briefing
    assert "request-changes is mandatory" in briefing


def test_briefing_tells_reviewer_prereview_gate_findings_are_nits() -> None:
    """#3674: the reviewer briefing must instruct that findings the
    pre-review mechanical gate covers — and CLAUDE.md Code Style rules
    generally — are nits, never `## Blocking findings`."""
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=1, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=None,
    )
    assert "#3674" in briefing
    assert "never" in briefing and "Blocking findings" in briefing
    assert "Code Style" in briefing


def test_diff_touched_sealed_paths_matches_diff_git_header() -> None:
    from coord.review import _diff_touched_sealed_paths

    diff = "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
    assert _diff_touched_sealed_paths(diff, ["tests/acceptance/"]) == ["tests/acceptance/"]


def test_diff_touched_sealed_paths_no_match() -> None:
    from coord.review import _diff_touched_sealed_paths

    diff = "diff --git a/src/foo.py b/src/foo.py\n"
    assert _diff_touched_sealed_paths(diff, ["tests/acceptance/"]) == []


# ── #2966: coordinator-owned doc tamper check ───────────────────────────────
#
# "Only the coordinator writes docs" was prose-only — repo.coordinator_only_
# files was set by zero repos fleet-wide, so nothing structurally backstopped
# a worker rewriting the repo's own CLAUDE.md. Mirrors the #944 sealed-paths
# tamper checks above, but the rule never inverts by assignment_type: no
# dispatched type's job is ever editing the rulebook.

def test_briefing_no_coordinator_doc_paths_by_default() -> None:
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=7, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
    )
    assert "COORDINATOR-OWNED" not in briefing
    assert "Coordinator-owned docs" not in briefing


def test_briefing_coordinator_doc_reminder_when_diff_untouched() -> None:
    diff = (
        "diff --git a/src/foo.py b/src/foo.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+added_line = 1\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=2966, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        coordinator_doc_paths=["CLAUDE.md"],
    )
    assert "## Coordinator-owned docs (do not touch)" in briefing
    assert "CLAUDE.md" in briefing
    assert "COORDINATOR-OWNED DOC EDITED" not in briefing


def test_briefing_flags_tamper_when_diff_touches_coordinator_doc() -> None:
    diff = (
        "diff --git a/CLAUDE.md b/CLAUDE.md\n"
        "--- a/CLAUDE.md\n"
        "+++ b/CLAUDE.md\n"
        "@@ -1,2 +1,3 @@\n"
        "+some rewritten rule\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=2966, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        coordinator_doc_paths=["CLAUDE.md"],
    )
    assert "COORDINATOR-OWNED DOC EDITED" in briefing
    assert "CLAUDE.md" in briefing
    assert "request-changes is mandatory" in briefing


def test_briefing_coordinator_doc_tamper_does_not_invert_for_test_author() -> None:
    """Unlike sealed_paths, this rule never flips for test-author/mock-author
    — no dispatched type's job is ever editing the repo's own rulebook."""
    diff = (
        "diff --git a/CLAUDE.md b/CLAUDE.md\n"
        "--- a/CLAUDE.md\n"
        "+++ b/CLAUDE.md\n"
        "@@ -1,2 +1,3 @@\n"
        "+some rewritten rule\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/api", repo_name="api",
        issue_number=2966, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        coordinator_doc_paths=["CLAUDE.md"],
        assignment_type="test-author",
    )
    assert "COORDINATOR-OWNED DOC EDITED" in briefing
    assert "request-changes is mandatory" in briefing


# ── #4008: one shared coordinator-owned-doc predicate ───────────────────────
#
# An issue whose own `## Files` declares a coordinator-owned doc is
# guaranteed to merge partial unless something strips it out of the Work
# briefing BEFORE the worker edits it. The strip-set (coord.dispatch /
# coord.commands.drive_queue) and the reject-set (this gate) must be
# computed by the SAME function — two independent implementations that
# agree today are a split-brain waiting to happen.


def test_path_is_sealed_is_the_shared_models_predicate() -> None:
    """``coord.review._path_is_sealed`` is not a second copy of
    ``coord.models.path_is_sealed_entry`` — it IS that function."""
    from coord.models import path_is_sealed_entry
    from coord.review import _path_is_sealed

    assert _path_is_sealed is path_is_sealed_entry


@pytest.mark.parametrize(
    "paths, coordinator_doc_paths",
    [
        (["CLAUDE.md"], ["CLAUDE.md"]),
        (["docs/README.md"], ["CLAUDE.md"]),
        (["CLAUDE.md", "coord/dispatch.py"], ["CLAUDE.md"]),
        (["docs/", "CLAUDE.md"], ["CLAUDE.md"]),
        ([], ["CLAUDE.md"]),
        # #4008 review: a near-miss exact-match must NOT count as touching
        # the sealed file — a bare `startswith` would wrongly swallow this.
        (["CLAUDE.md.bak"], ["CLAUDE.md"]),
        # #4008 review: a directory-prefix entry (sealed ending in `/`) —
        # everything beneath it counts as touched, a sibling path with the
        # same string prefix but no separator does not.
        (["tests/acceptance/ms-1/mock.py"], ["tests/acceptance/"]),
        (["tests/acceptance-other.py"], ["tests/acceptance/"]),
    ],
)
def test_coordinator_doc_overlap_matches_review_gate(
    paths: list[str], coordinator_doc_paths: list[str],
) -> None:
    """``coord.models.coordinator_doc_overlap`` (the briefing/enqueue
    strip-set) agrees with ``coord.review``'s own mandatory gate (the
    reject-set) for the same declared paths, for every sample here."""
    from coord.models import coordinator_doc_overlap
    from coord.review import _coordinator_doc_violation_lines

    diff_text = "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1,2 @@\n+x\n"
        for p in paths
    )
    touched_by_gate, _ = _coordinator_doc_violation_lines(diff_text, coordinator_doc_paths)
    touched_by_predicate = coordinator_doc_overlap(paths, coordinator_doc_paths)
    assert sorted(touched_by_gate or []) == sorted(touched_by_predicate)


# ── #1175: test-author/mock-author inverse tamper check ────────────────────


def test_diff_paths_outside_sealed_returns_non_sealed_files() -> None:
    from coord.review import _diff_paths_outside_sealed

    diff = (
        "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
        "diff --git a/coord/review.py b/coord/review.py\n"
    )
    assert _diff_paths_outside_sealed(diff, ["tests/acceptance/"]) == ["coord/review.py"]


def test_diff_paths_outside_sealed_empty_when_fully_contained() -> None:
    from coord.review import _diff_paths_outside_sealed

    diff = "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
    assert _diff_paths_outside_sealed(diff, ["tests/acceptance/"]) == []


# ── #2192: free pre-review "missing test" nudge ─────────────────────────────


def test_diff_missing_test_coverage_flags_user_visible_diff_with_no_tests() -> None:
    """Target pattern (#2132: 5/27 blocking reviews, 18.5%): a diff that
    changes user-visible source but ships zero test files must flag."""
    from coord.review import diff_missing_test_coverage

    diff = (
        "diff --git a/coord/dashboard/server.py b/coord/dashboard/server.py\n"
        "--- a/coord/dashboard/server.py\n"
        "+++ b/coord/dashboard/server.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def new_endpoint():\n"
        "+    return 'ok'\n"
    )
    assert diff_missing_test_coverage(diff) is True


def test_diff_missing_test_coverage_no_flag_when_test_file_added() -> None:
    """Same diff, plus a test file — must not flag."""
    from coord.review import diff_missing_test_coverage

    diff = (
        "diff --git a/coord/dashboard/server.py b/coord/dashboard/server.py\n"
        "--- a/coord/dashboard/server.py\n"
        "+++ b/coord/dashboard/server.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def new_endpoint():\n"
        "+    return 'ok'\n"
        "diff --git a/tests/test_server.py b/tests/test_server.py\n"
        "--- a/tests/test_server.py\n"
        "+++ b/tests/test_server.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def test_new_endpoint():\n"
        "+    assert True\n"
    )
    assert diff_missing_test_coverage(diff) is False


def test_diff_missing_test_coverage_no_flag_for_internal_only_diff() -> None:
    """Pure-refactor/internal-only diff (CLAUDE.md's existing exemption): a
    diff touching only docs/scripts/deploy — never shipped user-visible
    source — must not flag, honoring the exemption a pure path check can see."""
    from coord.review import diff_missing_test_coverage

    diff = (
        "diff --git a/docs/ARCHITECTURE.md b/docs/ARCHITECTURE.md\n"
        "--- a/docs/ARCHITECTURE.md\n"
        "+++ b/docs/ARCHITECTURE.md\n"
        "@@ -1,2 +1,3 @@\n"
        "+Some clarifying prose.\n"
        "diff --git a/scripts/drive-batch.sh b/scripts/drive-batch.sh\n"
        "--- a/scripts/drive-batch.sh\n"
        "+++ b/scripts/drive-batch.sh\n"
        "@@ -1,2 +1,3 @@\n"
        "+echo tidy\n"
    )
    assert diff_missing_test_coverage(diff) is False


def test_diff_missing_test_coverage_no_flag_for_empty_diff() -> None:
    from coord.review import diff_missing_test_coverage

    assert diff_missing_test_coverage(None) is False
    assert diff_missing_test_coverage("") is False


def test_diff_missing_test_coverage_recognizes_in_crate_rust_test_dir() -> None:
    """Nested test dirs (e.g. tui/tests/) must count as a test file, not
    just a repo-root tests/ prefix."""
    from coord.review import diff_missing_test_coverage

    diff = (
        "diff --git a/tui/src/app.rs b/tui/src/app.rs\n"
        "--- a/tui/src/app.rs\n"
        "+++ b/tui/src/app.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+pub fn new_thing() {}\n"
        "diff --git a/tui/tests/acceptance.rs b/tui/tests/acceptance.rs\n"
        "--- a/tui/tests/acceptance.rs\n"
        "+++ b/tui/tests/acceptance.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+mod new_thing_test;\n"
    )
    assert diff_missing_test_coverage(diff) is False


# ── #3489: opt-in "shared (backend-neutral) scenario" review rule ──────────

_VIMCODE_BEHAVIOR_DIFF = (
    "diff --git a/src/gtk/window.rs b/src/gtk/window.rs\n"
    "--- a/src/gtk/window.rs\n"
    "+++ b/src/gtk/window.rs\n"
    "@@ -1,2 +1,3 @@\n"
    "+pub fn new_split() {}\n"
)

_VIMCODE_SINGLE_BACKEND_TEST_DIFF = _VIMCODE_BEHAVIOR_DIFF + (
    "diff --git a/src/gtk/tests/window_test.rs b/src/gtk/tests/window_test.rs\n"
    "--- a/src/gtk/tests/window_test.rs\n"
    "+++ b/src/gtk/tests/window_test.rs\n"
    "@@ -1,2 +1,3 @@\n"
    "+fn test_new_split() {}\n"
)

_VIMCODE_SHARED_SCENARIO_DIFF = _VIMCODE_SINGLE_BACKEND_TEST_DIFF + (
    "diff --git a/tests/conformance/scenarios/split.scn.json "
    "b/tests/conformance/scenarios/split.scn.json\n"
    "--- a/tests/conformance/scenarios/split.scn.json\n"
    "+++ b/tests/conformance/scenarios/split.scn.json\n"
    "@@ -1,2 +1,3 @@\n"
    '+{"name": "split"}\n'
)


def test_diff_missing_shared_scenario_rejects_single_backend_test_only() -> None:
    """A behaviour-changing diff with only a single-backend test, in a repo
    that opted in, must flag as missing shared-scenario coverage."""
    from coord.review import diff_missing_shared_scenario

    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    assert (
        diff_missing_shared_scenario(
            _VIMCODE_SINGLE_BACKEND_TEST_DIFF, repo_name="vimcode", reviews_cfg=cfg,
        )
        is True
    )


def test_diff_missing_shared_scenario_accepts_diff_with_scenario_file() -> None:
    """The same diff, plus a shared scenario file under the configured
    directory, must be accepted (not flagged)."""
    from coord.review import diff_missing_shared_scenario

    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    assert (
        diff_missing_shared_scenario(
            _VIMCODE_SHARED_SCENARIO_DIFF, repo_name="vimcode", reviews_cfg=cfg,
        )
        is False
    )


def test_diff_missing_shared_scenario_accepts_tier2_smoke_spec_step() -> None:
    """A Tier-2 smoke-spec step (issue's explicit carve-out) also satisfies
    the rule, even outside the configured scenario_dir."""
    from coord.review import diff_missing_shared_scenario

    diff = _VIMCODE_SINGLE_BACKEND_TEST_DIFF + (
        "diff --git a/docs/smoke-spec/split.md b/docs/smoke-spec/split.md\n"
        "--- a/docs/smoke-spec/split.md\n"
        "+++ b/docs/smoke-spec/split.md\n"
        "@@ -1,2 +1,3 @@\n"
        "+- split: do X, expect Y\n"
    )
    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    assert (
        diff_missing_shared_scenario(diff, repo_name="vimcode", reviews_cfg=cfg) is False
    )


def test_diff_missing_shared_scenario_inert_for_repo_not_opted_in() -> None:
    """The rule is completely inert for a repo absent from
    ``reviews.require_shared_scenario`` — same diff as the "rejects" case."""
    from coord.review import diff_missing_shared_scenario

    cfg = ReviewsConfig(require_shared_scenario={})
    assert (
        diff_missing_shared_scenario(
            _VIMCODE_SINGLE_BACKEND_TEST_DIFF, repo_name="vimcode", reviews_cfg=cfg,
        )
        is False
    )
    cfg_other_repo = ReviewsConfig(require_shared_scenario={"quadraui": "tests/conformance/scenarios"})
    assert (
        diff_missing_shared_scenario(
            _VIMCODE_SINGLE_BACKEND_TEST_DIFF, repo_name="vimcode", reviews_cfg=cfg_other_repo,
        )
        is False
    )


def test_diff_missing_shared_scenario_honors_stated_refactor_exemption() -> None:
    """A stated pure-refactor/internal-only claim in completion_summary must
    be honoured, the same way CLAUDE.md's black-box rule exempts it."""
    from coord.review import diff_missing_shared_scenario

    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    assert (
        diff_missing_shared_scenario(
            _VIMCODE_SINGLE_BACKEND_TEST_DIFF,
            repo_name="vimcode",
            reviews_cfg=cfg,
            completion_summary="This is a pure refactor; no behavior change.",
        )
        is False
    )


def test_diff_missing_shared_scenario_no_flag_for_empty_or_internal_diff() -> None:
    from coord.review import diff_missing_shared_scenario

    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    assert diff_missing_shared_scenario(None, repo_name="vimcode", reviews_cfg=cfg) is False
    assert diff_missing_shared_scenario("", repo_name="vimcode", reviews_cfg=cfg) is False
    internal_diff = (
        "diff --git a/docs/ARCHITECTURE.md b/docs/ARCHITECTURE.md\n"
        "--- a/docs/ARCHITECTURE.md\n"
        "+++ b/docs/ARCHITECTURE.md\n"
        "@@ -1,2 +1,3 @@\n"
        "+Some clarifying prose.\n"
    )
    assert (
        diff_missing_shared_scenario(internal_diff, repo_name="vimcode", reviews_cfg=cfg)
        is False
    )


def test_shared_scenario_focus_lines_empty_for_repo_not_opted_in() -> None:
    from coord.review import shared_scenario_focus_lines

    cfg = ReviewsConfig(require_shared_scenario={})
    assert shared_scenario_focus_lines(cfg, "vimcode") == []


def test_shared_scenario_focus_lines_names_rule_and_scenario_dir() -> None:
    from coord.review import shared_scenario_focus_lines

    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    lines = shared_scenario_focus_lines(cfg, "vimcode")
    text = "\n".join(lines)
    assert "require_shared_scenario" in text
    assert "tests/conformance/scenarios" in text


def test_shared_scenario_focus_lines_mandatory_banner_when_missing() -> None:
    from coord.review import shared_scenario_focus_lines

    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    lines = shared_scenario_focus_lines(
        cfg, "vimcode", diff_text=_VIMCODE_SINGLE_BACKEND_TEST_DIFF,
    )
    text = "\n".join(lines)
    assert "MUST" in text
    assert "request-changes" in text


def test_shared_scenario_focus_lines_no_banner_when_scenario_present() -> None:
    from coord.review import shared_scenario_focus_lines

    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    lines = shared_scenario_focus_lines(
        cfg, "vimcode", diff_text=_VIMCODE_SHARED_SCENARIO_DIFF,
    )
    text = "\n".join(lines)
    assert "MUST" not in text


def test_build_review_briefing_includes_shared_scenario_section() -> None:
    """End-to-end: an opted-in repo's briefing names the rule and the
    scenario directory, and the mandatory banner fires for a diff that
    changes behaviour without adding one."""
    cfg = ReviewsConfig(require_shared_scenario={"vimcode": "tests/conformance/scenarios"})
    briefing = build_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/vimcode/pull/42",
        repo_github="acme/vimcode",
        repo_name="vimcode",
        issue_number=7,
        issue_title="Add window split",
        issue_body="Add a GTK window split command.",
        branch="issue-7-split",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=cfg,
        repo_claude_md=None,
        diff_text=_VIMCODE_SINGLE_BACKEND_TEST_DIFF,
    )
    assert "require_shared_scenario" in briefing
    assert "tests/conformance/scenarios" in briefing
    assert "MUST" in briefing
    assert "request-changes" in briefing


def test_build_review_briefing_omits_shared_scenario_section_when_not_opted_in() -> None:
    cfg = ReviewsConfig(require_shared_scenario={})
    briefing = build_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/vimcode/pull/42",
        repo_github="acme/vimcode",
        repo_name="vimcode",
        issue_number=7,
        issue_title="Add window split",
        issue_body="Add a GTK window split command.",
        branch="issue-7-split",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=cfg,
        repo_claude_md=None,
        diff_text=_VIMCODE_SINGLE_BACKEND_TEST_DIFF,
    )
    assert "require_shared_scenario" not in briefing


# ── #4174: reuse check ───────────────────────────────────────────────────────


def test_reuse_check_focus_lines_present_by_default() -> None:
    from coord.review import reuse_check_focus_lines

    lines = reuse_check_focus_lines(ReviewsConfig(), assignment_type="work")
    text = "\n".join(lines)
    assert "Reuse check" in text
    assert "duplicates X at file:line" in text


def test_reuse_check_focus_lines_empty_when_opted_out() -> None:
    from coord.review import reuse_check_focus_lines

    cfg = ReviewsConfig(reuse_check=False)
    assert reuse_check_focus_lines(cfg, assignment_type="work") == []


def test_reuse_check_focus_lines_empty_for_non_work_assignment_type() -> None:
    from coord.review import reuse_check_focus_lines

    cfg = ReviewsConfig()
    assert reuse_check_focus_lines(cfg, assignment_type="test-author") == []
    assert reuse_check_focus_lines(cfg, assignment_type="mock-author") == []


def test_build_review_briefing_includes_reuse_check_section_by_default() -> None:
    """A work-leg briefing includes the reuse-check instructions when the
    option is enabled (the default) (#4174)."""
    briefing = build_review_briefing(**_briefing_kwargs())
    assert "Reuse check" in briefing
    assert "duplicates X at file:line" in briefing


def test_build_review_briefing_omits_reuse_check_section_when_disabled() -> None:
    """A repo that opts out with `reviews.reuse_check: false` sees no reuse
    check instructions in its briefing (#4174)."""
    briefing = build_review_briefing(
        **_briefing_kwargs(reviews_cfg=ReviewsConfig(reuse_check=False))
    )
    assert "Reuse check" not in briefing


def test_build_review_briefing_omits_reuse_check_for_mock_author() -> None:
    """The rule is scoped to `type="work"` (and fix rounds, which are
    dispatched with the same type) — not test-author/mock-author/
    epic-decompose diffs (#4174)."""
    briefing = build_review_briefing(
        **_briefing_kwargs(assignment_type="mock-author")
    )
    assert "Reuse check" not in briefing


def test_count_reuse_findings_counts_instructed_phrasing() -> None:
    from coord.review import count_reuse_findings

    body = textwrap.dedent("""\
        ## Blocking findings
        - duplicates `behaviour::nav::NavLoop` at src/behaviour/nav.rs:42; reuse or extend it.

        ## Non-blocking concerns
        None

        ## Nits
        - duplicates a leaf helper at src/tree_controller.rs:88; reuse or extend it.
    """)
    assert count_reuse_findings(body) == 2


def test_count_reuse_findings_zero_when_no_reuse_findings() -> None:
    from coord.review import count_reuse_findings

    body = textwrap.dedent("""\
        ## Blocking findings
        - Off-by-one in the loop bound at src/foo.rs:12.

        ## Non-blocking concerns
        None

        ## Nits
        None
    """)
    assert count_reuse_findings(body) == 0


def test_format_review_header_round_trips_reuse_count() -> None:
    from coord.review import format_review_header, parse_review_header

    header = format_review_header(
        verdict="request-changes", blocking=1, nonblocking=0, nits=1, reuse=1,
    )
    parsed = parse_review_header(header)
    assert parsed is not None
    assert parsed["reuse"] == 1


def test_briefing_test_author_touching_only_sealed_path_no_tamper() -> None:
    """#1175 acceptance criterion 1: a type="test-author" PR that touches only
    tests/acceptance/ms-NN/ must NOT trip mandatory request-changes — writing
    there is the assignment's entire job."""
    diff = (
        "diff --git a/tests/acceptance/ms37/foo.rs b/tests/acceptance/ms37/foo.rs\n"
        "--- a/tests/acceptance/ms37/foo.rs\n"
        "+++ b/tests/acceptance/ms37/foo.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+added_case = 1\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=1175, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        assignment_type="test-author",
    )
    assert "SCOPE VIOLATION" not in briefing
    assert "TAMPER DETECTED" not in briefing
    assert "request-changes is mandatory" not in briefing
    assert "expected writes for type='test-author'" in briefing


def test_briefing_test_author_touching_outside_sealed_path_trips_tamper() -> None:
    """#1175 acceptance criterion 2: a type="test-author" PR that touches a
    file OUTSIDE tests/acceptance/ms-NN/ must trip mandatory request-changes —
    the inverse of the normal rule."""
    diff = (
        "diff --git a/tests/acceptance/ms37/foo.rs b/tests/acceptance/ms37/foo.rs\n"
        "diff --git a/coord/review.py b/coord/review.py\n"
        "--- a/coord/review.py\n"
        "+++ b/coord/review.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+cheated = True\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=1175, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        assignment_type="test-author",
    )
    assert "SEALED ORACLE SCOPE VIOLATION" in briefing
    assert "coord/review.py" in briefing
    assert "request-changes is mandatory" in briefing


def test_briefing_notes_sealed_amendment_apply_commit_as_expected() -> None:
    """#4179: a `test-author` diff whose commit list includes a
    `coord acceptance apply-amendment`-style subject gets the dedicated
    guidance telling the reviewer a red sealed suite after that commit is a
    finding on the issue it names, not a defect in this diff."""
    from coord.commands.acceptance import SEALED_AMENDMENT_APPLY_COMMIT_SUBJECT_PREFIX

    diff = "diff --git a/tests/acceptance/ms37/foo.rs b/tests/acceptance/ms37/foo.rs\n"
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=1175, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        assignment_type="test-author",
        commit_messages=[
            f"{SEALED_AMENDMENT_APPLY_COMMIT_SUBJECT_PREFIX}4178\n\n"
            "Rationale.\n\nApproved-by: alice\nApproved-at: 2026-11-26T00:00:00+00:00\n\n"
            "Refs #4178",
        ],
    )
    assert "SCOPE VIOLATION" not in briefing
    assert "TAMPER DETECTED" not in briefing
    assert "Sealed-amendment apply commit" in briefing
    assert "finding on the issue it names" in briefing


def test_briefing_omits_sealed_amendment_note_without_approval_trailers() -> None:
    """#4179 review: the detection requires the subject to START WITH the
    prefix (never just contain it anywhere in the message) AND both
    `Approved-by:`/`Approved-at:` trailers in the same message — a commit
    that merely mentions the prefix text, or carries the right subject but
    no trailers, must not get the stand-down note."""
    from coord.commands.acceptance import SEALED_AMENDMENT_APPLY_COMMIT_SUBJECT_PREFIX

    diff = "diff --git a/tests/acceptance/ms37/foo.rs b/tests/acceptance/ms37/foo.rs\n"
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=1175, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        assignment_type="test-author",
        commit_messages=[
            # Subject carries the prefix, but no Approved-by/Approved-at.
            f"{SEALED_AMENDMENT_APPLY_COMMIT_SUBJECT_PREFIX}4178\n\nRationale.\n\nRefs #4178",
            # Prefix text appears, but not as the subject (not startswith).
            f"edit the slice; see docs note: {SEALED_AMENDMENT_APPLY_COMMIT_SUBJECT_PREFIX}4178"
            "\n\nApproved-by: alice\nApproved-at: 2026-11-26T00:00:00+00:00",
        ],
    )
    assert "Sealed-amendment apply commit" not in briefing


def test_briefing_omits_sealed_amendment_note_without_a_matching_commit() -> None:
    """The new guidance is scoped to diffs that actually carry a
    sealed-amendment-apply commit — an ordinary test-author PR with no such
    commit must not see it (it would be noise, not guidance)."""
    diff = "diff --git a/tests/acceptance/ms37/foo.rs b/tests/acceptance/ms37/foo.rs\n"
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=1175, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        assignment_type="test-author",
        commit_messages=["authored ms37 slice from the gate-a contract"],
    )
    assert "Sealed-amendment apply commit" not in briefing


def test_briefing_mock_author_touching_only_sealed_path_no_tamper() -> None:
    """#1175: mock-author gets the same exemption as test-author (contract.md
    + mocks under the same sealed tree)."""
    diff = "diff --git a/tests/acceptance/ms05/contract.md b/tests/acceptance/ms05/contract.md\n"
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=1175, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        assignment_type="mock-author",
    )
    assert "SCOPE VIOLATION" not in briefing
    assert "TAMPER DETECTED" not in briefing


def test_briefing_mock_author_touching_outside_sealed_path_trips_tamper() -> None:
    diff = (
        "diff --git a/tests/acceptance/ms05/contract.md b/tests/acceptance/ms05/contract.md\n"
        "diff --git a/coord/agent.py b/coord/agent.py\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=1175, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        assignment_type="mock-author",
    )
    assert "SEALED ORACLE SCOPE VIOLATION" in briefing
    assert "coord/agent.py" in briefing


def test_briefing_work_type_still_trips_tamper_on_sealed_touch() -> None:
    """#1175 acceptance criterion 3 (regression guard): a type="work" PR
    touching tests/acceptance/** must still trip the original mandatory
    request-changes rule, unaffected by the test-author/mock-author
    exemption. Same fixture as
    test_briefing_flags_tamper_when_diff_touches_sealed_path but explicit
    about assignment_type (defaults to "work")."""
    diff = (
        "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
        "--- a/tests/acceptance/ms01/foo.rs\n"
        "+++ b/tests/acceptance/ms01/foo.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+cheated = True\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/coord-tui", repo_name="coord-tui",
        issue_number=944, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        assignment_type="work",
    )
    assert "SEALED ORACLE TAMPER DETECTED" in briefing
    assert "request-changes is mandatory" in briefing
    assert "SCOPE VIOLATION" not in briefing


# ── #1552: the driver entry point is part of the sealed oracle ─────────────
#
# Since #1175 a `test-author` on the `tui-tuidriver` route could not author a
# runnable slice AT ALL: `cargo test --test acceptance` cannot see
# `tests/acceptance/ms-38/slice.rs` until `tui/tests/acceptance.rs`
# `include!`s it, and that file sits outside the only sealed path there was,
# so wiring the slice in was a mandatory request-changes and not wiring it in
# shipped dead code. The real branch is `test-author-ms-38-slice-1124`
# (PR #1536): commit 91d5b42 is the shape these tests say must be ALLOWED,
# 7f48bcf ("delete the include! line to pass review") is the degenerate
# outcome that must no longer be the only legal option.

_TUI_SEALED = ["tests/acceptance/", "tui/tests/acceptance.rs"]


def _author_briefing(diff: str, **kwargs) -> str:
    return build_review_briefing(
        pr_number=1536, pr_url=None, repo_github="acme/claude-coordinator",
        repo_name="claude-coordinator",
        issue_number=1124, issue_title="X", issue_body="",
        branch="test-author-ms-38-slice-1124", worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=_TUI_SEALED,
        sealed_entrypoints=["tui/tests/acceptance.rs"],
        assignment_type="test-author",
        **kwargs,
    )


def test_briefing_test_author_may_wire_slice_into_declared_entrypoint() -> None:
    """#1552 primary goal: slice files + the declared driver entry point is a
    LEGAL test-author diff — no mandatory request-changes."""
    diff = (
        "diff --git a/tests/acceptance/ms-38/plans_help_1124.rs "
        "b/tests/acceptance/ms-38/plans_help_1124.rs\n"
        "--- /dev/null\n"
        "+++ b/tests/acceptance/ms-38/plans_help_1124.rs\n"
        "@@ -0,0 +1,3 @@\n"
        "+fn plans_help_overlay() {}\n"
        "diff --git a/tui/tests/acceptance.rs b/tui/tests/acceptance.rs\n"
        "--- a/tui/tests/acceptance.rs\n"
        "+++ b/tui/tests/acceptance.rs\n"
        "@@ -1,2 +1,3 @@\n"
        '+include!("../../tests/acceptance/ms-38/plans_help_1124.rs");\n'
    )
    briefing = _author_briefing(diff)
    assert "SEALED ORACLE SCOPE VIOLATION" not in briefing
    assert "TAMPER DETECTED" not in briefing
    assert "request-changes is mandatory" not in briefing
    assert "expected writes for type='test-author'" in briefing
    # The narrower entry-point rule is stated, not just silence.
    assert "Driver entry point — additive registration only" in briefing


def test_briefing_test_author_entrypoint_allowance_is_narrow() -> None:
    """#1552: the allowance is 'add a registration line', not 'rewrite the
    crate root' — and deleting it to narrow the diff is called out as the
    non-fix it is (the 7f48bcf outcome)."""
    diff = (
        "diff --git a/tests/acceptance/ms-38/plans_help_1124.rs "
        "b/tests/acceptance/ms-38/plans_help_1124.rs\n"
        "diff --git a/tui/tests/acceptance.rs b/tui/tests/acceptance.rs\n"
    )
    briefing = _author_briefing(diff)
    assert "rewriting, reordering, or deleting" in briefing
    assert "Deleting the registration line to make a diff look" in briefing


def test_briefing_test_author_other_paths_still_refused_with_entrypoint() -> None:
    """#1552: widening the sealed set to the entry point must NOT weaken the
    rule for anything else — an implementation file still trips it."""
    diff = (
        "diff --git a/tests/acceptance/ms-38/plans_help_1124.rs "
        "b/tests/acceptance/ms-38/plans_help_1124.rs\n"
        "diff --git a/tui/tests/acceptance.rs b/tui/tests/acceptance.rs\n"
        "diff --git a/tui/src/app.rs b/tui/src/app.rs\n"
        "--- a/tui/src/app.rs\n"
        "+++ b/tui/src/app.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+let cheated = true;\n"
    )
    briefing = _author_briefing(diff)
    assert "SEALED ORACLE SCOPE VIOLATION" in briefing
    assert "tui/src/app.rs" in briefing
    assert "request-changes is mandatory" in briefing


def test_briefing_entrypoint_is_exact_match_not_a_prefix() -> None:
    """#1552: an entrypoint names one FILE. A near-miss sibling
    (`...rs.bak`) must not slip through on a `startswith` match."""
    diff = "diff --git a/tui/tests/acceptance.rs.bak b/tui/tests/acceptance.rs.bak\n"
    briefing = _author_briefing(diff)
    assert "SEALED ORACLE SCOPE VIOLATION" in briefing
    assert "tui/tests/acceptance.rs.bak" in briefing


def test_briefing_work_type_trips_tamper_on_entrypoint() -> None:
    """#1552, the other direction: a `type="work"` worker editing the oracle's
    crate root is tamper — it can unwire the slice it is graded against
    without ever touching `tests/acceptance/**`."""
    diff = (
        "diff --git a/tui/tests/acceptance.rs b/tui/tests/acceptance.rs\n"
        "--- a/tui/tests/acceptance.rs\n"
        "+++ b/tui/tests/acceptance.rs\n"
        "@@ -1,3 +1,2 @@\n"
        '-include!("../../tests/acceptance/ms-38/plans_help_1124.rs");\n'
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/claude-coordinator",
        repo_name="claude-coordinator",
        issue_number=1124, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=_TUI_SEALED,
        sealed_entrypoints=["tui/tests/acceptance.rs"],
        assignment_type="work",
    )
    assert "SEALED ORACLE TAMPER DETECTED" in briefing
    assert "tui/tests/acceptance.rs" in briefing
    assert "request-changes is mandatory" in briefing


def test_briefing_work_type_trips_tamper_on_relocated_slice() -> None:
    """#2896: the ms-33/38/65/67 slices moved from the repo-root
    `tests/acceptance/` into `tui/tests/acceptance/` — a `type="work"` diff
    touching one at its NEW location must still trip mandatory
    request-changes, exactly as it did at the old one."""
    diff = (
        "diff --git a/tui/tests/acceptance/ms-65/board_tabs_2282.rs "
        "b/tui/tests/acceptance/ms-65/board_tabs_2282.rs\n"
        "--- a/tui/tests/acceptance/ms-65/board_tabs_2282.rs\n"
        "+++ b/tui/tests/acceptance/ms-65/board_tabs_2282.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+// cheated\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/claude-coordinator",
        repo_name="claude-coordinator",
        issue_number=2282, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/", "tui/tests/acceptance.rs", "tui/tests/acceptance/"],
        sealed_entrypoints=["tui/tests/acceptance.rs"],
        assignment_type="work",
    )
    assert "SEALED ORACLE TAMPER DETECTED" in briefing
    assert "tui/tests/acceptance/ms-65/board_tabs_2282.rs" in briefing
    assert "request-changes is mandatory" in briefing


def test_briefing_pure_rename_between_two_sealed_paths_is_not_tamper() -> None:
    """#2896 review: relocating a sealed slice from one already-sealed
    location to another (both declared by AcceptanceConfig.sealed_paths — a
    byte-identical `git mv`, git's own `similarity index 100%`) is not
    tampering. Only the rename hunks are present here — no content-changing
    hunk touches either path — mirroring the real #2896 PR's relocated
    slices."""
    diff = (
        "diff --git a/tests/acceptance/ms-65/board_tabs_2282.rs "
        "b/tui/tests/acceptance/ms-65/board_tabs_2282.rs\n"
        "similarity index 100%\n"
        "rename from tests/acceptance/ms-65/board_tabs_2282.rs\n"
        "rename to tui/tests/acceptance/ms-65/board_tabs_2282.rs\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/claude-coordinator",
        repo_name="claude-coordinator",
        issue_number=2282, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/", "tui/tests/acceptance.rs", "tui/tests/acceptance/"],
        sealed_entrypoints=["tui/tests/acceptance.rs"],
        assignment_type="work",
    )
    assert "SEALED ORACLE TAMPER DETECTED" not in briefing


def test_briefing_rename_out_of_the_sealed_tree_still_trips_tamper() -> None:
    """The narrow carve-out only covers a move between two ALREADY-sealed
    locations — a rename that moves sealed content somewhere unsealed is
    exactly the exfiltration case the tamper check exists to catch, so it
    must still trip."""
    diff = (
        "diff --git a/tests/acceptance/ms-65/board_tabs_2282.rs "
        "b/src/board_tabs_2282.rs\n"
        "similarity index 100%\n"
        "rename from tests/acceptance/ms-65/board_tabs_2282.rs\n"
        "rename to src/board_tabs_2282.rs\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/claude-coordinator",
        repo_name="claude-coordinator",
        issue_number=2282, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/", "tui/tests/acceptance.rs", "tui/tests/acceptance/"],
        sealed_entrypoints=["tui/tests/acceptance.rs"],
        assignment_type="work",
    )
    assert "SEALED ORACLE TAMPER DETECTED" in briefing
    assert "tests/acceptance/ms-65/board_tabs_2282.rs" in briefing


def test_diff_touched_sealed_paths_exempts_sealed_to_sealed_pure_rename() -> None:
    from coord.review import _diff_touched_sealed_paths

    diff = (
        "diff --git a/tests/acceptance/ms-65/foo.rs b/tui/tests/acceptance/ms-65/foo.rs\n"
        "similarity index 100%\n"
        "rename from tests/acceptance/ms-65/foo.rs\n"
        "rename to tui/tests/acceptance/ms-65/foo.rs\n"
    )
    sealed = ["tests/acceptance/", "tui/tests/acceptance/"]
    assert _diff_touched_sealed_paths(diff, sealed) == []


def test_diff_touched_sealed_paths_still_flags_a_content_edit_at_the_same_path() -> None:
    """Sanity: the exemption is keyed to git's own rename markers, not to
    "old path == new path pattern" — a plain content edit (no rename lines)
    at a sealed path is untouched by the carve-out."""
    from coord.review import _diff_touched_sealed_paths

    diff = "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
    assert _diff_touched_sealed_paths(diff, ["tests/acceptance/"]) == ["tests/acceptance/"]


def test_briefing_pytest_route_has_no_entrypoint_section() -> None:
    """#1552: the pytest route legitimately declares no entry point (pytest
    discovers by directory), so nothing extra is said and #1175's rule is
    completely unchanged for it."""
    diff = (
        "diff --git a/tests/acceptance/ms-37/test_usage_cli_1115.py "
        "b/tests/acceptance/ms-37/test_usage_cli_1115.py\n"
    )
    briefing = build_review_briefing(
        pr_number=42, pr_url=None, repo_github="acme/claude-coordinator",
        repo_name="claude-coordinator",
        issue_number=1115, issue_title="X", issue_body="",
        branch="my-branch", worker_machine="laptop", same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True), repo_claude_md=None,
        diff_text=diff,
        sealed_paths=["tests/acceptance/"],
        sealed_entrypoints=[],
        assignment_type="test-author",
    )
    assert "Driver entry point" not in briefing
    assert "SCOPE VIOLATION" not in briefing


def test_pr_diff_truncates_at_max_chars(monkeypatch) -> None:
    """#612: github_ops.pr_diff caps a huge diff and appends a truncation note."""
    from coord import github_ops

    big = "x" * 10_000
    monkeypatch.setattr(github_ops, "_gh", lambda *args, **kwargs: big)
    out = github_ops.pr_diff("acme/api", 42, max_chars=100)
    assert out is not None
    assert out.startswith("x" * 100)
    assert "[diff truncated at 100 chars]" in out
    assert len(out) < len(big)


def test_pr_diff_max_chars_none_returns_full_diff(monkeypatch) -> None:
    """#1475: max_chars=None must return the diff byte-for-byte, with no
    truncation and no trailing note — needed so `compute_patch_id` hashes
    exactly what the merge-time `get_branch_patch_id` compare-API fetch
    hashes, whatever the diff's size."""
    from coord import github_ops

    big = "x" * 100_000
    monkeypatch.setattr(github_ops, "_gh", lambda *args, **kwargs: big)
    out = github_ops.pr_diff("acme/api", 42, max_chars=None)
    assert out == big


def test_truncate_diff_text_matches_pr_diff_truncation(monkeypatch) -> None:
    """#1475: truncate_diff_text is the extracted helper pr_diff uses
    internally — calling it directly on a full diff must produce the exact
    same display copy pr_diff would have returned for that max_chars."""
    from coord import github_ops

    big = "x" * 10_000
    monkeypatch.setattr(github_ops, "_gh", lambda *args, **kwargs: big)
    via_pr_diff = github_ops.pr_diff("acme/api", 42, max_chars=100)
    via_helper = github_ops.truncate_diff_text(big, max_chars=100)
    assert via_pr_diff == via_helper


def _diff_for(path: str, n_lines: int) -> str:
    lines = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}"]
    lines += [f"+line {i}" for i in range(n_lines)]
    return "\n".join(lines) + "\n"


def test_truncate_diff_text_cuts_on_file_boundary_not_mid_hunk() -> None:
    """#2819: truncation must never hand the reviewer a partial hunk — the
    cut lands on the last `diff --git` boundary that fits, so every file
    kept in the output is complete."""
    from coord import github_ops

    diff = _diff_for("a.py", 20) + _diff_for("b.py", 20) + _diff_for("c.py", 2000)
    out = github_ops.truncate_diff_text(diff, max_chars=1000)

    # Both kept files are present in full (their own last line included);
    # nothing stops mid-hunk.
    assert "+line 19\ndiff --git a/b.py" in out
    assert "+line 19\n... [diff truncated" in out
    assert "diff --git a/c.py" not in out


def test_truncate_diff_text_lists_omitted_files() -> None:
    """#2819: a reviewer handed a truncated diff must be told which files
    it did not see, so it can inspect them directly instead of silently
    missing them."""
    from coord import github_ops

    diff = _diff_for("a.py", 20) + _diff_for("b.py", 20) + _diff_for("c.py", 2000)
    out = github_ops.truncate_diff_text(diff, max_chars=1000)

    assert "1 file(s) omitted" in out
    assert "Files omitted by truncation" in out
    assert "  - c.py" in out
    # Only the dropped file is listed — the kept files aren't flagged as omitted.
    assert "  - a.py" not in out
    assert "  - b.py" not in out


def test_truncate_diff_text_falls_back_to_char_slice_when_no_boundary_fits() -> None:
    """#2819: when even the first file's own diff exceeds max_chars (or the
    input has no `diff --git` boundaries at all), fall back to the old raw
    character slice rather than emitting an empty string."""
    from coord import github_ops

    diff = _diff_for("huge.py", 5000)
    out = github_ops.truncate_diff_text(diff, max_chars=1000)

    assert len(out) > 1000  # head (1000 chars) + trailing note
    assert out.startswith(diff[:1000])
    assert "omitted" not in out  # no boundary found -> no file list to report


def test_truncate_diff_text_flags_huge_first_file_as_incomplete() -> None:
    """#2819 follow-up: when the *first* file's own diff already exceeds
    max_chars, the char-slice fallback used to let it ride into `head`
    looking complete (its header made it in, so it never appeared on the
    "omitted" list) while its body was silently cut mid-hunk. A reviewer
    trusting the omitted-files list would wrongly conclude the huge first
    file was shown in full. It must now be called out explicitly, distinct
    from files that were dropped entirely."""
    from coord import github_ops

    diff = _diff_for("huge.py", 5000) + _diff_for("small.py", 5)
    out = github_ops.truncate_diff_text(diff, max_chars=1000)

    # The huge first file is cut off mid-hunk, not omitted entirely — it
    # must be flagged as incomplete rather than silently passing review.
    assert "huge.py" in out
    assert "cut off mid-diff" in out
    assert "INCOMPLETE" in out
    # The trailing file is genuinely never shown at all — still on the
    # separate "omitted" list.
    assert "1 file(s) omitted" in out
    assert "Files omitted by truncation" in out
    assert "  - small.py" in out


def test_pr_diff_returns_none_on_gh_error(monkeypatch) -> None:
    """#612: pr_diff is best-effort — a gh failure yields None, not a raise."""
    from coord import github_ops

    def _boom(*args, **kwargs):
        raise RuntimeError("gh exploded")

    monkeypatch.setattr(github_ops, "_gh", _boom)
    assert github_ops.pr_diff("acme/api", 42) is None


# ── dispatch_review (integration with mocked agent HTTP) ────────────────────


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeHTTPClient:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, *, json: dict, timeout: float) -> _FakeHTTPResponse:
        self.calls.append((url, json))
        return _FakeHTTPResponse(self._payload)


class _BadRequestResponse:
    """Simulates an agent 400 'does not handle repo' response (#904)."""

    def raise_for_status(self) -> None:
        import httpx
        raise httpx.HTTPStatusError(
            "400 Bad Request",
            request=httpx.Request("POST", "http://test/assign"),
            response=httpx.Response(
                400,
                text='{"error": "this agent does not handle repo"}',
            ),
        )

    def json(self) -> dict:
        return {"error": "this agent does not handle repo"}


class _FallThroughClient:
    """HTTP client that rejects one URL with 400, succeeds for all others (#904)."""

    def __init__(self, reject_fragment: str, success_payload: dict) -> None:
        self._reject_fragment = reject_fragment
        self._success_payload = success_payload
        self.calls: list[str] = []

    def post(self, url: str, *, json: dict, timeout: float):
        self.calls.append(url)
        if self._reject_fragment in url:
            return _BadRequestResponse()
        return _FakeHTTPResponse(self._success_payload)


class _AllRejectingClient:
    """HTTP client that always returns 400 (#904 exhaustion test)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def post(self, url: str, *, json: dict, timeout: float):
        self.calls.append(url)
        return _BadRequestResponse()


class _ServerErrorResponse:
    """Simulates a transient agent 500 (mid-restart, unhandled exception, #904
    fix #2) — NOT a definitive "this agent doesn't handle this repo" rejection."""

    def raise_for_status(self) -> None:
        import httpx
        raise httpx.HTTPStatusError(
            "500 Internal Server Error",
            request=httpx.Request("POST", "http://test/assign"),
            response=httpx.Response(500, text='{"error": "internal error"}'),
        )

    def json(self) -> dict:
        return {"error": "internal error"}


class _AllServerErrorClient:
    """HTTP client that always returns 500 (#904 fix #2 transient-5xx test)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def post(self, url: str, *, json: dict, timeout: float):
        self.calls.append(url)
        return _ServerErrorResponse()


def test_dispatch_review_skipped_when_disabled(two_machine_config: Config) -> None:
    cfg = replace(two_machine_config, reviews=ReviewsConfig(enabled=False))
    board = Board()
    result = dispatch_review(
        _completed_assignment(), board, cfg,
        http_client=_FakeHTTPClient({"id": "x"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    assert board.active == []


def test_dispatch_review_skipped_for_failed_assignment(
    two_machine_config: Config,
) -> None:
    failed = replace(_completed_assignment(), status="failed")
    board = Board()
    result = dispatch_review(
        failed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "x"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None


def test_dispatch_review_skipped_when_no_branch(two_machine_config: Config) -> None:
    no_branch = replace(_completed_assignment(), branch=None)
    board = Board()
    result = dispatch_review(
        no_branch, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "x"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None


def test_dispatch_review_skipped_for_review_type(two_machine_config: Config) -> None:
    """Reviews don't trigger reviews-of-reviews — avoid infinite loops."""
    review = replace(_completed_assignment(), type="review")
    board = Board()
    result = dispatch_review(
        review, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "x"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    # #1627: passing a non-work id (e.g. a "smoke" assignment mistaken for
    # the work row — the vimcode #613 incident) used to be a bare
    # `return None` with zero diagnostic trail. It now names itself and
    # points at the escape hatch for "what IS the work row for this issue".
    assert review.review_dispatch_reason is not None
    assert "not reviewable work" in review.review_dispatch_reason
    assert "coord diagnose" in review.review_dispatch_reason


def test_dispatch_review_dispatches_for_mock_author_type(
    two_machine_config: Config,
) -> None:
    """#930 fix: a completed ``type="mock-author"`` (Gate A) assignment must
    be eligible for review dispatch, not just ``type="work"`` — otherwise a
    Gate A branch can never reach a review through any `coord` command
    (`coord pr`, `coord notify`, the daemon tick), contradicting the type's
    own docstring/system-prompt promise that it flows through the same
    Work -> Test -> Review -> Merge pipeline as ordinary work."""
    board = Board()
    completed = replace(
        _completed_assignment(),
        type="mock-author",
        assignment_id="ma-1",
        branch="ms-5-gate-a",
    )
    client = _FakeHTTPClient({"id": "review-id-ma"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 43,
            "url": "https://github.com/acme/api/pull/43",
            "existed": True,
        },
        claude_md_reader=lambda p: "# Project rules\n",
        issue_body_fetcher=lambda repo, num: "issue body text",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert result.type == "review"
    assert result.review_of_assignment_id == "ma-1"
    assert board.active == [result]


def test_dispatch_review_dispatches_for_test_author_type(
    two_machine_config: Config,
) -> None:
    """#1141 fix: a completed ``type="test-author"`` (#931, per-issue JIT
    acceptance-slice authoring) assignment must be eligible for review
    dispatch, not just ``type="work"``/``"mock-author"`` — otherwise a
    test-author branch can never reach a review through any `coord` command
    (`coord pr`, `coord notify`, the daemon tick), the exact silent stall
    confirmed live on PR #1139 (epic #1117/ms-37 retrofit)."""
    board = Board()
    completed = replace(
        _completed_assignment(),
        type="test-author",
        assignment_id="ta-1",
        branch="ms-37-test-author",
    )
    client = _FakeHTTPClient({"id": "review-id-ta"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 44,
            "url": "https://github.com/acme/api/pull/44",
            "existed": True,
        },
        claude_md_reader=lambda p: "# Project rules\n",
        issue_body_fetcher=lambda repo, num: "issue body text",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert result.type == "review"
    assert result.review_of_assignment_id == "ta-1"
    assert board.active == [result]


def test_dispatch_review_skipped_when_work_terminal(
    two_machine_config: Config, monkeypatch
) -> None:
    """#522 chokepoint: a completed work whose issue is closed / PR merged must
    not be reviewed — the second flood vector (reviews of already-merged
    #349/#194). Short-circuits before opening a PR and marks the row done."""
    monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)
    completed = _completed_assignment()
    board = Board()
    pr_calls = {"n": 0}

    def _pr_lookup(repo_github, **kw):
        pr_calls["n"] += 1
        return {"number": 1, "url": "u", "existed": True}

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "x"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    assert board.active == []
    assert pr_calls["n"] == 0, "must short-circuit before opening a PR"
    assert completed.review_state == "done"


def test_dispatch_pending_reviews_skips_terminal_rows(
    two_machine_config: Config, monkeypatch
) -> None:
    """#522: the bulk pending-review loop never dispatches a review for an
    already-merged row — it marks it done so it drops out of `eligible`."""
    from coord.review import dispatch_pending_reviews

    monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)
    # test_state="passed" so the row clears the Test-before-Review gate and the
    # bulk loop reaches the #522 terminal check (a merged row was smoke-tested
    # before it merged).
    completed = replace(
        _completed_assignment(), review_state="pending", test_state="passed"
    )
    board = Board(completed=[completed])

    dispatched = dispatch_pending_reviews(board, two_machine_config)

    assert dispatched == []
    assert completed.review_state == "done"


def test_dispatch_review_sends_to_different_machine_and_appends_to_board(
    two_machine_config: Config,
) -> None:
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42,
            "url": "https://github.com/acme/api/pull/42",
            "existed": True,
        },
        claude_md_reader=lambda p: "# Project rules\n",
        issue_body_fetcher=lambda repo, num: "issue body text",
        now=123.0,
        # Branch check mocked: this test covers routing, not remote-branch detection.
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert result.type == "review"
    assert result.machine_name == "server"  # different from worker (laptop)
    assert result.review_target == "42"
    assert result.review_of_assignment_id == "abc123"
    assert result.status == "running"
    assert result.assignment_id == "review-id-1"
    assert result.dispatched_at == 123.0
    assert board.active == [result]

    # Verify the HTTP payload went to the reviewer machine with the review
    # type and the reviewer system prompt.
    assert len(client.calls) == 1
    url, payload = client.calls[0]
    assert "server.tail" in url
    assert payload["type"] == "review"
    assert payload["system_prompt"] == REVIEWER_SYSTEM_PROMPT
    assert payload["review_target"] == "42"
    assert payload["repo_path"] == "/srv/api"  # reviewer's local path
    assert "# Project rules" in payload["briefing"]


def test_dispatch_review_reclaims_a_leaked_claim_and_dispatches(
    two_machine_config: Config,
) -> None:
    """#4003: a `review_claims` row that outlived the dispatch that took
    it (no review row behind it, older than the grace window) must not
    deny forever with the misleading "lost the atomic dispatch-claim
    race — #3113" reason — the very next `dispatch_review` call reclaims
    it and a review actually gets dispatched.
    """
    import time as time_mod

    from coord.state import REVIEW_CLAIM_LEAK_GRACE_SECS, claim_review_dispatch, get_connection
    from coord import sql as sql_mod

    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})

    # Simulate a prior dispatcher that claimed the dispatch and then died
    # (a `database is locked` collision right after the claim landed) —
    # the row leaked, with no review assignment ever created behind it.
    assert claim_review_dispatch(completed.assignment_id) is True
    conn = get_connection()
    sql_mod.execute(
        conn,
        "UPDATE review_claims SET claimed_at=? WHERE of_assignment_id=?",
        (time_mod.time() - REVIEW_CLAIM_LEAK_GRACE_SECS - 1.0, completed.assignment_id),
    )
    conn.commit()

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42,
            "url": "https://github.com/acme/api/pull/42",
            "existed": True,
        },
        claude_md_reader=lambda p: "# Project rules\n",
        issue_body_fetcher=lambda repo, num: "issue body text",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert result.type == "review"
    assert result.review_of_assignment_id == completed.assignment_id
    assert len(client.calls) == 1


def test_dispatch_review_pins_first_review_to_configured_model(
    two_machine_config: Config,
) -> None:
    """#3787: a first review (``review_iteration=0``, the default) still
    resolves via the operator's ``models.pinned["review"]`` (opus by
    default) — only a re-review gets the cheaper sonnet default."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    assert completed.review_iteration == 0
    client = _FakeHTTPClient({"id": "review-id-first"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42",
            "existed": True,
        },
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert result.model == "opus"
    _, payload = client.calls[0]
    assert payload["model"] == "opus"


def test_dispatch_review_pins_rereview_to_sonnet_regardless_of_review_pin(
    two_machine_config: Config,
) -> None:
    """#3787: once ``completed.review_iteration > 0`` — i.e. ``completed``
    is itself a bounce-fix worker leg — the re-review dispatches on the
    cheaper fleet-default ``sonnet``, not the opus ``review`` pin."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    completed.review_iteration = 2
    client = _FakeHTTPClient({"id": "review-id-rereview"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42",
            "existed": True,
        },
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert result.model == "sonnet"
    _, payload = client.calls[0]
    assert payload["model"] == "sonnet"


def _opencode_repo_config(*, reviews_provider: str | None) -> Config:
    """A repo pinned to `provider: opencode`, with a distinctly-named
    claude-type provider (`review-claude`) also registered, so a test can
    tell "the review's own provider" apart from both `repo.provider` and
    the bare implicit `"claude"` default by name alone."""
    repo = Repo(
        name="api", github="acme/api", depends_on=[], default_branch="main",
        provider="opencode",
    )
    return Config(
        repos=[repo],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                capabilities=["python", "provider:opencode"], repos=["api"],
                repo_paths={"api": "/work/api"},
            ),
            Machine(
                name="server", host="server.tail",
                capabilities=["python", "provider:opencode"], repos=["api"],
                repo_paths={"api": "/srv/api"},
            ),
        ],
        reviews=ReviewsConfig(
            enabled=True, auto_dispatch=True, provider=reviews_provider,
        ),
        providers=ProvidersConfig(
            definitions={
                "claude": ProviderDef(type="claude"),
                "opencode": ProviderDef(type="opencode"),
                "review-claude": ProviderDef(type="claude"),
            },
        ),
    )


def test_dispatch_review_uses_reviews_provider_over_repo_provider(
) -> None:
    """#1811 acceptance: `reviews.provider` set to a claude-type provider on
    a repo pinned to an opencode-type provider (`repo.provider="opencode"`)
    dispatches the review through the named claude-type provider, NOT
    through opencode — the whole point of #1811 (worker on opencode,
    reviewer on claude, zero shared model family). Must fail against
    today's code, where the review guard always resolves `repo.provider`
    (there is no way to override it) and the wire payload never even
    carries a "provider" key for reviews at all."""
    cfg = _opencode_repo_config(reviews_provider="review-claude")
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-claude-1"})

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42",
            "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    # Recorded on the Assignment exactly like coord.dispatch.dispatch()
    # records the work provider — not silently dropped.
    assert result.provider_name == "review-claude"

    assert len(client.calls) == 1
    _url, payload = client.calls[0]
    assert payload["provider"] == "review-claude"


def test_dispatch_review_unset_provider_inherits_repo_provider(
) -> None:
    """#1811 regression: leaving `reviews.provider` unset must inherit
    `repo.provider` exactly as it did before this field existed — the
    behavior of every existing deployment (none of which set the brand-new
    key) must not change."""
    cfg = _opencode_repo_config(reviews_provider=None)
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-opencode-1"})

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42",
            "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert result.provider_name == "opencode"
    assert len(client.calls) == 1
    _url, payload = client.calls[0]
    assert payload["provider"] == "opencode"


def test_dispatch_review_uses_feature_branch_for_opted_in_milestone(
    two_machine_config: Config,
) -> None:
    """#934: a repo that opted into the git model (develop_branch set)
    diffs/opens the PR against `feature/ms-NN`, not `default_branch`, when
    the completed work's issue belongs to that milestone."""
    from dataclasses import replace as _replace

    cfg = _replace(
        two_machine_config,
        repos=[_replace(two_machine_config.repos[0], develop_branch="develop")],
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})
    pr_lookup_calls = []

    def _pr_lookup(repo_github, **kw):
        pr_lookup_calls.append(kw)
        return {"number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True}

    dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        milestone_fetcher=lambda repo_github, issue_number: 42,
    )

    assert pr_lookup_calls[0]["default_branch"] == "feature/ms-42"
    _, payload = client.calls[0]
    assert payload["branch"] == "feature/ms-42"


def test_dispatch_review_pr_lookup_includes_riding_members_only(
    two_machine_config: Config, coord_db,
) -> None:
    """#4246 review blocking finding: `dispatch_review`'s own `pr_lookup`
    call opens/finds a PR exactly like `open_pr_for_completed_work` does,
    so it must resolve the SAME ride-along members — otherwise a PR opened
    down this path (the early #2844 open didn't happen: no repo config, a
    transient `gh` failure, `dispatch_pending_pr_opens` hasn't ticked) would
    close the anchor only and leave every rider silently open on merge. A
    `state="released"` member (one whose bundle never landed) must be
    excluded, same filter `coord.dispatch.dispatch()` applies to the Work
    briefing."""
    from coord.models import RideAlongMember
    from coord.state import save_ride_along

    save_ride_along(
        "api", 1,
        [
            RideAlongMember(
                anchor_repo="api", anchor_issue=1, member_issue=55,
                title="Rider", position=0, state="riding",
            ),
            RideAlongMember(
                anchor_repo="api", anchor_issue=1, member_issue=56,
                title="Released rider", position=1, state="released",
            ),
        ],
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})
    pr_lookup_calls = []

    def _pr_lookup(repo_github, **kw):
        pr_lookup_calls.append(kw)
        return {"number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True}

    dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert pr_lookup_calls[0]["ride_along_members"] == [55]


def test_dispatch_review_milestone_fetcher_not_consulted_for_base_branch_when_not_opted_in(
    two_machine_config: Config,
) -> None:
    """#934: a repo without `develop_branch` stays on `default_branch` for
    the PR base even if the milestone_fetcher would return one for it — the
    `develop_branch` fetch itself is still skipped.

    #4189 (fix round): the SAME fetcher IS now called once, for the
    tranche-convention lookup, which is resolved independently of whether
    the repo opted into `develop_branch` or has an acceptance driver (see
    `TestDispatchReviewTrancheConventionWithoutAcceptanceDriver` below) —
    only the PR-base-branch resolution this test covers stays a no-op."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})
    milestone_fetcher_calls = []

    def _fetcher(repo_github, issue_number):
        milestone_fetcher_calls.append((repo_github, issue_number))
        return None  # not under any milestone — no tranche lookup to chase

    dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        milestone_fetcher=_fetcher,
    )

    _, payload = client.calls[0]
    assert payload["branch"] == "main"
    assert milestone_fetcher_calls == [("acme/api", completed.issue_number)]
    assert "Epic tranche convention" not in payload["briefing"]


def test_dispatch_review_tolerates_repo_stand_in_without_develop_branch(
    two_machine_config: Config,
) -> None:
    """#1388: some Repo-shaped stand-ins (a wire-reconstructed object, or a
    stale install predating #934) lack ``develop_branch`` entirely — direct
    attribute access raised ``AttributeError`` and 500'd the dashboard's
    dispatch-review action. Must fail open to `default_branch`, exactly like
    a repo that has not opted into the develop/feature-branch model."""

    class _StandInRepo:
        """Repo-shaped stand-in predating ``develop_branch`` (#934) but
        carrying the older #323 ``provider`` field, so this isolates the
        regression to the one attribute review.py failed to guard."""

        name = "api"
        github = "acme/api"
        default_branch = "main"
        provider = None

    cfg = replace(two_machine_config, repos=[_StandInRepo()])
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    _, payload = client.calls[0]
    assert payload["branch"] == "main"


def test_dispatch_review_flags_sealed_acceptance_dir_when_driver_configured(
    two_machine_config: Config,
) -> None:
    """#944 sealing v1: dispatch_review must thread sealed_paths through to
    the briefing for any repo with an oracle-loop acceptance driver."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig
    from dataclasses import replace as _replace

    cfg = _replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
        }),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})

    dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert len(client.calls) == 1
    _, payload = client.calls[0]
    assert "Sealed paths (do not touch)" in payload["briefing"]
    assert "tests/acceptance/" in payload["briefing"]


def test_dispatch_review_flags_coordinator_owned_docs_without_config(
    two_machine_config: Config,
) -> None:
    """#2966: dispatch_review must thread coordinator_doc_paths through to
    the briefing for EVERY repo, not just ones that configure
    coordinator_only_files — two_machine_config's "api" repo sets neither."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})

    dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert len(client.calls) == 1
    _, payload = client.calls[0]
    assert "Coordinator-owned docs (do not touch)" in payload["briefing"]
    assert "CLAUDE.md" in payload["briefing"]


# ── #3180: mechanical short-circuit — record request-changes directly,      ─
# never dispatch a review leg for a violation the coordinator already knows ─
# about at prompt-assembly time. ─────────────────────────────────────────────


def test_dispatch_review_mechanical_short_circuit_for_coordinator_doc(
    two_machine_config: Config,
) -> None:
    """#3180 acceptance: a diff touching CLAUDE.md (a coordinator-owned doc,
    on by default per COORDINATOR_OWNED_DOC_DEFAULTS) must record
    request-changes WITHOUT a review leg ever being dispatched — not just a
    briefing that says so (that's the whole point of this issue: the old
    behavior already computed this and then paid a full review leg to be
    told what it just computed)."""
    from coord.issue_store import _read_verdict_source_local  # noqa: PLC0415
    from coord.state import load_assignment_review_verdict  # noqa: PLC0415

    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "should-never-be-used"})
    diff = (
        "diff --git a/CLAUDE.md b/CLAUDE.md\n"
        "--- a/CLAUDE.md\n"
        "+++ b/CLAUDE.md\n"
        "@@ -1,2 +1,3 @@\n"
        "+A new coordinator rule the worker added itself.\n"
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    # The real dispatch path: no HTTP POST to any agent at all. A string
    # assertion on a prompt nobody ever sent proves nothing — this is the
    # actual proof no review leg was spent.
    assert client.calls == []

    assert result is not None
    assert result.type == "review"
    assert result.status == "done"
    assert result.review_verdict == "request-changes"
    assert result.verdict_source == "mechanical"
    assert "CLAUDE.md" in (result.verdict_source_reason or "")
    assert "COORDINATOR-OWNED DOC EDITED" in result.briefing

    # The verdict is durably recorded, not just returned in-memory — read it
    # back from the DB the same way `coord gates` would.
    review_state, review_verdict = load_assignment_review_verdict(result.assignment_id)
    assert review_verdict == "request-changes"
    source, reason = _read_verdict_source_local(result.assignment_id)
    assert source == "mechanical"
    assert reason and "CLAUDE.md" in reason

    # And it was propagated onto the parent work row, exactly like a real
    # reviewer's request-changes would be.
    assert completed.review_state == "done"
    assert completed.review_verdict == "request-changes"


def test_dispatch_review_mechanical_short_circuit_for_sealed_path(
    two_machine_config: Config,
) -> None:
    """#3180 acceptance: same short-circuit for a sealed-path tamper hit,
    for a plain type="work" diff (no SEALED_PATH_AUTHOR_TYPES carve-out
    applies to it)."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig

    cfg = replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
        }),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "should-never-be-used"})
    diff = (
        "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
        "--- a/tests/acceptance/ms01/foo.rs\n"
        "+++ b/tests/acceptance/ms01/foo.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+cheated = True\n"
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 43, "url": "https://github.com/acme/api/pull/43", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert client.calls == []
    assert result is not None
    assert result.review_verdict == "request-changes"
    assert result.verdict_source == "mechanical"
    assert "tests/acceptance/" in (result.verdict_source_reason or "")
    assert "SEALED ORACLE TAMPER DETECTED" in result.briefing
    assert completed.review_state == "done"
    assert completed.review_verdict == "request-changes"


def test_dispatch_review_mechanical_short_circuit_respects_sealed_author_carveout(
    two_machine_config: Config,
) -> None:
    """#3180 acceptance: the sealed-path mechanical check must respect the
    existing SEALED_PATH_AUTHOR_TYPES carve-out — a test-author diff
    confined to the sealed tree is its JOB, not tamper, so it must NOT
    short-circuit and must get a normal review exactly as before."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig

    cfg = replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
        }),
    )
    board = Board()
    completed = replace(
        _completed_assignment(machine="laptop"),
        type="test-author",
        assignment_id="ta-42",
        branch="ms-01-test-author",
    )
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-ta"})
    diff = (
        "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
        "--- a/tests/acceptance/ms01/foo.rs\n"
        "+++ b/tests/acceptance/ms01/foo.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+new_slice = True\n"
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 44, "url": "https://github.com/acme/api/pull/44", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    # A real review leg WAS dispatched — the confined-to-sealed-tree diff is
    # expected for this assignment type, never a mechanical request-changes.
    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None


def test_dispatch_review_mechanical_short_circuit_fires_for_author_scope_violation(
    two_machine_config: Config,
) -> None:
    """#3180: the OTHER mandatory sealed-path shape — a test-author diff
    that touches something OUTSIDE the sealed tree — must also
    short-circuit (the #1175 'SCOPE VIOLATION' banner)."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig

    cfg = replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
        }),
    )
    board = Board()
    completed = replace(
        _completed_assignment(machine="laptop"),
        type="test-author",
        assignment_id="ta-43",
        branch="ms-01-test-author",
    )
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "should-never-be-used"})
    diff = (
        "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
        "--- a/tests/acceptance/ms01/foo.rs\n"
        "+++ b/tests/acceptance/ms01/foo.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+new_slice = True\n"
        "diff --git a/coord/agent.py b/coord/agent.py\n"
        "--- a/coord/agent.py\n"
        "+++ b/coord/agent.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+sneaky_edit = True\n"
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 45, "url": "https://github.com/acme/api/pull/45", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert client.calls == []
    assert result is not None
    assert result.review_verdict == "request-changes"
    assert result.verdict_source == "mechanical"
    assert "coord/agent.py" in (result.verdict_source_reason or "")
    assert "SEALED ORACLE SCOPE VIOLATION" in result.briefing


def test_dispatch_review_unaffected_when_no_mechanical_violation(
    two_machine_config: Config,
) -> None:
    """#3180 acceptance: a diff touching neither a coordinator-owned doc nor
    a sealed path is unaffected — a normal review is still dispatched."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-normal"})
    diff = (
        "diff --git a/coord/agent.py b/coord/agent.py\n"
        "--- a/coord/agent.py\n"
        "+++ b/coord/agent.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+ordinary_change = True\n"
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 46, "url": "https://github.com/acme/api/pull/46", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None
    assert completed.review_state != "done"


# ── #3674: pre-review mechanical gate — runs BEFORE review dispatch, a gate
# failure bounces back to the worker without ever spending a review leg ─────


def test_dispatch_review_prereview_gate_blocks_review_dispatch(
    two_machine_config: Config,
) -> None:
    """#3674 acceptance: a repo-configured gate finding (here, the
    added-lines comment lint) must record request-changes WITHOUT a review
    leg ever being dispatched — the same proof shape as the #3180 tests
    above: no HTTP POST to any agent, not just a string assertion on a
    prompt nobody ever sent."""
    from coord.config import PrereviewGateRepoConfig
    from coord.issue_store import _read_verdict_source_local  # noqa: PLC0415
    from coord.state import load_assignment_review_verdict  # noqa: PLC0415

    cfg = replace(
        two_machine_config,
        prereview_gate=PrereviewGateConfig(
            repos={"api": PrereviewGateRepoConfig(enabled=True)}
        ),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "should-never-be-used"})
    diff = (
        "diff --git a/coord/foo.py b/coord/foo.py\n"
        "--- a/coord/foo.py\n"
        "+++ b/coord/foo.py\n"
        "@@ -1,1 +1,2 @@\n"
        " def f(): pass\n"
        "+# see #999 for why this works this way\n"
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    # The actual proof no review leg was spent: zero HTTP calls.
    assert client.calls == []

    assert result is not None
    assert result.type == "review"
    assert result.status == "done"
    assert result.review_verdict == "request-changes"
    assert result.verdict_source == "mechanical"
    assert "prereview mechanical gate" in (result.verdict_source_reason or "")
    assert "PRE-REVIEW MECHANICAL GATE FAILED" in result.briefing
    assert "#999" in result.briefing

    review_state, review_verdict = load_assignment_review_verdict(result.assignment_id)
    assert review_verdict == "request-changes"
    source, reason = _read_verdict_source_local(result.assignment_id)
    assert source == "mechanical"
    assert reason and "prereview mechanical gate" in reason

    assert completed.review_state == "done"
    assert completed.review_verdict == "request-changes"


def test_dispatch_review_prereview_gate_disabled_dispatches_normally(
    two_machine_config: Config,
) -> None:
    """A repo with no `prereview_gate:` entry (the default) must behave
    exactly as before — a real review leg is dispatched even for a diff
    that WOULD trip the gate's checks if it were enabled."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-1"})
    diff = (
        "diff --git a/coord/foo.py b/coord/foo.py\n"
        "--- a/coord/foo.py\n"
        "+++ b/coord/foo.py\n"
        "@@ -1,1 +1,2 @@\n"
        " def f(): pass\n"
        "+# see #999 for why this works this way\n"
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None


def test_dispatch_review_prereview_gate_runs_before_sealed_path_short_circuit(
    two_machine_config: Config,
) -> None:
    """#3674: the gate's OWN finding must win — and be the one recorded —
    even when the diff would ALSO trip the #3180 sealed-path check, proving
    the gate runs first (both are "before a review leg" short-circuits; the
    gate's verdict_source_reason, not the sealed-path one, must be what's
    recorded when both would fire)."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig, PrereviewGateRepoConfig

    cfg = replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
        }),
        prereview_gate=PrereviewGateConfig(
            repos={"api": PrereviewGateRepoConfig(enabled=True)}
        ),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "should-never-be-used"})
    diff = (
        "diff --git a/tests/acceptance/ms01/foo.rs b/tests/acceptance/ms01/foo.rs\n"
        "--- a/tests/acceptance/ms01/foo.rs\n"
        "+++ b/tests/acceptance/ms01/foo.rs\n"
        "@@ -1,2 +1,3 @@\n"
        "+// previously this test asserted something else\n"
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert client.calls == []
    assert result is not None
    assert "prereview mechanical gate" in (result.verdict_source_reason or "")


# ── #3674 review round 1 (blocking): semver/feature-matrix wiring through
# the real dispatch_review call path — repo_path must be the WORKER
# machine's own checkout, verified against its own head before ANY command
# is allowed to run, and a gate crash must never abort the whole batch ──────


def test_dispatch_review_prereview_gate_passes_worker_machine_repo_path_and_head_sha(
    two_machine_config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The previous wiring passed `candidates[0][0].repo_path(...)` — the
    top-ranked REVIEWER candidate (here `server`, `/srv/api`), never the
    worker's own checkout (here `laptop`, `/work/api`). Assert the call
    into `run_prereview_gate` now receives the WORKER machine's repo_path
    and the independently-fetched `review_head_sha`, so the gate itself can
    verify it before trusting it for a real `subprocess.run`."""
    import coord.review as review_mod
    from coord.config import PrereviewGateRepoConfig

    cfg = replace(
        two_machine_config,
        prereview_gate=PrereviewGateConfig(
            repos={"api": PrereviewGateRepoConfig(enabled=True, semver_command="true")}
        ),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-1"})

    captured: dict = {}

    def fake_gate(**kwargs):
        captured.update(kwargs)
        return review_mod.GateResult(passed=True)

    monkeypatch.setattr(review_mod, "run_prereview_gate", fake_gate)

    dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: "diff --git a/x b/x\n+fn ok() {}\n",
        branch_sha_fetcher=lambda repo_github, branch: "deadbeef",
    )

    assert captured["repo_path"] == "/work/api"
    assert captured["expected_head_sha"] == "deadbeef"


def test_dispatch_review_prereview_gate_crash_fails_open_to_normal_dispatch(
    two_machine_config: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A gate that raises (a bug, an unexpected edge case in a repo-
    configured command) must NOT abort the whole `dispatch_pending_reviews`
    batch — `dispatch_review`'s own #3113 outer except releases the claim
    and RE-RAISES past an uncaught exception here, which would otherwise
    cost every OTHER eligible row in the same bulk pass. Fail open: treat
    the crash like "gate found nothing" and continue to a real review
    dispatch."""
    import logging

    import coord.review as review_mod
    from coord.config import PrereviewGateRepoConfig

    cfg = replace(
        two_machine_config,
        prereview_gate=PrereviewGateConfig(
            repos={"api": PrereviewGateRepoConfig(enabled=True, semver_command="true")}
        ),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-1"})

    def boom(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(review_mod, "run_prereview_gate", boom)

    with caplog.at_level(logging.ERROR, logger="coord.review"):
        result = dispatch_review(
            completed, board, cfg,
            http_client=client,
            pr_lookup=lambda repo_github, **kw: {
                "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
            },
            claude_md_reader=lambda p: None,
            issue_body_fetcher=lambda repo, num: "",
            now=123.0,
            remote_branch_checker=lambda repo, branch: True,
            diff_fetcher=lambda repo, num, **kw: "diff --git a/x b/x\n+fn ok() {}\n",
        )

    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None
    assert any("prereview mechanical gate crashed" in rec.message for rec in caplog.records)


# ── #3509: Tier-2 lane-kind smoke-spec entrypoints — additive-only, not
# sealed ───────────────────────────────────────────────────────────────────


def test_dispatch_review_mechanical_short_circuit_for_lane_entrypoint_weakened(
    two_machine_config: Config,
) -> None:
    """#3509 acceptance: a work diff that REMOVES an existing line from a
    Tier-2 lane-kind (tui-pty) smoke-spec entry point must short-circuit to
    a mandatory request-changes, WITHOUT a review leg ever being
    dispatched — mirrors the sealed-path mechanical tests above."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig

    cfg = replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(
                kind="tui-pty", run="coord-acceptance-tui-pty {ms}",
                entrypoint="smoke/tui-pty.yaml",
            ),
        }),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "should-never-be-used"})
    diff = (
        "diff --git a/smoke/tui-pty.yaml b/smoke/tui-pty.yaml\n"
        "--- a/smoke/tui-pty.yaml\n"
        "+++ b/smoke/tui-pty.yaml\n"
        "@@ -5,3 +5,1 @@\n"
        "-  - expect_within: {ms: 500, text: \"menu opened\"}\n"
        "-  - expect_silent: {seconds: 2}\n"
        "+  - key: esc\n"
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 50, "url": "https://github.com/acme/api/pull/50", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert client.calls == []
    assert result is not None
    assert result.review_verdict == "request-changes"
    assert result.verdict_source == "mechanical"
    assert "smoke/tui-pty.yaml" in (result.verdict_source_reason or "")
    assert "SMOKE-SPEC ENTRY POINT WEAKENED" in result.briefing
    assert completed.review_state == "done"
    assert completed.review_verdict == "request-changes"


def test_dispatch_review_lane_entrypoint_pure_addition_gets_normal_review(
    two_machine_config: Config,
) -> None:
    """#3509 acceptance: a work diff that only ADDS a new step to a Tier-2
    lane-kind entry point is NOT a violation — growing the smoke spec is the
    whole point of `coord bugbash`'s ratchet — so a normal review IS
    dispatched, exactly like any other unremarkable diff."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig

    cfg = replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(
                kind="tui-pty", run="coord-acceptance-tui-pty {ms}",
                entrypoint="smoke/tui-pty.yaml",
            ),
        }),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-lane-add"})
    diff = (
        "diff --git a/smoke/tui-pty.yaml b/smoke/tui-pty.yaml\n"
        "--- a/smoke/tui-pty.yaml\n"
        "+++ b/smoke/tui-pty.yaml\n"
        "@@ -5,1 +5,2 @@\n"
        "+  - expect_within: {ms: 500, text: \"menu opened\"}\n"
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 51, "url": "https://github.com/acme/api/pull/51", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None


def test_dispatch_review_lane_entrypoint_brand_new_file_gets_normal_review(
    two_machine_config: Config,
) -> None:
    """A wholly new smoke-spec entry point file (nothing to weaken yet) must
    never mechanically short-circuit."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig

    cfg = replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(
                kind="gtk-native", run="coord-acceptance-gtk-native {ms}",
                entrypoint="smoke/gtk.yaml",
            ),
        }),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-lane-new"})
    diff = (
        "diff --git a/smoke/gtk.yaml b/smoke/gtk.yaml\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/smoke/gtk.yaml\n"
        "@@ -0,0 +1,2 @@\n"
        "+steps:\n"
        "+  - launch: {}\n"
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 52, "url": "https://github.com/acme/api/pull/52", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None


def test_lane_entrypoint_violation_lines_pure_addition_is_not_a_violation() -> None:
    from coord.review import _lane_entrypoint_violation_lines

    diff = (
        "diff --git a/smoke/tui-pty.yaml b/smoke/tui-pty.yaml\n"
        "--- a/smoke/tui-pty.yaml\n"
        "+++ b/smoke/tui-pty.yaml\n"
        "@@ -5,1 +5,2 @@\n"
        "+  - key: enter\n"
    )
    touched, lines = _lane_entrypoint_violation_lines(diff, ["smoke/tui-pty.yaml"])
    assert touched is None
    assert lines == []


def test_lane_entrypoint_violation_lines_flags_a_removed_step() -> None:
    from coord.review import _lane_entrypoint_violation_lines

    diff = (
        "diff --git a/smoke/tui-pty.yaml b/smoke/tui-pty.yaml\n"
        "--- a/smoke/tui-pty.yaml\n"
        "+++ b/smoke/tui-pty.yaml\n"
        "@@ -5,2 +5,1 @@\n"
        "-  - expect_silent: {seconds: 2}\n"
        "+  - key: enter\n"
    )
    touched, lines = _lane_entrypoint_violation_lines(diff, ["smoke/tui-pty.yaml"])
    assert touched == ["smoke/tui-pty.yaml"]
    assert "SMOKE-SPEC ENTRY POINT WEAKENED" in lines[0]


def test_lane_entrypoint_violation_lines_flags_a_loosened_latency_budget() -> None:
    """A "raised latency budget" weakening reads, textually, as a removed
    line followed by a looser replacement — exactly like a removed step."""
    from coord.review import _lane_entrypoint_violation_lines

    diff = (
        "diff --git a/smoke/win-native.yaml b/smoke/win-native.yaml\n"
        "--- a/smoke/win-native.yaml\n"
        "+++ b/smoke/win-native.yaml\n"
        "@@ -3,1 +3,1 @@\n"
        "-  - expect_within: {ms: 200, text: \"ready\"}\n"
        "+  - expect_within: {ms: 20000, text: \"ready\"}\n"
    )
    touched, lines = _lane_entrypoint_violation_lines(diff, ["smoke/win-native.yaml"])
    assert touched == ["smoke/win-native.yaml"]


def test_lane_entrypoint_violation_lines_ignores_unrelated_files() -> None:
    """A removal in some OTHER file must never flag the lane entrypoint."""
    from coord.review import _lane_entrypoint_violation_lines

    diff = (
        "diff --git a/coord/agent.py b/coord/agent.py\n"
        "--- a/coord/agent.py\n"
        "+++ b/coord/agent.py\n"
        "@@ -1,2 +1,1 @@\n"
        "-removed_line = True\n"
    )
    touched, lines = _lane_entrypoint_violation_lines(diff, ["smoke/tui-pty.yaml"])
    assert touched is None
    assert lines == []


def test_lane_entrypoint_violation_lines_empty_when_no_additive_entrypoints() -> None:
    from coord.review import _lane_entrypoint_violation_lines

    diff = (
        "diff --git a/smoke/tui-pty.yaml b/smoke/tui-pty.yaml\n"
        "--- a/smoke/tui-pty.yaml\n"
        "+++ b/smoke/tui-pty.yaml\n"
        "@@ -5,2 +5,1 @@\n"
        "-  - expect_silent: {seconds: 2}\n"
    )
    assert _lane_entrypoint_violation_lines(diff, None) == (None, [])
    assert _lane_entrypoint_violation_lines(diff, []) == (None, [])
    assert _lane_entrypoint_violation_lines(None, ["smoke/tui-pty.yaml"]) == (None, [])


# ── #4287: review gate on native evidence ────────────────────────────────────


def test_diff_is_native_visible_reuses_config_predicate() -> None:
    """`diff_is_native_visible` is a thin wrapper over
    `coord.config.is_native_visible` — both signals ((a) issue text +
    native_run_cmd, (b) diff-shape via capability_rules) must still fire
    through it, and a diff with neither signal must not."""
    native_repo = Repo(
        name="quadrapost", github="acme/quadrapost", depends_on=[],
        default_branch="main", native_run_cmd="node src/main.ts --gui",
    )
    assert diff_is_native_visible(
        repo=native_repo,
        issue_body="Fix the request bar overflow on the native (--gui) window.",
        labels=[],
        diff_text="diff --git a/src/app.ts b/src/app.ts\n@@ -1 +1 @@\n-a\n+b\n",
        capability_rules=[],
    )
    assert not diff_is_native_visible(
        repo=native_repo,
        issue_body="Fix a typo in the server-side logging format string.",
        labels=[],
        diff_text="diff --git a/src/app.ts b/src/app.ts\n@@ -1 +1 @@\n-a\n+b\n",
        capability_rules=[],
    )
    plain_repo = Repo(name="api", github="acme/api", depends_on=[], default_branch="main")
    assert diff_is_native_visible(
        repo=plain_repo,
        issue_body="",
        labels=[],
        diff_text=(
            "diff --git a/src/macos/backend.rs b/src/macos/backend.rs\n"
            "@@ -1 +1 @@\n-a\n+b\n"
        ),
        capability_rules=[SmokeRule(files=["src/macos/"], requires=["macos"])],
    )
    assert not diff_is_native_visible(
        repo=plain_repo,
        issue_body="",
        labels=[],
        diff_text="diff --git a/coord/agent.py b/coord/agent.py\n@@ -1 +1 @@\n-a\n+b\n",
        capability_rules=[SmokeRule(files=["src/macos/"], requires=["macos"])],
    )


def test_native_evidence_comment_bodies_filters_by_marker() -> None:
    """Only the `coord:event=native_evidence` comments are returned — an
    unrelated comment (even one that happens to mention the same words)
    must not be picked up."""
    evidence_body = format_native_evidence(
        assignment_id="nat1", capability="macos", machine_name="macmini",
        tests=[{"id": "launch", "status": "pass", "message": ""}],
        capture_paths=["/evidence/nat1/window.png"],
        capture_urls=["https://raw.githubusercontent.com/acme/quadrapost/main/x.png"],
    )
    comments = [
        {"body": "Just a plain human comment about native UI work."},
        {"body": evidence_body},
        {"body": "<!-- coord:event=smoke_result -->\nunrelated marker"},
    ]
    bodies = native_evidence_comment_bodies(comments)
    assert bodies == [evidence_body]


def test_native_evidence_capture_present_true_with_a_capture() -> None:
    body = format_native_evidence(
        assignment_id="nat1", capability="macos", machine_name="macmini",
        tests=[{"id": "launch", "status": "pass", "message": ""}],
        capture_paths=["/evidence/nat1/window.png"],
        capture_urls=[None],
    )
    assert native_evidence_capture_present([body])


def test_native_evidence_capture_present_false_for_parked_comment() -> None:
    """A 'no capable host was available' park comment carries no capture
    heading — #4284 item 4 treats it as 'native check not performed',
    same as no comment at all."""
    body = format_native_evidence(
        assignment_id="nat1", capability="macos", machine_name=None,
        unavailable_reason="No configured machine declares capability 'macos'.",
    )
    assert not native_evidence_capture_present([body])


def test_native_evidence_capture_present_false_for_zero_captures() -> None:
    body = format_native_evidence(
        assignment_id="nat1", capability="macos", machine_name="macmini",
        tests=[{"id": "launch", "status": "pass", "message": ""}],
    )
    assert not native_evidence_capture_present([body])


def test_native_evidence_capture_present_false_when_no_bodies() -> None:
    assert not native_evidence_capture_present([])


def test_briefing_native_evidence_embeds_capture_when_present() -> None:
    body = format_native_evidence(
        assignment_id="nat1", capability="macos", machine_name="macmini",
        tests=[{"id": "launch", "status": "pass", "message": ""}],
        capture_paths=["/evidence/nat1/window.png"],
        capture_urls=["https://raw.githubusercontent.com/acme/quadrapost/main/x.png"],
    )
    briefing = build_review_briefing(
        **_briefing_kwargs(native_visible=True, native_evidence_comment_bodies=[body])
    )
    assert "## Native evidence" in briefing
    assert "window.png" in briefing or "raw.githubusercontent.com" in briefing
    assert "NATIVE EVIDENCE MISSING" not in briefing


def test_briefing_native_evidence_mandatory_banner_when_missing() -> None:
    briefing = build_review_briefing(
        **_briefing_kwargs(native_visible=True, native_evidence_comment_bodies=[])
    )
    assert "NATIVE EVIDENCE MISSING" in briefing
    assert "request-changes is mandatory" in briefing


def test_briefing_native_evidence_banner_fires_for_parked_comment_too() -> None:
    """A 'no capable host' park comment is present but carries no capture —
    the briefing must still render the mandatory banner, not the context
    section, since there is nothing for the reviewer to look at."""
    parked_body = format_native_evidence(
        assignment_id="nat1", capability="macos", machine_name=None,
        unavailable_reason="No configured machine declares capability 'macos'.",
    )
    briefing = build_review_briefing(
        **_briefing_kwargs(
            native_visible=True, native_evidence_comment_bodies=[parked_body],
        )
    )
    assert "NATIVE EVIDENCE MISSING" in briefing
    assert "## Native evidence (#4284" not in briefing


def test_briefing_no_native_evidence_section_when_not_native_visible() -> None:
    """native_visible defaults to False — a diff with no native-evidence
    signal gets neither the context section nor the mandatory banner."""
    briefing = build_review_briefing(**_briefing_kwargs())
    assert "Native evidence" not in briefing
    assert "NATIVE EVIDENCE MISSING" not in briefing


def test_mechanical_mandatory_verdict_native_evidence_missing() -> None:
    from coord.review import _mechanical_mandatory_verdict

    result = _mechanical_mandatory_verdict(
        assignment_type="work",
        diff_text="diff --git a/src/macos/x.rs b/src/macos/x.rs\n@@ -1 +1 @@\n-a\n+b\n",
        sealed_paths=None,
        sealed_entrypoints=None,
        coordinator_doc_paths=None,
        native_visible=True,
        native_evidence_has_capture=False,
        repo_name="quadrapost",
    )
    assert result is not None
    kind, touched, lines = result
    assert kind == "native_evidence_missing"
    assert any("NATIVE EVIDENCE MISSING" in line for line in lines)


def test_mechanical_mandatory_verdict_native_evidence_present_is_not_a_violation() -> None:
    from coord.review import _mechanical_mandatory_verdict

    assert _mechanical_mandatory_verdict(
        assignment_type="work",
        diff_text="diff --git a/src/macos/x.rs b/src/macos/x.rs\n@@ -1 +1 @@\n-a\n+b\n",
        sealed_paths=None,
        sealed_entrypoints=None,
        coordinator_doc_paths=None,
        native_visible=True,
        native_evidence_has_capture=True,
        repo_name="quadrapost",
    ) is None


def test_mechanical_mandatory_verdict_not_native_visible_ignores_missing_capture() -> None:
    from coord.review import _mechanical_mandatory_verdict

    assert _mechanical_mandatory_verdict(
        assignment_type="work",
        diff_text="diff --git a/coord/agent.py b/coord/agent.py\n@@ -1 +1 @@\n-a\n+b\n",
        sealed_paths=None,
        sealed_entrypoints=None,
        coordinator_doc_paths=None,
        native_visible=False,
        native_evidence_has_capture=False,
        repo_name="api",
    ) is None


def _native_visible_config(
    two_machine_config: Config, *, native_run_cmd: str | None = "cargo run --example app",
) -> Config:
    """#4287: a config whose diff-shape signal makes `src/macos/` native-
    visible — no issue-text signal needed. The repo has a native-evidence
    producer (`native_run_cmd`) unless *native_run_cmd* is None."""
    return replace(
        two_machine_config,
        repos=[replace(r, native_run_cmd=native_run_cmd) for r in two_machine_config.repos],
        smoke_tests=SmokeTestsConfig(
            capability_rules=[SmokeRule(files=["src/macos/"], requires=["macos"])],
        ),
    )


_NATIVE_VISIBLE_DIFF = (
    "diff --git a/src/macos/backend.rs b/src/macos/backend.rs\n"
    "--- a/src/macos/backend.rs\n"
    "+++ b/src/macos/backend.rs\n"
    "@@ -1,2 +1,3 @@\n"
    "+rewrote_the_overflow_fix = True\n"
)


def test_dispatch_review_mechanical_short_circuit_for_native_evidence_missing(
    two_machine_config: Config,
) -> None:
    """#4287 acceptance: a native-visible diff with no native-evidence
    capture comment must record request-changes WITHOUT a review leg ever
    being dispatched — the same #3180 short-circuit shape as the sealed-path
    / coordinator-doc / lane-entrypoint mechanical checks above."""
    cfg = _native_visible_config(two_machine_config)
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "should-never-be-used"})

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 60, "url": "https://github.com/acme/api/pull/60", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: _NATIVE_VISIBLE_DIFF,
        native_evidence_comments_fetcher=lambda repo, num: [],
    )

    assert client.calls == []
    assert result is not None
    assert result.review_verdict == "request-changes"
    assert result.verdict_source == "mechanical"
    assert "native evidence missing" in (result.verdict_source_reason or "")
    assert "NATIVE EVIDENCE MISSING" in result.briefing
    assert completed.review_state == "done"
    assert completed.review_verdict == "request-changes"


def test_dispatch_review_dispatches_normally_when_native_evidence_capture_present(
    two_machine_config: Config,
) -> None:
    """#4287 acceptance: once a native-evidence capture comment exists, the
    diff is reviewed normally — and the reviewer's own briefing carries the
    capture as context, not just the diff."""
    cfg = _native_visible_config(two_machine_config)
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-native-ok"})
    evidence_body = format_native_evidence(
        assignment_id="nat1", capability="macos", machine_name="macmini",
        tests=[{"id": "launch", "status": "pass", "message": ""}],
        capture_paths=["/evidence/nat1/window.png"],
        capture_urls=["https://raw.githubusercontent.com/acme/quadrapost/main/x.png"],
    )

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 61, "url": "https://github.com/acme/api/pull/61", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: _NATIVE_VISIBLE_DIFF,
        native_evidence_comments_fetcher=lambda repo, num: [{"body": evidence_body}],
    )

    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None
    _, payload = client.calls[0]
    assert "## Native evidence" in payload["briefing"]
    assert "window.png" in payload["briefing"] or "raw.githubusercontent.com" in payload["briefing"]


def test_dispatch_review_native_evidence_fetch_failure_fails_open(
    two_machine_config: Config,
) -> None:
    """#4287: a `gh` fetch failure for the native-evidence comment list is
    an infra problem, not proof the evidence is missing — must never
    mechanically block the review."""
    cfg = _native_visible_config(two_machine_config)
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-native-failopen"})

    def _raising_fetcher(repo, num):
        raise RuntimeError("gh: network unreachable")

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 62, "url": "https://github.com/acme/api/pull/62", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: _NATIVE_VISIBLE_DIFF,
        native_evidence_comments_fetcher=_raising_fetcher,
    )

    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None


def test_dispatch_review_skips_native_evidence_fetch_for_non_native_diff(
    two_machine_config: Config,
) -> None:
    """A diff with no native-visible signal at all must never pay the extra
    `gh` round trip for native-evidence comments."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-plain"})
    calls: list[int] = []

    def _tracking_fetcher(repo, num):
        calls.append(num)
        return []

    diff = (
        "diff --git a/coord/agent.py b/coord/agent.py\n"
        "--- a/coord/agent.py\n"
        "+++ b/coord/agent.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+ordinary_change = True\n"
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 63, "url": "https://github.com/acme/api/pull/63", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
        native_evidence_comments_fetcher=_tracking_fetcher,
    )

    assert calls == []
    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"


def _native_scoped_diff_fetcher(repo: str, base: str, ref: str) -> str:
    """A native-visible branch whose resolution delta is non-empty, so a
    scoped re-review has real work and only the native-evidence rule can
    send it back to a full review."""
    if ref == "oldsha":
        return _NATIVE_VISIBLE_DIFF
    return _NATIVE_VISIBLE_DIFF + "+and_the_follow_up_fix = True\n"


def test_dispatch_scoped_review_falls_back_when_native_evidence_missing(
    two_machine_config: Config,
) -> None:
    """#4287: the scoped (delta-only) re-review path runs the same shared
    mechanical check as the full `dispatch_review` — a native-visible
    branch with no evidence comment must return None so the caller falls
    back to a full `dispatch_review`, exactly like a sealed-path/lane-
    entrypoint violation already does for this path."""
    cfg = _native_visible_config(two_machine_config)
    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()
    client = _FakeHTTPClient({"id": "scoped-should-never-be-used"})

    result = dispatch_scoped_review(
        entry, prior, board, cfg,
        http_client=client, now=999.0, diff_fetcher=_native_scoped_diff_fetcher,
        issue_body_fetcher=lambda repo, num: "",
        native_evidence_comments_fetcher=lambda repo, num: [],
    )

    assert result is None
    assert client.calls == []


def test_diff_is_native_visible_tolerates_uncached_labels() -> None:
    """`cached_issue_labels` returns None on a cache miss; a repo with a
    `native_run_cmd` must not crash on it."""
    repo = Repo(
        name="quadrapost", github="acme/quadrapost", depends_on=[],
        default_branch="main", native_run_cmd="node src/main.ts --gui",
    )
    assert not diff_is_native_visible(
        repo=repo, issue_body="", labels=None,
        diff_text="diff --git a/src/app.ts b/src/app.ts\n@@ -1 +1 @@\n-a\n+b\n",
        capability_rules=[],
    )


def test_native_evidence_producer_available_follows_native_run_cmd() -> None:
    assert native_evidence_producer_available(
        Repo(name="app", github="acme/app", depends_on=[], default_branch="main",
             native_run_cmd="node src/main.ts --gui")
    )
    assert not native_evidence_producer_available(
        Repo(name="lib", github="acme/lib", depends_on=[], default_branch="main")
    )


def test_briefing_native_evidence_unavailable_note_when_no_producer() -> None:
    """A native-visible diff in a repo that cannot produce a capture gets an
    "evidence unavailable" note telling the reviewer the missing capture is
    not a finding — never the mandatory banner."""
    briefing = build_review_briefing(
        **_briefing_kwargs(
            native_visible=True, native_evidence_comment_bodies=[],
            native_evidence_producer=False,
        )
    )
    assert "## Native evidence unavailable" in briefing
    assert "NOT a finding" in briefing
    assert "NATIVE EVIDENCE MISSING" not in briefing
    assert "request-changes is mandatory" not in briefing


def test_briefing_embeds_hand_posted_capture_even_without_producer() -> None:
    body = format_native_evidence(
        assignment_id="manual", capability="macos", machine_name="macmini",
        tests=[{"id": "driver", "status": "pass", "message": ""}],
        capture_paths=["/evidence/manual/open.png"],
    )
    briefing = build_review_briefing(
        **_briefing_kwargs(
            native_visible=True, native_evidence_comment_bodies=[body],
            native_evidence_producer=False,
        )
    )
    assert "## Native evidence (#4284" in briefing
    assert "open.png" in briefing
    assert "Native evidence unavailable" not in briefing


def test_dispatch_review_no_producer_reviews_normally_without_capture(
    two_machine_config: Config,
) -> None:
    """#4306: a native-visible diff in a repo with no `native_run_cmd` has no
    way to ever get a capture — it must be dispatched to a real reviewer
    (with the "unavailable" note), never mechanically rejected."""
    cfg = _native_visible_config(two_machine_config, native_run_cmd=None)
    board = Board()
    completed = _completed_assignment(machine="laptop")
    board.completed.append(completed)
    client = _FakeHTTPClient({"id": "review-id-no-producer"})

    result = dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 62, "url": "https://github.com/acme/api/pull/62", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: _NATIVE_VISIBLE_DIFF,
        native_evidence_comments_fetcher=lambda repo, num: [],
    )

    assert len(client.calls) == 1
    assert result is not None
    assert result.status == "running"
    assert result.verdict_source is None
    _, payload = client.calls[0]
    assert "## Native evidence unavailable" in payload["briefing"]
    assert "NATIVE EVIDENCE MISSING" not in payload["briefing"]


def test_dispatch_scoped_review_no_producer_does_not_fall_back(
    two_machine_config: Config,
) -> None:
    """#4306: the scoped re-review path applies the same producer rule — a
    native-visible delta in a repo with no producer is reviewed in scope
    rather than bounced to a full review that would reject it."""
    cfg = _native_visible_config(two_machine_config, native_run_cmd=None)
    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()
    client = _FakeHTTPClient({"id": "scoped-no-producer"})

    dispatch_scoped_review(
        entry, prior, board, cfg,
        http_client=client, now=999.0, diff_fetcher=_native_scoped_diff_fetcher,
        issue_body_fetcher=lambda repo, num: "",
        native_evidence_comments_fetcher=lambda repo, num: [],
    )

    assert len(client.calls) == 1


def test_briefing_additive_only_entrypoint_advisory_text_when_unviolated() -> None:
    """A non-violating diff gets the advisory "additive only" guidance, not
    the mandatory banner."""
    briefing = build_review_briefing(
        **_briefing_kwargs(additive_only_entrypoints=["smoke/tui-pty.yaml"])
    )
    assert "Smoke-spec entry point — additive only, not sealed" in briefing
    assert "SMOKE-SPEC ENTRY POINT WEAKENED" not in briefing


def test_briefing_additive_only_entrypoint_mandatory_banner_when_violated() -> None:
    diff = (
        "diff --git a/smoke/tui-pty.yaml b/smoke/tui-pty.yaml\n"
        "--- a/smoke/tui-pty.yaml\n"
        "+++ b/smoke/tui-pty.yaml\n"
        "@@ -5,2 +5,1 @@\n"
        "-  - expect_silent: {seconds: 2}\n"
    )
    briefing = build_review_briefing(
        **_briefing_kwargs(
            diff_text=diff, additive_only_entrypoints=["smoke/tui-pty.yaml"],
        )
    )
    assert "SMOKE-SPEC ENTRY POINT WEAKENED" in briefing
    assert "request-changes is mandatory" in briefing


def test_briefing_no_additive_only_entrypoint_section_by_default() -> None:
    briefing = build_review_briefing(**_briefing_kwargs())
    assert "Smoke-spec entry point" not in briefing
    assert "SMOKE-SPEC ENTRY POINT WEAKENED" not in briefing


def test_dispatch_review_threads_assignment_type_for_test_author_exemption(
    two_machine_config: Config,
) -> None:
    """#1175: dispatch_review must pass the completed assignment's own type
    (not a hardcoded "work") into build_review_briefing, or a real
    type="test-author" completion would still get the blanket tamper rule
    even though the fix above exists."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig
    from dataclasses import replace as _replace

    cfg = _replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
        }),
    )
    board = Board()
    completed = replace(
        _completed_assignment(machine="laptop"),
        type="test-author",
        assignment_id="ta-1",
        branch="ms-37-test-author",
    )
    client = _FakeHTTPClient({"id": "review-id-1"})

    dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert len(client.calls) == 1
    _, payload = client.calls[0]
    assert "expected writes for type='test-author'" in payload["briefing"]
    assert "TAMPER DETECTED" not in payload["briefing"]


def test_dispatch_review_flags_sealed_acceptance_dir_when_driver_is_routed(
    two_machine_config: Config,
) -> None:
    """#1125 review finding 1: same as
    test_dispatch_review_flags_sealed_acceptance_dir_when_driver_configured,
    but the repo's driver is routed rather than flat — sealing must still
    trigger since `driver_for(repo_name)` (no path) can't select a route and
    would otherwise silently return None here."""
    from coord.config import AcceptanceConfig, AcceptanceDriverConfig
    from dataclasses import replace as _replace

    cfg = _replace(
        two_machine_config,
        acceptance=AcceptanceConfig(drivers={
            "api": AcceptanceDriverConfig(routes=[
                AcceptanceDriverConfig(match="**", kind="cli-pytest", run="pytest"),
            ]),
        }),
    )
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "review-id-1"})

    dispatch_review(
        completed, board, cfg,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 42, "url": "https://github.com/acme/api/pull/42", "existed": True,
        },
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert len(client.calls) == 1
    _, payload = client.calls[0]
    assert "Sealed paths (do not touch)" in payload["briefing"]
    assert "tests/acceptance/" in payload["briefing"]


def test_dispatch_review_captures_branch_sha(
    two_machine_config: Config,
) -> None:
    """#821: dispatch_review must set review_head_sha on the returned Assignment.

    When the branch SHA can be fetched, the review Assignment carries it so
    has_approved_review can later reject the approval if new commits are pushed
    onto the branch after the review ran (stale-SHA check).
    """
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "sha-review-1"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 7, "url": "https://github.com/acme/api/pull/7", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "deadbeef1234",  # injected for test
        diff_fetcher=lambda repo, num, **kw: None,  # #1484: no live `gh pr diff`
    )

    assert result is not None
    assert result.review_head_sha == "deadbeef1234", (
        "review_head_sha must be captured from branch tip at dispatch time"
    )


def test_dispatch_review_threads_branch_sha_into_claude_md_instruction(
    two_machine_config: Config,
) -> None:
    """#2818: dispatch_review's own captured review_head_sha must reach the
    dispatched briefing's CLAUDE.md section, not just the returned
    Assignment — this is the end-to-end path that kills the unclamped
    second copy of CLAUDE.md sitting in the immutable prefix.
    """
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "sha-review-2"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 9, "url": "https://github.com/acme/api/pull/9", "existed": True,
        },
        claude_md_reader=lambda p: "# CLAUDE.md\nDo not use raw SQL.",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "deadbeef1234",
        diff_fetcher=lambda repo, num, **kw: None,
    )

    assert result is not None
    assert len(client.calls) == 1
    _, payload = client.calls[0]
    assert "git show deadbeef1234:CLAUDE.md" in payload["briefing"]
    assert "Do not use raw SQL." not in payload["briefing"]


def test_dispatch_review_tolerates_sha_fetch_failure(
    two_machine_config: Config,
) -> None:
    """#821: dispatch_review must not fail when the SHA fetcher raises."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "sha-fail-1"})

    def _failing_sha(repo, branch):
        raise RuntimeError("GitHub unavailable")

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 8, "url": "https://github.com/acme/api/pull/8", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=_failing_sha,
    )

    # Dispatch must succeed; review_head_sha is None (unavailable is not blocking).
    assert result is not None
    assert result.review_head_sha is None


def test_dispatch_review_captures_patch_id(
    two_machine_config: Config,
) -> None:
    """#1475: dispatch_review must set review_patch_id on the returned
    Assignment, alongside review_head_sha, so has_approved_review can later
    carry the approval across a content-identical rebase."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "patchid-review-1"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 9, "url": "https://github.com/acme/api/pull/9", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "deadbeef1234",
        patch_id_computer=lambda diff_text: "patchid-xyz",  # injected for test
    )

    assert result is not None
    assert result.review_patch_id == "patchid-xyz"


def test_dispatch_review_captures_patch_id_without_pr(
    two_machine_config: Config,
) -> None:
    """#2364: a review can legitimately run before a PR exists yet (the
    drive-queue path opens PRs lazily) — `review_patch_id` must still get
    populated in that case, via a direct branch-vs-base compare diff rather
    than `gh pr diff` (which needs a PR number). Without this,
    `review-reaffirm` permanently refuses every such approval with "missing
    patch-id data" no matter how trivial a later delta is."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "patchid-no-pr-1"})
    compare_calls: list[tuple[str, str, str]] = []

    def _compare_diff(repo_github: str, base: str, head: str) -> str | None:
        compare_calls.append((repo_github, base, head))
        return "diff --git a/f.py b/f.py\n+x\n"

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: None,  # no PR open yet
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "deadbeef1234",
        patch_id_computer=lambda diff_text: "patchid-no-pr",
        compare_diff_fetcher=_compare_diff,
    )

    assert result is not None
    assert result.pr_url is None
    assert result.review_patch_id == "patchid-no-pr"
    # The compare diff must be fetched against the branch's own base/head —
    # the same shape `github_ops.get_branch_patch_id` uses at merge time —
    # not `gh pr diff` (which has no PR number to call with). The "head" is
    # the already-resolved live sha (`review_head_sha`, from
    # `branch_sha_fetcher`), not the bare branch ref name — so this diff
    # and the sha this review is recorded against can't name two different
    # commits.
    assert compare_calls and compare_calls[0][2] == "deadbeef1234"
    assert result.review_head_sha == "deadbeef1234"


def test_dispatch_review_without_pr_diffs_resolved_sha_not_branch_ref(
    two_machine_config: Config,
) -> None:
    """The pre-PR compare-diff branch (#2364) must diff against the
    already-resolved `review_head_sha`, not the bare branch ref name, so a
    push landing between the sha resolution and the diff fetch can't make
    the briefed diff disagree with the sha this review is recorded
    against. A `compare_diff_fetcher` that returns different content for
    the ref name than for the resolved sha stands in for that race."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "no-pr-livehead-1"})

    def _compare_diff(repo_github: str, base: str, head: str) -> str | None:
        if head == "live-head-sha":
            return "diff --git a/f.py b/f.py\n+resolved-sha-content\n"
        # The bare ref name must never be queried once a live sha resolves.
        return "diff --git a/f.py b/f.py\n+STALE-REF-NAME-CONTENT\n"

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: None,  # no PR open yet
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "live-head-sha",
        compare_diff_fetcher=_compare_diff,
    )

    assert result is not None
    assert result.review_head_sha == "live-head-sha"
    _, payload = client.calls[0]
    assert "resolved-sha-content" in payload["briefing"]
    assert "STALE-REF-NAME-CONTENT" not in payload["briefing"]


# ── Stacked-row review diff base (#4489/#4490) ──────────────────────────────


def test_dispatch_review_narrows_diff_for_a_stacked_row(
    two_machine_config: Config,
) -> None:
    """A stacked row's review diff (and the briefing's diff instructions)
    come from the recorded parent head, not the repo base branch — the
    reviewer sees only this row's own commits. `full_diff_text`/
    `review_patch_id` still come from the PR diff against the real base
    (untouched), so the merge-time patch-id check never breaks."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    completed.stacked_on = "api#1645@parentsha123"
    client = _FakeHTTPClient({"id": "stacked-review-1"})

    def _compare_diff(repo_github: str, base: str, head: str) -> str | None:
        # #2364's cross-check also calls this fetcher, with `base_branch`
        # (not the stacked parent sha) — branch on `base` rather than
        # asserting, so that call runs for real instead of raising and
        # being swallowed by the cross-check's fail-open `except Exception`.
        if base == "parentsha123":
            return "diff --git a/child.py b/child.py\n+child-only-change\n"
        return (
            "diff --git a/parent.py b/parent.py\n+parent-change\n"
            "diff --git a/child.py b/child.py\n+child-only-change\n"
        )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 9, "url": "https://github.com/acme/api/pull/9", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "livehead123",
        diff_fetcher=lambda repo, num, **kw: (
            "diff --git a/parent.py b/parent.py\n+parent-change\n"
            "diff --git a/child.py b/child.py\n+child-only-change\n"
        ),
        compare_diff_fetcher=_compare_diff,
        patch_id_computer=lambda diff_text: "stacked-patchid",
    )

    assert result is not None
    # The merge-time patch-id invariant stays on the FULL diff (against the
    # real base), never the narrowed one.
    assert result.review_patch_id == "stacked-patchid"
    _, payload = client.calls[0]
    briefing = payload["briefing"]
    assert "child-only-change" in briefing
    assert "parent-change" not in briefing
    assert "stacked on api#1645" in briefing
    assert "its changes are reviewed there" in briefing


def test_dispatch_review_stacked_row_falls_back_when_narrowing_fails(
    two_machine_config: Config,
) -> None:
    """When the stacked compare fetch raises (or returns `None`), the
    briefing falls back to the unnarrowed diff — and must not claim that
    fallback diff is child-only. #4490 review: an unconfirmed narrowing
    success must not be asserted in the briefing anyway."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    completed.stacked_on = "api#1645@parentsha123"
    client = _FakeHTTPClient({"id": "stacked-fallback-review-1"})
    full_diff = (
        "diff --git a/parent.py b/parent.py\n+parent-change\n"
        "diff --git a/child.py b/child.py\n+child-only-change\n"
    )

    def _compare_diff(repo_github: str, base: str, head: str) -> str | None:
        if base == "parentsha123":
            # The narrowing fetch itself fails for the stacked row.
            raise RuntimeError("compare unavailable")
        return full_diff

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 9, "url": "https://github.com/acme/api/pull/9", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "livehead123",
        diff_fetcher=lambda repo, num, **kw: full_diff,
        compare_diff_fetcher=_compare_diff,
        patch_id_computer=lambda diff_text: "stacked-fallback-patchid",
    )

    assert result is not None
    _, payload = client.calls[0]
    briefing = payload["briefing"]
    # The diff handed to the reviewer still carries the parent's part...
    assert "parent-change" in briefing
    # ...so the briefing must not claim it was narrowed to only the
    # child's own commits.
    assert "only this issue's own commits" not in briefing
    assert "stacked on api#1645" in briefing


def test_dispatch_review_unstacked_row_diff_is_byte_identical_to_today(
    two_machine_config: Config,
) -> None:
    """Regression bar (#4490): a row with no `stacked_on` produces the
    exact same briefed diff as before this feature existed — no
    `stacked_on` means no narrowing and no stacked-parent note."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    assert getattr(completed, "stacked_on", None) is None
    client = _FakeHTTPClient({"id": "unstacked-review-1"})
    full_diff = "diff --git a/f.py b/f.py\n+only-change\n"

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 9, "url": "https://github.com/acme/api/pull/9", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "livehead123",
        diff_fetcher=lambda repo, num, **kw: full_diff,
        compare_diff_fetcher=lambda repo, base, head: full_diff,
        patch_id_computer=lambda diff_text: "unstacked-patchid",
    )

    assert result is not None
    _, payload = client.calls[0]
    briefing = payload["briefing"]
    assert "only-change" in briefing
    assert "stacked on" not in briefing


def test_dispatch_review_tolerates_patch_id_fetch_failure(
    two_machine_config: Config,
) -> None:
    """#1475: dispatch_review must not fail when the patch-id computer raises."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "patchid-fail-1"})

    def _failing_patch_id(diff_text):
        raise RuntimeError("git patch-id unavailable")

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 10, "url": "https://github.com/acme/api/pull/10", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        patch_id_computer=_failing_patch_id,
    )

    # Dispatch must succeed; review_patch_id is None (unavailable is not blocking).
    assert result is not None
    assert result.review_patch_id is None


def test_dispatch_review_patch_id_hashes_untruncated_diff(
    two_machine_config: Config,
) -> None:
    """#1475 blocking finding: review_patch_id must be computed from the full,
    untruncated diff — not the display-truncated text with a trailing
    "[diff truncated...]" note — so it matches the merge-time
    ``branch_patch_id`` (computed from an uncapped compare-API diff) for any
    PR whose diff exceeds the 60000-char display cap. The briefing shown to
    the reviewer must still get the truncated copy."""
    # A diff comfortably over the 60000-char display truncation threshold.
    big_diff = "diff --git a/f.py b/f.py\n" + ("+x\n" * 30000)
    assert len(big_diff) > 60000

    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "patchid-full-1"})
    captured: dict[str, str | None] = {}

    def _capture_patch_id(diff_text: str | None) -> str | None:
        captured["diff_text"] = diff_text
        return "patchid-full"

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 11, "url": "https://github.com/acme/api/pull/11", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "deadbeef1234",
        patch_id_computer=_capture_patch_id,
        # #1484: inject the diff directly rather than monkeypatching the
        # `_gh` subprocess boundary — closes the live `gh pr diff` seam this
        # test used to reach through `github_ops.pr_diff`.
        diff_fetcher=lambda repo, num, **kw: big_diff,
    )

    assert result is not None
    assert result.review_patch_id == "patchid-full"
    # The hash input must be the *full* diff, byte-for-byte — no truncation.
    assert captured["diff_text"] == big_diff
    assert "[diff truncated" not in captured["diff_text"]

    # But the briefing embedded in the dispatched payload must be the
    # display-truncated copy, so a huge diff still can't blow the briefing.
    assert client.calls, "expected a dispatch POST"
    _, payload = client.calls[0]
    # #2819 follow-up: f.py is the *only* file and it alone exceeds the cap,
    # so the char-slice fallback fires and the note now also flags f.py
    # itself as cut off mid-diff (not just "truncated at N chars") — the
    # exact fix this test's own issue asked for.
    assert "[diff truncated at 60000 chars" in payload["briefing"]
    assert "cut off mid-diff (f.py)" in payload["briefing"]
    assert len(payload["briefing"]) < len(big_diff)


def test_dispatch_review_replaces_stale_diff_that_names_an_untouched_file(
    two_machine_config: Config,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3196 regression: a reviewer was briefed with a diff that showed
    CLAUDE.md as changed when the PR (one commit ahead of main) never
    touched it — content from an earlier, already-merged commit (the repo's
    seed commit) leaking in because `gh pr diff` disagreed with the
    branch's real merge-base diff. Reproduces that shape: `diff_fetcher`
    (standing in for a stale `pr_diff`/`gh pr diff` result) returns a diff
    naming a file the branch never touched, while a fresh compare of the
    branch's own current refs (`compare_diff_fetcher`) reports only the
    file the branch actually changed. Asserts the briefed diff is replaced
    wholesale by the compare-derived diff, so the reviewer only ever sees
    the branch's own files."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "stale-diff-review-1"})

    # What `pr_diff`/`gh pr diff` returned: a spurious CLAUDE.md addition —
    # content from the repo's seed commit, not this branch — alongside the
    # branch's real change.
    stale_diff = (
        "diff --git a/CLAUDE.md b/CLAUDE.md\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/CLAUDE.md\n"
        "@@ -0,0 +1 @@\n"
        "+# Project rules\n"
        "diff --git a/converter.py b/converter.py\n"
        "--- a/converter.py\n"
        "+++ b/converter.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def convert():\n"
        "+    return None\n"
    )
    # What the branch's own commit(s) actually touched, per a fresh compare
    # of its current refs.
    fresh_diff = (
        "diff --git a/converter.py b/converter.py\n"
        "--- a/converter.py\n"
        "+++ b/converter.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def convert():\n"
        "+    return None\n"
    )

    compare_calls: list[tuple] = []

    def _compare_diff(repo_github: str, base: str, head: str) -> str:
        compare_calls.append((repo_github, base, head))
        return fresh_diff

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 31, "url": "https://github.com/acme/api/pull/31", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: stale_diff,
        compare_diff_fetcher=_compare_diff,
    )

    assert result is not None
    assert client.calls, "expected a dispatch POST"
    _, payload = client.calls[0]
    briefing = payload["briefing"]

    # The reviewer must never see a diff hunk for CLAUDE.md — the file the
    # PR never touched — only one for the branch's own file. (CLAUDE.md
    # still appears elsewhere in the briefing's boilerplate coordinator-doc
    # reminder — that's unrelated to the embedded diff and expected.)
    assert "diff --git a/CLAUDE.md" not in briefing
    assert "diff --git a/converter.py" in briefing
    assert briefing.count("diff --git") == 1

    # The cross-check (and its replacement diff, the same fetch) ran against
    # the branch's own current refs (base branch, `completed.branch`), not
    # some cached/stale base.
    assert compare_calls
    for _repo, base, head in compare_calls:
        assert base == two_machine_config.repo("api").default_branch
        assert head == completed.branch

    # The mismatch is logged so the coordinator's own log carries a record
    # of the stale-diff replacement.
    matching = [rec for rec in caplog.records if "stale/incorrect diff base" in rec.message]
    assert matching, caplog.text


def test_dispatch_review_refetches_diff_when_pr_head_lags_a_hand_push(
    two_machine_config: Config,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#4106 regression: a drive resumed on an existing PR after an operator
    hand-pushed commits the board never recorded a work row for. The work
    row's branch is still at `X`; the branch (and PR) now actually sits at
    `Y`. `gh pr diff` (`diff_fetcher`) still reflects the PR object's
    last-computed diff, pinned to `X` — and crucially, `X` and `Y` touch the
    SAME file, so a file-list-only cross-check would see no mismatch and
    keep the stale text. A hand push also moves the PR object's own
    recorded head-commit field in lockstep with the branch tip, so a SHA
    comparison can't observe the staleness either — only the diff's own
    CONTENT can. `compare_diff_fetcher` (standing in for a fresh, direct
    compare of the branch's live refs) returns `Y`'s content, which
    disagrees with `diff_fetcher`'s `X`-pinned text even though both name
    the same file; the mismatch must discard `pr_diff` and use the live
    compare diff instead, and the dispatched review's own `review_head_sha`
    (already sourced from the branch's live head via `branch_sha_fetcher`,
    not from the PR object) must be `Y`, never `X`."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "hand-push-review-1"})

    stale_diff_at_x = (
        "diff --git a/converter.py b/converter.py\n"
        "--- a/converter.py\n"
        "+++ b/converter.py\n"
        "@@ -1,2 +1,2 @@\n"
        "+def convert_old():\n"
        "+    return call_old_api()\n"
    )
    live_diff_at_y = (
        "diff --git a/converter.py b/converter.py\n"
        "--- a/converter.py\n"
        "+++ b/converter.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def convert_new():\n"
        "+    return call_new_api()\n"
    )

    compare_calls: list[tuple] = []

    def _compare_diff(repo_github: str, base: str, head: str) -> str:
        compare_calls.append((repo_github, base, head))
        # Same file name (converter.py) as the stale diff at X — a
        # file-list-only cross-check alone would see no mismatch here.
        return live_diff_at_y

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 44, "url": "https://github.com/acme/api/pull/44", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        branch_sha_fetcher=lambda repo, branch: "sha-y-live-head",
        diff_fetcher=lambda repo, num, **kw: stale_diff_at_x,
        compare_diff_fetcher=_compare_diff,
    )

    assert result is not None
    assert client.calls, "expected a dispatch POST"
    _, payload = client.calls[0]
    briefing = payload["briefing"]

    # The reviewer is briefed on the live head's content, never the stale
    # PR-object diff.
    assert "convert_new" in briefing
    assert "convert_old" not in briefing

    # The approval binding (review_head_sha, used for the patch-id check at
    # merge time) is the reviewed commit — the live head, Y — never the
    # PR object's stale recorded head, X.
    assert result.review_head_sha == "sha-y-live-head"

    # The replacement compare ran against the branch's own current refs.
    assert compare_calls
    for _repo, base, head in compare_calls:
        assert base == two_machine_config.repo("api").default_branch
        assert head == completed.branch

    matching = [
        rec for rec in caplog.records
        if "content disagrees with a fresh compare" in rec.message
    ]
    assert matching, caplog.text


def test_dispatch_review_keeps_diff_when_compare_agrees(
    two_machine_config: Config,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3196/#4106: the cross-check must leave `full_diff_text` untouched
    (no replacement, no warning) when a fresh compare of the branch's
    current refs agrees with `pr_diff` both in file set AND in content —
    the common case, where `pr_diff` was correct all along."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "agreeing-diff-review-1"})
    diff = (
        "diff --git a/converter.py b/converter.py\n"
        "--- a/converter.py\n"
        "+++ b/converter.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def convert():\n"
        "+    return None\n"
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 32, "url": "https://github.com/acme/api/pull/32", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
        # Identical content — the live compare agrees exactly.
        compare_diff_fetcher=lambda repo, base, head: diff,
    )

    assert result is not None
    _, payload = client.calls[0]
    assert "converter.py" in payload["briefing"]
    matching = [
        rec for rec in caplog.records
        if "stale/incorrect diff base" in rec.message or "content disagrees" in rec.message
    ]
    assert not matching, caplog.text


def test_dispatch_review_pure_rename_does_not_trigger_false_stale_diff_replacement(
    two_machine_config: Config,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3196 review follow-up: a pure rename (`git mv old new`, no content
    change) makes `diff_file_paths` report BOTH `old.py` and `new.py` as
    "touched" — the `diff --git a/old b/new` header line alone carries no
    signal they're the same content moving. This must NOT be treated as an
    unexpected file and must NOT trigger a diff replacement — unlike the
    genuinely-stale case in
    `test_dispatch_review_replaces_stale_diff_that_names_an_untouched_file`.
    The fresh compare here reports the identical rename (the live branch
    really did just rename the file, with no further change), exercising
    the common case where a pure rename's old-side path is already present
    in `known_files_set` and the `renamed_old_paths` exclusion is a no-op —
    it only matters as defense-in-depth should the compare's own diff ever
    omit the old-side header a genuine rename carries."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "pure-rename-review-1"})

    # A pure rename `foo.py` -> `bar.py` with no content change, exactly as
    # `git mv foo.py bar.py` produces: no `---`/`+++` lines at all.
    rename_diff = (
        "diff --git a/foo.py b/bar.py\n"
        "similarity index 100%\n"
        "rename from foo.py\n"
        "rename to bar.py\n"
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 33, "url": "https://github.com/acme/api/pull/33", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: rename_diff,
        # Identical content — the live compare agrees exactly.
        compare_diff_fetcher=lambda repo, base, head: rename_diff,
    )

    assert result is not None
    _, payload = client.calls[0]
    assert "diff --git a/foo.py b/bar.py" in payload["briefing"]
    # No false-positive "stale/incorrect diff base" log for a routine rename.
    matching = [rec for rec in caplog.records if "stale/incorrect diff base" in rec.message]
    assert not matching, caplog.text


def test_dispatch_review_cross_check_fails_open_when_compare_diff_unavailable(
    two_machine_config: Config,
) -> None:
    """#3196 review follow-up: when `compare_diff_fetcher` itself fails
    (raises, or the compare API is unreachable), the cross-check must fail
    open — dispatch proceeds with the original `full_diff_text` untouched
    rather than blocking review dispatch on an unrelated GitHub outage."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "compare-files-unavailable-1"})
    diff = (
        "diff --git a/converter.py b/converter.py\n"
        "--- a/converter.py\n"
        "+++ b/converter.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def convert():\n"
        "+    return None\n"
    )

    def _compare_diff_boom(*args, **kwargs):
        raise RuntimeError("gh api compare: rate limited")

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 34, "url": "https://github.com/acme/api/pull/34", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
        compare_diff_fetcher=_compare_diff_boom,
    )

    assert result is not None
    _, payload = client.calls[0]
    # The original diff is embedded verbatim — the cross-check never ran.
    assert "diff --git a/converter.py" in payload["briefing"]


def test_dispatch_review_logs_missing_test_coverage_but_still_dispatches(
    two_machine_config: Config, caplog: pytest.LogCaptureFixture,
) -> None:
    """#2192: the free pre-review nudge must fire (logged) for a diff that
    touches user-visible source with zero test files, AND dispatch must
    proceed exactly as it would otherwise — the flag never blocks. A false
    positive here must never cost a round trip, so nothing about the
    dispatch outcome may depend on it.

    Deliberately does NOT use ``caplog.at_level("INFO", ...)`` — that would
    force-lower the logger's level for the duration of the test, which is
    exactly the kind of reconfiguration that doesn't reflect any real code
    path (#2192 review follow-up: the original version of this test passed
    for a `log.info` call that was a guaranteed no-op under this repo's real
    zero-config logging, because `caplog.at_level` masked it). The nudge is
    logged at `log.warning`, which pytest's caplog captures under its
    *default* level with no override needed — see
    ``test_missing_test_coverage_nudge_reaches_stderr_with_zero_logging_config``
    below for proof this also surfaces outside pytest entirely."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "notest-review-1"})
    diff = (
        "diff --git a/coord/dashboard/server.py b/coord/dashboard/server.py\n"
        "--- a/coord/dashboard/server.py\n"
        "+++ b/coord/dashboard/server.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def new_endpoint():\n"
        "+    return 'ok'\n"
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 21, "url": "https://github.com/acme/api/pull/21", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    # Dispatch proceeds exactly as normal: a review assignment is returned
    # and exactly one review POST goes out.
    assert result is not None
    assert len(client.calls) == 1

    # The nudge fired at WARNING — visible in the coordinator's own log, not
    # the reviewer's briefing (the reviewer's prompt is untouched by this
    # check).
    matching = [rec for rec in caplog.records if "missing test only" in rec.message]
    assert matching, caplog.text
    assert matching[0].levelname == "WARNING"
    _, payload = client.calls[0]
    assert "missing test only" not in payload["briefing"]


def test_dispatch_review_no_missing_test_log_when_test_file_included(
    two_machine_config: Config, caplog: pytest.LogCaptureFixture,
) -> None:
    """Same shape diff, but with a test file included — the nudge must stay
    silent, and dispatch must proceed identically either way."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "hastest-review-1"})
    diff = (
        "diff --git a/coord/dashboard/server.py b/coord/dashboard/server.py\n"
        "--- a/coord/dashboard/server.py\n"
        "+++ b/coord/dashboard/server.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def new_endpoint():\n"
        "+    return 'ok'\n"
        "diff --git a/tests/test_server.py b/tests/test_server.py\n"
        "--- a/tests/test_server.py\n"
        "+++ b/tests/test_server.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+def test_new_endpoint():\n"
        "+    assert True\n"
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {
            "number": 22, "url": "https://github.com/acme/api/pull/22", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        diff_fetcher=lambda repo, num, **kw: diff,
    )

    assert result is not None
    assert len(client.calls) == 1
    assert not any("missing test only" in rec.message for rec in caplog.records)


def test_missing_test_coverage_nudge_reaches_stderr_with_zero_logging_config() -> None:
    """#2192 review follow-up: proves the nudge is observable OUTSIDE pytest
    entirely, not just via `caplog` (which attaches its own handler and can
    mask a level choice that's actually a no-op in production — this repo
    has zero `logging.basicConfig`/`setLevel`/`addHandler`/`dictConfig`
    calls anywhere outside tests, so the root logger sits at Python's
    default WARNING floor with no handler attached; see
    coord/interactive.py:888-898's #865 note on the identical trap).

    Spawns a bare subprocess — no test harness, no fixtures, exactly the
    coordinator's real startup state — and logs on the same logger name
    `dispatch_review` uses (`coord.review`, i.e. `logging.getLogger(__name__)`
    in that module). `log.warning` must land on stderr via Python's
    handler-of-last-resort; `log.info` must produce nothing, confirming the
    level choice — not just the message text — is what makes this visible.
    """
    script = textwrap.dedent(
        """
        import logging
        log = logging.getLogger("coord.review")
        log.info("nudge-as-info-should-not-appear")
        log.warning("nudge-as-warning-should-appear")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=10,
    )
    assert "nudge-as-warning-should-appear" in result.stderr
    assert "nudge-as-info-should-not-appear" not in result.stderr


def test_dispatch_review_handles_http_failure_gracefully(
    two_machine_config: Config,
) -> None:
    import httpx

    class _FailingClient:
        def post(self, url, *, json, timeout):
            raise httpx.ConnectError("agent unreachable")

    board = Board()
    result = dispatch_review(
        _completed_assignment(), board, two_machine_config,
        http_client=_FailingClient(),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    assert board.active == []


def test_dispatch_review_falls_back_when_no_pr_can_be_opened(
    two_machine_config: Config,
) -> None:
    board = Board()
    completed = _completed_assignment()
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "rev1"}),
        pr_lookup=lambda repo_github, **kw: None,  # PR open failed
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is not None
    # With no PR, the review_target is the branch name.
    assert result.review_target == "issue-1-fix"
    assert result.pr_url is None


def test_dispatch_review_records_to_dispatched_ledger(
    two_machine_config: Config, coord_db,
) -> None:
    from coord import state as state_mod

    board = Board()
    completed = _completed_assignment(machine="laptop")

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "review-ledger-1"}),
        pr_lookup=lambda repo_github, **kw: {
            "number": 99, "url": "https://github.com/acme/api/pull/99", "existed": True,
        },
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        # Branch check mocked: this test covers DB recording, not remote-branch detection.
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    records = state_mod.load_dispatched()
    assert len(records) == 1
    assert records[0]["assignment_id"] == "review-ledger-1"
    assert records[0]["repo_github"] == "acme/api"
    assert records[0]["machine_name"] == "server"


# ── #3113: atomic review-dispatch claim ──────────────────────────────────────


def test_dispatch_review_second_racing_call_loses_the_claim(
    two_machine_config: Config, coord_db,
) -> None:
    """Simulates two coordinator passes racing `dispatch_review` for the SAME
    completed assignment, each holding its OWN board snapshot that has not
    yet observed the other's dispatch — the vimcode#804 incident: two reviews
    dispatched 3 seconds apart, both to the same machine, for $4.41 combined.

    Before #3113, `has_active_followup` read the in-memory `board` argument
    only, so two calls each passed an empty `Board()` (a stale snapshot
    unaware of the other) would BOTH see "no review in flight" and BOTH
    dispatch — reproducing the incident. The atomic DB-level claim now makes
    the second call lose deterministically even though its own board
    snapshot still looks empty.
    """
    completed = _completed_assignment(machine="laptop")

    def _pr_lookup(repo_github, **kw):
        return {"number": 1, "url": "https://github.com/acme/api/pull/1", "existed": True}

    first = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "review-race-1"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )
    assert first is not None

    # A second, independent call for the SAME completed assignment, racing
    # the first with its own fresh (stale) board snapshot.
    second = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "review-race-2"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )
    assert second is None
    assert "atomic dispatch-claim race" in (completed.review_dispatch_reason or "")


def test_dispatch_review_releases_claim_when_all_candidates_rejected(
    two_machine_config: Config, coord_db,
) -> None:
    """A denial AFTER the claim is taken (here: every reviewer candidate 400s)
    must release it — otherwise a transient/config-drift failure would
    permanently strand this work assignment's review dispatch behind a claim
    nothing else will ever clear."""
    completed = _completed_assignment(machine="laptop")

    def _pr_lookup(repo_github, **kw):
        return {"number": 1, "url": "https://github.com/acme/api/pull/1", "existed": True}

    denied = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_AllRejectingClient(),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        health_checker=lambda host: None,
    )
    assert denied is None
    assert completed.review_state == "no_eligible_reviewer"

    # Retried (e.g. after an operator fixes the agent's repos list) with a
    # fresh board snapshot — must succeed, proving the claim was released.
    retried = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "review-retry-1"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )
    assert retried is not None


def test_dispatch_review_releases_claim_on_early_deny_path(
    two_machine_config: Config, coord_db,
) -> None:
    """A denial from an early guard (here: the #1534 zero-commit gate) must
    also release the claim — every `_deny(...)` path after the claim is taken
    releases it, not just the candidate-exhaustion tail."""
    completed = _completed_assignment(machine="laptop")

    def _pr_lookup(repo_github, **kw):
        return {"number": 1, "url": "https://github.com/acme/api/pull/1", "existed": True}

    denied = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "unused"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        commits_ahead_checker=lambda repo_github, base, branch: 0,
    )
    assert denied is None
    assert completed.review_state == "zero_commits"

    retried = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "review-retry-2"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        commits_ahead_checker=lambda repo_github, base, branch: 1,
    )
    assert retried is not None


def test_dispatch_review_releases_claim_on_unhandled_exception(
    two_machine_config: Config, coord_db,
) -> None:
    """#3113: an unhandled exception raised between the claim and a successful
    dispatch (here: `pr_lookup` blowing up) must still release the claim —
    every OTHER "no review dispatched" path releases it via `_deny(...)` or
    the candidate-exhaustion tail, but a raised exception used to propagate
    straight past all of them, permanently stranding this work assignment's
    review dispatch behind a claim nothing would ever clear (no review row
    is ever created for a raised exception, so the terminal-status release
    hook in `coord.issue_store._update_local_state` never fires either).
    """
    from coord import state

    completed = _completed_assignment(machine="laptop")

    def _boom(repo_github, **kw):
        raise RuntimeError("gh pr lookup blew up")

    with pytest.raises(RuntimeError, match="gh pr lookup blew up"):
        dispatch_review(
            completed, Board(), two_machine_config,
            http_client=_FakeHTTPClient({"id": "unused"}),
            pr_lookup=_boom,
            claude_md_reader=lambda p: "",
            issue_body_fetcher=lambda repo, num: "",
            remote_branch_checker=lambda repo, branch: True,
        )

    # The claim must be gone — a fresh claim attempt for the same completed
    # assignment must succeed, proving the exception path released it.
    assert state.claim_review_dispatch(completed.assignment_id) is True

    # And a real retry (fresh board snapshot, no more exception) must succeed.
    state.release_review_dispatch_claim(completed.assignment_id)

    def _pr_lookup(repo_github, **kw):
        return {"number": 1, "url": "https://github.com/acme/api/pull/1", "existed": True}

    retried = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "review-retry-3"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )
    assert retried is not None


# ── #3670: one review per leg — no re-review of an already-verdicted leg ────


def test_dispatch_review_skipped_when_completed_assignment_already_has_verdict(
    two_machine_config: Config,
) -> None:
    """A work row whose in-memory `review_verdict` is already set (the
    board already observed a prior review's terminal write) must never be
    reviewed again — the fast in-memory guard."""
    completed = replace(_completed_assignment(), review_verdict="approve")
    board = Board()
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "unused"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    assert "already has a recorded review verdict" in (
        completed.review_dispatch_reason or ""
    )
    assert "#3670" in (completed.review_dispatch_reason or "")
    assert board.active == []


def test_dispatch_review_skipped_when_db_has_recorded_verdict_despite_stale_board(
    two_machine_config: Config, coord_db,
) -> None:
    """coord#3663/#3670 repro: a first review already approved this leg and
    `propagate_review_verdict` durably stamped the verdict onto the DB row
    (`record_work_review_verdict`), but the `completed` Assignment object
    handed to THIS call came from a board snapshot that never observed that
    write (`review_verdict` still `None` in-memory). The DB-level check must
    still catch it — this is exactly the #1565 "review_state regressed to
    pending" / stale-snapshot shape that let a second, contradicting review
    through in the real incident."""
    from coord import state

    completed = _completed_assignment(machine="laptop")
    assert completed.review_verdict is None  # the caller's own stale view

    # The row must exist in the DB for the single-row UPDATE to land —
    # mirrors the real sequence: the work assignment is on the board (and
    # therefore in the DB) well before any review of it completes.
    state.save_board(Board(completed=[completed]))
    state.record_work_review_verdict(completed.assignment_id, "approve")

    result = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "unused"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    assert "#3670" in (completed.review_dispatch_reason or "")


def test_dispatch_review_two_sequential_dispatchers_both_denied_for_already_reviewed_leg(
    two_machine_config: Config, coord_db,
) -> None:
    """#3670 review: NOT a race test — both calls below run sequentially,
    single-threaded, against a verdict that already exists before either
    runs, so both necessarily take the identical `has_recorded_review_verdict`
    branch. What it DOES cover: two independent dispatchers (e.g. `coord
    notify`'s driver and the drive-queue tick) that each, independently,
    read "no review in flight" and call `dispatch_review` for a leg a
    review has ALREADY approved must both lose — not just one of them
    winning a claim the other loses, but BOTH denied outright, because
    there is nothing left to dispatch a review for. Before #3670 the claim
    table alone could not express this: once the first review's terminal
    write released its claim, a later unrelated call could win a fresh
    claim and dispatch a genuinely second, contradicting review.

    The genuine RACE acceptance item — two dispatchers racing
    `claim_review_dispatch` for the SAME leg with NO verdict recorded yet,
    where exactly one must win the atomic claim — is covered by the
    pre-existing #3113 test(s) against `claim_review_dispatch` directly in
    `tests/test_state.py` (the claim table's own atomicity, which this
    module's dispatch guard sits on top of); this test's job is the
    DIFFERENT, #3670-specific shape: a verdict that already landed before
    either call started."""
    from coord import state

    completed_for_dispatcher_1 = _completed_assignment(machine="laptop")
    completed_for_dispatcher_2 = replace(_completed_assignment(machine="laptop"))

    # The first review already ran and approved — durably recorded, exactly
    # as `propagate_review_verdict` does the instant a review completes.
    state.save_board(Board(completed=[completed_for_dispatcher_1]))
    state.record_work_review_verdict(
        completed_for_dispatcher_1.assignment_id, "approve"
    )

    def _pr_lookup(repo_github, **kw):
        return {"number": 1, "url": "https://github.com/acme/api/pull/1", "existed": True}

    first = dispatch_review(
        completed_for_dispatcher_1, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "race-1"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )
    second = dispatch_review(
        completed_for_dispatcher_2, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "race-2"}),
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )
    assert first is None
    assert second is None
    assert "#3670" in (completed_for_dispatcher_1.review_dispatch_reason or "")
    assert "#3670" in (completed_for_dispatcher_2.review_dispatch_reason or "")


# ── #4344: a genuine content change voids #3670's "no second review" ───────


def test_dispatch_review_allows_fresh_dispatch_after_approve_voided_by_content_change(
    two_machine_config: Config,
) -> None:
    """#4344: a conflict-fix (or any other push) that changes the branch's
    REAL content after an approve must not be permanently blocked by
    #3670's "one review per leg" guard. The same `head_already_approved`
    question the merge gate and the #4002 per-item gate already answer
    from confirms the recorded approval no longer covers the live head —
    so this call must dispatch a fresh review of it, not refuse."""
    completed = replace(_completed_assignment(), review_verdict="approve")
    prior_approval = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[review] t", assignment_id="rev-approved", type="review",
        status="done", review_of_assignment_id=completed.assignment_id,
        review_verdict="approve", review_head_sha="oldsha1234",
        dispatched_at=5.0,
    )
    board = Board(completed=[prior_approval])

    client = _FakeHTTPClient({"id": "fresh-after-conflict-fix"})
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        branch_sha_fetcher=lambda repo, branch: "newcontentsha",  # the conflict-fix's real commit
    )

    assert result is not None, completed.review_dispatch_reason
    assert client.calls != []


def test_dispatch_review_still_refused_when_approve_still_covers_current_head(
    two_machine_config: Config,
) -> None:
    """#4344 does not weaken #3670 for the literal duplicate case: when the
    branch's live head is still the EXACT commit the recorded approve
    covers, a second dispatch must still refuse."""
    completed = replace(_completed_assignment(), review_verdict="approve")
    prior_approval = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[review] t", assignment_id="rev-approved", type="review",
        status="done", review_of_assignment_id=completed.assignment_id,
        review_verdict="approve", review_head_sha="samesha1234",
        dispatched_at=5.0,
    )
    board = Board(completed=[prior_approval])

    client = _FakeHTTPClient({"id": "should-not-be-used"})
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        branch_sha_fetcher=lambda repo, branch: "samesha1234",  # unchanged
    )

    assert result is None
    assert "#3670" in (completed.review_dispatch_reason or "")
    assert client.calls == []


def test_dispatch_review_still_refused_when_current_head_unconfirmed(
    two_machine_config: Config,
) -> None:
    """#4344's void check must fail CLOSED, not open, when the live head
    can't be confirmed at all (a transient SHA-fetch failure) — an
    unconfirmed head is never grounds to let a second review through."""
    completed = replace(_completed_assignment(), review_verdict="approve")
    board = Board()

    client = _FakeHTTPClient({"id": "should-not-be-used"})
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        branch_sha_fetcher=lambda repo, branch: None,  # gh probe failed
    )

    assert result is None
    assert "#3670" in (completed.review_dispatch_reason or "")
    assert client.calls == []


def test_dispatch_review_request_changes_verdict_has_no_void_path(
    two_machine_config: Config,
) -> None:
    """#4344's void check only ever applies to an `approve` verdict — a
    `request-changes` verdict still refuses unconditionally, regardless of
    what the live head reports. #3670's normal remedy for request-changes
    is a NEW fix leg getting its own review, never a second review of this
    same one."""
    completed = replace(_completed_assignment(), review_verdict="request-changes")
    board = Board()

    client = _FakeHTTPClient({"id": "should-not-be-used"})
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        branch_sha_fetcher=lambda repo, branch: "anynewsha",
    )

    assert result is None
    assert "#3670" in (completed.review_dispatch_reason or "")
    assert client.calls == []


# ── #4153: surface-only ratchet-lowering delta → auto-reaffirm ─────────────


def test_line_is_numeric_lowering_only_accepts_a_lowered_literal() -> None:
    from coord.review import _line_is_numeric_lowering_only

    assert _line_is_numeric_lowering_only(
        'const RATCHET: usize = 500;', 'const RATCHET: usize = 450;',
    )
    assert _line_is_numeric_lowering_only('"count": 100,', '"count": 100,')  # identical


def test_line_is_numeric_lowering_only_rejects_a_raised_literal() -> None:
    from coord.review import _line_is_numeric_lowering_only

    assert not _line_is_numeric_lowering_only(
        'const RATCHET: usize = 500;', 'const RATCHET: usize = 600;',
    )


def test_line_is_numeric_lowering_only_rejects_non_numeric_content_change() -> None:
    from coord.review import _line_is_numeric_lowering_only

    # The number dropped, but the identifier changed too — not a pure
    # numeric-literal edit.
    assert not _line_is_numeric_lowering_only(
        'const RATCHET: usize = 500;', 'const BUDGET: usize = 450;',
    )


def test_line_is_numeric_lowering_only_rejects_no_numbers_at_all() -> None:
    from coord.review import _line_is_numeric_lowering_only

    assert not _line_is_numeric_lowering_only('foo', 'bar')


def test_line_is_numeric_lowering_only_rejects_digit_run_inside_identifier() -> None:
    """A digit run embedded in a renamed quoted symbol — e.g. a
    `KNOWN_LEGACY_PRIMITIVE_BACKEND_METHODS`-style entry — is a reviewable
    content change, not a ratchet value tracking a regen, even though the
    embedded digits happen to go down."""
    from coord.review import _line_is_numeric_lowering_only

    assert not _line_is_numeric_lowering_only(
        '    "table_row_2",', '    "table_row_1",',
    )
    assert not _line_is_numeric_lowering_only(
        '    "draw_box_9" => Backend::V2,', '    "draw_box_8" => Backend::V2,',
    )


def test_line_is_numeric_lowering_only_rejects_multi_dot_version_string() -> None:
    """A dotted version string isn't a single numeric literal — splitting on
    one dot only (`1.2` then a bare `3`) used to let a version downgrade
    through; the delimiter-aware token must see no match at all here."""
    from coord.review import _line_is_numeric_lowering_only

    assert not _line_is_numeric_lowering_only('ver = "1.2.3"', 'ver = "1.2.2"')


def test_line_is_numeric_lowering_only_rejects_sign_flip_that_raises_magnitude() -> None:
    """`-10` -> `-5` is a RAISE (closer to zero, i.e. larger), not a
    lowering — the token must carry its sign into the float comparison
    rather than comparing `10` and `5` as unsigned magnitudes."""
    from coord.review import _line_is_numeric_lowering_only

    assert not _line_is_numeric_lowering_only('x = -10', 'x = -5')


def test_line_is_numeric_lowering_only_accepts_a_genuine_negative_lowering() -> None:
    """The sign-aware token still accepts an actual lowering of a negative
    value (`-5` -> `-10` is lower, not higher)."""
    from coord.review import _line_is_numeric_lowering_only

    assert _line_is_numeric_lowering_only('x = -5', 'x = -10')


def test_file_is_surface_numeric_lowering_only_accepts_single_line_lowering() -> None:
    from coord.review import _file_is_surface_numeric_lowering_only

    assert _file_is_surface_numeric_lowering_only(
        '{"count": 100}', '{"count": 90}',
    )


def test_file_is_surface_numeric_lowering_only_rejects_inserted_line() -> None:
    from coord.review import _file_is_surface_numeric_lowering_only

    assert not _file_is_surface_numeric_lowering_only(
        'a\nb', 'a\nb\nc',
    )


def test_file_is_surface_numeric_lowering_only_rejects_mismatched_replace_block() -> None:
    from coord.review import _file_is_surface_numeric_lowering_only

    # Two old lines replaced by one new line — not a 1:1 value swap, even
    # though the single remaining number is lower.
    assert not _file_is_surface_numeric_lowering_only(
        'count: 100\nextra: 1', 'count: 90',
    )


def test_review_delta_is_surface_only_ratchet_lowering_true_for_declared_lowering_path() -> None:
    from coord.review import _review_delta_is_surface_only_ratchet_lowering
    from coord.models import IntegrationSurface

    surfaces = [IntegrationSurface(paths=["ratchet.json"], regen="x", check="y")]

    def _compare_diff(repo: str, base: str, head: str) -> str:
        marker = "A" if head == "oldsha" else "B"
        return f"diff --git a/ratchet.json b/ratchet.json\n@@ -1 +1 @@\n-x\n+{marker}\n"

    def _file_fetcher(repo: str, path: str, sha: str) -> str:
        return {"oldsha": '{"count": 100}', "newsha": '{"count": 90}'}[sha]

    class _GhOps:
        get_compare_diff = staticmethod(_compare_diff)

    assert _review_delta_is_surface_only_ratchet_lowering(
        _GhOps(), "acme/api", surfaces, "main", "oldsha", "newsha",
        file_fetcher=_file_fetcher,
    )


def test_review_delta_is_surface_only_ratchet_lowering_false_for_undeclared_path() -> None:
    from coord.review import _review_delta_is_surface_only_ratchet_lowering
    from coord.models import IntegrationSurface

    surfaces = [IntegrationSurface(paths=["ratchet.json"], regen="x", check="y")]

    def _compare_diff(repo: str, base: str, head: str) -> str:
        marker = "A" if head == "oldsha" else "B"
        return f"diff --git a/src/other.py b/src/other.py\n@@ -1 +1 @@\n-x\n+{marker}\n"

    class _GhOps:
        get_compare_diff = staticmethod(_compare_diff)

    assert not _review_delta_is_surface_only_ratchet_lowering(
        _GhOps(), "acme/api", surfaces, "main", "oldsha", "newsha",
    )


def test_review_delta_is_surface_only_ratchet_lowering_false_when_no_surfaces_declared() -> None:
    from coord.review import _review_delta_is_surface_only_ratchet_lowering

    assert not _review_delta_is_surface_only_ratchet_lowering(
        None, "acme/api", [], "main", "oldsha", "newsha",
    )


# ── #1476: scoped re-review ──────────────────────────────────────────────────


def test_compute_resolution_delta_shows_only_the_changed_hunk() -> None:
    old = (
        "diff --git a/f.py b/f.py\n"
        "--- a/f.py\n+++ b/f.py\n"
        "@@ -1,3 +1,3 @@\n"
        "-old line\n+kept line\n context\n"
    )
    new = (
        "diff --git a/f.py b/f.py\n"
        "--- a/f.py\n+++ b/f.py\n"
        "@@ -1,3 +1,3 @@\n"
        "-old line\n+resolved line\n context\n"
    )
    delta = compute_resolution_delta(old, new)
    assert delta is not None
    assert "resolved line" in delta
    assert "kept line" in delta


def test_compute_resolution_delta_none_when_old_missing() -> None:
    assert compute_resolution_delta(None, "some diff") is None
    assert compute_resolution_delta("", "some diff") is None
    assert compute_resolution_delta("   ", "some diff") is None


def test_compute_resolution_delta_none_when_new_missing() -> None:
    assert compute_resolution_delta("some diff", None) is None
    assert compute_resolution_delta("some diff", "") is None


def test_compute_resolution_delta_none_when_identical() -> None:
    text = "identical diff text\nline two\n"
    assert compute_resolution_delta(text, text) is None


def test_scoped_briefing_contains_delta_and_established_context_framing() -> None:
    briefing = build_scoped_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Add feature",
        branch="issue-7-fix",
        resolution_delta="-old resolution\n+new resolution\n",
        default_branch="main",
    )
    assert "**already approved**" in briefing
    assert "do NOT need to re-review the whole PR" in briefing
    assert "-old resolution" in briefing
    assert "+new resolution" in briefing
    assert "REVIEW_VERDICT: approve" in briefing
    assert "END_REVIEW" in briefing
    assert "## Blocking findings" in briefing
    assert "## Non-blocking concerns" in briefing
    assert "## Nits" in briefing
    # #1457: same report-result-before-the-block contract as a full review.
    assert "coord report-result" in briefing
    assert "COORD_ASSIGNMENT_ID" in briefing
    assert "belt and braces" in briefing


def test_scoped_briefing_request_changes_states_real_premise_and_embeds_findings() -> None:
    """#3787 fix round: when the prior verdict was `request-changes`, the
    briefing must not claim the PR was already approved, and must hand the
    reviewer the actual prior findings to check the delta against."""
    briefing = build_scoped_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Add feature",
        branch="issue-7-fix",
        resolution_delta="-old resolution\n+new resolution\n",
        default_branch="main",
        prior_verdict="request-changes",
        prior_findings_body=(
            "## Blocking findings\n- the thing was broken\n"
            "## Non-blocking concerns\nNone.\n## Nits\nNone.\n"
        ),
    )
    assert "**already approved**" not in briefing
    assert "do NOT need to re-review the whole PR" in briefing
    assert "was **not** an approval" in briefing
    assert "the thing was broken" in briefing
    assert "-old resolution" in briefing
    assert "+new resolution" in briefing
    assert "check EACH blocking finding" in briefing
    assert "REVIEW_VERDICT: approve" in briefing
    assert "END_REVIEW" in briefing


def test_scoped_briefing_request_changes_without_findings_says_so_plainly() -> None:
    briefing = build_scoped_review_briefing(
        pr_number=42,
        pr_url=None,
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Add feature",
        branch="issue-7-fix",
        resolution_delta="-old\n+new\n",
        default_branch="main",
        prior_verdict="request-changes",
        prior_findings_body=None,
    )
    assert "(prior findings text unavailable)" in briefing


def test_scoped_briefing_fix_round_carries_forward_prior_partial() -> None:
    """#3966: a fix round's only blocking finding was a code bug, but the
    prior review ALSO recorded a separate `ISSUE_RESOLUTION: partial` that
    lives outside `## Blocking findings` — "check each blocking finding"
    alone never re-checks it, so the re-review briefing must surface it
    explicitly and tell the reviewer to re-check it against the delta."""
    from coord.models import IssueResolution

    briefing = build_scoped_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Add feature",
        branch="issue-7-fix",
        resolution_delta="-old resolution\n+new resolution\n",
        default_branch="main",
        prior_verdict="request-changes",
        prior_findings_body=(
            "## Blocking findings\n- the render-frame slot was non-nullable\n"
            "## Non-blocking concerns\nNone.\n## Nits\nNone.\n"
        ),
        prior_issue_resolution=IssueResolution(
            "partial", "28 of 29 additive primitives still Any/unknown"
        ),
    )
    assert "ISSUE_RESOLUTION: partial" in briefing
    assert "28 of 29 additive primitives still Any/unknown" in briefing
    assert "still outstanding" in briefing
    assert "re-check it against the delta" in briefing
    # The reviewer must be told to state their OWN line either way.
    assert "ALWAYS include your own `ISSUE_RESOLUTION:` line" in briefing
    assert "carrying the PRIOR review's own" in briefing


def test_scoped_briefing_resolved_prior_adds_nothing_new() -> None:
    """Control: when the prior review's resolution was `resolved` (today's
    default), the briefing gets no extra "still outstanding" section —
    only the generic always-present ISSUE_RESOLUTION instructions."""
    from coord.models import IssueResolution

    briefing_without = build_scoped_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Add feature",
        branch="issue-7-fix",
        resolution_delta="-old resolution\n+new resolution\n",
        default_branch="main",
        prior_verdict="request-changes",
        prior_findings_body="## Blocking findings\n- a bug\n",
        prior_issue_resolution=None,
    )
    briefing_with_resolved = build_scoped_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Add feature",
        branch="issue-7-fix",
        resolution_delta="-old resolution\n+new resolution\n",
        default_branch="main",
        prior_verdict="request-changes",
        prior_findings_body="## Blocking findings\n- a bug\n",
        prior_issue_resolution=IssueResolution("resolved", ""),
    )
    for briefing in (briefing_without, briefing_with_resolved):
        assert "still outstanding" not in briefing
        assert "Prior ISSUE_RESOLUTION judgment" not in briefing


def test_scoped_briefing_base_move_also_carries_forward_prior_partial() -> None:
    """#3966 non-blocking: a prior APPROVING review can carry its own
    `ISSUE_RESOLUTION: partial` (#3502) — the already-approved/base-move
    path must surface it too, not just the fix-round path."""
    from coord.models import IssueResolution

    briefing = build_scoped_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Add feature",
        branch="issue-7-fix",
        resolution_delta="-old resolution\n+new resolution\n",
        default_branch="main",
        prior_verdict="approve",
        is_base_move=True,
        prior_issue_resolution=IssueResolution(
            "partial", "root cause is a quadraui gap", explicit=True
        ),
    )
    assert "already approved" in briefing
    assert "ISSUE_RESOLUTION: partial" in briefing
    assert "root cause is a quadraui gap" in briefing
    assert "still outstanding" in briefing
    assert "re-check it against the current branch" in briefing


def _scoped_entry(**overrides) -> QueuedMerge:
    defaults = dict(
        assignment_id="w1",
        repo_name="api",
        repo_github="acme/api",
        branch="issue-1-fix",
        target_branch="main",
        issue_number=1,
        issue_title="Fix the thing",
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
    )
    defaults.update(overrides)
    return QueuedMerge(**defaults)


def _scoped_prior_review(**overrides) -> Assignment:
    defaults = dict(
        machine_name="laptop",
        repo_name="api",
        issue_number=1,
        issue_title="[review] Fix the thing",
        assignment_id="rev1",
        type="review",
        status="done",
        review_of_assignment_id="w1",
        review_verdict="approve",
        review_head_sha="oldsha",
        review_patch_id="patchid-old",
        dispatched_at=100.0,
    )
    defaults.update(overrides)
    return Assignment(**defaults)


def _scoped_diff_fetcher(repo: str, base: str, ref: str) -> str:
    if ref == "oldsha":
        return (
            "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+kept-from-before\n"
        )
    return "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+conflict-fix-resolution\n"


def test_dispatch_scoped_review_dispatches_with_delta_in_briefing(
    two_machine_config: Config,
) -> None:
    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()
    client = _FakeHTTPClient({"id": "scoped-1"})

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=client, now=999.0, diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is not None
    assert result.type == "review"
    assert result.status == "running"
    assert result.assignment_id == "scoped-1"
    assert result.dispatched_at == 999.0
    assert board.active == [result]

    # #1476 audit trail.
    assert result.review_scoped is True
    assert result.review_scope_base_sha == "oldsha"
    # Same parent as the review being superseded — the existing fix/re-review
    # auto-loop keys off this exactly like a full review.
    assert result.review_of_assignment_id == "w1"

    # #3787: a scoped review is unconditionally a re-review by construction
    # (it only exists to scope to what changed since `prior_review`), so it
    # always pins to the cheaper fleet-default `sonnet` regardless of the
    # operator's opus `models.pinned["review"]`.
    assert result.model == "sonnet"

    _, payload = client.calls[0]
    assert payload["type"] == "review"
    assert payload["model"] == "sonnet"
    assert "conflict-fix-resolution" in payload["briefing"]
    assert "kept-from-before" in payload["briefing"]


def test_dispatch_scoped_review_diffs_the_resolved_sha_not_the_branch_ref(
    two_machine_config: Config,
) -> None:
    """`dispatch_scoped_review` must diff against the branch's resolved live
    head sha, not the bare ref name, so a push landing between the sha
    resolution and the diff fetch can never make the diff shown to the
    reviewer disagree with the sha recorded as `review_head_sha` on the
    dispatched row. A `diff_fetcher` that returns different content for the
    ref name than for the resolved sha stands in for that race: if the diff
    fetch were still keyed on the ref name, the briefing would show the
    ref-name content and `review_head_sha` would record a different commit
    entirely — a stale-SHA review with no way to detect it after the fact."""
    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()
    client = _FakeHTTPClient({"id": "scoped-livehead"})

    def _diff_fetcher(repo: str, base: str, ref: str) -> str:
        if ref == "oldsha":
            return "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+kept-from-before\n"
        if ref == "live-head-sha":
            return "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+resolved-sha-content\n"
        # The bare ref name must never be queried once a live sha resolves.
        return "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+STALE-REF-NAME-CONTENT\n"

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=client, diff_fetcher=_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "live-head-sha",
    )

    assert result is not None
    assert result.review_head_sha == "live-head-sha"
    _, payload = client.calls[0]
    assert "resolved-sha-content" in payload["briefing"]
    assert "STALE-REF-NAME-CONTENT" not in payload["briefing"]


def test_dispatch_scoped_review_falls_back_to_ref_name_when_sha_unresolvable(
    two_machine_config: Config,
) -> None:
    """A `branch_sha_fetcher` failure must stay fail-open — the scoped
    review still dispatches, diffing against the bare ref name (the
    pre-existing behaviour), just without the same-commit guarantee a
    resolved sha would have given it."""
    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()
    client = _FakeHTTPClient({"id": "scoped-nosha"})

    def _branch_sha_fetcher(repo: str, branch: str) -> str | None:
        raise RuntimeError("gh api failure")

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=client, diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=_branch_sha_fetcher,
    )

    assert result is not None
    assert result.review_head_sha is None
    _, payload = client.calls[0]
    assert "conflict-fix-resolution" in payload["briefing"]


def test_dispatch_scoped_review_request_changes_prior_embeds_findings(
    two_machine_config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3787: when `prior_review.review_verdict == "request-changes"`, the
    briefing must state that real premise and embed the prior findings —
    not claim the PR was already approved."""
    import coord.auto_loop as auto_loop_mod

    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review(review_verdict="request-changes")
    client = _FakeHTTPClient({"id": "scoped-2"})

    def _fake_load_findings(review, log_path, machine_host, repo_github=None):
        return ReviewFindings(
            verdict="request-changes",
            body="## Blocking findings\n- fix the off-by-one\n",
        )

    monkeypatch.setattr(
        auto_loop_mod, "_load_review_findings", _fake_load_findings,
    )

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=client, now=999.0, diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is not None
    _, payload = client.calls[0]
    assert "was **not** an approval" in payload["briefing"]
    assert "fix the off-by-one" in payload["briefing"]
    assert "**already approved**" not in payload["briefing"]


def test_dispatch_scoped_review_carries_forward_prior_partial(
    two_machine_config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3966: the prior round's `ISSUE_RESOLUTION:` judgment lives in the
    recovered findings BODY, not a separate structured field — this must be
    re-parsed from that body and threaded into the dispatched briefing, even
    when `_load_review_findings` hit the DB-cache fast path (which never
    parses `issue_resolution` onto the `ReviewFindings` it returns)."""
    import coord.auto_loop as auto_loop_mod

    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review(review_verdict="request-changes")
    client = _FakeHTTPClient({"id": "scoped-3"})

    def _fake_load_findings(review, log_path, machine_host, repo_github=None):
        # Mirrors the DB-cache path's `ReviewFindings(verdict=..., body=...)`
        # construction — `issue_resolution` deliberately left at its default.
        return ReviewFindings(
            verdict="request-changes",
            body=(
                "## Blocking findings\n- non-nullable render-frame slots\n\n"
                "ISSUE_RESOLUTION: partial — 28 of 29 additive primitives "
                "still Any/unknown"
            ),
        )

    monkeypatch.setattr(
        auto_loop_mod, "_load_review_findings", _fake_load_findings,
    )

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=client, now=999.0, diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is not None
    _, payload = client.calls[0]
    assert "ISSUE_RESOLUTION: partial" in payload["briefing"]
    assert "28 of 29 additive primitives still Any/unknown" in payload["briefing"]
    assert "still outstanding" in payload["briefing"]


def test_dispatch_scoped_review_skips_candidate_with_dead_claude_credential(
    two_machine_config: Config,
) -> None:
    """#3371: the scoped-review candidate loop must enforce credential health
    the same way `dispatch_review`'s does — the two paths are structurally
    identical, so this closes the "only one of them is proven to be able to
    reject" gap the review round flagged."""
    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()
    client = _FakeHTTPClient({"id": "scoped-cred-1"})

    def _credential_ok(host: str) -> bool:
        # server's claude credential is confirmed dead.
        return "server" not in host

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=client, diff_fetcher=_scoped_diff_fetcher,
        credential_fetcher=_credential_ok,
    )

    assert result is not None
    # server was filtered by the credential probe; the loop fell through.
    assert result.machine_name == "laptop"
    assert result.assignment_id == "scoped-cred-1"
    assert len(client.calls) == 1
    url, _ = client.calls[0]
    assert "laptop.tail" in url
    assert "server.tail" not in url


def test_dispatch_scoped_review_dispatches_when_every_credential_is_healthy(
    two_machine_config: Config,
) -> None:
    """The gate's other half: a healthy probe must not disturb the existing
    preference order (the #1485 fail-open shape)."""
    board = Board()
    result = dispatch_scoped_review(
        _scoped_entry(), _scoped_prior_review(), board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "scoped-cred-2"}),
        diff_fetcher=_scoped_diff_fetcher,
        credential_fetcher=lambda host: True,
    )
    assert result is not None
    assert result.machine_name == "server"


def test_dispatch_scoped_review_check_test_coverage_logs_nudge(
    two_machine_config: Config, caplog,
) -> None:
    """#3161: ``check_test_coverage=True`` (set by the caller when a ci-fix/
    fix-round leg — not just a conflict-fix — contributed to the delta) runs
    the #2192 nudge against the branch's current diff."""
    import logging

    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()

    def _source_only_diff(repo: str, base: str, ref: str) -> str:
        if ref == "oldsha":
            return "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+old2\n"
        return "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+new_logic\n"

    with caplog.at_level(logging.WARNING, logger="coord.review"):
        result = dispatch_scoped_review(
            entry, prior, board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "scoped-nudge"}),
            diff_fetcher=_source_only_diff,
            check_test_coverage=True,
        )

    assert result is not None
    assert any("missing test only" in rec.message for rec in caplog.records)


def test_dispatch_scoped_review_check_test_coverage_off_by_default(
    two_machine_config: Config, caplog,
) -> None:
    """The default (``check_test_coverage=False``, what a pure conflict-fix
    scope passes) never runs the nudge — #1476's original behaviour,
    unchanged."""
    import logging

    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()

    def _source_only_diff(repo: str, base: str, ref: str) -> str:
        if ref == "oldsha":
            return "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+old2\n"
        return "diff --git a/f.py b/f.py\n@@ -1 +1 @@\n-old\n+new_logic\n"

    with caplog.at_level(logging.WARNING, logger="coord.review"):
        result = dispatch_scoped_review(
            entry, prior, board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "scoped-no-nudge"}),
            diff_fetcher=_source_only_diff,
        )

    assert result is not None
    assert not any("missing test only" in rec.message for rec in caplog.records)


def test_dispatch_scoped_review_returns_none_when_delta_unavailable(
    two_machine_config: Config,
) -> None:
    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "scoped-1"}),
        diff_fetcher=lambda repo, base, ref: None,  # gh fetch failed both sides
    )
    assert result is None
    assert board.active == []


def test_dispatch_scoped_review_returns_none_when_reviews_disabled(repo: Repo) -> None:
    cfg = Config(
        repos=[repo],
        machines=[Machine(name="laptop", host="laptop.tail", capabilities=["python"],
                           repos=["api"], repo_paths={"api": "/work/api"})],
        reviews=ReviewsConfig(enabled=False, auto_dispatch=True),
    )
    board = Board()
    result = dispatch_scoped_review(
        _scoped_entry(), _scoped_prior_review(), board, cfg,
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert result is None


def test_dispatch_scoped_review_returns_none_without_prior_head_sha(
    two_machine_config: Config,
) -> None:
    """Fail closed — no SHA to diff from means no scope can be computed."""
    board = Board()
    prior = _scoped_prior_review(review_head_sha=None)
    result = dispatch_scoped_review(
        _scoped_entry(), prior, board, two_machine_config,
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert result is None


def test_dispatch_scoped_reviews_for_queue_dispatches_when_eligible(
    two_machine_config: Config,
) -> None:
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"  # differs from prior.review_patch_id

    client = _FakeHTTPClient({"id": "scoped-2"})
    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=client,
        diff_fetcher=_scoped_diff_fetcher,
    )

    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True
    assert dispatched[0].review_of_assignment_id == "w1"


def test_dispatch_scoped_reviews_for_queue_dispatches_for_entry_with_recorded_block_reason(
    two_machine_config: Config,
) -> None:
    """#3993: a merge-queue entry created by
    ``coord.merge_queue.enqueue_approved_work``'s recovery path for a
    review-blocked row carries ``entry.error`` set to the block reason
    (#1695's same visibility a gate-blocked ``coord merge`` row already
    gets). This scan must still find and dispatch a scoped re-review for
    it — the PENDING/``requires_review`` eligibility check this function
    runs is unconditioned on ``entry.error`` at all, so a pre-recorded
    block reason must never make the row invisible to it."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING, error="review required but not approved")
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"  # differs from prior.review_patch_id

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-recovered"}),
        diff_fetcher=_scoped_diff_fetcher,
    )

    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True
    assert dispatched[0].review_of_assignment_id == "w1"


def test_dispatch_scoped_reviews_for_queue_dispatches_when_fix_round_intervened(
    two_machine_config: Config,
) -> None:
    """#3161: a DONE, chain-linked fix-round leg (a review bounce, or a
    conflict-fix, or both) after the approval is a BOUNDED change — widens
    #1476's original conflict-fix-only scope, so this now dispatches a
    scoped review instead of falling back to a full one."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    fix_work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", type="work", status="done",
        branch="issue-1-fix", review_of_assignment_id="w1", dispatched_at=250.0,
        test_state="passed",
    )
    board = Board(completed=[work, prior, cf, fix_work])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-3"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True
    assert dispatched[0].review_scope_base_sha == prior.review_head_sha


def test_dispatch_scoped_reviews_for_queue_dispatches_after_ci_fix(
    two_machine_config: Config,
) -> None:
    """Acceptance #1: a ci-fix leg (#2510's ``[ci-fix]``-titled, ``type=
    "work"`` fix worker) completing after an APPROVING review dispatches a
    scoped re-review with ``review_scope_base_sha`` anchored to that
    approval's ``review_head_sha`` — #3161's primary motivating case."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, ci_fix])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-ci"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True
    assert dispatched[0].review_scope_base_sha == prior.review_head_sha


def test_dispatch_scoped_reviews_for_queue_dispatches_after_fix_round(
    two_machine_config: Config,
) -> None:
    """Acceptance #2: an ordinary review-bounce fix round (``[fix-N]``)
    completing after an APPROVING review — same shape as ci-fix, different
    leg — also dispatches scoped."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    fix_round = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, fix_round])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-fr"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True
    assert dispatched[0].review_scope_base_sha == prior.review_head_sha


def test_dispatch_scoped_reviews_for_queue_stamps_review_scoped_work_id_on_newest_leg(
    two_machine_config: Config,
) -> None:
    """#4044: a merge-queue-sourced entry's own ``assignment_id`` can lag a
    round behind — ``coord.merge_queue.refresh_entry_assignment`` only
    re-keys it to a newer round ON APPROVAL, so a request-changes bounce
    with a live queue entry (exactly ``_scoped_entry``'s default
    ``assignment_id="w1"``, the chain root, here) leaves it pointed at the
    STALE round. The dispatched review's ``review_scoped_work_id`` must
    still resolve to the actual newest done work leg (``fix1``), not that
    stale id — else ``propagate_review_verdict`` attributes the eventual
    verdict to the root instead of the fix round the review actually
    covered (quadraui#2744/#2531 reproduced this after #4029 covered only
    the operator ``coord review`` path)."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    fix_round = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, fix_round])
    # Stale on purpose: still keyed to the root, exactly as a live queue
    # entry reads before `refresh_entry_assignment` ever re-keys it.
    entry = _scoped_entry(state=mq.PENDING, assignment_id="w1")
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-fr2"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched) == 1
    # The #3310 claim key must still anchor to the stale round...
    assert dispatched[0].review_of_assignment_id == "w1"
    # ...but the dispatch-time-recorded resolution must name the ACTUAL
    # round under review, not the stale queue-entry id.
    assert dispatched[0].review_scoped_work_id == "fix1"


def test_dispatch_scoped_reviews_for_queue_falls_back_when_fix_still_running(
    two_machine_config: Config,
) -> None:
    """Guardrail (#3161): the gate can still say no — a fix leg dispatched
    after the approval that hasn't FINISHED yet (``status="running"``) is
    an unknown outcome, not a bounded one, so this must still fall back to
    a full review rather than scoping around it."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    fix_running = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", type="work",
        status="running", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0,
    )
    board = Board(completed=[work, prior], active=[fix_running])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-running"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []


def test_dispatch_scoped_reviews_for_queue_holds_when_fix_round_test_state_not_recorded(
    two_machine_config: Config,
) -> None:
    """#4383: a DONE fix-round leg with no Test verdict yet
    (``test_state=None``) must NOT get a scoped re-review dispatched for it
    while ``pipeline.default_gates`` orders Test ahead of Review — this is
    the merge-queue sweep's own schedule, independent of (and, before this
    fix, ungated by) the Test-precedes-Review ordering every other
    auto-dispatch path already honours. Observed live (quadrafiles#83): a
    fix round's review was approved while `test_state`/`smoke_test`/
    `test_reason` all read `None`, before and after the review."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    fix_round = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state=None,
    )
    board = Board(completed=[work, prior, fix_round])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    client = _FakeHTTPClient({"id": "scoped-no-test"})
    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=client,
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []
    assert client.calls == []

    # Once the fix round's own Test verdict lands, the scoped dispatch
    # proceeds exactly as it did before this gate existed.
    fix_round.test_state = "passed"
    client2 = _FakeHTTPClient({"id": "scoped-test-passed"})
    dispatched2 = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=client2,
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched2) == 1


def test_dispatch_scoped_reviews_for_queue_holds_for_baseline_red_fix_round(
    two_machine_config: Config,
) -> None:
    """#4532: a DONE fix-round leg whose only Test verdict is a #2170
    baseline-red skip (``test_state="skipped"``, ``test_confirmation=
    "baseline_red"``) must NOT satisfy this sweep's Test gate either. This
    sweep (`dispatch_scoped_reviews_for_queue` via
    `_intervening_legs_pass_test_gate`) runs on its own schedule,
    independent of `coord.review.bulk_review_eligibility_blockers` (the
    bulk pass) and `coord.auto_loop.run_for_fix_transition` — both of
    which already refuse this shape — and before this fix could win the
    race against them and dispatch Review on a branch whose Test stage
    had learned nothing (claude-coordinator#4511/#4523)."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    fix_round = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="skipped",
        test_confirmation="baseline_red",
    )
    board = Board(completed=[work, prior, fix_round])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    client = _FakeHTTPClient({"id": "scoped-baseline-red"})
    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=client,
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []
    assert client.calls == []

    # Once a genuine Test verdict lands, the scoped dispatch proceeds.
    fix_round.test_state = "passed"
    fix_round.test_confirmation = None
    client2 = _FakeHTTPClient({"id": "scoped-test-passed"})
    dispatched2 = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=client2,
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched2) == 1


def test_dispatch_scoped_reviews_for_queue_test_gate_off_dispatches_without_test_state(
    repo: Repo,
) -> None:
    """#4383: the gate added above must be a no-op when the pipeline does
    NOT order Test ahead of Review (``test`` absent from, or after
    ``review`` in, ``default_gates``) — mirrors every other
    ``test_precedes_review()``-gated dispatch path in this module."""
    from coord import merge_queue as mq

    config = Config(
        repos=[repo],
        machines=[
            Machine(
                name="laptop", host="laptop.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/work/api"},
            ),
            Machine(
                name="server", host="server.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/srv/api"},
            ),
        ],
        reviews=ReviewsConfig(enabled=True, auto_dispatch=True),
        pipeline=PipelineConfig(default_gates=["review", "test", "merge"]),
    )
    assert config.pipeline.test_precedes_review() is False

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    fix_round = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state=None,
    )
    board = Board(completed=[work, prior, fix_round])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        config=config, board=board,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-gate-off"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched) == 1


def _bulk_diff_fetcher(repo: str, base: str, ref: str) -> str:
    """A diff with a large UNCHANGED bulk far from the one line the
    fix-round leg actually touched — #3161 acceptance #6's fixture.
    ``difflib.unified_diff``'s default 3-line context means the delta
    should carry only a couple of lines near the tail, never the bulk."""
    bulk = "".join(f"UNCHANGED_BULK_LINE_{i}\n" for i in range(1, 40))
    if ref == "oldsha":
        return f"diff --git a/f.py b/f.py\n{bulk}-old-tail\n"
    return f"diff --git a/f.py b/f.py\n{bulk}+new-tail-from-fix-round\n"


def test_dispatch_scoped_reviews_for_queue_briefing_contains_delta_not_bulk(
    two_machine_config: Config,
) -> None:
    """Acceptance #6 (black-box): drive a fix-round leg through the review
    dispatch path and assert the briefing the reviewer actually receives
    (the HTTP payload's ``briefing`` field) contains the delta — and NOT
    the untouched bulk of the diff untouched by the fix round."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    fix_round = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, fix_round])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    client = _FakeHTTPClient({"id": "scoped-bb"})
    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=client,
        diff_fetcher=_bulk_diff_fetcher,
    )

    assert len(dispatched) == 1
    assert len(client.calls) == 1
    briefing = client.calls[0][1]["briefing"]
    assert "new-tail-from-fix-round" in briefing
    assert "UNCHANGED_BULK_LINE_1\n" not in briefing
    assert "UNCHANGED_BULK_LINE_20\n" not in briefing


def test_dispatch_scoped_reviews_for_queue_skips_when_already_approved(
    two_machine_config: Config,
) -> None:
    """A content-identical rebase (#1475) already carries the approval
    forward — nothing for the scoped path to do."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review(review_patch_id="patchid-same")
    board = Board(completed=[work, prior])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-same"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-4"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []


class _FakeEntryTruthGh:
    """Minimal gh_ops double for ``coord.entry_truth.reconcile_entry`` —
    only the live probes that function itself calls (#3917/#3935). Not the
    *branch_sha_fetcher*/*branch_patch_id_fetcher* narrow callables
    `dispatch_scoped_reviews_for_queue` already accepts for its OWN
    anchor backfill — this is the separate, full ``gh_ops``-shaped object
    EntryTruth reads through."""

    def __init__(self, *, branch_sha: str, patch_id: str, issue_state: str = "open"):
        self.branch_sha = branch_sha
        self.patch_id = patch_id
        self.issue_state = issue_state

    def get_branch_sha(self, repo: str, branch: str) -> str | None:
        return self.branch_sha

    def get_branch_patch_id(self, repo: str, base: str, branch: str) -> str | None:
        return self.patch_id

    def get_issue_state(self, repo: str, issue_number: int) -> str | None:
        return self.issue_state

    def find_pr_for_branch(self, repo: str, branch: str) -> dict | None:
        return None

    def pr_is_merged(self, repo: str, branch: str) -> bool:
        return False


def test_dispatch_scoped_reviews_for_queue_dispatches_when_review_stale_base_moved(
    two_machine_config: Config,
) -> None:
    """#3917/#3935/#3948: the branch itself never moved (its SHA still
    matches the approving review's own ``review_head_sha``), so
    ``has_approved_review``'s #1475 SHA-match fast path accepts the
    approval at face value — but the recorded ``review_patch_id`` no
    longer matches the live one because the TARGET BRANCH moved under it.
    A live ``EntryTruth`` read (#3922/#3948) is the only thing that can see
    this; a merge-queue row's own cached freshness anchors agree with the
    stale approval and would never catch it on their own. This replays
    #3917: a persisted "still approved" conclusion must not win over the
    live read, and the result is exactly one fresh (scoped, base-move)
    review dispatch."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review(
        review_head_sha="unmovedsha", review_patch_id="patchid-old",
    )
    board = Board(completed=[work, prior])
    entry = _scoped_entry(state=mq.PENDING)

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-basemove"}),
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "unmovedsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
        gh_ops=_FakeEntryTruthGh(branch_sha="unmovedsha", patch_id="patchid-new"),
    )

    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True
    assert dispatched[0].review_of_assignment_id == "w1"
    assert "Full current diff against the new base" in dispatched[0].briefing
    assert "TARGET BRANCH has moved forward" in dispatched[0].briefing


def test_dispatch_scoped_reviews_for_queue_leaves_pending_when_not_review_stale(
    two_machine_config: Config,
) -> None:
    """The SHA-match fast path's own approval stands when a live EntryTruth
    read agrees nothing moved — no dispatch, no false positive from the new
    #3917 check."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review(
        review_head_sha="unmovedsha", review_patch_id="samepatchid",
    )
    board = Board(completed=[work, prior])
    entry = _scoped_entry(state=mq.PENDING)

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-notstale"}),
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "unmovedsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "samepatchid",
        gh_ops=_FakeEntryTruthGh(branch_sha="unmovedsha", patch_id="samepatchid"),
    )

    assert dispatched == []


def test_dispatch_scoped_reviews_for_queue_skips_when_delta_is_ancillary_only(
    two_machine_config: Config, monkeypatch,
) -> None:
    """#3707: a rebase delta confined to a repo-configured ancillary file
    (e.g. CHANGELOG.md) preserves the prior approval, so there is nothing
    left for the scoped-review path to dispatch."""
    from coord import merge_queue as mq

    cfg = replace(
        two_machine_config,
        repos=[replace(two_machine_config.repos[0], ancillary_files=["CHANGELOG.md"])],
    )
    monkeypatch.setattr(
        "coord.github_ops.get_compare_diff",
        lambda repo, base, head: f"diff --git a/CHANGELOG.md b/CHANGELOG.md\n@@ -1 +1 @@\n-old\n+{head}\n",
    )

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, cfg,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-5"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []


def test_dispatch_scoped_reviews_for_queue_skips_when_delta_is_context_only(
    two_machine_config: Config, monkeypatch,
) -> None:
    """#3749: this is the actual production wiring the blocking review
    finding targeted — `dispatch_scoped_reviews_for_queue` calls
    `has_approved_review`/`find_scoped_review_candidate` with
    `ancillary_gh_ops=github_ops` and no positional `gh_ops`, so the
    context-only check must activate from that channel alone. A rebase
    whose diff shifted only context lines (the reviewed hunk's own +/-
    content is byte-identical) must leave nothing for the scoped-review
    path to dispatch."""
    from coord import merge_queue as mq

    def _compare_diff(repo: str, base: str, head: str) -> str:
        if head == "oldsha":
            return (
                "diff --git a/f.py b/f.py\n"
                "@@ -10,3 +10,3 @@\n"
                " context before\n"
                "-old\n"
                "+kept\n"
                " context after\n"
            )
        return (
            "diff --git a/f.py b/f.py\n"
            "@@ -40,3 +40,3 @@\n"
            " shifted context before\n"
            "-old\n"
            "+kept\n"
            " shifted context after\n"
        )

    monkeypatch.setattr("coord.github_ops.get_compare_diff", _compare_diff)

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-context-only"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []


def _surface_compare_diff_fetcher(repo: str, base: str, head: str) -> str:
    """Base-relative compare for a single declared surface path
    (``ratchet.json``) whose text differs between *review_sha* (``oldsha``)
    and *current_sha* (``newsha``) — enough to mark the path "changed" for
    :func:`coord.review._review_delta_is_surface_only_ratchet_lowering`'s
    path-isolation step. The actual numeric-lowering content check reads
    through a separate ``get_repo_file`` fetch, not this diff text."""
    marker = "review-side" if head == "oldsha" else "current-side"
    return f"diff --git a/ratchet.json b/ratchet.json\n@@ -1 +1 @@\n-x\n+{marker}\n"


def test_maybe_auto_reaffirm_surface_only_lowering_never_touches_a_request_changes_row(
    two_machine_config: Config, monkeypatch,
) -> None:
    """A `request-changes` prior review must never be auto-reaffirmed, even
    when the delta is otherwise a textbook surface-only ratchet lowering —
    `record_review_reaffirm` only re-points an APPROVED review's staleness
    anchors (its own docstring), and reaffirming a `request-changes` row
    would report the branch unblocked while the merge gate (which still
    requires `review_verdict == "approve"`) keeps refusing it."""
    from unittest.mock import patch

    from coord import merge_queue as mq
    from coord.models import IntegrationSurface
    from coord.review import maybe_auto_reaffirm_surface_only_lowering

    cfg = replace(
        two_machine_config,
        repos=[replace(
            two_machine_config.repos[0],
            integration_surfaces=[
                IntegrationSurface(paths=["ratchet.json"], regen="regen", check="check"),
            ],
        )],
    )
    monkeypatch.setattr("coord.github_ops.get_compare_diff", _surface_compare_diff_fetcher)
    monkeypatch.setattr(
        "coord.github_ops.get_repo_file",
        lambda repo, path, sha: {"oldsha": '{"count": 100}', "newsha": '{"count": 90}'}[sha],
    )

    prior = _scoped_prior_review(review_verdict="request-changes")
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    with patch("coord.state.record_review_reaffirm") as rec:
        result = maybe_auto_reaffirm_surface_only_lowering(entry, prior, cfg)

    assert result is False
    rec.assert_not_called()
    assert prior.review_head_sha == "oldsha"  # untouched


def test_dispatch_scoped_reviews_for_queue_falls_through_for_request_changes_prior(
    two_machine_config: Config, monkeypatch,
) -> None:
    """Same surface-only ratchet-lowering delta as the approve-verdict case
    below, but the prior review is `request-changes` — must fall through to
    the ordinary attributable-leg scoped-review path instead of being
    auto-reaffirmed, with a conflict-fix leg present so
    `only_bounded_fix_since_review` actually dispatches rather than this
    assertion being vacuously true for an unrelated reason."""
    from unittest.mock import patch

    from coord import merge_queue as mq
    from coord.models import IntegrationSurface

    cfg = replace(
        two_machine_config,
        repos=[replace(
            two_machine_config.repos[0],
            integration_surfaces=[
                IntegrationSurface(paths=["ratchet.json"], regen="regen", check="check"),
            ],
        )],
    )
    monkeypatch.setattr("coord.github_ops.get_compare_diff", _surface_compare_diff_fetcher)
    monkeypatch.setattr(
        "coord.github_ops.get_repo_file",
        lambda repo, path, sha: {"oldsha": '{"count": 100}', "newsha": '{"count": 90}'}[sha],
    )

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review(review_verdict="request-changes")
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    with patch("coord.state.record_review_reaffirm") as rec:
        dispatched = dispatch_scoped_reviews_for_queue(
            board, cfg,
            queue_items=[entry],
            http_client=_FakeHTTPClient({"id": "scoped-request-changes"}),
            diff_fetcher=_scoped_diff_fetcher,
        )
    rec.assert_not_called()
    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True


def test_dispatch_scoped_reviews_for_queue_auto_reaffirms_surface_only_ratchet_lowering(
    two_machine_config: Config, monkeypatch,
) -> None:
    """#4153: a delta since approval confined to a declared
    integration_surfaces path, where the only content change is a lowered
    numeric literal, is auto-reaffirmed (`coord.state.record_review_reaffirm`)
    instead of dispatching a scoped re-review."""
    from unittest.mock import patch

    from coord import merge_queue as mq
    from coord.models import IntegrationSurface

    cfg = replace(
        two_machine_config,
        repos=[replace(
            two_machine_config.repos[0],
            integration_surfaces=[
                IntegrationSurface(paths=["ratchet.json"], regen="regen", check="check"),
            ],
        )],
    )
    monkeypatch.setattr("coord.github_ops.get_compare_diff", _surface_compare_diff_fetcher)
    monkeypatch.setattr(
        "coord.github_ops.get_repo_file",
        lambda repo, path, sha: {"oldsha": '{"count": 100}', "newsha": '{"count": 90}'}[sha],
    )

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    # A conflict-fix leg is present so `only_bounded_fix_since_review` would
    # have dispatched a scoped review on its own — proving the auto-reaffirm
    # short-circuit (not the absence of an attributable leg) is what
    # suppresses it, symmetric with the "raises value" sibling test below.
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    with patch("coord.state.record_review_reaffirm") as rec:
        dispatched = dispatch_scoped_reviews_for_queue(
            board, cfg,
            queue_items=[entry],
            http_client=_FakeHTTPClient({"id": "scoped-surface"}),
            diff_fetcher=_scoped_diff_fetcher,
        )
    assert dispatched == []
    rec.assert_called_once()
    assert rec.call_args.kwargs["review_assignment_id"] == prior.assignment_id
    assert rec.call_args.kwargs["new_head_sha"] == "newsha"
    assert rec.call_args.kwargs["new_patch_id"] == "patchid-new"
    # The in-memory review object is re-pointed too, same as
    # `finisher_self_bless`'s own re-point, so a caller reusing `prior`
    # afterward sees the reaffirmed anchors without re-reading the board.
    assert prior.review_head_sha == "newsha"
    assert prior.review_patch_id == "patchid-new"


def test_dispatch_scoped_reviews_for_queue_dispatches_when_surface_delta_raises_value(
    two_machine_config: Config, monkeypatch,
) -> None:
    """A surface-path delta that RAISES a numeric literal (never lowers it)
    is not auto-reaffirmed — it falls back to the ordinary attributable-leg
    scoped-review path exactly like any other content-changing rebase."""
    from unittest.mock import patch

    from coord import merge_queue as mq
    from coord.models import IntegrationSurface

    cfg = replace(
        two_machine_config,
        repos=[replace(
            two_machine_config.repos[0],
            integration_surfaces=[
                IntegrationSurface(paths=["ratchet.json"], regen="regen", check="check"),
            ],
        )],
    )
    monkeypatch.setattr("coord.github_ops.get_compare_diff", _surface_compare_diff_fetcher)
    monkeypatch.setattr(
        "coord.github_ops.get_repo_file",
        lambda repo, path, sha: {"oldsha": '{"count": 100}', "newsha": '{"count": 150}'}[sha],
    )

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    with patch("coord.state.record_review_reaffirm") as rec:
        dispatched = dispatch_scoped_reviews_for_queue(
            board, cfg,
            queue_items=[entry],
            http_client=_FakeHTTPClient({"id": "scoped-surface-raise"}),
            diff_fetcher=_scoped_diff_fetcher,
        )
    rec.assert_not_called()
    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True


def test_dispatch_scoped_reviews_for_queue_dispatches_when_delta_has_non_ancillary_file(
    two_machine_config: Config, monkeypatch,
) -> None:
    """A mixed delta (ancillary + real file) is not exempt — the scoped
    review still fires, same as before #3707."""
    from coord import merge_queue as mq

    cfg = replace(
        two_machine_config,
        repos=[replace(two_machine_config.repos[0], ancillary_files=["CHANGELOG.md"])],
    )
    monkeypatch.setattr(
        "coord.github_ops.get_compare_diff",
        lambda repo, base, head: (
            f"diff --git a/CHANGELOG.md b/CHANGELOG.md\n@@ -1 +1 @@\n-old\n+{head}\n"
            f"diff --git a/src/main.py b/src/main.py\n@@ -1 +1 @@\n-old\n+{head}\n"
        ),
    )

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, cfg,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-6"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched) == 1
    assert dispatched[0].review_scoped is True


def test_dispatch_scoped_reviews_for_queue_dedupes_already_handled_entry(
    two_machine_config: Config,
) -> None:
    """A review already dispatched after the prior approval — scoped or
    full — means don't fire a second one for the same voided approval."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    already_dispatched_review = Assignment(
        machine_name="server", repo_name="api", issue_number=1,
        issue_title="[scoped-review] t", assignment_id="rev2", type="review",
        status="running", review_of_assignment_id="w1", dispatched_at=250.0,
    )
    board = Board(
        active=[already_dispatched_review], completed=[work, prior, cf],
    )
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-5"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []


def test_dispatch_scoped_reviews_for_queue_request_changes_drives_normal_fix_loop(
    two_machine_config: Config,
) -> None:
    """The scoped review's Assignment shape (type='review', same
    review_of_assignment_id chain, standard REVIEW_VERDICT parsing) must be
    indistinguishable from a full review to every downstream consumer — a
    request-changes verdict on it drives the exact same auto_loop fix path.
    This asserts the dispatched shape carries everything auto_loop's
    request-changes handling (coord.auto_loop._dispatch_fix and friends)
    keys off, without needing to re-run the whole auto-loop machinery here.
    """
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-6"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched) == 1
    scoped_review = dispatched[0]

    # Simulate the reviewer coming back with request-changes, the same way
    # notify.py would record it on any ordinary review assignment.
    scoped_review.review_verdict = "request-changes"
    scoped_review.status = "done"

    # coord.merge_queue.has_approved_review must see this exactly like a
    # normal request-changes review — i.e. still blocked.
    board.active.remove(scoped_review)
    board.completed.append(scoped_review)
    assert mq.has_approved_review(entry, board) is False
    # And auto_loop's chain-resolution finds it under the same parent work
    # id a full review would have used.
    assert scoped_review.review_of_assignment_id == "w1"


def test_dispatch_scoped_review_stays_independent_of_the_worker_machine(
    two_machine_config: Config,
) -> None:
    """#1476 fix: candidate ranking must exclude the machine that authored
    the branch under review (looked up via ``entry.assignment_id``), not the
    *prior reviewer's* machine. Here the original worker ran on "laptop" and
    the prior (now-voided) review ran on "server" — the opposite machine.
    Under the bug, "server" (the reviewer) was treated as the machine to
    avoid, so the ranked candidate list put "laptop" — the actual worker —
    first, and the scoped re-review would land right back on the machine
    that authored the conflict-fix resolution being judged.
    """
    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review(machine_name="server")
    board = Board(completed=[work, prior])
    entry = _scoped_entry()
    client = _FakeHTTPClient({"id": "scoped-indep"})

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=client, diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is not None
    # Must be dispatched to "server" (different from the worker's "laptop"),
    # not back onto "laptop" where the code under review was written.
    assert result.machine_name == "server"


def test_dispatch_scoped_review_falls_back_to_reviewer_machine_when_worker_not_found(
    two_machine_config: Config,
) -> None:
    """Defensive fallback: if the work assignment behind ``entry.assignment_id``
    can no longer be found on the board (e.g. pruned), ranking falls back to
    the prior reviewer's machine rather than crashing."""
    prior = _scoped_prior_review(machine_name="server")
    board = Board(completed=[prior])  # no "w1" work assignment on the board
    entry = _scoped_entry()
    client = _FakeHTTPClient({"id": "scoped-fallback"})

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=client, diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is not None  # still dispatches — doesn't crash or stall


def test_dispatch_scoped_review_respects_tos_gate(
    two_machine_config: Config,
) -> None:
    """#437 STRUCTURAL TOS-COMPLIANCE GATE: a repo/provider configured
    ``human_attended_only`` must never receive an auto-dispatched scoped
    review — mirrors the guard ``dispatch_review`` already applies."""
    def _raising_guard(**kwargs):
        raise ValueError("provider 'claude-pty' is human_attended_only")

    import coord.providers as providers_mod

    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()

    saved = providers_mod.guard_unattended_dispatch
    providers_mod.guard_unattended_dispatch = _raising_guard
    try:
        result = dispatch_scoped_review(
            entry, prior, board, two_machine_config,
            http_client=_FakeHTTPClient({"id": "scoped-tos"}),
            diff_fetcher=_scoped_diff_fetcher,
        )
    finally:
        providers_mod.guard_unattended_dispatch = saved

    assert result is None
    assert board.active == []


def test_dispatch_scoped_review_respects_work_is_terminal(
    two_machine_config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#522 chokepoint: never dispatch a scoped review for an issue/PR
    that's already terminal (closed/merged) on GitHub."""
    monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)

    board = Board()
    entry = _scoped_entry()
    prior = _scoped_prior_review()

    result = dispatch_scoped_review(
        entry, prior, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "scoped-terminal"}),
        diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is None
    assert board.active == []


def test_dispatch_scoped_reviews_for_queue_respects_flood_threshold(
    two_machine_config: Config,
) -> None:
    """Mirrors dispatch_pending_reviews's surge gate: more eligible entries
    than reviews.flood_threshold ⇒ refuse the whole pass, dispatch nothing."""
    from coord import merge_queue as mq

    cfg = replace(two_machine_config, reviews=ReviewsConfig(
        enabled=True, auto_dispatch=True, flood_threshold=1,
    ))

    entries = []
    board_completed = []
    for i in range(2):
        wid = f"w{i}"
        work = Assignment(
            machine_name="laptop", repo_name="api", issue_number=i, issue_title="t",
            assignment_id=wid, type="work", status="done", branch=f"issue-{i}-fix",
        )
        prior = _scoped_prior_review(
            assignment_id=f"rev{i}", review_of_assignment_id=wid, issue_number=i,
        )
        cf = Assignment(
            machine_name="laptop", repo_name="api", issue_number=i,
            issue_title="[conflict-fix] t", assignment_id=f"cf{i}", type="conflict-fix",
            status="done", review_of_assignment_id=wid, dispatched_at=200.0,
        )
        board_completed.extend([work, prior, cf])
        entry = _scoped_entry(
            assignment_id=wid, branch=f"issue-{i}-fix", issue_number=i,
        )
        entry.branch_head_sha = "newsha"
        entry.branch_patch_id = "patchid-new"
        entries.append(entry)

    board = Board(completed=board_completed)
    dispatched = dispatch_scoped_reviews_for_queue(
        board, cfg,
        queue_items=entries,
        http_client=_FakeHTTPClient({"id": "scoped-flood"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []


def test_dispatch_scoped_reviews_for_queue_respects_per_pass_cap(
    two_machine_config: Config,
) -> None:
    """Mirrors dispatch_pending_reviews's per-pass cap: with more eligible
    entries than reviews.max_auto_dispatch_per_pass, only the cap's worth
    dispatch this pass — the rest stay pending for the next one."""
    from coord import merge_queue as mq

    cfg = replace(two_machine_config, reviews=ReviewsConfig(
        enabled=True, auto_dispatch=True, flood_threshold=0,
        max_auto_dispatch_per_pass=1,
    ))

    entries = []
    board_completed = []
    for i in range(2):
        wid = f"w{i}"
        work = Assignment(
            machine_name="laptop", repo_name="api", issue_number=i, issue_title="t",
            assignment_id=wid, type="work", status="done", branch=f"issue-{i}-fix",
        )
        prior = _scoped_prior_review(
            assignment_id=f"rev{i}", review_of_assignment_id=wid, issue_number=i,
        )
        cf = Assignment(
            machine_name="laptop", repo_name="api", issue_number=i,
            issue_title="[conflict-fix] t", assignment_id=f"cf{i}", type="conflict-fix",
            status="done", review_of_assignment_id=wid, dispatched_at=200.0,
        )
        board_completed.extend([work, prior, cf])
        entry = _scoped_entry(
            assignment_id=wid, branch=f"issue-{i}-fix", issue_number=i,
        )
        entry.branch_head_sha = "newsha"
        entry.branch_patch_id = "patchid-new"
        entries.append(entry)

    board = Board(completed=board_completed)
    dispatched = dispatch_scoped_reviews_for_queue(
        board, cfg,
        queue_items=entries,
        http_client=_FakeHTTPClient({"id": "scoped-cap"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert len(dispatched) == 1


# ── #3310: the scoped path's missing atomic in-flight claim ─────────────────
#
# vimcode#883 (2026-09-11): two review workers dispatched ONE SECOND apart,
# both carrying `review_of_assignment_id=d9a216082383` — the same work leg —
# and both run to completion on the same machine; the collision was only
# caught downstream, at the findings writer
# (`review_findings_clobber_blocked`), after both metered legs had been paid
# for. #3113 gave `dispatch_review` an atomic `claim_review_dispatch`, but
# `dispatch_scoped_review` had NO claim at all (only its callers' in-memory
# `already_handled` board scan, which is a snapshot and stale-able across
# processes exactly like the one #3113 replaced), and
# `maybe_scoped_review_for_completed_fix`'s claim was keyed on the completed
# FIX leg, not on the parent the review it emits actually carries — so the
# two never serialized against each other.
#
# The helper below builds the eligible-for-scoped-review board/queue shape
# these tests share; the `stale_board` argument is what makes the race
# testable: two producers in separate processes each hold their OWN Board
# snapshot, so the second one genuinely cannot see the first one's dispatch.


def _scoped_race_fixture() -> tuple[Board, "QueuedMerge"]:
    """Board + PENDING queue entry eligible for a scoped re-review."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    cf = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, cf])
    entry = _scoped_entry(state=mq.PENDING)
    entry.branch_head_sha = "newsha"
    entry.branch_patch_id = "patchid-new"
    return board, entry


def test_scoped_review_queue_sweep_race_dispatches_exactly_one(
    two_machine_config: Config,
) -> None:
    """#3310 REPRO: two producers (the `coord notify` driver at a 5-minute
    cadence and the drive-queue tick at 3) reach the merge-queue scoped
    sweep seconds apart, each with its own board snapshot. Before the fix
    both dispatched — two metered reviews, one work leg. Exactly one may
    win now."""
    board_a, entry_a = _scoped_race_fixture()
    board_b, entry_b = _scoped_race_fixture()  # the second process's snapshot

    client_a = _FakeHTTPClient({"id": "scoped-race-a"})
    client_b = _FakeHTTPClient({"id": "scoped-race-b"})

    first = dispatch_scoped_reviews_for_queue(
        board_a, two_machine_config, queue_items=[entry_a],
        http_client=client_a, diff_fetcher=_scoped_diff_fetcher,
    )
    second = dispatch_scoped_reviews_for_queue(
        board_b, two_machine_config, queue_items=[entry_b],
        http_client=client_b, diff_fetcher=_scoped_diff_fetcher,
    )

    assert len(first) == 1, "the first producer must dispatch"
    assert second == [], (
        "the second producer dispatched a duplicate scoped review for the "
        "same review_of_assignment_id — the #3310 race"
    )
    # And it cost nothing: the loser never POSTed to an agent at all.
    assert client_b.calls == []


def test_scoped_review_claim_blocks_when_full_review_already_claimed(
    two_machine_config: Config,
) -> None:
    """The claim is keyed on the parent the review will carry, which is the
    SAME key `dispatch_review` claims for that work assignment — so a full
    review already in flight for `w1` blocks a scoped one, and vice versa."""
    from coord.state import claim_review_dispatch

    board, entry = _scoped_race_fixture()
    assert claim_review_dispatch("w1") is True  # stand-in for dispatch_review

    client = _FakeHTTPClient({"id": "scoped-blocked"})
    result = dispatch_scoped_review(
        entry, _scoped_prior_review(), board, two_machine_config,
        http_client=client, diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is None
    assert client.calls == []
    assert board.active == []


def test_scoped_review_retains_claim_for_terminal_status_release(
    two_machine_config: Config,
) -> None:
    """On success the claim is HELD (a second pass must still lose it) and
    handed off to the dispatched review row's own terminal-status write —
    `release_review_claim_if_row_is_review` keys on exactly the
    `review_of_assignment_id` the scoped review stamps, so nothing new has
    to release it and it can never be stranded."""
    from coord.state import has_review_claim, release_review_claim_if_row_is_review

    board, entry = _scoped_race_fixture()
    result = dispatch_scoped_review(
        entry, _scoped_prior_review(), board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "scoped-held"}),
        diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is not None
    assert result.review_of_assignment_id == "w1"
    assert has_review_claim("w1") is True

    release_review_claim_if_row_is_review(result.assignment_id)
    assert has_review_claim("w1") is False, (
        "the claim must clear through the ordinary terminal-status hook — a "
        "held-forever claim denies every later legitimate re-review"
    )


def test_scoped_review_releases_claim_when_every_candidate_unreachable(
    two_machine_config: Config,
) -> None:
    """A transient "all agents unreachable" pass dispatched nothing, so the
    next pass must be free to retry — never stranded behind a claim nothing
    will ever clear (the coord-tui#49 failure shape #3206 fixed for the full
    path)."""
    import httpx

    from coord.state import has_review_claim

    class _UnreachableClient:
        def post(self, url: str, *, json: dict, timeout: float):
            raise httpx.ConnectError("agent down")

    board, entry = _scoped_race_fixture()
    result = dispatch_scoped_review(
        entry, _scoped_prior_review(), board, two_machine_config,
        http_client=_UnreachableClient(), diff_fetcher=_scoped_diff_fetcher,
    )

    assert result is None
    assert has_review_claim("w1") is False


def test_scoped_review_releases_claim_when_dispatch_raises(
    two_machine_config: Config,
) -> None:
    """Release-then-reraise: an unhandled exception between winning the claim
    and recording the review creates no review row, so the terminal-status
    release hook would never fire for it."""
    from coord.state import has_review_claim

    class _ExplodingClient:
        def post(self, url: str, *, json: dict, timeout: float):
            raise RuntimeError("boom")

    board, entry = _scoped_race_fixture()
    with pytest.raises(RuntimeError):
        dispatch_scoped_review(
            entry, _scoped_prior_review(), board, two_machine_config,
            http_client=_ExplodingClient(), diff_fetcher=_scoped_diff_fetcher,
        )

    assert has_review_claim("w1") is False


# ── #4002: one per-item review lease + an approve on the current head is
# final ───────────────────────────────────────────────────────────────────


def test_claim_review_item_dispatch_gate_skips_lease_for_falsy_issue_number() -> None:
    """`effective_issue_number` resolves to `0` for a row carrying neither
    `issue_number` nor `for_issue_number` (coord/models.py) — every such
    row would otherwise share the single lease key `item-lease:{repo}:0`,
    turning the per-item lease into one shared global lock across
    unrelated rows. The gate must skip taking the lease entirely rather
    than claim that shared key, and must still allow the dispatch (there
    is nothing to refuse it on)."""
    from coord.review import claim_review_item_dispatch_gate
    from coord.state import has_review_item_lease

    board = Board()
    allowed, reason = claim_review_item_dispatch_gate(
        repo_name="api",
        issue_number=0,
        assignment_id="w1",
        branch="worker/w1",
        repo_github="acme/api",
        board=board,
    )
    assert allowed is True
    assert reason is None
    assert has_review_item_lease("api", 0) is False


def test_scoped_review_and_full_review_race_on_same_item_only_one_wins(
    two_machine_config: Config,
) -> None:
    """quadraui#2356 repro: `dispatch_scoped_review` claims the ORIGINAL
    leg's assignment id ("w1"); `dispatch_review` claims a DIFFERENT
    assignment id — the completed FIX leg's ("abc123"). Before #4002 those
    two per-assignment claims never contended with each other, so BOTH
    dispatchers could win and two reviews of the same (repo, issue) went
    out 90 seconds apart. The new per-item lease, keyed on (repo, issue)
    rather than either assignment id, makes the second dispatcher lose
    outright — exactly one review row results."""
    board, entry = _scoped_race_fixture()
    completed = _completed_assignment()  # repo=api, issue=1 — the SAME item

    scoped_client = _FakeHTTPClient({"id": "scoped-winner"})
    scoped_result = dispatch_scoped_review(
        entry, _scoped_prior_review(), board, two_machine_config,
        http_client=scoped_client, diff_fetcher=_scoped_diff_fetcher,
    )
    assert scoped_result is not None

    full_client = _FakeHTTPClient({"id": "full-loser"})
    full_result = dispatch_review(
        completed, board, two_machine_config,
        http_client=full_client,
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )

    assert full_result is None, (
        "the second dispatcher must lose the per-item lease race even "
        "though it claims a DIFFERENT assignment id than the first"
    )
    assert "#4002" in (completed.review_dispatch_reason or "")
    assert full_client.calls == [], "the loser must never POST to an agent"


def test_dispatch_review_refused_when_current_head_already_approved(
    two_machine_config: Config,
) -> None:
    """#4002: an approve on the current head is final. A prior review in
    *completed*'s work chain already approved the exact commit
    `branch_sha_fetcher` reports as current — `dispatch_review` must
    refuse rather than spend a second, possibly-contradicting review on
    it."""
    completed = _completed_assignment()
    prior_approval = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[review] t", assignment_id="rev-approved", type="review",
        status="done", review_of_assignment_id=completed.assignment_id,
        review_verdict="approve", review_head_sha="deadbeef1234",
        dispatched_at=5.0,
    )
    board = Board(completed=[prior_approval])

    client = _FakeHTTPClient({"id": "should-not-be-used"})
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        branch_sha_fetcher=lambda repo, branch: "deadbeef1234",
    )

    assert result is None
    assert "#4002" in (completed.review_dispatch_reason or "")
    assert "already has an approving review" in (completed.review_dispatch_reason or "")
    assert client.calls == []


def test_dispatch_review_proceeds_when_head_moved_past_prior_approval(
    two_machine_config: Config,
) -> None:
    """#4002 acceptance: after a NEW commit lands (a different current head),
    a review must still dispatch normally — only the EXACT previously
    approved commit is refused."""
    completed = _completed_assignment()
    prior_approval = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[review] t", assignment_id="rev-approved", type="review",
        status="done", review_of_assignment_id=completed.assignment_id,
        review_verdict="approve", review_head_sha="deadbeef1234",
        dispatched_at=5.0,
    )
    board = Board(completed=[prior_approval])

    client = _FakeHTTPClient({"id": "fresh-review"})
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        branch_sha_fetcher=lambda repo, branch: "freshcommitsha",  # a NEW commit
    )

    assert result is not None
    assert client.calls != []


def test_item_lease_released_through_terminal_status_release_hook(
    two_machine_config: Config,
) -> None:
    """The per-item lease a successful dispatch holds is released the same
    way the per-assignment claim is: through
    `release_review_claim_if_row_is_review`, the one shared terminal-status
    chokepoint — not by any new, independently-timed release path."""
    from coord.state import has_review_item_lease, release_review_claim_if_row_is_review

    completed = _completed_assignment()
    board = Board()
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "lease-held"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is not None
    assert has_review_item_lease("api", 1) is True

    release_review_claim_if_row_is_review(result.assignment_id)
    assert has_review_item_lease("api", 1) is False, (
        "the item lease must clear through the ordinary terminal-status "
        "hook once the dispatched review reaches a terminal status"
    )


def test_completed_fix_scoped_dispatch_blocks_later_queue_sweep(
    two_machine_config: Config,
) -> None:
    """#3310's cross-path race: `maybe_scoped_review_for_completed_fix`
    claims the completed FIX leg (`cifix1`), but the review it emits carries
    the WORK leg (`w1`) as its parent — so before the fix the merge-queue
    sweep, keyed on nothing at all, happily dispatched a second review for
    `w1` moments later. Now the parent-keyed claim serializes them."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry()])

    first = maybe_scoped_review_for_completed_fix(
        ci_fix, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "scoped-cross-a"}),
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
    )
    assert first is not None
    assert first.review_of_assignment_id == "w1"

    # The other producer, one tick later, with its own (pre-dispatch) snapshot.
    stale_board, stale_entry = _scoped_race_fixture()
    client_b = _FakeHTTPClient({"id": "scoped-cross-b"})
    second = dispatch_scoped_reviews_for_queue(
        stale_board, two_machine_config, queue_items=[stale_entry],
        http_client=client_b, diff_fetcher=_scoped_diff_fetcher,
    )

    assert second == [], (
        "the merge-queue sweep dispatched a duplicate review for w1 while the "
        "completed-fix path's review was still in flight"
    )
    assert client_b.calls == []


# ── maybe_scoped_review_for_completed_fix (#3161) ───────────────────────────
# The bridge that makes the widened trigger actually reachable: a completed
# ci-fix/fix-round leg gets a review dispatched against it directly by
# `dispatch_pending_reviews`'s bulk scan and `coord.auto_loop.
# run_for_fix_transition`, both BEFORE `dispatch_scoped_reviews_for_queue`'s
# merge-queue sweep would otherwise get a turn — see this function's own
# docstring for why. These tests exercise it directly, independent of either
# caller.

def test_maybe_scoped_review_dispatches_when_queue_entry_eligible(
    two_machine_config: Config,
) -> None:
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry()])  # the already-existing queue row

    client = _FakeHTTPClient({"id": "scoped-mb"})
    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, two_machine_config,
        http_client=client,
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
    )

    assert result is not None
    assert result.review_scoped is True
    assert result.review_scope_base_sha == prior.review_head_sha


def test_maybe_scoped_review_skips_when_delta_is_ancillary_only(
    two_machine_config: Config, monkeypatch,
) -> None:
    """#3707: same ancillary-only exemption as the queue-scan entry point —
    `maybe_scoped_review_for_completed_fix` must not dispatch when the live
    compare shows only a repo-configured ancillary file changed."""
    from coord import merge_queue as mq

    cfg = replace(
        two_machine_config,
        repos=[replace(two_machine_config.repos[0], ancillary_files=["CHANGELOG.md"])],
    )
    monkeypatch.setattr(
        "coord.github_ops.get_compare_diff",
        lambda repo, base, head: f"diff --git a/CHANGELOG.md b/CHANGELOG.md\n@@ -1 +1 @@\n-old\n+{head}\n",
    )

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry()])

    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, cfg,
        http_client=_FakeHTTPClient({"id": "scoped-mb2"}),
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
    )
    assert result is None


def test_maybe_scoped_review_auto_reaffirms_surface_only_ratchet_lowering(
    two_machine_config: Config, monkeypatch,
) -> None:
    """#4153: same auto-reaffirm short-circuit as the queue-scan entry point
    (`dispatch_scoped_reviews_for_queue`) — `maybe_scoped_review_for_
    completed_fix` must not dispatch when the delta since approval is
    confined to a declared integration_surfaces path and only lowers a
    numeric literal."""
    from unittest.mock import patch

    from coord import merge_queue as mq
    from coord.models import IntegrationSurface

    cfg = replace(
        two_machine_config,
        repos=[replace(
            two_machine_config.repos[0],
            integration_surfaces=[
                IntegrationSurface(paths=["ratchet.json"], regen="regen", check="check"),
            ],
        )],
    )
    monkeypatch.setattr("coord.github_ops.get_compare_diff", _surface_compare_diff_fetcher)
    monkeypatch.setattr(
        "coord.github_ops.get_repo_file",
        lambda repo, path, sha: {"oldsha": '{"count": 100}', "newsha": '{"count": 90}'}[sha],
    )

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry()])

    with patch("coord.state.record_review_reaffirm") as rec:
        result = maybe_scoped_review_for_completed_fix(
            ci_fix, board, cfg,
            http_client=_FakeHTTPClient({"id": "scoped-mb-surface"}),
            diff_fetcher=_scoped_diff_fetcher,
            branch_sha_fetcher=lambda repo, branch: "newsha",
            branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
        )
    assert result is None
    rec.assert_called_once()
    assert rec.call_args.kwargs["review_assignment_id"] == prior.assignment_id
    assert prior.review_head_sha == "newsha"


def test_maybe_scoped_review_dispatches_when_delta_has_non_ancillary_file(
    two_machine_config: Config, monkeypatch,
) -> None:
    """A mixed delta (ancillary + real file) is not exempt — the scoped
    review still fires, same as before #3707."""
    from coord import merge_queue as mq

    cfg = replace(
        two_machine_config,
        repos=[replace(two_machine_config.repos[0], ancillary_files=["CHANGELOG.md"])],
    )
    monkeypatch.setattr(
        "coord.github_ops.get_compare_diff",
        lambda repo, base, head: (
            f"diff --git a/CHANGELOG.md b/CHANGELOG.md\n@@ -1 +1 @@\n-old\n+{head}\n"
            f"diff --git a/src/main.py b/src/main.py\n@@ -1 +1 @@\n-old\n+{head}\n"
        ),
    )

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry()])

    client = _FakeHTTPClient({"id": "scoped-mb3"})
    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, cfg,
        http_client=client,
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
    )
    assert result is not None
    assert result.review_scoped is True


def test_maybe_scoped_review_returns_none_without_branch(
    two_machine_config: Config,
) -> None:
    completed = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch=None, review_of_assignment_id="w1",
    )
    assert maybe_scoped_review_for_completed_fix(
        completed, Board(), two_machine_config,
    ) is None


def test_maybe_scoped_review_returns_none_when_no_queue_entry(
    two_machine_config: Config,
) -> None:
    """No matching merge-queue row for this branch (never enqueued, or
    already cleared) — synthesizes a throwaway in-memory entry instead and
    DOES refetch the branch's live head SHA/patch-id through it. An empty
    board has no prior review to scope a delta against, so
    `find_scoped_review_candidate` declines before any diff is ever
    fetched, and this still returns None."""
    completed = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
    )

    def _boom(*a, **k):
        raise AssertionError("must not fetch a diff with no prior review to scope against")

    result = maybe_scoped_review_for_completed_fix(
        completed, Board(), two_machine_config,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
        diff_fetcher=_boom,
    )
    assert result is None


def test_maybe_scoped_review_dispatches_via_synthesized_entry(
    two_machine_config: Config,
) -> None:
    """Same bounce chain as `..._dispatches_when_queue_entry_eligible`, but
    with no real merge-queue row at all — the common request-changes ->
    fix -> re-review case, since a fix leg's completion races (or simply
    precedes) the branch ever being enqueued. The in-memory synthesized
    entry must still carry the scoped review through."""
    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review(review_verdict="request-changes")
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, ci_fix])

    client = _FakeHTTPClient({"id": "scoped-mb"})
    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, two_machine_config,
        http_client=client,
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
    )

    assert result is not None
    assert result.review_scoped is True
    assert result.review_scope_base_sha == prior.review_head_sha


def test_maybe_scoped_review_returns_none_when_head_sha_unresolvable(
    two_machine_config: Config,
) -> None:
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry()])

    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, two_machine_config,
        branch_sha_fetcher=lambda repo, branch: None,  # gh probe failed
    )
    assert result is None


def test_maybe_scoped_review_returns_none_when_no_scoped_candidate(
    two_machine_config: Config,
) -> None:
    """The completed fix leg is real and the queue entry exists, but there's
    no prior approved review to scope against — falls through cleanly."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0,
    )
    board = Board(completed=[work, ci_fix])  # no prior review at all
    mq.save_queue([_scoped_entry()])

    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, two_machine_config,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
    )
    assert result is None


def test_maybe_scoped_review_returns_none_when_queue_entry_not_pending(
    two_machine_config: Config,
) -> None:
    """#3161 review follow-up (non-blocking finding): parity with
    `dispatch_scoped_reviews_for_queue`'s own `entry.state == mq.PENDING`
    gate — a queue entry sitting in CONFLICT/MERGING/HUMAN_REQUIRED at the
    moment a same-branch fix leg completes elsewhere must not get a scoped
    review dispatched around it."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry(state=mq.HUMAN_REQUIRED)])

    def _boom(*a, **k):
        raise AssertionError("must not fetch live state for a non-PENDING entry")

    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, two_machine_config,
        branch_sha_fetcher=_boom, branch_patch_id_fetcher=_boom, diff_fetcher=_boom,
    )
    assert result is None


def test_maybe_scoped_review_declines_when_equivalent_review_already_in_flight(
    two_machine_config: Config,
) -> None:
    """#3161 review follow-up (blocking finding): the "not hypothetical"
    race — `dispatch_pending_reviews`'s bulk scan and `coord.auto_loop.
    run_for_fix_transition` can both reach this function for the same
    completed fix leg within one `coord notify` pass, before either has a
    terminal-verdict review to show for it (`has_approved_review`/
    `find_scoped_review_candidate` only see `review_verdict == "approve"`,
    so an in-flight review with `review_verdict=None` is invisible to them).
    A review already dispatched for the identical delta (same
    `review_of_assignment_id` as *prior_review*, dispatched after it) must
    make this call back off instead of dispatching a second one."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0,
    )
    # Already dispatched moments ago by the OTHER caller, in the same pass —
    # verdict still unset, so `find_scoped_review_candidate` doesn't see it
    # as a candidate, but it DOES cover the identical delta.
    in_flight_scoped_review = Assignment(
        machine_name="desktop", repo_name="api", issue_number=1,
        issue_title="[scoped-review] Fix the thing", assignment_id="scoped-inflight",
        type="review", status="running",
        review_of_assignment_id="w1",  # == prior.review_of_assignment_id
        dispatched_at=250.0,  # after prior_review's dispatched_at=100.0
        review_scoped=True,
    )
    board = Board(
        completed=[work, prior, ci_fix], active=[in_flight_scoped_review],
    )
    mq.save_queue([_scoped_entry()])

    def _boom(*a, **k):
        raise AssertionError(
            "must not fetch a diff/dispatch when an equivalent review is "
            "already in flight"
        )

    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, two_machine_config,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
        diff_fetcher=_boom,
    )
    assert result is None


def test_maybe_scoped_review_declines_when_claim_already_held(
    two_machine_config: Config,
) -> None:
    """#3161 review follow-up (blocking finding), dedupe mechanism 2: the
    atomic `claim_review_dispatch` this function now takes (keyed on
    `completed.assignment_id`, the same key `dispatch_review` claims for the
    same completed fix leg) serializes it against a concurrent
    `dispatch_review(completed, ...)` fallback attempt for the identical
    assignment — a held claim must short-circuit before any queue/board
    lookup runs."""
    from coord import merge_queue as mq
    from coord.state import claim_review_dispatch, release_review_dispatch_claim

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0,
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry()])

    assert claim_review_dispatch("cifix1") is True
    try:
        def _boom(*a, **k):
            raise AssertionError("must not touch the queue when the claim is held")

        result = maybe_scoped_review_for_completed_fix(
            ci_fix, board, two_machine_config,
            branch_sha_fetcher=_boom, branch_patch_id_fetcher=_boom, diff_fetcher=_boom,
        )
        assert result is None
    finally:
        release_review_dispatch_claim("cifix1")


def test_maybe_scoped_review_releases_claim_after_successful_dispatch(
    two_machine_config: Config,
) -> None:
    """The claim taken for the duration of this call must not be left held
    after a successful dispatch — it can't rely on the terminal-status
    release hook (the scoped review's own `review_of_assignment_id` is
    `prior_review`'s, not `completed.assignment_id`), so a subsequent
    legitimate claim attempt for the same completed assignment must succeed
    once this call has returned."""
    from coord import merge_queue as mq
    from coord.state import claim_review_dispatch, release_review_dispatch_claim

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    prior = _scoped_prior_review()
    ci_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", type="work",
        status="done", branch="issue-1-fix", review_of_assignment_id="w1",
        dispatched_at=200.0, test_state="passed",
    )
    board = Board(completed=[work, prior, ci_fix])
    mq.save_queue([_scoped_entry()])

    client = _FakeHTTPClient({"id": "scoped-mb"})
    result = maybe_scoped_review_for_completed_fix(
        ci_fix, board, two_machine_config,
        http_client=client,
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        branch_patch_id_fetcher=lambda repo, target, branch: "patchid-new",
    )
    assert result is not None

    # Claim was released — a fresh claim for the same completed assignment
    # succeeds rather than finding it permanently stranded.
    assert claim_review_dispatch("cifix1") is True
    release_review_dispatch_claim("cifix1")


# ── #916: composed regression for the full rebase-bounce handoff ───────────
#
# Each piece below (has_approved_review/scan_approved_reviews's patch-id
# discriminator, evaluate_smoke_verdict's own separate patch-id discriminator,
# merge_gate_failures' reason wording, find_scoped_review_candidate /
# only_conflict_fix_since_review's eligibility walk, dispatch_scoped_reviews_
# for_queue's selection+dispatch, and process()'s merge decision) already has
# dedicated unit tests. Nothing until now drove all of them in sequence
# against the SAME evolving board — exactly the seam #2814 named as this
# repo's actual defect surface: every component behaves as designed and the
# COMPOSITION still misbehaves.

def test_rebase_bounce_composed_regression_non_trivial(
    two_machine_config: Config,
) -> None:
    """#916 non-trivial path: a rebase that resolves a real conflict changes
    the branch's patch-id. Walk the whole handoff in order — approval voided,
    smoke independently stale, merge gate refuses naming the staleness,
    scoped review selected + dispatched, then a fresh approval + fresh smoke
    verdict on the rebased patch-id clears the gate and merges.
    """
    from tests.test_merge_queue import FakeGh

    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
        test_state="passed", test_head_sha="oldsha",
        test_patch_id="patchid-old", test_base_sha="main-sha",
    )
    prior_review = _scoped_prior_review()  # approve @ oldsha/patchid-old
    conflict_fix = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[conflict-fix] t", assignment_id="cf1", type="conflict-fix",
        status="done", review_of_assignment_id="w1", dispatched_at=200.0,
    )
    board = Board(completed=[work, prior_review, conflict_fix])

    entry = _scoped_entry()
    entry.branch_head_sha = "newsha"           # rebase moved the head
    entry.branch_patch_id = "patchid-new"      # conflict resolution changed content
    entry.target_branch_head_sha = "main-sha"  # base unchanged — isolates the content check

    # 1. has_approved_review: the prior approval is voided by the
    #    content-changing rebase (patch-id discriminator #1).
    assert mq.has_approved_review(entry, board) is False

    # 2. evaluate_smoke_verdict: independently stale — a SECOND, separately
    #    implemented patch-id discriminator must agree.
    smoke = mq.evaluate_smoke_verdict(entry, board)
    assert smoke.ok is False
    assert smoke.kind == mq.SMOKE_STALE

    # 3. the merge gate refuses, and the reason names the staleness rather
    #    than reporting a generic block.
    failures = mq.merge_gate_failures(entry, two_machine_config, board)
    blocked_gates = {f.gate for f in failures}
    assert "review" in blocked_gates
    assert "smoke" in blocked_gates
    smoke_failure = next(f for f in failures if f.gate == "smoke")
    assert "stale" in smoke_failure.reason.lower()

    events = mq.process([entry], FakeGh(), config=two_machine_config, board=board)
    assert not any(e.kind == "merged" for e in events)
    assert entry.state != mq.MERGED

    # 4. the ordinary reconcile()/coord notify polling path selects this
    #    exact entry and dispatches a review scoped to the rebase delta.
    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "scoped-916"}),
        diff_fetcher=_scoped_diff_fetcher,
        branch_sha_fetcher=lambda repo, branch: "newsha",
        patch_id_computer=lambda diff_text: "patchid-new",
    )
    assert len(dispatched) == 1
    scoped_review = dispatched[0]
    assert scoped_review.review_scoped is True
    assert scoped_review.review_of_assignment_id == "w1"
    assert scoped_review.review_scope_base_sha == "oldsha"
    assert scoped_review in board.active

    # 5. a fresh approval lands on the rebased patch-id (coord report-result,
    #    simulated the same way the file's other scoped-review tests do)
    #    and a fresh smoke verdict is recorded against the same rebased
    #    content — the gate reads clear and the entry merges.
    scoped_review.status = "done"
    scoped_review.review_verdict = "approve"
    assert scoped_review.review_head_sha == "newsha"
    assert scoped_review.review_patch_id == "patchid-new"

    work.test_head_sha = "newsha"
    work.test_patch_id = "patchid-new"

    assert mq.has_approved_review(entry, board) is True
    assert mq.evaluate_smoke_verdict(entry, board).ok is True
    assert mq.merge_gate_failures(entry, two_machine_config, board) == []

    events = mq.process([entry], FakeGh(), config=two_machine_config, board=board)
    assert any(e.kind == "merged" for e in events)
    assert entry.state == mq.MERGED


def test_rebase_bounce_composed_regression_trivial(
    two_machine_config: Config,
) -> None:
    """#916 trivial-path companion: a clean replay moves the SHA but not the
    patch-id. The approval and smoke verdict both survive, no scoped review
    is ever dispatched, and the entry merges straight through."""
    from tests.test_merge_queue import FakeGh

    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
        test_state="passed", test_head_sha="oldsha",
        test_patch_id="patchid-same", test_base_sha="main-sha",
    )
    review = _scoped_prior_review(review_patch_id="patchid-same")
    board = Board(completed=[work, review])

    entry = _scoped_entry()
    entry.branch_head_sha = "replayed-sha"     # SHA moved (clean rebase replay)
    entry.branch_patch_id = "patchid-same"     # content identical
    entry.target_branch_head_sha = "main-sha"  # base unchanged

    assert mq.has_approved_review(entry, board) is True
    assert mq.evaluate_smoke_verdict(entry, board).ok is True
    assert mq.merge_gate_failures(entry, two_machine_config, board) == []

    dispatched = dispatch_scoped_reviews_for_queue(
        board, two_machine_config,
        queue_items=[entry],
        http_client=_FakeHTTPClient({"id": "should-not-dispatch"}),
        diff_fetcher=_scoped_diff_fetcher,
    )
    assert dispatched == []  # nothing voided — nothing to scope a review around
    assert board.active == []

    events = mq.process([entry], FakeGh(), config=two_machine_config, board=board)
    assert any(e.kind == "merged" for e in events)
    assert entry.state == mq.MERGED


def test_find_scoped_review_candidate_picks_most_recently_dispatched_approval() -> None:
    """Non-blocking finding: when more than one approved review exists in
    the work chain, the most-recently-dispatched one should be picked as the
    diff base — not just the first one encountered while walking the
    (unsorted) completed+active pool."""
    from coord import merge_queue as mq

    work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1, issue_title="t",
        assignment_id="w1", type="work", status="done", branch="issue-1-fix",
    )
    older_review = _scoped_prior_review(
        assignment_id="rev-old", review_head_sha="sha-old",
        review_patch_id="patchid-old", dispatched_at=100.0,
    )
    newer_review = _scoped_prior_review(
        assignment_id="rev-new", review_head_sha="sha-new",
        review_patch_id="patchid-new", dispatched_at=300.0,
    )
    # Deliberately append the older one last, so a naive "first match while
    # walking the pool" bug would still (accidentally) get this right unless
    # we also test pool order — put newer_review first in the list to prove
    # the pick is by dispatched_at, not list position.
    board = Board(completed=[work, newer_review, older_review])
    entry = _scoped_entry()
    entry.branch_head_sha = "currentsha"
    entry.branch_patch_id = "patchid-current"

    candidate = mq.find_scoped_review_candidate(entry, board)
    assert candidate is not None
    assert candidate.assignment_id == "rev-new"


# ── _find_or_open_pr — PR body carries closing keyword (#287) ───────────────


def test_find_or_open_pr_body_includes_closes_keyword() -> None:
    """_find_or_open_pr must prepend 'Closes #{issue_number}' so GitHub
    auto-closes the linked issue when the PR is merged (#287).  Without
    it the issue stays stranded open and the coordinator brain keeps
    re-syncing it as state=open.
    """
    from coord.review import _find_or_open_pr
    import coord.github_ops as github_ops_mod

    captured: dict = {}

    def _fake_find_pr(repo_github, branch):
        return None  # no existing PR → trigger create_pr path

    def _fake_create_pr(repo_github, *, base, head, title, body):
        captured["body"] = body
        return {"number": 55, "url": "https://github.com/acme/api/pull/55", "existed": False}

    import unittest.mock as mock
    with (
        mock.patch.object(github_ops_mod, "find_pr_for_branch", _fake_find_pr),
        mock.patch.object(github_ops_mod, "create_pr", _fake_create_pr),
    ):
        result = _find_or_open_pr(
            "acme/api",
            branch="issue-42-fix",
            default_branch="main",
            issue_number=42,
            issue_title="Fix the login bug",
        )

    assert result is not None
    assert result["number"] == 55
    assert "Closes #42" in captured["body"]
    # The closing keyword must come at the very start so GitHub parses it.
    assert captured["body"].startswith("Closes #42\n\n")


def test_find_or_open_pr_uses_refs_for_mock_author() -> None:
    """#1077: a mock-author (Gate A) PR's issue_number is the milestone's
    tracking issue, not something this PR resolves — the body must use the
    non-closing 'Refs #N' so merging doesn't auto-close the tracking issue.
    """
    from coord.review import _find_or_open_pr
    import coord.github_ops as github_ops_mod

    captured: dict = {}

    def _fake_find_pr(repo_github, branch):
        return None

    def _fake_create_pr(repo_github, *, base, head, title, body):
        captured["body"] = body
        return {"number": 56, "url": "https://github.com/acme/api/pull/56", "existed": False}

    import unittest.mock as mock
    with (
        mock.patch.object(github_ops_mod, "find_pr_for_branch", _fake_find_pr),
        mock.patch.object(github_ops_mod, "create_pr", _fake_create_pr),
    ):
        result = _find_or_open_pr(
            "acme/api",
            branch="ms-33-gate-a",
            default_branch="main",
            issue_number=1041,
            issue_title="Milestone #33 tracking issue",
            assignment_type="mock-author",
        )

    assert result is not None
    assert captured["body"].startswith("Refs #1041\n\n")
    assert "Closes #1041" not in captured["body"]


def test_find_or_open_pr_uses_refs_when_worker_marks_issue_partial() -> None:
    """#3502: a `type="work"` PR (normally CLOSES_ISSUE_TYPES) must still
    get the non-closing `Refs #N` keyword when the worker's own
    `completion_summary` carries `ISSUE_RESOLUTION: partial` — merging it
    must not auto-close an issue the worker itself says is not resolved.
    """
    from coord.review import _find_or_open_pr
    import coord.github_ops as github_ops_mod

    captured: dict = {}

    def _fake_find_pr(repo_github, branch):
        return None

    def _fake_create_pr(repo_github, *, base, head, title, body):
        captured["body"] = body
        return {"number": 57, "url": "https://github.com/acme/api/pull/57", "existed": False}

    import unittest.mock as mock
    with (
        mock.patch.object(github_ops_mod, "find_pr_for_branch", _fake_find_pr),
        mock.patch.object(github_ops_mod, "create_pr", _fake_create_pr),
    ):
        result = _find_or_open_pr(
            "acme/api",
            branch="issue-42-fix",
            default_branch="main",
            issue_number=42,
            issue_title="Fix the login bug",
            assignment_type="work",
            completion_summary=(
                "### Summary\nFixed the symptom here.\n\n"
                "ISSUE_RESOLUTION: partial — root cause is in another repo, "
                "quadraui#999 now filed."
            ),
        )

    assert result is not None
    assert captured["body"].startswith("Refs #42\n\n")
    assert "Closes #42" not in captured["body"]


def test_find_or_open_pr_uses_closes_when_completion_summary_absent() -> None:
    """Unchanged pre-#3502 behaviour: no `completion_summary` at all still
    reads as `resolved`."""
    from coord.review import _find_or_open_pr
    import coord.github_ops as github_ops_mod

    captured: dict = {}

    def _fake_find_pr(repo_github, branch):
        return None

    def _fake_create_pr(repo_github, *, base, head, title, body):
        captured["body"] = body
        return {"number": 58, "url": "https://github.com/acme/api/pull/58", "existed": False}

    import unittest.mock as mock
    with (
        mock.patch.object(github_ops_mod, "find_pr_for_branch", _fake_find_pr),
        mock.patch.object(github_ops_mod, "create_pr", _fake_create_pr),
    ):
        result = _find_or_open_pr(
            "acme/api",
            branch="issue-43-fix",
            default_branch="main",
            issue_number=43,
            issue_title="Fix another bug",
            assignment_type="work",
        )

    assert result is not None
    assert captured["body"].startswith("Closes #43\n\n")


def test_dispatch_review_passes_assignment_type_to_pr_lookup(
    two_machine_config: Config,
) -> None:
    """#1077: dispatch_review must forward the completed assignment's type
    so pr_lookup (``_find_or_open_pr``) can decide the Closes-vs-Refs
    keyword — otherwise a mock-author PR's body would always default to the
    closing form and merging it would wrongly close the tracking issue."""
    board = Board()
    captured: dict = {}
    completed = replace(
        _completed_assignment(),
        type="mock-author",
        assignment_id="ga-1",
        branch="ms-33-gate-a",
        issue_number=1041,
    )
    client = _FakeHTTPClient({"id": "review-id-ga"})

    def _pr_lookup(repo_github, **kw):
        captured.update(kw)
        return {"number": 1, "url": "u", "existed": True}

    dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "# Project rules\n",
        issue_body_fetcher=lambda repo, num: "issue body text",
        now=123.0,
        remote_branch_checker=lambda repo, branch: True,
    )

    assert captured.get("assignment_type") == "mock-author"


# ── open_pr_for_completed_work / dispatch_pending_pr_opens (#2844) ──────────
#
# #2844: the PR used to open at review-dispatch time — after the ~20-minute
# smoke leg finished — serialising CI onto the end of the pipeline instead of
# overlapping it. These cover the new early-open path that fires the moment
# a work leg pushes its branch.


def test_open_pr_for_completed_work_opens_immediately_after_work_done(
    two_machine_config: Config,
) -> None:
    """A `status="done"` work row with a branch gets its PR opened right
    away — not gated on any test/review state — and the URL is cached on
    the assignment."""
    from coord.review import open_pr_for_completed_work

    completed = _completed_assignment()
    calls: list[dict] = []

    def _pr_lookup(repo_github, **kw):
        calls.append(kw)
        return {"number": 7, "url": "https://github.com/acme/api/pull/7", "existed": False}

    pr = open_pr_for_completed_work(
        completed, two_machine_config,
        pr_lookup=_pr_lookup,
        commits_ahead_checker=lambda repo, base, branch: 3,
    )

    assert pr == {"number": 7, "url": "https://github.com/acme/api/pull/7", "existed": False}
    assert completed.pr_url == "https://github.com/acme/api/pull/7"
    assert len(calls) == 1
    assert calls[0]["branch"] == "issue-1-fix"
    assert calls[0]["assignment_type"] == "work"


def test_open_pr_for_completed_work_skips_zero_commit_branch(
    two_machine_config: Config,
) -> None:
    """#1534's zero-commit gate applies to the early open too — an empty
    branch must never get a PR, early or late."""
    from coord.review import open_pr_for_completed_work

    completed = _completed_assignment()
    calls: list[dict] = []

    def _pr_lookup(repo_github, **kw):
        calls.append(kw)
        return {"number": 7, "url": "u", "existed": False}

    pr = open_pr_for_completed_work(
        completed, two_machine_config,
        pr_lookup=_pr_lookup,
        commits_ahead_checker=lambda repo, base, branch: 0,
    )

    assert pr is None
    assert completed.pr_url is None
    assert calls == []


def test_dispatch_pending_pr_opens_opens_for_done_work_with_branch(
    two_machine_config: Config,
) -> None:
    """The bulk pass finds every eligible done/work-like/branched row and
    opens (or finds) a PR for each, recording pr_url on the row."""
    from coord.review import dispatch_pending_pr_opens

    completed = _completed_assignment()
    board = Board(completed=[completed])

    def _pr_lookup(repo_github, **kw):
        return {"number": 9, "url": "https://github.com/acme/api/pull/9", "existed": False}

    opened = dispatch_pending_pr_opens(
        board, two_machine_config,
        pr_lookup=_pr_lookup,
        commits_ahead_checker=lambda repo, base, branch: 1,
    )

    assert opened == [completed]
    assert completed.pr_url == "https://github.com/acme/api/pull/9"


def test_dispatch_pending_pr_opens_skips_rows_that_already_have_a_pr(
    two_machine_config: Config,
) -> None:
    """A row that already carries pr_url is skipped — no redundant lookup."""
    from coord.review import dispatch_pending_pr_opens

    completed = replace(_completed_assignment(), pr_url="https://github.com/acme/api/pull/1")
    board = Board(completed=[completed])
    calls = {"n": 0}

    def _pr_lookup(repo_github, **kw):
        calls["n"] += 1
        return {"number": 1, "url": "u", "existed": True}

    opened = dispatch_pending_pr_opens(board, two_machine_config, pr_lookup=_pr_lookup)

    assert opened == []
    assert calls["n"] == 0


def test_dispatch_pending_pr_opens_skips_failed_and_non_done_rows(
    two_machine_config: Config,
) -> None:
    """A failed work leg must never get an early-opened orphan PR (#2844's
    'failed work legs' requirement) — only status='done' rows qualify."""
    from coord.review import dispatch_pending_pr_opens

    failed = replace(_completed_assignment(), status="failed")
    running_like = replace(_completed_assignment(), status="running")
    no_branch = replace(_completed_assignment(), branch=None)
    board = Board(completed=[failed, running_like, no_branch])
    calls = {"n": 0}

    def _pr_lookup(repo_github, **kw):
        calls["n"] += 1
        return {"number": 1, "url": "u", "existed": True}

    opened = dispatch_pending_pr_opens(board, two_machine_config, pr_lookup=_pr_lookup)

    assert opened == []
    assert calls["n"] == 0


def test_dispatch_pending_pr_opens_skips_terminal_rows(
    two_machine_config: Config, monkeypatch,
) -> None:
    """#522-style chokepoint: never open a PR for work GitHub already
    considers finished (issue closed / PR merged)."""
    from coord.review import dispatch_pending_pr_opens

    monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)
    completed = _completed_assignment()
    board = Board(completed=[completed])
    calls = {"n": 0}

    def _pr_lookup(repo_github, **kw):
        calls["n"] += 1
        return {"number": 1, "url": "u", "existed": True}

    opened = dispatch_pending_pr_opens(board, two_machine_config, pr_lookup=_pr_lookup)

    assert opened == []
    assert calls["n"] == 0


def test_dispatch_pending_pr_opens_off_when_reviews_disabled(repo: Repo) -> None:
    """Gated on reviews.enabled/auto_dispatch — this path exists purely to
    feed dispatch_review's own PR lookup earlier, so it's a no-op when
    reviews are off entirely."""
    from coord.review import dispatch_pending_pr_opens

    cfg = Config(
        repos=[repo],
        machines=[],
        reviews=ReviewsConfig(enabled=False, auto_dispatch=False),
    )
    completed = _completed_assignment()
    board = Board(completed=[completed])
    calls = {"n": 0}

    def _pr_lookup(repo_github, **kw):
        calls["n"] += 1
        return {"number": 1, "url": "u", "existed": True}

    opened = dispatch_pending_pr_opens(board, cfg, pr_lookup=_pr_lookup)

    assert opened == []
    assert calls["n"] == 0


def test_dispatch_pending_pr_opens_is_idempotent_with_dispatch_review(
    two_machine_config: Config,
) -> None:
    """Opening early and then reaching dispatch_review later must not create
    a second PR — both look the branch up fresh and get the same one back."""
    from coord.review import dispatch_pending_pr_opens

    completed = replace(_completed_assignment(), review_state="pending")
    board = Board(completed=[completed])
    create_calls = {"n": 0}

    def _find_or_create(repo_github, **kw):
        # Simulate GitHub: first call creates, every later call finds it.
        create_calls["n"] += 1
        existed = create_calls["n"] > 1
        return {"number": 123, "url": "https://github.com/acme/api/pull/123", "existed": existed}

    opened = dispatch_pending_pr_opens(
        board, two_machine_config, pr_lookup=_find_or_create,
    )
    assert opened == [completed]
    assert create_calls["n"] == 1

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "review-id-late"}),
        pr_lookup=_find_or_create,
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert create_calls["n"] == 2, "dispatch_review must reuse the same PR, not create a new one"


# ── Reviewer system prompt ──────────────────────────────────────────────────


def test_reviewer_system_prompt_does_not_allow_gh_commands() -> None:
    """Workers must not call gh — coordinator posts the review for them."""
    assert "gh pr review" not in REVIEWER_SYSTEM_PROMPT
    assert "NOT allowed to run any `gh` commands" in REVIEWER_SYSTEM_PROMPT


def test_reviewer_system_prompt_instructs_structured_output() -> None:
    assert "REVIEW_VERDICT:" in REVIEWER_SYSTEM_PROMPT
    assert "REVIEW_BODY:" in REVIEWER_SYSTEM_PROMPT
    assert "END_REVIEW" in REVIEWER_SYSTEM_PROMPT


def test_reviewer_system_prompt_instructs_report_result_as_required_primary() -> None:
    """#1457: `report-result` never appeared in REVIEWER_SYSTEM_PROMPT — the
    only verdict-recording instruction the agent actually reads was "print
    the REVIEW_VERDICT block", even though the #606 PATH-fix (coord/
    interactive.py:_with_coord_on_path) exists specifically to make `coord
    report-result` reachable and calls it the reviewer's "PREFERRED
    self-report path". The prompt must now instruct the agent to run
    `coord report-result` (keyed off `$COORD_ASSIGNMENT_ID`) BEFORE printing
    the REVIEW_VERDICT block, with the block kept as a REQUIRED backup, not
    an optional one."""
    assert "coord report-result" in REVIEWER_SYSTEM_PROMPT
    assert "COORD_ASSIGNMENT_ID" in REVIEWER_SYSTEM_PROMPT
    assert "belt and braces" in REVIEWER_SYSTEM_PROMPT
    # The block stays REQUIRED — it is not downgraded now that report-result
    # is also asked for.
    assert "REQUIRED" in REVIEWER_SYSTEM_PROMPT


def test_reviewer_system_prompt_states_end_review_as_hard_requirement() -> None:
    """#1427: 4% of emitted verdicts omitted `END_REVIEW` — a reviewer that
    writes a complete, correct review and simply stops has its verdict
    silently dropped (both measured occurrences were `approve`, the worst
    shape: nothing is wrong and nothing says so). The prompt previously
    showed `END_REVIEW` only inside a format example; it must also state,
    as an explicit instruction (not just example text), that the terminator
    is mandatory and that an otherwise-complete review without it is
    discarded — the actual failure mode being a model that finishes its
    prose and stops one line early."""
    assert "HARD REQUIREMENT" in REVIEWER_SYSTEM_PROMPT
    assert "discarded in its entirety" in REVIEWER_SYSTEM_PROMPT
    assert "last line" in REVIEWER_SYSTEM_PROMPT.lower()


def test_reviewer_system_prompt_forbids_running_the_test_suite() -> None:
    """A reviewer reads the diff; it must NOT run the test suite. Running it
    on a headless GUI project (e.g. vimcode) hangs the session, and build/test
    is the separate pre-merge smoke gate's job. Regression for that hang."""
    assert "DO NOT run the project's test suite" in REVIEWER_SYSTEM_PROMPT
    # the old mandate must be gone
    assert "Run the test suite" not in REVIEWER_SYSTEM_PROMPT
    assert "allowed to run the project's test suite" not in REVIEWER_SYSTEM_PROMPT


# ── Briefing: structured output instructions ────────────────────────────────


def test_briefing_does_not_contain_gh_pr_review_command() -> None:
    """The briefing must not tell the reviewer to call gh pr review."""
    briefing = build_review_briefing(
        pr_number=42,
        pr_url="https://github.com/acme/api/pull/42",
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Fix login",
        issue_body="",
        branch="issue-7-fix-login",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True),
        repo_claude_md=None,
    )
    assert "gh pr review" not in briefing


def test_briefing_contains_structured_output_instructions() -> None:
    """The briefing must contain the REVIEW_VERDICT / REVIEW_BODY / END_REVIEW instructions."""
    briefing = build_review_briefing(
        pr_number=42,
        pr_url=None,
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Fix login",
        issue_body="",
        branch="issue-7",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True),
        repo_claude_md=None,
    )
    assert "REVIEW_VERDICT: approve" in briefing
    assert "REVIEW_BODY:" in briefing
    assert "END_REVIEW" in briefing
    assert "do NOT run any `gh` commands" in briefing


def test_briefing_forbids_markdown_decoration_on_markers() -> None:
    """#1346: the briefing must state the marker lines are a machine contract.

    The block is shown inside a Markdown briefing whose body placeholder
    invites Markdown, and reviewers duly emitted
    `**REVIEW_VERDICT: request-changes**` — a complete review the parser
    rejected. PR #1347 made the parser tolerant; this is the other half, at
    the source. The negative example is the part that actually stops the
    drift, so assert it is present verbatim.
    """
    briefing = build_review_briefing(
        pr_number=42,
        pr_url=None,
        repo_github="acme/api",
        repo_name="api",
        issue_number=7,
        issue_title="Fix login",
        issue_body="",
        branch="issue-7",
        worker_machine="laptop",
        same_as_worker=False,
        reviews_cfg=ReviewsConfig(enabled=True),
        repo_claude_md=None,
    )
    assert "`**REVIEW_VERDICT: request-changes**` is WRONG" in briefing
    assert "no `**bold**`" in briefing
    # The BODY must stay explicitly Markdown-friendly — the constraint is on
    # the marker lines only, and over-reading it would cost review quality.
    assert "may be Markdown" in briefing


# ── parse_review_from_log ───────────────────────────────────────────────────


def _write_plain_log(path: Path, content: str) -> Path:
    """Write a plain-text log file."""
    path.write_text(content, encoding="utf-8")
    return path


def _write_stream_json_log(path: Path, assistant_texts: list[str]) -> Path:
    """Write a stream-json format log with assistant messages."""
    lines = []
    for text in assistant_texts:
        event = {
            "type": "assistant",
            "message": {
                "content": [{"type": "text", "text": text}]
            }
        }
        lines.append(json.dumps(event))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestParseReviewFromLog:
    def test_plain_text_approve(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
I reviewed the diff carefully.

REVIEW_VERDICT: approve
REVIEW_BODY:
The implementation looks correct. Tests pass.
No CLAUDE.md violations found.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "approve"
        assert "Tests pass." in result.body

    def test_plain_text_request_changes(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: request-changes
REVIEW_BODY:
## Issues found

- `src/auth.py:42` — missing input validation
- Tests do not cover the error path
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "missing input validation" in result.body

    def test_plain_text_last_block_wins(self, tmp_path: Path) -> None:
        """When multiple blocks exist, the last one is used."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: approve
REVIEW_BODY:
First pass — looks OK.
END_REVIEW

Actually I missed something...

REVIEW_VERDICT: request-changes
REVIEW_BODY:
Found a critical bug at line 42.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "critical bug" in result.body

    def test_plain_text_no_review_body_marker(self, tmp_path: Path) -> None:
        """#608: reviewer omits the `REVIEW_BODY:` line and writes Markdown
        findings directly after the verdict. The body must still be captured
        (this is the exact shape that stranded the #607 review)."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: request-changes

#### 1. Out-of-scope removal

`tui/src/app.rs` deletes `session_pane_live`.

**Must be restored.**

### Fix instructions

Revert the out-of-scope removals.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "session_pane_live" in result.body
        assert "Fix instructions" in result.body
        # The optional marker must not leak into the captured body.
        assert "REVIEW_BODY:" not in result.body

    def test_stream_json_no_review_body_marker(self, tmp_path: Path) -> None:
        """#608: same markers-only shape, but in stream-json transcript form."""
        log = tmp_path / "review.log"
        _write_stream_json_log(log, [
            "Reviewing the diff...",
            "REVIEW_VERDICT: request-changes\n\n## Findings\n\nBug at auth.py:10.\nEND_REVIEW",
        ])
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "Bug at auth.py:10." in result.body

    def test_markdown_bolded_markers(self, tmp_path: Path) -> None:
        """#1346: the reviewer wraps the markers in Markdown emphasis.

        This is the exact shape that dropped the #873 review: a complete,
        correct block with a valid `END_REVIEW` terminator, but written as
        `**REVIEW_VERDICT: request-changes**` / `**REVIEW_BODY:**`. The single
        pair of trailing asterisks made the whole block unparseable, so the
        verdict never reached the board and the operator got a blank prompt.
        """
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
Now I have everything needed. Let me finalize the review.

**REVIEW_VERDICT: request-changes**

**REVIEW_BODY:**

## Summary

Solid implementation, but one blocking bug.

## Blocking

### 1. `repo_name` stored inconsistently

`coord/state.py:3290` uses the slug on one path and the config key on the
other, so the mirror is not queryable.

END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert result.body.startswith("## Summary")
        assert "repo_name` stored inconsistently" in result.body
        # Neither marker may leak into the captured body.
        assert "REVIEW_BODY" not in result.body
        assert "END_REVIEW" not in result.body

    def test_markdown_bolded_verdict_value_only(self, tmp_path: Path) -> None:
        """#1346: emphasis around the value alone, markers left bare."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: **approve**
REVIEW_BODY:
Clean diff, tests pass.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "approve"
        assert result.body == "Clean diff, tests pass."

    def test_markdown_decorated_markers_stream_json(self, tmp_path: Path) -> None:
        """#1346: bolded markers in transcript (stream-json) form — the path the
        #606 transcript-floor actually reads for a human-attended review."""
        log = tmp_path / "review.log"
        _write_stream_json_log(log, [
            "Reading the diff...",
            "**REVIEW_VERDICT: request-changes**\n\n"
            "**REVIEW_BODY:**\n\n"
            "## Blocking\n\n- `auth.py:42` — missing validation\n\n"
            "**END_REVIEW**",
        ])
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "missing validation" in result.body
        assert "REVIEW_VERDICT" not in result.body

    def test_markdown_heading_and_code_span_markers(self, tmp_path: Path) -> None:
        """#1346: heading / code-span decoration is tolerated too."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
## REVIEW_VERDICT: request-changes
`REVIEW_BODY:`
Blocker at `cli.py:10`.
## END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert result.body == "Blocker at `cli.py:10`."

    def test_decoration_tolerance_still_requires_terminator(
        self, tmp_path: Path
    ) -> None:
        """#1346 must not widen what counts as a review: a decorated verdict
        line in prose with no `END_REVIEW` terminator is still not a review."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
I'll finish by emitting **REVIEW_VERDICT: approve** once I'm done reading,
but I still have three files to go.
""")
        assert parse_review_from_log(log) is None

    def test_complete_body_without_terminator_returns_none(
        self, tmp_path: Path
    ) -> None:
        """#1427 canonical specimen (efc198d6475a.log): a COMPLETE, correct
        `REVIEW_VERDICT: approve` + `REVIEW_BODY:` that ends its prose
        naturally and simply stops — no `END_REVIEW` anywhere. This is a
        different shape from `test_decoration_tolerance_still_requires_terminator`
        above (mid-sentence prose that never reached a verdict format at all):
        here the reviewer wrote a full, well-formed review and only omitted
        the four-character terminator. Both must be rejected identically —
        refusing an unterminated block is correct, because there is no way to
        distinguish "finished, forgot the terminator" from "truncated
        mid-body" without it. Recording either as authoritative would be
        worse than recording neither."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: approve
REVIEW_BODY:

Reviewed the diff against the checklist. Tests cover the new code path,
error handling matches project conventions, and the change stays within
the files listed in the issue.

No test-coverage gaps, scope violations, or security issues found. Approving.
""")
        assert parse_review_from_log(log) is None

    def test_last_block_wins_without_marker(self, tmp_path: Path) -> None:
        """The optional-marker change must not break 'last block wins' when
        neither block uses the `REVIEW_BODY:` header."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: approve
First pass looks fine.
END_REVIEW

On reflection:

REVIEW_VERDICT: request-changes
Found a blocker at line 42.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "blocker at line 42" in result.body
        assert "First pass" not in result.body

    def test_stream_json_approve(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_stream_json_log(log, [
            "I'm reading the diff now...",
            "The tests look good.\n\nREVIEW_VERDICT: approve\nREVIEW_BODY:\nLGTM — clean diff, tests pass.\nEND_REVIEW",
        ])
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "approve"
        assert "LGTM" in result.body

    def test_stream_json_request_changes(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_stream_json_log(log, [
            "Let me check the diff...",
            "REVIEW_VERDICT: request-changes\nREVIEW_BODY:\nSecurity issue at auth.py:10.\nEND_REVIEW",
        ])
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "Security issue" in result.body

    def test_stream_json_last_assistant_message_wins(self, tmp_path: Path) -> None:
        """The last assistant message containing the block is used."""
        log = tmp_path / "review.log"
        _write_stream_json_log(log, [
            "REVIEW_VERDICT: approve\nREVIEW_BODY:\nInitially approved.\nEND_REVIEW",
            "Wait, I found a bug.\nREVIEW_VERDICT: request-changes\nREVIEW_BODY:\nBug at line 7.\nEND_REVIEW",
        ])
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "Bug at line 7" in result.body

    def test_strict_parse_decodes_stream_json_when_heuristic_misses(
        self, tmp_path: Path
    ) -> None:
        """#1348 round 3 regression, shaped after the real failing log
        (``~/.coord/logs/efc198d6475a.log``).

        Round 2 (a3f9454) fixed ``detect_unparsed_review_marker`` — the
        DIAGNOSTIC — to decode NDJSON before matching. But that diagnostic
        only ever runs after the STRICT parser (``parse_review_from_log`` /
        ``_parse_review_text``) has already returned ``None``, and on the
        real log the strict parser was the one dropping a perfectly
        well-formed ``REVIEW_VERDICT: approve ... END_REVIEW`` block.

        Root cause: a real reviewer log can carry a first physical line that
        is neither blank, nor a ``#``-prefixed agent header, nor JSON (e.g.
        CLI startup banner text) before the actual
        ``--output-format stream-json`` NDJSON stream begins.
        ``is_stream_json`` only inspects that first non-blank/non-comment
        line, so it reports ``False`` for a log that is otherwise entirely
        legitimate NDJSON — and ``parse_review_from_log`` then fell back to
        matching ``_REVIEW_BLOCK_RE`` against the RAW, undecoded file text,
        where every real newline inside the reviewer's message is stored as
        the literal two-character escape ``\\n`` (correct JSON encoding),
        which ``[\\r\\n]+`` can never match unescaped.

        The fix (this commit) makes ``_parse_review_text`` run
        ``_decode_transcript_for_diagnostic`` before ``_REVIEW_BLOCK_RE``
        regardless of which branch called it, so this no longer depends on
        ``is_stream_json`` guessing right. The grammar itself is unchanged:
        ``END_REVIEW`` is still mandatory and the LAST match still wins — a
        non-JSON ``# argv=...`` header line embedding the reviewer's own
        system-prompt TEMPLATE (which contains the literal placeholder
        ``REVIEW_VERDICT: approve ... <your full review text in markdown>
        ... END_REVIEW``) must never leak through as the reported verdict.
        """
        from coord.worker_events import is_stream_json

        real_review_text = (
            "Reviewing the diff now.\n\n"
            "REVIEW_VERDICT: approve\n"
            "REVIEW_BODY:\n"
            "Clean diff, tests pass, no CLAUDE.md violations. This closes #1400.\n"
            "END_REVIEW"
        )
        event = {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": real_review_text}]},
        }
        header_argv = (
            "claude -p --output-format stream-json --system-prompt "
            + REVIEWER_SYSTEM_PROMPT.replace("\n", "\\n")
            + " --model sonnet"
        )
        log_text = (
            "Claude Code v1.2.3 starting up...\n"  # non-JSON, non-comment preamble
            f"# agent=elitebook repo=coord issue=#1400 argv={header_argv}\n"
            + json.dumps(event)
            + "\n"
        )
        log = tmp_path / "review.log"
        log.write_text(log_text, encoding="utf-8")

        # Confirm the premise: is_stream_json's heuristic really does miss
        # this shape, so this test fails loudly (not silently) if that
        # heuristic is ever changed to no longer reproduce the bug.
        assert is_stream_json(log) is False

        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "approve"
        assert "This closes #1400" in result.body
        assert "<your full review text in markdown>" not in result.body

    def test_not_found_returns_none(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_plain_log(log, "I reviewed the diff. It looks fine.\n")
        result = parse_review_from_log(log)
        assert result is None

    def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        result = parse_review_from_log(tmp_path / "nonexistent.log")
        assert result is None

    def test_stream_json_no_review_block_returns_none(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_stream_json_log(log, [
            "I read the diff.",
            "The code looks okay but I forgot to output my verdict.",
        ])
        result = parse_review_from_log(log)
        assert result is None

    def test_case_insensitive_verdict(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: Approve
REVIEW_BODY:
Looks good to me.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "approve"  # normalised to lowercase

    def test_multiline_body_preserved(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        body_text = "## Summary\n\nLine 1.\nLine 2.\n\n### Details\n\n- Point A\n- Point B"
        _write_plain_log(log, f"REVIEW_VERDICT: request-changes\nREVIEW_BODY:\n{body_text}\nEND_REVIEW\n")
        result = parse_review_from_log(log)
        assert result is not None
        assert "Line 1." in result.body
        assert "Point B" in result.body

    def test_pass_alias_maps_to_approve(self, tmp_path: Path) -> None:
        """PASS is accepted as an alias for approve."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: PASS
REVIEW_BODY:
All checks pass. Clean diff.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "approve"
        assert "All checks pass." in result.body

    def test_fail_alias_maps_to_request_changes(self, tmp_path: Path) -> None:
        """FAIL is accepted as an alias for request-changes."""
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: FAIL
REVIEW_BODY:
Security issue at auth.py:10.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"
        assert "Security issue" in result.body

    def test_pass_alias_case_insensitive(self, tmp_path: Path) -> None:
        """'pass' in any case is normalized to 'approve'."""
        log = tmp_path / "review.log"
        _write_plain_log(log, "REVIEW_VERDICT: Pass\nREVIEW_BODY:\nOK.\nEND_REVIEW\n")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "approve"

    def test_fail_alias_case_insensitive(self, tmp_path: Path) -> None:
        """'fail' in any case is normalized to 'request-changes'."""
        log = tmp_path / "review.log"
        _write_plain_log(log, "REVIEW_VERDICT: Fail\nREVIEW_BODY:\nProblems found.\nEND_REVIEW\n")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "request-changes"


class TestReviewFindingsIssueResolution:
    """#3502: `ReviewFindings.issue_resolution`, parsed via
    `coord.models.parse_issue_resolution` from the SAME `body` capture
    every other review consumer reads — one parser, used by both the
    worker-side (`completion_summary`) and reviewer-side (`body`) callers,
    so the two can never disagree about what the marker means."""

    def test_reviewer_marks_partial_inside_body(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: approve
REVIEW_BODY:
ISSUE_RESOLUTION: partial — root cause is a quadraui gap, quadraui#999 \
now filed, must land before this closes.

## Blocking findings
None.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.verdict == "approve"
        assert result.issue_resolution.value == "partial"
        assert "quadraui#999" in result.issue_resolution.reason

    def test_reviewer_marks_investigation(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: approve
REVIEW_BODY:
ISSUE_RESOLUTION: investigation — only ruled out one hypothesis, bug \
still reproducible.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.issue_resolution.value == "investigation"

    def test_absent_marker_defaults_to_resolved(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: approve
REVIEW_BODY:
Looks great, ships the fix.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.issue_resolution.value == "resolved"
        assert result.issue_resolution.reason == ""

    def test_malformed_marker_defaults_to_resolved(self, tmp_path: Path) -> None:
        log = tmp_path / "review.log"
        _write_plain_log(log, """\
REVIEW_VERDICT: approve
REVIEW_BODY:
ISSUE_RESOLUTION: not-a-real-value — nonsense.
END_REVIEW
""")
        result = parse_review_from_log(log)
        assert result is not None
        assert result.issue_resolution.value == "resolved"


class TestFetchReviewFindingsFromGithubMany:
    """#3966: the batched form of `fetch_review_findings_from_github` —
    one `get_issue_comments` fetch covering every requested assignment id,
    instead of one fetch per id (the cost a multi-round review-chain fold
    would otherwise pay on every merge-queue tick)."""

    def test_single_fetch_covers_every_requested_assignment(self) -> None:
        from unittest.mock import patch

        from coord.comments import format_findings_block

        comments = [
            {"body": format_findings_block("rev-1", "request-changes", "First round.")},
            {"body": format_findings_block("rev-2", "approve", "Second round.")},
        ]
        with patch(
            "coord.github_ops.get_issue_comments", return_value=comments
        ) as mock_fetch:
            result = fetch_review_findings_from_github_many(
                "acme/api", 42, ["rev-1", "rev-2", "rev-missing"]
            )

        mock_fetch.assert_called_once_with("acme/api", 42)
        assert set(result) == {"rev-1", "rev-2"}
        assert result["rev-1"].verdict == "request-changes"
        assert result["rev-1"].body == "First round."
        assert result["rev-2"].verdict == "approve"
        assert result["rev-2"].body == "Second round."

    def test_empty_assignment_ids_skips_the_fetch(self) -> None:
        from unittest.mock import patch

        with patch("coord.github_ops.get_issue_comments") as mock_fetch:
            result = fetch_review_findings_from_github_many("acme/api", 42, [])
        mock_fetch.assert_not_called()
        assert result == {}

    def test_fetch_failure_returns_empty_dict(self) -> None:
        from unittest.mock import patch

        with patch(
            "coord.github_ops.get_issue_comments",
            side_effect=RuntimeError("gh timed out"),
        ):
            result = fetch_review_findings_from_github_many(
                "acme/api", 42, ["rev-1"]
            )
        assert result == {}


class TestParseReviewFromAgent:
    """Cover the HTTP-fetch path used when the worker's log file lives on a
    remote agent and notify can't open it directly.
    """

    def test_fetches_log_via_agent_and_parses_verdict(self, monkeypatch) -> None:
        """Plain-text log served by the agent → verdict extracted."""
        from coord.review import parse_review_from_agent

        body = (
            "REVIEW_VERDICT: approve\n"
            "REVIEW_BODY:\n"
            "Diff looks clean.\n"
            "END_REVIEW\n"
        )

        class FakeResponse:
            text = body
            def raise_for_status(self): pass

        def fake_get(url, timeout):
            assert url == "http://elitebook:7433/logs/abc123"
            return FakeResponse()

        monkeypatch.setattr("coord.review.httpx.get", fake_get)
        result = parse_review_from_agent("elitebook", "abc123")
        assert result is not None
        assert result.verdict == "approve"
        assert "Diff looks clean" in result.body

    def test_stream_json_log_from_agent(self, monkeypatch) -> None:
        """Stream-json log fetched over HTTP → verdict still extracted."""
        from coord.review import parse_review_from_agent
        import json

        assistant_text = (
            "Reviewing...\n\n"
            "REVIEW_VERDICT: request-changes\n"
            "REVIEW_BODY:\n"
            "Missing test coverage on the auth path.\n"
            "END_REVIEW"
        )
        body = (
            json.dumps({
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": assistant_text}]},
            }) + "\n"
        )

        class FakeResponse:
            text = body
            def raise_for_status(self): pass

        def fake_get(url, timeout):
            return FakeResponse()

        monkeypatch.setattr("coord.review.httpx.get", fake_get)
        result = parse_review_from_agent("dellserver", "xyz789")
        assert result is not None
        assert result.verdict == "request-changes"
        assert "Missing test coverage" in result.body

    def test_returns_none_on_http_error(self, monkeypatch) -> None:
        """Agent unreachable → None (caller falls back gracefully)."""
        from coord.review import parse_review_from_agent
        import httpx

        def fake_get(url, timeout):
            raise httpx.ConnectError("connection refused")

        monkeypatch.setattr("coord.review.httpx.get", fake_get)
        assert parse_review_from_agent("offline-host", "any") is None

    def test_returns_none_on_empty_log(self, monkeypatch) -> None:
        """Agent returns an empty body → None."""
        from coord.review import parse_review_from_agent

        class FakeResponse:
            text = ""
            def raise_for_status(self): pass

        monkeypatch.setattr("coord.review.httpx.get", lambda *a, **kw: FakeResponse())
        assert parse_review_from_agent("any-host", "any") is None


# ── #248: machine-readable review header ────────────────────────────────────


class TestReviewHeader:
    """Coverage for format_review_header / parse_review_header /
    estimate_review_counts — the helpers that let the coordinator embed
    a verdict + counts in posted review bodies so the TUI / coordinator
    session can surface them without re-ingesting prose."""

    def test_format_header_carries_verdict_only_by_default(self) -> None:
        from coord.review import format_review_header
        out = format_review_header(verdict="approve")
        assert out == "<!-- coord:review verdict=approve -->"

    def test_format_header_emits_all_provided_tokens(self) -> None:
        from coord.review import format_review_header
        out = format_review_header(
            verdict="request-changes",
            reviewer_machine="elitebook",
            assignment_id="144ffa027a31",
            blocking=2,
            nonblocking=5,
            nits=2,
        )
        # Order is stable and counts come before identity fields, matching
        # the example in #248's issue body.
        assert (
            out
            == "<!-- coord:review verdict=request-changes blocking=2 "
            "nonblocking=5 nits=2 reviewer=elitebook "
            "assignment=144ffa027a31 -->"
        )

    def test_parse_header_round_trips(self) -> None:
        from coord.review import format_review_header, parse_review_header
        header = format_review_header(
            verdict="approve",
            reviewer_machine="precision",
            assignment_id="abc123",
            blocking=0,
            nonblocking=3,
            nits=1,
        )
        parsed = parse_review_header(header)
        assert parsed == {
            "verdict": "approve",
            "blocking": 0,
            "nonblocking": 3,
            "nits": 1,
            "reviewer": "precision",
            "assignment": "abc123",
        }

    def test_parse_header_from_full_body(self) -> None:
        """The parser must find the header even when it's followed by
        a full prose body — that's the normal case after the coordinator
        prepends it to findings.body."""
        from coord.review import parse_review_header
        body = (
            "<!-- coord:review verdict=approve blocking=0 reviewer=dellserver -->\n"
            "\n"
            "## Review Complete — ✅ Approved\n"
            "\n"
            "Looks good — all tests pass and the diff stays in scope.\n"
        )
        parsed = parse_review_header(body)
        assert parsed is not None
        assert parsed["verdict"] == "approve"
        assert parsed["blocking"] == 0
        assert parsed["reviewer"] == "dellserver"

    def test_parse_returns_none_when_header_missing(self) -> None:
        from coord.review import parse_review_header
        assert parse_review_header("## Review\n\nLooks fine.") is None

    def test_parse_returns_none_when_verdict_missing(self) -> None:
        """A coord:review HTML comment without a verdict is invalid —
        the parser refuses to return a partial result."""
        from coord.review import parse_review_header
        assert parse_review_header("<!-- coord:review reviewer=x -->") is None

    def test_parse_ignores_unknown_tokens(self) -> None:
        from coord.review import parse_review_header
        parsed = parse_review_header(
            "<!-- coord:review verdict=approve future-token=hello extra=42 -->"
        )
        assert parsed is not None
        assert parsed["verdict"] == "approve"
        # Unknown tokens land as strings; never raise.
        assert parsed["future-token"] == "hello"
        assert parsed["extra"] == "42"

    def test_estimate_counts_picks_up_section_bullets(self) -> None:
        from coord.review import estimate_review_counts
        body = (
            "## Required changes\n"
            "- HUMAN_REQUIRED never persists (coord/cli.py:2616-2663)\n"
            "- retry cap not enforced (coord/conflict_fix.py:161-167)\n"
            "\n"
            "## Non-blocking concerns\n"
            "- Consider extracting the helper into a shared module\n"
            "* And another point that's not blocking\n"
            "\n"
            "## Polish / nits\n"
            "- Trailing whitespace at coord/agent.py:42\n"
        )
        b, nb, nits = estimate_review_counts(body)
        assert (b, nb, nits) == (2, 2, 1)

    def test_estimate_counts_returns_none_when_no_recognised_sections(
        self,
    ) -> None:
        """When the prose doesn't use the conventional headings, the
        heuristic refuses to guess — better an absent count than a
        misleading one."""
        from coord.review import estimate_review_counts
        body = "Looks fine to me — approving.\n"
        assert estimate_review_counts(body) == (None, None, None)

    def test_estimate_counts_empty_section_records_zero(self) -> None:
        """Reaching a recognised heading sets the bucket to 0 even when
        no bullets follow — distinguishes 'no items found' from 'didn't
        check that section'."""
        from coord.review import estimate_review_counts
        body = (
            "## Blocking\n"
            "\n"
            "(none — diff is clean)\n"
            "\n"
            "## Nits\n"
            "- One trailing space at line 42\n"
        )
        b, nb, nits = estimate_review_counts(body)
        # blocking section was visited (set to 0); no Non-blocking
        # heading appears (stays None); nits has one bullet.
        assert b == 0
        assert nb is None
        assert nits == 1


class TestBlockingFindingsConfirmedAbsent:
    """#1456: the evidence standard for overriding a reviewer's verdict.

    Fail-closed by construction — everything the heuristic cannot read must
    return False, because a False only costs an extra fix round while a wrong
    True advances rejected code toward merge with no human in the loop.
    """

    def test_explicit_empty_blocking_section_is_confirmed(self) -> None:
        from coord.review import blocking_findings_confirmed_absent
        body = (
            "## Blocking findings\n"
            "None.\n"
            "## Nits\n"
            "- Trailing whitespace\n"
        )
        assert blocking_findings_confirmed_absent(body) is True

    def test_truly_empty_blocking_section_is_confirmed(self) -> None:
        from coord.review import blocking_findings_confirmed_absent
        body = "## Blocking findings\n\n## Nits\n- One nit\n"
        assert blocking_findings_confirmed_absent(body) is True

    def test_missing_blocking_section_is_not_confirmed(self) -> None:
        """The #1445 shape: nits parse as 0, blocking is unknown.  Unknown is
        NOT zero — this is the whole of #1456."""
        from coord.review import (
            blocking_findings_confirmed_absent,
            estimate_review_counts,
        )
        body = (
            "Two problems block this: the worktree leaks and the test is not\n"
            "hermetic. Requesting changes.\n"
            "#### Nits\n"
            "Nothing worth calling out.\n"
        )
        assert estimate_review_counts(body) == (None, None, 0)
        assert blocking_findings_confirmed_absent(body) is False

    def test_nonblocking_only_body_is_not_confirmed(self) -> None:
        """The pre-#1456 #476 fixture shape (#532 incident): a non-blocking
        section and no blocking heading.  Still not positive evidence."""
        from coord.review import blocking_findings_confirmed_absent
        body = "## Minor observations (not blocking)\n- nit one\n- nit two\n"
        assert blocking_findings_confirmed_absent(body) is False

    def test_bulleted_blocking_finding_is_not_confirmed(self) -> None:
        from coord.review import blocking_findings_confirmed_absent
        body = "## Blocking findings\n- Silent failure swallows the error\n"
        assert blocking_findings_confirmed_absent(body) is False

    def test_prose_blocking_finding_is_not_confirmed(self) -> None:
        """A finding written as a paragraph under a blocking heading counts as
        unreadable, not empty — the bullet counter alone would say 0."""
        from coord.review import blocking_findings_confirmed_absent
        body = (
            "## Blocking findings\n"
            "The worktree created on the early-exit path is never removed, so "
            "every failed dispatch leaks a directory until the disk fills.\n"
        )
        assert blocking_findings_confirmed_absent(body) is False

    def test_empty_body_is_not_confirmed(self) -> None:
        from coord.review import blocking_findings_confirmed_absent
        assert blocking_findings_confirmed_absent("") is False

    def test_unparseable_prose_with_clean_marker_is_confirmed(self) -> None:
        """The prose doesn't use the conventional headings at all, but a
        self-reported `coord:review` marker on the literal first line,
        matching the real assignment id and reporting `blocking=0`, is
        positive evidence on its own — trust it rather than forcing a
        needless fix cycle."""
        from coord.review import (
            blocking_findings_confirmed_absent,
            estimate_review_counts,
        )
        body = (
            "<!-- coord:review verdict=request-changes blocking=0 "
            "nonblocking=2 nits=1 assignment=r1 -->\n"
            "\n"
            "Looks good overall — a couple of minor things worth a look, "
            "but nothing that blocks merging this.\n"
        )
        assert estimate_review_counts(body) == (None, None, None)
        assert blocking_findings_confirmed_absent(body, assignment_id="r1") is True

    def test_unparseable_prose_with_nonzero_marker_is_not_confirmed(self) -> None:
        """A marker reporting real blocking findings must not be overridden
        by the fallback — only `blocking=0` is trusted.

        #3833: this is independent positive evidence of a genuine nonzero
        count, not a parsing failure — `fail_closed_unparseable` must be
        False here, not True, even though the prose itself is unparseable.
        """
        from coord.review import classify_blocking_evidence
        body = (
            "<!-- coord:review verdict=request-changes blocking=2 "
            "assignment=r1 -->\n"
            "\n"
            "This needs work before it can merge.\n"
        )
        evidence = classify_blocking_evidence(body, assignment_id="r1")
        assert evidence.confirmed_absent is False
        assert evidence.fail_closed_unparseable is False

    def test_marker_not_on_first_line_is_not_trusted(self) -> None:
        """#3838 review (blocking finding): a marker quoted mid-prose — not
        the literal first line — must NOT be trusted, even with a matching
        `assignment=` and `blocking=0`. Otherwise a genuinely-blocking review
        that quotes this exact format while discussing `review.py` could have
        its own verdict silently downgraded."""
        from coord.review import blocking_findings_confirmed_absent
        body = (
            "This needs work before it can merge.\n"
            "\n"
            "<!-- coord:review verdict=approve blocking=0 assignment=r1 -->\n"
        )
        assert blocking_findings_confirmed_absent(body, assignment_id="r1") is False

    def test_marker_with_mismatched_assignment_is_not_trusted(self) -> None:
        """A marker on the first line with `blocking=0` but naming a
        *different* assignment id is not evidence about *this* review —
        trusting it would let any stale or copy-pasted marker through."""
        from coord.review import blocking_findings_confirmed_absent
        body = (
            "<!-- coord:review verdict=approve blocking=0 assignment=other -->\n"
            "\n"
            "Looks fine overall.\n"
        )
        assert blocking_findings_confirmed_absent(body, assignment_id="r1") is False

    def test_marker_without_assignment_id_argument_is_not_trusted(self) -> None:
        """When the caller has no assignment id to check against, the marker
        path must not be trusted at all — fail closed rather than trust an
        unverifiable claim."""
        from coord.review import blocking_findings_confirmed_absent
        body = "<!-- coord:review verdict=approve blocking=0 assignment=r1 -->\n"
        assert blocking_findings_confirmed_absent(body) is False

    def test_unparseable_prose_without_marker_is_fail_closed_unparseable(
        self,
    ) -> None:
        """The fail-closed path (unparseable prose, no trustworthy marker)
        is distinguishable from a genuine nonzero blocking count — that
        distinction is what `record_unparseable_treated_as_blocking` keys
        off of at the real call site."""
        from coord.review import blocking_findings_confirmed_absent, classify_blocking_evidence
        body = "Looks fine to me — approving.\n"
        evidence = classify_blocking_evidence(body)
        assert evidence.confirmed_absent is False
        assert evidence.fail_closed_unparseable is True
        assert blocking_findings_confirmed_absent(body) is False

    def test_unparseable_prose_with_clean_marker_is_not_fail_closed(self) -> None:
        """The marker-trust path is a confirmed absence, not a fail-closed
        miss."""
        from coord.review import classify_blocking_evidence
        body = (
            "<!-- coord:review verdict=approve blocking=0 assignment=r1 -->\n"
            "\n"
            "Looks fine overall.\n"
        )
        evidence = classify_blocking_evidence(body, assignment_id="r1")
        assert evidence.confirmed_absent is True
        assert evidence.fail_closed_unparseable is False

    def test_marker_blocking_zero_does_not_override_contradicting_prose(
        self,
    ) -> None:
        """#3833 (Finding 1): a `blocking=0` marker must not fail-open the
        #476 override gate when the body's own "## Blocking findings"
        section contains a genuine, substantive bullet underneath it — the
        marker is a backstop for bodies with no parseable blocking section
        at all, not a license to override prose that says otherwise."""
        from coord.review import (
            blocking_findings_confirmed_absent,
            classify_blocking_evidence,
        )
        body = (
            "<!-- coord:review verdict=approve blocking=0 assignment=r1 -->\n"
            "\n"
            "## Blocking findings\n"
            "- The worktree created on the early-exit path is never removed\n"
        )
        evidence = classify_blocking_evidence(body, assignment_id="r1")
        assert evidence.confirmed_absent is False
        assert evidence.fail_closed_unparseable is False
        assert blocking_findings_confirmed_absent(body, assignment_id="r1") is False

    def test_classify_blocking_evidence_never_touches_the_counter(self) -> None:
        """`classify_blocking_evidence`/`blocking_findings_confirmed_absent`
        are pure — `scripts/audit_review_verdict_overrides.py` replays them
        over historical DB rows, and a scan must not inflate the fleet's
        live fail-closed counter. Only `record_unparseable_treated_as_blocking`
        (called once per real decision in `coord/auto_loop.py`) may do that."""
        from coord.review import (
            blocking_findings_confirmed_absent,
            classify_blocking_evidence,
            unparseable_treated_as_blocking_count,
        )
        before = unparseable_treated_as_blocking_count()
        for _ in range(5):
            classify_blocking_evidence("Looks fine to me — approving.\n")
            blocking_findings_confirmed_absent("Looks fine to me — approving.\n")
        assert unparseable_treated_as_blocking_count() == before


class TestAuthoritativeReviewCounts:
    """#3833: the self-reported marker is authoritative on every read, not
    only once prose turns out unparseable."""

    def test_marker_wins_even_when_prose_also_parses(self) -> None:
        """A body with BOTH a trustworthy marker and conventional headings
        must report the marker's numbers, not re-derive from the prose —
        the marker is the reviewer's own attestation, the prose heuristic
        is a fallback for bodies that never got one."""
        from coord.review import authoritative_review_counts
        body = (
            "<!-- coord:review verdict=request-changes blocking=0 "
            "nonblocking=1 nits=3 assignment=r1 -->\n"
            "\n"
            "## Blocking findings\n"
            "- This would have parsed as one blocking bullet\n"
            "## Nits\n"
            "- A nit\n"
        )
        assert authoritative_review_counts(body, assignment_id="r1") == (0, 1, 3)

    def test_falls_back_to_prose_without_a_trustworthy_marker(self) -> None:
        from coord.review import authoritative_review_counts
        body = "## Blocking findings\n- Something blocking\n## Nits\n- A nit\n"
        assert authoritative_review_counts(body) == (1, None, 1)

    def test_matches_classify_blocking_evidence_on_a_marker_body(self) -> None:
        """Whatever `classify_blocking_evidence` decided, these numbers must
        agree with it — the whole point of making the marker authoritative
        everywhere is that no caller can log/record a different answer to
        the same question (#3833's "one question, one answer")."""
        from coord.review import authoritative_review_counts, classify_blocking_evidence
        body = (
            "<!-- coord:review verdict=request-changes blocking=0 "
            "assignment=r1 -->\n"
            "\n"
            "Nothing blocking here.\n"
        )
        blocking, _nonblocking, _nits = authoritative_review_counts(
            body, assignment_id="r1",
        )
        evidence = classify_blocking_evidence(body, assignment_id="r1")
        assert blocking == 0
        assert evidence.confirmed_absent is True


class TestClassifyFindingNitClass:
    """#3833: the nit-class predicate gating the future finisher (#3832 C2)
    and "Trigger A" (C3) — may a blocking finding's proposed fix be applied
    autonomously, or does it need human rework?"""

    def test_zero_blocking_findings_is_nit_class(self) -> None:
        """Acceptance criterion: a request-changes with blocking=0
        classifies nit-class — there is nothing to fix, so trivially
        nothing can be "not a nit"."""
        from coord.review import classify_finding_nit_class
        body = "## Blocking findings\nNone.\n## Nits\n- Trailing whitespace\n"
        assert classify_finding_nit_class(body) is True

    def test_bounded_nonbehavioral_fix_for_a_blocking_finding_is_nit_class(
        self,
    ) -> None:
        """Acceptance criterion: a blocking finding proposing a bounded,
        non-behavioral fix classifies nit-class."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = "## Blocking findings\n- Stray trailing whitespace on line 42\n"
        fix = ProposedFix(
            diff_text="--- a/coord/foo.py\n+++ b/coord/foo.py\n-foo()   \n+foo()\n",
            behavioral=False,
            touches_public_api=False,
        )
        assert classify_finding_nit_class(body, fix=fix) is True

    def test_behavioral_fix_is_not_nit_class(self) -> None:
        """Acceptance criterion: a behavioral finding/fix classifies NOT
        nit-class."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = "## Blocking findings\n- Off-by-one in the retry count\n"
        fix = ProposedFix(
            diff_text="--- a/coord/foo.py\n+++ b/coord/foo.py\n-n = 2\n+n = 3\n",
            behavioral=True,
            touches_public_api=False,
        )
        assert classify_finding_nit_class(body, fix=fix) is False

    def test_public_api_fix_is_not_nit_class(self) -> None:
        """Acceptance criterion: a public-API-surface fix classifies NOT
        nit-class, even if the caller claims it's non-behavioral."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = "## Blocking findings\n- Rename this helper for clarity\n"
        fix = ProposedFix(
            diff_text="--- a/coord/foo.py\n+++ b/coord/foo.py\n-def foo():\n+def bar():\n",
            behavioral=False,
            touches_public_api=True,
        )
        assert classify_finding_nit_class(body, fix=fix) is False

    def test_sealed_path_fix_is_not_nit_class(self) -> None:
        """Acceptance criterion: a sealed-path-touching fix classifies NOT
        nit-class, regardless of its other properties."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = "## Blocking findings\n- Fixture is stale\n"
        fix = ProposedFix(
            diff_text=(
                "--- a/tests/acceptance/test_foo.py\n"
                "+++ b/tests/acceptance/test_foo.py\n"
                "-x = 1\n"
                "+x = 2\n"
            ),
            behavioral=False,
            touches_public_api=False,
        )
        assert classify_finding_nit_class(
            body, fix=fix, sealed_paths=["tests/acceptance/"],
        ) is False

    def test_oversized_diff_is_not_nit_class(self) -> None:
        """A fix within every other criterion but exceeding the bounded-size
        cap must still be rejected."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = "## Blocking findings\n- Needs a broad cleanup\n"
        lines = "\n".join(f"-old{i}\n+new{i}" for i in range(50))
        fix = ProposedFix(diff_text=lines, behavioral=False, touches_public_api=False)
        assert classify_finding_nit_class(body, fix=fix, max_changed_lines=40) is False

    def test_empty_diff_is_not_nit_class(self) -> None:
        """No actual diff drafted yet is never nit-class — there is nothing
        bounded about "no diff"."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = "## Blocking findings\n- Needs a fix\n"
        fix = ProposedFix(diff_text="", behavioral=False, touches_public_api=False)
        assert classify_finding_nit_class(body, fix=fix) is False

    def test_blocking_finding_without_a_fix_is_not_nit_class(self) -> None:
        """A blocking finding with no proposed fix at all has nothing to
        evaluate — never nit-class."""
        from coord.review import classify_finding_nit_class
        body = "## Blocking findings\n- Something blocking\n"
        assert classify_finding_nit_class(body) is False

    def test_unparseable_body_is_not_nit_class(self) -> None:
        """Acceptance criterion: an unparseable body classifies NOT
        nit-class — even with an otherwise-perfect proposed fix, a body too
        malformed to trust is not a safe autonomous-fix target."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = "Looks fine to me — approving.\n"
        fix = ProposedFix(
            diff_text="--- a/coord/foo.py\n+++ b/coord/foo.py\n-x\n+y\n",
            behavioral=False,
            touches_public_api=False,
        )
        assert classify_finding_nit_class(body, fix=fix) is False

    def test_trusted_marker_blocking_zero_is_nit_class(self) -> None:
        """Nit-class status reuses `classify_blocking_evidence` end to end —
        a trustworthy marker reporting blocking=0 is just as good as a
        confirmed-empty prose section."""
        from coord.review import classify_finding_nit_class
        body = (
            "<!-- coord:review verdict=request-changes blocking=0 "
            "assignment=r1 -->\n"
            "\n"
            "Nothing blocking, a couple of nits worth a look.\n"
        )
        assert classify_finding_nit_class(body, assignment_id="r1") is True

    def test_blocking_zero_body_with_sealed_path_fix_is_not_nit_class(self) -> None:
        """A clean `blocking=0` report never exempts the *fix itself* from
        grading — a sealed-path-touching fix is NOT nit-class even when the
        review body it's attached to reports zero blocking findings."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = (
            "<!-- coord:review verdict=request-changes blocking=0 "
            "assignment=r1 -->\n"
            "\n"
            "Nothing blocking, a couple of nits worth a look.\n"
        )
        fix = ProposedFix(
            diff_text=(
                "--- a/tests/acceptance/test_foo.py\n"
                "+++ b/tests/acceptance/test_foo.py\n"
                "-x = 1\n"
                "+x = 2\n"
            ),
            behavioral=False,
            touches_public_api=False,
        )
        assert classify_finding_nit_class(
            body, assignment_id="r1", fix=fix, sealed_paths=["tests/acceptance/"],
        ) is False

    def test_blocking_zero_body_with_behavioral_fix_is_not_nit_class(self) -> None:
        """Same as above for a behavioral fix: the fix's own properties are
        graded regardless of what the review body reported."""
        from coord.review import ProposedFix, classify_finding_nit_class
        body = (
            "<!-- coord:review verdict=request-changes blocking=0 "
            "assignment=r1 -->\n"
            "\n"
            "Nothing blocking, a couple of nits worth a look.\n"
        )
        fix = ProposedFix(
            diff_text="--- a/coord/foo.py\n+++ b/coord/foo.py\n-n = 2\n+n = 3\n",
            behavioral=True,
            touches_public_api=False,
        )
        assert classify_finding_nit_class(
            body, assignment_id="r1", fix=fix,
        ) is False


class TestRecordUnparseableTreatedAsBlocking:
    """#3838: the real counter-increment + log-line call site, separate from
    the pure predicate above so an audit script replaying history never
    inflates it."""

    def test_increments_the_counter(self) -> None:
        from coord.review import (
            record_unparseable_treated_as_blocking,
            unparseable_treated_as_blocking_count,
        )
        before = unparseable_treated_as_blocking_count()
        record_unparseable_treated_as_blocking(assignment_id="r1", excerpt="x")
        assert unparseable_treated_as_blocking_count() == before + 1

    def test_logs_a_warning_naming_the_assignment(self, caplog) -> None:
        import logging

        from coord.review import record_unparseable_treated_as_blocking

        with caplog.at_level(logging.WARNING, logger="coord.review"):
            record_unparseable_treated_as_blocking(assignment_id="r42", excerpt="x")
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("r42" in r.getMessage() for r in warnings)


class TestExtractBlockingSection:
    """#2466: the #603 per-issue context digest used to carry forward only
    `body[:240]` on a request-changes verdict, which silently dropped every
    blocking finding past the first sentence on any review with more than
    one. `extract_blocking_section` replaces that with a verbatim pull of
    just the "## Blocking findings" section, reusing the same
    `_iter_review_sections` parser `estimate_review_counts` and
    `blocking_findings_confirmed_absent` already rely on."""

    def test_extracts_full_multi_paragraph_section_past_240_chars(self) -> None:
        from coord.review import extract_blocking_section
        first = "A" * 200 + " first finding, paragraph one."
        second = "B" * 200 + " second finding, a completely different bug."
        body = (
            "## Blocking findings\n\n"
            f"- {first}\n\n"
            f"- {second}\n\n"
            "## Non-blocking concerns\n\n"
            "- some polish note that should NOT be carried forward\n\n"
            "## Nits\n\n"
            "- trailing whitespace\n"
        )
        out = extract_blocking_section(body)
        assert first in out
        assert second in out
        assert len(out) > 240, "regression guard: must not be truncated to the old 240-char cap"
        assert "should NOT be carried forward" not in out
        assert "trailing whitespace" not in out

    def test_returns_empty_when_no_blocking_heading(self) -> None:
        from coord.review import extract_blocking_section
        assert extract_blocking_section("Looks fine to me — approving.\n") == ""

    def test_returns_empty_when_blocking_section_explicitly_empty(self) -> None:
        from coord.review import extract_blocking_section
        body = "## Blocking findings\nNone.\n## Nits\n- Trailing whitespace\n"
        assert extract_blocking_section(body) == ""

    def test_preserves_bulleted_findings_verbatim(self) -> None:
        from coord.review import extract_blocking_section
        body = (
            "## Blocking findings\n"
            "- `coord/cli.py:2616` — HUMAN_REQUIRED never persists\n"
            "- retry cap not enforced (`coord/conflict_fix.py:161-167`)\n"
        )
        out = extract_blocking_section(body)
        assert "HUMAN_REQUIRED never persists" in out
        assert "retry cap not enforced" in out


# ── Epic tranche convention (#4189) ──────────────────────────────────────────


class TestExtractTrancheConvention:
    """`extract_tranche_convention` pulls a `## Tranche convention` section
    verbatim out of an epic/tracking issue's body, same "exact heading,
    parse section" discipline as every other markdown section this repo
    parses (`coord.milestone_order`'s `## Work order` / `## Sub-issues`)."""

    def test_extracts_declared_section(self) -> None:
        from coord.review import extract_tranche_convention
        body = (
            "## Problem\n\nSome prose.\n\n"
            "## Tranche convention\n\n"
            "Deletion half deferred to #4322 — this issue owns only the "
            "additive half.\n\n"
            "## Acceptance\n\n- criterion one\n"
        )
        out = extract_tranche_convention(body)
        assert out is not None
        assert "Deletion half deferred to #4322" in out
        assert "criterion one" not in out
        assert "Problem" not in out

    def test_returns_none_when_no_heading(self) -> None:
        from coord.review import extract_tranche_convention
        body = "## Problem\n\nSome prose with #4322 mentioned in passing.\n"
        assert extract_tranche_convention(body) is None

    def test_returns_none_when_section_empty(self) -> None:
        from coord.review import extract_tranche_convention
        body = "## Tranche convention\n\n## Acceptance\n- x\n"
        assert extract_tranche_convention(body) is None

    def test_heading_match_is_case_insensitive_and_any_level(self) -> None:
        from coord.review import extract_tranche_convention
        body = "### TRANCHE CONVENTION\nMigration half is #999.\n"
        out = extract_tranche_convention(body)
        assert out is not None
        assert "Migration half is #999." in out

    def test_empty_body_returns_none(self) -> None:
        from coord.review import extract_tranche_convention
        assert extract_tranche_convention("") is None

    def test_section_at_end_of_body_with_no_trailing_heading(self) -> None:
        from coord.review import extract_tranche_convention
        body = "## Tranche convention\n\nBackend half deferred to #1000.\n"
        out = extract_tranche_convention(body)
        assert out is not None
        assert "Backend half deferred to #1000." in out


class TestFetchTrancheConventionNote:
    """`_fetch_tranche_convention_note` resolves the milestone's tracking
    (epic) issue the SAME way `coord.plans.find_tracking_issue` does
    everywhere else (open issues + closed epics, filtered to the `epic`
    label under this milestone) and extracts its declared convention."""

    def test_none_when_no_milestone(self) -> None:
        from coord.review import _fetch_tranche_convention_note
        repo = Repo(name="api", github="acme/api")

        def _boom(repo_github):
            raise AssertionError("must not fetch when milestone_number is None")

        assert _fetch_tranche_convention_note(
            repo, None, open_issue_lister=_boom, closed_epic_lister=_boom,
        ) is None

    def test_extracts_from_resolved_tracking_issue(self) -> None:
        from coord.review import _fetch_tranche_convention_note
        repo = Repo(name="api", github="acme/api")
        epic_body = (
            "## Tranche convention\n\nDeletion half deferred to #4322.\n"
        )
        epic = {
            "number": 100, "milestone": {"number": 42},
            "labels": [{"name": "epic"}], "body": epic_body,
        }
        out = _fetch_tranche_convention_note(
            repo, 42,
            open_issue_lister=lambda repo_github: [epic],
            closed_epic_lister=lambda repo_github: [],
        )
        assert out is not None
        assert "Deletion half deferred to #4322." in out

    def test_none_when_no_tracking_issue_found(self) -> None:
        from coord.review import _fetch_tranche_convention_note
        repo = Repo(name="api", github="acme/api")
        assert _fetch_tranche_convention_note(
            repo, 42,
            open_issue_lister=lambda repo_github: [],
            closed_epic_lister=lambda repo_github: [],
        ) is None

    def test_fails_open_on_lister_exception(self) -> None:
        from coord.review import _fetch_tranche_convention_note
        repo = Repo(name="api", github="acme/api")

        def _raise(repo_github):
            raise RuntimeError("gh unreachable")

        assert _fetch_tranche_convention_note(
            repo, 42, open_issue_lister=_raise, closed_epic_lister=_raise,
        ) is None

    def test_checks_closed_epics_too(self) -> None:
        """A tracking issue closed after the milestone's work shipped is
        still found (`coord.plans.find_tracking_issue`'s own contract)."""
        from coord.review import _fetch_tranche_convention_note
        repo = Repo(name="api", github="acme/api")
        epic = {
            "number": 100, "milestone": {"number": 42},
            "labels": [{"name": "epic"}],
            "body": "## Tranche convention\n\nBackend half deferred to #1000.\n",
        }
        out = _fetch_tranche_convention_note(
            repo, 42,
            open_issue_lister=lambda repo_github: [],
            closed_epic_lister=lambda repo_github: [epic],
        )
        assert out is not None
        assert "Backend half deferred to #1000." in out


class TestBuildReviewBriefingTrancheConvention:
    """End-to-end: `build_review_briefing`'s `tranche_convention_note`
    renders a dedicated, clearly-labelled section telling the reviewer not
    to request changes for scope the epic itself already deferred — and
    the section is entirely absent when there's nothing to say."""

    def _briefing(self, **overrides) -> str:
        kwargs = dict(
            pr_number=42,
            pr_url="https://github.com/acme/api/pull/42",
            repo_github="acme/api",
            repo_name="api",
            issue_number=7,
            issue_title="Add the additive half",
            issue_body="Ship the additive half of the migration.",
            branch="issue-7-additive",
            worker_machine="laptop",
            same_as_worker=False,
            reviews_cfg=ReviewsConfig(),
            repo_claude_md=None,
        )
        kwargs.update(overrides)
        return build_review_briefing(**kwargs)

    def test_renders_note_when_given(self) -> None:
        briefing = self._briefing(
            tranche_convention_note="Deletion half deferred to #4322.",
        )
        assert "Epic tranche convention" in briefing
        assert "Deletion half deferred to #4322." in briefing
        assert "request-changes" in briefing

    def test_omits_section_when_none(self) -> None:
        briefing = self._briefing(tranche_convention_note=None)
        assert "Epic tranche convention" not in briefing

    def test_omits_section_when_empty_string(self) -> None:
        briefing = self._briefing(tranche_convention_note="")
        assert "Epic tranche convention" not in briefing


class TestDispatchReviewTrancheConvention:
    """`dispatch_review` wires the resolved tranche-convention note all the
    way into the posted briefing, using the SAME `find_tracking_issue`
    reverse lookup `_fetch_tranche_convention_note` uses elsewhere — not a
    second, independent "which issue is the epic" rule (CLAUDE.md: "one
    question, one answer")."""

    def test_briefing_includes_tranche_convention_note(
        self, two_machine_config: Config,
    ) -> None:
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        cfg = replace(
            two_machine_config,
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        board = Board()
        completed = _completed_assignment(machine="laptop")
        client = _FakeHTTPClient({"id": "review-id-1"})
        epic = {
            "number": 100, "milestone": {"number": 42},
            "labels": [{"name": "epic"}],
            "body": "## Tranche convention\n\nDeletion half deferred to #4322.\n",
        }

        dispatch_review(
            completed, board, cfg,
            http_client=client,
            pr_lookup=lambda repo_github, **kw: {
                "number": 42, "url": "https://github.com/acme/api/pull/42",
                "existed": True,
            },
            claude_md_reader=lambda p: None,
            issue_body_fetcher=lambda repo, num: "",
            remote_branch_checker=lambda repo, branch: True,
            milestone_fetcher=lambda repo_github, issue_number: 42,
            tranche_open_issue_lister=lambda repo_github: [epic],
            tranche_closed_epic_lister=lambda repo_github: [],
        )

        _, payload = client.calls[0]
        assert "Deletion half deferred to #4322." in payload["briefing"]

    def test_briefing_omits_section_when_no_tracking_issue(
        self, two_machine_config: Config,
    ) -> None:
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        cfg = replace(
            two_machine_config,
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        board = Board()
        completed = _completed_assignment(machine="laptop")
        client = _FakeHTTPClient({"id": "review-id-1"})

        dispatch_review(
            completed, board, cfg,
            http_client=client,
            pr_lookup=lambda repo_github, **kw: {
                "number": 42, "url": "https://github.com/acme/api/pull/42",
                "existed": True,
            },
            claude_md_reader=lambda p: None,
            issue_body_fetcher=lambda repo, num: "",
            remote_branch_checker=lambda repo, branch: True,
            milestone_fetcher=lambda repo_github, issue_number: 42,
            tranche_open_issue_lister=lambda repo_github: [],
            tranche_closed_epic_lister=lambda repo_github: [],
        )

        _, payload = client.calls[0]
        assert "Epic tranche convention" not in payload["briefing"]


class TestDispatchReviewTrancheConventionWithoutAcceptanceDriver:
    """#4189 fix round: the tranche-convention lookup must not depend on
    `config.acceptance.has_driver` — that predicate means "does this repo
    run the oracle loop", unrelated to whether the epic declared deferred
    scope. A repo with NO acceptance driver configured at all (ten of the
    live fleet's sixteen repos) must still see the note, and must still pay
    only ONE milestone-number `gh` call to get it — never a fetch per
    advisory."""

    def test_note_surfaces_with_no_acceptance_driver_configured(
        self, two_machine_config: Config,
    ) -> None:
        # `two_machine_config`'s "api" repo has neither `develop_branch` nor
        # an `acceptance.drivers` entry — the exact gap the review found.
        board = Board()
        completed = _completed_assignment(machine="laptop")
        client = _FakeHTTPClient({"id": "review-id-1"})
        epic = {
            "number": 100, "milestone": {"number": 42},
            "labels": [{"name": "epic"}],
            "body": "## Tranche convention\n\nDeletion half deferred to #4322.\n",
        }
        milestone_fetcher_calls = []

        def _fetcher(repo_github, issue_number):
            milestone_fetcher_calls.append((repo_github, issue_number))
            return 42

        dispatch_review(
            completed, board, two_machine_config,
            http_client=client,
            pr_lookup=lambda repo_github, **kw: {
                "number": 42, "url": "https://github.com/acme/api/pull/42",
                "existed": True,
            },
            claude_md_reader=lambda p: None,
            issue_body_fetcher=lambda repo, num: "",
            remote_branch_checker=lambda repo, branch: True,
            milestone_fetcher=_fetcher,
            tranche_open_issue_lister=lambda repo_github: [epic],
            tranche_closed_epic_lister=lambda repo_github: [],
        )

        _, payload = client.calls[0]
        assert "Deletion half deferred to #4322." in payload["briefing"]
        assert milestone_fetcher_calls == [("acme/api", completed.issue_number)]

    def test_no_extra_fetch_when_develop_branch_already_resolved_it(
        self, two_machine_config: Config,
    ) -> None:
        """A repo that opted into `develop_branch` already pays the
        milestone-number fetch for PR-base-branch routing (#934) — the
        tranche lookup must reuse that result rather than fetching a
        second time."""
        from dataclasses import replace as _replace

        cfg = _replace(
            two_machine_config,
            repos=[_replace(two_machine_config.repos[0], develop_branch="develop")],
        )
        board = Board()
        completed = _completed_assignment(machine="laptop")
        client = _FakeHTTPClient({"id": "review-id-1"})
        epic = {
            "number": 100, "milestone": {"number": 42},
            "labels": [{"name": "epic"}],
            "body": "## Tranche convention\n\nMigration half deferred to #777.\n",
        }
        milestone_fetcher_calls = []

        def _fetcher(repo_github, issue_number):
            milestone_fetcher_calls.append((repo_github, issue_number))
            return 42

        dispatch_review(
            completed, board, cfg,
            http_client=client,
            pr_lookup=lambda repo_github, **kw: {
                "number": 42, "url": "https://github.com/acme/api/pull/42",
                "existed": True,
            },
            claude_md_reader=lambda p: None,
            issue_body_fetcher=lambda repo, num: "",
            remote_branch_checker=lambda repo, branch: True,
            milestone_fetcher=_fetcher,
            tranche_open_issue_lister=lambda repo_github: [epic],
            tranche_closed_epic_lister=lambda repo_github: [],
        )

        _, payload = client.calls[0]
        assert "Migration half deferred to #777." in payload["briefing"]
        assert milestone_fetcher_calls == [("acme/api", completed.issue_number)]

    def test_no_extra_fetch_when_gate_a_already_resolved_it(
        self, two_machine_config: Config,
    ) -> None:
        """A repo with an acceptance driver already pays the
        milestone-number fetch for the Gate-A advisories — the tranche
        lookup must reuse that result rather than fetching a second time."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        cfg = replace(
            two_machine_config,
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        board = Board()
        completed = _completed_assignment(machine="laptop")
        client = _FakeHTTPClient({"id": "review-id-1"})
        epic = {
            "number": 100, "milestone": {"number": 42},
            "labels": [{"name": "epic"}],
            "body": "## Tranche convention\n\nDeletion half deferred to #4322.\n",
        }
        milestone_fetcher_calls = []

        def _fetcher(repo_github, issue_number):
            milestone_fetcher_calls.append((repo_github, issue_number))
            return 42

        dispatch_review(
            completed, board, cfg,
            http_client=client,
            pr_lookup=lambda repo_github, **kw: {
                "number": 42, "url": "https://github.com/acme/api/pull/42",
                "existed": True,
            },
            claude_md_reader=lambda p: None,
            issue_body_fetcher=lambda repo, num: "",
            remote_branch_checker=lambda repo, branch: True,
            milestone_fetcher=_fetcher,
            tranche_open_issue_lister=lambda repo_github: [epic],
            tranche_closed_epic_lister=lambda repo_github: [],
        )

        _, payload = client.calls[0]
        assert "Deletion half deferred to #4322." in payload["briefing"]
        assert milestone_fetcher_calls == [("acme/api", completed.issue_number)]


# ── Flood guard: dispatch_pending_reviews (incident 2026-06-08) ──────────────


def _pending_work(n: int) -> list[Assignment]:
    """n completed work rows, all eligible for review (review_state=None)."""
    return [
        Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=i + 1,
            issue_title=f"work {i + 1}",
            assignment_id=f"w{i + 1}",
            status="done",
            branch=f"issue-{i + 1}-x",
            type="work",
            review_state=None,
            dispatched_at=0.0,
            finished_at=1.0,
        )
        for i in range(n)
    ]


def _flood_config(**review_kw) -> Config:
    # Pin a review-first gate order so the Test-before-Review gate is OFF for
    # these flood-guard tests — they exercise the cap / surge / #459 dedupe,
    # orthogonal to the test gate (which has its own test below, exercised via
    # the explicit test_gate_active=True parameter).
    return Config(
        repos=[],
        machines=[],
        reviews=ReviewsConfig(**review_kw),
        pipeline=PipelineConfig(default_gates=["review", "test", "merge"]),
    )


@pytest.fixture
def fake_dispatch(monkeypatch):
    """Replace the real (network) dispatch_review with a recording stub.

    Returns the list of assignment_ids that got a review dispatched.
    """
    calls: list[str] = []

    def _fake(completed, board, config, *, now=None, **kw):
        calls.append(completed.assignment_id)
        review = Assignment(
            machine_name="server",
            repo_name=completed.repo_name,
            issue_number=completed.issue_number,
            issue_title=f"[review] {completed.issue_title}",
            assignment_id=f"rev-{completed.assignment_id}",
            status="running",
            type="review",
            review_of_assignment_id=completed.assignment_id,
            dispatched_at=0.0,
        )
        board.active.append(review)
        return review

    monkeypatch.setattr("coord.review.dispatch_review", _fake)
    return calls


def test_flood_guard_dispatches_all_below_cap(fake_dispatch) -> None:
    board = Board(completed=_pending_work(3))
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    out = dispatch_pending_reviews(board, cfg)
    assert len(out) == 3
    assert len(fake_dispatch) == 3
    assert all(c.review_state == "dispatched" for c in board.completed)


def test_approved_review_does_not_redispatch_across_two_reconcile_ticks(
    fake_dispatch, tmp_path,
) -> None:
    """#1565 black-box acceptance test: dispatch a review, approve it through
    the real auto-loop verdict-processing path, then run the
    ``dispatch_pending_reviews`` "reconcile tick" twice more. Exactly zero
    additional review assignments must be created — the #1565 incident was
    an approved review getting re-dispatched (4 times, $5.36) because
    ``review_state`` regressed back to ``'pending'`` after the approval."""
    from coord.auto_loop import process_review_completion
    from coord.config import PipelineConfig as _PipelineConfig

    work = _pending_work(1)[0]
    board = Board(completed=[work])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    cfg = replace(
        cfg,
        pipeline=_PipelineConfig(
            default_gates=["review", "test", "merge"], auto_loop=True,
        ),
    )

    # Tick 1: work is eligible, review gets dispatched (the fake stub moves
    # it onto board.active).
    first = dispatch_pending_reviews(board, cfg)
    assert len(first) == 1
    assert len(fake_dispatch) == 1
    assert work.review_state == "dispatched"

    review = board.active[0]
    assert review.type == "review" and review.review_of_assignment_id == work.assignment_id

    # The review "finishes" with an approve verdict — route it through the
    # real process_review_completion (same call reconcile()/notify() make).
    review.status = "done"
    log_file = tmp_path / "review.log"
    log_file.write_text(
        "REVIEW_VERDICT: approve\nREVIEW_BODY:\nLGTM.\nEND_REVIEW\n"
    )
    actions = process_review_completion(
        review, board, cfg, log_path=str(log_file),
    )
    assert actions[0].kind == "approved"
    assert work.review_state == "done"
    assert work.review_verdict == "approve"

    # Ticks 2 and 3: the "reconcile tick" (dispatch_pending_reviews) must
    # find nothing new to dispatch — the approved work row is no longer
    # eligible, and even if review_state had regressed to 'pending' the
    # #1565 dispatch-side guard would catch the recorded terminal verdict.
    second = dispatch_pending_reviews(board, cfg)
    third = dispatch_pending_reviews(board, cfg)
    assert second == []
    assert third == []
    assert len(fake_dispatch) == 1, (
        "dispatch_pending_reviews re-dispatched a review for already-"
        "approved work across reconcile ticks (#1565)"
    )


def test_redispatch_guard_self_heals_a_regressed_pending_review_state(
    fake_dispatch,
) -> None:
    """#1565 direct guard test: even if review_state regresses to 'pending'
    out from under a work row that already has a terminal verdict recorded
    on a completed review assignment, dispatch_pending_reviews must refuse
    to re-dispatch and must self-heal review_state back to 'done'."""
    work = _pending_work(1)[0]
    review = Assignment(
        machine_name="server",
        repo_name=work.repo_name,
        issue_number=work.issue_number,
        issue_title="[review] work",
        assignment_id="rev-w1",
        status="done",
        type="review",
        review_of_assignment_id=work.assignment_id,
        review_verdict="approve",
        dispatched_at=0.0,
        finished_at=1.0,
    )
    # Simulate the clobber shape directly: the work row's review_state is
    # back at 'pending' despite the review above already carrying a
    # terminal verdict.
    work.review_state = "pending"
    board = Board(completed=[work, review])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert out == []
    assert fake_dispatch == []
    assert work.review_state == "done"
    assert work.review_verdict == "approve"


def test_redispatch_guard_self_heals_a_different_leg_sharing_the_approved_commit(
    fake_dispatch,
) -> None:
    """#4328: a FIX leg (a different assignment id than the one the
    approving review named) shares its predecessor's exact head — e.g. a
    Test-failure retry that needed no code change at all. The #1565
    backstop must self-heal it to 'done' the same as an exact-identity
    match, or it stays eligible forever while #4002's own dispatch gate
    (`coord.merge_queue.head_already_approved`) refuses every attempt to
    actually review it — the permanently-wedged disagreement #4328
    reported."""
    original = _pending_work(1)[0]
    original.assignment_id = "leg-a"
    original.status = "done"
    review = Assignment(
        machine_name="server",
        repo_name=original.repo_name,
        issue_number=original.issue_number,
        issue_title="[review] work",
        assignment_id="rev-leg-a",
        status="done",
        type="review",
        review_of_assignment_id="leg-a",
        review_verdict="approve",
        review_head_sha="deadbeef",
        dispatched_at=0.0,
        finished_at=1.0,
    )
    fix_leg = Assignment(
        machine_name="server",
        repo_name=original.repo_name,
        issue_number=original.issue_number,
        issue_title=original.issue_title,
        assignment_id="leg-b",
        status="done",
        type="work",
        branch=original.branch,
        review_state="pending",
        test_state="passed",
        test_head_sha="deadbeef",
        dispatched_at=10.0,
        finished_at=20.0,
    )
    board = Board(completed=[original, review, fix_leg])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert out == []
    assert fake_dispatch == []
    assert fix_leg.review_state == "done"
    assert fix_leg.review_verdict == "approve"


def test_dispatch_pending_reviews_includes_mock_author(fake_dispatch) -> None:
    """#930 fix: the bulk/auto dispatch path (`coord notify`, `reconcile()`)
    must pick up a completed `type="mock-author"` (Gate A) row the same as
    ordinary work — previously the ``eligible`` filter hard-required
    ``type == "work"`` so a Gate A branch could never get an automatic
    review."""
    mock_author = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=930,
        issue_title="Gate A mock",
        assignment_id="ma-2",
        status="done",
        branch="ms-5-gate-a",
        type="mock-author",
        review_state=None,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    board = Board(completed=[mock_author])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert len(out) == 1
    assert fake_dispatch == ["ma-2"]
    assert mock_author.review_state == "dispatched"


def test_dispatch_pending_reviews_includes_test_author(fake_dispatch) -> None:
    """#1141 fix: the bulk/auto dispatch path (`coord notify`, `reconcile()`)
    must pick up a completed `type="test-author"` (#931, per-issue JIT
    acceptance-slice authoring) row the same as ordinary work — previously
    the ``eligible`` filter didn't include ``test-author`` so a JIT slice
    could never get an automatic review, the silent stall confirmed live on
    PR #1139 (epic #1117/ms-37 retrofit)."""
    test_author = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1117,
        issue_title="ms-37 acceptance slice",
        assignment_id="ta-2",
        status="done",
        branch="ms-37-test-author",
        type="test-author",
        review_state=None,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    board = Board(completed=[test_author])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert len(out) == 1
    assert fake_dispatch == ["ta-2"]
    assert test_author.review_state == "dispatched"


def test_dispatch_pending_reviews_skips_interactive_work(fake_dispatch) -> None:
    """#555: an *interactive* (provider_name='claude-pty') work completion must
    NOT get a headless auto-review — its review is human-attended. An
    otherwise-identical non-interactive row still dispatches one."""
    interactive = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=541,
        issue_title="interactive work",
        assignment_id="w-interactive",
        status="done",
        branch="issue-541-x",
        type="work",
        review_state=None,
        provider_name="claude-pty",
        dispatched_at=0.0,
        finished_at=1.0,
    )
    headless = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=542,
        issue_title="headless work",
        assignment_id="w-headless",
        status="done",
        branch="issue-542-x",
        type="work",
        review_state=None,
        provider_name=None,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    board = Board(completed=[interactive, headless])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert len(out) == 1
    assert fake_dispatch == ["w-headless"]  # only the non-interactive row
    assert interactive.review_state is None  # never eligible → untouched
    assert headless.review_state == "dispatched"


def test_dispatch_pending_reviews_skips_a_leg_superseded_by_a_newer_one(
    fake_dispatch,
) -> None:
    """A STALE work-like leg left eligible
    (``review_state`` still ``None``/``pending``) after a LATER leg on the
    same issue has already finished must never get its own review dispatch
    — that targets the wrong (superseded) head and races the real
    dispatch for the newest leg on the same branch. Only the newest done
    leg is eligible; its own `review_of_assignment_id` (set by
    `fake_dispatch`'s stub, mirroring the real `dispatch_review`) names it,
    never the stale one.
    """
    old_leg = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=70,
        issue_title="fix the thing",
        assignment_id="old-leg",
        status="done",
        branch="issue-70-x",
        type="work",
        review_state=None,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    newest_leg = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=70,
        issue_title="[ci-fix] fix the thing",
        assignment_id="newest-leg",
        status="done",
        branch="issue-70-x",
        type="work",
        review_state=None,
        dispatched_at=5.0,
        finished_at=6.0,
    )
    board = Board(completed=[old_leg, newest_leg])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert len(out) == 1
    assert fake_dispatch == ["newest-leg"]  # never the superseded old-leg
    assert out[0].review_of_assignment_id == "newest-leg"
    assert newest_leg.review_state == "dispatched"
    # The stale leg is left exactly as it was found — nothing dispatched,
    # nothing silently healed/skipped on its behalf.
    assert old_leg.review_state is None


def test_bulk_review_eligibility_blockers_names_the_superseding_leg() -> None:
    """`coord diagnose --stage review` reads this reason verbatim (#3668's
    own "name WHICH guard is declining it" contract) — assert the superseded
    leg's blocker names the leg that superseded it, not a generic refusal.
    """
    old_leg = Assignment(
        machine_name="laptop", repo_name="api", issue_number=70,
        issue_title="fix the thing", assignment_id="old-leg",
        status="done", type="work", review_state=None,
        dispatched_at=0.0, finished_at=1.0,
    )
    newest_leg = Assignment(
        machine_name="laptop", repo_name="api", issue_number=70,
        issue_title="[ci-fix] fix the thing", assignment_id="newest-leg",
        status="done", type="work", review_state=None,
        dispatched_at=5.0, finished_at=6.0,
    )
    from coord.review import bulk_review_eligibility_blockers

    board = Board(completed=[old_leg, newest_leg])

    reasons = bulk_review_eligibility_blockers(old_leg, board, gate_test=False)

    assert any("newest-leg" in r for r in reasons)
    assert bulk_review_eligibility_blockers(newest_leg, board, gate_test=False) == []


def test_dispatch_pending_reviews_enforces_max_review_iterations(fake_dispatch) -> None:
    """#1612 step 2: dispatch_pending_reviews must enforce
    ``max_review_iterations`` itself, not only rely on
    ``run_for_fix_transition`` having checked it upstream — defense in depth
    for the fix-loop cap now that a held fix row is routed through here (the
    #1612 test-gate deferral hands review_state back to "pending" for this
    function to pick up). A row at/over the cap must not get a review even
    though it is otherwise perfectly eligible; a row still under the cap
    dispatches normally."""
    capped = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1612,
        issue_title="[fix-2] capped fix round",
        assignment_id="fix-capped",
        status="done",
        branch="issue-1612-fix",
        type="work",
        review_state=None,
        review_iteration=2,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    under_cap = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1613,
        issue_title="[fix-1] under-cap fix round",
        assignment_id="fix-under-cap",
        status="done",
        branch="issue-1613-fix",
        type="work",
        review_state=None,
        review_iteration=1,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    board = Board(completed=[capped, under_cap])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    cfg.pipeline.max_review_iterations = 2

    out = dispatch_pending_reviews(board, cfg)

    assert fake_dispatch == ["fix-under-cap"]  # capped row never reaches dispatch_review
    assert len(out) == 1
    assert under_cap.review_state == "dispatched"
    assert capped.review_state == "cap_hit"  # not left "pending" forever


def test_dispatch_pending_reviews_prefers_scoped_for_completed_fix_leg(
    fake_dispatch, monkeypatch,
) -> None:
    """#3161: a completed row that is itself a fix leg
    (``review_of_assignment_id`` set) tries the SCOPED path first — if it
    succeeds, the unconditional full ``dispatch_review`` this bulk loop used
    to always call must NOT run (the whole point: `dispatch_pending_reviews`
    is one of the two callers that used to win the race against
    `dispatch_scoped_reviews_for_queue` with a full review every time)."""
    scoped_calls: list[str] = []
    scoped_result = Assignment(
        machine_name="server", repo_name="api", issue_number=1,
        issue_title="[scoped-review] t", assignment_id="scoped-rev-1",
        status="running", type="review", review_of_assignment_id="w1",
        review_scoped=True, dispatched_at=0.0,
    )

    def _fake_scoped(completed, board, config, **kw):
        scoped_calls.append(completed.assignment_id)
        board.active.append(scoped_result)
        return scoped_result

    monkeypatch.setattr(
        "coord.review.maybe_scoped_review_for_completed_fix", _fake_scoped
    )

    fix_leg = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[ci-fix] t", assignment_id="cifix1", status="done",
        branch="issue-1-fix", type="work", review_state=None,
        review_of_assignment_id="w1", dispatched_at=0.0, finished_at=1.0,
    )
    board = Board(completed=[fix_leg])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert scoped_calls == ["cifix1"]
    assert fake_dispatch == []  # full dispatch_review never called
    assert out == [scoped_result]
    assert fix_leg.review_state == "dispatched"


def test_dispatch_pending_reviews_falls_back_to_full_when_scoped_declines(
    fake_dispatch, monkeypatch,
) -> None:
    """The scoped attempt returning None (no eligible merge-queue entry,
    guardrail declined, ...) must still fall back to the ordinary full
    review — the pre-#3161 behaviour, unchanged."""
    monkeypatch.setattr(
        "coord.review.maybe_scoped_review_for_completed_fix",
        lambda completed, board, config, **kw: None,
    )

    fix_leg = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="[fix-1] t", assignment_id="fix1", status="done",
        branch="issue-1-fix", type="work", review_state=None,
        review_of_assignment_id="w1", dispatched_at=0.0, finished_at=1.0,
    )
    board = Board(completed=[fix_leg])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert fake_dispatch == ["fix1"]
    assert len(out) == 1
    assert fix_leg.review_state == "dispatched"


def test_dispatch_pending_reviews_skips_scoped_check_for_first_time_completion(
    fake_dispatch, monkeypatch,
) -> None:
    """A first-time work completion (no ``review_of_assignment_id`` — it has
    never been reviewed, so nothing could possibly be scoped against it)
    must never even attempt the scoped path — asserts by making the scoped
    hook explode if it's called at all."""
    def _boom(completed, board, config, **kw):
        raise AssertionError("scoped path must not be attempted for a first-time completion")

    monkeypatch.setattr(
        "coord.review.maybe_scoped_review_for_completed_fix", _boom
    )

    fresh_work = Assignment(
        machine_name="laptop", repo_name="api", issue_number=1,
        issue_title="t", assignment_id="w1", status="done",
        branch="issue-1-fix", type="work", review_state=None,
        dispatched_at=0.0, finished_at=1.0,
    )
    board = Board(completed=[fresh_work])
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    out = dispatch_pending_reviews(board, cfg)

    assert fake_dispatch == ["w1"]
    assert len(out) == 1


def test_flood_guard_caps_per_pass(fake_dispatch) -> None:
    board = Board(completed=_pending_work(10))
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    out = dispatch_pending_reviews(board, cfg)
    assert len(out) == 5  # capped this pass
    pending = [c for c in board.completed if c.review_state in (None, "pending")]
    assert len(pending) == 5  # remainder held for the next pass
    # A second pass drains the rest (still under threshold).
    out2 = dispatch_pending_reviews(board, cfg)
    assert len(out2) == 5
    assert all(c.review_state == "dispatched" for c in board.completed)


def test_flood_guard_surge_gate_refuses_all(fake_dispatch) -> None:
    board = Board(completed=_pending_work(20))  # > flood_threshold
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    out = dispatch_pending_reviews(board, cfg)
    assert out == []
    assert fake_dispatch == []  # nothing dispatched
    assert all(c.review_state is None for c in board.completed)  # board untouched


def test_flood_guard_surge_gate_config_override(fake_dispatch) -> None:
    board = Board(completed=_pending_work(20))
    cfg = _flood_config(
        max_auto_dispatch_per_pass=5, flood_threshold=12, allow_review_flood=True
    )
    out = dispatch_pending_reviews(board, cfg)
    assert len(out) == 5  # surge gate overridden, per-pass cap still applies


def test_flood_guard_surge_gate_env_override(fake_dispatch, monkeypatch) -> None:
    monkeypatch.setenv("COORD_ALLOW_REVIEW_FLOOD", "1")
    board = Board(completed=_pending_work(20))
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    out = dispatch_pending_reviews(board, cfg)
    assert len(out) == 5


def test_flood_guard_threshold_zero_disables_surge_gate(fake_dispatch) -> None:
    board = Board(completed=_pending_work(50))
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=0)
    out = dispatch_pending_reviews(board, cfg)
    assert len(out) == 5  # no surge gate, but cap still bounds the pass


def test_flood_guard_skips_active_fix_followup(fake_dispatch) -> None:
    # #459: a row whose issue has a live work/conflict-fix is not eligible.
    rows = _pending_work(2)
    board = Board(
        completed=rows,
        active=[
            Assignment(
                machine_name="laptop",
                repo_name="api",
                issue_number=1,  # matches rows[0]
                issue_title="[fix-1] work 1",
                assignment_id="fix1",
                status="running",
                type="work",
            )
        ],
    )
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    out = dispatch_pending_reviews(board, cfg)
    assert len(out) == 1  # only issue #2 (issue #1 has an active fix)
    assert fake_dispatch == ["w2"]


def test_flood_guard_skips_active_fix_followup_keyed_on_the_child(
    fake_dispatch,
) -> None:
    """#1553 regression: the #459 guard must match a slice's retry.

    Both completed rows share the oracle-loop tracking issue's number
    (``issue_number=1120``) — that's how every JIT acceptance slice under one
    milestone is dispatched — but are attributed to different children via
    ``for_issue_number``. A generic ``coord retry`` of a *different* round for
    child #1124 lands on the board as ``type="work"`` carrying
    ``for_issue_number=1124`` (``coord.reconcile._reassign``), while
    ``issue_number`` stays the tracking issue. Before #1553's call-site fix,
    ``has_active_work_followup`` was invoked with the raw (tracking) issue
    number here, so it matched nothing (the active row's raw ``issue_number``
    also reads 1120, but effective-vs-raw comparisons no longer align) and
    silently let the review through against code that was actively being
    rewritten. Only #1124's round must be deferred; the sibling round for
    #1125, which has no active work, must still be dispatched.
    """
    rows = [
        Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=1120,  # shared tracking issue
            issue_title="[test-author] ms-38 slice #1124",
            assignment_id="w1124",
            status="done",
            branch="ms-38-acceptance",
            type="test-author",
            for_issue_number=1124,
            review_state=None,
            dispatched_at=0.0,
            finished_at=1.0,
        ),
        Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=1120,  # shared tracking issue
            issue_title="[test-author] ms-38 slice #1125",
            assignment_id="w1125",
            status="done",
            branch="ms-38-acceptance",
            type="test-author",
            for_issue_number=1125,
            review_state=None,
            dispatched_at=0.0,
            finished_at=1.0,
        ),
    ]
    board = Board(
        completed=rows,
        active=[
            Assignment(
                machine_name="laptop",
                repo_name="api",
                issue_number=1120,  # tracking issue, unchanged by the retry
                issue_title="[fix] retry of slice #1124",
                assignment_id="retry1124",
                status="running",
                type="work",
                for_issue_number=1124,  # attribution the retry inherits
            )
        ],
    )
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    out = dispatch_pending_reviews(board, cfg)
    assert len(out) == 1  # only #1125's round; #1124's is mid-rewrite
    assert fake_dispatch == ["w1125"]


def test_flood_guard_respects_test_gate(fake_dispatch) -> None:
    rows = _pending_work(4)
    rows[0].test_state = "passed"
    rows[1].test_state = "skipped"
    # rows[2], rows[3] have test_state=None → not eligible under an active gate
    board = Board(completed=rows)
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)
    out = dispatch_pending_reviews(board, cfg, test_gate_active=True)
    assert len(out) == 2
    assert sorted(fake_dispatch) == ["w1", "w2"]


def test_bulk_review_gate_activates_from_test_first_default(fake_dispatch) -> None:
    """Test-before-Review reorder: when default_gates orders Test before Review,
    the bulk path holds review until the work has a passed/skipped test verdict
    — no explicit test_gate_active flag needed."""
    rows = _pending_work(3)
    rows[0].test_state = "passed"
    # rows[1], rows[2] untested → held by the config-driven gate.
    board = Board(completed=rows)
    cfg = Config(
        repos=[],
        machines=[],
        reviews=ReviewsConfig(max_auto_dispatch_per_pass=5, flood_threshold=12),
        pipeline=PipelineConfig(default_gates=["test", "review", "merge"]),
    )
    out = dispatch_pending_reviews(board, cfg)
    assert len(out) == 1
    assert fake_dispatch == ["w1"]
    # The untested rows stay pending for a later pass (after they're tested).
    assert rows[1].review_state in (None, "pending")
    assert rows[2].review_state in (None, "pending")


def test_mock_author_auto_skips_test_gate(fake_dispatch) -> None:
    """#1076: a completed `type="mock-author"` (Gate A) row never gets a real
    Test-gate verdict — a contract/fixture-only diff matches no smoke
    capability rule by construction — so under an active test-precedes-review
    gate it must be auto-backfilled to test_state="skipped" and dispatched,
    not silently excluded from `eligible` forever."""
    mock_author = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1076,
        issue_title="Gate A mock",
        assignment_id="ma-gate-a",
        status="done",
        branch="ms-9-gate-a",
        type="mock-author",
        review_state=None,
        test_state=None,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    board = Board(completed=[mock_author])
    cfg = Config(
        repos=[],
        machines=[],
        reviews=ReviewsConfig(max_auto_dispatch_per_pass=5, flood_threshold=12),
        pipeline=PipelineConfig(default_gates=["test", "review", "merge"]),
    )

    out = dispatch_pending_reviews(board, cfg)

    assert len(out) == 1
    assert fake_dispatch == ["ma-gate-a"]
    assert mock_author.test_state == "skipped"
    assert mock_author.review_state == "dispatched"


def test_mock_author_auto_skip_does_not_weaken_work_gate(fake_dispatch) -> None:
    """#1076: the mock-author auto-skip must not leak onto `type="work"` rows
    — the test gate keeps holding untested real-code completions exactly as
    before."""
    mock_author = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1076,
        issue_title="Gate A mock",
        assignment_id="ma-gate-a",
        status="done",
        branch="ms-9-gate-a",
        type="mock-author",
        review_state=None,
        test_state=None,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    work = _pending_work(1)[0]  # type="work", test_state=None
    board = Board(completed=[mock_author, work])
    cfg = Config(
        repos=[],
        machines=[],
        reviews=ReviewsConfig(max_auto_dispatch_per_pass=5, flood_threshold=12),
        pipeline=PipelineConfig(default_gates=["test", "review", "merge"]),
    )

    out = dispatch_pending_reviews(board, cfg)

    assert len(out) == 1
    assert fake_dispatch == ["ma-gate-a"]
    assert mock_author.test_state == "skipped"
    assert work.test_state is None
    assert work.review_state in (None, "pending")


def test_test_author_auto_skips_test_gate(fake_dispatch) -> None:
    """#1152: a completed `type="test-author"` (per-issue JIT acceptance-slice
    authoring, #931) row is the same shape as a mock-author completion — a
    fixture/test-only diff that matches no smoke capability rule by
    construction — so it must be auto-backfilled to test_state="skipped" and
    dispatched too, the same as #1076 already does for mock-author."""
    test_author = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1152,
        issue_title="JIT acceptance slice",
        assignment_id="ta-jit",
        status="done",
        branch="issue-1152-jit-slice",
        type="test-author",
        review_state=None,
        test_state=None,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    board = Board(completed=[test_author])
    cfg = Config(
        repos=[],
        machines=[],
        reviews=ReviewsConfig(max_auto_dispatch_per_pass=5, flood_threshold=12),
        pipeline=PipelineConfig(default_gates=["test", "review", "merge"]),
    )

    out = dispatch_pending_reviews(board, cfg)

    assert len(out) == 1
    assert fake_dispatch == ["ta-jit"]
    assert test_author.test_state == "skipped"
    assert test_author.review_state == "dispatched"


def test_test_author_auto_skip_does_not_weaken_work_gate(fake_dispatch) -> None:
    """#1152: the test-author auto-skip must not leak onto `type="work"` rows
    — the test gate keeps holding untested real-code completions exactly as
    before, same invariant #1076 established for mock-author."""
    test_author = Assignment(
        machine_name="laptop",
        repo_name="api",
        issue_number=1152,
        issue_title="JIT acceptance slice",
        assignment_id="ta-jit",
        status="done",
        branch="issue-1152-jit-slice",
        type="test-author",
        review_state=None,
        test_state=None,
        dispatched_at=0.0,
        finished_at=1.0,
    )
    work = _pending_work(1)[0]  # type="work", test_state=None
    board = Board(completed=[test_author, work])
    cfg = Config(
        repos=[],
        machines=[],
        reviews=ReviewsConfig(max_auto_dispatch_per_pass=5, flood_threshold=12),
        pipeline=PipelineConfig(default_gates=["test", "review", "merge"]),
    )

    out = dispatch_pending_reviews(board, cfg)

    assert len(out) == 1
    assert fake_dispatch == ["ta-jit"]
    assert test_author.test_state == "skipped"
    assert work.test_state is None
    assert work.review_state in (None, "pending")


# ── Flood guard: config parsing ──────────────────────────────────────────────


def test_reviews_config_flood_guard_defaults(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.reviews.max_auto_dispatch_per_pass == 5
    assert cfg.reviews.flood_threshold == 12
    assert cfg.reviews.allow_review_flood is False


def test_reviews_config_flood_guard_custom(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "reviews:\n"
        "  max_auto_dispatch_per_pass: 3\n"
        "  flood_threshold: 25\n"
        "  allow_review_flood: true\n"
    )
    cfg = load(p)
    assert cfg.reviews.max_auto_dispatch_per_pass == 3
    assert cfg.reviews.flood_threshold == 25
    assert cfg.reviews.allow_review_flood is True


def test_reviews_config_rejects_negative_flood_threshold(tmp_path: Path) -> None:
    from coord.config import ConfigError

    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "reviews:\n  flood_threshold: -1\n"
    )
    with pytest.raises(ConfigError, match="flood_threshold must be a non-negative integer"):
        load(p)


def test_reviews_config_rejects_bool_for_int_field(tmp_path: Path) -> None:
    from coord.config import ConfigError

    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "reviews:\n  max_auto_dispatch_per_pass: true\n"
    )
    with pytest.raises(ConfigError, match="max_auto_dispatch_per_pass must be a non-negative integer"):
        load(p)


# ── #1488: review-reaffirm sanity bound config ──────────────────────────────


def test_reviews_config_reaffirm_max_diff_lines_default(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.reviews.reaffirm_max_diff_lines == 300


def test_reviews_config_reaffirm_max_diff_lines_custom(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "reviews:\n  reaffirm_max_diff_lines: 50\n"
    )
    cfg = load(p)
    assert cfg.reviews.reaffirm_max_diff_lines == 50


def test_reviews_config_rejects_negative_reaffirm_max_diff_lines(tmp_path: Path) -> None:
    from coord.config import ConfigError

    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
        "reviews:\n  reaffirm_max_diff_lines: -1\n"
    )
    with pytest.raises(
        ConfigError, match="reaffirm_max_diff_lines must be a non-negative integer"
    ):
        load(p)


# ── #586: branch-not-on-remote guard in dispatch_review ─────────────────────


def test_dispatch_review_routes_back_to_worker_when_branch_not_on_remote(
    two_machine_config: Config,
) -> None:
    """When the branch isn't on the remote, review is routed back to the
    original worker machine (which has it locally) rather than dispatching
    to a different machine that would crash in 2 seconds."""
    board = Board()
    completed = _completed_assignment(machine="laptop", branch="issue-1-fix")
    client = _FakeHTTPClient({"id": "review-local-1"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 10, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        # Simulate branch absent on remote.
        remote_branch_checker=lambda repo, branch: False,
    )

    assert result is not None
    # Must have routed to the worker's own machine, not the other one.
    assert result.machine_name == "laptop"
    # Exactly one HTTP call, to laptop.tail (the worker machine).
    assert len(client.calls) == 1
    url, _ = client.calls[0]
    assert "laptop.tail" in url


def test_dispatch_review_blocks_and_sets_state_when_branch_not_on_remote_and_worker_unavailable(
    two_machine_config: Config,
) -> None:
    """When branch isn't on remote AND the original worker machine is absent
    from config, dispatch_review must return None and set
    review_state='branch_not_on_remote' so coord status surfaces a visible
    error instead of silently failing."""
    # Build a config where only one machine exists (NOT the original worker).
    from dataclasses import replace as dc_replace
    single_machine_cfg = dc_replace(
        two_machine_config,
        machines=[
            Machine(
                name="server", host="server.tail",
                capabilities=["python"], repos=["api"],
                repo_paths={"api": "/srv/api"},
            ),
        ],
    )
    board = Board()
    # Completed assignment was done on "laptop" which is no longer in config.
    completed = _completed_assignment(machine="laptop", branch="issue-1-fix")

    result = dispatch_review(
        completed, board, single_machine_cfg,
        http_client=_FakeHTTPClient({"id": "should-not-fire"}),
        pr_lookup=lambda repo_github, **kw: {"number": 10, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: False,
    )

    assert result is None
    assert board.active == []
    assert completed.review_state == "branch_not_on_remote"


def test_dispatch_review_branch_not_on_remote_leaves_review_pending_when_worker_is_cordoned(
    two_machine_config: Config,
) -> None:
    """#3599 blocking review finding: when the branch isn't on the remote
    and the ONLY candidate that could take it (the original worker) is
    cordoned for a release — not explicitly paused, not quiet-hours
    covered — the sticky `review_state="branch_not_on_remote"` must NOT be
    set. That state is denied forever: bulk review dispatch only ever
    reconsiders `review_state in (None, "pending")`, and nothing resets
    this value once set, even after the branch is pushed and the cordon
    lifts. A cordon is this fleet's own bounded, self-clearing drain
    mechanism, so the honest answer is to leave the row pending so a later
    tick genuinely retries it."""
    from coord.machine_pause import local_set_cordon

    local_set_cordon("laptop", target_version="0.5.598")

    board = Board()
    completed = _completed_assignment(machine="laptop", branch="issue-1-fix")

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "should-not-fire"}),
        pr_lookup=lambda repo_github, **kw: {"number": 10, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: False,
    )

    assert result is None
    assert board.active == []
    # The whole point: NOT the sticky state — left exactly as it started
    # (None/pending) so bulk dispatch reconsiders this row on a later tick.
    assert completed.review_state != "branch_not_on_remote"
    assert "cordon" in (completed.review_dispatch_reason or "").lower()


def test_dispatch_review_branch_not_on_remote_recovers_once_the_cordon_lifts(
    two_machine_config: Config,
) -> None:
    """End-to-end consequence of the fix above: once the cordon that caused
    the dead end is cleared AND the branch is pushed, the review genuinely
    dispatches on a later tick — the exact assertion the #3599 review
    called for, not just the picker-level denial."""
    from coord.machine_pause import local_clear_cordon, local_set_cordon

    local_set_cordon("laptop", target_version="0.5.598")

    board = Board()
    completed = _completed_assignment(machine="laptop", branch="issue-1-fix")

    first = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "should-not-fire"}),
        pr_lookup=lambda repo_github, **kw: {"number": 10, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: False,
    )
    assert first is None
    assert completed.review_state != "branch_not_on_remote"

    local_clear_cordon("laptop")
    client = _FakeHTTPClient({"id": "review-local-1"})
    second = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 10, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: False,
    )
    assert second is not None, (
        "the review must still be dispatchable once the cordon clears — a "
        "sticky branch_not_on_remote state here would require a human to "
        "intervene for what the cordon's own TTL already resolves"
    )
    assert second.machine_name == "laptop"


def test_dispatch_review_branch_not_on_remote_still_sets_sticky_state_when_worker_is_paused(
    two_machine_config: Config,
) -> None:
    """The flip side of the cordon-only carve-out above: an EXPLICIT
    `coord pause` on the worker machine (not a cordon) is an operator
    decision that needs a human to undo, so the pre-#3599 durable
    `branch_not_on_remote` behaviour must still fire — this doesn't
    regress into never blocking at all."""
    from coord.machine_pause import local_pause

    local_pause("laptop")

    board = Board()
    completed = _completed_assignment(machine="laptop", branch="issue-1-fix")

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "should-not-fire"}),
        pr_lookup=lambda repo_github, **kw: {"number": 10, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: False,
    )

    assert result is None
    assert board.active == []
    assert completed.review_state == "branch_not_on_remote"


def test_dispatch_review_passes_through_normally_when_branch_on_remote(
    two_machine_config: Config,
) -> None:
    """When branch IS on remote, the normal cross-machine dispatch path runs."""
    board = Board()
    completed = _completed_assignment(machine="laptop", branch="issue-1-fix")
    client = _FakeHTTPClient({"id": "review-remote-1"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 10, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        # Branch exists on remote — normal cross-machine routing.
        remote_branch_checker=lambda repo, branch: True,
    )

    assert result is not None
    assert result.machine_name == "server"  # different from worker (laptop)


# ── #904: fall-through loop + health-check pre-filter ───────────────────────


def test_dispatch_review_includes_machine_advertising_empty_repos_list(
    two_machine_config: Config,
) -> None:
    """#1485: an empty ``/health`` ``repos`` list means "no local
    coordinator.yml" (the expected state for a worker-only machine —
    coordinator.yml lives on dellserver only), NOT "handles nothing". This
    matches the agent's own semantics in ``AgentServer.assign``
    (``if self.repos and ...`` — empty is falsy, meaning unrestricted).

    When ``server`` (the preferred different-machine candidate) advertises an
    empty repo list, ``dispatch_review`` must still select it — not skip it
    and fall through to ``laptop``."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "empty-health-1"})

    def _health(host: str) -> list[str] | None:
        # server correctly has no local coordinator.yml — advertises [].
        if "server" in host:
            return []
        return ["api"]

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 7, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        health_checker=_health,
    )

    assert result is not None
    # server was NOT filtered — empty repos list means "unrestricted".
    assert result.machine_name == "server"
    assert result.assignment_id == "empty-health-1"
    assert len(client.calls) == 1
    url, _ = client.calls[0]
    assert "server.tail" in url


def test_dispatch_review_skips_machine_advertising_other_repo_in_health(
    two_machine_config: Config,
) -> None:
    """Fix #2 (PREVENTATIVE, #904), preserved by #1485: a candidate whose
    /health advertises a *non-empty* repos list that omits the target repo is
    still a genuine config-drift signal and is skipped before any POST
    attempt.

    When ``server`` (the preferred different-machine candidate) advertises
    ``["other-repo"]``, ``dispatch_review`` should skip it and fall through to
    ``laptop`` (the worker's own machine) rather than dispatching a
    guaranteed-400 POST."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "health-filter-1"})

    def _health(host: str) -> list[str] | None:
        # server is genuinely drifted: /health lists a different repo set.
        if "server" in host:
            return ["other-repo"]
        return ["api"]          # laptop advertises "api" correctly

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 7, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        health_checker=_health,
    )

    assert result is not None
    # server was filtered by health check; dispatch fell through to laptop.
    assert result.machine_name == "laptop"
    assert result.assignment_id == "health-filter-1"
    # Only ONE POST — to laptop; server was excluded before any network call.
    assert len(client.calls) == 1
    url, _ = client.calls[0]
    assert "laptop.tail" in url
    assert "server.tail" not in url


# ── #3371: credential-health skip ────────────────────────────────────────────


def test_dispatch_review_skips_candidate_with_dead_claude_credential(
    two_machine_config: Config,
) -> None:
    """#3371: a candidate a live probe confirms has a dead claude credential
    is skipped, exactly like a repo-advertising config-drift signal —
    dispatch_review falls through to the next candidate instead of routing
    (and burning a wasted turn-1 failure on) a known-dead host."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "cred-filter-1"})

    def _credential_ok(host: str) -> bool:
        # server's claude credential is confirmed dead.
        return "server" not in host

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 7, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        health_checker=lambda host: None,  # opt out of the unrelated #904 repo check
        credential_fetcher=_credential_ok,
    )

    assert result is not None
    # server was filtered by the credential probe; dispatch fell through to laptop.
    assert result.machine_name == "laptop"
    assert result.assignment_id == "cred-filter-1"
    assert len(client.calls) == 1
    url, _ = client.calls[0]
    assert "laptop.tail" in url
    assert "server.tail" not in url


def test_dispatch_review_includes_machine_when_health_probe_fails(
    two_machine_config: Config,
) -> None:
    """Fail-open must not regress (#1485): when the health probe itself fails
    (returns ``None``, e.g. network error or timeout), the candidate is still
    included rather than excluded."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _FakeHTTPClient({"id": "probe-failed-1"})

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 7, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        health_checker=lambda host: None,
    )

    assert result is not None
    # server (the preferred candidate) was included despite the failed probe.
    assert result.machine_name == "server"
    assert result.assignment_id == "probe-failed-1"


def test_dispatch_review_falls_through_to_second_candidate_on_400(
    two_machine_config: Config,
) -> None:
    """Fix #1 (PRIMARY, #904): when the first reviewer candidate returns a 400
    'does not handle repo' response, ``dispatch_review`` retries with the next
    candidate instead of silently returning None and leaving review_state as
    'pending'.

    ``http_client=`` is the existing injection seam; the test stubs it so
    ``server.tail`` 400s and ``laptop.tail`` succeeds."""
    board = Board()
    completed = _completed_assignment(machine="laptop")

    client = _FallThroughClient(
        reject_fragment="server.tail",
        success_payload={"id": "fallthrough-review-1"},
    )

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 5, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        # Bypass health pre-filter so only the POST rejection drives fall-through.
        health_checker=lambda host: None,
    )

    assert result is not None
    assert result.machine_name == "laptop"
    assert result.assignment_id == "fallthrough-review-1"
    # Two POST calls — first to server (rejected), then to laptop (accepted).
    assert len(client.calls) == 2
    assert any("server.tail" in url for url in client.calls), (
        "expected a POST to server.tail (the first, rejected candidate)"
    )
    assert any("laptop.tail" in url for url in client.calls), (
        "expected a POST to laptop.tail (the fall-through candidate)"
    )
    # Review assignment is on the board.
    assert result in board.active
    assert result.review_of_assignment_id == completed.assignment_id


def test_dispatch_review_sets_stall_state_when_all_candidates_rejected(
    two_machine_config: Config,
) -> None:
    """Fix #1 + exhaustion (#904): when ALL reviewer candidates 400, the work
    row's ``review_state`` is set to ``'no_eligible_reviewer'`` (NOT left as
    ``'pending'``), so the pending-review loop stops silently retrying and
    ``coord status`` can surface an actionable error.

    Returns None (same contract as before) but the stall state is now visible."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _AllRejectingClient()

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 3, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        # Bypass health pre-filter so the POST 400 is the signal.
        health_checker=lambda host: None,
    )

    assert result is None
    assert board.active == []
    # Stall state set — NOT left as None/pending.
    assert completed.review_state == "no_eligible_reviewer", (
        f"expected 'no_eligible_reviewer', got {completed.review_state!r}"
    )
    # Both candidates were tried — not just the first.
    assert len(client.calls) == 2, (
        f"expected 2 POST attempts (one per candidate), got {len(client.calls)}"
    )


def test_dispatch_review_leaves_pending_when_all_candidates_5xx(
    two_machine_config: Config,
) -> None:
    """Fix #2 (#904): a 5xx from every candidate is a TRANSIENT failure (agent
    mid-restart, unhandled exception, etc.) — it says nothing about whether
    this agent/repo pairing is valid, unlike a 4xx.  ``dispatch_review`` must
    NOT set ``review_state='no_eligible_reviewer'`` in this case; the row
    should stay eligible (``review_state`` untouched / still pending) so the
    next reconcile/notify pass retries automatically, exactly like the
    existing network-unreachable branch."""
    board = Board()
    completed = _completed_assignment(machine="laptop")
    client = _AllServerErrorClient()

    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=client,
        pr_lookup=lambda repo_github, **kw: {"number": 3, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
        health_checker=lambda host: None,
    )

    assert result is None
    assert board.active == []
    # NOT 'no_eligible_reviewer' — a 5xx is transient, not a definitive
    # rejection, so the caller (dispatch_pending_reviews) must retry it.
    assert completed.review_state != "no_eligible_reviewer", (
        f"5xx must not be treated as a definitive rejection, got "
        f"review_state={completed.review_state!r}"
    )
    assert len(client.calls) == 2, (
        f"expected 2 POST attempts (one per candidate), got {len(client.calls)}"
    )


# ── #3668: newest-head review dispatch + claim release on a failed claim ────


def _test_first_config() -> Config:
    """Test-before-Review gate ON (the production default order) with the
    auto-loop enabled, so a fix leg is only review-eligible once its own
    Test verdict lands."""
    return Config(
        repos=[],
        machines=[],
        reviews=ReviewsConfig(max_auto_dispatch_per_pass=5, flood_threshold=12),
        pipeline=PipelineConfig(
            default_gates=["test", "review", "merge"], auto_loop=True,
        ),
    )


def _drive_to_request_changes_and_fix(fake_dispatch) -> tuple[Board, Assignment, Assignment]:
    """work → test-pass → review (request-changes) → fix work leg done.

    Returns ``(board, first_leg, fix_leg)`` with the fix leg completed but
    its Test verdict not yet recorded. The request-changes verdict goes
    through the real ``propagate_review_verdict`` bookkeeping; the fix leg
    has exactly the shape ``coord.auto_loop._dispatch_fix`` gives it
    (same branch, ``review_of_assignment_id`` → the leg it fixes)."""
    from coord.auto_loop import propagate_review_verdict

    cfg = _test_first_config()
    work = Assignment(
        machine_name="laptop", repo_name="vimcode", issue_number=1877,
        issue_title="t", assignment_id="103d0253cb07", status="done",
        branch="issue-1877-x", type="work", review_state=None,
        test_state="passed", dispatched_at=100.0, finished_at=110.0,
    )
    board = Board(completed=[work])

    first = dispatch_pending_reviews(board, cfg)
    assert [r.review_of_assignment_id for r in first] == ["103d0253cb07"]
    review = board.active.pop()
    review.status = "done"
    review.review_verdict = "request-changes"
    review.dispatched_at = 120.0
    board.completed.append(review)
    propagate_review_verdict(review, board, cfg, refresh_merge_queue=False)
    assert work.review_state == "done"
    assert work.review_verdict == "request-changes"

    fix = Assignment(
        machine_name="laptop", repo_name="vimcode", issue_number=1877,
        issue_title="[fix-1] t", assignment_id="61af6f3e3e39", status="done",
        branch="issue-1877-x", type="work", review_state=None,
        review_of_assignment_id="103d0253cb07", review_iteration=1,
        dispatched_at=130.0, finished_at=140.0,
    )
    board.completed.append(fix)
    return board, work, fix


def _poison_row_ahead(board: Board, monkeypatch) -> Assignment:
    """Put an unrelated eligible row AHEAD of everything on *board* whose
    review dispatch raises on every attempt (a gh/PR lookup that keeps
    failing) — ordinary fleet noise on a shared board."""
    import coord.review as review_mod

    poison = Assignment(
        machine_name="laptop", repo_name="api", issue_number=7,
        issue_title="unrelated", assignment_id="poison7", status="done",
        branch="issue-7-x", type="work", review_state=None,
        test_state="passed", dispatched_at=50.0, finished_at=60.0,
    )
    board.completed.insert(0, poison)
    inner = review_mod.dispatch_review

    def _dispatch(completed, board, config, **kw):
        if completed.assignment_id == "poison7":
            raise RuntimeError("gh pr list: HTTP 502")
        return inner(completed, board, config, **kw)

    monkeypatch.setattr(review_mod, "dispatch_review", _dispatch)
    return poison


def test_fix_leg_gets_its_own_review_after_its_test_passes(
    fake_dispatch, monkeypatch,
) -> None:
    """#3668 acceptance: work → test-pass → request-changes → fix work →
    test-pass dispatches a SECOND review, for the fix leg — on a realistic
    shared board, where another repo's eligible row sits ahead of the fix
    leg and its dispatch raises on every pass.

    Review round 1: on a clean board this flow already worked before #3668
    (the bulk pass picks up a pending, test-passed fix leg), so a clean-board
    version of this test proved nothing. What stalled the newest head at
    "[awaiting review]" — pending, test passed, no review row, no claim — is
    a pass that never reached it: one row's dispatch raising aborted the
    WHOLE bulk pass, every caller swallowed the exception, and the next tick
    rebuilt the same eligibility list in the same order and died on the same
    row. Fails on origin/main; passes once each row is isolated."""
    board, _work, fix = _drive_to_request_changes_and_fix(fake_dispatch)
    cfg = _test_first_config()
    poison = _poison_row_ahead(board, monkeypatch)

    # Fix leg's Test not in yet — correctly held.
    assert dispatch_pending_reviews(board, cfg) == []
    assert fix.review_state is None

    fix.test_state = "passed"
    second = dispatch_pending_reviews(board, cfg)

    assert fake_dispatch == ["103d0253cb07", "61af6f3e3e39"]
    assert [r.review_of_assignment_id for r in second] == ["61af6f3e3e39"]
    assert fix.review_state == "dispatched"
    # The failing row is left eligible for the next pass, not dropped.
    assert poison.review_state is None


def test_bulk_review_pass_isolates_a_row_whose_dispatch_raises(
    fake_dispatch, monkeypatch, caplog,
) -> None:
    """#3668: a raising row is logged and skipped; every other eligible row
    on the board — before AND after it — still gets its review, and the
    failure is retried on the next pass rather than silently dropped."""
    import logging

    board = Board(completed=_pending_work(3))
    poison = _poison_row_ahead(board, monkeypatch)
    cfg = _flood_config(max_auto_dispatch_per_pass=5, flood_threshold=12)

    with caplog.at_level(logging.ERROR, logger="coord.review"):
        out = dispatch_pending_reviews(board, cfg)

    assert sorted(r.review_of_assignment_id for r in out) == ["w1", "w2", "w3"]
    assert poison.review_state is None
    assert any(
        "poison7" in rec.getMessage() and "#3668" in rec.getMessage()
        for rec in caplog.records
    )
    # Next pass: the poisoned row is attempted again (and only it).
    assert dispatch_pending_reviews(board, cfg) == []
    assert fake_dispatch == ["w1", "w2", "w3"]


def test_bulk_review_eligibility_blockers_match_the_bulk_filter(fake_dispatch) -> None:
    """#3668: the predicate diagnose reports from IS the bulk filter — a
    pending, test-passed leg blocked only by a live work leg on the same
    issue names that leg, and is dispatched once the leg is gone."""
    from coord.review import bulk_review_eligibility_blockers

    board, _work, fix = _drive_to_request_changes_and_fix(fake_dispatch)
    fix.test_state = "passed"
    board.active.append(Assignment(
        machine_name="laptop", repo_name="vimcode", issue_number=1877,
        issue_title="t", assignment_id="ghost1", status="pending",
        type="work", branch="issue-1877-x",
    ))

    blockers = bulk_review_eligibility_blockers(fix, board, gate_test=True)
    assert len(blockers) == 1 and "ghost1" in blockers[0]
    assert dispatch_pending_reviews(board, _test_first_config()) == []

    board.active = [a for a in board.active if a.assignment_id != "ghost1"]
    assert bulk_review_eligibility_blockers(fix, board, gate_test=True) == []
    second = dispatch_pending_reviews(board, _test_first_config())
    assert [r.review_of_assignment_id for r in second] == ["61af6f3e3e39"]


def test_fix_leg_stuck_at_stale_dispatched_is_healed_and_reviewed(fake_dispatch) -> None:
    """#3668 (vimcode#1877): the newest leg read ``review_state="dispatched"``
    while no review of it existed anywhere — the bulk pass filtered it out on
    every tick and never even asked for a claim (2h12m stall). The newest
    head must be handed back to ``pending`` and dispatched."""
    board, _work, fix = _drive_to_request_changes_and_fix(fake_dispatch)
    fix.test_state = "passed"
    fix.review_state = "dispatched"  # stale — nothing was dispatched for it

    second = dispatch_pending_reviews(board, _test_first_config())

    assert fake_dispatch == ["103d0253cb07", "61af6f3e3e39"]
    assert [r.review_of_assignment_id for r in second] == ["61af6f3e3e39"]
    assert fix.review_state == "dispatched"
    assert any(
        r.type == "review" and r.review_of_assignment_id == "61af6f3e3e39"
        for r in board.active
    )


def test_stale_dispatched_heal_leaves_superseded_leg_alone(fake_dispatch) -> None:
    """Only the NEWEST done leg is healed — an older leg left at
    ``dispatched`` is superseded, and reviewing it is the wrong target."""
    from coord.review import heal_unreviewed_newest_work_legs

    board, work, fix = _drive_to_request_changes_and_fix(fake_dispatch)
    work.review_state = "dispatched"
    work.review_verdict = None
    # Drop the older leg's review so only "is it the newest?" decides.
    board.completed = [a for a in board.completed if a.type != "review"]
    fix.review_state = "dispatched"

    healed = heal_unreviewed_newest_work_legs(board)

    assert healed == ["61af6f3e3e39"]
    assert work.review_state == "dispatched"
    assert fix.review_state == "pending"


def test_stale_dispatched_heal_respects_scoped_review_of_newest_head(fake_dispatch) -> None:
    """A #3161 scoped re-review dispatched after the fix leg finished carries
    the OLDER leg's id but did review the newest head — no heal, no second
    (full) review on top of it."""
    from coord.review import heal_unreviewed_newest_work_legs

    board, _work, fix = _drive_to_request_changes_and_fix(fake_dispatch)
    fix.test_state = "passed"
    fix.review_state = "dispatched"
    board.active.append(Assignment(
        machine_name="server", repo_name="vimcode", issue_number=1877,
        issue_title="[scoped-review] t", assignment_id="scoped1",
        status="running", type="review",
        review_of_assignment_id="103d0253cb07", review_scoped=True,
        dispatched_at=150.0,
    ))

    assert heal_unreviewed_newest_work_legs(board) == []
    assert dispatch_pending_reviews(board, _test_first_config()) == []
    assert fix.review_state == "dispatched"
    assert fake_dispatch == ["103d0253cb07"]


def test_stale_dispatched_heal_respects_recorded_verdict(fake_dispatch, coord_db) -> None:
    """#3670 is not regressed: a leg whose verdict is already recorded in the
    DB is never handed back for a second review."""
    from coord.review import heal_unreviewed_newest_work_legs
    from coord.state import record_dispatched_assignment, record_work_review_verdict

    board, _work, fix = _drive_to_request_changes_and_fix(fake_dispatch)
    fix.review_state = "dispatched"
    record_dispatched_assignment(assignment=fix, repo_github="acme/vimcode")
    record_work_review_verdict(fix.assignment_id, "approve")

    assert heal_unreviewed_newest_work_legs(board) == []
    assert fix.review_state == "dispatched"


def test_stale_dispatched_heal_waits_out_grace_and_live_claim(
    fake_dispatch, coord_db,
) -> None:
    """No heal while the evidence could still be a dispatch in progress: a
    leg that only just finished, or one whose review-dispatch claim is held
    (a `dispatch_review` in flight right now)."""
    from coord.review import heal_unreviewed_newest_work_legs
    from coord.state import claim_review_dispatch

    board, _work, fix = _drive_to_request_changes_and_fix(fake_dispatch)
    fix.review_state = "dispatched"

    assert heal_unreviewed_newest_work_legs(board, now=fix.finished_at + 5.0) == []
    fix.finished_at = None
    assert heal_unreviewed_newest_work_legs(board) == []
    fix.finished_at = 140.0

    assert claim_review_dispatch(fix.assignment_id) is True
    assert heal_unreviewed_newest_work_legs(board) == []
    assert fix.review_state == "dispatched"


class _FakeDaemon:
    """Stands in for the `coord serve` daemon behind `post_record`, writing
    the (shared, in-memory) test DB exactly as the real endpoints would."""

    url = "http://daemon:7435"
    token = "t"

    def __init__(self) -> None:
        self.fail_next_claim_after_commit = False
        self.calls: list[str] = []

    def post_record(self, svc, path, payload, **kw):
        import httpx

        from coord import state

        self.calls.append(path)
        aid = payload["of_assignment_id"]
        if path == "/review-claim":
            claimed = state._claim_review_dispatch_local(
                aid, claimed_at=payload.get("claimed_at")
            )
            if self.fail_next_claim_after_commit:
                # The vimcode#1877 shape: the row landed, the response is a 503.
                self.fail_next_claim_after_commit = False
                request = httpx.Request("POST", f"{self.url}{path}")
                response = httpx.Response(503, request=request)
                raise httpx.HTTPStatusError(
                    "503 review-claim write failed: another row available",
                    request=request, response=response,
                )
            return {"ok": True, "claimed": claimed}
        if path == "/review-claim-release-own":
            released = state._release_own_review_claim_local(
                aid, float(payload["claimed_at"])
            )
            return {"ok": True, "released": bool(released)}
        if path == "/review-claim-release":
            state._release_review_dispatch_claim_local(aid)
            return {"ok": True}
        raise AssertionError(f"unexpected daemon path {path}")


@pytest.fixture
def fake_daemon(monkeypatch):
    import coord.client as cc

    daemon = _FakeDaemon()
    monkeypatch.setattr(cc, "resolve_board_service", lambda *a, **k: daemon)
    monkeypatch.setattr(cc, "post_record", daemon.post_record)
    return daemon


def test_review_claim_503_leaves_claim_released_so_retry_dispatches(
    fake_daemon, coord_db,
) -> None:
    """#3668 acceptance: a 503 from POST /review-claim — even one where the
    daemon's row had already landed — must not leave the claim held. An
    immediate retry wins the claim instead of denying with "lost the atomic
    dispatch-claim race"."""
    import httpx

    from coord.state import claim_review_dispatch, has_review_claim

    fake_daemon.fail_next_claim_after_commit = True
    with pytest.raises(httpx.HTTPStatusError):
        claim_review_dispatch("61af6f3e3e39")

    assert "/review-claim-release-own" in fake_daemon.calls
    assert has_review_claim("61af6f3e3e39") is False

    assert claim_review_dispatch("61af6f3e3e39") is True
    assert has_review_claim("61af6f3e3e39") is True


def test_review_claim_503_retry_dispatches_review(
    two_machine_config: Config, fake_daemon, coord_db, monkeypatch,
) -> None:
    """#3668 acceptance, end to end through `dispatch_review`: the first
    attempt dies on the 503, the immediate retry dispatches a review."""
    import httpx

    from coord import state

    # Only the claim seam is under test here — keep every other write local.
    real_route = state._route_write

    def _route(svc, endpoint, payload, **kw):
        if endpoint.startswith("/review-claim"):
            return real_route(svc, endpoint, payload, **kw)
        return None

    monkeypatch.setattr(state, "_route_write", _route)

    completed = _completed_assignment(machine="laptop")

    def _pr_lookup(repo_github, **kw):
        return {"number": 1, "url": "https://github.com/acme/api/pull/1", "existed": True}

    kwargs = dict(
        pr_lookup=_pr_lookup,
        claude_md_reader=lambda p: "",
        issue_body_fetcher=lambda repo, num: "",
        remote_branch_checker=lambda repo, branch: True,
    )

    fake_daemon.fail_next_claim_after_commit = True
    with pytest.raises(httpx.HTTPStatusError):
        dispatch_review(
            completed, Board(), two_machine_config,
            http_client=_FakeHTTPClient({"id": "unused"}), **kwargs,
        )

    retried = dispatch_review(
        completed, Board(), two_machine_config,
        http_client=_FakeHTTPClient({"id": "review-after-503"}), **kwargs,
    )
    assert retried is not None
    assert retried.review_of_assignment_id == completed.assignment_id


def test_failed_claim_never_releases_another_dispatchers_claim(
    fake_daemon, coord_db,
) -> None:
    """The release on failure is scoped to THIS attempt's own stamp — a claim
    a different dispatcher legitimately holds survives a failed attempt."""
    import httpx

    from coord.state import claim_review_dispatch, has_review_claim

    assert claim_review_dispatch("w-held") is True  # the other dispatcher

    fake_daemon.fail_next_claim_after_commit = True
    with pytest.raises(httpx.HTTPStatusError):
        claim_review_dispatch("w-held")  # loses the insert, then 503s

    assert has_review_claim("w-held") is True
    assert claim_review_dispatch("w-held") is False


def test_local_claim_commit_failure_undoes_row_even_when_rowcount_misread(
    coord_db, monkeypatch,
) -> None:
    """#3668: the local claim write's undo-on-commit-failure used to be gated
    on `cursor.rowcount` — the per-connection `sqlite3_changes()` value a
    concurrent thread on the shared connection can overwrite. With a
    rowcount misread as 0 and a failing commit, the just-inserted row was
    left pending and leaked. Now the undo is unconditional (scoped to this
    attempt's own stamp) and ownership is read back, not taken from
    rowcount."""
    import sqlite3

    from coord import sql, state

    if sql.detect_dialect(coord_db) != sql.DIALECT_SQLITE:
        pytest.skip("shared-connection rowcount race is SQLite-only")

    real_insert = sql.insert_ignore

    class _MisreadCursor:
        rowcount = 0

    def _insert(conn, table, columns, params):
        real_insert(conn, table, columns, params)
        return _MisreadCursor()

    monkeypatch.setattr(sql, "insert_ignore", _insert)

    # rowcount misread alone: ownership comes from the read-back.
    assert state.claim_review_dispatch("w-misread") is True
    state.release_review_dispatch_claim("w-misread")

    class _CommitFails:
        """Proxy whose commit raises the misattributed error once, then works."""

        def __init__(self, conn) -> None:
            self._conn = conn
            self.failed = False

        def commit(self):
            if not self.failed:
                self.failed = True
                raise sqlite3.DatabaseError("another row available")
            return self._conn.commit()

        def __getattr__(self, name):
            return getattr(self._conn, name)

    proxy = _CommitFails(coord_db)
    monkeypatch.setattr(state, "get_connection", lambda: proxy)
    monkeypatch.setattr(sql, "detect_dialect", lambda conn: sql.DIALECT_SQLITE)

    # The misattributed error is retried (#3668), and the retry re-claims
    # cleanly instead of reading its own abandoned row as "someone else's".
    assert state.claim_review_dispatch("w-commit") is True
    assert proxy.failed is True
    rows = coord_db.execute(
        "SELECT COUNT(*) FROM review_claims WHERE of_assignment_id='w-commit'"
    ).fetchone()[0]
    assert rows == 1


# ── #4089: a scoped re-review covering a leg blocks a second, full review ───


def _scoped_review_of(completed, *, aid="scoped-1", status="done", verdict="request-changes"):
    return Assignment(
        machine_name="precision",
        repo_name=completed.repo_name,
        issue_number=completed.issue_number,
        issue_title="[scoped-review] t",
        assignment_id=aid,
        status=status,
        type="review",
        review_of_assignment_id="older-round",
        review_scoped_work_id=completed.assignment_id,
        review_verdict=verdict,
        dispatched_at=(completed.dispatched_at or 0) + 10,
    )


@pytest.mark.parametrize("status", ["running", "done"])
def test_dispatch_review_skipped_when_scoped_review_covers_the_leg(
    two_machine_config: Config, status: str,
) -> None:
    """quadraui#2985: a scoped re-review finished on fix-1 at 14:16:56, its
    verdict not yet re-pointed onto the leg, and the stall detector's
    `dispatch_review(fix-1)` sent a second, full review 59s later."""
    completed = _completed_assignment()
    scoped = _scoped_review_of(completed, status=status)
    board = Board()
    (board.active if status == "running" else board.completed).append(scoped)
    result = dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "unused"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert result is None
    assert "scoped-1" in (completed.review_dispatch_reason or "")


def test_dispatch_review_not_blocked_by_a_failed_scoped_review(
    two_machine_config: Config,
) -> None:
    completed = _completed_assignment()
    board = Board()
    board.completed.append(
        _scoped_review_of(completed, status="failed", verdict=None)
    )
    dispatch_review(
        completed, board, two_machine_config,
        http_client=_FakeHTTPClient({"id": "unused"}),
        pr_lookup=lambda repo_github, **kw: {"number": 1, "url": "u", "existed": True},
        claude_md_reader=lambda p: None,
        issue_body_fetcher=lambda repo, num: "",
    )
    assert "scoped review" not in (completed.review_dispatch_reason or "")


def test_newest_leg_already_reviewed_survives_the_scoped_repoint() -> None:
    """quadraui#2985 fix-3: the first scoped review was re-pointed onto the
    leg it covered, so the sweep's `review_of == prior.review_of` dedupe
    stopped matching it and a second scoped review went out."""
    from coord.review import newest_leg_already_reviewed

    fix2 = Assignment(
        machine_name="m", repo_name="r", issue_number=7, issue_title="[fix-2] t",
        assignment_id="fix-2", status="done", type="work", dispatched_at=100.0,
    )
    prior = Assignment(
        machine_name="m", repo_name="r", issue_number=7, issue_title="[review] t",
        assignment_id="rev-fix-2", status="done", type="review",
        review_of_assignment_id="fix-2", review_verdict="request-changes",
        dispatched_at=150.0,
    )
    fix3 = replace(fix2, assignment_id="fix-3", issue_title="[fix-3] t", dispatched_at=200.0)
    scoped = replace(
        prior, assignment_id="scoped-fix-3", issue_title="[scoped-review] t",
        review_of_assignment_id="fix-3", review_scoped_work_id="fix-3",
        dispatched_at=300.0,
    )
    board = Board(completed=[fix2, prior, fix3])
    assert not newest_leg_already_reviewed(board, "r", 7, prior)
    board.completed.append(scoped)
    assert newest_leg_already_reviewed(board, "r", 7, prior)
    board.completed[-1] = replace(scoped, status="failed")
    assert not newest_leg_already_reviewed(board, "r", 7, prior)
