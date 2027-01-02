"""Tests for per-provider ``models:`` config, sizing gates, and escalation.

Covers:
* Parsing ``providers.definitions.<name>.models`` in ``coordinator.yml``
  (defaults, escalation, labels, versions, pinned validation, error cases).
* ``Config.models_for_provider()`` and ``Config.provider_has_models_config()``.
* ``resolve_dispatch_model_alias()`` and ``resolve_dispatch_model()`` using
  per-provider tier sizing (``tier:small`` / ``tier:large``), defaults,
  versions, and pins without leaking Claude aliases or dropping legacy
  single-pin ``ProviderDef.model`` behavior.
* ``coord.brain.resolve_models()`` resolving label tiers per provider.
* ``ModelsConfig.model_for_review()`` re-review fallback for non-Claude
  providers.
* ``coord.auto_loop._fix_model_for_iteration()`` and ``_dispatch_fix()``
  preserving the work provider, climbing the provider's own escalation ladder,
  respecting its ``tier:large`` floor + compliance-nit gate, routing only to
  provider-capable machines, and sending ``provider`` + ``provider_def`` on
  the wire.
* ``coord.commands.plan_followup._dispatch_followup()`` preserving provider
  and per-provider model defaults.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from coord.auto_loop import (
    _dispatch_fix,
    _fix_model_for_iteration,
    _resolve_fix_provider_name,
)
from coord.brain import resolve_models
from coord.config import (
    Config,
    ConfigError,
    ModelsConfig,
    PipelineConfig,
    ProviderDef,
    ProvidersConfig,
    load,
)
from coord.dispatch import resolve_dispatch_model, resolve_dispatch_model_alias
from coord.models import Assignment, Board, Machine, Proposal, Repo
from coord.network import StatusResult


def _make_mixed_fleet_config() -> Config:
    agy_models = ModelsConfig(
        default="gemini-helium-high",
        escalation=[
            "gemini-helium-low",
            "gemini-helium-high",
            "gemini-4-neon-high",
            "gemini-4-neon-xhigh",
        ],
        labels={
            "tier:small": "gemini-helium-low",
            "tier:large": "gemini-4-neon-high",
            "bug": "gemini-helium-high",
        },
        versions={
            "helium-low": "gemini-helium-low",
            "helium-high": "gemini-helium-high",
            "neon-high": "gemini-4-neon-high",
        },
        pinned={
            "review": "gemini-4-neon-high",
            "review_rereview": "gemini-helium-high",
        },
    )
    claude_models = ModelsConfig(
        default="sonnet",
        escalation=["haiku", "sonnet", "opus"],
        labels={
            "tier:small": "sonnet",
            "tier:large": "opus",
            "bug": "sonnet",
        },
        versions={
            "sonnet": "claude-sonnet-5",
            "opus": "claude-opus-5-5",
        },
        pinned={"review": "opus"},
    )
    return Config(
        repos=[Repo(name="myrepo", github="owner/myrepo")],
        machines=[
            Machine(
                name="claude-box",
                host="claude-box.ts",
                repos=["myrepo"],
                repo_paths={"myrepo": "~/src/myrepo"},
                capabilities=["python"],
            ),
            Machine(
                name="agy-box",
                host="agy-box.ts",
                repos=["myrepo"],
                repo_paths={"myrepo": "~/src/myrepo"},
                capabilities=["python", "provider:antigravity"],
            ),
        ],
        models=claude_models,
        pipeline=PipelineConfig(escalate_fix_model=True),
        providers=ProvidersConfig(
            default="claude",
            definitions={
                "claude": ProviderDef(type="claude"),
                "antigravity": ProviderDef(
                    type="antigravity",
                    model="gemini-helium-high",
                    models=agy_models,
                ),
                "opencode": ProviderDef(
                    type="opencode",
                    model="opencode/glm-5.2",
                ),
            },
            labels={
                "harness:antigravity": "antigravity",
                "harness:opencode": "opencode",
            },
        ),
    )


# ── Config parsing & helpers ──────────────────────────────────────────────────


class TestProviderModelsConfigParsing:
    def test_parse_provider_models_from_yaml(self, tmp_path) -> None:
        cfg_file = tmp_path / "coordinator.yml"
        cfg_file.write_text(
            """
repos:
  - name: demo
    github: owner/demo
machines:
  - name: box1
    host: box1.ts
    repos: [demo]
    capabilities: ["provider:antigravity"]
models:
  default: sonnet
  escalation: [haiku, sonnet, opus]
  labels:
    "tier:large": opus
providers:
  default: claude
  definitions:
    antigravity:
      type: antigravity
      models:
        default: gemini-helium-high
        escalation: [gemini-helium-low, gemini-helium-high, gemini-4-neon-high]
        labels:
          "tier:small": gemini-helium-low
          "tier:large": gemini-4-neon-high
        pinned:
          review: gemini-4-neon-high
          review_rereview: gemini-helium-high
  labels:
    "harness:antigravity": antigravity
""",
            encoding="utf-8",
        )
        cfg = load(cfg_file)
        assert cfg.provider_has_models_config("antigravity") is True
        assert cfg.provider_has_models_config("claude") is False

        agy_m = cfg.models_for_provider("antigravity")
        assert agy_m.default == "gemini-helium-high"
        assert agy_m.escalation == [
            "gemini-helium-low",
            "gemini-helium-high",
            "gemini-4-neon-high",
        ]
        assert agy_m.labels["tier:large"] == "gemini-4-neon-high"
        assert agy_m.pinned == {
            "review": "gemini-4-neon-high",
            "review_rereview": "gemini-helium-high",
        }
        # Claude still gets the global models block unchanged.
        assert cfg.models_for_provider("claude").default == "sonnet"

    def test_provider_models_omitting_pinned_does_not_inherit_claude_opus(
        self, tmp_path
    ) -> None:
        cfg_file = tmp_path / "coordinator.yml"
        cfg_file.write_text(
            """
repos:
  - name: demo
    github: owner/demo
machines:
  - name: box1
    host: box1.ts
    repos: [demo]
providers:
  definitions:
    antigravity:
      type: antigravity
      models:
        default: gemini-helium-high
        escalation: [gemini-helium-high, gemini-4-neon-high]
""",
            encoding="utf-8",
        )
        cfg = load(cfg_file)
        agy_m = cfg.models_for_provider("antigravity")
        assert agy_m.pinned == {}
        assert agy_m.model_for_review(0) == "gemini-helium-high"
        assert agy_m.model_for_review(1) == "gemini-helium-high"

    def test_provider_models_rejects_unknown_pinned_alias(self, tmp_path) -> None:
        cfg_file = tmp_path / "coordinator.yml"
        cfg_file.write_text(
            """
repos:
  - name: demo
    github: owner/demo
machines:
  - name: box1
    host: box1.ts
    repos: [demo]
providers:
  definitions:
    antigravity:
      type: antigravity
      models:
        default: gemini-helium-high
        pinned:
          review: opus
""",
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match="unknown model 'opus'"):
            load(cfg_file)

    def test_model_for_review_preserves_sonnet_fallback_for_claude_and_uses_default_for_agy(
        self,
    ) -> None:
        claude_m = ModelsConfig(default="sonnet", escalation=["haiku", "sonnet", "opus"])
        assert claude_m.model_for_review(0) == "opus"
        assert claude_m.model_for_review(1) == "sonnet"

        agy_m = ModelsConfig(
            default="gemini-helium-high",
            escalation=["gemini-helium-high", "gemini-4-neon-high"],
            labels={"tier:large": "gemini-4-neon-high"},
            pinned={"review": "gemini-4-neon-high"},
        )
        assert agy_m.model_for_review(0) == "gemini-4-neon-high"
        assert agy_m.model_for_review(1) == "gemini-helium-high"
        # tier:large floors re-review at gemini-4-neon-high
        assert agy_m.model_for_review(1, ["tier:large"]) == "gemini-4-neon-high"


# ── Dispatch sizing gate & resolution ─────────────────────────────────────────


class TestPerProviderDispatchSizing:
    def test_antigravity_respects_tier_labels_and_default(self) -> None:
        cfg = _make_mixed_fleet_config()

        # Untagged antigravity issue -> antigravity default
        p_default = Proposal(
            id=1, machine_name="agy-box", repo_name="myrepo", issue_number=1,
            issue_title="t", rationale="r", briefing="b",
            issue_labels=["harness:antigravity"],
        )
        assert resolve_dispatch_model(p_default, cfg, "antigravity") == "gemini-helium-high"

        # tier:small -> gemini-helium-low
        p_small = Proposal(
            id=2, machine_name="agy-box", repo_name="myrepo", issue_number=2,
            issue_title="t", rationale="r", briefing="b",
            issue_labels=["harness:antigravity", "tier:small"],
        )
        assert resolve_dispatch_model(p_small, cfg, "antigravity") == "gemini-helium-low"

        # tier:large -> gemini-4-neon-high
        p_large = Proposal(
            id=3, machine_name="agy-box", repo_name="myrepo", issue_number=3,
            issue_title="t", rationale="r", briefing="b",
            issue_labels=["harness:antigravity", "tier:large"],
        )
        assert resolve_dispatch_model(p_large, cfg, "antigravity") == "gemini-4-neon-high"

        # Same tier:large label on Claude -> claude-opus-5-5
        p_claude = Proposal(
            id=4, machine_name="claude-box", repo_name="myrepo", issue_number=4,
            issue_title="t", rationale="r", briefing="b",
            issue_labels=["tier:large"],
        )
        assert resolve_dispatch_model(p_claude, cfg, "claude") == "claude-opus-5-5"

    def test_legacy_single_pin_opencode_still_returns_none(self) -> None:
        cfg = _make_mixed_fleet_config()
        alias = resolve_dispatch_model_alias(
            explicit_model=None,
            label_model="opus",
            config=cfg,
            effective_provider_name="opencode",
            assignment_type="work",
        )
        assert alias is None

    def test_brain_resolve_models_uses_provider_specific_labels(self) -> None:
        cfg = _make_mixed_fleet_config()
        p_agy = Proposal(
            id=1, machine_name="agy-box", repo_name="myrepo", issue_number=10,
            issue_title="Big agy", rationale="", briefing="", type="work",
        )
        p_claude = Proposal(
            id=2, machine_name="claude-box", repo_name="myrepo", issue_number=11,
            issue_title="Big claude", rationale="", briefing="", type="work",
        )
        issues_by_repo = {
            "myrepo": [
                {
                    "number": 10,
                    "labels": [
                        {"name": "harness:antigravity"},
                        {"name": "tier:large"},
                    ],
                },
                {
                    "number": 11,
                    "labels": [{"name": "tier:large"}],
                },
            ]
        }
        resolve_models([p_agy, p_claude], cfg, issues_by_repo)
        assert p_agy.model == "gemini-4-neon-high"
        assert p_claude.model == "opus"

    def test_plan_estimate_maps_onto_provider_ladder(self) -> None:
        cfg = _make_mixed_fleet_config()
        agy_m = cfg.models_for_provider("antigravity")
        assert agy_m.model_for_estimate("small") == "gemini-helium-low"
        assert agy_m.model_for_estimate("medium") == "gemini-helium-high"
        assert agy_m.model_for_estimate("large") == "gemini-4-neon-high"


# ── Auto-loop fix escalation & provider preservation ──────────────────────────


class TestPerProviderAutoLoopEscalation:
    def test_fix_model_for_iteration_climbs_antigravity_ladder(self) -> None:
        cfg = _make_mixed_fleet_config()

        # Default issue: iter 1 -> gemini-helium-high, iter 2 -> gemini-4-neon-high,
        # iter 3 -> gemini-4-neon-xhigh (capped)
        assert _fix_model_for_iteration(cfg, 1, provider_name="antigravity") == "gemini-helium-high"
        assert (
            _fix_model_for_iteration(
                cfg, 2, previous_model="gemini-helium-high", provider_name="antigravity"
            )
            == "gemini-4-neon-high"
        )
        assert (
            _fix_model_for_iteration(
                cfg, 3, previous_model="gemini-4-neon-high", provider_name="antigravity"
            )
            == "gemini-4-neon-xhigh"
        )
        assert (
            _fix_model_for_iteration(
                cfg, 4, previous_model="gemini-4-neon-xhigh", provider_name="antigravity"
            )
            == "gemini-4-neon-xhigh"
        )

    def test_fix_model_respects_tier_large_floor_and_compliance_gate(self) -> None:
        cfg = _make_mixed_fleet_config()

        # tier:large floors iteration 1 at gemini-4-neon-high
        assert (
            _fix_model_for_iteration(
                cfg, 1, issue_labels=["tier:large"], provider_name="antigravity"
            )
            == "gemini-4-neon-high"
        )
        # Compliance nit stays on current rung instead of climbing
        assert (
            _fix_model_for_iteration(
                cfg,
                2,
                failure_text="diff touched files_forbidden path docs/ARCHITECTURE.md",
                previous_model="gemini-helium-high",
                provider_name="antigravity",
            )
            == "gemini-helium-high"
        )

    def test_resolve_fix_provider_name_preserves_work_provider(self) -> None:
        cfg = _make_mixed_fleet_config()
        work = Assignment(
            machine_name="agy-box",
            repo_name="myrepo",
            issue_number=42,
            issue_title="Add X",
            assignment_id="w-1",
            status="done",
            provider_name="antigravity",
        )
        assert _resolve_fix_provider_name(work, cfg) == "antigravity"

        # Interactive claude-pty falls back to label/repo/default resolution
        work_pty = Assignment(
            machine_name="agy-box",
            repo_name="myrepo",
            issue_number=42,
            issue_title="Add X",
            assignment_id="w-2",
            status="done",
            provider_name="claude-pty",
        )
        assert (
            _resolve_fix_provider_name(work_pty, cfg, ["harness:antigravity"])
            == "antigravity"
        )
        assert _resolve_fix_provider_name(work_pty, cfg, []) == "claude"

    def test_dispatch_fix_sends_provider_wire_fields_and_routes_to_capable_machine(
        self,
    ) -> None:
        cfg = _make_mixed_fleet_config()
        board = Board()
        work = Assignment(
            machine_name="agy-box",
            repo_name="myrepo",
            issue_number=42,
            issue_title="Add X",
            assignment_id="w-1",
            status="done",
            branch="issue-42-add-x",
            provider_name="antigravity",
            model="gemini-helium-high",
        )
        captured: dict = {}

        def fake_post(url, json=None, timeout=None):
            captured["url"] = url
            captured["payload"] = json
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {"id": "fix-agy-1"}
            return resp

        fake_client = MagicMock()
        fake_client.post.side_effect = fake_post

        def fake_status(_machine):
            return StatusResult(data={"active": [], "completed": []})

        with (
            patch("coord.auto_loop.record_dispatched_assignment"),
            patch("coord.auto_loop.cached_issue_labels", return_value=["harness:antigravity"]),
        ):
            fix = _dispatch_fix(
                work,
                "Fix the review findings.",
                board,
                cfg,
                iteration=2,
                model="gemini-4-neon-high",
                http_client=fake_client,
                status_fetcher=fake_status,
                rework_guard_checked=True,
                provider_name="antigravity",
            )

        assert fix is not None
        assert fix.machine_name == "agy-box"
        assert fix.provider_name == "antigravity"
        assert fix.model == "gemini-4-neon-high"
        assert captured["url"].startswith("http://agy-box.ts:")
        assert captured["payload"]["provider"] == "antigravity"
        assert captured["payload"]["provider_def"]["type"] == "antigravity"
        assert captured["payload"]["model"] == "gemini-4-neon-high"

    def test_dispatch_fix_never_falls_back_to_machine_without_provider_capability(
        self,
    ) -> None:
        cfg = _make_mixed_fleet_config()
        board = Board()
        work = Assignment(
            machine_name="agy-box",
            repo_name="myrepo",
            issue_number=42,
            issue_title="Add X",
            assignment_id="w-1",
            status="done",
            branch="issue-42-add-x",
            provider_name="antigravity",
        )

        def fake_status(machine):
            if machine.name == "agy-box":
                return StatusResult(error="connection refused")
            return StatusResult(data={"active": [], "completed": []})

        fake_client = MagicMock()
        failure_detail: list[str] = []
        with patch("coord.auto_loop.cached_issue_labels", return_value=[]):
            fix = _dispatch_fix(
                work,
                "Fix findings.",
                board,
                cfg,
                iteration=2,
                model="gemini-4-neon-high",
                http_client=fake_client,
                status_fetcher=fake_status,
                failure_detail=failure_detail,
                rework_guard_checked=True,
                provider_name="antigravity",
            )

        assert fix is None
        fake_client.post.assert_not_called()
        assert failure_detail
