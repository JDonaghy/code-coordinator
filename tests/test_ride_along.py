"""Tests for ride-along (a) — the pure candidate-selection half of #4243
(Part 6 of #4220, Phase 2 of the workflow-mode trial): bundling same-epic
siblings into one workflow-mode Work leg.

Covers `coord.preflight_size.propose_ride_along` /
`render_ride_along_advisory`, and the `repos[].ride_along` config knobs
(`coord.config._parse_ride_along_repo_config`, `coord.models.
RideAlongRepoConfig`). Part 7 wires dispatch/queue — out of scope here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coord.config import ConfigError, _parse_ride_along_repo_config, load
from coord.models import RideAlongRepoConfig
from coord.preflight_size import (
    DEFAULT_THRESHOLDS,
    RideAlongMember,
    RideAlongProposal,
    SiblingIssue,
    propose_ride_along,
    render_ride_along_advisory,
)


def _files_body(*files: str) -> str:
    lines = ["Some prose.", "", "## Files", ""]
    lines.extend(f"- {f}" for f in files)
    return "\n".join(lines)


def _propose(**overrides):
    kwargs = dict(
        repo_name="api",
        anchor_issue_number=901,
        anchor_issue_title="Anchor",
        anchor_body=_files_body("a.py"),
        tracking_issue_number=900,
        tracking_issue_title="Epic",
        tracking_issue_body="## Work order\n- #901\n- #902\n",
        siblings={902: SiblingIssue(902, title="Rider", body=_files_body("a.py"))},
        enabled=True,
        anchor_is_workflow=True,
        size_budget=100.0,
        thresholds=DEFAULT_THRESHOLDS,
    )
    kwargs.update(overrides)
    return propose_ride_along(**kwargs)


# ── candidate selection ──────────────────────────────────────────────────────


class TestAfterChain:
    def test_picks_an_after_chain_in_dependency_order(self) -> None:
        proposal = _propose(
            tracking_issue_body="## Work order\n- #901\n- #902 {after: #901}\n",
            siblings={902: SiblingIssue(902, title="Rider", body=_files_body("b.py"))},
        )
        assert proposal is not None
        assert [r.issue_number for r in proposal.riders] == [902]
        assert proposal.riders[0].reason == "after #901"
        assert proposal.ordered_issue_numbers == (901, 902)

    def test_orders_a_rider_the_anchor_depends_on_before_the_anchor(self) -> None:
        proposal = _propose(
            anchor_issue_number=902,
            anchor_issue_title="Anchor",
            tracking_issue_body="## Work order\n- #901\n- #902 {after: #901}\n",
            siblings={901: SiblingIssue(901, title="Rider", body=_files_body("b.py"))},
        )
        assert proposal is not None
        assert [r.issue_number for r in proposal.riders] == [901]
        # The anchor (#902) depends on the rider (#901), so #901 must come
        # first even though it was discovered walking FROM the anchor.
        assert proposal.ordered_issue_numbers == (901, 902)


class TestGroupPeers:
    def test_picks_a_group_pair(self) -> None:
        proposal = _propose(
            tracking_issue_body="## Work order\n- #901 {group: g}\n- #902 {group: g}\n",
            siblings={902: SiblingIssue(902, title="Rider", body=_files_body("b.py"))},
        )
        assert proposal is not None
        assert [r.issue_number for r in proposal.riders] == [902]
        assert proposal.riders[0].reason == "group g"


class TestFileOverlapOnly:
    def test_picks_a_file_overlap_only_sibling_with_no_adjacency(self) -> None:
        proposal = _propose(
            tracking_issue_body="## Work order\n- #901\n- #905\n",
            siblings={905: SiblingIssue(905, title="Rider", body=_files_body("a.py"))},
        )
        assert proposal is not None
        assert [r.issue_number for r in proposal.riders] == [905]
        assert proposal.riders[0].reason == "files: a.py"

    def test_disjoint_unadjacent_sibling_never_qualifies(self) -> None:
        proposal = _propose(
            tracking_issue_body="## Work order\n- #901\n- #905\n",
            siblings={905: SiblingIssue(905, title="Rider", body=_files_body("z.py"))},
        )
        assert proposal is None


class TestSkipsUnavailableOrForeignSiblings:
    def _epic(self) -> str:
        return "## Work order\n- #901 {group: g}\n- #902 {group: g}\n"

    def test_skips_claimed_sibling(self) -> None:
        proposal = _propose(
            tracking_issue_body=self._epic(),
            siblings={902: SiblingIssue(902, title="Rider", body=_files_body("a.py"), claimed=True)},
        )
        assert proposal is None

    def test_skips_queued_sibling(self) -> None:
        proposal = _propose(
            tracking_issue_body=self._epic(),
            siblings={902: SiblingIssue(902, title="Rider", body=_files_body("a.py"), queued=True)},
        )
        assert proposal is None

    def test_skips_in_other_tranche_sibling(self) -> None:
        proposal = _propose(
            tracking_issue_body=self._epic(),
            siblings={
                902: SiblingIssue(
                    902, title="Rider", body=_files_body("a.py"), in_other_tranche=True
                )
            },
        )
        assert proposal is None

    def test_skips_closed_sibling(self) -> None:
        proposal = _propose(
            tracking_issue_body=self._epic(),
            siblings={902: SiblingIssue(902, title="Rider", body=_files_body("a.py"), open=False)},
        )
        assert proposal is None

    def test_skips_a_sibling_not_in_the_work_order(self) -> None:
        # #905 is present in `siblings` (so it would otherwise qualify on
        # file overlap) but never declared as a node of #900's work order
        # at all -- it belongs to a different epic.
        proposal = _propose(
            tracking_issue_body="## Work order\n- #901\n- #902 {group: g}\n",
            siblings={905: SiblingIssue(905, title="Foreign", body=_files_body("a.py"))},
        )
        assert proposal is None


class TestBudgetAndMemberCap:
    def _epic(self) -> str:
        return (
            "## Work order\n"
            "- #901 {group: g}\n"
            "- #902 {group: g}\n"
            "- #903 {group: g}\n"
        )

    def _siblings(self):
        # Distinct file names on each rider -- `score_issue_size` counts
        # DISTINCT declared files across the joined bodies, so a budget
        # test needs the file count to actually grow as riders are added,
        # not collapse via dedup against a shared path.
        return {
            902: SiblingIssue(902, title="Rider 2", body=_files_body("b.py")),
            903: SiblingIssue(903, title="Rider 3", body=_files_body("c.py")),
        }

    def test_stops_at_max_members(self) -> None:
        proposal = _propose(
            tracking_issue_body=self._epic(),
            siblings=self._siblings(),
            max_members=1,
        )
        assert proposal is not None
        assert [r.issue_number for r in proposal.riders] == [902]

    def test_stops_at_size_budget_first_crossing_candidate(self) -> None:
        # The first candidate alone pushes the declared-file count to the
        # "some files" threshold (4 distinct files >= files_some=3) --
        # the walk must stop AT that candidate, not skip past it leaving
        # zero riders un-added.
        proposal = _propose(
            anchor_body=_files_body("a.py"),
            tracking_issue_body=self._epic(),
            siblings={
                902: SiblingIssue(
                    902, title="Rider 2", body=_files_body("x.py", "y.py", "z.py")
                ),
                903: SiblingIssue(903, title="Rider 3", body=_files_body("c.py")),
            },
            size_budget=0.5,
        )
        assert proposal is None

    def test_budget_allows_first_but_stops_before_second(self) -> None:
        from coord.preflight_size import score_issue_size

        anchor_body = _files_body("a.py")
        siblings = self._siblings()
        one_rider_score = score_issue_size(
            body="\n\n".join([anchor_body, siblings[902].body]),
            thresholds=DEFAULT_THRESHOLDS,
        ).total
        proposal = _propose(
            anchor_body=anchor_body,
            tracking_issue_body=self._epic(),
            siblings=siblings,
            size_budget=one_rider_score + 0.001,
        )
        assert proposal is not None
        assert [r.issue_number for r in proposal.riders] == [902]


class TestReturnsNone:
    def test_enabled_false(self) -> None:
        assert _propose(enabled=False) is None

    def test_anchor_is_workflow_false(self) -> None:
        assert _propose(anchor_is_workflow=False) is None

    def test_unparseable_work_order(self) -> None:
        # #901 declares after:#999, but #999 is never itself declared in
        # the block -- WorkOrderError.
        assert _propose(tracking_issue_body="## Work order\n- #901 {after: #999}\n") is None

    def test_no_work_order_at_all(self) -> None:
        assert _propose(tracking_issue_body="just prose, no work order heading") is None

    def test_anchor_not_a_node(self) -> None:
        assert (
            _propose(tracking_issue_body="## Work order\n- #555\n- #556\n") is None
        )

    def test_no_sibling_qualifies(self) -> None:
        assert _propose(siblings={}) is None


# ── render_ride_along_advisory ──────────────────────────────────────────────


class TestRenderRideAlongAdvisory:
    def test_names_every_rider_with_reason_and_combined_score(self) -> None:
        proposal = _propose(
            tracking_issue_body=(
                "## Work order\n"
                "- #901 {group: g}\n"
                "- #902 {group: g, after: #901}\n"
                "- #905\n"
            ),
            siblings={
                902: SiblingIssue(902, title="After rider", body=_files_body("b.py")),
                905: SiblingIssue(905, title="File rider", body=_files_body("a.py")),
            },
        )
        assert proposal is not None
        text = render_ride_along_advisory(proposal)
        assert "#901" in text
        for rider in proposal.riders:
            assert f"#{rider.issue_number}" in text
            assert rider.reason in text
        assert f"{proposal.combined_score:g}" in text


# ── repos[].ride_along config (#4243) ───────────────────────────────────────


def test_parse_ride_along_repo_config_none_returns_default() -> None:
    cfg = _parse_ride_along_repo_config(None, 0)
    assert cfg.enabled is False
    assert cfg.max_members == 3
    assert cfg.max_combined_score is None


def test_ride_along_absent_from_yaml_gives_defaults(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    assert cfg.repo("api").ride_along.enabled is False
    assert cfg.repo("api").ride_along.max_members == 3
    assert cfg.repo("api").ride_along.max_combined_score is None


def test_ride_along_enabled_and_overrides_parsed(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    ride_along:\n"
        "      enabled: true\n"
        "      max_members: 5\n"
        "      max_combined_score: 8.5\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    cfg = load(p)
    ride_along = cfg.repo("api").ride_along
    assert ride_along.enabled is True
    assert ride_along.max_members == 5
    assert ride_along.max_combined_score == 8.5


def test_ride_along_max_members_zero_is_config_error(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    ride_along:\n"
        "      enabled: true\n"
        "      max_members: 0\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="repos\\[0\\].ride_along.max_members"):
        load(p)


def test_ride_along_max_combined_score_zero_is_config_error(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    ride_along:\n"
        "      enabled: true\n"
        "      max_combined_score: 0\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="repos\\[0\\].ride_along.max_combined_score"):
        load(p)


def test_ride_along_unknown_key_is_config_error(tmp_path: Path) -> None:
    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n"
        "  - name: api\n"
        "    github: a/a\n"
        "    ride_along:\n"
        "      enabled: true\n"
        "      nope: 1\n"
        "machines:\n"
        "  - name: m\n    host: h\n    repos: [api]\n"
    )
    with pytest.raises(ConfigError, match="repos\\[0\\].ride_along has unknown key"):
        load(p)


# ── RideAlongMember / RideAlongProposal are directly usable (sanity) ────────


def test_dataclasses_are_directly_constructible() -> None:
    member = RideAlongMember(issue_number=902, title="Rider", reason="after #901")
    assert member.reason == "after #901"
    proposal = RideAlongProposal(
        repo_name="api",
        tracking_issue_number=900,
        tracking_issue_title="Epic",
        anchor_issue_number=901,
        anchor_issue_title="Anchor",
        riders=(member,),
        ordered_issue_numbers=(901, 902),
        combined_score=2.0,
        rationale="because",
    )
    assert proposal.member_issue_numbers == (901, 902)
    assert isinstance(cfg_default := RideAlongRepoConfig(), RideAlongRepoConfig)
    assert cfg_default.enabled is False
