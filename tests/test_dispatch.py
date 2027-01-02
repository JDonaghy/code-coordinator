"""Tests for coord.dispatch — assignment dispatch and briefing."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace as dataclasses_replace
from unittest.mock import patch, MagicMock

import pytest

from coord import github_ops

from coord.config import (
    AcceptanceConfig,
    AcceptanceDriverConfig,
    Config,
    ModelsConfig,
    PipelineConfig,
    PreflightGuardConfig,
    PreflightGuardRepoConfig,
    ProviderDef,
    ProvidersConfig,
    ReviewsConfig,
    SmokeRule,
    SmokeTestsConfig,
    StackingConfig,
)
from coord.dispatch import (
    EPIC_DECOMPOSE_CONTRACT,
    UPSTREAM_GAP_BRIEFING_NOTE,
    WRONG_REPO_BRIEFING_NOTE,
    CapabilityRouting,
    CredentialRouting,
    DispatchRefused,
    backend_capability_from_title,
    dispatch,
    dispatch_with_retry,
    enforce_epic_dispatch_guard,
    enforce_model_provider_compatibility,
    enforce_oracle_readiness,
    enforce_preflight_guard,
    epic_decompose_briefing,
    fix_leg_should_run_as_workflow,
    post_briefing,
    resolve_dispatch_model,
    resolve_dispatch_model_alias,
    apply_liveness_reroute,
    caching_status_fetcher,
    route_work_by_capability,
    route_work_by_credential,
    route_work_by_liveness,
)
from coord.decomposition_chat import (
    SIZE_TRIAGE_PENDING_MARKER,
    SizeTriageError,
    is_size_triage_pending_reason,
    size_triage_review_target_for,
)
from coord.milestone_order import WorkOrder, WorkOrderNode
from coord.models import (
    EPIC_DECOMPOSE_TYPE,
    MODE_SINGLE,
    MODE_WORKFLOW,
    MODE_WORKFLOW_DEGRADED,
    Assignment,
    Board,
    Machine,
    Proposal,
    Repo,
    SplitChunk,
    SplitProposal,
    path_is_sealed_entry,
)
from coord.preflight_size import SplitVerification
from coord.network import StatusResult
from coord.review import repo_focus_lines


@pytest.fixture(autouse=True)
def _gate_a_signed_off():
    """#2063: record the Gate-A human verdict these tests' fixtures imply.

    Every oracle-gate test in this module predates the sign-off gate and
    uses the literal ``"contract body"`` as the milestone's contract, with
    Gate A "satisfied" meaning only "the file exists". Approving exactly
    that content keeps them exercising the #1138/#1314 gates they were
    written for instead of tripping over the newer one — which has its own
    coverage in tests/test_gate_a.py. A no-driver repo never reaches this
    lookup at all, so the patch is inert for the rest of the module.
    """
    from coord.gate_a import contract_digest, make_record

    record = make_record(
        repo_name="api",
        milestone_number=37,
        verdict="approved",
        contract_sha=contract_digest("contract body"),
        now=1000.0,
    ).to_dict()
    with patch("coord.state.get_gate_a_approval", return_value=record):
        yield


@pytest.fixture
def config() -> Config:
    return Config(
        repos=[
            Repo(name="api", github="acme/api"),
        ],
        machines=[
            Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            ),
        ],
    )


@pytest.fixture
def proposal() -> Proposal:
    return Proposal(
        id=1,
        machine_name="laptop",
        repo_name="api",
        issue_number=10,
        issue_title="Fix auth",
        rationale="best fit",
        files_likely=["auth.py"],
        briefing="Fix the auth module",
    )


class TestDispatch:
    @patch("coord.dispatch.httpx.post")
    def test_posts_to_agent_server(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        result = dispatch(proposal, config)
        # #324: dispatch() injects _provider_name metadata into the result dict
        # so callers can record it without re-resolving the config chain.
        assert result["ok"] is True
        assert "_provider_name" in result  # injected by dispatch()
        mock_post.assert_called_once()
        call_args = mock_post.call_args
        assert "laptop.tailnet" in call_args.args[0]
        payload = call_args.kwargs["json"]
        assert payload["issue_number"] == 10
        assert payload["repo_path"] == "/home/user/src/api"
        assert payload["files_allowed"] == ["auth.py"]
        assert "files_likely" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_prepends_issue_context(
        self, mock_post: MagicMock, config: Config, proposal: Proposal, coord_db,
    ) -> None:
        # #603: a -p WORK briefing carries the per-issue context digest at the top.
        from coord import state

        state._add_issue_context_entry_local(
            "api", 10, "depends on lib #99 (commit abc); do X first", pinned=True
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert briefing.startswith("## ⚠️ Issue context")  # block at the top
        assert "depends on lib #99" in briefing
        assert "Fix the auth module" in briefing  # original briefing preserved below

    @patch("coord.dispatch.httpx.post")
    def test_work_briefing_carries_the_upstream_gap_marker_contract(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """#3676: every work worker is told about BLOCKED_ON_UPSTREAM (and
        that no PENDING_* draft is wanted); a non-work leg is not."""
        mock_post.return_value = MagicMock(json=MagicMock(return_value={"ok": True}))
        dispatch(proposal, config)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert briefing.endswith(UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE)
        assert "BLOCKED_ON_UPSTREAM: <repo>:" in briefing
        assert "PENDING_" in briefing
        # #3711: the sibling wrong-repo note tells a worker how to discover
        # `coord issue close-wrong-repo` — without it the command is
        # unreachable by the worker the capability is for.
        assert "coord issue close-wrong-repo" in briefing

        dispatch(dataclasses_replace(proposal, type="review"), config)
        assert "BLOCKED_ON_UPSTREAM" not in mock_post.call_args.kwargs["json"]["briefing"]
        assert "close-wrong-repo" not in mock_post.call_args.kwargs["json"]["briefing"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_no_context_when_none(
        self, mock_post: MagicMock, config: Config, proposal: Proposal, coord_db,
    ) -> None:
        # No context for the issue → briefing unchanged (no empty block noise).
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        assert mock_post.call_args.kwargs["json"]["briefing"] == "Fix the auth module" + UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE

    @patch("coord.dispatch.httpx.post")
    def test_payload_includes_repo_specific_review_focus(
        self, mock_post: MagicMock, proposal: Proposal, coord_db,
    ) -> None:
        """#3112: a work briefing for a repo with `reviews.repo_overrides`
        must carry the exact same rule text the reviewer's briefing gets —
        before this, `repo_overrides` was read in coord/review.py alone, so
        a worker could be reviewed against (and request-changes'd for) a
        rule it was never shown.
        """
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            reviews=ReviewsConfig(
                repo_overrides={
                    "api": [
                        "State that the new black-box test was observed "
                        "RED against unfixed develop.",
                    ],
                },
            ),
        )
        dispatch(proposal, cfg)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "observed RED against unfixed develop" in briefing
        assert "Fix the auth module" in briefing  # original briefing preserved
        # Shared-builder assertion (acceptance criterion #1): the exact same
        # lines `build_review_briefing` renders for the reviewer.
        for line in repo_focus_lines(cfg.reviews, "api"):
            assert line in briefing

    @patch("coord.dispatch.httpx.post")
    def test_payload_no_repo_focus_section_when_no_overrides_for_repo(
        self, mock_post: MagicMock, proposal: Proposal, coord_db,
    ) -> None:
        """Regression (#3112): a repo with reviews configured but no override
        entry for *this* repo gets no dangling/empty focus section."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            reviews=ReviewsConfig(repo_overrides={"other-repo": ["Some rule."]}),
        )
        dispatch(proposal, cfg)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert briefing == "Fix the auth module" + UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE
        assert "What the reviewer will grade you against" not in briefing
        assert "Repo-specific focus" not in briefing

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_default_branch(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#255: the dispatch payload must include the repo's configured
        default_branch so the agent doesn't fall back to a hardcoded "main"
        and silently route around `default_branch: develop` repos."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", default_branch="develop")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        dispatch(proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["branch"] == "develop", (
            f"#255: expected branch=develop in payload, got {payload.get('branch')!r}"
        )

    @patch("coord.dispatch.httpx.post")
    def test_payload_branch_falls_back_to_main_when_unset(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """When a repo doesn't specify default_branch, the payload still
        carries an explicit "main" so the agent never sees branch=None."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["branch"] == "main"

    @patch("coord.dispatch.httpx.post")
    def test_payload_branch_uses_feature_branch_for_opted_in_milestone(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#934: a repo that opted into the git model (develop_branch set)
        dispatches milestone work off `feature/ms-NN`, not `default_branch`."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(
                name="api", github="acme/api",
                default_branch="main", develop_branch="develop",
            )],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        milestone_proposal = dataclasses_replace(proposal, milestone_number=42)
        dispatch(milestone_proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["branch"] == "feature/ms-42"

    @patch("coord.dispatch.httpx.post")
    def test_payload_branch_ignores_milestone_when_repo_not_opted_in(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """#934: a repo without develop_branch configured is unaffected even
        when the proposal carries a milestone_number — today's behavior."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        milestone_proposal = dataclasses_replace(proposal, milestone_number=42)
        dispatch(milestone_proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["branch"] == "main"

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_target_branch_when_set(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """When proposal.target_branch is set, dispatch payload includes it
        so the agent checks out the explicit branch instead of slugifying the
        (possibly `[fix-N] …` / `[conflict-fix] …`-prefixed) issue title."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=206, issue_title="[fix-1] tui machines panel restart update",
            rationale="follow-up",
            target_branch="issue-206-tui-machines-panel-restart-update",
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["target_branch"] == "issue-206-tui-machines-panel-restart-update"

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_target_branch_when_unset(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """Older agents (pre-#target_branch) reject unknown kwargs in
        AssignmentSpec(**body), so the field must be omitted when not set."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "target_branch" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_pr_liveness_ensurer_called_for_a_branch_continuation(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """#4350: a follow-up dispatch landing on an EXISTING branch
        (`target_branch` set) must give *pr_liveness_ensurer* a chance to
        self-heal a closed PR before the leg's result lands there."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        calls: list[tuple[str, str]] = []

        def _ensurer(repo_github: str, branch: str) -> dict:
            calls.append((repo_github, branch))
            return {"number": 2090, "reopened": True}

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=206, issue_title="[fix-3] follow-up",
            rationale="follow-up",
            target_branch="issue-206-existing-branch",
        )
        dispatch(p, config, pr_liveness_ensurer=_ensurer)
        assert calls == [("acme/api", "issue-206-existing-branch")]
        # The dispatch itself must still go through unaffected.
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_pr_liveness_ensurer_not_called_for_a_fresh_branch(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """A brand-new branch (no `target_branch`) has never had a PR —
        nothing to self-heal yet, so the ensurer must not fire (that would
        risk opening a PR for a branch with no commits)."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        def _ensurer(repo_github: str, branch: str) -> dict:
            raise AssertionError("must not be called for a fresh branch")

        dispatch(proposal, config, pr_liveness_ensurer=_ensurer)
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_pr_liveness_ensurer_omitted_by_default_is_a_no_op(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """`None` (the default) performs no check at all — same opt-in
        shape as *status_fetcher*/*credential_fetcher*/*issue_liveness_
        fetcher*: every existing caller is unaffected until it opts in."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=206, issue_title="[fix-3] follow-up",
            rationale="follow-up",
            target_branch="issue-206-existing-branch",
        )
        dispatch(p, config)  # no pr_liveness_ensurer passed
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_pr_liveness_ensurer_failure_never_blocks_dispatch(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """#4350: self-healing is best-effort — GitHub being unreachable
        (or any other failure inside the ensurer) must never prevent the
        underlying leg from being dispatched."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        def _ensurer(repo_github: str, branch: str) -> dict:
            raise RuntimeError("gh: unreachable")

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=206, issue_title="[fix-3] follow-up",
            rationale="follow-up",
            target_branch="issue-206-existing-branch",
        )
        result = dispatch(p, config, pr_liveness_ensurer=_ensurer)
        assert result["ok"] is True
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_pr_liveness_ensurer_wired_to_the_real_implementation(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """#4350 review (blocking #1): the docstring says
        `coord.github_ops.ensure_live_pr_for_branch` IS the real
        implementation for *pr_liveness_ensurer*, and is callable exactly
        as `dispatch()` calls it — `(repo.github, branch)`, no `base`/
        `title`/`body`. Wire the real function through, with only `gh`
        mocked, and confirm it actually reopens a closed PR end to end."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        open_pr_reads = {"n": 0}

        def _fake_gh(*args: str, **_kwargs) -> str:
            if args[:2] == ("pr", "list"):
                state_idx = args.index("--state") + 1
                if args[state_idx] == "open":
                    open_pr_reads["n"] += 1
                    if open_pr_reads["n"] == 1:
                        return "[]"  # no OPEN PR yet
                    return json.dumps([{"number": 2090, "url": "https://x/pull/2090"}])
                return json.dumps(  # --state all, for find_latest_pr_for_branch
                    [{"number": 2090, "url": "https://x/pull/2090", "state": "CLOSED"}]
                )
            raise AssertionError(f"unexpected gh args: {args}")

        def _fake_run(cmd, **_kwargs):
            assert cmd[:3] == ["gh", "pr", "reopen"]
            return MagicMock(returncode=0, stderr="")

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=206, issue_title="[fix-3] follow-up",
            rationale="follow-up",
            target_branch="issue-206-existing-branch",
        )
        with patch("coord.github_ops._gh", side_effect=_fake_gh), \
             patch("coord.github_ops.subprocess.run", side_effect=_fake_run):
            result = dispatch(
                p, config, pr_liveness_ensurer=github_ops.ensure_live_pr_for_branch,
            )
        assert result["ok"] is True
        mock_post.assert_called_once()
        # The initial check found nothing OPEN, then the post-reopen
        # confirmation found it OPEN — exactly two `--state open` reads.
        assert open_pr_reads["n"] == 2

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_issue_labels_when_set(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """#2188: `proposal.issue_labels` flows onto the wire so the agent's
        own reap can see `deliverable:analysis` without a DB/GitHub round
        trip (config-free agent)."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=2132, issue_title="Diagnose the 29% rate",
            rationale="analysis",
            issue_labels=["deliverable:analysis", "priority:high"],
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["issue_labels"] == ["deliverable:analysis", "priority:high"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_issue_labels_when_unset(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """Older agents (pre-#2188) reject unknown kwargs in
        AssignmentSpec(**body), so the field must be omitted when the
        proposal carries no labels — matches `target_branch`'s discipline."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "issue_labels" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_workflow_true_for_opted_in_work_proposal(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """#3681 item 1: the `coord:workflow` opt-in label on a `type="work"`
        proposal must flow onto the wire as `payload["workflow"] = True` so
        the agent un-disallows `Workflow`/`Task` for this leg."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=3681, issue_title="run as a workflow",
            rationale="multi-agent leg", type="work",
            issue_labels=["coord:workflow"],
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["workflow"] is True

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_workflow_true_for_ultracode_work_proposal(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """#3722: `ultracode` implies the `coord:workflow` opt-in on a
        `type="work"` proposal, even with no explicit `coord:workflow`
        label — operators read "ultracode" as "do the most thorough thing",
        which means running as a workflow, not just picking the opus
        model."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=3722, issue_title="run as a workflow via ultracode",
            rationale="multi-agent leg", type="work",
            issue_labels=["ultracode"],
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["workflow"] is True

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_workflow_when_label_absent(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """Older agents (pre-#3681) reject unknown kwargs in
        AssignmentSpec(**body), so `workflow` must be omitted — never sent
        as `False` — when the proposal has no opt-in label."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "workflow" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_workflow_for_non_work_proposal_even_with_label(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """The `coord:workflow` label is only meaningful for `type="work"` —
        mirrors `provider_issue_labels`'s identical gate, so a review/smoke/
        plan proposal carrying the label (e.g. from the same issue's labels)
        never gets `workflow=True`."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=3681, issue_title="review the workflow change",
            rationale="review", type="review",
            issue_labels=["coord:workflow"],
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "workflow" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_workflow_for_non_work_proposal_with_ultracode(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """#3722: `ultracode`'s workflow implication is gated to
        `type="work"` the same way `coord:workflow` itself is — a review/
        smoke/plan proposal carrying `ultracode` (e.g. from the same issue's
        labels) never gets `workflow=True`."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=3722, issue_title="review the ultracode change",
            rationale="review", type="review",
            issue_labels=["ultracode"],
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "workflow" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_tranche_true_for_opted_in_work_proposal(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """#4128: the `coord:tranche` opt-in label on a `type="work"`
        proposal must flow onto the wire as both `payload["tranche"] =
        True` and `payload["workflow"] = True` — a tranche leg is also a
        workflow leg, just one running the canned template."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=4128, issue_title="pilot the tranche template",
            rationale="batch leg", type="work",
            issue_labels=["coord:tranche"],
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["tranche"] is True
        assert payload["workflow"] is True

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_tranche_when_label_absent(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """Older agents (pre-#4128) reject unknown kwargs in
        AssignmentSpec(**body), so `tranche` must be omitted — never sent
        as `False` — when the proposal has no opt-in label."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "tranche" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_tranche_for_ultracode_only_work_proposal(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        """`ultracode` opts into `workflow` but not the pilot tranche
        template — only the explicit `coord:tranche` label does."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=3722, issue_title="run as a workflow via ultracode",
            rationale="multi-agent leg", type="work",
            issue_labels=["ultracode"],
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["workflow"] is True
        assert "tranche" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_coordinator_only_files(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(
                name="api", github="acme/api",
                coordinator_only_files=["README.md", "CHANGELOG.md"],
            )],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        dispatch(proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        # #2966: CLAUDE.md is unioned in as a fleet-wide default ahead of
        # the repo's own configured coordinator_only_files — see
        # coord.models.coordinator_owned_docs.
        assert payload["files_forbidden"] == ["CLAUDE.md", "README.md", "CHANGELOG.md"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_auto_seals_acceptance_dir_when_driver_configured(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#944 sealing v1: a repo with an oracle-loop acceptance driver gets
        tests/acceptance/ auto-forbidden even without listing it under
        coordinator_only_files — sealing shouldn't depend on remembering to
        configure both."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        dispatch(proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "tests/acceptance/" in payload["files_forbidden"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_auto_seals_acceptance_dir_when_driver_is_routed(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#1125 review finding 1: a REPO's acceptance driver may be routed
        (acceptance.drivers.<repo>.routes) rather than flat — sealing must
        still trigger, since `driver_for(repo_name)` (no path) can't select
        a route and would otherwise return None here, silently un-sealing
        tests/acceptance/ the instant a repo adopts routes."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(routes=[
                    AcceptanceDriverConfig(
                        match="coord/**", kind="cli-pytest", run="pytest",
                    ),
                ]),
            }),
        )
        dispatch(proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "tests/acceptance/" in payload["files_forbidden"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_mock_author_exempt_from_acceptance_seal(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#930: `type="mock-author"` is the one type whose entire job is
        writing under tests/acceptance/ms-NN/ (Gate A) — it must NOT get the
        #944 auto-forbid, even though the repo has a driver configured."""
        from dataclasses import replace

        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        mock_author_proposal = replace(proposal, type="mock-author")
        dispatch(mock_author_proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "tests/acceptance/" not in payload["files_forbidden"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_no_acceptance_seal_without_driver(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        # #2966: no acceptance driver and no coordinator_only_files configured
        # still carries the fleet-wide doc default (CLAUDE.md) — the source
        # list is never actually empty, unlike pre-#2966.
        assert payload["files_forbidden"] == ["CLAUDE.md"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_forbids_claude_md_by_default(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#2966: repo.coordinator_only_files is set by zero repos fleet-wide,
        so files_forbidden must not depend on it to protect the repo's own
        rulebook — CLAUDE.md is auto-forbidden the same way sealed acceptance
        paths are auto-added regardless of config (#944)."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        dispatch(proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "CLAUDE.md" in payload["files_forbidden"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_acceptance_seal_dedupes_with_coordinator_only_files(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(
                name="api", github="acme/api",
                coordinator_only_files=["tests/acceptance/"],
            )],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        dispatch(proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["files_forbidden"].count("tests/acceptance/") == 1

    @patch("coord.dispatch.httpx.post")
    def test_payload_seals_driver_entrypoint_too(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#1552: the driver's crate-root entry point is part of the oracle —
        a `type="work"` worker can unwire (or re-point) the very slice it is
        graded against by editing `tui/tests/acceptance.rs`, without ever
        touching `tests/acceptance/**`."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(
                    kind="tui-tuidriver", run="cargo test",
                    entrypoint="tui/tests/acceptance.rs",
                ),
            }),
        )
        dispatch(proposal, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "tests/acceptance/" in payload["files_forbidden"]
        assert "tui/tests/acceptance.rs" in payload["files_forbidden"]

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_payload_prepends_oracle_loop_contract_when_slice_authored(
        self, mock_get_issue, mock_get_repo_file, mock_post: MagicMock,
        proposal: Proposal, tmp_path, coord_db,
    ) -> None:
        """#945: a repo with an acceptance driver configured AND an authored
        manifest slice for this issue gets the oracle-loop contract block
        prepended (after the #603 digest, before the original briefing).

        #2166: the briefing's contract block is now built from the SAME
        `github_ops` read (default branch) the #1138 gate uses, not a scan
        of the dispatching host's local checkout — so this mocks
        `get_issue`/`get_repo_file` rather than writing files under
        `tmp_path` (which is no longer read for this at all)."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        mock_get_issue.return_value = {"milestone": {"number": 1}, "labels": []}

        def _repo_file(repo, path, branch=None):
            if path.endswith("contract.md"):
                return "contract body"
            if path.endswith("manifest.yml"):
                return "tests:\n  ms1::a: 10\n"
            raise RuntimeError("404")

        mock_get_repo_file.side_effect = _repo_file

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": str(tmp_path)},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        dispatch(proposal, cfg)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "## 🔒 Oracle-loop acceptance contract" in briefing
        assert "tests/acceptance/ms-1/contract.md" in briefing
        assert "coord acceptance run --repo api --issue 10" in briefing
        # original briefing last, before only the always-on #3676 note
        assert briefing.endswith("Fix the auth module" + UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE)

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_payload_prepends_oracle_loop_contract_for_a_relocated_slice(
        self, mock_get_issue, mock_get_repo_file, mock_post: MagicMock,
        proposal: Proposal, tmp_path, coord_db,
    ) -> None:
        """#2896: an entrypoint-linked driver's slice now lives under that
        entrypoint's own sibling `acceptance/` dir, not the shared
        repo-root tree — this dispatch call has no single path in hand to
        pick a route ahead of time, so it must search every root the repo
        declares (#2166: via `github_ops`, same as the gate) and find the
        slice wherever it actually landed."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        mock_get_issue.return_value = {"milestone": {"number": 1}, "labels": []}

        # Nothing at the shared repo-root tree — only the entrypoint's own
        # sibling dir has the slice.
        def _repo_file(repo, path, branch=None):
            if path.startswith("tui/tests/acceptance/"):
                if path.endswith("contract.md"):
                    return "contract body"
                if path.endswith("manifest.yml"):
                    return "tests:\n  ms1::a: 10\n"
            raise RuntimeError("404")

        mock_get_repo_file.side_effect = _repo_file

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": str(tmp_path)},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(
                    kind="tui-tuidriver", run="cargo test",
                    entrypoint="tui/tests/acceptance.rs",
                ),
            }),
        )
        dispatch(proposal, cfg)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "## 🔒 Oracle-loop acceptance contract" in briefing
        assert "tui/tests/acceptance/ms-1/contract.md" in briefing
        # Never names the (empty, wrong) shared repo-root default.
        assert "`tests/acceptance/ms-1" not in briefing

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_payload_oracle_loop_contract_with_tilde_repo_path(
        self, mock_get_issue, mock_get_repo_file, mock_post: MagicMock,
        proposal: Proposal, tmp_path, coord_db,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#945 review follow-up / #2166: the oracle-loop contract block is
        now rendered entirely from the #1138 gate's `github_ops` read
        (default branch, no local checkout involved at all) — a
        `repo_paths` entry configured with a literal ``~`` (the README's
        canonical ``repo_paths: { my-project: ~/src/my-project }``
        example) must not matter, since nothing under that path is ever
        read to build this block any more. Before #2166 this exercised
        ``Path(repo_path) / ACCEPTANCE_DIRNAME`` tilde-expansion directly;
        now it proves the block still renders correctly even though NO
        local directory for the repo exists anywhere on disk."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))
        # Deliberately no `~/src/api` directory anywhere on disk — nothing
        # should ever try to read it.

        mock_get_issue.return_value = {"milestone": {"number": 1}, "labels": []}

        def _repo_file(repo, path, branch=None):
            if path.endswith("contract.md"):
                return "contract body"
            if path.endswith("manifest.yml"):
                return "tests:\n  ms1::a: 10\n"
            raise RuntimeError("404")

        mock_get_repo_file.side_effect = _repo_file

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "~/src/api"},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        dispatch(proposal, cfg)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "## 🔒 Oracle-loop acceptance contract" in briefing
        assert "tests/acceptance/ms-1/contract.md" in briefing

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_payload_prepends_oracle_loop_contract_when_driver_is_routed(
        self, mock_get_issue, mock_get_repo_file, mock_post: MagicMock,
        proposal: Proposal, tmp_path, coord_db,
    ) -> None:
        """#1125 review finding 1: the same as
        test_payload_prepends_oracle_loop_contract_when_slice_authored, but
        the repo's driver is routed rather than flat — the injection guard
        (`config.acceptance.has_driver(...)`) must still fire, since a bare
        `driver_for(repo_name)` (no path) can't resolve a route and would
        otherwise return None here, silently dropping the contract block."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        mock_get_issue.return_value = {"milestone": {"number": 1}, "labels": []}

        def _repo_file(repo, path, branch=None):
            if path.endswith("contract.md"):
                return "contract body"
            if path.endswith("manifest.yml"):
                return "tests:\n  ms1::a: 10\n"
            raise RuntimeError("404")

        mock_get_repo_file.side_effect = _repo_file

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": str(tmp_path)},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(routes=[
                    AcceptanceDriverConfig(
                        match="**", kind="cli-pytest", run="pytest",
                    ),
                ]),
            }),
        )
        dispatch(proposal, cfg)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "## 🔒 Oracle-loop acceptance contract" in briefing
        assert "tests/acceptance/ms-1/contract.md" in briefing

    @patch("coord.dispatch.httpx.post")
    def test_payload_no_oracle_loop_contract_without_driver(
        self, mock_post: MagicMock, config: Config, proposal: Proposal, coord_db,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "Oracle-loop acceptance contract" not in briefing

    @patch("coord.dispatch.httpx.post")
    def test_payload_no_oracle_loop_contract_when_issue_not_authored(
        self, mock_post: MagicMock, proposal: Proposal, tmp_path, coord_db,
    ) -> None:
        """Driver configured, but no manifest covers this issue yet (Gate
        A/#931 hasn't authored its slice) — no block, no crash."""
        from coord.config import AcceptanceConfig, AcceptanceDriverConfig

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": str(tmp_path)},
            )],
            acceptance=AcceptanceConfig(drivers={
                "api": AcceptanceDriverConfig(kind="tui-tuidriver", run="cargo test"),
            }),
        )
        dispatch(proposal, cfg)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "Oracle-loop acceptance contract" not in briefing
        assert briefing == "Fix the auth module" + UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE

    def test_unknown_machine_raises(self, config: Config) -> None:
        bad = Proposal(
            id=1, machine_name="ghost", repo_name="api",
            issue_number=1, issue_title="x", rationale="",
        )
        # #1844: deliberately a plain `ValueError`, NOT `DispatchRefused` —
        # only `enforce_oracle_readiness`/`enforce_epic_dispatch_guard` raise
        # the subclass; reclassifying every other dispatch-time `ValueError`
        # as a deterministic refusal is explicitly out of this issue's scope
        # (see `DispatchRefused`'s docstring).
        with pytest.raises(ValueError, match="Unknown machine") as exc:
            dispatch(bad, config)
        assert not isinstance(exc.value, DispatchRefused)

    def test_missing_repo_path_raises(self) -> None:
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(name="laptop", host="h", repos=["api"])],
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1, issue_title="x", rationale="",
        )
        with pytest.raises(ValueError, match="repo_path") as exc:
            dispatch(p, cfg)
        assert not isinstance(exc.value, DispatchRefused)


class TestStackingDispatch:
    """#4497 (and its review): `dispatch()`'s own stacking wiring — the
    chokepoint that re-derives the stacking decision fresh and acts on it,
    independent of `TestResolveStackingForDispatch` in
    `tests/test_branch_model.py`, which covers the resolution itself."""

    def _stacking_config(self) -> Config:
        return Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            pipeline=PipelineConfig(
                stacking=StackingConfig(repo_overrides={"api": True}),
            ),
        )

    @patch("coord.dispatch.httpx.post")
    def test_stacking_disabled_by_default_leaves_branch_unchanged(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """`stacking: false` (the default, `config` fixture has no
        `pipeline.stacking` override) must change nothing — not even a
        lookup of the drive-queue row."""
        mock_post.return_value = MagicMock(json=MagicMock(return_value={"ok": True}))
        with patch("coord.state.get_drive_queue_entry") as mock_get_row:
            result = dispatch(proposal, config)
        mock_get_row.assert_not_called()
        assert mock_post.call_args.kwargs["json"]["branch"] == "main"
        assert "_stacked_on" not in result

    @patch("coord.dispatch.httpx.post")
    def test_stacking_dispatches_from_parent_branch_and_persists_stacked_on(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """Acceptance criterion #1: a row with an in-flight, approved hard
        pre-req, in a repo opted into `pipeline.stacking`, dispatches Work
        from the parent's branch and records `stacked_on` — on the
        drive-queue row AND on the dispatch result (#4496's seam)."""
        from coord.branch_model import StackDispatchResolution, StackPrereqFacts

        mock_post.return_value = MagicMock(json=MagicMock(return_value={"ok": True}))
        row = {"repo_name": "api", "issue_number": 10, "after_json": ["api#5"]}
        decision = StackDispatchResolution(
            stack=StackPrereqFacts(
                repo="api", issue=5, branch="issue-5-parent",
                head_sha="deadbeef", pr_open=True, approved=True,
            ),
        )
        with (
            patch("coord.state.get_drive_queue_entry", return_value=row),
            patch("coord.state.update_drive_queue_entry") as mock_update,
            patch("coord.branch_model.resolve_stacking_for_dispatch", return_value=decision),
        ):
            result = dispatch(proposal, self._stacking_config())
        assert mock_post.call_args.kwargs["json"]["branch"] == "issue-5-parent"
        assert result["_stacked_on"] == "api#5@deadbeef"
        mock_update.assert_called_once_with("api", 10, stacked_on="api#5@deadbeef")

    @patch("coord.dispatch.httpx.post")
    def test_stacking_blocked_refuses_dispatch(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#4497 review (blocking finding 1): when the dispatch-time
        re-derivation finds the row's pre-req no longer qualifies as a
        stacking parent, `dispatch()` must refuse rather than silently
        fall back to the repo base branch — nothing gets POSTed to the
        agent."""
        from coord.branch_model import StackDispatchResolution

        row = {"repo_name": "api", "issue_number": 10, "after_json": ["api#5"]}
        with (
            patch("coord.state.get_drive_queue_entry", return_value=row),
            patch("coord.state.update_drive_queue_entry") as mock_update,
            patch(
                "coord.branch_model.resolve_stacking_for_dispatch",
                return_value=StackDispatchResolution(blocked=True),
            ),
            pytest.raises(ValueError),
        ):
            dispatch(proposal, self._stacking_config())
        mock_post.assert_not_called()
        mock_update.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_stacking_clears_stale_stacked_on_when_no_longer_stacking(
        self, mock_post: MagicMock, proposal: Proposal,
    ) -> None:
        """#4497 review (non-blocking): a re-dispatch of a row that is no
        longer stacking (e.g. the parent landed) must clear a previously
        recorded `stacked_on`, not leave a stale parent on the row."""
        from coord.branch_model import StackDispatchResolution

        mock_post.return_value = MagicMock(json=MagicMock(return_value={"ok": True}))
        row = {
            "repo_name": "api", "issue_number": 10, "after_json": ["api#5"],
            "stacked_on": "api#5@oldsha",
        }
        with (
            patch("coord.state.get_drive_queue_entry", return_value=row),
            patch("coord.state.update_drive_queue_entry") as mock_update,
            patch(
                "coord.branch_model.resolve_stacking_for_dispatch",
                return_value=StackDispatchResolution(),
            ),
        ):
            result = dispatch(proposal, self._stacking_config())
        assert mock_post.call_args.kwargs["json"]["branch"] == "main"
        assert "_stacked_on" not in result
        mock_update.assert_called_once_with("api", 10, stacked_on="")


class TestDispatchWithRetryForwardsPrLivenessEnsurer:
    """#4350: `dispatch_with_retry` must forward *pr_liveness_ensurer*
    to `dispatch()` untouched, the same way it already forwards every
    other opt-in fetcher (`status_fetcher`/`credential_fetcher`/
    `issue_liveness_fetcher`/`board`)."""

    def test_forwards_pr_liveness_ensurer_unchanged(
        self, config: Config, proposal: Proposal,
    ) -> None:
        captured: dict = {}

        def _fake_dispatch(p, cfg, **kwargs):
            captured.update(kwargs)
            return {"ok": True}

        sentinel = object()
        with patch("coord.dispatch.dispatch", _fake_dispatch):
            dispatch_with_retry(proposal, config, pr_liveness_ensurer=sentinel)
        assert captured["pr_liveness_ensurer"] is sentinel


class TestFixLegShouldRunAsWorkflow:
    """#4235 (part 3 of #4220): `fix_leg_should_run_as_workflow` is the one
    question "should this review-triggered fix round run through the
    #4234 orchestrator" — answered from the ORIGINAL work leg's recorded
    `Assignment.mode` (#4233), never from the issue's opt-in label (that
    gap is exactly what #4174 shipped)."""

    def test_true_for_recorded_workflow_mode(self) -> None:
        assert fix_leg_should_run_as_workflow(MODE_WORKFLOW) is True

    def test_false_for_single_mode(self) -> None:
        assert fix_leg_should_run_as_workflow(MODE_SINGLE) is False

    def test_false_for_workflow_degraded_mode(self) -> None:
        """A leg whose own phase dispatch fell back before ever reaching a
        review turn never proved the orchestrator would behave any
        differently for its fix round — keep it on the plain single
        session rather than retrying the orchestrator blind."""
        assert fix_leg_should_run_as_workflow(MODE_WORKFLOW_DEGRADED) is False

    def test_false_for_none(self) -> None:
        """`None` — a row predating the `mode` column — reads identically
        to `"single"`, per `Assignment.mode`'s own docstring."""
        assert fix_leg_should_run_as_workflow(None) is False

    def test_false_for_unrecognized_string(self) -> None:
        assert fix_leg_should_run_as_workflow("bogus") is False


class TestOverlapFenceWiring:
    """#1720: dispatch() prepends a live file-overlap fence — derived from
    OTHER currently-running work-like assignments' actual branch diffs, not
    the brain.py prompt-only heuristic — to the top of every -p WORK
    briefing (right alongside the #603 issue-context digest, same no-op
    shape when there's nothing to report)."""

    def _record_running(
        self, *, assignment_id: str, issue_number: int, branch: str | None,
        type_: str = "work",
    ) -> None:
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop",
                repo_name="api",
                issue_number=issue_number,
                issue_title=f"issue {issue_number}",
                assignment_id=assignment_id,
                type=type_,
                branch=branch,
            ),
            repo_github="acme/api",
        )

    @patch("coord.github_ops.get_compare_files")
    @patch("coord.dispatch.httpx.post")
    def test_names_other_running_issue_and_overlapping_files(
        self, mock_post: MagicMock, mock_compare: MagicMock,
        config: Config, proposal: Proposal, coord_db,
    ) -> None:
        self._record_running(assignment_id="run-9", issue_number=9, branch="fix-9")
        mock_compare.return_value = ["auth.py", "session.py"]
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)

        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "#9" in briefing
        assert "fix-9" in briefing
        assert "auth.py" in briefing
        assert "session.py" in briefing
        assert "Fix the auth module" in briefing  # original briefing preserved
        mock_compare.assert_called_once_with("acme/api", "main", "fix-9")

    @patch("coord.github_ops.get_compare_files")
    @patch("coord.dispatch.httpx.post")
    def test_no_running_assignments_briefing_unchanged(
        self, mock_post: MagicMock, mock_compare: MagicMock,
        config: Config, proposal: Proposal, coord_db,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)

        # Byte-identical to the pre-#1720 no-context case: no empty section,
        # no noise.
        assert mock_post.call_args.kwargs["json"]["briefing"] == "Fix the auth module" + UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE
        mock_compare.assert_not_called()

    @patch("coord.github_ops.get_compare_files")
    @patch("coord.dispatch.httpx.post")
    def test_running_assignment_with_no_pushed_branch_is_silent(
        self, mock_post: MagicMock, mock_compare: MagicMock,
        config: Config, proposal: Proposal, coord_db,
    ) -> None:
        self._record_running(assignment_id="run-9", issue_number=9, branch=None)
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)

        assert mock_post.call_args.kwargs["json"]["briefing"] == "Fix the auth module" + UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE
        mock_compare.assert_not_called()

    @patch("coord.github_ops.get_compare_files")
    @patch("coord.dispatch.httpx.post")
    def test_unreadable_branch_skipped_dispatch_still_proceeds(
        self, mock_post: MagicMock, mock_compare: MagicMock,
        config: Config, proposal: Proposal, coord_db,
    ) -> None:
        self._record_running(assignment_id="run-9", issue_number=9, branch="gone")
        mock_compare.side_effect = RuntimeError("gh: branch not found")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        result = dispatch(proposal, config)

        assert result["ok"] is True  # never blocks the dispatch
        assert mock_post.call_args.kwargs["json"]["briefing"] == "Fix the auth module" + UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE

    @patch("coord.github_ops.get_compare_files")
    @patch("coord.dispatch.httpx.post")
    def test_overlap_never_blocks_dispatch(
        self, mock_post: MagicMock, mock_compare: MagicMock,
        config: Config, proposal: Proposal, coord_db,
    ) -> None:
        self._record_running(assignment_id="run-9", issue_number=9, branch="fix-9")
        mock_compare.return_value = ["auth.py"]  # same file `proposal` touches
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        result = dispatch(proposal, config)

        assert result["ok"] is True
        mock_post.assert_called_once()

    @patch("coord.github_ops.get_compare_files")
    @patch("coord.dispatch.httpx.post")
    def test_regenerated_not_accumulated_across_redispatch(
        self, mock_post: MagicMock, mock_compare: MagicMock,
        config: Config, proposal: Proposal, coord_db,
    ) -> None:
        """Dispatching the same issue twice must not stack two fences."""
        self._record_running(assignment_id="run-9", issue_number=9, branch="fix-9")
        mock_compare.return_value = ["auth.py"]
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)
        dispatch(proposal, config)

        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert briefing.count("#9") == 1
        assert briefing.count("auth.py") == 1

    @patch("coord.github_ops.get_compare_files")
    @patch("coord.dispatch.httpx.post")
    def test_excludes_a_running_row_for_the_same_issue(
        self, mock_post: MagicMock, mock_compare: MagicMock,
        config: Config, proposal: Proposal, coord_db,
    ) -> None:
        # proposal.issue_number == 10 — a running row for #10 itself (e.g. a
        # resumed/redispatched session) must not fence against itself.
        self._record_running(assignment_id="run-10", issue_number=10, branch="fix-10")
        mock_compare.return_value = ["auth.py"]
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)

        assert mock_post.call_args.kwargs["json"]["briefing"] == "Fix the auth module" + UPSTREAM_GAP_BRIEFING_NOTE + WRONG_REPO_BRIEFING_NOTE
        mock_compare.assert_not_called()


class TestModelResolution:
    """#1430: dispatch() resolves models.labels for type="work" proposals
    that carry issue_labels, with proposal.model (explicit override) always
    winning, and plan-type proposals deliberately excluded."""

    def _config_with_labels(self) -> Config:
        return Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )

    @patch("coord.dispatch.httpx.post")
    def test_work_type_resolves_model_from_labels(
        self, mock_post: MagicMock,
    ) -> None:
        from coord.config import ModelsConfig

        cfg = self._config_with_labels()
        cfg.models = ModelsConfig(
            default="sonnet", labels={"tier:large": "opus"},
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="x", rationale="", type="work",
            issue_labels=["tier:large"],
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        assert mock_post.call_args.kwargs["json"]["model"] == "opus"

    @patch("coord.dispatch.httpx.post")
    def test_explicit_model_overrides_label(self, mock_post: MagicMock) -> None:
        from coord.config import ModelsConfig

        cfg = self._config_with_labels()
        cfg.models = ModelsConfig(default="sonnet", labels={"tier:large": "opus"})
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="x", rationale="", type="work",
            issue_labels=["tier:large"], model="haiku",
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        assert mock_post.call_args.kwargs["json"]["model"] == "haiku"

    @patch("coord.dispatch.httpx.post")
    def test_no_matching_label_falls_back_to_default(
        self, mock_post: MagicMock,
    ) -> None:
        from coord.config import ModelsConfig

        cfg = self._config_with_labels()
        cfg.models = ModelsConfig(default="sonnet", labels={"tier:large": "opus"})
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="x", rationale="", type="work",
            issue_labels=["bug"],
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        assert mock_post.call_args.kwargs["json"]["model"] == "sonnet"

    @patch("coord.dispatch.httpx.post")
    def test_plan_type_does_not_inherit_label_model(
        self, mock_post: MagicMock,
    ) -> None:
        """A plan-stage proposal must not inherit tier:large -> opus even
        when the underlying issue carries that label — plan workers are
        read-only/cheap and route on their own rule (models.default)."""
        from coord.config import ModelsConfig

        cfg = self._config_with_labels()
        cfg.models = ModelsConfig(default="sonnet", labels={"tier:large": "opus"})
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="x", rationale="", type="plan",
            issue_labels=["tier:large"],
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        assert mock_post.call_args.kwargs["json"]["model"] == "sonnet"

    @patch("coord.dispatch.httpx.post")
    def test_claude_type_label_routing_unchanged_with_alias_translation(
        self, mock_post: MagicMock,
    ) -> None:
        """#1798 regression test: the precedence fix (provider pin wins over
        label routing) is scoped to non-claude/claude-pty providers only —
        a plain claude-type dispatch's label routing, INCLUDING the
        alias -> exact-id translation via ``models.versions``, must be
        completely unchanged. A claude-type ``ProviderDef.model`` pin (if
        any) never enters this precedence chain at all (see
        ``ProviderDef.model``'s docstring) — this is the exact regression
        risk the #1798 issue names."""
        from coord.config import ModelsConfig

        cfg = self._config_with_labels()
        cfg.models = ModelsConfig(
            default="sonnet",
            labels={"tier:large": "opus"},
            versions={"opus": "claude-opus-4-7"},
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="x", rationale="", type="work",
            issue_labels=["tier:large"],
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        assert mock_post.call_args.kwargs["json"]["model"] == "claude-opus-4-7", (
            "a claude-type dispatch must still resolve tier:large -> opus -> "
            "claude-opus-4-7 via models.labels + models.versions, unaffected "
            "by the #1798 provider-pin precedence fix"
        )


class TestOracleReadinessGate:
    """#1138: `dispatch()` hard-gates a `type="work"` dispatch on the
    issue-level oracle gate (`coord.milestone_dispatch.issue_oracle_ready`)
    for issues in an oracle-opted-in milestone (Gate A satisfied) with no
    authored acceptance slice yet — the exact gap that let #1118 slip
    through the ordinary pipeline despite ms-37's Gate A being satisfied."""

    def _cfg(self, *, kind: str = "cli-pytest") -> Config:
        return Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            acceptance=AcceptanceConfig(
                drivers={"api": AcceptanceDriverConfig(kind=kind, run="pytest")}
            ),
        )

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_refuses_work_dispatch_with_no_slice(
        self, mock_get_issue, mock_get_repo_file, mock_post,
    ) -> None:
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1118, issue_title="Usage Core",
            rationale="", type="work",
        )
        mock_get_issue.return_value = {"milestone": {"number": 37}, "labels": []}
        # contract.md exists (Gate A satisfied); no manifest -> no slice.
        mock_get_repo_file.side_effect = lambda repo, path, branch=None: (
            "contract body" if path.endswith("contract.md") else (_ for _ in ()).throw(RuntimeError("404"))
        )

        # #1844: this refusal must be `DispatchRefused` specifically, not a
        # plain `ValueError` — it is what `coord assign`/`coord approve-plan`
        # (coord/commands/dispatch_workers.py, coord/commands/
        # plan_followup.py) catch to map to `coord.drive.
        # EXIT_DISPATCH_REFUSED` instead of the generic exit 1, so `coord
        # drive-queue`'s tick can tell a deterministic refusal apart from a
        # crash rather than retrying it (the #1817 overnight incident).
        with pytest.raises(DispatchRefused, match="no acceptance slice yet"):
            dispatch(p, cfg)
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_dispatches_when_slice_authored(
        self, mock_get_issue, mock_get_repo_file, mock_post,
    ) -> None:
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1118, issue_title="Usage Core",
            rationale="", type="work",
        )
        mock_get_issue.return_value = {"milestone": {"number": 37}, "labels": []}

        def _repo_file(repo, path, branch=None):
            if path.endswith("contract.md"):
                return "contract body"
            if path.endswith("manifest.yml"):
                return "tests:\n  ms37::a: 1118\n"
            raise RuntimeError("404")

        mock_get_repo_file.side_effect = _repo_file
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        result = dispatch(p, cfg)
        assert result["ok"] is True
        mock_post.assert_called_once()

        # #2166: the briefing itself must carry the oracle contract — this
        # is the exact bug the issue reports: the gate approving the
        # dispatch is not proof the WORKER got the contract. The briefing
        # block is built from `enforce_oracle_readiness`'s own
        # `issue_oracle_ready` verdict (the gate's read) rather than a
        # second, independent manifest/contract fetch — #2096's "one
        # question, one answer".
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "## 🔒 Oracle-loop acceptance contract" in briefing
        assert "tests/acceptance/ms-37/contract.md" in briefing

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_refuses_rather_than_dispatch_with_hollow_briefing_on_render_mismatch(
        self, mock_get_issue, mock_get_repo_file, mock_post,
    ) -> None:
        """#2166 regression: if the gate's own verdict says a slice (or an
        exemption) exists for this issue, but rendering the briefing block
        from that SAME verdict somehow comes back empty — a renderer bug,
        never "no slice yet" (the gate already ruled that out) — dispatch
        must refuse loudly rather than silently send the worker a briefing
        with no oracle contract at all. This is the #2096 "a gate must be
        able to fail" / "unconfirmed success is a defect" backstop: even
        though the fix makes the two reads share one fetch seam (so this
        can't happen via a stale checkout any more), the render step is
        still a second computation off that one verdict and must not be
        trusted blindly."""
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1118, issue_title="Usage Core",
            rationale="", type="work",
        )
        mock_get_issue.return_value = {"milestone": {"number": 37}, "labels": []}

        def _repo_file(repo, path, branch=None):
            if path.endswith("contract.md"):
                return "contract body"
            if path.endswith("manifest.yml"):
                return "tests:\n  ms37::a: 1118\n"
            raise RuntimeError("404")

        mock_get_repo_file.side_effect = _repo_file

        with patch(
            "coord.acceptance.oracle_loop_contract_block_for_slice",
            return_value="",
        ):
            with pytest.raises(DispatchRefused, match="internal inconsistency"):
                dispatch(p, cfg)
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_no_gate_when_repo_has_no_acceptance_driver(
        self, mock_get_issue, mock_get_repo_file, mock_post, config, proposal,
    ) -> None:
        """Scenario (b)/(c): repos with no acceptance.drivers entry dispatch
        exactly as before #1138 — no extra GitHub calls, no refusal."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)
        mock_post.assert_called_once()
        mock_get_issue.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops.get_issue")
    def test_no_gate_for_plan_type(
        self, mock_get_issue, mock_get_repo_file, mock_post,
    ) -> None:
        """Read-only plan-only dispatches aren't gated — only `type="work"`
        creates code-writing sessions the gate exists to guard."""
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1118, issue_title="Usage Core",
            rationale="", type="plan",
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        mock_post.assert_called_once()
        mock_get_issue.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_repo_file")
    @patch("coord.github_ops._gh")
    def test_exempt_label_allows_dispatch_with_no_slice(
        self, mock_gh, mock_get_repo_file, mock_post,
    ) -> None:
        """Mocks `_gh` (the `gh` subprocess boundary), not `get_issue`
        itself, so the real `get_issue()` — including its `--json` field
        list — runs. A test that mocks `get_issue()` directly would pass
        even if `get_issue()` never requested `labels` from `gh`, exactly
        the gap that made the `oracle:exempt` escape hatch dead code in
        production (review finding on #1138)."""
        import json as _json

        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1125, issue_title="test-author driver",
            rationale="", type="work",
        )
        mock_gh.return_value = _json.dumps({
            "milestone": {"number": 37}, "labels": [{"name": "oracle:exempt"}],
        })
        mock_get_repo_file.side_effect = lambda repo, path, branch=None: (
            "contract body" if path.endswith("contract.md") else (_ for _ in ()).throw(RuntimeError("404"))
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        mock_post.assert_called_once()

        # The `gh issue view` call must actually request `labels` — this is
        # the exact field-list regression the review caught.
        gh_args = mock_gh.call_args.args
        assert "issue" in gh_args and "view" in gh_args
        json_fields = gh_args[gh_args.index("--json") + 1]
        assert "labels" in json_fields.split(",")

    def test_enforce_oracle_readiness_direct_no_op_for_review_type(self) -> None:
        cfg = self._cfg()
        repo = cfg.repo("api")
        # No mocking needed — "review" isn't "work", so this must short
        # circuit before any GitHub call.
        enforce_oracle_readiness(
            proposal_type="review", repo=repo, config=cfg, issue_number=1,
        )


class TestEpicDispatchGuard:
    """#1314: `dispatch()` refuses a `type="work"` dispatch aimed directly
    at a tracking/epic issue's own number (the #1120 Gate-A-correction
    scenario) — merging would close the epic on GitHub while its real
    children stay open/untouched. Scoped like `enforce_oracle_readiness` to
    repos with an acceptance driver configured, so it's a cheap no-op
    everywhere else."""

    def _cfg(self) -> Config:
        return Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            acceptance=AcceptanceConfig(
                drivers={"api": AcceptanceDriverConfig(kind="cli-pytest", run="pytest")}
            ),
        )

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_issue")
    def test_refuses_work_dispatch_against_epic_issue(
        self, mock_get_issue, mock_post,
    ) -> None:
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1120, issue_title="Milestone 38 tracking issue",
            rationale="", type="work",
        )
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}

        # #1844: same reasoning as `test_refuses_work_dispatch_with_no_slice`
        # above — deterministic, so `DispatchRefused` specifically.
        with pytest.raises(DispatchRefused, match="epic"):
            dispatch(p, cfg)
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_issue")
    def test_oracle_exempt_label_overrides_epic_guard(
        self, mock_get_issue, mock_post,
    ) -> None:
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1120, issue_title="Milestone 38 tracking issue",
            rationale="", type="work",
        )
        mock_get_issue.return_value = {
            "labels": [{"name": "epic"}, {"name": "oracle:exempt"}],
        }
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_issue")
    def test_ordinary_issue_dispatches_normally(
        self, mock_get_issue, mock_post,
    ) -> None:
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=42, issue_title="Fix a bug",
            rationale="", type="work",
        )
        mock_get_issue.return_value = {"labels": []}
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_issue")
    def test_no_gate_for_mock_author_type_against_epic(
        self, mock_get_issue, mock_post,
    ) -> None:
        """mock-author's whole job IS to be dispatched against the tracking
        issue's own number (Gate A) — it must never trip this guard."""
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1120, issue_title="Milestone 38 tracking issue",
            rationale="", type="mock-author",
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        mock_post.assert_called_once()
        mock_get_issue.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_issue")
    def test_no_gate_for_epic_decompose_type_against_epic(
        self, mock_get_issue, mock_post,
    ) -> None:
        """#3132: `epic-decompose` is dispatched directly against the epic's
        own number on purpose (in-pickup decomposition) — like mock-author,
        it must never trip this guard. Unlike mock-author it isn't even in
        SEALED_PATH_AUTHOR_TYPES; the exemption here comes purely from being
        outside CLOSES_ISSUE_TYPES."""
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1120, issue_title="Milestone 38 tracking issue",
            rationale="", type=EPIC_DECOMPOSE_TYPE,
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        mock_post.assert_called_once()
        mock_get_issue.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_issue")
    def test_no_gate_without_acceptance_driver(
        self, mock_get_issue, mock_post, config, proposal,
    ) -> None:
        """A repo with no acceptance driver configured never makes the
        extra GitHub call — cheap no-op, matches enforce_oracle_readiness's
        own scoping."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)
        mock_post.assert_called_once()
        mock_get_issue.assert_not_called()

    def test_fails_open_when_issue_lookup_fails(self) -> None:
        cfg = self._cfg()
        repo = cfg.repo("api")
        with patch(
            "coord.github_ops.get_issue", side_effect=RuntimeError("gh failed"),
        ):
            enforce_epic_dispatch_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=1120,
            )  # must not raise


class TestMayDispatchConflictFix:
    """#4563: `may_dispatch_conflict_fix` is the guard every
    `type="conflict-fix"` dispatcher must consult — a PR GitHub already
    reports as cleanly mergeable has no conflict for that leg type to
    resolve (quadraui#4103: four conflict-fix legs burned in a row against
    a branch whose real problem was red CI, not a conflict)."""

    def test_refuses_a_confirmed_mergeable_pr(self) -> None:
        from coord.dispatch import may_dispatch_conflict_fix

        assert may_dispatch_conflict_fix(True) is False

    def test_allows_a_confirmed_conflicting_pr(self) -> None:
        from coord.dispatch import may_dispatch_conflict_fix

        assert may_dispatch_conflict_fix(False) is True

    def test_allows_an_unknown_mergeable_reading(self) -> None:
        """Fails open on an unconfirmed reading — same posture as every
        other live-evidence read in this fleet; only a POSITIVE, confirmed
        "mergeable" reading refuses."""
        from coord.dispatch import may_dispatch_conflict_fix

        assert may_dispatch_conflict_fix(None) is True


class TestPreflightGuard:
    """#3817: the pre-dispatch half of the preflight decomposition guard —
    `enforce_preflight_guard` scores a `type="work"` issue on an opted-in
    repo and, when flagged, dispatches a size-triage review in place of the
    original. Mirrors `TestEpicDispatchGuard`'s shape: direct unit tests
    against the gate function itself, plus a couple of `dispatch()`-level
    integration tests for gate-sequence placement.
    """

    def _cfg(self, *, fleet_enabled: bool = True, repo_enabled: bool = True) -> Config:
        return Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            preflight_guard=PreflightGuardConfig(
                enabled=fleet_enabled,
                repos={"api": PreflightGuardRepoConfig(enabled=repo_enabled)},
            ),
        )

    def test_no_op_for_non_work_type(self) -> None:
        cfg = self._cfg()
        repo = cfg.repo("api")
        # "review" isn't "work" — must short circuit before any GitHub call.
        enforce_preflight_guard(
            proposal_type="review", repo=repo, config=cfg, issue_number=1,
        )

    def test_no_op_when_repo_unresolved(self) -> None:
        cfg = self._cfg()
        enforce_preflight_guard(
            proposal_type="work", repo=None, config=cfg, issue_number=1,
        )

    @patch("coord.github_ops.get_issue")
    def test_no_op_when_fleet_kill_switch_disabled(self, mock_get_issue) -> None:
        cfg = self._cfg(fleet_enabled=False, repo_enabled=True)
        repo = cfg.repo("api")
        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=1,
        )
        mock_get_issue.assert_not_called()

    @patch("coord.github_ops.get_issue")
    def test_no_op_when_repo_not_opted_in(self, mock_get_issue) -> None:
        cfg = self._cfg(fleet_enabled=True, repo_enabled=False)
        repo = cfg.repo("api")
        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=1,
        )
        mock_get_issue.assert_not_called()

    @patch("coord.github_ops.get_issue")
    def test_no_op_below_threshold(self, mock_get_issue) -> None:
        cfg = self._cfg()
        repo = cfg.repo("api")
        mock_get_issue.return_value = {"body": "a tiny issue", "labels": []}

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=1,
        )  # must not raise — scorer comes back below threshold

    @patch("coord.github_ops.get_issue")
    def test_falls_through_without_machine_or_board(self, mock_get_issue) -> None:
        """A flagged issue with no *machine*/*board* supplied (today's real
        `dispatch()` call sites) falls through unchanged rather than
        refusing with no way for the refusal to ever clear."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=1,
        )  # must not raise

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
    )
    @patch("coord.github_ops.get_issue")
    def test_flagged_issue_dispatches_triage_and_refuses(
        self, mock_get_issue, mock_dispatch_triage,
    ) -> None:
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "A giant issue", "body": "", "labels": [{"name": "epic"}],
        }

        with pytest.raises(DispatchRefused, match="flagged by the preflight size") as exc:
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=99,
                machine=machine, board=board,
            )
        mock_dispatch_triage.assert_called_once()
        assert mock_dispatch_triage.call_args.kwargs["issue_number"] == 99
        assert mock_dispatch_triage.call_args.kwargs["board"] is board
        # #3971: carries the TEMPORARY-refusal marker — `coord.drive_queue.
        # _reconcile_running` parks on this, rather than falling into the
        # generic `exit_refused` → `blocked` branch every other
        # `DispatchRefused` (a genuinely permanent guard) reaches.
        assert is_size_triage_pending_reason(str(exc.value))

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
    )
    @patch("coord.github_ops.get_issue")
    def test_closed_issue_short_circuits_without_redispatch(
        self, mock_get_issue, mock_dispatch_triage,
    ) -> None:
        """#3830: a closed issue never re-enters the triage/split path —
        the common trigger is `file_and_queue_split_proposal` itself having
        superseded (closed) this exact issue on a prior pass, but any other
        reason the issue is closed must short-circuit identically. Without
        this, a retry (`coord drive-queue remove && add`, a manual `coord
        assign`/`coord approve`, ...) would re-score a still-triage-worthy
        body and re-file a duplicate epic + children every time."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "A giant issue", "body": "", "labels": [{"name": "epic"}],
            "state": "CLOSED",
        }

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=99,
            machine=machine, board=board,
        )  # must not raise — a closed issue is never triaged or split again
        mock_dispatch_triage.assert_not_called()

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
    )
    @patch("coord.github_ops.get_issue")
    def test_already_in_flight_review_is_not_redispatched(
        self, mock_get_issue, mock_dispatch_triage,
    ) -> None:
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.active.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=99,
            issue_title="size triage", status="running", type="review",
            review_target=size_triage_review_target_for(99),
        ))
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}

        with pytest.raises(DispatchRefused, match="already running") as exc:
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=99,
                machine=machine, board=board,
            )
        mock_dispatch_triage.assert_not_called()
        # #3971: the "already in flight" wording carries the same marker as
        # the first-dispatch refusal above — both are the same TEMPORARY
        # wait, just at different points in the triage leg's lifetime.
        assert SIZE_TRIAGE_PENDING_MARKER in str(exc.value)

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
    )
    @patch("coord.github_ops.get_issue")
    def test_completed_triage_lets_original_proceed_without_redispatch(
        self, mock_get_issue, mock_dispatch_triage,
    ) -> None:
        """A triage session that already ran this `review_target` to a
        terminal status in `board.completed` must not be re-scored into a
        fresh paid triage dispatch on every subsequent dispatch attempt —
        the unbounded-cost-loop bug: once the review moves active ->
        completed, `enforce_preflight_guard` lets the original dispatch
        proceed (not yet consuming the posted verdict) rather than either
        refusing forever or firing a brand-new triage session each retry."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.completed.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=99,
            issue_title="size triage", status="done", type="review",
            review_target=size_triage_review_target_for(99),
        ))
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=99,
            machine=machine, board=board,
        )  # must not raise — original dispatch proceeds
        mock_dispatch_triage.assert_not_called()

    def _completed_triage_assignment(self, **overrides) -> Assignment:
        fields = dict(
            machine_name="laptop", repo_name="api", issue_number=99,
            issue_title="size triage", status="done", type="review",
            review_target=size_triage_review_target_for(99),
            assignment_id="asg-1",
        )
        fields.update(overrides)
        return Assignment(**fields)

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.decomposition_chat.parse_size_triage_response")
    @patch("coord.notify._fetch_raw_log_text_by_id")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_proceed_verdict_lets_original_proceed(
        self, mock_get_issue, mock_dispatch_triage, mock_fetch_log, mock_parse,
        mock_file_and_queue,
    ) -> None:
        """#3830: a terminal triage assignment whose verdict parses as
        PROCEED (``parse_size_triage_response`` returns `None`) is consumed
        — not ignored — but still just lets the original dispatch proceed,
        same as before verdict consumption existed."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.completed.append(self._completed_triage_assignment())
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}
        mock_fetch_log.return_value = "PROCEED — this issue is fine as-is."
        mock_parse.return_value = None

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=99,
            machine=machine, board=board,
        )  # must not raise — PROCEED lets the original dispatch proceed
        mock_fetch_log.assert_called_once_with("asg-1", None, "laptop.tailnet")
        mock_parse.assert_called_once()
        mock_dispatch_triage.assert_not_called()
        mock_file_and_queue.assert_not_called()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch(
        "coord.decomposition_chat.parse_size_triage_response",
        side_effect=SizeTriageError("could not parse triage verdict"),
    )
    @patch("coord.notify._fetch_raw_log_text_by_id")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_unparseable_verdict_lets_original_proceed(
        self, mock_get_issue, mock_dispatch_triage, mock_fetch_log, mock_parse,
        mock_file_and_queue,
    ) -> None:
        """An unparseable terminal verdict (`SizeTriageError`) is treated
        the same as PROCEED — fail open, let the original dispatch
        proceed, never block on a verdict this gate couldn't understand."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.completed.append(self._completed_triage_assignment())
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}
        mock_fetch_log.return_value = "garbage, not a real verdict"

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=99,
            machine=machine, board=board,
        )  # must not raise
        mock_dispatch_triage.assert_not_called()
        mock_file_and_queue.assert_not_called()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.preflight_size.verify_split_proposal")
    @patch("coord.decomposition_chat.parse_size_triage_response")
    @patch("coord.notify._fetch_raw_log_text_by_id")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_verified_split_files_queues_and_supersedes_original(
        self, mock_get_issue, mock_dispatch_triage, mock_fetch_log, mock_parse,
        mock_verify, mock_file_and_queue,
    ) -> None:
        """#3830 acceptance: a SPLIT verdict that passes
        `verify_split_proposal` is handed to
        `file_and_queue_split_proposal` — which files the epic + children,
        queues them, and supersedes the original — and the *original*
        dispatch is refused in favour of the new epic, not re-dispatched
        and not handed a second triage session."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.completed.append(self._completed_triage_assignment())
        mock_get_issue.return_value = {
            "title": "A giant issue", "labels": [{"name": "epic"}],
        }
        mock_fetch_log.return_value = "SPLIT — too big for one worker."
        proposal = SplitProposal(
            id=0, repo_name="api", issue_number=99, issue_title="A giant issue",
            rationale="too big for one worker", chunks=[
                SplitChunk(title="Part 1", scope="do part 1", files_likely=["a.py"]),
                SplitChunk(title="Part 2", scope="do part 2", files_likely=["b.py"]),
            ],
        )
        mock_parse.return_value = proposal
        verification = SplitVerification(
            ok=True, reason=None, epic_body="epic body",
            work_order=WorkOrder(nodes=(
                WorkOrderNode(issue_number=1, after=()),
                WorkOrderNode(issue_number=2, after=(1,)),
            )),
        )
        mock_verify.return_value = verification
        mock_file_and_queue.return_value = 555

        with pytest.raises(DispatchRefused, match="split") as exc:
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=99,
                machine=machine, board=board,
            )
        mock_dispatch_triage.assert_not_called()
        mock_verify.assert_called_once_with(proposal)
        mock_file_and_queue.assert_called_once()
        kwargs = mock_file_and_queue.call_args.kwargs
        assert kwargs["proposal"] is proposal
        assert kwargs["verification"] is verification
        assert kwargs["repo"] is repo
        # #3971: a verified SPLIT already superseded the original (the epic
        # + children are filed and the original closed) — this refusal is
        # genuinely permanent, unlike the "still waiting" one, so it must
        # NOT carry the pending marker and must fall into the ordinary
        # `exit_refused` → `blocked` classification (caught, in practice,
        # by the #2850 live-prereq-terminal re-check instead, once the
        # close lands).
        assert not is_size_triage_pending_reason(str(exc.value))

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.preflight_size.verify_split_proposal")
    @patch("coord.decomposition_chat.parse_size_triage_response")
    @patch("coord.notify._fetch_raw_log_text_by_id")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_gate_rejected_split_lets_original_proceed(
        self, mock_get_issue, mock_dispatch_triage, mock_fetch_log, mock_parse,
        mock_verify, mock_file_and_queue,
    ) -> None:
        """A SPLIT verdict that `verify_split_proposal` rejects (malformed
        chunks, a work order that doesn't parse back, ...) must never file
        a broken epic — it falls through and lets the original dispatch
        proceed, same as PROCEED."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.completed.append(self._completed_triage_assignment())
        mock_get_issue.return_value = {
            "title": "A giant issue", "labels": [{"name": "epic"}],
        }
        mock_fetch_log.return_value = "SPLIT — too big for one worker."
        proposal = SplitProposal(
            id=0, repo_name="api", issue_number=99, issue_title="A giant issue",
            rationale="too big for one worker", chunks=[
                SplitChunk(title="Part 1", scope="do part 1", files_likely=[]),
            ],
        )
        mock_parse.return_value = proposal
        mock_verify.return_value = SplitVerification(
            ok=False, reason="chunk declares no files",
        )

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=99,
            machine=machine, board=board,
        )  # must not raise — gate-rejected split falls through
        mock_dispatch_triage.assert_not_called()
        mock_file_and_queue.assert_not_called()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.preflight_size.verify_split_proposal")
    @patch("coord.decomposition_chat.parse_size_triage_response")
    @patch("coord.notify._fetch_raw_log_text_by_id")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_filer_refusing_as_already_superseded_is_not_reported_as_a_split(
        self, mock_get_issue, mock_dispatch_triage, mock_fetch_log, mock_parse,
        mock_verify, mock_file_and_queue,
    ) -> None:
        """#4077 review: `file_and_queue_split_proposal` returning ``None``
        (its own belt-and-braces re-read found the original already
        superseded by an earlier split) must never be reported to the
        operator as "split into epic #None" with a claim that work
        continues on children that were never filed — it must refuse with
        a truthful reason instead."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.completed.append(self._completed_triage_assignment())
        mock_get_issue.return_value = {
            "title": "A giant issue", "labels": [{"name": "epic"}],
        }
        mock_fetch_log.return_value = "SPLIT — too big for one worker."
        proposal = SplitProposal(
            id=0, repo_name="api", issue_number=99, issue_title="A giant issue",
            rationale="too big for one worker", chunks=[
                SplitChunk(title="Part 1", scope="do part 1", files_likely=["a.py"]),
            ],
        )
        mock_parse.return_value = proposal
        mock_verify.return_value = SplitVerification(
            ok=True, reason=None, epic_body="epic body",
            work_order=WorkOrder(nodes=(WorkOrderNode(issue_number=1, after=()),)),
        )
        mock_file_and_queue.return_value = None

        with pytest.raises(DispatchRefused, match="already superseded") as exc:
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=99,
                machine=machine, board=board,
            )
        assert "None" not in str(exc.value)
        assert "epic #" not in str(exc.value)

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
    )
    @patch("coord.github_ops.get_issue")
    def test_dedup_is_scoped_to_this_repo(
        self, mock_get_issue, mock_dispatch_triage,
    ) -> None:
        """A completed size-triage review for the SAME issue number in a
        DIFFERENT repo must not dedup against this repo's own issue #99 —
        issue numbers collide across repos, so the match has to check
        `repo_name` too, not just `review_target`."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.completed.append(Assignment(
            machine_name="laptop", repo_name="other-repo", issue_number=99,
            issue_title="size triage", status="done", type="review",
            review_target=size_triage_review_target_for(99),
        ))
        mock_get_issue.return_value = {
            "title": "A giant issue", "body": "", "labels": [{"name": "epic"}],
        }

        with pytest.raises(DispatchRefused, match="flagged by the preflight size"):
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=99,
                machine=machine, board=board,
            )
        mock_dispatch_triage.assert_called_once()

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
    )
    @patch("coord.github_ops.get_issue")
    def test_terminal_but_unmoved_active_assignment_is_not_in_flight(
        self, mock_get_issue, mock_dispatch_triage,
    ) -> None:
        """Mirror-image bug: an assignment left in `board.active` (never
        moved to `completed`) but carrying a terminal status such as
        `advisory` must not be treated as "still in flight" — that would
        permanently refuse every future dispatch of this issue since
        nothing would ever clear it."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        board.active.append(Assignment(
            machine_name="laptop", repo_name="api", issue_number=99,
            issue_title="size triage", status="advisory", type="review",
            review_target=size_triage_review_target_for(99),
        ))
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=99,
            machine=machine, board=board,
        )  # must not raise — terminal status, not "in flight"
        mock_dispatch_triage.assert_not_called()

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
    )
    @patch("coord.github_ops.get_issue")
    def test_size_signals_filtered_to_positive_points(
        self, mock_get_issue, mock_dispatch_triage,
    ) -> None:
        """Only signals that actually moved the score are forwarded to the
        paid triage agent — a zero-point signal like "1 file declared"
        would mislead the agent about why the issue was flagged."""
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "A giant issue",
            "body": "## Files\n- a.py\n",
            "labels": [{"name": "epic"}],
        }

        with pytest.raises(DispatchRefused):
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=99,
                machine=machine, board=board,
            )
        forwarded = mock_dispatch_triage.call_args.kwargs["size_signals"]
        assert any("epic" in s.lower() for s in forwarded)
        assert not any("file(s) declared" in s for s in forwarded)

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
        side_effect=SizeTriageError("machine unreachable"),
    )
    @patch("coord.github_ops.get_issue")
    def test_fails_open_when_triage_dispatch_fails(
        self, mock_get_issue, mock_dispatch_triage,
    ) -> None:
        cfg = self._cfg()
        repo = cfg.repo("api")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=99,
            machine=machine, board=board,
        )  # must not raise — can't even get the triage review out the door
        mock_dispatch_triage.assert_called_once()

    def test_fails_open_when_issue_lookup_fails(self) -> None:
        cfg = self._cfg()
        repo = cfg.repo("api")
        with patch(
            "coord.github_ops.get_issue", side_effect=RuntimeError("gh failed"),
        ):
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=1,
            )  # must not raise

    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_issue")
    def test_dispatch_proceeds_unflagged_issue_opted_in_repo(
        self, mock_get_issue, mock_post,
    ) -> None:
        """Integration: an opted-in repo with a below-threshold issue
        dispatches the original unchanged — status quo, zero added cost."""
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=42,
            issue_title="Fix a bug", rationale="", type="work",
        )
        mock_get_issue.return_value = {"body": "small fix", "labels": []}
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)
        mock_post.assert_called_once()

    @patch(
        "coord.decomposition_chat.dispatch_size_triage_review",
    )
    @patch("coord.dispatch.httpx.post")
    @patch("coord.github_ops.get_issue")
    def test_dispatch_refuses_flagged_issue_when_board_wired(
        self, mock_get_issue, mock_post, mock_dispatch_triage,
    ) -> None:
        """Integration: with a `board` passed through to `dispatch()`, a
        flagged issue on an opted-in repo gets refused in favour of the
        size-triage review instead of the original work dispatch."""
        cfg = self._cfg()
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=99,
            issue_title="A giant issue", rationale="", type="work",
        )
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {"labels": [{"name": "epic"}]}

        with pytest.raises(DispatchRefused, match="flagged by the preflight size"):
            dispatch(p, cfg, board=board)
        mock_post.assert_not_called()
        mock_dispatch_triage.assert_called_once()


class TestSealedVerifyKwargs:
    """#4176: `_sealed_verify_kwargs` is what wires `enforce_preflight_
    guard`'s two real `verify_split_proposal` call sites onto check 7's
    sealed-reference detection — both already have `config` and `repo` in
    scope, so there is no reason that check should stay unreachable
    outside the test suite."""

    def test_empty_when_repo_has_no_acceptance_driver(self) -> None:
        from coord.dispatch import _sealed_verify_kwargs

        cfg = Config(repos=[Repo(name="api", github="acme/api")], machines=[])
        assert _sealed_verify_kwargs(cfg, cfg.repo("api")) == {}

    def test_empty_when_no_local_clone_resolves(self) -> None:
        from coord.dispatch import _sealed_verify_kwargs

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[],
            acceptance=AcceptanceConfig(
                drivers={"api": AcceptanceDriverConfig(kind="cli-pytest", run="pytest")}
            ),
        )
        assert _sealed_verify_kwargs(cfg, cfg.repo("api")) == {}

    def test_resolves_sealed_paths_and_root_when_clone_exists(self, tmp_path) -> None:
        import socket

        from coord.dispatch import _sealed_verify_kwargs

        repo_root = tmp_path / "api"
        (repo_root / "tests" / "acceptance").mkdir(parents=True)
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name=socket.gethostname(), host="x", repos=["api"],
                repo_paths={"api": str(repo_root)},
            )],
            acceptance=AcceptanceConfig(
                drivers={"api": AcceptanceDriverConfig(kind="cli-pytest", run="pytest")}
            ),
        )
        kwargs = _sealed_verify_kwargs(cfg, cfg.repo("api"))
        assert kwargs["sealed_paths"] == ["tests/acceptance/"]
        assert kwargs["sealed_repo_root"] == repo_root


class TestPreflightGuardCrossBackendSplit:
    """#3866: the decomposition-rule check — a repo with a declared
    one-backend-per-issue rule (`PreflightGuardRepoConfig.backends`)
    splits a multi-backend issue immediately, with no paid triage agent
    involved, before the heuristic scorer ever runs.
    """

    def _cfg(self, backends: list[str] | None = None) -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", default_branch="main")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            )],
            preflight_guard=PreflightGuardConfig(
                repos={"quadraui": PreflightGuardRepoConfig(
                    enabled=True, backends=tuple(backends or ()),
                )},
            ),
        )

    _MULTI_BACKEND_BODY = (
        "## Files\n"
        "- src/gtk/render.rs\n"
        "- src/cocoa/render.m\n"
        "- src/windows/render.cpp\n"
        "- src/shared/render_contract.rs\n"
    )

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_multi_backend_issue_is_split_without_a_triage_dispatch(
        self, mock_get_issue, mock_dispatch_triage, mock_file_and_queue,
    ) -> None:
        cfg = self._cfg(["gtk", "cocoa", "windows"])
        repo = cfg.repo("quadraui")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "Fix render path", "body": self._MULTI_BACKEND_BODY,
            "labels": [],
        }
        mock_file_and_queue.return_value = 777

        with pytest.raises(DispatchRefused, match="named 3 backends"):
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=321,
                machine=machine, board=board,
            )

        mock_dispatch_triage.assert_not_called()
        mock_file_and_queue.assert_called_once()
        proposal = mock_file_and_queue.call_args.kwargs["proposal"]
        assert len(proposal.chunks) == 4  # seam + 3 backends
        assert mock_file_and_queue.call_args.kwargs["repo"] is repo

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_filer_refusing_as_already_superseded_is_not_reported_as_a_split(
        self, mock_get_issue, mock_dispatch_triage, mock_file_and_queue,
    ) -> None:
        """#4077 review: `file_and_queue_split_proposal` returning ``None``
        here must never be reported as "split into epic #None" claiming
        work continues on children that were never filed."""
        cfg = self._cfg(["gtk", "cocoa", "windows"])
        repo = cfg.repo("quadraui")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "Fix render path", "body": self._MULTI_BACKEND_BODY,
            "labels": [],
        }
        mock_file_and_queue.return_value = None

        with pytest.raises(DispatchRefused, match="already superseded") as exc:
            enforce_preflight_guard(
                proposal_type="work", repo=repo, config=cfg, issue_number=321,
                machine=machine, board=board,
            )
        assert "None" not in str(exc.value)
        assert "epic #" not in str(exc.value)

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_single_backend_issue_passes_untouched(
        self, mock_get_issue, mock_dispatch_triage, mock_file_and_queue,
    ) -> None:
        cfg = self._cfg(["gtk", "cocoa", "windows"])
        repo = cfg.repo("quadraui")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "Fix gtk render glitch",
            "body": "## Files\n- src/gtk/render.rs\n",
            "labels": [],
        }

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=321,
            machine=machine, board=board,
        )  # must not raise — single-backend issue, nothing to split
        mock_dispatch_triage.assert_not_called()
        mock_file_and_queue.assert_not_called()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_explicit_seam_issue_passes_untouched(
        self, mock_get_issue, mock_dispatch_triage, mock_file_and_queue,
    ) -> None:
        cfg = self._cfg(["gtk", "cocoa", "windows"])
        repo = cfg.repo("quadraui")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "Define the shared seam contract",
            "body": "## Files\n- src/shared/render_contract.rs\n",
            "labels": [],
        }

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=321,
            machine=machine, board=board,
        )  # must not raise — already scoped to the seam
        mock_dispatch_triage.assert_not_called()
        mock_file_and_queue.assert_not_called()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_no_backends_declared_falls_through_to_heuristic_scorer(
        self, mock_get_issue, mock_dispatch_triage, mock_file_and_queue,
    ) -> None:
        """A repo with no `backends:` declared at all never takes this
        rung — status quo, falls straight through to the existing
        heuristic-scorer path below it."""
        cfg = self._cfg(backends=None)
        repo = cfg.repo("quadraui")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "Fix render path in every backend",
            "body": self._MULTI_BACKEND_BODY,
            "labels": [],
        }

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=321,
            machine=machine, board=board,
        )  # must not raise — no backends declared, heuristic scorer below
        # threshold for this small body, so nothing fires at all
        mock_dispatch_triage.assert_not_called()
        mock_file_and_queue.assert_not_called()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.decomposition_chat.dispatch_size_triage_review")
    @patch("coord.github_ops.get_issue")
    def test_flagged_but_no_file_evidence_falls_through_to_heuristic_scorer(
        self, mock_get_issue, mock_dispatch_triage, mock_file_and_queue,
    ) -> None:
        """Named by prose but with no `## Files` declaration at all — the
        mechanical check can't build a well-formed split, so it falls
        through to the heuristic scorer rather than refusing with nothing
        to act on."""
        cfg = self._cfg(["gtk", "cocoa", "windows"])
        repo = cfg.repo("quadraui")
        machine = cfg.machines[0]
        board = Board(repos=cfg.repos, machines=cfg.machines)
        mock_get_issue.return_value = {
            "title": "Fix render path in every backend",
            "body": "just prose, no files section",
            "labels": [],
        }

        enforce_preflight_guard(
            proposal_type="work", repo=repo, config=cfg, issue_number=321,
            machine=machine, board=board,
        )  # must not raise — below the heuristic threshold too
        mock_dispatch_triage.assert_not_called()
        mock_file_and_queue.assert_not_called()


class TestEpicDecomposeBriefing:
    """#3132 acceptance: dispatching `type="epic-decompose"` against a
    fixture epic renders a briefing carrying the decompose contract — file
    and register children, implement slice 1, leave the epic open — as a
    durable part of what the worker is told, not just something the epic's
    own body happens to say.

    #3246: queuing the first batch of children and re-queuing the epic
    behind them used to be steps 2/3 of this same contract, worker-executed
    — and worked only ~half the time, invisibly, because a one-shot
    worker's own report of having run `coord drive-queue add` was the only
    evidence it ever happened. Those two steps moved coordinator-side (see
    `coord.drive`'s post-leg handling), so the contract no longer asks the
    worker to run them — it explicitly tells the worker NOT to.
    """

    def test_contract_text_states_the_full_workflow(self) -> None:
        """Unit-level: the contract text itself names every step #3132's
        acceptance criteria call out, and explicitly hands #3246's two
        queueing steps to the coordinator rather than asking for them."""
        assert "add-child" in EPIC_DECOMPOSE_CONTRACT
        assert "Implement only the first slice" in EPIC_DECOMPOSE_CONTRACT
        assert "Leave this epic open" in EPIC_DECOMPOSE_CONTRACT
        assert "Do NOT queue" in EPIC_DECOMPOSE_CONTRACT
        assert "coordinator-side" in EPIC_DECOMPOSE_CONTRACT

    def test_epic_decompose_briefing_names_the_issue(self) -> None:
        rendered = epic_decompose_briefing(1120)
        assert "#1120" in rendered
        assert "Leave this epic open" in rendered

    @patch("coord.dispatch.httpx.post")
    def test_dispatch_renders_contract_into_the_wire_briefing(
        self, mock_post,
    ) -> None:
        """Black-box: run the real `dispatch()` for a fixture epic and
        inspect the exact JSON payload it would POST to the agent — the
        briefing a worker actually sees."""
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", default_branch="main")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1120, issue_title="quadraui audit epic",
            rationale="epic decomposition pickup",
            briefing="Decompose fully; queue the first batch; see epic body.",
            type=EPIC_DECOMPOSE_TYPE,
        )
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(p, cfg)

        mock_post.assert_called_once()
        wire_briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "Do NOT queue" in wire_briefing
        assert "coordinator-side" in wire_briefing
        assert "Leave this epic open" in wire_briefing
        assert "#1120" in wire_briefing
        # The operator/epic-author's own briefing text is preserved too —
        # this is an ADDENDUM, not a replacement.
        assert "Decompose fully; queue the first batch" in wire_briefing

    def test_contract_add_child_invocation_has_no_flag(self) -> None:
        """Regression for the #3132 review finding: an earlier draft of this
        contract told the worker to run `coord milestone add-child <repo>
        <epic> --child <issue>`, but the real CLI
        (``coord.commands.milestone.milestone_add_child_cmd``) takes REPO
        EPIC ISSUE as three positional arguments and has no ``--child``
        option at all — a worker following the old text verbatim hit
        `Error: No such option: --child` on its very first registration
        command and never linked a single child issue to the epic.
        """
        # The old, broken invocation was
        # "coord milestone add-child <repo> <epic> --child <issue>" — assert
        # the correct positional-only invocation is present instead of that.
        assert (
            "coord milestone add-child <repo> <this epic's issue number> "
            "<new issue number>"
        ) in EPIC_DECOMPOSE_CONTRACT
        assert "add-child <repo>" in EPIC_DECOMPOSE_CONTRACT
        assert "--child <" not in EPIC_DECOMPOSE_CONTRACT

    def test_contract_add_child_invocation_matches_real_cli_argv_shape(
        self, tmp_path,
    ) -> None:
        """Black-box: actually run the ``coord milestone add-child`` argv
        shape the contract prescribes (REPO EPIC ISSUE, positional, no
        flag) through the real Click command and confirm it succeeds —
        rather than trusting the docstring text alone. This is the argv
        check the reviewer noted was missing: a substring match on
        "add-child" alone would not have caught the old ``--child`` typo.
        """
        from click.testing import CliRunner

        from coord.cli import main

        config_yaml = """\
repos:
  - name: api
    github: acme/api
    default_branch: main
machines:
  - name: laptop
    host: laptop.tailnet
    repos: [api]
    repo_paths:
      api: /tmp/api
"""
        config_file = tmp_path / "coordinator.yml"
        config_file.write_text(config_yaml)

        def get_issue(repo, number):
            if number == 1120:
                return {
                    "number": 1120, "title": "epic",
                    "body": "Epic intro.\n", "state": "OPEN",
                }
            return {"number": number, "title": f"issue {number}", "body": "", "state": "OPEN"}

        with patch("coord.github_ops.get_issue", side_effect=get_issue), \
             patch("coord.github_ops.update_issue_body") as mock_update:
            # Exactly the argv shape EPIC_DECOMPOSE_CONTRACT's step 1
            # prescribes: REPO EPIC ISSUE, all positional, no --child.
            result = CliRunner().invoke(
                main,
                ["milestone", "add-child", "api", "1120", "1050", "--config", str(config_file)],
            )
        assert result.exit_code == 0, result.output
        mock_update.assert_called_once()


class TestPostBriefing:
    @patch("coord.dispatch.github_ops.post_issue_comment")
    def test_posts_comment(
        self, mock_comment: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        post_briefing(proposal, config)
        mock_comment.assert_called_once()
        args = mock_comment.call_args.args
        assert args[0] == "acme/api"
        assert args[1] == 10
        assert "laptop" in args[2]
        assert "auth.py" in args[2]

    def test_unknown_repo_raises(self, config: Config) -> None:
        bad = Proposal(
            id=1, machine_name="laptop", repo_name="ghost",
            issue_number=1, issue_title="x", rationale="",
        )
        with pytest.raises(ValueError, match="Unknown repo"):
            post_briefing(bad, config)

    @patch("coord.dispatch.github_ops.add_issue_labels")
    @patch("coord.dispatch.github_ops.post_issue_comment")
    def test_auto_labels_issue_with_tracked_labels(
        self,
        mock_comment: MagicMock,
        mock_add_labels: MagicMock,
        config: Config,
        proposal: Proposal,
    ) -> None:
        """post_briefing must tag the issue with cfg.pipeline.tracked_labels()
        so the TUI Pipeline panel picks it up.  Without this, manually
        filed issues stay invisible until the user remembers to label them
        (we hit this on quadraui#263)."""
        post_briefing(proposal, config)
        mock_add_labels.assert_called_once_with("acme/api", 10, ["coord"])

    @patch("coord.dispatch.github_ops.add_issue_labels")
    @patch("coord.dispatch.github_ops.post_issue_comment")
    def test_labeling_failure_does_not_break_briefing(
        self,
        mock_comment: MagicMock,
        mock_add_labels: MagicMock,
        config: Config,
        proposal: Proposal,
    ) -> None:
        """Labeling is best-effort — a `gh` failure must not propagate
        and break the briefing flow."""
        mock_add_labels.side_effect = RuntimeError("gh not installed")
        post_briefing(proposal, config)  # must not raise
        mock_comment.assert_called_once()
        mock_add_labels.assert_called_once()

    @patch("coord.dispatch.github_ops.post_issue_comment")
    def test_strips_coordinator_owned_doc_into_do_not_touch(
        self, mock_comment: MagicMock, config: Config,
    ) -> None:
        """#4008: an issue's own `## Files` naming a coordinator-owned doc
        (CLAUDE.md, the fleet-wide default) must never show up as a file
        to EDIT in the posted briefing — only under "do not touch". Posting
        it as editable hands the worker a diff guaranteed to trip review's
        mandatory COORDINATOR-OWNED DOC EDITED gate."""
        proposal = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=10,
            issue_title="Fix auth", rationale="best fit",
            files_likely=["auth.py", "CLAUDE.md"], briefing="Fix the auth module",
        )
        post_briefing(proposal, config)
        body = mock_comment.call_args.args[2]
        assert "**Files:** `auth.py`" in body
        assert "`CLAUDE.md`" not in body.split("**Do not touch:**")[0]
        assert "**Do not touch:**" in body
        assert "`CLAUDE.md`" in body.split("**Do not touch:**")[1].splitlines()[0]

    @patch("coord.dispatch.github_ops.post_issue_comment")
    def test_do_not_touch_lists_coordinator_doc_even_with_empty_files_likely(
        self, mock_comment: MagicMock, config: Config,
    ) -> None:
        """#4008 review: `proposal.files_likely` is only ever populated by the
        `brain.py` planner route — every DRIVE-QUEUE dispatch (`coord assign`,
        `coord milestone dispatch`, the board daemon's drive tick) builds its
        `Proposal` with `files_likely=[]`. The incident this issue is about
        happened on exactly that path: the issue's own `## Files` named
        `CLAUDE.md`, but the posted briefing showed neither "Files" nor "do
        not touch" for it, so the worker edited it straight off the issue
        body and tripped review's mandatory COORDINATOR-OWNED DOC EDITED
        gate. `CLAUDE.md` must land under "do not touch" regardless of
        whether `files_likely` was ever populated."""
        proposal = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=10,
            issue_title="Fix auth", rationale="best fit",
            files_likely=[], briefing="Fix the auth module",
        )
        post_briefing(proposal, config)
        body = mock_comment.call_args.args[2]
        assert "**Files:** (unspecified)" in body
        assert "**Do not touch:**" in body
        assert "`CLAUDE.md`" in body.split("**Do not touch:**")[1].splitlines()[0]

    @patch("coord.dispatch.github_ops.post_issue_comment")
    def test_coordinator_doc_strip_matches_review_gate_reject_set(
        self, mock_comment: MagicMock, config: Config,
    ) -> None:
        """#4008: the briefing's strip-set and the review gate's reject-set
        must be the same answer for the same declared paths — computed by
        the one shared predicate, `coord.models.coordinator_doc_overlap`.

        Uses a repo with a `coordinator_only_files` DIRECTORY entry
        (`docs/`) alongside the fleet-wide `CLAUDE.md` default, so a
        declared path (e.g. `docs/README.md`) and the coordinator-doc
        ENTRY it matches (`docs/`) are two different strings — a test that
        only ever used exact-match files (where the two happen to be
        byte-identical) couldn't tell `coordinator_doc_overlap`'s actual
        return value (matched entries) from the declared paths apart."""
        from coord.models import coordinator_doc_overlap, coordinator_owned_docs

        api_with_doc_dir = Config(
            repos=[Repo(name="api", github="acme/api", coordinator_only_files=["docs/"])],
            machines=config.machines,
        )
        declared = ["auth.py", "CLAUDE.md", "docs/README.md"]
        proposal = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=10,
            issue_title="Fix auth", rationale="best fit",
            files_likely=declared, briefing="Fix the auth module",
        )
        post_briefing(proposal, api_with_doc_dir)
        body = mock_comment.call_args.args[2]
        files_line = body.splitlines()[4]
        assert files_line.startswith("**Files:**")

        coordinator_doc_paths = coordinator_owned_docs(api_with_doc_dir.repo("api"))
        matched_entries = set(coordinator_doc_overlap(declared, coordinator_doc_paths))
        assert matched_entries == {"CLAUDE.md", "docs/"}

        for path in declared:
            edited = f"`{path}`" in files_line
            is_touched = any(
                path_is_sealed_entry(path, entry) for entry in matched_entries
            )
            assert edited == (not is_touched), path


class TestResumeSessionId:
    """#315: resume_session_id flows from Proposal through dispatch payload."""

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_resume_session_id_when_set(
        self, mock_post: MagicMock, config: Config,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Chat",
            rationale="continuation",
            type="refinement",
            resume_session_id="ses-abc-123",
        )
        dispatch(p, config)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["resume_session_id"] == "ses-abc-123"

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_resume_session_id_when_unset(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """Older agents reject unknown keys — the field must be absent when None."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "resume_session_id" not in payload


class TestArtifactPaths:
    """#305: artifact_paths flows from repo config through dispatch payload."""

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_artifact_paths_for_work_assignment(
        self, mock_post: MagicMock,
    ) -> None:
        """Dispatch payload for a work proposal should include the repo's
        artifact_paths so remote agents can stash artifacts without coordinator.yml."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(
                name="api",
                github="acme/api",
                artifact_paths=["target/debug/mybinary*", "dist/*.tar.gz"],
            )],
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Build release",
            rationale="build",
            type="work",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["artifact_paths"] == ["target/debug/mybinary*", "dist/*.tar.gz"]

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_artifact_paths_for_work_when_not_configured(
        self, mock_post: MagicMock,
    ) -> None:
        """Older agents reject unknown keys — artifact_paths must be absent
        when the repo has no artifact_paths configured (empty list)."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],  # no artifact_paths
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Fix bug",
            rationale="fix",
            type="work",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "artifact_paths" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_excludes_artifact_paths_for_review_assignment(
        self, mock_post: MagicMock,
    ) -> None:
        """Dispatch payload for a review proposal should not include
        artifact_paths at all — reviews don't build artifacts, and older
        agents reject unknown payload keys with a 400."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(
                name="api",
                github="acme/api",
                artifact_paths=["target/debug/mybinary*"],
            )],
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Review PR",
            rationale="review",
            type="review",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "artifact_paths" not in payload


class TestNewIssueGuidance:
    """#352: new_issue_guidance flows from repo config through dispatch payload."""

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_new_issue_guidance_for_new_issue_chat(
        self, mock_post: MagicMock,
    ) -> None:
        """Dispatch payload for a new-issue-chat proposal should include
        the repo's resolved new_issue_guidance so the agent can include it
        in the system prompt."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        guidance = "Required sections: Title, Description, Acceptance Criteria"
        cfg = Config(
            repos=[Repo(
                name="api",
                github="acme/api",
                new_issue_guidance=guidance,
            )],
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=0,
            issue_title="(new issue draft)",
            rationale="new-issue-chat",
            type="new-issue-chat",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["new_issue_guidance"] == guidance

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_new_issue_guidance_when_not_configured(
        self, mock_post: MagicMock,
    ) -> None:
        """When the repo has no custom new_issue_guidance, the payload must
        OMIT the field entirely so agents that predate #352 can accept the
        dispatch.  The agent's built-in NEW_ISSUE_CHAT_SYSTEM_PROMPT is fine
        without the guidance augmentation."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],  # no new_issue_guidance
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=0,
            issue_title="(new issue draft)",
            rationale="new-issue-chat",
            type="new-issue-chat",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "new_issue_guidance" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_excludes_new_issue_guidance_for_work_assignment(
        self, mock_post: MagicMock,
    ) -> None:
        """Dispatch payload for a work proposal should not include
        new_issue_guidance — it's only for new-issue-chat type."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        guidance = "Required sections: Title, Description, Acceptance Criteria"
        cfg = Config(
            repos=[Repo(
                name="api",
                github="acme/api",
                new_issue_guidance=guidance,
            )],
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Fix bug",
            rationale="fix",
            type="work",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "new_issue_guidance" not in payload


class TestPrecheckBriefingContract:
    """#4166: a repo's declared `precheck` flows from repo config through
    the dispatch payload for a work/fix proposal."""

    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_precheck_for_work(
        self, mock_post: MagicMock,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        precheck = "cargo clippy --all-targets -- -D warnings && cargo fmt --check"
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", precheck=precheck)],
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Fix bug",
            rationale="fix",
            type="fix",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["precheck"] == precheck

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_precheck_when_not_configured(
        self, mock_post: MagicMock,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],  # no precheck
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Fix bug",
            rationale="work",
            type="work",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "precheck" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_payload_excludes_precheck_for_review_assignment(
        self, mock_post: MagicMock,
    ) -> None:
        """A declared precheck is a work/fix-leg instruction only — a
        review leg reads the diff, it doesn't push anything."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", precheck="make precheck")],
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Fix bug",
            rationale="review",
            type="review",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "precheck" not in payload


class TestWorkerPluginsOptIn:
    """#4531: a repo's `worker_plugins: true` opt-in flows from repo config
    through the dispatch payload, for every assignment type — unlike
    `precheck`, this isn't work/fix-only, since Test and Review legs load
    plugins (and start their LSP servers) on the same machine too."""

    @pytest.mark.parametrize("proposal_type", ["work", "fix", "review"])
    @patch("coord.dispatch.httpx.post")
    def test_payload_carries_worker_plugins_when_repo_opts_in(
        self, mock_post: MagicMock, proposal_type: str,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", worker_plugins=True)],
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Fix bug",
            rationale=proposal_type,
            type=proposal_type,
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["worker_plugins"] is True

    @patch("coord.dispatch.httpx.post")
    def test_payload_omits_worker_plugins_when_not_configured(
        self, mock_post: MagicMock,
    ) -> None:
        """The default (no `worker_plugins` key) is itself the fix — an
        older agent that predates `AssignmentSpec.worker_plugins` must
        never see an unrecognized kwarg, and `default_worker_command`'s own
        `False` default already suppresses plugins for this leg."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],  # no worker_plugins
            machines=[Machine(
                name="laptop",
                host="laptop.tailnet",
                repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        p = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Fix bug",
            rationale="work",
            type="work",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert "worker_plugins" not in payload


class TestProviderDispatch:
    """#324: dispatch() resolves provider name and threads it through the payload and DB."""

    @patch("coord.dispatch.httpx.post")
    def test_default_provider_omitted_from_payload(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """When the effective provider is 'claude' (the default), the wire
        payload must NOT include 'provider' — older agents reject unknown keys
        and the no-config parity requirement demands byte-identical payloads."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "provider" not in payload, (
            "default provider 'claude' must not appear in wire payload "
            "(no-config parity, #324)"
        )

    @patch("coord.dispatch.httpx.post")
    def test_non_default_provider_in_payload(self, mock_post: MagicMock) -> None:
        """When the repo configures a non-default provider, its name is sent
        in the payload so the agent routes the assignment correctly."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="fast-claude")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "fast-claude": ProviderDef(type="claude"),
                    "claude": ProviderDef(type="claude"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "fast-claude", (
            f"expected provider='fast-claude' in payload, got {payload.get('provider')!r}"
        )

    @patch("coord.dispatch.httpx.post")
    def test_result_contains_provider_name_metadata(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """dispatch() returns _provider_name in the result dict so callers
        can persist the resolved name without re-resolving the config chain."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "def"}
        mock_post.return_value = mock_resp

        result = dispatch(proposal, config)
        assert "_provider_name" in result, (
            "dispatch() must inject _provider_name into the return dict (#324)"
        )
        assert result["_provider_name"] == "claude"  # default config

    @patch("coord.dispatch.httpx.post")
    def test_result_provider_name_reflects_repo_override(
        self, mock_post: MagicMock,
    ) -> None:
        """When the repo configures a non-default provider, _provider_name in
        the result reflects the resolved (not just the spec-level) name."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "ghi"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="fast-claude")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "fast-claude": ProviderDef(type="claude"),
                    "claude": ProviderDef(type="claude"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        result = dispatch(p, cfg)
        assert result["_provider_name"] == "fast-claude"

    @patch("coord.dispatch.httpx.post")
    def test_spec_provider_override_beats_repo(self, mock_post: MagicMock) -> None:
        """proposal.provider (spec-level) beats repo.provider in the resolution
        chain and is reflected in both the payload and _provider_name."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "xyz"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="repo-provider")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "repo-provider": ProviderDef(type="claude"),
                    "spec-provider": ProviderDef(type="claude"),
                    "claude": ProviderDef(type="claude"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            provider="spec-provider",  # explicit spec override
        )
        result = dispatch(p, cfg)
        assert result["_provider_name"] == "spec-provider"
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "spec-provider"


class TestProviderLabelDispatch:
    """#1889 acceptance: `providers.labels` — a per-issue-label provider
    override, resolved via `proposal.issue_labels` and slotted into
    `resolve_provider_name`'s precedence chain between the per-assignment
    override and the repo default. Exercises the actual `dispatch()`
    chokepoint every headless path (coord assign, coord approve, coord
    milestone dispatch, coord drive, the drive queue, the auto-loop) funnels
    through, so a fix here covers all of them without a flag to remember."""

    def _cfg(self, *, repo_provider: str | None = None) -> Config:
        return Config(
            repos=[Repo(name="api", github="acme/api", provider=repo_provider)],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "fast-claude": ProviderDef(type="claude"),
                },
                labels={"harness:opencode": "fast-claude"},
            ),
        )

    @patch("coord.dispatch.httpx.post")
    def test_labelled_issue_with_no_spec_provider_resolves_to_label(
        self, mock_post: MagicMock,
    ) -> None:
        """An issue labelled harness:opencode, dispatched via a path that
        passes no --provider (proposal.provider=None), resolves to the
        labelled provider."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            issue_labels=["harness:opencode"],
        )
        result = dispatch(p, self._cfg())
        assert result["_provider_name"] == "fast-claude"
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "fast-claude"

    @patch("coord.dispatch.httpx.post")
    def test_same_issue_without_label_resolves_to_default(
        self, mock_post: MagicMock,
    ) -> None:
        """The same issue WITHOUT the label resolves to the repo/global
        default (here: providers.default, since the repo has none set)."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            issue_labels=["bug"],
        )
        result = dispatch(p, self._cfg())
        assert result["_provider_name"] == "claude"
        payload = mock_post.call_args.kwargs["json"]
        assert "provider" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_explicit_spec_provider_still_beats_label(
        self, mock_post: MagicMock,
    ) -> None:
        """An explicit proposal.provider (the `--provider` flag's carrier)
        still beats a providers.labels match — the precedence chain's top
        link is unchanged."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            issue_labels=["harness:opencode"], provider="claude",
        )
        result = dispatch(p, self._cfg())
        assert result["_provider_name"] == "claude"

    @patch("coord.dispatch.httpx.post")
    def test_label_beats_repo_provider(self, mock_post: MagicMock) -> None:
        """The label link sits above the repo default in the chain — a
        per-issue harness eval overrides even a repo pinned to a different
        provider, with no coordinator.yml edit."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            issue_labels=["harness:opencode"],
        )
        result = dispatch(p, self._cfg(repo_provider="claude"))
        assert result["_provider_name"] == "fast-claude"

    @patch("coord.dispatch.httpx.post")
    def test_plan_type_proposal_not_routed_by_label(
        self, mock_post: MagicMock,
    ) -> None:
        """#1430 gating mirrored for providers.labels: a plan-stage
        proposal must not inherit a harness-eval label meant for the
        eventual work dispatch — same restriction models.labels uses."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            issue_labels=["harness:opencode"], type="plan",
        )
        result = dispatch(p, self._cfg())
        assert result["_provider_name"] == "claude"

    @patch("coord.dispatch.httpx.post")
    def test_provider_label_vs_model_label_conflict_provider_pin_wins(
        self, mock_post: MagicMock,
    ) -> None:
        """#1889's sharp edge (the #1798 class of bug, one level up): an
        issue carries BOTH a providers.labels match (harness:opencode ->
        opencode, whose definition pins a model) AND a models.labels match
        (tier:small -> a Claude alias). #1798 already settled model-vs-
        provider-pin (the pin wins over label-routed models); this proves
        that decision still holds once the PROVIDER itself is also
        label-routed, not just repo/default-routed — i.e. the two label
        levers compose instead of silently disagreeing."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                # #1711: opencode is a non-implicit provider TYPE — declare
                # it so the capability gate doesn't refuse before this
                # test's actual concern (label composition) ever runs.
                capabilities=["provider:opencode"],
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "opencode": ProviderDef(type="opencode", model="opencode/glm-5.2"),
                },
                labels={"harness:opencode": "opencode"},
            ),
            models=ModelsConfig(labels={"tier:small": "haiku"}),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            issue_labels=["harness:opencode", "tier:small"],
        )
        result = dispatch(p, cfg)
        assert result["_provider_name"] == "opencode"
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "opencode"
        assert payload["model"] is None, (
            "the opencode definition's own pinned model must win over the "
            f"tier:small -> 'haiku' Claude-alias label match; got {payload['model']!r}"
        )


class TestProviderDefInPayload:
    """#1796 fix iteration 1 (review finding, blocking): dispatch() must be
    able to carry the resolved provider's own definition (type/binary/model/
    env/extra_args) alongside its name, so a config-free agent (no local
    providers.definitions registry — docs/EPHEMERAL_WORKERS.md) can build
    the provider itself instead of refusing the assignment — but it must
    NEVER attach 'provider_def' on the first attempt, because that field is
    understood only by an agent already updated past #1796's own release;
    attaching it unconditionally (the original #1796 patch) would 400 an
    agent that already supports plain 'provider' (#324) but hasn't yet
    received #1796, breaking already-working named-provider dispatch fleet-
    wide for the length of a rolling update. 'provider_def' is therefore
    sent ONLY as a one-shot retry, fired only once the agent has already
    refused the bare 'provider' payload with a 400 — see dispatch()'s own
    comment for the full reasoning."""

    @patch("coord.dispatch.httpx.post")
    def test_provider_def_not_sent_when_first_attempt_succeeds(
        self, mock_post: MagicMock,
    ) -> None:
        """The common/already-working case (agent resolves 'provider' from
        its own local config, e.g. an already-configured 'oc-mid') must get
        a payload with NO 'provider_def' at all — a single POST, never a
        retry. This is the regression the blocking review finding flagged:
        the original patch attached 'provider_def' here unconditionally."""
        mock_resp = MagicMock()
        mock_resp.status_code = 202
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="oc-mid")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                # #1711's capability gate requires the machine to advertise
                # the resolved provider's TYPE ("opencode") — unrelated to
                # what this test targets (the wire payload), so declare it.
                capabilities=["provider:opencode"],
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "oc-mid": ProviderDef(
                        type="opencode",
                        binary="/opt/opencode/bin/opencode",
                        env={"FOO": "bar"},
                        # #1798: a non-implicit provider type requires a
                        # namespaced `provider/model` id.  Without this pin,
                        # models.default's bare claude alias ("sonnet")
                        # becomes the wire model and the dispatch-time gate
                        # correctly refuses — which is #1798's whole point,
                        # and unrelated to the payload shape under test here.
                        model="opencode/glm-5.2",
                    ),
                    "claude": ProviderDef(type="claude"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        dispatch(p, cfg)
        assert mock_post.call_count == 1
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "oc-mid"
        assert "provider_def" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_provider_def_sent_on_retry_after_400_refusal(
        self, mock_post: MagicMock,
    ) -> None:
        """When the agent refuses the bare 'provider' payload with a 400
        (a genuinely config-free agent, or one whose local registry is
        missing/stale relative to the coordinator's own — #1796's actual
        target case), dispatch() retries exactly once with 'provider_def'
        attached, and the assignment succeeds via the second response.

        Uses real ``httpx.Response`` objects (not bare ``MagicMock``s) so
        ``resp.raise_for_status()`` behaves exactly like the live agent
        server would — matching ``TestDispatchErrorSurfacing``'s existing
        convention for status-code-driven behaviour in this file."""
        import httpx

        request = httpx.Request("POST", "http://laptop.tailnet:7433/assign")
        refusal = httpx.Response(
            400,
            json={"error": "refusing assignment: provider 'oc-mid' could not be resolved"},
            request=request,
        )
        success = httpx.Response(202, json={"id": "abc"}, request=request)
        mock_post.side_effect = [refusal, success]

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="oc-mid")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                capabilities=["provider:opencode"],
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "oc-mid": ProviderDef(
                        type="opencode",
                        binary="/opt/opencode/bin/opencode",
                        env={"FOO": "bar"},
                        # #1798: a non-implicit provider type requires a
                        # namespaced `provider/model` id.  Without this pin,
                        # models.default's bare claude alias ("sonnet")
                        # becomes the wire model and the dispatch-time gate
                        # correctly refuses — which is #1798's whole point,
                        # and unrelated to the payload shape under test here.
                        model="opencode/glm-5.2",
                    ),
                    "claude": ProviderDef(type="claude"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        result = dispatch(p, cfg)
        assert result["id"] == "abc"
        assert mock_post.call_count == 2

        first_payload = mock_post.call_args_list[0].kwargs["json"]
        assert first_payload.get("provider") == "oc-mid"
        assert "provider_def" not in first_payload

        second_payload = mock_post.call_args_list[1].kwargs["json"]
        assert second_payload.get("provider") == "oc-mid"
        assert second_payload.get("provider_def") == {
            "type": "opencode",
            "binary": "/opt/opencode/bin/opencode",
            # Pinned above so the wire model stays inside the opencode
            # namespace (#1798); the retry payload carries it verbatim.
            "model": "opencode/glm-5.2",
            "attach_url": None,
            "env": {"FOO": "bar"},
            "extra_args": [],
        }

    @patch("coord.dispatch.httpx.post")
    def test_no_retry_when_no_matching_definition_to_retry_with(
        self, mock_post: MagicMock,
    ) -> None:
        """A resolved provider name with no providers.definitions entry
        (e.g. providers.default names something never defined) has nothing
        to retry with — dispatch() must not fabricate a provider_def, must
        not retry at all, and must surface the agent's original refusal."""
        import httpx

        request = httpx.Request("POST", "http://laptop.tailnet:7433/assign")
        refusal = httpx.Response(
            400,
            json={"error": "refusing assignment: provider 'never-defined' could not be resolved"},
            request=request,
        )
        mock_post.return_value = refusal

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                # #1711's capability gate keys off the resolved TYPE, which
                # falls back to the bare name for an unregistered provider
                # (see provider_type_for) — declare it so this test reaches
                # the wire-payload code this test actually targets instead
                # of tripping the (correct, unrelated) capability refusal.
                capabilities=["provider:never-defined"],
            )],
            providers=ProvidersConfig(default="never-defined"),
            # #1798: an unregistered provider name resolves to a
            # non-implicit type, which requires a namespaced
            # `provider/model` wire model.  models.default's bare "sonnet"
            # would be refused at dispatch time before the POST — correct,
            # but it would hide the agent-refusal path this test targets.
            models=ModelsConfig(default="opencode/glm-5.2"),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        with pytest.raises(httpx.HTTPStatusError, match="could not be resolved"):
            dispatch(p, cfg)
        assert mock_post.call_count == 1
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "never-defined"
        assert "provider_def" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_provider_def_omitted_when_provider_field_omitted(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """No 'provider' in the payload (vanilla default claude) → no
        'provider_def' either, and no retry is even considered."""
        mock_resp = MagicMock()
        mock_resp.status_code = 202
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)
        assert mock_post.call_count == 1
        payload = mock_post.call_args.kwargs["json"]
        assert "provider" not in payload
        assert "provider_def" not in payload


class TestCustomizedClaudeProviderIncludedInPayload:
    """#1711 review of #324's payload-omission gap: a CUSTOMIZED `claude`
    definition (redefined binary/env/extra_args, still named "claude") must
    not be silently dropped by the "omit when effective name is claude"
    shortcut — that shortcut exists for old-agent compatibility with the
    VANILLA default, not to hide a real customization from the agent."""

    @patch("coord.dispatch.httpx.post")
    def test_vanilla_claude_still_omitted(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """No-config-parity guard: unchanged from #324 when the "claude"
        definition carries no customization at all."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        payload = mock_post.call_args.kwargs["json"]
        assert "provider" not in payload

    @patch("coord.dispatch.httpx.post")
    def test_custom_binary_forces_inclusion(self, mock_post: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                definitions={"claude": ProviderDef(type="claude", binary="/opt/claude/bin/claude")},
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "claude", (
            "a customized 'claude' definition (custom binary) must be sent "
            "on the wire so the agent routes through the provider seam "
            "instead of its hardcoded legacy claude spawn path"
        )

    @patch("coord.dispatch.httpx.post")
    def test_custom_env_forces_inclusion(self, mock_post: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                definitions={"claude": ProviderDef(type="claude", env={"FOO": "bar"})},
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "claude"

    @patch("coord.dispatch.httpx.post")
    def test_custom_extra_args_forces_inclusion(self, mock_post: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                definitions={"claude": ProviderDef(type="claude", extra_args=["--foo"])},
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload.get("provider") == "claude"


class TestProviderMachineCapabilityGate:
    """#1711: dispatch() refuses a provider/machine pairing the target
    machine hasn't declared it can run, BEFORE any HTTP POST happens."""

    @patch("coord.dispatch.httpx.post")
    def test_refuses_opencode_on_a_machine_without_the_capability(
        self, mock_post: MagicMock,
    ) -> None:
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="opencode")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                definitions={"opencode": ProviderDef(type="opencode")},
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        with pytest.raises(ValueError, match="opencode"):
            dispatch(p, cfg)
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_names_a_machine_that_does_support_it(self, mock_post: MagicMock) -> None:
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="opencode")],
            machines=[
                Machine(
                    name="laptop", host="laptop.tailnet", repos=["api"],
                    repo_paths={"api": "/home/user/src/api"},
                ),
                Machine(
                    name="workstation", host="workstation.tailnet", repos=["api"],
                    repo_paths={"api": "/home/user/src/api"},
                    capabilities=["provider:opencode"],
                ),
            ],
            providers=ProvidersConfig(
                definitions={"opencode": ProviderDef(type="opencode")},
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        with pytest.raises(ValueError, match="workstation"):
            dispatch(p, cfg)

    @patch("coord.dispatch.httpx.post")
    def test_allows_opencode_on_a_capable_machine(self, mock_post: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="opencode")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                capabilities=["provider:opencode"],
            )],
            providers=ProvidersConfig(
                # #1798: pin a model in opencode's own namespace — this test
                # is about the machine-capability gate, not model
                # resolution; an unpinned opencode provider would otherwise
                # fall through to `models.default` ("sonnet", a Claude
                # alias) and get refused by the separate #1798 model/
                # provider compatibility gate before reaching the capability
                # assertion this test actually cares about.
                definitions={"opencode": ProviderDef(type="opencode", model="opencode/big-pickle")},
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        dispatch(p, cfg)
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_claude_needs_no_capability_declared(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """No-config parity: the default config fixture declares no
        capabilities at all, and a plain claude dispatch still works."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        mock_post.assert_called_once()


class TestCredentialHealthGate:
    """#3371: dispatch() refuses to route to a machine a live probe
    confirms has a dead claude credential, BEFORE any HTTP POST happens —
    the mechanical "not routable" enforcement, mirroring #1711's shape
    exactly (opt-in *credential_fetcher*, `None` = untouched behaviour)."""

    @patch("coord.dispatch.httpx.post")
    def test_none_fetcher_is_a_no_op(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """Every caller that predates #3371 (credential_fetcher omitted)
        must behave byte-for-byte as before."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_refuses_a_dead_credential_machine(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        with pytest.raises(ValueError, match="not routable"):
            dispatch(proposal, config, credential_fetcher=lambda m: False)
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_allows_a_healthy_credential_machine(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        dispatch(proposal, config, credential_fetcher=lambda m: True)
        mock_post.assert_called_once()


class TestDispatchLivenessGate:
    """#3376: the ONE dispatch liveness precondition, consolidated with
    #3371's credential-health gate above into a single structural check —
    refuses BEFORE any HTTP POST when the issue is already closed, its
    branch already merged, or (unchanged from #3371) the machine fails a
    live credential probe."""

    @patch("coord.dispatch.httpx.post")
    def test_none_fetcher_is_a_no_op(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """A caller that hasn't wired issue_liveness_fetcher in yet is
        byte-for-byte unaffected — same posture as credential_fetcher."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        dispatch(proposal, config)
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_passes_proposal_target_branch_to_the_fetcher(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """#3436: the fetcher must see the DISPATCH'S OWN target branch, not
        just `(repo_name, issue_number)` — the whole point being that a
        merged, zero-commit `issue-{N}-*` sibling (e.g. a review-leg
        branch) must not be able to answer for the real work branch this
        exact dispatch is about to land on."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        proposal.target_branch = "issue-10-fix-auth"
        seen: list[tuple] = []

        def fetcher(repo, num, branch=None):
            seen.append((repo, num, branch))
            return False, False

        dispatch(proposal, config, issue_liveness_fetcher=fetcher)
        assert seen == [("api", 10, "issue-10-fix-auth")]

    @patch("coord.dispatch.record_dispatch_refusal")
    @patch("coord.dispatch.httpx.post")
    def test_refuses_a_closed_issue(
        self, mock_post: MagicMock, mock_record: MagicMock,
        config: Config, proposal: Proposal,
    ) -> None:
        with pytest.raises(DispatchRefused, match="already closed"):
            dispatch(
                proposal, config,
                issue_liveness_fetcher=lambda repo, num, branch=None: (True, False),
            )
        mock_post.assert_not_called()
        mock_record.assert_called_once()

    @patch("coord.dispatch.record_dispatch_refusal")
    @patch("coord.dispatch.httpx.post")
    def test_refuses_an_already_merged_branch(
        self, mock_post: MagicMock, mock_record: MagicMock,
        config: Config, proposal: Proposal,
    ) -> None:
        with pytest.raises(DispatchRefused, match="already merged"):
            dispatch(
                proposal, config,
                issue_liveness_fetcher=lambda repo, num, branch=None: (False, True),
            )
        mock_post.assert_not_called()
        mock_record.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_allows_an_open_unmerged_issue(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp
        dispatch(
            proposal, config,
            issue_liveness_fetcher=lambda repo, num, branch=None: (False, False),
        )
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_still_refuses_dead_credential_via_same_gate(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """#3371's behaviour, now routed through the consolidated gate,
        must still refuse a dead-credential machine — and the substring
        every pre-existing caller matches on ("not routable") is
        preserved."""
        with pytest.raises(ValueError, match="not routable"):
            dispatch(
                proposal, config,
                issue_liveness_fetcher=lambda repo, num, branch=None: (False, False),
                credential_fetcher=lambda m: False,
            )
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_all_three_predicates_raise_the_same_deterministic_exception(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """#3376: all three predicates funnel through the SAME
        `DispatchRefused` #1844 already built — not a second, competing
        "this doesn't count" concept — so every one of them gets the
        existing `EXIT_DISPATCH_REFUSED` "don't charge the retry budget"
        treatment `coord.drive`'s subprocess boundary already applies to
        `enforce_oracle_readiness`/`enforce_epic_dispatch_guard`."""
        with pytest.raises(DispatchRefused):
            dispatch(
                proposal, config,
                issue_liveness_fetcher=lambda repo, num, branch=None: (True, False),
            )
        with pytest.raises(DispatchRefused):
            dispatch(
                proposal, config,
                issue_liveness_fetcher=lambda repo, num, branch=None: (False, True),
            )
        with pytest.raises(DispatchRefused):
            dispatch(
                proposal, config,
                issue_liveness_fetcher=lambda repo, num, branch=None: (False, False),
                credential_fetcher=lambda m: False,
            )
        mock_post.assert_not_called()


class TestProviderAwareModelResolution:
    """#1706 review fix: `config.models.default` is a Claude alias and must
    not silently shadow a non-Claude provider's own pinned `model`. Model
    resolution in `dispatch()` is now provider-aware: keyed off the
    effective provider's `ProviderDef.type`, not its registered name."""

    def test_alias_precedence_explicit_beats_pin_beats_label_beats_default(
        self,
    ) -> None:
        """#1798: pure unit-level check of `resolve_dispatch_model_alias`'s
        full precedence ladder for a non-claude/claude-pty provider that
        pins its own model: explicit --model > the provider's pin > label
        routing > models.default. Isolates the precedence rule itself from
        the HTTP dispatch plumbing exercised by the other tests here."""
        cfg = Config(
            repos=[], machines=[],
            providers=ProvidersConfig(
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "oc-mid": ProviderDef(type="opencode", model="opencode/glm-5.2"),
                },
            ),
        )
        # explicit --model wins over everything, pin included.
        assert resolve_dispatch_model_alias(
            explicit_model="opencode/kimi-k3", label_model="haiku",
            config=cfg, effective_provider_name="oc-mid",
        ) == "opencode/kimi-k3"
        # #1798: the provider's own pin wins over label routing.
        assert resolve_dispatch_model_alias(
            explicit_model=None, label_model="haiku",
            config=cfg, effective_provider_name="oc-mid",
        ) is None, "None signals 'omit --model', letting build_command fall back to the pin"
        # no pin, no explicit -> label routing still applies.
        assert resolve_dispatch_model_alias(
            explicit_model=None, label_model="haiku",
            config=cfg, effective_provider_name="claude",
        ) == "haiku"
        # nothing at all -> models.default.
        assert resolve_dispatch_model_alias(
            explicit_model=None, label_model=None,
            config=cfg, effective_provider_name="claude",
        ) == cfg.models.default

    @patch("coord.dispatch.httpx.post")
    def test_opencode_definition_model_wins_when_no_explicit_override(
        self, mock_post: MagicMock,
    ) -> None:
        """A `coord assign`/`coord approve` with no --model and no label
        routing must NOT force `models.default` ("sonnet") onto an
        opencode dispatch when the provider definition pins its own model —
        the exact scenario from the #1706 issue motivation (GLM/Kimi via
        opencode, pinned once in coordinator.yml)."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="opencode")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                # #1711: opencode is a non-implicit provider TYPE — the
                # target machine must declare it can run it, or dispatch()
                # refuses before these tests' actual concern (model
                # resolution) ever runs.
                capabilities=["provider:opencode"],
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "opencode": ProviderDef(
                        type="opencode", model="zhipuai/glm-4.6",
                    ),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["model"] is None, (
            "spec.model must be left unset so OpenCodeProvider.build_command "
            "falls back to its own definition.model, instead of carrying "
            f"models.default through as a nonsensical opencode --model; got {payload['model']!r}"
        )

    @patch("coord.dispatch.httpx.post")
    def test_explicit_proposal_model_beats_opencode_definition_pin(
        self, mock_post: MagicMock,
    ) -> None:
        """An explicit --model override still wins over the provider's
        pinned model — the provider pin is only a fallback default."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="opencode")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                # #1711: opencode is a non-implicit provider TYPE — the
                # target machine must declare it can run it, or dispatch()
                # refuses before these tests' actual concern (model
                # resolution) ever runs.
                capabilities=["provider:opencode"],
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "opencode": ProviderDef(
                        type="opencode", model="zhipuai/glm-4.6",
                    ),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            model="kimi/moonshot-v1",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["model"] == "kimi/moonshot-v1"

    def test_claude_pty_definition_model_pin_does_not_bypass_models_default(
        self,
    ) -> None:
        """A `claude-pty` definition's pinned `model` must NOT suppress
        `models.default` — that backend's --model has to flow through
        `models.resolve()`'s alias->exact-id translation, which bypassing
        models.default here would sidestep.

        Exercised directly against `resolve_dispatch_model()` rather than
        through `dispatch()` end-to-end: `dispatch()`'s TOS-compliance gate
        (#437) unconditionally refuses `claude-pty` (`human_attended_only=
        True`) regardless of `proposal.type`, before model resolution ever
        runs — the `--interactive` human-attended launcher bypasses
        `dispatch()` entirely instead. `resolve_dispatch_model()` is the
        unit under test for the provider-aware precedence rule itself.
        """
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="interactive")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "interactive": ProviderDef(type="claude-pty", model="opus"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        wire_model = resolve_dispatch_model(p, cfg, "interactive")
        assert wire_model == "sonnet", (
            "models.default must still win for a claude-pty definition "
            f"regardless of its own model pin; got {wire_model!r}"
        )

    @patch("coord.dispatch.httpx.post")
    def test_definition_named_unlike_its_type_is_keyed_by_type_not_name(
        self, mock_post: MagicMock,
    ) -> None:
        """A `claude`-typed definition registered under a non-'claude' name
        (e.g. 'fast-claude') must still defer to models.default — the
        provider-aware skip is keyed off ProviderDef.type, not the
        definition's registered name."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="fast-claude")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "fast-claude": ProviderDef(type="claude", model="opus"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["model"] == "sonnet"

    def _oc_mid_config(self) -> Config:
        """Mirrors the #1798 issue's reproduction: an opencode-type
        provider pinned to a real OpenCode Zen model id, dispatched against
        an issue carrying a Claude tier label."""
        return Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                capabilities=["provider:opencode"],
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "oc-mid": ProviderDef(type="opencode", model="opencode/glm-5.2"),
                },
            ),
        )

    @patch("coord.dispatch.httpx.post")
    def test_tier_label_does_not_override_opencode_provider_pin(
        self, mock_post: MagicMock,
    ) -> None:
        """#1798 named acceptance test: `--provider oc-mid` on an issue
        carrying a tier label (`tier:small` -> the Claude alias `haiku`,
        via `models.labels`) must dispatch the PROVIDER's pinned model
        (`opencode/glm-5.2`), not the label's — the exact reproduction from
        the #1798 issue (`coord assign --dry-run --provider oc-mid ...`
        against issue #1079). Fails against pre-#1798 code, which returned
        `explicit_model or label_model` unconditionally and shipped
        `--model haiku` to the opencode binary."""
        from coord.config import ModelsConfig

        cfg = self._oc_mid_config()
        cfg.models = ModelsConfig(default="sonnet", labels={"tier:small": "haiku"})
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1079, issue_title="x", rationale="", type="work",
            issue_labels=["coord", "status:ready", "tier:small"],
            provider="oc-mid",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["model"] is None, (
            "spec.model must be left unset so OpenCodeProvider.build_command "
            "falls back to the provider definition's own pinned model "
            f"('opencode/glm-5.2'), not the label-routed Claude alias "
            f"'haiku'; got {payload['model']!r}"
        )

    @patch("coord.dispatch.httpx.post")
    def test_explicit_model_wins_over_both_label_and_opencode_pin(
        self, mock_post: MagicMock,
    ) -> None:
        """#1798 named acceptance test: an explicit --model still wins over
        BOTH the tier label AND the provider's own pin — a human being
        specific about the model overrides every automatic routing rule."""
        from coord.config import ModelsConfig

        cfg = self._oc_mid_config()
        cfg.models = ModelsConfig(default="sonnet", labels={"tier:small": "haiku"})
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "abc"}
        mock_post.return_value = mock_resp

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=1079, issue_title="x", rationale="", type="work",
            issue_labels=["tier:small"], provider="oc-mid",
            model="opencode/kimi-k3",
        )
        dispatch(p, cfg)
        payload = mock_post.call_args.kwargs["json"]
        assert payload["model"] == "opencode/kimi-k3"


class TestModelProviderCompatibilityGate:
    """#1798 named acceptance test: refuse a model that cannot plausibly
    belong to the resolved provider's backend type, before dispatch spends
    a worktree/network round-trip discovering the backend rejects it. See
    `coord.dispatch.enforce_model_provider_compatibility` and
    `coord.config.model_plausible_for_provider_type`."""

    def test_noop_when_wire_model_is_none(self) -> None:
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
            )],
        )
        enforce_model_provider_compatibility(
            wire_model=None, effective_provider_name="claude", config=cfg,
        )  # must not raise

    def test_noop_for_matching_namespaces(self) -> None:
        cfg = Config(
            repos=[], machines=[],
            providers=ProvidersConfig(
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "oc-mid": ProviderDef(type="opencode", model="opencode/glm-5.2"),
                },
            ),
        )
        enforce_model_provider_compatibility(
            wire_model="sonnet", effective_provider_name="claude", config=cfg,
        )
        enforce_model_provider_compatibility(
            wire_model="opencode/glm-5.2", effective_provider_name="oc-mid", config=cfg,
        )

    def test_claude_alias_refused_for_opencode_provider(self) -> None:
        """A Claude alias explicitly forced onto an opencode-type provider
        (e.g. --model haiku --provider oc-mid) is refused before dispatch,
        naming both the model and the provider — rather than being shipped
        to the opencode binary for it to reject mid-run."""
        cfg = Config(
            repos=[], machines=[],
            providers=ProvidersConfig(
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "oc-mid": ProviderDef(type="opencode", model="opencode/glm-5.2"),
                },
            ),
        )
        with pytest.raises(ValueError) as exc_info:
            enforce_model_provider_compatibility(
                wire_model="haiku", effective_provider_name="oc-mid", config=cfg,
            )
        message = str(exc_info.value)
        assert "haiku" in message
        assert "oc-mid" in message

    def test_opencode_style_model_refused_for_claude_provider(self) -> None:
        """An opencode `provider/model`-shaped identifier explicitly forced
        onto a claude-type provider is refused the same way, naming both."""
        cfg = Config(
            repos=[], machines=[],
            providers=ProvidersConfig(
                definitions={"claude": ProviderDef(type="claude")},
            ),
        )
        with pytest.raises(ValueError) as exc_info:
            enforce_model_provider_compatibility(
                wire_model="opencode/glm-5.2", effective_provider_name="claude", config=cfg,
            )
        message = str(exc_info.value)
        assert "opencode/glm-5.2" in message
        assert "claude" in message

    @patch("coord.dispatch.httpx.post")
    def test_dispatch_refuses_mismatched_explicit_model_before_posting(
        self, mock_post: MagicMock,
    ) -> None:
        """End-to-end: `dispatch()` itself refuses before ever POSTing to
        the agent server — the gate is wired into the real dispatch path,
        not just unit-tested in isolation."""
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/home/user/src/api"},
                capabilities=["provider:opencode"],
            )],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "oc-mid": ProviderDef(type="opencode", model="opencode/glm-5.2"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="x", rationale="", type="work",
            provider="oc-mid", model="haiku",
        )
        with pytest.raises(ValueError, match="haiku"):
            dispatch(p, cfg)
        mock_post.assert_not_called()


class TestDispatchErrorSurfacing:
    """#1527: a rejected dispatch must surface the agent's own reason —
    ``AgentServer.assign`` raises a precise ``ValueError`` and
    ``agent_app.py``'s ``/assign`` route returns it as ``{"error": ...}``
    with a 400; plain ``resp.raise_for_status()`` used to discard it."""

    @patch("coord.dispatch.httpx.post")
    def test_400_with_json_error_body_is_surfaced(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        import httpx

        request = httpx.Request("POST", "http://laptop.tailnet:7433/assign")
        mock_post.return_value = httpx.Response(
            400,
            json={"error": "repo path does not exist: /home/user/src/api"},
            request=request,
        )
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            dispatch(proposal, config)
        message = str(exc_info.value)
        assert "repo path does not exist: /home/user/src/api" in message
        assert "laptop" in message

    @patch("coord.dispatch.httpx.post")
    def test_400_with_non_json_body_falls_back_to_raw_text(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        import httpx

        request = httpx.Request("POST", "http://laptop.tailnet:7433/assign")
        mock_post.return_value = httpx.Response(
            400, text="upstream gateway error", request=request,
        )
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            dispatch(proposal, config)
        assert "upstream gateway error" in str(exc_info.value)

    @patch("coord.dispatch.httpx.post")
    def test_400_with_empty_body_falls_back_to_status_line(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        import httpx

        request = httpx.Request("POST", "http://laptop.tailnet:7433/assign")
        mock_post.return_value = httpx.Response(400, request=request)
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            dispatch(proposal, config)
        message = str(exc_info.value)
        assert "400 Bad Request" in message

    @patch("coord.dispatch.httpx.post")
    def test_classify_error_still_sees_status_code(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """The re-raised exception must keep `.response` intact so
        `coord.network.classify_error`/`is_retryable` — which inspect
        `exc.response.status_code` — keep working unchanged."""
        import httpx

        from coord.network import classify_error

        request = httpx.Request("POST", "http://laptop.tailnet:7433/assign")
        mock_post.return_value = httpx.Response(
            400, json={"error": "unhandled repo"}, request=request,
        )
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            dispatch(proposal, config)
        exc = exc_info.value
        assert exc.response.status_code == 400
        state, reason = classify_error(exc)
        assert "unhandled repo" in reason

    @patch("coord.dispatch.httpx.post")
    def test_low_disk_400_raises_dispatch_refused_not_http_error(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """The agent's low-disk refusal (`AgentServer.assign`,
        coord/agent.py) must not be retried by `dispatch_with_retry` or
        counted as an ordinary dispatch failure by `coord.drive_queue` —
        both would otherwise hammer/penalize a machine for a purely
        transient, self-clearing condition. `dispatch()` recognises
        `cargo_cache.LOW_DISK_HOLD_MARKER` in the 400 body and raises
        `DispatchRefused` (a `ValueError` subclass) instead of a retryable
        `httpx.HTTPStatusError`."""
        import httpx

        from coord import cargo_cache

        request = httpx.Request("POST", "http://laptop.tailnet:7433/assign")
        mock_post.return_value = httpx.Response(
            400,
            json={
                "error": (
                    "refusing to accept a 'work' assignment on this "
                    "machine: free disk space (1.0G) is below the 10.0G "
                    f"floor. {cargo_cache.LOW_DISK_HOLD_MARKER}"
                ),
            },
            request=request,
        )
        with pytest.raises(DispatchRefused) as exc_info:
            dispatch(proposal, config)
        message = str(exc_info.value)
        assert "laptop" in message
        assert cargo_cache.is_low_disk_hold_reason(message)

    @patch("coord.dispatch.httpx.post")
    def test_low_disk_refusal_is_not_retried(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """`dispatch_with_retry` must give up immediately on a low-disk
        refusal rather than sleeping and re-POSTing to the same low-disk
        machine three times."""
        import httpx

        from coord import cargo_cache

        request = httpx.Request("POST", "http://laptop.tailnet:7433/assign")
        mock_post.return_value = httpx.Response(
            400,
            json={
                "error": (
                    f"refusing: disk is low. {cargo_cache.LOW_DISK_HOLD_MARKER}"
                ),
            },
            request=request,
        )
        with pytest.raises(DispatchRefused):
            dispatch_with_retry(proposal, config, max_retries=3, backoff_base=0.0)
        # Exactly one POST — no retry loop at all, unlike a plain
        # retryable httpx error (which would post up to max_retries + 1 times).
        assert mock_post.call_count == 1


class TestProviderNamePersistence:
    """#324: record_dispatched() persists provider_name on the assignment row."""

    # #2884 bucket B: these two used to hand-roll `sqlite3.connect(":memory:")`
    # + _ensure_schema + override_connection — a verbatim re-implementation of
    # the autouse `coord_db` fixture, which already gives every test exactly
    # that. Declaring `coord_db` receives the same connection and follows
    # COORD_TEST_BACKEND. The raw row read goes through `coord.sql.execute`
    # (the #2719 paramstyle seam) rather than `conn.execute("... ?")` so the
    # `?` placeholder is translated for whichever backend is live.

    def test_record_dispatched_stores_provider_name(self, coord_db) -> None:
        """provider_name kwarg is persisted in the assignments table."""
        from coord import sql
        from coord.state import record_dispatched, load_dispatched

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            briefing="do the thing", type="work",
        )
        record_dispatched(
            assignment_id="asgn-001",
            proposal=p,
            repo_github="acme/api",
            provider_name="fast-claude",
        )
        rows = load_dispatched()
        assert rows, "expected at least one dispatched row"
        # The raw row should carry provider_name
        row = sql.execute(
            coord_db,
            "SELECT provider_name FROM assignments WHERE assignment_id=?",
            ("asgn-001",),
        ).fetchone()
        assert row is not None
        assert row["provider_name"] == "fast-claude"

    def test_record_dispatched_provider_name_defaults_to_null(self, coord_db) -> None:
        """When provider_name is not passed, the column stays NULL (backward
        compat — existing callers in cli.py don't pass the arg)."""
        from coord import sql
        from coord.state import record_dispatched

        p = Proposal(
            id=1, machine_name="laptop", repo_name="api",
            issue_number=10, issue_title="Fix auth", rationale="ok",
            briefing="do the thing", type="work",
        )
        record_dispatched(
            assignment_id="asgn-002",
            proposal=p,
            repo_github="acme/api",
            # no provider_name → default None
        )
        row = sql.execute(
            coord_db,
            "SELECT provider_name FROM assignments WHERE assignment_id=?",
            ("asgn-002",),
        ).fetchone()
        assert row is not None
        assert row["provider_name"] is None


class TestBackendCapabilityFromTitle:
    """#4056: `[win]`/`[macos]`/`[gtk]` is a leading issue-title tag that
    names a backend capability — distinct from bookkeeping tags like
    `[retry]`/`[fix-1]` that must never be mistaken for one.
    """

    def test_win_tag_maps_to_windows(self) -> None:
        assert backend_capability_from_title(
            "[win] Service the control channel in the Windows runners"
        ) == "windows"

    def test_macos_tag_maps_to_macos(self) -> None:
        assert backend_capability_from_title("[macos] Fix the dock icon") == "macos"

    def test_gtk_tag_maps_to_gtk(self) -> None:
        assert backend_capability_from_title("[gtk] Fix the scrollbar") == "gtk"

    def test_retry_bookkeeping_tag_ahead_of_backend_tag_still_matches(self) -> None:
        """A retry's own title carries `[retry]` ahead of the original
        `[win]` tag — every leading tag is checked, not just the first."""
        assert backend_capability_from_title(
            "[retry] [win] Service the control channel"
        ) == "windows"

    def test_bookkeeping_only_tag_returns_none(self) -> None:
        assert backend_capability_from_title("[retry] [fix-1] Tidy up logging") is None

    def test_non_leading_bracket_is_not_a_backend_tag(self) -> None:
        """A bracket mentioned later in free text must not count — only
        the LEADING run of tags is backend routing."""
        assert backend_capability_from_title("Tidy up the [gtk] widget code") is None

    def test_no_tag_at_all_returns_none(self) -> None:
        assert backend_capability_from_title("Fix auth") is None


class TestRouteWorkByCapability:
    """#3241: a `type="work"` dispatch whose declared `## Files` match
    `smoke_tests.capability_rules` must route to a machine that can
    actually run the gated suite, reusing `coord.smoke.match_rules` — the
    same matcher the Test stage's own routing already uses.
    """

    def test_no_matching_rule_returns_none(self) -> None:
        """The overwhelmingly common case: no rule matches this diff at
        all, so the caller must leave `proposal.machine_name` untouched."""
        machines = [
            Machine(name="dell64", host="dell64.tailnet", repos=["quadraui"]),
        ]
        result = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            files_likely=["src/cli.py"],
            machines=machines,
            capability_rules=[SmokeRule(files=["src/macos/"], requires=["macos"])],
        )
        assert result is None

    def test_win_tagged_issue_routes_even_when_no_file_rule_matches(self) -> None:
        """#4056: quadraui#2719's shape — a `[win]`-tagged issue whose
        declared `## Files` don't match any `capability_rules` entry must
        still route to the windows host, instead of reading as "nothing
        required" and leaving the proposed (non-Windows) machine in place."""
        machines = [
            Machine(
                name="precision", host="precision.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk"],
            ),
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["windows"],
            ),
        ]
        result = route_work_by_capability(
            proposed_machine_name="precision",
            repo_name="quadraui",
            files_likely=["quadraui/src/control_channel.rs"],
            machines=machines,
            capability_rules=[SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"])],
            issue_title="[win] Service the control channel in the Windows runners",
        )
        assert result is not None
        assert result.machine_name == "dell64"
        assert result.rerouted is True
        assert result.unmet_capabilities == ()

    def test_repo_requires_routes_even_when_no_file_rule_matches(self) -> None:
        """#3351: vimcode's shape — the repo unconditionally `requires` a
        capability that no `capability_rules` entry (file-keyed) could ever
        express repo-wide. A diff touching files matching NO rule at all
        must still reroute to a machine that declares it."""
        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["vimcode"],
                repo_paths={"vimcode": "/home/user/src/vimcode"},
                capabilities=["rust"],
            ),
            Machine(
                name="precision", host="precision.tailnet", repos=["vimcode"],
                repo_paths={"vimcode": "/home/user/src/vimcode"},
                capabilities=["rust", "nvim"],
            ),
        ]
        result = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="vimcode",
            files_likely=["src/parser.rs"],
            machines=machines,
            capability_rules=[],
            repo_requires=["nvim"],
        )
        assert result is not None
        assert result.machine_name == "precision"
        assert result.rerouted is True
        assert result.unmet_capabilities == ()

    def test_repo_requires_empty_behaves_exactly_as_before(self) -> None:
        """No `repo_requires` at all (the default) must match today's
        behaviour precisely — the overwhelming majority of repos never set
        `Repo.requires`."""
        machines = [
            Machine(name="dell64", host="dell64.tailnet", repos=["quadraui"]),
        ]
        result = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            files_likely=["src/cli.py"],
            machines=machines,
            capability_rules=[SmokeRule(files=["src/macos/"], requires=["macos"])],
        )
        assert result is None

    def test_no_capable_machine_for_repo_returns_none(self) -> None:
        """No configured machine can even work on this repo at all — that
        refusal belongs to `dispatch()`'s own unresolved-machine/repo_path
        checks, not here."""
        machines = [
            Machine(name="dell64", host="dell64.tailnet", repos=["other-repo"]),
        ]
        result = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            files_likely=["src/macos/backend.rs"],
            machines=machines,
            capability_rules=[SmokeRule(files=["src/macos/"], requires=["macos"])],
        )
        assert result is None

    def test_single_capability_diff_reroutes_to_capable_machine(self) -> None:
        """quadraui#913's shape: a macOS-only diff proposed onto a Linux
        box must reroute to the machine that actually declares `macos`."""
        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk", "windows"],
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["macos"],
            ),
        ]
        result = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            files_likely=["quadraui/src/macos/backend.rs"],
            machines=machines,
            capability_rules=[SmokeRule(files=["quadraui/src/macos/"], requires=["macos"])],
        )
        assert result is not None
        assert result.machine_name == "macmini"
        assert result.unmet_capabilities == ()
        assert result.rerouted is True

    def test_already_capable_proposed_machine_is_not_rerouted(self) -> None:
        """No pointless reroute (and lost build cache) when the proposed
        machine already fully satisfies the matched capabilities."""
        machines = [
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["macos"],
            ),
            Machine(
                name="macmini2", host="macmini2.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["macos"],
            ),
        ]
        result = route_work_by_capability(
            proposed_machine_name="macmini",
            repo_name="quadraui",
            files_likely=["quadraui/src/macos/backend.rs"],
            machines=machines,
            capability_rules=[SmokeRule(files=["quadraui/src/macos/"], requires=["macos"])],
        )
        assert result is not None
        assert result.machine_name == "macmini"
        assert result.rerouted is False
        assert result.unmet_capabilities == ()

    def test_multi_capability_diff_never_returns_zero_machines(self) -> None:
        """The #3241 wrinkle: a diff spanning gtk+windows AND macos has no
        single machine satisfying the union (no AND-the-requirements
        refusal — that's the #1678 shape). The machine covering the MOST
        of the matched capabilities wins, and `unmet_capabilities` names
        what it still can't verify."""
        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk", "windows"],
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["macos"],
            ),
        ]
        rules = [
            SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
        ]
        result = route_work_by_capability(
            proposed_machine_name="someone-else",
            repo_name="quadraui",
            files_likely=[
                "quadraui/src/gtk/popup.c",
                "quadraui/src/macos/backend.rs",
            ],
            machines=machines,
            capability_rules=rules,
        )
        assert result is not None
        assert result.machine_name in ("dell64", "macmini")
        assert result.unmet_capabilities  # neither machine fully covers it
        assert len(result.unmet_capabilities) == 1

    def test_multi_capability_tie_break_is_deterministic_by_config_order(self) -> None:
        """Two machines tied on coverage, and the proposed machine isn't one
        of them — the FIRST machine in `machines` (coordinator.yml
        declaration order) wins, not set/dict iteration order."""
        machines = [
            Machine(
                name="first", host="first.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk"],
            ),
            Machine(
                name="second", host="second.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["macos"],
            ),
        ]
        rules = [
            SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
        ]
        result = route_work_by_capability(
            proposed_machine_name="neither-of-these",
            repo_name="quadraui",
            files_likely=[
                "quadraui/src/gtk/popup.c",
                "quadraui/src/macos/backend.rs",
            ],
            machines=machines,
            capability_rules=rules,
        )
        assert result is not None
        assert result.machine_name == "first"

    def test_briefing_note_names_unmet_capabilities_and_forbids_self_recording(self) -> None:
        note = CapabilityRouting(
            machine_name="dell64", unmet_capabilities=("macos",), rerouted=False,
        ).briefing_note("dell64")
        assert "macos" in note
        assert "dell64" in note
        assert "Do NOT self-record" in note

    def test_machine_with_no_repo_path_is_never_a_reroute_target(self) -> None:
        """#3241 review: the sibling `select_fix_machine._capable()` check a
        few hundred lines below requires `repo_path(repo_name) is not
        None`. `macmini` declares `quadraui` under `repos:` but has no
        `repo_paths` entry configured — it must never be picked, even
        though it's the only machine declaring `macos`. Before this fix,
        `dispatch()` would set `proposal.machine_name = "macmini"` and only
        THEN hit its own pre-existing `repo_path` check and raise, leaving
        the proposal mutated to an undispatchable machine."""
        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk", "windows"],
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                capabilities=["macos"],  # no repo_paths entry
            ),
        ]
        result = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            files_likely=["quadraui/src/macos/backend.rs"],
            machines=machines,
            capability_rules=[SmokeRule(files=["quadraui/src/macos/"], requires=["macos"])],
        )
        assert result is not None
        # dell64 is the only surviving candidate — macmini is filtered out
        # before scoring, so it can never win even though it fully covers
        # the matched capability.
        assert result.machine_name == "dell64"
        assert result.unmet_capabilities == ("macos",)

    def test_paused_machine_is_never_a_reroute_target(self) -> None:
        """#3241 review: this reroute path has always used the FULL
        `paused_set()` — the same one `coord.brain.propose()` and `coord
        assign`'s CLI both gate a `type="work"` proposal's machine on. A
        reroute must not silently land the work on a machine the operator
        explicitly `coord pause`d. (`rank_smoke_machines`/`select_fix_machine`
        also resolve the FULL `paused_set()` now too, since #3599 — a
        release cordon is no longer exempted for a follow-on leg either.)"""
        from coord.machine_pause import local_pause

        local_pause("macmini")
        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk", "windows"],
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["macos"],
            ),
        ]
        result = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            files_likely=["quadraui/src/macos/backend.rs"],
            machines=machines,
            capability_rules=[SmokeRule(files=["quadraui/src/macos/"], requires=["macos"])],
        )
        assert result is not None
        assert result.machine_name == "dell64"
        assert result.unmet_capabilities == ("macos",)

    def test_quiet_hours_machine_is_never_a_reroute_target(self) -> None:
        """Same cordon as the pause test above, but via a declared
        `quiet_hours` window instead of an explicit `coord pause` — both
        fold into `paused_set()` (#1862). *now* is pinned (the same seam
        `rank_smoke_machines` exposes, #2636) so this is deterministic
        rather than depending on the real wall clock."""
        from datetime import datetime, time, timezone

        from coord.models import QuietHours

        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk", "windows"],
            ),
            dataclasses_replace(
                Machine(
                    name="macmini", host="macmini.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=["macos"],
                ),
                quiet_hours=QuietHours(start=time(22, 0), end=time(8, 0), tz="UTC"),
            ),
        ]
        # 2026-08-23 04:00 UTC — inside macmini's 22:00-08:00 UTC window.
        inside_window = datetime(2026, 8, 23, 4, 0, tzinfo=timezone.utc)
        result = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            files_likely=["quadraui/src/macos/backend.rs"],
            machines=machines,
            capability_rules=[SmokeRule(files=["quadraui/src/macos/"], requires=["macos"])],
            now=inside_window,
        )
        assert result is not None
        assert result.machine_name == "dell64"
        assert result.unmet_capabilities == ("macos",)

        # Control: OUTSIDE the window, macmini is a normal candidate again
        # and wins on coverage.
        outside_window = datetime(2026, 8, 23, 12, 0, tzinfo=timezone.utc)
        result2 = route_work_by_capability(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            files_likely=["quadraui/src/macos/backend.rs"],
            machines=machines,
            capability_rules=[SmokeRule(files=["quadraui/src/macos/"], requires=["macos"])],
            now=outside_window,
        )
        assert result2 is not None
        assert result2.machine_name == "macmini"
        assert result2.unmet_capabilities == ()


class TestDispatchCapabilityRouting:
    """#3241 end-to-end: `dispatch()` itself reroutes a `type="work"`
    dispatch by `smoke_tests.capability_rules` and annotates the briefing.
    """

    def _config(self, machines: list[Machine], rules: list[SmokeRule]) -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")],
            machines=machines,
            smoke_tests=SmokeTestsConfig(capability_rules=rules),
        )

    @patch("coord.dispatch.httpx.post")
    def test_reroutes_to_capable_machine_and_updates_proposal(
        self, mock_post: MagicMock,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = self._config(
            machines=[
                Machine(
                    name="dell64", host="dell64.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=["gtk", "windows"],
                ),
                Machine(
                    name="macmini", host="macmini.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=["macos"],
                ),
            ],
            rules=[SmokeRule(files=["quadraui/src/macos/"], requires=["macos"])],
        )
        p = Proposal(
            id=1, machine_name="dell64", repo_name="quadraui",
            issue_number=913, issue_title="Fix macOS backend",
            rationale="best fit", files_likely=["quadraui/src/macos/backend.rs"],
            briefing="Fix the macOS backend", type="work",
        )

        dispatch(p, cfg)

        # Posted to the CAPABLE machine, not the originally proposed one.
        assert "macmini.tailnet" in mock_post.call_args.args[0]
        # #3241: the proposal itself is updated so post_briefing() (called
        # right after dispatch() with this SAME object by every caller)
        # announces the machine the work actually landed on.
        assert p.machine_name == "macmini"
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "Capabilities you cannot verify locally" not in briefing

    @patch("coord.dispatch.httpx.post")
    def test_no_rule_match_leaves_machine_untouched(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """Regression: the default fixtures (no `smoke_tests.capability_rules`
        configured) must dispatch exactly as before #3241."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)
        assert "laptop.tailnet" in mock_post.call_args.args[0]
        assert proposal.machine_name == "laptop"
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "Capabilities you cannot verify locally" not in briefing

    @patch("coord.dispatch.httpx.post")
    def test_multi_capability_diff_briefing_names_unverifiable_stage(
        self, mock_post: MagicMock,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = self._config(
            machines=[
                Machine(
                    name="dell64", host="dell64.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=["gtk", "windows"],
                ),
                Machine(
                    name="macmini", host="macmini.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=["macos"],
                ),
            ],
            rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        )
        p = Proposal(
            id=1, machine_name="dell64", repo_name="quadraui",
            issue_number=913, issue_title="gtk+macos change",
            rationale="best fit",
            files_likely=[
                "quadraui/src/gtk/popup.c",
                "quadraui/src/macos/backend.rs",
            ],
            briefing="Do the cross-platform fix", type="work",
        )

        dispatch(p, cfg)

        assert "dell64.tailnet" in mock_post.call_args.args[0]  # stayed (no reroute win)
        briefing = mock_post.call_args.kwargs["json"]["briefing"]
        assert "Capabilities you cannot verify locally" in briefing
        assert "macos" in briefing
        assert "Do NOT self-record" in briefing

    @patch("coord.dispatch.httpx.post")
    def test_non_work_type_is_never_rerouted(
        self, mock_post: MagicMock,
    ) -> None:
        """Only `type="work"` is subject to capability routing — a "plan"
        proposal (read-only, no test/smoke stage) is dispatched exactly
        where proposed even if its files_likely happens to match a rule."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = self._config(
            machines=[
                Machine(
                    name="dell64", host="dell64.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=[],
                ),
                Machine(
                    name="macmini", host="macmini.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=["macos"],
                ),
            ],
            rules=[SmokeRule(files=["quadraui/src/macos/"], requires=["macos"])],
        )
        p = Proposal(
            id=1, machine_name="dell64", repo_name="quadraui",
            issue_number=913, issue_title="Plan the macOS backend",
            rationale="best fit", files_likely=["quadraui/src/macos/backend.rs"],
            briefing="Plan it", type="plan",
        )

        dispatch(p, cfg)

        assert "dell64.tailnet" in mock_post.call_args.args[0]
        assert p.machine_name == "dell64"


# ── #3353: liveness-aware work-dispatch routing ─────────────────────────────
#
# #3349 and coord-tui#79 (2026-09-15) were each dispatched straight at a
# machine that had been offline for hours: `route_work_by_capability` above
# only reroutes on a `## Files` capability-rule match, and `dispatch()`
# POSTed to `proposal.machine_name` with no reachability signal at all — the
# same busy-vs-alive confusion #3353 already fixed for conflict-fix machine
# selection (`coord.conflict_fix.select_conflict_fix_machine`), left open
# for the router that actually produced those two incidents.
#
# Every test below fails against unfixed `main`: `route_work_by_liveness`
# doesn't exist there, and `dispatch()` has no `status_fetcher` parameter.


def _status_fetcher(reachable: set[str]):
    """Fake `status_fetcher`: online for every machine in *reachable*,
    unreachable (network timeout) for everyone else. Same fake shape as
    tests/test_conflict_fix.py's identical helper — both probe through
    `coord.network.probe_reachable`."""

    def _fetch(machine, timeout=None):  # noqa: ARG001 — matches fetch_status's shape
        if machine.name in reachable:
            return StatusResult(data={"assignments": []})
        return StatusResult(error="timeout")

    return _fetch


class TestRouteWorkByLiveness:
    def test_no_status_fetcher_returns_none(self) -> None:
        """Opt-in only (#2096, same contract as `coord.conflict_fix.
        select_conflict_fix_machine`'s `status_fetcher`): no probe at all
        when a caller hasn't wired a fetcher in, so every existing
        `dispatch()` call site is unaffected byte-for-byte."""
        machines = [
            Machine(name="dell64", host="dell64.tailnet", repos=["quadraui"]),
        ]
        result = route_work_by_liveness(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            machines=machines,
        )
        assert result is None

    def test_reachable_proposed_machine_returns_none(self) -> None:
        """Nothing to reroute — the caller's job is to leave
        `proposal.machine_name` untouched."""
        machines = [
            Machine(name="dell64", host="dell64.tailnet", repos=["quadraui"]),
        ]
        result = route_work_by_liveness(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            machines=machines,
            status_fetcher=_status_fetcher({"dell64"}),
        )
        assert result is None

    def test_unreachable_proposed_machine_reroutes_to_live_fallback(self) -> None:
        """The exact #3349/coord-tui#79 shape: dell64 has been down for
        hours, macmini is up and covers the same repo. Selection must not
        stay pinned on the dead machine."""
        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]
        result = route_work_by_liveness(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            machines=machines,
            status_fetcher=_status_fetcher({"macmini"}),
        )
        assert result is not None
        assert result.machine_name == "macmini"
        assert result.rerouted is True
        assert ("dell64", "timeout") in result.tried

    def test_all_candidates_unreachable_signals_none_machine_name(self) -> None:
        """The caller must treat this as a hard refusal, not "proceed with
        the original pick" — falling through would burn a POST timeout
        against a box already confirmed dead (#3353 item 3)."""
        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]
        result = route_work_by_liveness(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            machines=machines,
            status_fetcher=_status_fetcher(set()),
        )
        assert result is not None
        assert result.machine_name is None
        assert result.rerouted is False
        assert {name for name, _ in result.tried} == {"dell64", "macmini"}

    def test_unknown_proposed_machine_returns_none(self) -> None:
        """`dispatch()`'s own "Unknown machine" check is the right place
        for this refusal, not a second one here."""
        machines = [
            Machine(name="dell64", host="dell64.tailnet", repos=["quadraui"]),
        ]
        result = route_work_by_liveness(
            proposed_machine_name="ghost",
            repo_name="quadraui",
            machines=machines,
            status_fetcher=_status_fetcher(set()),
        )
        assert result is None

    def test_incapable_and_paused_machines_are_never_probed_as_fallbacks(self) -> None:
        """Same candidate filter as `route_work_by_capability` (#3241
        review): a machine that doesn't declare this repo, has no
        `repo_path` configured for it, or is `coord pause`d must never be
        probed at all, let alone picked."""
        from coord.machine_pause import local_pause

        local_pause("macmini")
        machines = [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(name="other-repo-only", host="oro.tailnet", repos=["other"]),
            Machine(
                name="no-repo-path", host="nrp.tailnet", repos=["quadraui"],
            ),
        ]
        result = route_work_by_liveness(
            proposed_machine_name="dell64",
            repo_name="quadraui",
            machines=machines,
            status_fetcher=_status_fetcher(set()),  # nobody answers
        )
        assert result is not None
        assert result.machine_name is None
        # Only dell64 (the proposed machine) was ever probed — the other
        # three were filtered out of the fallback candidate list before a
        # single probe ran against them.
        assert {name for name, _ in result.tried} == {"dell64"}

    # ── #3353 review (round 3): capability-aware fallbacks ──────────────
    #
    # This gate runs AFTER the #3241 capability gate, so the machine it is
    # handed is already the capability-CHOSEN one whenever a rule matched.
    # A capability-blind fallback search silently undid that: a GTK diff
    # routed to the one GTK box would land on a box with no GTK at all and
    # the POST would look perfectly successful — strictly worse than
    # pre-#3353 behaviour, which at least failed loudly on a timeout.
    #
    # These fail against the round-2 commit, where `route_work_by_liveness`
    # has no `files_likely`/`capability_rules` parameters at all.

    def _capability_machines(self) -> list[Machine]:
        return [
            Machine(
                name="gtkbox", host="gtkbox.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk"],
            ),
            Machine(
                name="headless", host="headless.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]

    def test_refuses_rather_than_dropping_a_required_capability(self) -> None:
        """The blocking regression: the only GTK machine is down, and the
        only reachable machine cannot build the diff's own suite. A reroute
        there is the UNCONFIRMED-verdict hole (#2217/#2464) reopened, so
        this must refuse (`machine_name is None`) instead."""
        result = route_work_by_liveness(
            proposed_machine_name="gtkbox",
            repo_name="quadraui",
            machines=self._capability_machines(),
            files_likely=["quadraui/src/gtk/window.rs"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ],
            status_fetcher=_status_fetcher({"headless"}),
        )
        assert result is not None
        assert result.machine_name is None
        assert result.rerouted is False
        # And it says WHY headless was ruled out, rather than leaving the
        # operator to guess it was another dead box.
        reasons = dict(result.tried)
        assert "capability shortfall" in reasons["headless"]
        assert "gtk" in reasons["headless"]

    def test_capability_blind_fallback_is_never_even_probed(self) -> None:
        """A machine ruled out on coverage costs no network probe — the
        same "filter before probing" property the paused/incapable test
        above asserts."""
        probed: list[str] = []

        def _fetch(machine, timeout=None):  # noqa: ARG001
            probed.append(machine.name)
            return StatusResult(error="timeout")

        result = route_work_by_liveness(
            proposed_machine_name="gtkbox",
            repo_name="quadraui",
            machines=self._capability_machines(),
            files_likely=["quadraui/src/gtk/window.rs"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ],
            status_fetcher=_fetch,
        )
        assert result is not None
        assert result.machine_name is None
        assert probed == ["gtkbox"]

    def test_reroutes_to_another_equally_capable_machine(self) -> None:
        """Capability awareness must not become a blanket refusal: a
        SECOND GTK machine that is up still takes the work."""
        machines = [
            *self._capability_machines(),
            Machine(
                name="gtkbox2", host="gtkbox2.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk"],
            ),
        ]
        result = route_work_by_liveness(
            proposed_machine_name="gtkbox",
            repo_name="quadraui",
            machines=machines,
            files_likely=["quadraui/src/gtk/window.rs"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ],
            status_fetcher=_status_fetcher({"headless", "gtkbox2"}),
        )
        assert result is not None
        assert result.machine_name == "gtkbox2"
        assert result.rerouted is True

    def test_unmatched_diff_still_reroutes_to_any_live_machine(self) -> None:
        """`capability_rules` present but nothing in `files_likely`
        matches: the requirement set is empty, so every repo-capable
        machine stays eligible exactly as before (no accidental
        tightening of the common case)."""
        result = route_work_by_liveness(
            proposed_machine_name="gtkbox",
            repo_name="quadraui",
            machines=self._capability_machines(),
            files_likely=["README.md"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ],
            status_fetcher=_status_fetcher({"headless"}),
        )
        assert result is not None
        assert result.machine_name == "headless"

    def test_never_refuses_when_no_machine_fully_covers_the_diff(self) -> None:
        """`CapabilityRouting`'s never-zero-machines property (#3177/#1678)
        is preserved: the floor is "cover at least as much as the proposed
        machine did", NOT an AND over every requirement. A gtk+macos diff
        that no single machine fully covers still reroutes to the other
        one-capability machine rather than stranding the work."""
        machines = [
            Machine(
                name="gtkbox", host="gtkbox.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk"],
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["macos"],
            ),
        ]
        result = route_work_by_liveness(
            proposed_machine_name="gtkbox",
            repo_name="quadraui",
            machines=machines,
            files_likely=["quadraui/src/gtk/window.rs", "quadraui/src/macos/x.rs"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
            status_fetcher=_status_fetcher({"macmini"}),
        )
        assert result is not None
        assert result.machine_name == "macmini"


# ── #4130: sole-capability Test-host reservation ────────────────────────────


def _sole_cap_machines() -> list[Machine]:
    return [
        Machine(
            name="macmini", host="macmini.tailnet", repos=["quadraui"],
            repo_paths={"quadraui": "/home/user/src/quadraui"},
            capabilities=["macos"],
        ),
        Machine(
            name="dell64", host="dell64.tailnet", repos=["quadraui"],
            repo_paths={"quadraui": "/home/user/src/quadraui"},
            capabilities=["linux"],
        ),
    ]


def _test_leg(machine_name: str, *, status: str = "running") -> Assignment:
    return Assignment(
        machine_name=machine_name, repo_name="quadraui", issue_number=2875,
        issue_title="macOS test leg", type="smoke", status=status,
    )


class TestSoleTestCapabilities:
    def test_capability_no_other_machine_declares_is_sole(self) -> None:
        from coord.dispatch import sole_test_capabilities

        machines = _sole_cap_machines()
        assert sole_test_capabilities(machines[0], machines) == {"macos"}

    def test_capability_shared_by_another_machine_is_not_sole(self) -> None:
        from coord.dispatch import sole_test_capabilities

        machines = _sole_cap_machines() + [
            Machine(
                name="macmini2", host="macmini2.tailnet", repos=["quadraui"],
                capabilities=["macos"],
            ),
        ]
        assert sole_test_capabilities(machines[0], machines) == frozenset()

    def test_no_capabilities_at_all_is_empty(self) -> None:
        from coord.dispatch import sole_test_capabilities

        machines = [
            Machine(name="plain", host="plain.tailnet", repos=["quadraui"]),
        ]
        assert sole_test_capabilities(machines[0], machines) == frozenset()


class TestMachineReservedForTest:
    def test_sole_capability_host_with_running_test_leg_is_reserved(self) -> None:
        from coord.dispatch import machine_reserved_for_test

        machines = _sole_cap_machines()
        board = Board(active=[_test_leg("macmini")])
        assert machine_reserved_for_test(machines[0], machines, board) is True

    def test_sole_capability_host_with_pending_test_leg_is_reserved(self) -> None:
        from coord.dispatch import machine_reserved_for_test

        machines = _sole_cap_machines()
        board = Board(active=[_test_leg("macmini", status="pending")])
        assert machine_reserved_for_test(machines[0], machines, board) is True

    def test_sole_capability_host_with_no_test_leg_is_not_reserved(self) -> None:
        from coord.dispatch import machine_reserved_for_test

        machines = _sole_cap_machines()
        board = Board(active=[])
        assert machine_reserved_for_test(machines[0], machines, board) is False

    def test_non_sole_capability_host_is_never_reserved(self) -> None:
        """`dell64` declares no capability at all here — a Test leg
        running there (even `type="smoke"`, `pending`/`running`) reserves
        nothing, since `sole_test_capabilities` is vacuously empty."""
        from coord.dispatch import machine_reserved_for_test

        machines = [
            _sole_cap_machines()[0],
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]
        board = Board(active=[_test_leg("dell64")])
        assert machine_reserved_for_test(machines[1], machines, board) is False

    def test_a_done_test_leg_no_longer_reserves(self) -> None:
        from coord.dispatch import machine_reserved_for_test

        machines = _sole_cap_machines()
        board = Board(active=[_test_leg("macmini", status="done")])
        assert machine_reserved_for_test(machines[0], machines, board) is False

    def test_a_work_leg_on_the_sole_capability_host_does_not_reserve_it(self) -> None:
        """Only a `type="smoke"` leg reserves — a Work leg already running
        there is not itself "the Test leg only this host can run"."""
        from coord.dispatch import machine_reserved_for_test

        machines = _sole_cap_machines()
        work = Assignment(
            machine_name="macmini", repo_name="quadraui", issue_number=1,
            issue_title="some work", type="work", status="running",
        )
        board = Board(active=[work])
        assert machine_reserved_for_test(machines[0], machines, board) is False


class TestRouteWorkByTestReservation:
    def test_no_board_returns_none(self) -> None:
        from coord.dispatch import route_work_by_test_reservation

        machines = _sole_cap_machines()
        result = route_work_by_test_reservation(
            proposed_machine_name="macmini", repo_name="quadraui",
            machines=machines, board=None,
        )
        assert result is None

    def test_unreserved_proposed_machine_returns_none(self) -> None:
        from coord.dispatch import route_work_by_test_reservation

        machines = _sole_cap_machines()
        board = Board(active=[])
        result = route_work_by_test_reservation(
            proposed_machine_name="macmini", repo_name="quadraui",
            machines=machines, board=board,
        )
        assert result is None

    def test_reserved_proposed_machine_reroutes_to_an_unreserved_fallback(self) -> None:
        from coord.dispatch import route_work_by_test_reservation

        machines = _sole_cap_machines()
        board = Board(active=[_test_leg("macmini")])
        result = route_work_by_test_reservation(
            proposed_machine_name="macmini", repo_name="quadraui",
            machines=machines, board=board,
        )
        assert result is not None
        assert result.machine_name == "dell64"
        assert result.rerouted is True
        assert any("reserved" in why for _, why in result.tried)

    def test_every_candidate_reserved_signals_none_machine_name(self) -> None:
        from coord.dispatch import route_work_by_test_reservation

        machines = _sole_cap_machines() + [
            Machine(
                name="dell64b", host="dell64b.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["windows"],
            ),
        ]
        board = Board(active=[
            _test_leg("macmini"),
            _test_leg("dell64"),
            Assignment(
                machine_name="dell64b", repo_name="quadraui", issue_number=99,
                issue_title="windows test leg", type="smoke", status="running",
            ),
        ])
        result = route_work_by_test_reservation(
            proposed_machine_name="macmini", repo_name="quadraui",
            machines=machines, board=board,
        )
        assert result is not None
        assert result.machine_name is None
        assert result.rerouted is False

    # ── #4130 review (blocking): capability-aware fallbacks ─────────────
    #
    # This gate runs AFTER `route_work_by_capability`, so the machine it is
    # handed is already the capability-CHOSEN one whenever a rule matched.
    # A capability-blind fallback search here silently undoes that: on the
    # fleet this issue is named for (macmini the sole `macos` holder,
    # dell64 `linux`-only), a `macos`-requiring diff capability-routed to
    # macmini must not reroute to dell64 just because macmini is reserved
    # for its own Test leg — that is the UNCONFIRMED-verdict hole
    # (#2217/#2464) reopened by the very gate meant to make dispatch safer.

    def test_refuses_rather_than_dropping_a_required_capability(self) -> None:
        from coord.dispatch import route_work_by_test_reservation

        machines = _sole_cap_machines()
        board = Board(active=[_test_leg("macmini")])
        result = route_work_by_test_reservation(
            proposed_machine_name="macmini", repo_name="quadraui",
            machines=machines, board=board,
            files_likely=["quadraui/src/macos/window.rs"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        )
        assert result is not None
        assert result.machine_name is None
        assert result.rerouted is False
        reasons = dict(result.tried)
        assert "capability shortfall" in reasons["dell64"]
        assert "macos" in reasons["dell64"]

    def test_capability_covering_fallback_still_reroutes(self) -> None:
        """A fallback that covers the same required capability is still a
        valid reroute target — the floor rejects coverage REGRESSIONS, not
        every reroute. `macmini`/`dell64` each keep their own SOLE
        capability (`macos`/`linux`) but both declare `gtk`, so a diff
        requiring only `gtk` meets the same coverage floor on either."""
        from coord.dispatch import route_work_by_test_reservation

        machines = [
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["macos", "gtk"],
            ),
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["linux", "gtk"],
            ),
        ]
        board = Board(active=[_test_leg("macmini")])
        result = route_work_by_test_reservation(
            proposed_machine_name="macmini", repo_name="quadraui",
            machines=machines, board=board,
            files_likely=["quadraui/src/gtk/window.rs"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ],
        )
        assert result is not None
        assert result.machine_name == "dell64"
        assert result.rerouted is True


class TestDispatchTestReservationRouting:
    """#4130 end-to-end: `dispatch()` itself reroutes a `type="work"`
    dispatch away from a reserved sole-capability Test host when *board*
    is wired in, and refuses outright when every candidate is reserved."""

    def _cfg(self) -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", depends_on=[])],
            machines=_sole_cap_machines(),
        )

    @patch("coord.dispatch.httpx.post")
    def test_reroutes_around_a_reserved_host(self, mock_post) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "assigned"}
        mock_post.return_value = mock_resp

        cfg = self._cfg()
        board = Board(
            repos=cfg.repos, machines=cfg.machines, active=[_test_leg("macmini")],
        )
        p = Proposal(
            id=1, machine_name="macmini", repo_name="quadraui", issue_number=42,
            issue_title="Fix a bug", rationale="", type="work",
        )
        dispatch(p, cfg, board=board)
        assert p.machine_name == "dell64"
        mock_post.assert_called_once()
        assert "dell64.tailnet" in mock_post.call_args.args[0]

    @patch("coord.dispatch.httpx.post")
    def test_refuses_when_every_machine_is_reserved(self, mock_post) -> None:
        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", depends_on=[])],
            machines=[_sole_cap_machines()[0]],
        )
        board = Board(
            repos=cfg.repos, machines=cfg.machines, active=[_test_leg("macmini")],
        )
        p = Proposal(
            id=1, machine_name="macmini", repo_name="quadraui", issue_number=42,
            issue_title="Fix a bug", rationale="", type="work",
        )
        with pytest.raises(ValueError, match="reserved for a sole-capability Test leg"):
            dispatch(p, cfg, board=board)
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_opt_out_config_flag_disables_the_gate(self, mock_post) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "assigned"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", depends_on=[])],
            machines=[_sole_cap_machines()[0]],
            smoke_tests=SmokeTestsConfig(reserve_sole_capability_hosts=False),
        )
        board = Board(
            repos=cfg.repos, machines=cfg.machines, active=[_test_leg("macmini")],
        )
        p = Proposal(
            id=1, machine_name="macmini", repo_name="quadraui", issue_number=42,
            issue_title="Fix a bug", rationale="", type="work",
        )
        dispatch(p, cfg, board=board)
        assert p.machine_name == "macmini"
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_no_board_performs_no_check_at_all(self, mock_post) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "assigned"}
        mock_post.return_value = mock_resp

        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", depends_on=[])],
            machines=[_sole_cap_machines()[0]],
        )
        p = Proposal(
            id=1, machine_name="macmini", repo_name="quadraui", issue_number=42,
            issue_title="Fix a bug", rationale="", type="work",
        )
        dispatch(p, cfg)
        assert p.machine_name == "macmini"
        mock_post.assert_called_once()

    @patch("coord.dispatch.httpx.post")
    def test_refuses_rather_than_dropping_a_required_capability(self, mock_post) -> None:
        """#4130 review (blocking), end to end: `route_work_by_capability`
        already chose `macmini` for this `macos`-requiring diff — the
        reservation gate must not then silently hand the work to `dell64`
        (`linux`-only), which can never run this diff's own suite."""
        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", depends_on=[])],
            machines=_sole_cap_machines(),
            smoke_tests=SmokeTestsConfig(
                capability_rules=[
                    SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
                ],
            ),
        )
        board = Board(
            repos=cfg.repos, machines=cfg.machines, active=[_test_leg("macmini")],
        )
        p = Proposal(
            id=1, machine_name="macmini", repo_name="quadraui", issue_number=42,
            issue_title="Fix a bug", rationale="", type="work",
            files_likely=["quadraui/src/macos/window.rs"],
        )
        with pytest.raises(ValueError, match="reserved for a sole-capability Test leg"):
            dispatch(p, cfg, board=board)
        mock_post.assert_not_called()


class TestIsTestReservationRefusalReason:
    """#4353: `coord.drive_queue` tells this ONE `dispatch()` refusal apart
    from every other dispatch-layer failure by this marker, so the queue
    can park it without spending an attempt (the reservation clears on its
    own) instead of charging it like a real dispatch failure."""

    def test_recognises_the_real_refusal_message(self) -> None:
        from coord.dispatch import is_test_reservation_refusal_reason

        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", depends_on=[])],
            machines=[_sole_cap_machines()[0]],
        )
        board = Board(
            repos=cfg.repos, machines=cfg.machines, active=[_test_leg("macmini")],
        )
        p = Proposal(
            id=1, machine_name="macmini", repo_name="quadraui", issue_number=42,
            issue_title="Fix a bug", rationale="", type="work",
        )
        with pytest.raises(ValueError) as excinfo:
            dispatch(p, cfg, board=board)
        assert is_test_reservation_refusal_reason(str(excinfo.value))

    def test_does_not_match_an_unrelated_dispatch_failure(self) -> None:
        from coord.dispatch import is_test_reservation_refusal_reason

        assert not is_test_reservation_refusal_reason(
            "no machine can take this 'quadraui' dispatch right now — every "
            "capable machine is unreachable (#3353)"
        )

    def test_none_and_empty_text_do_not_match(self) -> None:
        from coord.dispatch import is_test_reservation_refusal_reason

        assert not is_test_reservation_refusal_reason(None)
        assert not is_test_reservation_refusal_reason("")


class TestDispatchLivenessRouting:
    """#3353 end-to-end: `dispatch()` itself reroutes a `type="work"`
    dispatch around an unreachable proposed machine when a caller opts in
    via `status_fetcher`, and refuses outright — rather than burning a POST
    timeout against a confirmed-dead box — when nothing is reachable.
    """

    def _config(self, machines: list[Machine]) -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")],
            machines=machines,
        )

    @patch("coord.dispatch.httpx.post")
    def test_reroutes_to_live_machine_and_updates_proposal(
        self, mock_post: MagicMock,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = self._config([
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ])
        p = Proposal(
            id=1, machine_name="dell64", repo_name="quadraui",
            issue_number=3349, issue_title="Fix the thing",
            rationale="best fit", briefing="Fix it", type="work",
        )

        dispatch(p, cfg, status_fetcher=_status_fetcher({"macmini"}))

        assert "macmini.tailnet" in mock_post.call_args.args[0]
        # Mutated in place, same contract as the #3241 capability reroute —
        # `post_briefing()` (called right after by every caller with this
        # SAME object) must announce where the work actually landed.
        assert p.machine_name == "macmini"

    @patch("coord.dispatch.httpx.post")
    def test_all_candidates_unreachable_raises_instead_of_posting(
        self, mock_post: MagicMock,
    ) -> None:
        cfg = self._config([
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ])
        p = Proposal(
            id=1, machine_name="dell64", repo_name="quadraui",
            issue_number=3349, issue_title="Fix the thing",
            rationale="best fit", briefing="Fix it", type="work",
        )

        with pytest.raises(ValueError, match="unreachable"):
            dispatch(p, cfg, status_fetcher=_status_fetcher(set()))
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_no_status_fetcher_never_probes_and_dispatches_unchanged(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        """Regression: the default (no opt-in) fixtures dispatch exactly
        as before #3353 — no probe happens at all, even against a machine
        a fetcher would call unreachable."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)  # status_fetcher defaults to None
        assert "laptop.tailnet" in mock_post.call_args.args[0]
        assert proposal.machine_name == "laptop"

    @patch("coord.dispatch.httpx.post")
    def test_non_work_type_is_never_liveness_routed(
        self, mock_post: MagicMock,
    ) -> None:
        """Only `type="work"` goes through liveness routing — a "plan"
        proposal is dispatched exactly where proposed even against an
        unreachable-everywhere fetcher; `dispatch()`'s own POST timeout is
        that path's existing failure mode, unchanged by #3353."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = self._config([
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ])
        p = Proposal(
            id=1, machine_name="dell64", repo_name="quadraui",
            issue_number=3349, issue_title="Plan the thing",
            rationale="best fit", briefing="Plan it", type="plan",
        )

        dispatch(p, cfg, status_fetcher=_status_fetcher(set()))

        assert "dell64.tailnet" in mock_post.call_args.args[0]
        assert p.machine_name == "dell64"

    @patch("coord.dispatch.httpx.post")
    def test_capability_routed_dead_machine_refuses_instead_of_downgrading(
        self, mock_post: MagicMock,
    ) -> None:
        """#3353 review (round 3), end to end through `dispatch()`: the
        #3241 capability gate moves a GTK diff onto the one GTK box; that
        box is also down. The liveness gate must NOT then hand the work to
        the reachable-but-GTK-less machine and POST as if all were well —
        that is a silent UNCONFIRMED-verdict dispatch (#2217/#2464), worse
        than the loud pre-#3353 timeout. Fails against the round-2 commit,
        which POSTs happily to `headless.tailnet`."""
        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")],
            machines=[
                Machine(
                    name="headless", host="headless.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                ),
                Machine(
                    name="gtkbox", host="gtkbox.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=["gtk"],
                ),
            ],
            smoke_tests=SmokeTestsConfig(capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ]),
        )
        p = Proposal(
            id=1, machine_name="headless", repo_name="quadraui",
            issue_number=3349, issue_title="Fix the GTK thing",
            rationale="best fit", files_likely=["quadraui/src/gtk/window.rs"],
            briefing="Fix it", type="work",
        )

        with pytest.raises(ValueError, match="capability"):
            # headless is reachable, but the capability gate ahead of the
            # liveness gate has already moved this proposal onto gtkbox.
            dispatch(p, cfg, status_fetcher=_status_fetcher({"headless"}))
        mock_post.assert_not_called()


# ── #4004: re-route a work dispatch around a machine whose live credential/
# health probe refuses it, onto any other capable, routable machine, before
# giving up — the credential-probe sibling of `route_work_by_liveness`'s
# reachability reroute just above. Before this, quadraui#2361 (2026-11-14)
# burned a `DispatchRefused`/EXIT_DISPATCH_REFUSED on precision's
# intermittently-slow `/health` even though a second capable machine was
# idle and routable the whole time. ─────────────────────────────────────────


def _credential_fetcher(healthy: set[str]):
    """Fake `credential_fetcher`: passes for every machine in *healthy*,
    refuses (probe reads broken/dead) for everyone else."""

    def _fetch(machine):
        return machine.name in healthy

    return _fetch


class TestRouteWorkByCredential:
    def test_no_credential_fetcher_returns_none(self) -> None:
        machines = [
            Machine(name="precision", host="precision.tailnet", repos=["quadraui"]),
        ]
        result = route_work_by_credential(
            proposed_machine_name="precision",
            repo_name="quadraui",
            machines=machines,
        )
        assert result is None

    def test_healthy_proposed_machine_returns_none(self) -> None:
        machines = [
            Machine(name="precision", host="precision.tailnet", repos=["quadraui"]),
        ]
        result = route_work_by_credential(
            proposed_machine_name="precision",
            repo_name="quadraui",
            machines=machines,
            credential_fetcher=_credential_fetcher({"precision"}),
        )
        assert result is None

    def test_refused_proposed_machine_reroutes_to_a_healthy_fallback(self) -> None:
        """The quadraui#2361 shape: precision's probe reads broken, a
        second capable machine (macmini) passes — selection must move
        there rather than staying pinned on the refused machine."""
        machines = [
            Machine(
                name="precision", host="precision.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]
        result = route_work_by_credential(
            proposed_machine_name="precision",
            repo_name="quadraui",
            machines=machines,
            credential_fetcher=_credential_fetcher({"macmini"}),
        )
        assert result is not None
        assert result.machine_name == "macmini"
        assert result.rerouted is True
        assert ("precision", "failed live credential/health probe") in result.tried

    def test_all_candidates_refused_signals_none_machine_name(self) -> None:
        machines = [
            Machine(
                name="precision", host="precision.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]
        result = route_work_by_credential(
            proposed_machine_name="precision",
            repo_name="quadraui",
            machines=machines,
            credential_fetcher=_credential_fetcher(set()),
        )
        assert result is not None
        assert result.machine_name is None
        assert result.rerouted is False
        assert {name for name, _ in result.tried} == {"precision", "macmini"}

    def test_unknown_proposed_machine_returns_none(self) -> None:
        machines = [
            Machine(name="precision", host="precision.tailnet", repos=["quadraui"]),
        ]
        result = route_work_by_credential(
            proposed_machine_name="ghost",
            repo_name="quadraui",
            machines=machines,
            credential_fetcher=_credential_fetcher(set()),
        )
        assert result is None

    def test_incapable_and_paused_machines_are_never_probed_as_fallbacks(self) -> None:
        from coord.machine_pause import local_pause

        local_pause("macmini")
        machines = [
            Machine(
                name="precision", host="precision.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(name="other-repo-only", host="oro.tailnet", repos=["other"]),
        ]
        result = route_work_by_credential(
            proposed_machine_name="precision",
            repo_name="quadraui",
            machines=machines,
            credential_fetcher=_credential_fetcher(set()),
        )
        assert result is not None
        assert result.machine_name is None
        assert {name for name, _ in result.tried} == {"precision"}

    # ── #4004 review round 1: capability-aware fallbacks ─────────────────
    #
    # `dispatch()` now runs this reroute BEFORE the provider-availability
    # and preflight-size gates, so the machine it hands back must not drop
    # `## Files` capability coverage the #3241 capability gate already
    # secured — the same regression `route_work_by_liveness`'s own floor
    # guards against.

    def _capability_machines(self) -> list[Machine]:
        return [
            Machine(
                name="gtkbox", host="gtkbox.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk"],
            ),
            Machine(
                name="headless", host="headless.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]

    def test_refuses_rather_than_dropping_a_required_capability(self) -> None:
        """The only GTK machine fails its credential probe, and the only
        other candidate cannot build the diff's own suite — rerouting there
        would reopen the UNCONFIRMED-verdict hole (#2217/#2464), so this
        must refuse (`machine_name is None`) instead."""
        result = route_work_by_credential(
            proposed_machine_name="gtkbox",
            repo_name="quadraui",
            machines=self._capability_machines(),
            files_likely=["quadraui/src/gtk/window.rs"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ],
            credential_fetcher=_credential_fetcher({"headless"}),
        )
        assert result is not None
        assert result.machine_name is None
        assert result.rerouted is False
        reasons = dict(result.tried)
        assert "capability shortfall" in reasons["headless"]
        assert "gtk" in reasons["headless"]

    def test_reroutes_when_fallback_covers_the_same_capability(self) -> None:
        """A fallback that covers the SAME capabilities as the proposed
        machine is still eligible — the floor is "at least as much
        coverage", not "identical machine"."""
        machines = self._capability_machines() + [
            Machine(
                name="gtkbox2", host="gtkbox2.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk"],
            ),
        ]
        result = route_work_by_credential(
            proposed_machine_name="gtkbox",
            repo_name="quadraui",
            machines=machines,
            files_likely=["quadraui/src/gtk/window.rs"],
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ],
            credential_fetcher=_credential_fetcher({"gtkbox2"}),
        )
        assert result is not None
        assert result.machine_name == "gtkbox2"
        assert result.rerouted is True


class TestDispatchCredentialRouting:
    """#4004 end to end: `dispatch()` itself reroutes a `type="work"`
    dispatch around a machine refused by the live credential/health probe,
    landing on a different capable, healthy machine in the SAME call —
    `coord drive` never sees `EXIT_DISPATCH_REFUSED` at all when a fallback
    exists."""

    def _config(self, machines: list[Machine]) -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")],
            machines=machines,
        )

    @patch("coord.dispatch.httpx.post")
    def test_reroutes_to_healthy_machine_and_updates_proposal(
        self, mock_post: MagicMock,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = self._config([
            Machine(
                name="precision", host="precision.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ])
        p = Proposal(
            id=1, machine_name="precision", repo_name="quadraui",
            issue_number=2361, issue_title="Fix the thing",
            rationale="best fit", briefing="Fix it", type="work",
        )

        dispatch(p, cfg, credential_fetcher=_credential_fetcher({"macmini"}))

        assert "macmini.tailnet" in mock_post.call_args.args[0]
        assert p.machine_name == "macmini"

    @patch("coord.dispatch.httpx.post")
    def test_all_candidates_refused_still_refuses_with_the_real_reason(
        self, mock_post: MagicMock,
    ) -> None:
        """No fallback exists — falls through to the ordinary
        `check_dispatch_liveness` gate, which refuses with the SAME
        predicate/message as before this issue (preserving #1844's
        existing `DispatchRefused` contract for `coord.drive_queue` to
        classify)."""
        cfg = self._config([
            Machine(
                name="precision", host="precision.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ])
        p = Proposal(
            id=1, machine_name="precision", repo_name="quadraui",
            issue_number=2361, issue_title="Fix the thing",
            rationale="best fit", briefing="Fix it", type="work",
        )

        with pytest.raises(DispatchRefused, match="not routable"):
            dispatch(p, cfg, credential_fetcher=_credential_fetcher(set()))
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_no_credential_fetcher_never_probes_and_dispatches_unchanged(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        dispatch(proposal, config)  # credential_fetcher defaults to None
        assert "laptop.tailnet" in mock_post.call_args.args[0]
        assert proposal.machine_name == "laptop"

    @patch("coord.dispatch.httpx.post")
    def test_rerouted_machine_still_gets_the_provider_capability_gate(
        self, mock_post: MagicMock,
    ) -> None:
        """#4004 review round 1 (blocking): the credential reroute must run
        BEFORE the #1711 provider-availability gate, not after it — a
        reroute onto a machine that never declared `provider:opencode`
        must still be caught here, not surface later as an ENOENT-shaped
        subprocess error on the agent after the assignment row and
        worktree already exist."""
        cfg = Config(
            repos=[Repo(name="api", github="acme/api", provider="opencode")],
            machines=[
                Machine(
                    name="precision", host="precision.tailnet", repos=["api"],
                    repo_paths={"api": "/home/user/src/api"},
                    capabilities=["provider:opencode"],
                ),
                Machine(
                    # Capable of the repo, routable, but never declared the
                    # provider capability — the exact gap #1711 exists to
                    # catch, now reachable only via the #4004 reroute.
                    name="macmini", host="macmini.tailnet", repos=["api"],
                    repo_paths={"api": "/home/user/src/api"},
                ),
            ],
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "opencode": ProviderDef(type="opencode"),
                },
            ),
        )
        p = Proposal(
            id=1, machine_name="precision", repo_name="api",
            issue_number=2361, issue_title="Fix the thing",
            rationale="best fit", briefing="Fix it", type="work",
        )

        with pytest.raises(ValueError, match="provider:opencode"):
            dispatch(p, cfg, credential_fetcher=_credential_fetcher({"macmini"}))
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_a_pass_then_fail_probe_still_reroutes_instead_of_refusing(
        self, mock_post: MagicMock,
    ) -> None:
        """#4004 review round 1 (non-blocking, fixed): a FLAPPING probe —
        healthy when `route_work_by_credential` checks the proposed
        machine, dead by the time the old second, independent probe ran —
        used to make the reroute search decline (nothing to reroute) and
        then have the later check refuse outright, skipping the fallback
        search even though a healthy candidate existed the whole time.
        The cached fetcher below answers 'unhealthy' for precision on
        every call, so the ONLY way this test passes is if `dispatch()`
        reuses one verdict per machine rather than probing precision twice
        with different answers."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"ok": True}
        mock_post.return_value = mock_resp

        cfg = self._config([
            Machine(
                name="precision", host="precision.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ])
        p = Proposal(
            id=1, machine_name="precision", repo_name="quadraui",
            issue_number=2361, issue_title="Fix the thing",
            rationale="best fit", briefing="Fix it", type="work",
        )
        calls: list[str] = []

        def _flapping(machine):
            calls.append(machine.name)
            if machine.name == "precision":
                return False
            return True

        dispatch(p, cfg, credential_fetcher=_flapping)

        assert p.machine_name == "macmini"
        assert "macmini.tailnet" in mock_post.call_args.args[0]
        # precision is probed exactly once for the whole dispatch call —
        # the caching wrapper, not a second live probe, answers the later
        # `machine_healthy` check (moot here since macmini won, but this
        # pins the "probed at most once per machine" contract directly).
        assert calls.count("precision") == 1


class TestDispatchLivenessTimeoutDetail:
    """#4004: a credential probe TIMEOUT must not produce the
    "re-authenticate" wording a confirmed-dead probe gets — see
    `coord.dispatch_liveness.check_dispatch_liveness`'s
    *machine_health_timed_out* parameter."""

    @patch("coord.dispatch.httpx.post")
    def test_timeout_detail_swaps_the_message_but_still_refuses(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        with pytest.raises(DispatchRefused) as exc_info:
            dispatch(
                proposal, config,
                credential_fetcher=lambda m: False,
                credential_timeout_fetcher=lambda m: True,
            )
        message = str(exc_info.value)
        assert "TIMED OUT" in message
        assert "re-authenticate" not in message
        mock_post.assert_not_called()

    @patch("coord.dispatch.httpx.post")
    def test_no_timeout_detail_keeps_the_re_authenticate_wording(
        self, mock_post: MagicMock, config: Config, proposal: Proposal,
    ) -> None:
        with pytest.raises(DispatchRefused) as exc_info:
            dispatch(
                proposal, config,
                credential_fetcher=lambda m: False,
                credential_timeout_fetcher=lambda m: False,
            )
        assert "re-authenticate" in str(exc_info.value)
        mock_post.assert_not_called()


class TestApplyLivenessReroute:
    """#3353 review (round 2): the batch-level helper both approve doors —
    `coord approve` and the `coord web` dashboard's `POST /api/approve` —
    now share. Two hand-rolled copies of "is this machine alive" is the
    #2096 violation that let the dashboard path fall a whole round behind.
    """

    def _machines(self) -> list[Machine]:
        return [
            Machine(
                name="dell64", host="dell64.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]

    def _proposal(self, pid: int = 1, ptype: str = "work") -> Proposal:
        return Proposal(
            id=pid, machine_name="dell64", repo_name="quadraui",
            issue_number=3349, issue_title="Fix the thing",
            rationale="best fit", briefing="Fix it", type=ptype,
        )

    def test_no_status_fetcher_is_a_total_no_op(self) -> None:
        """Opt-in only — a caller that hasn't wired a fetcher must see
        `machine_name` untouched and no probe at all."""
        p = self._proposal()
        moved = apply_liveness_reroute(
            [p], machines=self._machines(), status_fetcher=None,
        )
        assert moved == []
        assert p.machine_name == "dell64"

    def test_unreachable_proposal_is_moved_and_reported(self) -> None:
        p = self._proposal()
        moved = apply_liveness_reroute(
            [p], machines=self._machines(),
            status_fetcher=_status_fetcher({"macmini"}),
        )
        assert p.machine_name == "macmini"
        assert len(moved) == 1
        assert moved[0].proposal_id == 1
        assert moved[0].from_machine == "dell64"
        assert moved[0].to_machine == "macmini"

    def test_all_unreachable_leaves_the_proposal_untouched(self) -> None:
        """Deliberate: `dispatch()` raises the single descriptive "every
        candidate unreachable" refusal for this case, and both callers
        already report a failed dispatch per proposal. Mutating or
        skipping here would give two different messages for one condition.
        """
        p = self._proposal()
        moved = apply_liveness_reroute(
            [p], machines=self._machines(), status_fetcher=_status_fetcher(set()),
        )
        assert moved == []
        assert p.machine_name == "dell64"

    def test_non_work_proposals_are_never_touched(self) -> None:
        p = self._proposal(ptype="plan")
        moved = apply_liveness_reroute(
            [p], machines=self._machines(),
            status_fetcher=_status_fetcher({"macmini"}),
        )
        assert moved == []
        assert p.machine_name == "dell64"

    def test_mixed_batch_moves_only_what_needs_moving(self) -> None:
        dead = self._proposal(pid=1)
        live = self._proposal(pid=2)
        live.machine_name = "macmini"
        moved = apply_liveness_reroute(
            [dead, live], machines=self._machines(),
            status_fetcher=_status_fetcher({"macmini"}),
        )
        assert [m.proposal_id for m in moved] == [1]
        assert dead.machine_name == "macmini"
        assert live.machine_name == "macmini"

    def test_capability_rules_are_honoured_by_the_batch_helper(self) -> None:
        """#3353 review (round 3): both approve doors run their #3241
        capability reroute immediately before this helper, so a
        capability-blind batch reroute here would undo it. With the rules
        threaded through, a GTK proposal whose GTK machine is down is left
        untouched for `dispatch()` to refuse — never quietly moved onto the
        GTK-less box. Fails against the round-2 commit, which moves it."""
        machines = [
            Machine(
                name="gtkbox", host="gtkbox.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
                capabilities=["gtk"],
            ),
            Machine(
                name="headless", host="headless.tailnet", repos=["quadraui"],
                repo_paths={"quadraui": "/home/user/src/quadraui"},
            ),
        ]
        p = self._proposal()
        p.machine_name = "gtkbox"
        p.files_likely = ["quadraui/src/gtk/window.rs"]

        moved = apply_liveness_reroute(
            [p], machines=machines,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
            ],
            status_fetcher=_status_fetcher({"headless"}),
        )
        assert moved == []
        assert p.machine_name == "gtkbox"


class TestCachingStatusFetcher:
    """#3353 review (round 2): `coord approve` / `POST /api/approve` ask
    "is this machine up" twice per work proposal — once in the preview
    reroute, once inside `dispatch()`. That is a real second `GET /status`
    per dispatch, not a free no-op, and the two answers could disagree.
    """

    def test_repeat_probes_of_one_machine_hit_the_wire_once(self) -> None:
        calls: list[str] = []

        def _fetch(machine, timeout=None):  # noqa: ARG001
            calls.append(machine.name)
            return StatusResult(data={"assignments": []})

        cached = caching_status_fetcher(_fetch)
        m = Machine(name="dell64", host="dell64.tailnet", repos=["quadraui"])
        assert cached(m).ok
        assert cached(m).ok
        assert cached(m).ok
        assert calls == ["dell64"]

    def test_distinct_machines_are_each_probed(self) -> None:
        """Not a blanket "answer once for everything" cache — the cache key
        is the machine, or a dead box would inherit a live one's verdict."""
        calls: list[str] = []

        def _fetch(machine, timeout=None):  # noqa: ARG001
            calls.append(machine.name)
            return StatusResult(
                data={"assignments": []} if machine.name == "macmini" else None,
                error=None if machine.name == "macmini" else "timeout",
            )

        cached = caching_status_fetcher(_fetch)
        dell = Machine(name="dell64", host="dell64.tailnet", repos=["quadraui"])
        mac = Machine(name="macmini", host="macmini.tailnet", repos=["quadraui"])
        assert cached(dell).ok is False
        assert cached(mac).ok is True
        assert cached(dell).ok is False
        assert calls == ["dell64", "macmini"]

    def test_a_fresh_wrapper_does_not_inherit_a_previous_batch_verdict(self) -> None:
        """Scoped to one batch on purpose: liveness is the thing being
        measured, so a process-lifetime cache would make a long-running
        daemon act on a stale up/down reading."""
        state = {"up": False}

        def _fetch(machine, timeout=None):  # noqa: ARG001
            return (
                StatusResult(data={"assignments": []}) if state["up"]
                else StatusResult(error="timeout")
            )

        m = Machine(name="dell64", host="dell64.tailnet", repos=["quadraui"])
        assert caching_status_fetcher(_fetch)(m).ok is False
        state["up"] = True
        assert caching_status_fetcher(_fetch)(m).ok is True

    def test_reroute_and_dispatch_share_one_probe_per_machine(self) -> None:
        """The end-to-end point of the wrapper: a preview reroute followed
        by `dispatch()`'s own internal gate costs ONE probe per machine,
        not two."""
        calls: list[str] = []
        live = _status_fetcher({"macmini"})

        def _fetch(machine, timeout=None):
            calls.append(machine.name)
            return live(machine, timeout=timeout)

        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")],
            machines=[
                Machine(
                    name="dell64", host="dell64.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                ),
                Machine(
                    name="macmini", host="macmini.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                ),
            ],
        )
        p = Proposal(
            id=1, machine_name="dell64", repo_name="quadraui",
            issue_number=3349, issue_title="Fix the thing",
            rationale="best fit", briefing="Fix it", type="work",
        )
        cached = caching_status_fetcher(_fetch)

        apply_liveness_reroute([p], machines=cfg.machines, status_fetcher=cached)
        with patch("coord.dispatch.httpx.post") as mock_post:
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"ok": True}
            mock_post.return_value = mock_resp
            dispatch(p, cfg, status_fetcher=cached)

        assert "macmini.tailnet" in mock_post.call_args.args[0]
        # dell64 probed once (preview), macmini once (preview fallback).
        # `dispatch()`'s repeat of both is served from the cache.
        assert calls == ["dell64", "macmini"]
