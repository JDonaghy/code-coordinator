"""Tests for #4242 — Phase 2 of the #4220 workflow-mode trial:
``coord.preflight_size.choose_work_mode`` picks a `type="work"` leg's mode
from the free size heuristic (and a pace veto), not JUST from labels, and
``coord.dispatch`` wires that decision onto the wire payload + audit log.

- ``choose_work_mode`` — the pure decision, every rung (labels, `coord:
  single`, no-threshold default, the size band, the pace veto).
- ``coord.config`` — the new ``preflight_guard.<repo>.workflow_threshold``
  knob (parse, round-trip, ``<= 0`` rejected).
- Black-box: a `CliRunner` run of `coord assign` against a fake agent (the
  HTTP POST stubbed) proves the wire payload and the `work_mode_chosen`
  audit row both reflect the SAME decision end-to-end.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from coord.agent import TRANCHE_LEG_LABEL, ULTRACODE_LABEL, WORKFLOW_LEG_LABEL
from coord.cli import main
from coord.config import ConfigError, PreflightGuardRepoConfig, load
from coord.preflight_size import (
    COORD_SINGLE_LABEL,
    SizeScore,
    WorkModeDecision,
    choose_work_mode,
)


def _score(total: float, *, triage_worthy: bool, threshold: float = 4.0) -> SizeScore:
    return SizeScore(
        total=total, threshold=threshold, triage_worthy=triage_worthy,
        signals=(), reason="test score",
    )


class _FakePace:
    def __init__(self, *, allow: bool, status: str = "ahead") -> None:
        self.allow_tranche_or_workflow = allow
        self.status = status


# ── choose_work_mode: the size band ─────────────────────────────────────────


class TestChooseWorkModeSizeBand:
    def test_score_below_threshold_is_single(self) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[],
            score=_score(1.0, triage_worthy=False), triage_cleared=False,
            pace=None, workflow_threshold=3.0,
        )
        assert decision.mode == "single"

    def test_score_in_band_below_triage_threshold_is_workflow(self) -> None:
        # [workflow_threshold, triage_threshold) — triage_worthy is False.
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[],
            score=_score(3.0, triage_worthy=False), triage_cleared=False,
            pace=None, workflow_threshold=3.0,
        )
        assert decision == WorkModeDecision("workflow", "preflight:size=3")

    def test_triage_worthy_and_not_cleared_is_single(self) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[],
            score=_score(5.0, triage_worthy=True), triage_cleared=False,
            pace=None, workflow_threshold=3.0,
        )
        assert decision.mode == "single"

    def test_triage_cleared_at_or_above_workflow_threshold_is_workflow(self) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[],
            score=_score(5.0, triage_worthy=True), triage_cleared=True,
            pace=None, workflow_threshold=3.0,
        )
        assert decision.mode == "workflow"

    def test_empty_band_triage_cleared_still_reaches_workflow(self) -> None:
        """triage_threshold=1.0, workflow_threshold=3.0: the below-triage
        half of the band is empty (every score >= 3.0 is already
        triage_worthy against a 1.0 triage threshold) — only a
        triage-cleared issue can still reach workflow mode. This is the
        exact claude-coordinator shape from the issue (#4242)."""
        score = _score(3.0, triage_worthy=True, threshold=1.0)
        cleared = choose_work_mode(
            proposal_type="work", issue_labels=[], score=score,
            triage_cleared=True, pace=None, workflow_threshold=3.0,
        )
        assert cleared.mode == "workflow"

        uncleared = choose_work_mode(
            proposal_type="work", issue_labels=[], score=score,
            triage_cleared=False, pace=None, workflow_threshold=3.0,
        )
        assert uncleared.mode == "single"


# ── choose_work_mode: labels ────────────────────────────────────────────────


class TestChooseWorkModeLabels:
    def test_coord_single_overrides_an_in_band_score(self) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[COORD_SINGLE_LABEL],
            score=_score(10.0, triage_worthy=False), triage_cleared=False,
            pace=None, workflow_threshold=1.0,
        )
        assert decision == WorkModeDecision("single", "label:coord:single")

    @pytest.mark.parametrize("label", [WORKFLOW_LEG_LABEL, ULTRACODE_LABEL, TRANCHE_LEG_LABEL])
    def test_workflow_labels_override_a_low_score_and_a_pace_veto(self, label: str) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[label],
            score=_score(0.0, triage_worthy=False), triage_cleared=False,
            pace=_FakePace(allow=False), workflow_threshold=3.0,
        )
        assert decision.mode == "workflow"
        assert decision.reason == f"label:{label}"

    def test_both_label_kinds_together_give_workflow_with_conflict_reason(self) -> None:
        decision = choose_work_mode(
            proposal_type="work",
            issue_labels=[WORKFLOW_LEG_LABEL, COORD_SINGLE_LABEL],
            score=_score(0.0, triage_worthy=False), triage_cleared=False,
            pace=None, workflow_threshold=None,
        )
        assert decision.mode == "workflow"
        assert decision.reason == f"label-conflict:{WORKFLOW_LEG_LABEL}"

    def test_non_work_proposal_never_takes_a_workflow_label(self) -> None:
        decision = choose_work_mode(
            proposal_type="review", issue_labels=[WORKFLOW_LEG_LABEL],
            score=None, triage_cleared=False, pace=None, workflow_threshold=None,
        )
        assert decision.mode == "single"


# ── choose_work_mode: pace ───────────────────────────────────────────────────


class TestChooseWorkModePace:
    def test_pace_veto_keeps_an_in_band_unlabelled_leg_single(self) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[],
            score=_score(3.0, triage_worthy=False), triage_cleared=False,
            pace=_FakePace(allow=False, status="ahead"), workflow_threshold=3.0,
        )
        assert decision == WorkModeDecision("single", "pace:ahead")

    def test_pace_allow_true_lets_an_in_band_leg_through(self) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[],
            score=_score(3.0, triage_worthy=False), triage_cleared=False,
            pace=_FakePace(allow=True, status="behind"), workflow_threshold=3.0,
        )
        assert decision.mode == "workflow"

    def test_pace_never_promotes_a_below_band_score(self) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[],
            score=_score(0.0, triage_worthy=False), triage_cleared=False,
            pace=_FakePace(allow=True, status="behind"), workflow_threshold=3.0,
        )
        assert decision.mode == "single"


# ── choose_work_mode: defaults ───────────────────────────────────────────────


class TestChooseWorkModeDefaults:
    def test_no_workflow_threshold_is_single_default(self) -> None:
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[],
            score=_score(100.0, triage_worthy=True), triage_cleared=True,
            pace=None, workflow_threshold=None,
        )
        assert decision == WorkModeDecision("single", "default")

    def test_no_score_is_single_default(self) -> None:
        # The guard never reached the scorer (e.g. non-"work" proposal, or
        # the guard disabled for this repo) — `enforce_preflight_guard`
        # reports `score=None` for exactly this shape.
        decision = choose_work_mode(
            proposal_type="work", issue_labels=[], score=None,
            triage_cleared=False, pace=None, workflow_threshold=3.0,
        )
        assert decision == WorkModeDecision("single", "default")


# ── coord.config: preflight_guard.<repo>.workflow_threshold ────────────────


_CONFIG_BASE = """\
repos:
  - name: api
    github: acme/api
machines:
  - name: laptop
    host: laptop.tail
    repos: [api]
"""


class TestWorkflowThresholdConfig:
    def test_absent_is_none(self, tmp_path: Path) -> None:
        p = tmp_path / "coordinator.yml"
        p.write_text(_CONFIG_BASE + "preflight_guard:\n  api:\n    enabled: true\n")
        cfg = load(p)
        assert cfg.preflight_guard.for_repo("api").workflow_threshold is None

    def test_round_trips(self, tmp_path: Path) -> None:
        p = tmp_path / "coordinator.yml"
        p.write_text(
            _CONFIG_BASE
            + "preflight_guard:\n  api:\n    enabled: true\n    workflow_threshold: 2.5\n"
        )
        cfg = load(p)
        assert cfg.preflight_guard.for_repo("api").workflow_threshold == 2.5

    def test_non_number_is_rejected(self, tmp_path: Path) -> None:
        p = tmp_path / "coordinator.yml"
        p.write_text(
            _CONFIG_BASE
            + "preflight_guard:\n  api:\n    enabled: true\n    workflow_threshold: nope\n"
        )
        with pytest.raises(ConfigError, match="workflow_threshold"):
            load(p)

    def test_zero_is_rejected(self, tmp_path: Path) -> None:
        p = tmp_path / "coordinator.yml"
        p.write_text(
            _CONFIG_BASE
            + "preflight_guard:\n  api:\n    enabled: true\n    workflow_threshold: 0\n"
        )
        with pytest.raises(ConfigError, match="workflow_threshold"):
            load(p)

    def test_negative_is_rejected(self, tmp_path: Path) -> None:
        p = tmp_path / "coordinator.yml"
        p.write_text(
            _CONFIG_BASE
            + "preflight_guard:\n  api:\n    enabled: true\n    workflow_threshold: -1\n"
        )
        with pytest.raises(ConfigError, match="workflow_threshold"):
            load(p)

    def test_default_dataclass_value_is_none(self) -> None:
        assert PreflightGuardRepoConfig().workflow_threshold is None


# ── black-box: coord assign end-to-end against a fake agent ────────────────


CONFIG_YAML_WORKFLOW_THRESHOLD = """\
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
preflight_guard:
  api:
    enabled: true
    workflow_threshold: 1.0
"""

# 3 declared files => `files_some` (default threshold 3) trips for +1.0
# point and nothing else does — `score.total == 1.0`, below the default
# `triage_threshold` (4.0) so never triage_worthy, and exactly at
# `workflow_threshold` (1.0) above => in-band, unlabelled, no pace
# configured => `choose_work_mode` picks "workflow".
ISSUE_BODY_IN_BAND = """\
A change touching a few files.

## Files

- coord/a.py
- coord/b.py
- coord/c.py

## Acceptance

- [ ] it works
"""

# No declared files, no checklist, short body => `score.total == 0.0`,
# below `workflow_threshold` (1.0) => `choose_work_mode` picks "single".
ISSUE_BODY_BELOW_BAND = "A one-line trivial fix."


@pytest.fixture
def config_file_workflow_threshold(tmp_path: Path) -> Path:
    p = tmp_path / "coordinator.yml"
    p.write_text(CONFIG_YAML_WORKFLOW_THRESHOLD)
    return p


class TestAssignBlackBoxWorkModeChoice:
    """#4242 black-box: `coord assign` end-to-end through the real
    `coord.dispatch.dispatch()` — only the HTTP boundary
    (`coord.dispatch.httpx.post`) and the GitHub issue read are stubbed, so
    `choose_work_mode`'s decision genuinely drives the wire payload and the
    `work_mode_chosen` audit row, not a second, independently-asserted copy
    of it.
    """

    def _invoke_assign(self, config_file: Path, issue_body: str, post_mock):
        with patch(
            "coord.github_ops.get_issue",
            return_value={"title": "t", "body": issue_body, "labels": [], "state": "OPEN"},
        ), \
             patch("coord.github_ops.post_issue_comment"), \
             patch("coord.github_ops.check_branch_exists", return_value=False), \
             patch("coord.claim.find_work_claim", return_value=None), \
             patch("coord.dispatch.httpx.post", post_mock):
            return CliRunner().invoke(
                main,
                [
                    "assign", "laptop", "api", "7",
                    "--config", str(config_file),
                    "--skip-freshness",
                ],
            )

    def test_in_band_issue_gets_workflow_true_on_the_wire(
        self, config_file_workflow_threshold: Path, coord_db,
    ) -> None:
        import httpx as _httpx

        captured: dict = {}

        def _fake_post(url, json=None, **kwargs):
            captured["payload"] = json
            return _httpx.Response(
                200, json={"id": "wf-1"},
                request=_httpx.Request("POST", url),
            )

        result = self._invoke_assign(
            config_file_workflow_threshold, ISSUE_BODY_IN_BAND, _fake_post,
        )
        assert result.exit_code == 0, result.output
        assert captured["payload"]["workflow"] is True

        result = CliRunner().invoke(main, ["audit", "--type", "work_mode_chosen", "--issue", "7"])
        assert result.exit_code == 0, result.output
        assert "preflight:size=1" in result.output

    def test_below_band_issue_has_no_workflow_key(
        self, config_file_workflow_threshold: Path, coord_db,
    ) -> None:
        import httpx as _httpx

        captured: dict = {}

        def _fake_post(url, json=None, **kwargs):
            captured["payload"] = json
            return _httpx.Response(
                200, json={"id": "single-1"},
                request=_httpx.Request("POST", url),
            )

        result = self._invoke_assign(
            config_file_workflow_threshold, ISSUE_BODY_BELOW_BAND, _fake_post,
        )
        assert result.exit_code == 0, result.output
        assert "workflow" not in captured["payload"]
