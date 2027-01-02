"""#2323: `coord retry` (and `_reassign`, the function it shares with
`auto_reassign`) must resolve the provider a retry dispatches through the
same way a first dispatch does.

Root cause: `_reassign`'s own `guard_unattended_dispatch` call never passed
`issue_labels`, so a `harness:opencode`-labelled issue's retry silently
resolved to `claude` (the repo/global default) instead of consulting
`providers.labels` the way `coord/dispatch.py:548` does for a first
dispatch — an explicit, silent provider swap, compounded by a model
escalation that walked the claude tier ladder even though the failed run
never touched a claude model.

`coord drive` resumes a `failed` work row by shelling out `coord retry
<aid>` (`coord.drive.Driver.run_coord` -> `subprocess.run([..., "retry",
aid, ...])`) — the exact same CLI command exercised here, already pinned by
`tests/test_drive.py::
test_failed_work_retries_through_the_cli_then_stops_at_the_cap` (asserts
the produced `Action.command == ("retry", "w1")`). There is no
drive-specific retry implementation to separately test: fixing (and
covering) `coord retry` covers both entry points the issue calls out —
the manual command AND the unattended drive-queue resume.

Fix, verified below:

- `_resolve_retry_provider` threads `issue_labels` into
  `guard_unattended_dispatch` (gated to `failed.type == "work"`, exactly as
  a first dispatch gates it), and raises `RetryProviderMismatch` — refusing
  rather than substituting — when the resolution disagrees with the
  provider the failed run actually used (`Assignment.provider_name`).
- `_reassign` stamps the resolved provider onto the wire payload
  (`payload["provider"]`, mirroring `coord.dispatch`'s
  `_wire_payload_needs_provider_field` byte-identical-for-vanilla-claude
  rule) and the retry `Assignment.provider_name`, instead of resolving it
  purely for a TOS check and discarding it.
- `auto_reassign` (the passive `reconcile()` tick) passes the issue's
  cached labels through too, and skips (rather than crashing the whole
  tick) on a `RetryProviderMismatch`.
- `coord retry`'s CLI walks `cfg.models.next_model`'s claude escalation
  ladder only when the resolved provider is claude-family
  (`coord.config.IMPLICIT_PROVIDER_TYPES`), and echoes the resolved
  provider both up front and in the final "Retried:" summary line.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from coord.cli import main
from coord.config import (
    Config,
    ConcurrencyConfig,
    ModelsConfig,
    ProviderDef,
    ProvidersConfig,
    SmokeRule,
    SmokeTestsConfig,
)
from coord.models import Assignment, Board, Machine, Repo
from coord.reconcile import (
    RetryProviderMismatch,
    _reassign,
    _record_usage_limit_reason,
    _resolve_retry_provider,
    describe_retry_provider_mismatch,
    drive_queue_pinned_machine,
    reconcile,
    reconcile_completed_assignments,
)
from coord.state import get_connection

from .conftest import output_and_stderr


def _seed_issue(
    repo_name: str = "api", number: int = 1, labels: list[str] | None = None,
) -> None:
    """Insert a minimal issue row into the test DB so `get_cached_issue_labels`
    has something to return — mirrors the identical helper in
    `tests/test_cli_issue_create_label.py` (each test module keeps its own
    tiny copy rather than sharing an import across test files)."""
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO issues (repo_name, number, title, body, state, labels, synced_at)
        VALUES (?, ?, 'Test issue', '', 'open', ?, ?)
        ON CONFLICT (repo_name, number) DO NOTHING
        """,
        (repo_name, number, json.dumps(labels or []), time.time()),
    )
    conn.commit()


def _cfg_with_opencode_label(*, repo_provider: str | None = None) -> Config:
    # #1711: both machines declare `provider:opencode` — `_reassign`'s
    # capability gate (mirroring a first dispatch's
    # `guard_provider_machine_capability`) excludes any machine that
    # doesn't; the gate itself is covered by TestReassignCapabilityGate.
    return Config(
        repos=[Repo(name="api", github="acme/api", provider=repo_provider)],
        machines=[
            Machine(
                name="laptop", host="laptop.tailnet", repos=["api"],
                repo_paths={"api": "/tmp/api"},
                capabilities=["provider:opencode"],
            ),
            Machine(
                name="server", host="server.tailnet", repos=["api"],
                repo_paths={"api": "/tmp/api"},
                capabilities=["provider:opencode"],
            ),
        ],
        models=ModelsConfig(default="sonnet"),
        providers=ProvidersConfig(
            default="claude",
            definitions={
                "claude": ProviderDef(type="claude"),
                "opencode": ProviderDef(type="opencode"),
            },
            labels={"harness:opencode": "opencode"},
        ),
    )


def _failed(**overrides) -> Assignment:
    base = dict(
        machine_name="laptop",
        repo_name="api",
        issue_number=1,
        issue_title="Playable core",
        briefing="b",
        assignment_id="failedid",
        status="failed",
        type="work",
        model="sonnet",
        branch="issue-1-x",
    )
    base.update(overrides)
    return Assignment(**base)


# ── Unit: _resolve_retry_provider ───────────────────────────────────────────


class TestResolveRetryProvider:
    def test_labelled_issue_resolves_through_the_label(self) -> None:
        failed = _failed(provider_name="opencode")
        resolved = _resolve_retry_provider(
            failed, _cfg_with_opencode_label(), ["harness:opencode"],
        )
        assert resolved == "opencode"

    def test_mismatch_raises_naming_both_providers(self) -> None:
        """The failed run actually ran on opencode, but the label is
        unavailable at retry time (removed, or the issue isn't cached) —
        label-blind resolution falls through to the claude default, which
        disagrees with the recorded provider. Refuse, don't substitute."""
        failed = _failed(provider_name="opencode")
        with pytest.raises(RetryProviderMismatch) as exc_info:
            _resolve_retry_provider(failed, _cfg_with_opencode_label(), [])
        assert exc_info.value.failed_provider == "opencode"
        assert exc_info.value.resolved_provider == "claude"

    def test_non_work_type_ignores_labels_matching_first_dispatch_behavior(
        self,
    ) -> None:
        """mock-author/test-author never consulted providers.labels on
        their original dispatch either (coord/dispatch.py:548 gates label
        routing to type=="work") — a retry must resolve the same way, not
        suddenly start consulting the label just because it's a retry."""
        failed = _failed(type="mock-author", provider_name="claude")
        resolved = _resolve_retry_provider(
            failed, _cfg_with_opencode_label(), ["harness:opencode"],
        )
        assert resolved == "claude"

    def test_missing_issue_labels_falls_back_label_blind_not_a_mismatch(
        self,
    ) -> None:
        """issue_labels=None (an uncached issue) can't attempt the label
        match at all — that alone must not read as a mismatch as long as
        the label-blind resolution agrees with what the failed row used."""
        failed = _failed(provider_name="claude")
        resolved = _resolve_retry_provider(failed, _cfg_with_opencode_label(), None)
        assert resolved == "claude"


class TestDescribeRetryProviderMismatch:
    def test_names_both_providers(self) -> None:
        msg = describe_retry_provider_mismatch(
            RetryProviderMismatch("opencode", "claude")
        )
        assert "opencode" in msg
        assert "claude" in msg


# ── Unit: _reassign ─────────────────────────────────────────────────────────


class TestReassignThreadsProvider:
    @patch("coord.reconcile.httpx.post")
    def test_opencode_retry_dispatches_through_opencode(
        self, mock_post: MagicMock,
    ) -> None:
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp

        board = Board()
        failed = _failed(provider_name="opencode", model="opencode/glm-5.2")

        result = _reassign(
            failed, board, _cfg_with_opencode_label(),
            issue_labels=["harness:opencode"],
        )

        assert result is not None
        assert result.provider_name == "opencode"
        payload = mock_post.call_args.kwargs["json"]
        assert payload["provider"] == "opencode"

    @patch("coord.reconcile.httpx.post")
    def test_mismatch_refuses_before_any_dispatch(
        self, mock_post: MagicMock,
    ) -> None:
        board = Board()
        # The failed row actually ran on opencode, but the label isn't
        # available this time -> label-blind resolution would land on
        # claude, which disagrees.
        failed = _failed(provider_name="opencode")

        with pytest.raises(RetryProviderMismatch):
            _reassign(failed, board, _cfg_with_opencode_label(), issue_labels=[])

        mock_post.assert_not_called()

    @patch("coord.reconcile.httpx.post")
    def test_vanilla_claude_retry_omits_provider_field_unchanged(
        self, mock_post: MagicMock,
    ) -> None:
        """Control: an ordinary claude-default retry (no providers: block)
        must not start sending a `provider` field on the wire — #324's
        documented byte-identical-payload guarantee for the uncustomized
        case must survive #2323's changes."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp"}),
                Machine(name="server", host="s", repos=["api"], repo_paths={"api": "/tmp"}),
            ],
        )
        board = Board()
        failed = _failed()

        result = _reassign(failed, board, cfg)

        assert result is not None
        assert result.provider_name == "claude"
        payload = mock_post.call_args.kwargs["json"]
        assert "provider" not in payload

    @patch("coord.reconcile.httpx.post")
    def test_skips_a_machine_a_live_probe_confirms_credential_dead(
        self, mock_post: MagicMock,
    ) -> None:
        """#3371: a retry must never route BACK onto a machine a live probe
        just confirmed can't authenticate — the mechanical "not routable"
        enforcement, mirroring #1711's capability filter right above it in
        `_reassign`."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp"}),
                Machine(name="server", host="s", repos=["api"], repo_paths={"api": "/tmp"}),
                Machine(name="workstation", host="w", repos=["api"], repo_paths={"api": "/tmp"}),
            ],
        )
        board = Board()
        failed = _failed(machine_name="laptop")

        result = _reassign(
            failed, board, cfg,
            credential_fetcher=lambda m: m.name != "server",
        )

        assert result is not None
        assert result.machine_name == "workstation"

    @patch("coord.reconcile.httpx.post")
    def test_credential_dead_excluded_even_from_the_fallback(
        self, mock_post: MagicMock,
    ) -> None:
        """The ONLY machine in the fleet is the one that just failed, and a
        live probe confirms ITS credential is dead too — `_reassign` must
        return `None` rather than retry onto a known-dead host, exactly like
        the #1711 capability comment documents for a capability-lacking
        machine ("stay excluded even from the fallback")."""
        board = Board()
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp"}),
            ],
        )
        failed = _failed(machine_name="laptop")

        result = _reassign(
            failed, board, cfg,
            credential_fetcher=lambda m: False,
        )

        assert result is None
        mock_post.assert_not_called()

    @patch("coord.reconcile.httpx.post")
    def test_a_model_dropped_from_the_ladder_is_not_inherited_forever(
        self, mock_post: MagicMock,
    ) -> None:
        """#2383: `failed.model` names a model an operator has since
        removed from `models.escalation` — the auto-reassign call site
        never passes `model=` explicitly (reconcile.py's `newly_failed`
        loop), so without a clamp this would be inherited on EVERY future
        retry of the same lineage, forever, regardless of what the current
        ladder says."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp"}),
                Machine(name="server", host="s", repos=["api"], repo_paths={"api": "/tmp"}),
            ],
        )
        assert "fable" not in cfg.models.escalation  # sanity: not on the ladder
        board = Board()
        failed = _failed(model="fable")

        result = _reassign(failed, board, cfg)

        assert result is not None
        payload = mock_post.call_args.kwargs["json"]
        assert payload["model"] != "claude-fable-5"
        assert payload["model"] == cfg.models.resolve(cfg.models.escalation[-1])

    @patch("coord.reconcile.httpx.post")
    def test_an_explicit_model_override_is_never_clamped(
        self, mock_post: MagicMock,
    ) -> None:
        """The clamp is scoped to the INHERITED (`model=None`) path only —
        a caller that explicitly asks for a specific model (e.g. #1291's
        semantic-conflict escalation) must get exactly that model, even one
        off the ordinary ladder."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp"}),
                Machine(name="server", host="s", repos=["api"], repo_paths={"api": "/tmp"}),
            ],
        )
        board = Board()
        failed = _failed(model="sonnet")

        result = _reassign(failed, board, cfg, model="opus")

        assert result is not None
        payload = mock_post.call_args.kwargs["json"]
        assert payload["model"] == cfg.models.resolve("opus")


class TestReassignBranchExistsFetcher:
    """#4017: a work leg that dies before its first push never puts
    `failed.branch` on origin — a plain `target_branch` continuation of it
    is exactly the payload `coord.agent`'s `_setup_worktree` (#3857)
    permanently refuses, wedging every later retry. `_reassign` must set
    `fresh_branch=True` alongside `target_branch` when an opted-in
    *branch_exists_fetcher* confirms the branch is gone."""

    @patch("coord.reconcile.httpx.post")
    def test_missing_branch_sets_fresh_branch_alongside_target_branch(
        self, mock_post: MagicMock,
    ) -> None:
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        failed = _failed(branch="issue-1-never-pushed")

        result = _reassign(
            failed, Board(), _plain_cfg(),
            branch_exists_fetcher=lambda repo, branch: False,
        )

        assert result is not None
        payload = mock_post.call_args.kwargs["json"]
        assert payload["target_branch"] == "issue-1-never-pushed"
        assert payload["fresh_branch"] is True

    @patch("coord.reconcile.httpx.post")
    def test_existing_branch_continues_without_fresh_branch(
        self, mock_post: MagicMock,
    ) -> None:
        """Control: when the fetcher confirms the branch IS still on
        origin, the payload must stay exactly as before #4017 — no
        `fresh_branch` field at all, so a genuine continuation (real work
        already pushed) is never silently re-forked."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        failed = _failed(branch="issue-1-already-pushed")

        result = _reassign(
            failed, Board(), _plain_cfg(),
            branch_exists_fetcher=lambda repo, branch: True,
        )

        assert result is not None
        payload = mock_post.call_args.kwargs["json"]
        assert payload["target_branch"] == "issue-1-already-pushed"
        assert "fresh_branch" not in payload

    @patch("coord.reconcile.httpx.post")
    def test_no_fetcher_is_unconditional_as_before(
        self, mock_post: MagicMock,
    ) -> None:
        """Every existing direct caller/test that doesn't pass the fetcher
        (the default, `None`) must see byte-identical behavior to before
        #4017 — only `reconcile()`'s and `coord retry`'s own call sites
        wire a real one."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        failed = _failed(branch="issue-1-x")

        result = _reassign(failed, Board(), _plain_cfg())

        assert result is not None
        payload = mock_post.call_args.kwargs["json"]
        assert payload["target_branch"] == "issue-1-x"
        assert "fresh_branch" not in payload


# ── #3376: the dispatch-liveness gate, applied to auto-reassign ────────────


def _plain_cfg() -> Config:
    return Config(
        repos=[Repo(name="api", github="acme/api")],
        machines=[
            Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp"}),
            Machine(name="server", host="s", repos=["api"], repo_paths={"api": "/tmp"}),
        ],
    )


class TestReassignLivenessGate:
    """#3376: `_reassign` must not burn a retry on an issue that's already
    closed or a branch that's already merged — #3367's own incident was
    exactly this shape one layer up (auto-retried dispatches against
    something no longer real)."""

    @patch("coord.reconcile.httpx.post")
    def test_none_fetcher_is_a_no_op(self, mock_post: MagicMock) -> None:
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        result = _reassign(_failed(), Board(), _plain_cfg())
        assert result is not None
        mock_post.assert_called_once()

    @patch("coord.reconcile.record_dispatch_refusal")
    @patch("coord.reconcile.httpx.post")
    def test_skips_reassign_when_issue_closed(
        self, mock_post: MagicMock, mock_record: MagicMock,
    ) -> None:
        result = _reassign(
            _failed(), Board(), _plain_cfg(),
            issue_liveness_fetcher=lambda repo, num, branch=None: (True, False),
        )
        assert result is None
        mock_post.assert_not_called()
        mock_record.assert_called_once()

    @patch("coord.reconcile.record_dispatch_refusal")
    @patch("coord.reconcile.httpx.post")
    def test_skips_reassign_when_branch_already_merged(
        self, mock_post: MagicMock, mock_record: MagicMock,
    ) -> None:
        result = _reassign(
            _failed(), Board(), _plain_cfg(),
            issue_liveness_fetcher=lambda repo, num, branch=None: (False, True),
        )
        assert result is None
        mock_post.assert_not_called()
        mock_record.assert_called_once()

    @patch("coord.reconcile.httpx.post")
    def test_dispatches_when_still_live(self, mock_post: MagicMock) -> None:
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        result = _reassign(
            _failed(), Board(), _plain_cfg(),
            issue_liveness_fetcher=lambda repo, num, branch=None: (False, False),
        )
        assert result is not None
        mock_post.assert_called_once()

    @patch("coord.reconcile.httpx.post")
    def test_passes_failed_branch_to_the_fetcher(
        self, mock_post: MagicMock,
    ) -> None:
        """#3436: the fetcher must see the FAILED ROW'S OWN branch, not
        just `(repo_name, issue_number)` — a merged, zero-commit
        `issue-{N}-*` sibling must not be able to answer for a retry that
        would actually land on a different, unmerged branch."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        seen: list[tuple] = []

        def fetcher(repo, num, branch=None):
            seen.append((repo, num, branch))
            return False, False

        _reassign(
            _failed(branch="issue-1-real-work"), Board(), _plain_cfg(),
            issue_liveness_fetcher=fetcher,
        )
        assert seen == [("api", 1, "issue-1-real-work")]


class TestIssueLivenessFromCache:
    """#3376: `_issue_liveness_from_cache` — the real fetcher `reconcile()`
    wires into `_reassign` — reads only local state (the `issues` cache
    table, the already-fetched board), never GitHub."""

    def test_closed_from_local_cache(self) -> None:
        from coord.reconcile import _issue_liveness_from_cache

        _seed_issue("api", 7)
        conn = get_connection()
        conn.execute(
            "UPDATE issues SET state = 'closed' WHERE repo_name = 'api' AND number = 7"
        )
        conn.commit()
        closed, merged = _issue_liveness_from_cache(Board(), "api", 7)
        assert closed is True
        assert merged is False

    def test_unknown_issue_reads_as_not_closed(self) -> None:
        from coord.reconcile import _issue_liveness_from_cache

        closed, merged = _issue_liveness_from_cache(Board(), "api", 999)
        assert closed is False
        assert merged is False

    def test_merged_from_board_completed_assignments(self) -> None:
        from coord.reconcile import _issue_liveness_from_cache

        board = Board(
            completed=[_failed(status="merged", issue_number=42, type="work")]
        )
        closed, merged = _issue_liveness_from_cache(board, "api", 42)
        assert closed is False
        assert merged is True

    def test_merged_scoped_to_branch_ignores_merged_sibling(self) -> None:
        """#3436: a merged completed row for the same issue but on a
        DIFFERENT branch (e.g. a review-leg branch cut from the default
        branch) must not report "merged" for a retry that targets the
        issue's real, unmerged work branch."""
        from coord.reconcile import _issue_liveness_from_cache

        board = Board(
            completed=[
                _failed(
                    status="merged", issue_number=42, type="review",
                    branch="issue-42-review-fix-1",
                ),
            ]
        )
        # No branch given: falls back to the issue-scoped check, which
        # still reports the merged sibling (unchanged fallback behaviour).
        closed, merged = _issue_liveness_from_cache(board, "api", 42)
        assert merged is True
        # Scoped to the real work branch: must NOT report merged.
        closed, merged = _issue_liveness_from_cache(
            board, "api", 42, "issue-42-real-work"
        )
        assert merged is False
        # Scoped to the merged sibling itself: correctly reports merged.
        closed, merged = _issue_liveness_from_cache(
            board, "api", 42, "issue-42-review-fix-1"
        )
        assert merged is True


class TestReassignCapabilityGate:
    """`_reassign` must apply the same #1711 structural
    provider-availability gate a first dispatch applies
    (`coord.dispatch.dispatch` → `guard_provider_machine_capability`): an
    `opencode` retry must never route to a machine that hasn't declared
    `provider:opencode` in coordinator.yml `machines[].capabilities` — that
    combination only failed at spawn time inside the agent, minutes in."""

    def _cfg(self, server_caps: list[str], laptop_caps: list[str]) -> Config:
        return Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(
                    name="laptop", host="l", repos=["api"],
                    repo_paths={"api": "/tmp/api"}, capabilities=laptop_caps,
                ),
                Machine(
                    name="server", host="s", repos=["api"],
                    repo_paths={"api": "/tmp/api"}, capabilities=server_caps,
                ),
            ],
            models=ModelsConfig(default="sonnet"),
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "opencode": ProviderDef(type="opencode"),
                },
                labels={"harness:opencode": "opencode"},
            ),
        )

    @patch("coord.reconcile.httpx.post")
    def test_skips_machine_lacking_the_capability(
        self, mock_post: MagicMock,
    ) -> None:
        """server can't run opencode, laptop (the machine that failed) can
        — the fallback pass lands the retry back on laptop rather than
        routing to server for an ENOENT at spawn time."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        cfg = self._cfg(server_caps=[], laptop_caps=["provider:opencode"])
        failed = _failed(provider_name="opencode", model="opencode/glm-5.2")

        result = _reassign(
            failed, Board(), cfg, issue_labels=["harness:opencode"],
        )

        assert result is not None
        assert result.machine_name == "laptop"
        assert result.provider_name == "opencode"

    @patch("coord.reconcile.httpx.post")
    def test_returns_none_when_no_machine_declares_the_capability(
        self, mock_post: MagicMock,
    ) -> None:
        cfg = self._cfg(server_caps=[], laptop_caps=[])
        failed = _failed(provider_name="opencode", model="opencode/glm-5.2")

        result = _reassign(
            failed, Board(), cfg, issue_labels=["harness:opencode"],
        )

        assert result is None
        mock_post.assert_not_called()

    def test_no_candidate_diagnostic_names_the_missing_capability(
        self,
    ) -> None:
        """describe_no_candidate_machines mirrors the filter: a machine
        excluded for lacking the provider capability is named as such
        instead of reading as free (which would misdirect the operator to
        the network-error explanation)."""
        from coord.reconcile import describe_no_candidate_machines

        cfg = self._cfg(server_caps=[], laptop_caps=[])
        failed = _failed(provider_name="opencode", model="opencode/glm-5.2")

        msg = describe_no_candidate_machines(
            failed, Board(), cfg, issue_labels=["harness:opencode"],
        )

        assert "cannot run provider 'opencode'" in msg
        assert "laptop" in msg and "server" in msg

    @patch("coord.reconcile.httpx.post")
    def test_claude_family_retry_needs_no_declared_capability(
        self, mock_post: MagicMock,
    ) -> None:
        """Control: claude/claude-pty are IMPLICIT_PROVIDER_TYPES — every
        machine supports them without declaring anything, so an ordinary
        claude retry still routes exactly as before #1711 was applied
        here."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        cfg = self._cfg(server_caps=[], laptop_caps=[])
        failed = _failed()  # provider_name=None -> implicit claude

        result = _reassign(failed, Board(), cfg)

        assert result is not None
        assert result.machine_name == "server"


class TestReassignPlacementGate:
    """#4056: a retry/relaunch must honor the same placement a first
    dispatch would — the drive-queue row's `machine=` pin first, else
    `coord.dispatch.route_work_by_capability` over `## Files` and the
    issue's backend tag — rather than landing on whatever machine merely
    has spare capacity. Either way, an unusable target means WAIT, never
    an arbitrary fallback."""

    def _cfg(self) -> Config:
        return Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")],
            machines=[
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
            ],
            models=ModelsConfig(default="sonnet"),
            smoke_tests=SmokeTestsConfig(
                capability_rules=[SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"])],
            ),
        )

    @patch("coord.reconcile.httpx.post")
    def test_pin_wins_and_reuses_the_failed_machine(
        self, mock_post: MagicMock,
    ) -> None:
        """The pinned machine is the SAME one that just failed — a plain
        availability retry would normally exclude it (#1396's "avoid the
        machine that just failed" default), but operator intent (the pin)
        must win: this is exactly the quadraui#2719 shape (dell64 pinned,
        infra failure on dell64, the next leg must still land on dell64)."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        cfg = self._cfg()
        failed = _failed(
            machine_name="dell64", repo_name="quadraui",
            issue_title="[win] Service the control channel",
        )

        result = _reassign(
            failed, Board(), cfg,
            pinned_machine_fetcher=lambda repo, num: "dell64",
        )

        assert result is not None
        assert result.machine_name == "dell64"

    @patch("coord.reconcile.httpx.post")
    def test_win_tagged_issue_with_no_file_match_routes_to_windows_host(
        self, mock_post: MagicMock,
    ) -> None:
        """No pin, no `## Files` match against `capability_rules` — the
        issue's own `[win]` title tag must still route the retry to the
        windows-capable host rather than falling through to plain
        availability routing (which would land it back on precision, a
        gtk-only box that can never run the Windows suite)."""
        resp = MagicMock()
        resp.json.return_value = {"id": "newid"}
        mock_post.return_value = resp
        cfg = self._cfg()
        failed = _failed(
            machine_name="precision", repo_name="quadraui",
            issue_title="[win] Service the control channel",
            files_allowed=["quadraui/src/win/control_channel.rs"],
        )

        result = _reassign(failed, Board(), cfg)

        assert result is not None
        assert result.machine_name == "dell64"

    @patch("coord.reconcile.httpx.post")
    def test_pinned_host_offline_waits_instead_of_falling_back(
        self, mock_post: MagicMock,
    ) -> None:
        """The pin names a host this config doesn't even have room/paused
        for — the retry must wait for it (return None), never silently
        move the work onto the other, otherwise-free machine."""
        cfg = self._cfg()
        failed = _failed(machine_name="dell64", repo_name="quadraui")

        from coord.machine_pause import local_pause  # noqa: PLC0415

        local_pause("dell64")
        result = _reassign(
            failed, Board(), cfg,
            pinned_machine_fetcher=lambda repo, num: "dell64",
        )

        assert result is None
        mock_post.assert_not_called()

    @patch("coord.reconcile.httpx.post")
    def test_capability_routed_host_offline_waits_instead_of_falling_back(
        self, mock_post: MagicMock,
    ) -> None:
        """Same as the pin case, but for a capability-routed (no explicit
        pin) target: the windows host is paused, so the retry must wait
        for it rather than falling back to precision (gtk-only)."""
        cfg = self._cfg()
        failed = _failed(
            machine_name="precision", repo_name="quadraui",
            issue_title="[win] Service the control channel",
        )

        from coord.machine_pause import local_pause  # noqa: PLC0415

        local_pause("dell64")
        result = _reassign(failed, Board(), cfg)

        assert result is None
        mock_post.assert_not_called()

    def test_drive_queue_pinned_machine_reads_the_enqueued_pin(self) -> None:
        """`drive_queue_pinned_machine` — the fetcher both `coord retry`
        and the passive `reconcile()` tick wire in — reads the SAME row
        `coord drive-queue show` renders, not a second notion of "the
        pin"."""
        from coord.state import enqueue_drive_queue

        enqueue_drive_queue("quadraui", 2719, machine="dell64")

        assert drive_queue_pinned_machine("quadraui", 2719) == "dell64"
        assert drive_queue_pinned_machine("quadraui", 999999) == ""

    def test_diagnostic_names_the_paused_pinned_host_not_the_fleet(self) -> None:
        """`describe_no_candidate_machines` must mirror `_reassign`'s own
        pin-first placement — naming the ONE pinned-but-paused host, not a
        fleet-wide table that would wrongly suggest another machine is a
        real fallback."""
        from coord.reconcile import describe_no_candidate_machines

        cfg = self._cfg()
        failed = _failed(machine_name="dell64", repo_name="quadraui")

        from coord.machine_pause import local_pause  # noqa: PLC0415

        local_pause("dell64")
        msg = describe_no_candidate_machines(
            failed, Board(), cfg,
            pinned_machine_fetcher=lambda repo, num: "dell64",
        )

        assert "pinned machine 'dell64' is paused" in msg
        assert "waiting for it" in msg

    def test_diagnostic_names_the_missing_backend_capability(self) -> None:
        """No pin, and no configured machine declares the tagged backend at
        all — name the missing capability, not a specific (misleadingly
        "free") machine."""
        from coord.reconcile import describe_no_candidate_machines

        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui")],
            machines=[
                Machine(
                    name="precision", host="precision.tailnet", repos=["quadraui"],
                    repo_paths={"quadraui": "/home/user/src/quadraui"},
                    capabilities=["gtk"],
                ),
            ],
        )
        failed = _failed(
            machine_name="precision", repo_name="quadraui",
            issue_title="[win] Service the control channel",
        )

        msg = describe_no_candidate_machines(failed, Board(), cfg)

        assert "no machine declares the capability" in msg
        assert "windows" in msg

    def test_diagnostic_names_the_paused_capability_routed_host_not_the_missing_capability(
        self,
    ) -> None:
        """#4056 review: `route_work_by_capability` excludes PAUSED
        machines before scoring, so the windows-capable host being paused
        also surfaces as `unmet_capabilities=("windows",)` — exactly like
        the genuinely-unconfigured case above. The diagnostic must tell
        these apart: dell64 DOES declare windows here, it's just paused,
        so the message must name dell64 as paused, not falsely claim no
        machine declares the capability at all."""
        from coord.reconcile import describe_no_candidate_machines

        cfg = self._cfg()
        failed = _failed(
            machine_name="precision", repo_name="quadraui",
            issue_title="[win] Service the control channel",
        )

        from coord.machine_pause import local_pause  # noqa: PLC0415

        local_pause("dell64")
        msg = describe_no_candidate_machines(failed, Board(), cfg)

        assert "capability-routed machine 'dell64' is paused" in msg
        assert "no machine declares the capability" not in msg

    def test_diagnostic_checks_repo_path_before_looks_free(self) -> None:
        """#4056 review: the pinned machine is configured in
        coordinator.yml but has no `repo_paths` entry for this repo —
        `_reassign`'s own `eligible()` would refuse it on that basis, so
        the diagnostic must name that reason instead of falling through
        to the misleading "looks free" fallback."""
        from coord.reconcile import describe_no_candidate_machines

        cfg = self._cfg()
        cfg.machines.append(
            Machine(
                name="offline-win", host="offline-win.tailnet",
                repos=["quadraui"], repo_paths={}, capabilities=["windows"],
            )
        )
        failed = _failed(machine_name="dell64", repo_name="quadraui")

        msg = describe_no_candidate_machines(
            failed, Board(), cfg,
            pinned_machine_fetcher=lambda repo, num: "offline-win",
        )

        assert "pinned machine 'offline-win' has no repo_paths entry" in msg
        assert "looks free" not in msg

    def test_diagnostic_checks_fleet_cap_before_looks_free(self) -> None:
        """#4056 review: the pinned machine has headroom on its OWN cap,
        but the fleet-wide budget (`concurrency.max_workers`) is
        exhausted by other machines — `_reassign` itself refuses on the
        #1417 fleet-wide cap before ever selecting a machine, so the
        diagnostic must not claim the pinned host "looks free"."""
        from coord.reconcile import describe_no_candidate_machines

        cfg = self._cfg()
        assert cfg.concurrency.max_workers == 2
        board = Board(
            active=[
                _failed(
                    machine_name="precision", status="running",
                    assignment_id="r1", issue_number=10,
                ),
                _failed(
                    machine_name="precision", status="running",
                    assignment_id="r2", issue_number=11,
                ),
            ]
        )
        failed = _failed(machine_name="dell64", repo_name="quadraui")

        msg = describe_no_candidate_machines(
            failed, board, cfg,
            pinned_machine_fetcher=lambda repo, num: "dell64",
        )

        assert "fleet at capacity" in msg
        assert "looks free" not in msg


# ── CLI: `coord retry` ───────────────────────────────────────────────────


def _config_file_with_opencode_label(tmp_path: Path) -> Path:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n"
        "machines:\n"
        "  - name: laptop\n    host: l\n    repos: [api]\n"
        "    repo_paths:\n      api: /tmp/api\n"
        "    capabilities: [provider:opencode]\n"
        "  - name: server\n    host: s\n    repos: [api]\n"
        "    repo_paths:\n      api: /tmp/api\n"
        "    capabilities: [provider:opencode]\n"
        "models:\n  default: sonnet\n  escalation: [haiku, sonnet, opus]\n"
        "providers:\n"
        "  default: claude\n"
        "  definitions:\n"
        "    opencode:\n      type: opencode\n"
        "  labels:\n    harness:opencode: opencode\n"
    )
    return p


class TestCliRetryProviderRouting:
    """#2323 acceptance: `coord retry` on a `harness:opencode` work row
    dispatches through `opencode` — asserted on the resolved provider name
    in the dispatch payload, never on process argv."""

    @patch("coord.reconcile.httpx.post")
    def test_direct_retry_dispatches_through_opencode(
        self, mock_post: MagicMock, tmp_path: Path, coord_db,
    ) -> None:
        config_file = _config_file_with_opencode_label(tmp_path)
        _seed_issue(number=1, labels=["harness:opencode"])

        board = Board(completed=[
            _failed(
                assignment_id="workid", provider_name="opencode",
                model="opencode/glm-5.2",
            ),
        ])
        resp = MagicMock()
        resp.json.return_value = {"id": "retry1"}
        resp.raise_for_status = lambda: None
        mock_post.return_value = resp

        with (
            patch("coord.board_service.read_board", return_value=board),
            patch("coord.board_service.write_board"),
        ):
            result = CliRunner().invoke(
                main, ["retry", "workid", "--config", str(config_file)],
            )

        out = output_and_stderr(result)
        assert result.exit_code == 0, out
        payload = mock_post.call_args.kwargs["json"]
        assert payload["provider"] == "opencode"
        assert "provider: opencode" in out
        assert "provider=opencode" in out
        # #2323: the claude model ladder must never be walked for an
        # opencode retry — the reported bug escalated sonnet -> opus (then
        # opus -> fable on the next drive-queue retry) for a run that never
        # touched a claude model tier.
        assert "escalating model" not in out

    @patch("coord.reconcile.httpx.post")
    def test_retry_refuses_instead_of_moving_to_claude(
        self, mock_post: MagicMock, tmp_path: Path, coord_db,
    ) -> None:
        """The failed run actually ran on opencode (recorded
        `provider_name`), but the issue isn't in the local label cache at
        retry time — label-blind resolution would fall through to the
        claude default. #1796's rule applied at dispatch: refuse rather
        than silently move the work, don't just leave it undocumented."""
        config_file = _config_file_with_opencode_label(tmp_path)
        # Deliberately no _seed_issue call: get_cached_issue_labels(...) is
        # None for this issue.

        board = Board(completed=[
            _failed(assignment_id="workid", provider_name="opencode"),
        ])

        with (
            patch("coord.board_service.read_board", return_value=board),
            patch("coord.board_service.write_board"),
        ):
            result = CliRunner().invoke(
                main, ["retry", "workid", "--config", str(config_file)],
            )

        out = output_and_stderr(result)
        assert result.exit_code == 1, out
        assert "opencode" in out
        assert "claude" in out
        mock_post.assert_not_called()

    @patch("coord.reconcile.httpx.post")
    def test_ordinary_claude_retry_still_escalates(
        self, mock_post: MagicMock, tmp_path: Path, coord_db,
    ) -> None:
        """Regression control: an ordinary claude-provider retry (no
        `providers:` block at all) must keep escalating exactly as
        before — #2323 must not disable escalation universally, only for a
        retry that resolves to a non-claude-family provider.

        #3360 added a second gate in front of the same ladder: the failed
        leg's failure text is classified first, and only a genuine
        *behavioural* failure climbs (a compliance nit — ratchet, lint,
        `files_forbidden` — re-dispatches at the same rung, and a row with
        no failure evidence at all defaults to not escalating, per the
        issue's "default to not escalating" acceptance bar). So this
        control now seeds the row with an ordinary assertion failure —
        i.e. the *capability* case, which is what "escalates exactly as
        before" means post-#3360. The assertions are unchanged: a claude
        retry walks sonnet → opus, an opencode retry never does
        (`test_direct_retry_dispatches_through_opencode` above), and the
        same-rung/compliance half of the gate is covered by
        `tests/test_retry_escalation_classify_3360.py`.
        """
        config_file = tmp_path / "coordinator.yml"
        config_file.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n"
            "  - name: laptop\n    host: l\n    repos: [api]\n"
            "    repo_paths:\n      api: /tmp/api\n"
            "  - name: server\n    host: s\n    repos: [api]\n"
            "    repo_paths:\n      api: /tmp/api\n"
            "models:\n  default: sonnet\n  escalation: [haiku, sonnet, opus]\n"
        )
        board = Board(completed=[
            _failed(
                assignment_id="workid2",
                issue_number=2,
                failure_reason=(
                    "FAILED tests/test_widget.py::test_returns_sorted - "
                    "AssertionError: assert [3, 1, 2] == [1, 2, 3]"
                ),
            ),
        ])
        resp = MagicMock()
        resp.json.return_value = {"id": "retry2"}
        resp.raise_for_status = lambda: None
        mock_post.return_value = resp

        with (
            patch("coord.board_service.read_board", return_value=board),
            patch("coord.board_service.write_board"),
        ):
            result = CliRunner().invoke(
                main, ["retry", "workid2", "--config", str(config_file)],
            )

        out = output_and_stderr(result)
        assert result.exit_code == 0, out
        assert "escalating model: sonnet → opus" in out
        payload = mock_post.call_args.kwargs["json"]
        assert payload["model"] == "opus"
        assert "provider" not in payload


class TestCliRetryNeverPushedBranch:
    """#4017: `coord retry` of a work leg that died before its first push
    must not permanently wedge on `_setup_worktree`'s (#3857) hard refusal
    — the CLI call site wires `github_ops.branch_exists_on_remote` into
    `_reassign` for exactly this reason."""

    @patch("coord.commands.dispatch.github_ops.branch_exists_on_remote")
    @patch("coord.reconcile.httpx.post")
    def test_retry_sets_fresh_branch_when_branch_never_reached_origin(
        self, mock_post: MagicMock, mock_branch_exists: MagicMock,
        tmp_path: Path, coord_db,
    ) -> None:
        mock_branch_exists.return_value = False
        config_file = tmp_path / "coordinator.yml"
        config_file.write_text(
            "repos:\n  - name: api\n    github: acme/api\n"
            "machines:\n"
            "  - name: laptop\n    host: l\n    repos: [api]\n"
            "    repo_paths:\n      api: /tmp/api\n"
            "  - name: server\n    host: s\n    repos: [api]\n"
            "    repo_paths:\n      api: /tmp/api\n"
            "models:\n  default: sonnet\n  escalation: [haiku, sonnet, opus]\n"
        )
        board = Board(completed=[
            _failed(
                assignment_id="workid3", issue_number=3,
                branch="issue-3-never-pushed",
            ),
        ])
        resp = MagicMock()
        resp.json.return_value = {"id": "retry3"}
        resp.raise_for_status = lambda: None
        mock_post.return_value = resp

        with (
            patch("coord.board_service.read_board", return_value=board),
            patch("coord.board_service.write_board"),
        ):
            result = CliRunner().invoke(
                main, ["retry", "workid3", "--config", str(config_file)],
            )

        out = output_and_stderr(result)
        assert result.exit_code == 0, out
        payload = mock_post.call_args.kwargs["json"]
        assert payload["target_branch"] == "issue-3-never-pushed"
        assert payload["fresh_branch"] is True
        mock_branch_exists.assert_called_once_with("acme/api", "issue-3-never-pushed")


# ── auto_reassign: the passive reconcile() tick shares _reassign too ───────


class TestAutoReassignProviderMismatch:
    @patch("coord.reconcile._query_agent")
    @patch("coord.reconcile.httpx.post")
    def test_skips_a_provider_mismatch_instead_of_crashing_the_tick(
        self, mock_post: MagicMock, mock_query: MagicMock, coord_db,
    ) -> None:
        """auto_reassign shares `_reassign` with `coord retry` — a
        RetryProviderMismatch must not propagate out of the passive
        reconcile() tick (that would take down the whole daemon loop over
        one row); it leaves the row failed for a human `coord retry`
        instead, same as every other auto_reassign skip condition."""
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
                Machine(name="server", host="s", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
            concurrency=ConcurrencyConfig(auto_reassign=True),
            providers=ProvidersConfig(
                default="claude",
                definitions={
                    "claude": ProviderDef(type="claude"),
                    "opencode": ProviderDef(type="opencode"),
                },
                labels={"harness:opencode": "opencode"},
            ),
        )
        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=1,
                issue_title="Fix", assignment_id="a1", status="running",
                type="work", briefing="do it", provider_name="opencode",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{"id": "a1", "status": "failed", "finished_at": 100.0}],
        }
        # No cached issue labels -> label-blind resolution falls to
        # claude, disagreeing with the row's own recorded "opencode".

        changed = reconcile(board, cfg)

        assert "a1" in changed  # the failure itself is still recorded
        assert not any("[retry]" in a.issue_title for a in board.active)
        mock_post.assert_not_called()


# ── the drive-queue entry point (#2323's unattended path) ─────────────────


class TestDriveResumeOfAFailedWorkRow:
    """#2323 acceptance, second entry point: `coord drive` resuming a
    `failed` work row.

    Drive has no retry implementation of its own — `decide()` returns an
    `Action(kind=RUN, command=("retry", <aid>))` and `Driver.run_coord`
    shells that straight out as `coord retry <aid> --config …`. This test
    stitches the two halves together rather than asserting them apart:
    take the command drive actually decided on, run *that* through the
    CLI, and assert the dispatch payload names `opencode`. Without the
    fix this is the transcript in the issue — drive's own header prints
    `provider: opencode` and four seconds later dispatches claude.
    """

    @patch("coord.reconcile.httpx.post")
    def test_drives_failed_work_row_retry_dispatches_through_opencode(
        self, mock_post: MagicMock, tmp_path: Path, coord_db,
    ) -> None:
        from coord.drive import RUN, DriveCounters, DriveOptions, decide
        from coord.drive_state import IssueState

        # 1. What does `coord drive` do with a failed work row?
        action = decide(
            IssueState(
                repo="api", issue=1, repo_github="acme/api",
                work_aid="workid", work_status="failed",
                work_failure_reason="boom",
            ),
            DriveOptions(machine="laptop", max_work_retries=2),
            DriveCounters(),
            MagicMock(),
            machine="laptop",
            oracle=None,
            gate_checker=MagicMock(),
        )
        assert action.kind == RUN
        assert action.command == ("retry", "workid")

        # 2. Run exactly that command — the same argv `Driver.run_coord`
        #    builds — and assert on the resolved provider in the payload.
        config_file = _config_file_with_opencode_label(tmp_path)
        _seed_issue(number=1, labels=["harness:opencode"])
        board = Board(completed=[
            _failed(
                assignment_id="workid", provider_name="opencode",
                model="opencode/glm-5.2",
            ),
        ])
        resp = MagicMock()
        resp.json.return_value = {"id": "retry1"}
        resp.raise_for_status = lambda: None
        mock_post.return_value = resp

        with (
            patch("coord.board_service.read_board", return_value=board),
            patch("coord.board_service.write_board"),
        ):
            result = CliRunner().invoke(
                main, [*action.command, "--config", str(config_file)],
            )

        out = output_and_stderr(result)
        assert result.exit_code == 0, out
        payload = mock_post.call_args.kwargs["json"]
        assert payload["provider"] == "opencode"
        # The drive transcript's compounding defect: each unattended
        # failure walked the claude ladder one more rung (sonnet -> opus
        # -> fable) for a run that never used a claude model.
        assert "escalating model" not in out
        assert payload["model"] == "opencode/glm-5.2"


# ── #2565: a semantic conflict-fix give-up must not be read as success ──────


class TestReconcileConflictFixSemanticMarker:
    """A `claude -p` conflict-fix worker ends its turn (exit 0, agent-
    reported status "done") the same way whether it actually resolved the
    conflict or judged it SEMANTIC and gave up — the worker has no way to
    set its own exit code, so `reconcile()`'s "done" branch cannot trust a
    clean completion alone. The `coord:conflict=semantic` marker in the
    worker's own transcript is the only reliable signal; when it's present,
    `reconcile()` must route the merge entry to the same outcome a
    `succeeded=False` semantic give-up already gets — never silently reset
    it to PENDING, which would just re-dispatch a `coord merge` retry
    against the identical, already-diagnosed conflict."""

    @patch("coord.reconcile._query_agent")
    def test_done_conflict_fix_with_semantic_marker_does_not_reset_to_pending(
        self, mock_query: MagicMock, tmp_path: Path, coord_db,
    ) -> None:
        from coord import merge_queue as mq
        from coord.conflict_fix import SEMANTIC_STUCK_MARKER
        from coord.merge_queue import CONFLICT, HUMAN_REQUIRED, PENDING, QueuedMerge

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=CONFLICT,
                error="Merge conflict in foo.py",
            ),
        ])

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {SEMANTIC_STUCK_MARKER} src/foo.py:1-9 — both sides "
            "rewrote parse_args() differently\n"
        )

        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[conflict-fix] Do the thing",
                assignment_id="fix-1", status="running",
                type="conflict-fix", review_of_assignment_id="merge-1",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state != PENDING
        assert entry.state == HUMAN_REQUIRED
        assert "Manual rebase required" in (entry.error or "")

    @patch("coord.reconcile._query_agent")
    def test_done_conflict_fix_without_marker_still_resets_to_pending(
        self, mock_query: MagicMock, tmp_path: Path, coord_db,
    ) -> None:
        """The overwhelming common case — a real fix, no marker in the log —
        is unaffected: `reconcile()` still re-enqueues the merge entry."""
        from coord import merge_queue as mq
        from coord.merge_queue import CONFLICT, PENDING, QueuedMerge

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=CONFLICT,
                error="Merge conflict in foo.py",
            ),
        ])

        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebase started\nSTATUS: pushed\n")

        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[conflict-fix] Do the thing",
                assignment_id="fix-1", status="running",
                type="conflict-fix", review_of_assignment_id="merge-1",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state == PENDING
        assert entry.error is None


# ── #3349 review: a stale-rebase mismatch give-up must not be read as ───────
# success either ───────────────────────────────────────────────────────────


class TestReconcileConflictFixStaleRebaseMismatchMarker:
    """Mirrors `TestReconcileConflictFixSemanticMarker` above, but for a
    stale-rebase dispatch (`dispatch_conflict_fix(..., stale_rebase=True)`,
    used for the `merge_gate_checks_stale` stall reason, #3349). That
    worker's briefing tells it to stop and NOT push when its rebase turns
    out not to be content-preserving — a real conflict marker, or a
    patch-id mismatch — and ends its turn with a `STUCK:` line carrying
    `STALE_REBASE_MISMATCH_MARKER` instead of pushing. Before this fix,
    `reconcile()`'s "done" branch only checked for the SEMANTIC marker, so
    this correct refusal was misread as a resolved rebase and the entry was
    silently reset to PENDING, discarding the escalation the worker itself
    asked for.

    #3444: a `stale-rebase-mismatch` verdict must escalate to an ORDINARY
    conflict-fix dispatch (the mechanical/additive #241 worker) rather than
    escalating straight to HUMAN_REQUIRED — the mismatch means the
    "just-stale" premise was wrong, so this is a genuine but ordinary
    conflict, not a give-up that calls for a human. HUMAN_REQUIRED is only
    reached if that ordinary dispatch itself declines.
    """

    @patch("coord.network.fetch_status")
    @patch("coord.conflict_fix.httpx.post")
    @patch("coord.reconcile._query_agent")
    def test_mismatch_escalates_to_ordinary_conflict_fix_not_human_required(
        self,
        mock_query: MagicMock,
        mock_post: MagicMock,
        mock_fetch_status: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        from coord import merge_queue as mq
        from coord.conflict_fix import STALE_REBASE_MISMATCH_MARKER
        from coord.merge_queue import CONFLICT, HUMAN_REQUIRED, PENDING, QueuedMerge
        from coord.network import StatusResult

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=PENDING,
                error="CI stale: checks predate the current base",
            ),
        ])

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before abc123, "
            "after def456 differ\n"
        )

        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[stale-rebase] Do the thing",
                assignment_id="fix-1", status="running",
                type="conflict-fix", review_of_assignment_id="merge-1",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        mock_fetch_status.return_value = StatusResult(data={"assignments": []})
        mock_post.return_value = MagicMock(
            json=lambda: {"id": "ordinary-fix-1"},
            raise_for_status=lambda: None,
        )

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state != PENDING
        assert entry.state != HUMAN_REQUIRED
        assert entry.state == CONFLICT
        assert "patch-id before abc123, after def456 differ" in (entry.error or "")
        assert "escalated to an ordinary conflict-fix" in (entry.error or "")

        # The dispatched worker is the ORDINARY conflict-fix (not another
        # stale-rebase attempt) — same title/system-prompt any other
        # mechanical conflict gets.
        _, payload = mock_post.call_args
        assert payload["json"]["issue_title"].startswith("[conflict-fix]")

    @patch("coord.network.fetch_status")
    @patch("coord.reconcile._query_agent")
    def test_mismatch_falls_back_to_human_required_when_escalation_cannot_dispatch(
        self,
        mock_query: MagicMock,
        mock_fetch_status: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        """When the ordinary conflict-fix escalation itself can't be
        dispatched (here: no candidate machine is reachable), the entry
        still lands on HUMAN_REQUIRED — exactly like before #3444 — instead
        of silently dropping the merge entry."""
        from coord import merge_queue as mq
        from coord.conflict_fix import STALE_REBASE_MISMATCH_MARKER
        from coord.merge_queue import HUMAN_REQUIRED, PENDING, QueuedMerge
        from coord.network import StatusResult

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=PENDING,
                error="CI stale: checks predate the current base",
            ),
        ])

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before abc123, "
            "after def456 differ\n"
        )

        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[stale-rebase] Do the thing",
                assignment_id="fix-1", status="running",
                type="conflict-fix", review_of_assignment_id="merge-1",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        # Every candidate machine confirmed unreachable -> selection can't
        # pick anyone -> dispatch declines -> escalation returns None.
        mock_fetch_status.return_value = StatusResult(error="timeout")

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state == HUMAN_REQUIRED
        assert "manual resolution required" in (entry.error or "").lower()
        assert "patch-id before abc123, after def456 differ" in (entry.error or "")

    @patch("coord.reconcile._query_agent")
    def test_done_conflict_fix_without_stale_rebase_marker_still_resets_to_pending(
        self, mock_query: MagicMock, tmp_path: Path, coord_db,
    ) -> None:
        """The overwhelming common case for a stale-rebase dispatch — a
        clean rebase and push, no marker in the log — is unaffected."""
        from coord import merge_queue as mq
        from coord.merge_queue import PENDING, QueuedMerge

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=PENDING,
                error="CI stale: checks predate the current base",
            ),
        ])

        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebase started\nSTATUS: pushed\n")

        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[stale-rebase] Do the thing",
                assignment_id="fix-1", status="running",
                type="conflict-fix", review_of_assignment_id="merge-1",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state == PENDING
        assert entry.error is None


# ── #3871: a clean exit that never actually moved the branch must not be ────
# read as a resolved conflict ────────────────────────────────────────────────


class TestReconcileConflictFixHeadUnmoved:
    """A conflict-fix worker can end its turn clean (``status: done``, no
    SEMANTIC/already-upstream/stale-rebase/reword marker) without ever
    having pushed anything — a missing push, or one GitHub rejected. Before
    this fix `reconcile()`'s "no marker → resolved" fast path trusted that
    clean exit unconditionally, reset the merge entry to PENDING, and the
    NEXT merge attempt (which still sees the identical conflict) latched
    HUMAN_REQUIRED with text that read as if a real conflict had defeated
    an automated conflict-fix — it hadn't; the leg just never pushed.
    """

    @staticmethod
    def _dispatch_record_with_anchor(
        head_sha: str, *, reason: str = "Merge conflict in foo.py",
    ) -> Assignment:
        """Build the dispatched Assignment a real conflict-fix dispatch
        leaves behind, including the anchor.

        *reason* defaults to the plain conflict text, but callers whose
        ``QueuedMerge.error`` carries extra wording (as a real entry's does
        — ``build_conflict_fix_briefing`` embeds ``entry.error`` VERBATIM
        as this exact ``Reason:`` line) must pass that same text, so the
        fixture reproduces the real identical-error collision the retry
        cap's ``done`` + matching-error rule checks for, rather than an
        unrealistic one where dispatch-time and completion-time text
        happen to differ.
        """
        from coord.conflict_fix import DISPATCH_HEAD_SHA_PREFIX

        return Assignment(
            machine_name="laptop", repo_name="api", issue_number=7,
            issue_title="[conflict-fix] Do the thing",
            assignment_id="fix-1", status="running",
            type="conflict-fix", review_of_assignment_id="merge-1",
            briefing=(
                f"Reason: {reason}\n\n"
                f"{DISPATCH_HEAD_SHA_PREFIX}{head_sha}"
            ),
        )

    @patch("coord.github_ops.get_branch_sha")
    @patch("coord.network.fetch_status")
    @patch("coord.conflict_fix.httpx.post")
    @patch("coord.reconcile._query_agent")
    def test_head_unmoved_redispatches_within_budget_not_human_required(
        self,
        mock_query: MagicMock,
        mock_post: MagicMock,
        mock_fetch_status: MagicMock,
        mock_get_branch_sha: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        from coord import merge_queue as mq
        from coord.merge_queue import CONFLICT, HUMAN_REQUIRED, PENDING, QueuedMerge
        from coord.network import StatusResult
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=CONFLICT,
                error="Merge conflict in foo.py — GitHub reports it as not mergeable.",
            ),
        ])

        # The dispatch-time briefing's `Reason:` line must match
        # `entry.error` EXACTLY — that's what `build_conflict_fix_briefing`
        # actually writes in production, and it's the fixture choice this
        # review found missing: production cannot produce the divergence
        # a mismatched `reason` here would paper over.
        fix_assignment = self._dispatch_record_with_anchor(
            "abc123",
            reason="Merge conflict in foo.py — GitHub reports it as not mergeable.",
        )
        record_dispatched_assignment(assignment=fix_assignment, repo_github="acme/api")

        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebase started\nSTATUS: pushed\n")

        board = Board(active=[fix_assignment])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        # The branch never actually moved — GitHub's LIVE head is identical
        # to the anchor recorded when this leg was dispatched.
        mock_get_branch_sha.return_value = "abc123"
        mock_fetch_status.return_value = StatusResult(data={"assignments": []})
        mock_post.return_value = MagicMock(
            json=lambda: {"id": "ordinary-fix-2"},
            raise_for_status=lambda: None,
        )

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state != PENDING
        assert entry.state != HUMAN_REQUIRED
        assert entry.state == CONFLICT
        assert "branch head did not move" in (entry.error or "")
        assert "redispatched an ordinary conflict-fix" in (entry.error or "")

        _, payload = mock_post.call_args
        assert payload["json"]["issue_title"].startswith("[conflict-fix]")

    @patch("coord.github_ops.post_issue_comment")
    @patch("coord.github_ops.get_branch_sha")
    @patch("coord.network.fetch_status")
    @patch("coord.reconcile._query_agent")
    def test_head_unmoved_falls_back_to_human_required_when_redispatch_declines(
        self,
        mock_query: MagicMock,
        mock_fetch_status: MagicMock,
        mock_get_branch_sha: MagicMock,
        mock_post_comment: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        from coord import merge_queue as mq
        from coord.merge_queue import HUMAN_REQUIRED, PENDING, QueuedMerge, conflict_fix_actually_gave_up
        from coord.network import StatusResult
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state="conflict",
                error="Merge conflict in foo.py — GitHub reports it as not mergeable.",
            ),
        ])

        # Same reasoning as the sibling test above: the dispatch-time
        # briefing's `Reason:` line must match `entry.error` exactly, like
        # `build_conflict_fix_briefing` actually produces.
        fix_assignment = self._dispatch_record_with_anchor(
            "abc123",
            reason="Merge conflict in foo.py — GitHub reports it as not mergeable.",
        )
        record_dispatched_assignment(assignment=fix_assignment, repo_github="acme/api")

        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebase started\nSTATUS: pushed\n")

        board = Board(active=[fix_assignment])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        mock_get_branch_sha.return_value = "abc123"
        # Every candidate machine confirmed unreachable -> redispatch declines.
        mock_fetch_status.return_value = StatusResult(error="timeout")

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state == HUMAN_REQUIRED
        assert "branch head did not move" in (entry.error or "")
        # Must NOT read as a real conflict-fix give-up — see
        # `coord.merge_queue.conflict_fix_actually_gave_up`, the one
        # function `coord.drive`'s HUMAN_REQUIRED exit text also keys off.
        assert conflict_fix_actually_gave_up(entry.error) is False
        # And must stay re-evaluable — none of the non-mergeability escape
        # phrases (which `reconcile_conflict_entries` would refuse to
        # re-test) are present. Asserted against the tuple itself, not a
        # hand-copied subset, so this stays correct as signals are added.
        from coord.merge_queue import _NON_MERGEABILITY_HUMAN_REQUIRED_SIGNALS

        text = (entry.error or "").lower()
        for signal in _NON_MERGEABILITY_HUMAN_REQUIRED_SIGNALS:
            assert signal not in text

        # The posted GitHub comment — the surface an operator reads first
        # — must not claim the worker "exited non-zero": it exited ZERO,
        # it just never pushed. The default headline/body (built for an
        # actual failed-rebase give-up) would be misleading here.
        mock_post_comment.assert_called_once()
        posted_body = mock_post_comment.call_args.args[2]
        assert "exited non-zero" not in posted_body
        assert "could not auto-resolve" not in posted_body
        assert "nothing was pushed" in posted_body
        assert "exit status 0" in posted_body

    def _queue_one_conflict_entry(self) -> None:
        from coord import merge_queue as mq
        from coord.merge_queue import QueuedMerge

        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state="conflict",
                error="Merge conflict in foo.py — GitHub reports it as not mergeable.",
            ),
        ])

    @patch("coord.github_ops.post_issue_comment")
    @patch("coord.github_ops.get_branch_sha")
    @patch("coord.network.fetch_status")
    @patch("coord.reconcile._query_agent")
    def test_premature_wait_final_turn_is_named_in_the_parked_entry(
        self,
        mock_query: MagicMock,
        mock_fetch_status: MagicMock,
        mock_get_branch_sha: MagicMock,
        mock_post_comment: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        """#3870: a leg that backgrounded its gate and signed off with
        "Waiting for the gate." ended its own `-p` session before pushing.
        It must be classified as failed (never reset to PENDING as if the
        conflict were resolved), and the parked entry must SAY that the
        final message was a wait on a backgrounded step — the generic "the
        push appears to be missing" text leaves an operator guessing."""
        from coord import merge_queue as mq
        from coord.merge_queue import HUMAN_REQUIRED, PENDING
        from coord.network import StatusResult
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        self._queue_one_conflict_entry()
        fix_assignment = self._dispatch_record_with_anchor(
            "abc123",
            reason="Merge conflict in foo.py — GitHub reports it as not mergeable.",
        )
        record_dispatched_assignment(assignment=fix_assignment, repo_github="acme/api")

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebased cleanly\n"
            "STATUS: launched the gate via Monitor\n"
            "Waiting for the gate.\n"
        )

        board = Board(active=[fix_assignment])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        mock_get_branch_sha.return_value = "abc123"
        # Redispatch declines (machine unreachable), so the entry parks and
        # its text is the surface an operator reads.
        mock_fetch_status.return_value = StatusResult(error="timeout")

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state != PENDING
        assert entry.state == HUMAN_REQUIRED
        assert "branch head did not move" in (entry.error or "")
        assert "waiting for a step it had backgrounded" in (entry.error or "")

    @patch("coord.github_ops.post_issue_comment")
    @patch("coord.github_ops.get_branch_sha")
    @patch("coord.network.fetch_status")
    @patch("coord.reconcile._query_agent")
    def test_head_unmoved_without_a_wait_signoff_keeps_the_generic_text(
        self,
        mock_query: MagicMock,
        mock_fetch_status: MagicMock,
        mock_get_branch_sha: MagicMock,
        mock_post_comment: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        """The explanation is additive: a leg whose final turn claims it
        pushed (but demonstrably didn't) still parks on the head-unmoved
        verdict, just without the backgrounded-step clause."""
        from coord import merge_queue as mq
        from coord.merge_queue import HUMAN_REQUIRED
        from coord.network import StatusResult
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        self._queue_one_conflict_entry()
        fix_assignment = self._dispatch_record_with_anchor(
            "abc123",
            reason="Merge conflict in foo.py — GitHub reports it as not mergeable.",
        )
        record_dispatched_assignment(assignment=fix_assignment, repo_github="acme/api")

        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebased\n### Summary\nRebased and pushed.\n")

        board = Board(active=[fix_assignment])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        mock_get_branch_sha.return_value = "abc123"
        mock_fetch_status.return_value = StatusResult(error="timeout")

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state == HUMAN_REQUIRED
        assert "branch head did not move" in (entry.error or "")
        assert "backgrounded" not in (entry.error or "")

    @patch("coord.github_ops.get_branch_sha")
    @patch("coord.reconcile._query_agent")
    def test_head_moved_normally_resets_to_pending(
        self,
        mock_query: MagicMock,
        mock_get_branch_sha: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        """The overwhelming common case — the leg actually pushed — is
        unaffected: the live head differs from the dispatch anchor, so the
        entry resets to PENDING exactly like before #3871."""
        from coord import merge_queue as mq
        from coord.merge_queue import PENDING, QueuedMerge
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state="conflict",
                error="Merge conflict in foo.py",
            ),
        ])

        fix_assignment = self._dispatch_record_with_anchor("abc123")
        record_dispatched_assignment(assignment=fix_assignment, repo_github="acme/api")

        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebase started\nSTATUS: pushed\n")

        board = Board(active=[fix_assignment])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        # The push landed — GitHub's live head has moved past the anchor.
        mock_get_branch_sha.return_value = "def456"

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state == PENDING
        assert entry.error is None

    @patch("coord.conflict_fix.httpx.post")
    @patch("coord.network.fetch_status")
    @patch("coord.config.load")
    @patch("coord.board_service.read_board")
    def test_redispatch_lazily_loads_board_and_config_when_caller_passed_none(
        self,
        mock_read_board: MagicMock,
        mock_load_config: MagicMock,
        mock_fetch_status: MagicMock,
        mock_post: MagicMock,
        coord_db,
    ) -> None:
        """#3871: `coord notify`'s "no marker" call site deliberately
        passes `board=None, config=None` to `on_conflict_fix_done` (it
        skips the eager load every OTHER marker arm there gets, to keep
        the overwhelming common case cheap). The redispatch helper must
        still work on that path by loading them itself, lazily, rather
        than silently giving up and parking on HUMAN_REQUIRED just
        because the caller didn't hand it a board."""
        from coord import merge_queue as mq
        from coord.network import StatusResult
        from coord.reconcile import _try_ordinary_escalation_after_head_unmoved

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mock_read_board.return_value = Board()
        mock_load_config.return_value = cfg
        mock_fetch_status.return_value = StatusResult(data={"assignments": []})
        mock_post.return_value = MagicMock(
            json=lambda: {"id": "ordinary-fix-3"},
            raise_for_status=lambda: None,
        )

        entry = mq.QueuedMerge(
            assignment_id="merge-1",
            repo_name="api",
            repo_github="acme/api",
            branch="issue-7-thing",
            target_branch="main",
            issue_number=7,
            issue_title="Do the thing",
            state=mq.CONFLICT,
            error="Merge conflict in foo.py",
        )

        # Spy on the dispatch the helper reaches for, delegating to the real
        # one, so the assertion can be about WHICH board/config it handed
        # over rather than about how many times the loaders fired. Call
        # counts are not a usable signal here: `coord.audit` and
        # `coord.state` each resolve `coord.config.load()` lazily on their
        # own during a dispatch, so the patched loader legitimately sees
        # several calls that have nothing to do with this helper.
        import coord.conflict_fix as cfx

        real_dispatch = cfx.dispatch_conflict_fix
        handed_over: list[tuple[object, object]] = []

        def _spy(entry_, board_, config_, **kwargs):  # type: ignore[no-untyped-def]
            handed_over.append((board_, config_))
            return real_dispatch(entry_, board_, config_, **kwargs)

        with patch.object(cfx, "dispatch_conflict_fix", _spy):
            fix = _try_ordinary_escalation_after_head_unmoved(
                entry, board=None, config=None, machine_name=None,
            )

        assert fix is not None
        # Exactly one dispatch, and it carried the lazily-loaded board and
        # config — not `None`, and not some other object the helper
        # conjured up.
        assert len(handed_over) == 1
        assert handed_over[0][0] is mock_read_board.return_value
        assert handed_over[0][1] is mock_load_config.return_value


# ── #4563: repeated no-op conflict-fix legs escalate instead of looping ─────


class TestConflictFixNoopStreakEscalation:
    """Acceptance: on a PR GitHub already reports mergeable, two
    consecutive head-unmoved conflict-fix completions stop relaunching a
    third conflict-fix and route to ci-fix (CI red) or a human escalation
    (CI not red) instead — through the real `on_conflict_fix_done`
    completion path, not just the standalone decision helpers."""

    @staticmethod
    def _noop_leg(assignment_id: str, head_sha: str, *, finished_at: float) -> Assignment:
        from coord.conflict_fix import DISPATCH_HEAD_SHA_PREFIX

        return Assignment(
            machine_name="laptop", repo_name="api", issue_number=7,
            issue_title="[conflict-fix] Do the thing",
            assignment_id=assignment_id, status="done",
            type="conflict-fix", review_of_assignment_id="merge-1",
            finished_at=finished_at,
            briefing=(
                "Reason: Merge conflict in foo.py\n\n"
                f"{DISPATCH_HEAD_SHA_PREFIX}{head_sha}"
            ),
        )

    @staticmethod
    def _queue_entry() -> None:
        from coord import merge_queue as mq
        from coord.merge_queue import CONFLICT, QueuedMerge

        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=CONFLICT,
                pr_number=42,
                error="Merge conflict in foo.py",
            ),
        ])

    @patch("coord.ci_fix.dispatch_ci_fix")
    @patch("coord.entry_truth._live_ci_state")
    @patch("coord.github_ops.check_pr_mergeable")
    @patch("coord.github_ops.get_branch_sha")
    def test_two_noop_legs_with_red_ci_dispatches_ci_fix(
        self,
        mock_get_branch_sha: MagicMock,
        mock_check_mergeable: MagicMock,
        mock_ci_state: MagicMock,
        mock_dispatch_ci_fix: MagicMock,
        coord_db,
    ) -> None:
        from coord import merge_queue as mq
        from coord.merge_queue import CONFLICT
        from coord.reconcile import on_conflict_fix_done
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        self._queue_entry()

        prior_fix = self._noop_leg("fix-0", "abc123", finished_at=50.0)
        record_dispatched_assignment(assignment=prior_fix, repo_github="acme/api")
        current_fix = self._noop_leg("fix-1", "abc123", finished_at=100.0)
        record_dispatched_assignment(assignment=current_fix, repo_github="acme/api")
        board = Board(completed=[prior_fix])

        # Neither leg ever moved the branch, and GitHub confirms the PR is
        # cleanly mergeable — both legs were no-ops, not real failures.
        mock_get_branch_sha.return_value = "abc123"
        mock_check_mergeable.return_value = True
        mock_ci_state.return_value = ("red", True)
        fake_ci_fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=7,
            issue_title="[ci-fix] Do the thing", assignment_id="ci-fix-1",
            status="running", type="work",
        )
        mock_dispatch_ci_fix.return_value = fake_ci_fix

        on_conflict_fix_done(
            parent_assignment_id="merge-1",
            fix_assignment_id="fix-1",
            machine_name="laptop",
            succeeded=True,
            board=board,
            config=cfg,
        )

        mock_dispatch_ci_fix.assert_called_once()
        entry = mq.load_queue()[0]
        assert entry.state == CONFLICT
        assert "ci-fix worker" in (entry.error or "")

    @patch("coord.entry_truth._live_ci_state")
    @patch("coord.github_ops.check_pr_mergeable")
    @patch("coord.github_ops.get_branch_sha")
    @patch("coord.github_ops.post_issue_comment")
    def test_two_noop_legs_with_green_ci_escalates_once(
        self,
        mock_post_comment: MagicMock,
        mock_get_branch_sha: MagicMock,
        mock_check_mergeable: MagicMock,
        mock_ci_state: MagicMock,
        coord_db,
    ) -> None:
        from coord import merge_queue as mq
        from coord.merge_queue import HUMAN_REQUIRED
        from coord.reconcile import on_conflict_fix_done
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        self._queue_entry()

        prior_fix = self._noop_leg("fix-0", "abc123", finished_at=50.0)
        record_dispatched_assignment(assignment=prior_fix, repo_github="acme/api")
        current_fix = self._noop_leg("fix-1", "abc123", finished_at=100.0)
        record_dispatched_assignment(assignment=current_fix, repo_github="acme/api")
        board = Board(completed=[prior_fix])

        mock_get_branch_sha.return_value = "abc123"
        mock_check_mergeable.return_value = True
        mock_ci_state.return_value = ("green", True)

        on_conflict_fix_done(
            parent_assignment_id="merge-1",
            fix_assignment_id="fix-1",
            machine_name="laptop",
            succeeded=True,
            board=board,
            config=cfg,
        )

        entry = mq.load_queue()[0]
        assert entry.state == HUMAN_REQUIRED
        assert "fix-1" in (entry.error or "")
        from coord.drive_queue import is_conflict_fix_noop_escalated_reason

        assert is_conflict_fix_noop_escalated_reason(entry.error)

    @patch("coord.github_ops.check_pr_mergeable")
    @patch("coord.github_ops.get_branch_sha")
    @patch("coord.conflict_fix.httpx.post")
    @patch("coord.network.fetch_status")
    def test_single_noop_leg_still_redispatches_ordinary_conflict_fix(
        self,
        mock_fetch_status: MagicMock,
        mock_post: MagicMock,
        mock_get_branch_sha: MagicMock,
        mock_check_mergeable: MagicMock,
        coord_db,
    ) -> None:
        """Below the ceiling (just one no-op so far), behaviour is
        unaffected — the existing #3871 ordinary redispatch still fires."""
        from coord import merge_queue as mq
        from coord.merge_queue import CONFLICT
        from coord.network import StatusResult
        from coord.reconcile import on_conflict_fix_done
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        self._queue_entry()
        current_fix = self._noop_leg("fix-1", "abc123", finished_at=100.0)
        record_dispatched_assignment(assignment=current_fix, repo_github="acme/api")
        board = Board()

        mock_get_branch_sha.return_value = "abc123"
        mock_check_mergeable.return_value = True
        mock_fetch_status.return_value = StatusResult(data={"assignments": []})
        mock_post.return_value = MagicMock(
            json=lambda: {"id": "ordinary-fix-2"},
            raise_for_status=lambda: None,
        )

        on_conflict_fix_done(
            parent_assignment_id="merge-1",
            fix_assignment_id="fix-1",
            machine_name="laptop",
            succeeded=True,
            board=board,
            config=cfg,
        )

        entry = mq.load_queue()[0]
        assert entry.state == CONFLICT
        assert "redispatched an ordinary conflict-fix" in (entry.error or "")

    @patch("coord.github_ops.get_branch_sha")
    def test_head_moved_resets_the_noop_streak(
        self, mock_get_branch_sha: MagicMock, coord_db,
    ) -> None:
        """Acceptance: a conflict-fix that moves the head is still
        progress and resets the no-op count — an earlier no-op leg on the
        same entry must not carry forward once the branch actually moves."""
        from coord import merge_queue as mq
        from coord.merge_queue import PENDING
        from coord.reconcile import on_conflict_fix_done
        from coord.state import record_dispatched_assignment

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        self._queue_entry()

        prior_fix = self._noop_leg("fix-0", "abc123", finished_at=50.0)
        record_dispatched_assignment(assignment=prior_fix, repo_github="acme/api")
        from coord.conflict_fix import DISPATCH_HEAD_SHA_PREFIX

        current_fix = Assignment(
            machine_name="laptop", repo_name="api", issue_number=7,
            issue_title="[conflict-fix] Do the thing",
            assignment_id="fix-1", status="done",
            type="conflict-fix", review_of_assignment_id="merge-1",
            finished_at=100.0,
            briefing=(
                "Reason: Merge conflict in foo.py\n\n"
                f"{DISPATCH_HEAD_SHA_PREFIX}abc123"
            ),
        )
        record_dispatched_assignment(assignment=current_fix, repo_github="acme/api")
        board = Board(completed=[prior_fix])

        # This leg's push landed — the live head has moved past the anchor.
        mock_get_branch_sha.return_value = "def456"

        on_conflict_fix_done(
            parent_assignment_id="merge-1",
            fix_assignment_id="fix-1",
            machine_name="laptop",
            succeeded=True,
            board=board,
            config=cfg,
        )

        entry = mq.load_queue()[0]
        assert entry.state == PENDING
        assert entry.error is None


# ── #3462: an already-upstream verdict must not be read as a genuine ────────
# content conflict ───────────────────────────────────────────────────────────


class TestReconcileConflictFixAlreadyUpstreamMarker:
    """Mirrors `TestReconcileConflictFixStaleRebaseMismatchMarker` above, but
    for the case where a stale-rebase worker finds the branch's content
    already fully present on the target (the same change landed via another
    issue, maybe with extra tests, #3462) — a patch-id mismatch that comes
    from the branch being SUPERSEDED, not from a real overlapping edit.

    This must land on HUMAN_REQUIRED with accurate "nothing to merge" text
    — never "genuine content conflict" — and must NEVER escalate to an
    ordinary conflict-fix dispatch (there is no conflict to mechanically
    resolve).
    """

    @patch("coord.github_ops.post_issue_comment")
    @patch("coord.network.fetch_status")
    @patch("coord.conflict_fix.httpx.post")
    @patch("coord.reconcile._query_agent")
    def test_already_upstream_lands_on_human_required_without_escalation(
        self,
        mock_query: MagicMock,
        mock_post: MagicMock,
        mock_fetch_status: MagicMock,
        mock_post_comment: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        from coord import merge_queue as mq
        from coord.conflict_fix import ALREADY_UPSTREAM_MARKER
        from coord.merge_queue import CONFLICT, HUMAN_REQUIRED, PENDING, QueuedMerge
        from coord.network import StatusResult

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=PENDING,
                error="CI stale: checks predate the current base",
            ),
        ])

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {ALREADY_UPSTREAM_MARKER} — merge-tree matches target, "
            "branch adds nothing\n"
        )

        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[stale-rebase] Do the thing",
                assignment_id="fix-1", status="running",
                type="conflict-fix", review_of_assignment_id="merge-1",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        mock_fetch_status.return_value = StatusResult(data={"assignments": []})

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state != PENDING
        assert entry.state != CONFLICT
        assert entry.state == HUMAN_REQUIRED
        assert "already present on" in (entry.error or "")
        assert "genuine content conflict" not in (entry.error or "")

        # Never dispatched an ordinary conflict-fix — nothing to resolve.
        mock_post.assert_not_called()

        # #3462 review: the posted GitHub comment itself — not just
        # `entry.error` — must not carry the generic "rebase and re-run
        # `coord merge`" closing sentence. That sentence directly
        # contradicts "nothing to merge; close the issue" in the same
        # paragraph, which is exactly the quadraui#1174 misdirection this
        # issue exists to fix.
        mock_post_comment.assert_called_once()
        posted_body = mock_post_comment.call_args.args[2]
        assert "already present on" in posted_body
        assert "genuine content conflict" not in posted_body
        assert "rebase the branch locally" not in posted_body
        assert "re-run `coord merge`" not in posted_body
        assert "close the issue" in posted_body

    @patch("coord.reconcile._query_agent")
    def test_already_upstream_marker_takes_priority_over_mismatch_marker(
        self, mock_query: MagicMock, tmp_path: Path, coord_db,
    ) -> None:
        """A log carrying BOTH markers (shouldn't happen per the briefing,
        but the detection order must be defensive) resolves to the
        already-upstream verdict, not the mismatch one — #3462 fix mandates
        checking `ALREADY_UPSTREAM_MARKER` first."""
        from coord import merge_queue as mq
        from coord.conflict_fix import (
            ALREADY_UPSTREAM_MARKER,
            STALE_REBASE_MISMATCH_MARKER,
        )
        from coord.merge_queue import CONFLICT, HUMAN_REQUIRED, PENDING, QueuedMerge

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=PENDING,
                error="CI stale: checks predate the current base",
            ),
        ])

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {ALREADY_UPSTREAM_MARKER} then also mentions "
            f"{STALE_REBASE_MISMATCH_MARKER} defensively\n"
        )

        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[stale-rebase] Do the thing",
                assignment_id="fix-1", status="running",
                type="conflict-fix", review_of_assignment_id="merge-1",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state != PENDING
        assert entry.state != CONFLICT
        assert entry.state == HUMAN_REQUIRED
        assert "already present on" in (entry.error or "")
        assert "genuine content conflict" not in (entry.error or "")


# ── #3522 review: a reword-commit worker's content-mismatch refusal must ───
# escalate to HUMAN_REQUIRED, not be read as a resolved reword ──────────────


class TestReconcileConflictFixRewordMismatchMarker:
    """Mirrors `TestReconcileConflictFixAlreadyUpstreamMarker` above, but for
    a reword-commit dispatch (`dispatch_conflict_fix(..., reword_commit=
    True)`, used for the `issue_resolution_closing_keyword_in_commit` merge
    gate, #3522). That worker's briefing tells it to stop and NOT push when
    its message-only rewrite turns out not to be content-preserving — a
    conflict marker during the rebase, or a patch-id/tree mismatch — and
    ends its turn with a `STUCK:` line carrying `REWORD_MISMATCH_MARKER`
    instead of pushing. Before this fix, nothing anywhere read that marker,
    so `reconcile()`'s "done" branch treated the clean exit as a resolved
    reword and reset the entry to PENDING, which just reproduced the
    identical `issue_resolution_closing_keyword_in_commit` refusal on the
    next `coord merge` attempt forever (the exact deadlock #3522 exists to
    close).

    Unlike `stale_rebase_mismatch`, this must NOT escalate to the ordinary
    conflict-fix path — that worker is authorized to touch content, which is
    exactly what this narrow, message-only dispatch was scoped to avoid.
    """

    @patch("coord.github_ops.post_issue_comment")
    @patch("coord.network.fetch_status")
    @patch("coord.conflict_fix.httpx.post")
    @patch("coord.reconcile._query_agent")
    def test_reword_mismatch_lands_on_human_required_without_escalation(
        self,
        mock_query: MagicMock,
        mock_post: MagicMock,
        mock_fetch_status: MagicMock,
        mock_post_comment: MagicMock,
        tmp_path: Path,
        coord_db,
    ) -> None:
        from coord import merge_queue as mq
        from coord.conflict_fix import REWORD_MISMATCH_MARKER
        from coord.merge_queue import CONFLICT, HUMAN_REQUIRED, PENDING, QueuedMerge
        from coord.network import StatusResult

        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[
                Machine(name="laptop", host="l", repos=["api"], repo_paths={"api": "/tmp/a"}),
            ],
        )
        mq.save_queue([
            QueuedMerge(
                assignment_id="merge-1",
                repo_name="api",
                repo_github="acme/api",
                branch="issue-7-thing",
                target_branch="main",
                issue_number=7,
                issue_title="Do the thing",
                state=PENDING,
                error=(
                    "a commit message on this branch contains a closing "
                    "keyword (Closes/Fixes/Resolves) for #7, but this PR is "
                    "marked `ISSUE_RESOLUTION: partial`"
                ),
            ),
        ])

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: reword started\n"
            f"STUCK: {REWORD_MISMATCH_MARKER} — patch-id before abc123, "
            "after def456 differ\n"
        )

        board = Board(active=[
            Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[reword-commit-fix] Do the thing",
                assignment_id="fix-1", status="running",
                type="conflict-fix", review_of_assignment_id="merge-1",
            ),
        ])
        mock_query.return_value = {
            "active": [],
            "completed": [{
                "id": "fix-1", "status": "done", "finished_at": 100.0,
                "log_path": str(log),
            }],
        }
        mock_fetch_status.return_value = StatusResult(data={"assignments": []})

        reconcile(board, cfg)

        entry = mq.load_queue()[0]
        assert entry.state != PENDING
        assert entry.state != CONFLICT
        assert entry.state == HUMAN_REQUIRED
        assert "reword-commit worker refused to push" in (entry.error or "")
        assert "patch-id before abc123, after def456 differ" in (entry.error or "")

        # Never dispatched an ordinary conflict-fix — this dispatch's narrow
        # message-only authorization doesn't cover a content mismatch.
        mock_post.assert_not_called()

        mock_post_comment.assert_called_once()
        posted_body = mock_post_comment.call_args.args[2]
        assert "reword-commit worker refused to push" in posted_body
        assert "Manual reword required" in posted_body
        assert f"Refs #{entry.issue_number}" in posted_body


# ── #4018: a pre-spawn agent failure (worktree setup, a dependency pull) ───
# must reach the board's `failure_reason` the same way a usage-limit kill or
# an API error already does, even though it is stamped onto a different
# field (`AgentAssignment.error`, not one of the `_reap`-only reasons).


class _RecordUpdateState:
    """Mirrors `tests/test_reconcile_usage_limit_done.py`'s `_Recorder`."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(
        self, *, assignment_id, terminal_status, branch, review_state,
        failure_reason=None, exit_code=None,
    ) -> None:
        self.calls.append(
            {
                "assignment_id": assignment_id,
                "terminal_status": terminal_status,
                "branch": branch,
                "failure_reason": failure_reason,
                "exit_code": exit_code,
            }
        )


def _setup_cfg() -> Config:
    return Config(
        repos=[Repo(name="cc", github="acme/cc")],
        machines=[Machine(name="precision", host="precision", repos=["cc"])],
    )


def _setup_board(aid: str = "presp00001", *, atype: str = "work") -> Board:
    return Board(
        repos=[Repo(name="cc", github="acme/cc")], machines=[],
        active=[
            Assignment(
                machine_name="precision", repo_name="cc",
                issue_number=4018, issue_title="pre-spawn failure",
                status="running", assignment_id=aid, type=atype,
            ),
        ],
    )


class TestPreSpawnFailureReachesFailureReason:
    def test_worktree_setup_failure_lands_in_failure_reason(self) -> None:
        """`AgentServer.assign`'s worktree-setup branch never spawns a
        worker, so none of the `_reap`-only reasons are ever set — the
        agent's own `error` field is the ONLY place this diagnostic lives."""
        rec = _RecordUpdateState()
        error = (
            "worktree setup failed: _setup_worktree: target_branch "
            "'issue-4018-x' was requested but origin/issue-4018-x could "
            "not be resolved"
        )
        out = reconcile_completed_assignments(
            _setup_cfg(),
            board=_setup_board(),
            agent_status_fn=lambda host: {"completed": [
                {"id": "presp00001", "status": "failed", "error": error},
            ]},
            update_state_fn=rec,
            capture_plan=False,
        )
        assert out[0]["to_status"] == "failed"
        assert len(rec.calls) == 1
        assert rec.calls[0]["failure_reason"] == error

    def test_a_more_specific_reason_still_wins_over_error(self) -> None:
        """`error` is the last-tried fallback — a `_reap`-stamped reason
        (here, a usage-limit kill) must still win when both are present,
        exactly like the other six reasons already in the chain."""
        rec = _RecordUpdateState()
        kill = "usage limit — resets 8:30pm (America/Chicago)"
        out = reconcile_completed_assignments(
            _setup_cfg(),
            board=_setup_board(),
            agent_status_fn=lambda host: {"completed": [
                {
                    "id": "presp00001", "status": "failed",
                    "usage_limit_reason": kill,
                    "error": "worktree setup failed: unrelated",
                },
            ]},
            update_state_fn=rec,
            capture_plan=False,
        )
        assert out[0]["to_status"] == "failed"
        assert rec.calls[0]["failure_reason"] == kill

    def test_record_usage_limit_reason_also_falls_back_to_error(self) -> None:
        """The `coord resume` write path (`_record_usage_limit_reason`)
        exercises the SAME fallback — it is the other producer of this
        column (see that function's docstring)."""
        from coord.state import load_board, save_board

        board = _setup_board(aid="presp00002")
        save_board(board)
        error = "pull failed for dep-repo: git pull --ff-only exited 1"
        _record_usage_limit_reason("presp00002", {"error": error})
        reloaded = load_board()
        updated = next(
            a for a in reloaded.active + reloaded.completed
            if a.assignment_id == "presp00002"
        )
        assert updated.failure_reason == error


class TestSmokeLegLostAgentStaysEnvironmental:
    def test_agent_restart_during_smoke_leg_does_not_record_a_work_failure(
        self, coord_db,
    ) -> None:
        """#4018 review: `error="agent restarted; subprocess lost"` (and
        every other `AgentAssignment.error` string — a worktree write
        check, a raw spawn `OSError`, the #3363 phantom-assignment sweep)
        is agent-authored bookkeeping prose describing a lost/never-spawned
        worker, never a worker's own verdict — `_reap` never ran, so
        `exit_code` stays `None` too. A `type="smoke"` leg dying this way
        (an ordinary `coord agent update` restart, not a code defect) must
        still take the #3705 silent/environmental path and clear the
        parent's `test_state` for a fresh re-dispatch, never record
        `test_state="failed"` and spend a bounded `coord fix` round on code
        that was never actually tested."""
        from coord.state import (  # noqa: PLC0415
            _record_dispatched_assignment_local,
            get_connection,
        )

        work = Assignment(
            assignment_id="w-4018-restart", machine_name="precision",
            repo_name="cc", issue_number=4018, issue_title="X", type="work",
            status="done", branch="issue-4018",
        )
        _record_dispatched_assignment_local(assignment=work, repo_github="acme/cc")

        board = Board(
            repos=[Repo(name="cc", github="acme/cc")], machines=[],
            active=[
                Assignment(
                    machine_name="precision", repo_name="cc",
                    issue_number=4018, issue_title="[smoke] X",
                    status="running", assignment_id="presp00003", type="smoke",
                    review_of_assignment_id="w-4018-restart",
                ),
            ],
        )
        rec = _RecordUpdateState()
        out = reconcile_completed_assignments(
            _setup_cfg(),
            board=board,
            agent_status_fn=lambda host: {"completed": [
                {
                    "id": "presp00003", "status": "failed",
                    "error": "agent restarted; subprocess lost",
                },
            ]},
            update_state_fn=rec,
            capture_plan=False,
        )
        assert out[0]["to_status"] == "failed"
        assert rec.calls[0]["failure_reason"] == "agent restarted; subprocess lost"

        row = get_connection().execute(
            "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
            ("w-4018-restart",),
        ).fetchone()
        assert row["test_state"] is None, (
            "an agent-lost smoke leg must clear the parent's test_state for "
            f"re-dispatch, never record a work failure — got {row['test_state']!r}"
        )
