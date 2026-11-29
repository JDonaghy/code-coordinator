"""Tests for ride-along (b2) — #4246, part 8 of #4220 (Phase 2 of the
workflow-mode trial): the dispatch and PR half of sibling ride-along.

Part 7 (#4245) records riders on an anchor's drive-queue row. This part
makes the anchor's ONE Work leg carry them:

- ``coord.dispatch.dispatch()`` — a rider record still in state ``"riding"``
  forces ``payload["workflow"] = True`` (reason ``ride-along:<n> riders``)
  even when the size/pace decision would otherwise pick ``"single"``, and
  the Work briefing gets a ``## Riding along`` section naming every member.
- ``coord.review._find_or_open_pr`` / ``open_pr_for_completed_work`` — the
  anchor's PR body carries one closing-keyword line per rider, using the
  SAME keyword the anchor's own line got.

Black-box (`CliRunner` + a stubbed `coord.dispatch.httpx.post` + a stubbed
`coord.github_ops.get_issue`) for the dispatch half; direct calls into
`coord.review.open_pr_for_completed_work` (with `github_ops.create_pr`/
`find_pr_for_branch` stubbed) for the PR half.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx as _httpx
import pytest
from click.testing import CliRunner

from coord.cli import main
from coord.models import Assignment, RideAlongMember
from coord.state import save_ride_along

REPO = "api"
ANCHOR = 100
MEMBER = 101

MEMBER_TITLE = "Member slice"

# ``## What`` + ``## Acceptance`` with distinctive text so the briefing
# assertion can tell "verbatim copy" apart from "re-derived summary".
MEMBER_BODY = """\
Some lead-in prose that is NOT part of either section.

## What

Build the frobnicator widget exactly as described here.

## Files

- coord/frobnicator.py

## Acceptance

- [ ] the frobnicator spins up
- [ ] the frobnicator spins down
"""

# 0 declared files, no checklist, short body => `score.total == 0.0`,
# below `workflow_threshold` (1.0) below => `choose_work_mode` alone would
# pick "single" — the override under test is what flips it to "workflow".
ANCHOR_BODY = "A one-line trivial anchor body."

CONFIG_YAML = """\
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


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    p = tmp_path / "coordinator.yml"
    p.write_text(CONFIG_YAML)
    return p


def _get_issue_side_effect(anchor_body: str = ANCHOR_BODY):
    def _fake(repo_github: str, issue_number: int) -> dict:
        if issue_number == MEMBER:
            return {
                "title": MEMBER_TITLE,
                "body": MEMBER_BODY,
                "labels": [],
                "state": "OPEN",
            }
        return {
            "title": "Anchor issue",
            "body": anchor_body,
            "labels": [],
            "state": "OPEN",
        }

    return _fake


def _invoke_assign(config_file: Path, post_mock, get_issue_fn) -> "CliRunner.Result":
    from unittest.mock import patch

    with patch("coord.github_ops.get_issue", side_effect=get_issue_fn), \
         patch("coord.github_ops.post_issue_comment"), \
         patch("coord.github_ops.check_branch_exists", return_value=False), \
         patch("coord.claim.find_work_claim", return_value=None), \
         patch("coord.dispatch.httpx.post", post_mock):
        return CliRunner().invoke(
            main,
            [
                "assign", "laptop", "api", str(ANCHOR),
                "--config", str(config_file),
                "--skip-freshness",
            ],
        )


def _fake_post_capturing(captured: dict):
    def _post(url, json=None, **kwargs):
        captured["payload"] = json
        return _httpx.Response(
            200, json={"id": "wf-1"}, request=_httpx.Request("POST", url),
        )

    return _post


# ── dispatch: riders hold the mode in place + the briefing section ─────────


class TestRideAlongDispatch:
    def test_rider_forces_workflow_true_and_briefing_section(
        self, config_file: Path, coord_db,
    ) -> None:
        save_ride_along(
            REPO, ANCHOR,
            [
                RideAlongMember(
                    anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER,
                    title=MEMBER_TITLE, position=0, state="riding",
                    reason="same epic",
                ),
            ],
        )

        captured: dict = {}
        result = _invoke_assign(
            config_file, _fake_post_capturing(captured), _get_issue_side_effect(),
        )
        assert result.exit_code == 0, result.output

        # Exactly one Work dispatch — for the anchor — and none for the
        # member: `coord assign` was only ever invoked against ANCHOR.
        assert captured["payload"]["issue_number"] == ANCHOR

        assert captured["payload"]["workflow"] is True

        briefing = captured["payload"]["briefing"]
        assert "## Riding along" in briefing
        assert f"### #{MEMBER}: {MEMBER_TITLE}" in briefing
        assert "Build the frobnicator widget exactly as described here." in briefing
        assert "- [ ] the frobnicator spins up" in briefing
        assert "- [ ] the frobnicator spins down" in briefing
        # The lead-in prose and the unrelated `## Files` section are NOT
        # part of either named section, so they must not leak in verbatim.
        assert "NOT part of either section" not in briefing
        assert "coord/frobnicator.py" not in briefing
        assert "Implement every member above in this leg" in briefing
        assert "ISSUE_RESOLUTION" in briefing

        result = CliRunner().invoke(
            main, ["audit", "--type", "work_mode_chosen", "--issue", str(ANCHOR)],
        )
        assert result.exit_code == 0, result.output
        assert "ride-along:1 riders" in result.output

    def test_no_riders_is_byte_identical_to_todays_dispatch(
        self, config_file: Path, coord_db,
    ) -> None:
        """An anchor with no rider records gets exactly today's briefing
        (no `## Riding along` section) and payload (no override — the
        size/pace decision alone decides, which here is "single")."""
        captured: dict = {}
        result = _invoke_assign(
            config_file, _fake_post_capturing(captured), _get_issue_side_effect(),
        )
        assert result.exit_code == 0, result.output
        assert "workflow" not in captured["payload"]
        assert "## Riding along" not in captured["payload"]["briefing"]

    def test_failed_member_fetch_refuses_the_whole_dispatch(
        self, config_file: Path, coord_db,
    ) -> None:
        """A rider whose own issue body can't be fetched refuses the
        dispatch outright — never a briefing with that member missing."""
        from coord import github_ops

        save_ride_along(
            REPO, ANCHOR,
            [
                RideAlongMember(
                    anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER,
                    title=MEMBER_TITLE, position=0, state="riding",
                ),
            ],
        )

        def _flaky_get_issue(repo_github: str, issue_number: int) -> dict:
            if issue_number == MEMBER:
                raise github_ops.GhError("transient failure fetching rider")
            return {
                "title": "Anchor issue", "body": ANCHOR_BODY,
                "labels": [], "state": "OPEN",
            }

        captured: dict = {}
        result = _invoke_assign(
            config_file, _fake_post_capturing(captured), _flaky_get_issue,
        )
        assert result.exit_code != 0
        assert "payload" not in captured  # never reached the HTTP POST

    def test_released_member_does_not_force_workflow(
        self, config_file: Path, coord_db,
    ) -> None:
        """A rider no longer `state="riding"` (settled/released) must not
        hold the mode in place — only still-riding records do."""
        save_ride_along(
            REPO, ANCHOR,
            [
                RideAlongMember(
                    anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER,
                    title=MEMBER_TITLE, position=0, state="released",
                ),
            ],
        )

        captured: dict = {}
        result = _invoke_assign(
            config_file, _fake_post_capturing(captured), _get_issue_side_effect(),
        )
        assert result.exit_code == 0, result.output
        assert "workflow" not in captured["payload"]
        assert "## Riding along" not in captured["payload"]["briefing"]


# ── PR body: Closes/Refs per member ─────────────────────────────────────────


def _completed_assignment(**overrides) -> Assignment:
    base = Assignment(
        machine_name="laptop",
        repo_name=REPO,
        issue_number=ANCHOR,
        issue_title="Anchor issue",
        briefing="Worker briefing",
        assignment_id="abc123",
        status="done",
        branch="issue-100-fix",
        dispatched_at=0.0,
        finished_at=1.0,
        type="work",
    )
    return replace(base, **overrides)


@pytest.fixture
def pr_config(tmp_path: Path):
    from coord.config import load

    p = tmp_path / "coordinator.yml"
    p.write_text(
        "repos:\n  - name: api\n    github: acme/api\n    default_branch: main\n"
        "machines:\n  - name: laptop\n    host: laptop.tail\n    repos: [api]\n"
    )
    return load(p)


class TestRideAlongPrBody:
    def _run(self, pr_config, completed: Assignment, created: dict):
        from unittest.mock import patch

        from coord.review import open_pr_for_completed_work

        with patch("coord.github_ops.find_pr_for_branch", return_value=None), \
             patch(
                 "coord.github_ops.create_pr",
                 side_effect=lambda *a, **kw: (created.update(kw) or {
                     "number": 7, "url": "https://x/pull/7", "existed": False,
                 }),
             ):
            return open_pr_for_completed_work(
                completed, pr_config,
                commits_ahead_checker=lambda repo, base, branch: 3,
            )

    def test_resolved_summary_closes_anchor_and_every_member(
        self, pr_config, coord_db,
    ) -> None:
        save_ride_along(
            REPO, ANCHOR,
            [
                RideAlongMember(
                    anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER,
                    title=MEMBER_TITLE, position=0, state="riding",
                ),
            ],
        )
        completed = _completed_assignment(
            completion_summary="ISSUE_RESOLUTION: resolved — all done",
        )
        created: dict = {}
        pr = self._run(pr_config, completed, created)
        assert pr is not None
        body = created["body"]
        assert f"Closes #{ANCHOR}" in body
        assert f"Closes #{MEMBER}" in body
        assert "Refs" not in body

    def test_partial_summary_refs_anchor_and_every_member(
        self, pr_config, coord_db,
    ) -> None:
        save_ride_along(
            REPO, ANCHOR,
            [
                RideAlongMember(
                    anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER,
                    title=MEMBER_TITLE, position=0, state="riding",
                ),
            ],
        )
        completed = _completed_assignment(
            completion_summary="ISSUE_RESOLUTION: partial — some remains",
        )
        created: dict = {}
        pr = self._run(pr_config, completed, created)
        assert pr is not None
        body = created["body"]
        assert f"Refs #{ANCHOR}" in body
        assert f"Refs #{MEMBER}" in body
        assert "Closes" not in body

    def test_no_riders_body_is_byte_identical_to_pre_4246(
        self, pr_config, coord_db,
    ) -> None:
        completed = _completed_assignment(
            completion_summary="ISSUE_RESOLUTION: resolved — all done",
        )
        created: dict = {}
        pr = self._run(pr_config, completed, created)
        assert pr is not None
        body = created["body"]
        assert body == (
            f"Closes #{ANCHOR}\n\n"
            f"Automated PR opened by coordinator for review of issue #{ANCHOR}."
        )

    def test_released_member_is_excluded_from_pr_body(
        self, pr_config, coord_db,
    ) -> None:
        """#4246 review blocking finding: a `state="released"` member's
        bundle never landed in this leg (`_release_ride_along_members`
        re-enqueues it as an ordinary `waiting` row to be worked
        independently), so the PR must not close it — the same
        `state="riding"` filter the Work briefing used to tell the worker
        which members to implement."""
        released_member = MEMBER + 1
        save_ride_along(
            REPO, ANCHOR,
            [
                RideAlongMember(
                    anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER,
                    title=MEMBER_TITLE, position=0, state="riding",
                ),
                RideAlongMember(
                    anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=released_member,
                    title="Released sibling", position=1, state="released",
                ),
            ],
        )
        completed = _completed_assignment(
            completion_summary="ISSUE_RESOLUTION: resolved — all done",
        )
        created: dict = {}
        pr = self._run(pr_config, completed, created)
        assert pr is not None
        body = created["body"]
        assert f"Closes #{MEMBER}" in body
        assert f"#{released_member}" not in body

    def test_non_work_type_gets_no_ride_along_lines(
        self, pr_config, coord_db,
    ) -> None:
        """A `mock-author`/`test-author` assignment can share an issue
        number with a ride-along anchor's milestone-tracking issue, but
        that leg never implemented the riders — its PR must not pick up
        even a non-closing `Refs #M` line for them (#4246 review,
        non-blocking concern 5)."""
        save_ride_along(
            REPO, ANCHOR,
            [
                RideAlongMember(
                    anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER,
                    title=MEMBER_TITLE, position=0, state="riding",
                ),
            ],
        )
        completed = _completed_assignment(
            type="mock-author",
            completion_summary="ISSUE_RESOLUTION: resolved — all done",
        )
        created: dict = {}
        pr = self._run(pr_config, completed, created)
        assert pr is not None
        body = created["body"]
        assert f"#{MEMBER}" not in body
