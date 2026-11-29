"""Tests for ride-along (b1) — #4245, part 7 of #4220 (Phase 2 of the
workflow-mode trial): wiring part 6's `propose_ride_along` into the drive
queue.

Black-box (`CliRunner`, a stubbed `coord.github_ops`, and a stubbed launch
`subprocess.run`) for the pre-start hook, the "riding with #A" status
display, settling/rollback, and the dependents-wait behaviour. Plain unit
tests for the storage round-trip (`coord.models.RideAlongMember` through
`coord.state.save_ride_along`/`load_ride_along_for_anchor`) and the schema
migration.

Everything part 6 (#4243) already covers — `propose_ride_along`'s own
candidate-selection rules, `render_ride_along_advisory`'s rendering — is
out of scope here; this file only tests the NEW wiring part 7 adds.
"""

from __future__ import annotations

import json as _json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from coord.cli import main
from coord.dao import TERMINAL_STATUSES
from coord.drive_queue import (
    STATE_BLOCKED,
    STATE_DONE,
    STATE_FAILED,
    STATE_WAITING,
    ride_along_prereq_members,
    ride_along_riding_members,
    ride_along_settlement,
)
from coord.models import RideAlongMember
from coord.state import (
    get_drive_queue_entry,
    load_ride_along_for_anchor,
    load_riding_members,
    save_ride_along,
    set_ride_along_state,
)
from tests import backends

REPO = "api"
ANCHOR = 100
MEMBER = 101
OTHER_SIBLING_DEP = 50
EPIC = 99

_CONFIG_YAML = f"""\
repos:
  - name: {REPO}
    github: john/api
    default_branch: main
    ride_along:
      enabled: true
machines:
  - name: dellserver
    host: dellserver
    repos: [{REPO}]
"""

_CONFIG_YAML_DISABLED = f"""\
repos:
  - name: {REPO}
    github: john/api
    default_branch: main
machines:
  - name: dellserver
    host: dellserver
    repos: [{REPO}]
"""


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "coordinator.yml"
    path.write_text(_CONFIG_YAML)
    return path


@pytest.fixture
def cli(config_file: Path):
    def run(*args: str):
        return CliRunner().invoke(
            main, ["drive-queue", *args, "--config", str(config_file)]
        )

    return run


@pytest.fixture(autouse=True)
def no_tmux(monkeypatch):
    monkeypatch.setattr("coord.drive.list_drive_sessions", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _default_pipeline_labels(monkeypatch):
    monkeypatch.setattr("coord.state.apply_issue_labels", lambda *a, **k: ([], False))


@pytest.fixture(autouse=True)
def tick_lock(monkeypatch, tmp_path) -> Path:
    path = tmp_path / "drive-queue.lock"
    monkeypatch.setattr("coord.filelock.drive_queue_lock_path", lambda: path)
    return path


@pytest.fixture(autouse=True)
def block_log(monkeypatch, tmp_path) -> Path:
    path = tmp_path / "queue-block-log.jsonl"
    monkeypatch.setenv("COORD_BLOCK_LOG", str(path))
    return path


class _Launches(list):
    outcome: dict[str, Any]


@pytest.fixture
def launches(monkeypatch) -> _Launches:
    captured = _Launches()
    captured.outcome = {"returncode": 0, "stderr": ""}

    class _Result:
        def __init__(self, returncode: int = 0, stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = ""
            self.stderr = stderr

    def fake_run(argv, **_kw):
        if argv and argv[0] == "tmux":
            return _Result(returncode=1)
        captured.append(list(argv))
        return _Result(captured.outcome["returncode"], captured.outcome["stderr"])

    monkeypatch.setattr("coord.commands.drive_queue.subprocess.run", fake_run)
    return captured


def _issue(number: int, *, title: str = "", body: str = "", labels=(), state: str = "OPEN") -> dict:
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "labels": [{"name": n} for n in labels],
    }


@pytest.fixture
def github_stub(monkeypatch):
    """Stub `coord.github_ops` for the pre-start hook: a `coord:workflow`-
    labelled anchor A (#100), an epic (#99) whose `## Work order` lists A
    then `B {after: #A}` (#101), and B's own open-issue entry.

    Returns the mutable `issues` dict (so a test can edit a body/label
    in place before the hook runs) and the list of posted comments.
    """
    issues = {
        ANCHOR: _issue(
            ANCHOR, title="Anchor", body="anchor body", labels=["coord:workflow"],
        ),
        MEMBER: _issue(MEMBER, title="Member", body="member body"),
        EPIC: _issue(
            EPIC,
            title="Epic",
            labels=["epic"],
            body=f"## Work order\n- #{ANCHOR}\n- #{MEMBER} {{after: #{ANCHOR}}}\n",
        ),
    }
    comments: list[tuple[int, str]] = []

    def _get_issue(repo, number):
        if number not in issues:
            # Matches `coord.github_ops.get_issue`'s own real-world
            # failure shape for a number this stub never heard of (e.g.
            # `DEPENDENT`, which is never a ride-along anchor candidate's
            # fixture data) — the pre-start hook's own `except RuntimeError`
            # catches this and no-ops, same as a real `gh` miss would.
            from coord.github_ops import GhNotFound

            raise GhNotFound(f"no such issue: {number}")
        return issues[number]

    def _get_open_issues(repo, **_kw):
        return list(issues.values())

    def _post_issue_comment(repo, number, body):
        comments.append((number, body))

    monkeypatch.setattr("coord.github_ops.get_issue", _get_issue)
    monkeypatch.setattr("coord.github_ops.get_open_issues", _get_open_issues)
    monkeypatch.setattr("coord.github_ops.post_issue_comment", _post_issue_comment)
    return {"issues": issues, "comments": comments}


def _member_row(repo_name: str = REPO) -> dict | None:
    return get_drive_queue_entry(repo_name, MEMBER)


# ── pre-start hook: bundling onto the anchor's first launch ────────────────


class TestPreStartHook:
    def test_bundles_the_member_and_launches_only_the_anchor(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(ANCHOR))

        first = cli("tick")
        assert first.exit_code == 0, first.output

        members = load_ride_along_for_anchor(REPO, ANCHOR)
        assert len(members) == 1
        assert members[0].member_issue == MEMBER
        assert members[0].state == "riding"

        status = cli("status")
        assert status.exit_code == 0, status.output
        assert f"{REPO}#{MEMBER}" in status.output
        assert f"riding with {REPO}#{ANCHOR}" in status.output

        # Member never gets its own queue row.
        assert _member_row() is None

        second = cli("tick")
        assert second.exit_code == 0, second.output

        # Across two ticks, exactly one launch — the anchor — and never
        # the member.
        assert len(launches) == 1, launches
        argv = " ".join(launches[0])
        assert "drive" in argv and str(ANCHOR) in argv
        assert str(MEMBER) not in argv

        anchor_row = get_drive_queue_entry(REPO, ANCHOR)
        assert anchor_row["state"] == "running"

    def test_status_json_carries_the_same_member_line(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(ANCHOR))
        cli("tick")

        result = cli("status", "--json")
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output)
        lines = payload["ride_along_members"]
        assert any(
            f"{REPO}#{MEMBER}" in line and "riding with" in line for line in lines
        )

    def test_posts_the_advisory_comment_on_the_anchor(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(ANCHOR))
        cli("tick")

        comments = github_stub["comments"]
        assert len(comments) == 1
        posted_issue, body = comments[0]
        assert posted_issue == ANCHOR
        assert f"#{MEMBER}" in body

    def test_a_never_launched_waiting_member_rides_and_remembers_its_after(
        self, cli, coord_db, launches, github_stub,
    ):
        # #50 is a plain dependency key — never queued itself, just named
        # (so it never competes with the anchor for this repo's own
        # concurrency slot).
        cli("add", REPO, str(MEMBER), "--after", f"{REPO}#{OTHER_SIBLING_DEP}")
        before = _member_row()
        assert before is not None and before["state"] == STATE_WAITING

        cli("add", REPO, str(ANCHOR))
        cli("tick")

        # The member's own row is gone — it rides instead.
        assert _member_row() is None
        members = load_ride_along_for_anchor(REPO, ANCHOR)
        assert len(members) == 1
        assert members[0].original_after == (f"{REPO}#{OTHER_SIBLING_DEP}",)
        assert members[0].original_position is not None

        # Releasing it back (anchor removed) restores that `after=`.
        cli("remove", REPO, str(ANCHOR))
        restored = _member_row()
        assert restored is not None
        assert restored["state"] == STATE_WAITING
        assert restored["after_json"] == [f"{REPO}#{OTHER_SIBLING_DEP}"]

    def test_the_rider_dequeue_is_recorded_as_an_automated_removal(
        self, cli, coord_db, launches, github_stub,
    ):
        # #4245 (review round 2): the hook's own removal of the member's
        # never-launched queue row must read back as `actor="system"`, not
        # `actor="operator"` — the same automated-removal convention every
        # other non-human `dequeue_drive_queue` caller follows (#3944), so
        # `coord.board_doctor`'s stranded-prereq guard never mistakes this
        # for a human veto of the dependency.
        from coord.audit import query_audit_log

        cli("add", REPO, str(MEMBER), "--after", f"{REPO}#{OTHER_SIBLING_DEP}")
        cli("add", REPO, str(ANCHOR))
        cli("tick")

        assert _member_row() is None
        log = query_audit_log(event_type="drive_queue_removed", repo=REPO, issue=MEMBER)
        entries = log["entries"]
        assert len(entries) == 1
        assert entries[0]["actor"] == "system"
        assert entries[0]["details"]["operator"] is False


class TestPreStartHookNoOps:
    def test_does_nothing_when_ride_along_is_disabled(
        self, coord_db, launches, github_stub, tmp_path,
    ):
        config_path = tmp_path / "coordinator.yml"
        config_path.write_text(_CONFIG_YAML_DISABLED)

        def _run(*args: str):
            return CliRunner().invoke(
                main, ["drive-queue", *args, "--config", str(config_path)]
            )

        _run("add", REPO, str(ANCHOR))
        result = _run("tick")
        assert result.exit_code == 0, result.output

        assert load_ride_along_for_anchor(REPO, ANCHOR) == []
        assert len(launches) == 1
        assert str(ANCHOR) in " ".join(launches[0])

    def test_does_nothing_when_the_anchor_is_not_a_workflow_leg(
        self, cli, coord_db, launches, github_stub,
    ):
        # Drop the `coord:workflow` label — `choose_work_mode` now has no
        # label and no size-based rule configured, so it falls to
        # `mode="single"`.
        github_stub["issues"][ANCHOR] = _issue(ANCHOR, title="Anchor", body="anchor body")

        cli("add", REPO, str(ANCHOR))
        result = cli("tick")
        assert result.exit_code == 0, result.output

        assert load_ride_along_for_anchor(REPO, ANCHOR) == []
        assert len(launches) == 1
        assert str(ANCHOR) in " ".join(launches[0])

    def test_does_not_propose_a_second_time_on_relaunch(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        assert len(load_ride_along_for_anchor(REPO, ANCHOR)) == 1
        comments_after_first = len(github_stub["comments"])

        # Simulate a death + relaunch.
        from coord.state import update_drive_queue_entry

        update_drive_queue_entry(
            REPO, ANCHOR, state=STATE_WAITING, attempts=1, session_name=None,
        )
        cli("tick")

        # Still exactly one bundle, and no second advisory comment.
        assert len(load_ride_along_for_anchor(REPO, ANCHOR)) == 1
        assert len(github_stub["comments"]) == comments_after_first

    def test_does_not_re_propose_or_wipe_members_when_attempts_resets_to_zero(
        self, cli, coord_db, launches, github_stub,
    ):
        # #4245 (review round 2): several already-launched resume paths
        # reset `attempts` back to `0` on an anchor that already has a
        # saved bundle (#2362/#2756, #3695, #4004, #2230). The gate must
        # key on "a bundle is already recorded for this anchor", not on
        # `attempts == 0`, or a re-proposal here would fence the EXISTING
        # rider out as already-claimed, pick up nothing new, and
        # `save_ride_along`'s delete-then-reinsert would wipe the
        # existing member's row with no queue row left to release it to.
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        members_before = load_ride_along_for_anchor(REPO, ANCHOR)
        assert len(members_before) == 1
        comments_after_first = len(github_stub["comments"])

        from coord.state import update_drive_queue_entry

        update_drive_queue_entry(
            REPO, ANCHOR, state=STATE_WAITING, attempts=0, session_name=None,
        )
        cli("tick")

        # The existing bundle survives untouched, and no second advisory
        # comment was posted — the hook recognized the already-recorded
        # bundle and skipped re-proposing entirely.
        members_after = load_ride_along_for_anchor(REPO, ANCHOR)
        assert len(members_after) == 1
        assert members_after[0].member_issue == members_before[0].member_issue
        assert members_after[0].state == "riding"
        assert len(github_stub["comments"]) == comments_after_first

    def test_does_nothing_when_a_sibling_is_already_running(
        self, cli, coord_db, launches, github_stub, monkeypatch,
    ):
        # #101 already has a `running` row of its own — it does not
        # qualify as a never-launched `waiting` row, so it must not be
        # swept into the bundle. Its tmux session has to look alive too
        # (overriding the module's own `no_tmux` fixture), or the tick's
        # ordinary dead-session reap — unrelated to ride-along — would
        # flip it back to `waiting` on its own and this test would not
        # be exercising the bundling check it's named for.
        cli("add", REPO, str(MEMBER))
        from coord.state import update_drive_queue_entry

        update_drive_queue_entry(
            REPO, MEMBER, state="running", session_name="coord-drive-api-101",
        )
        monkeypatch.setattr(
            "coord.drive.list_drive_sessions",
            lambda *a, **k: [
                {"repo": REPO, "issue": MEMBER, "session_name": "coord-drive-api-101", "attached": False},
            ],
        )

        cli("add", REPO, str(ANCHOR))
        cli("tick")

        assert load_ride_along_for_anchor(REPO, ANCHOR) == []
        member_row = _member_row()
        assert member_row is not None and member_row["state"] == "running"


# ── status / add refusal ────────────────────────────────────────────────────


class TestStatusAndAdd:
    def test_add_refuses_a_currently_riding_member(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        assert load_ride_along_for_anchor(REPO, ANCHOR)[0].state == "riding"

        result = cli("add", REPO, str(MEMBER))
        assert result.exit_code != 0
        assert "riding with" in result.output


# ── settling and rollback ───────────────────────────────────────────────────


class TestSettleAndRollback:
    def test_anchor_done_settles_members_done(self, cli, coord_db, launches, github_stub):
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        assert load_ride_along_for_anchor(REPO, ANCHOR)[0].state == "riding"

        from coord.state import update_drive_queue_entry

        update_drive_queue_entry(REPO, ANCHOR, state=STATE_DONE)
        cli("tick")

        members = load_ride_along_for_anchor(REPO, ANCHOR)
        assert members[0].state == "done"
        # A settled member never gets its own queue row.
        assert _member_row() is None

    def test_anchor_failed_releases_members_as_waiting_rows(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        assert load_ride_along_for_anchor(REPO, ANCHOR)[0].state == "riding"

        from coord.state import update_drive_queue_entry

        update_drive_queue_entry(REPO, ANCHOR, state=STATE_FAILED)
        cli("tick")

        members = load_ride_along_for_anchor(REPO, ANCHOR)
        assert members[0].state == "released"
        released_row = _member_row()
        assert released_row is not None
        assert released_row["state"] == STATE_WAITING

    def test_remove_releases_members_immediately(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        assert load_ride_along_for_anchor(REPO, ANCHOR)[0].state == "riding"

        result = cli("remove", REPO, str(ANCHOR))
        assert result.exit_code == 0, result.output

        members = load_ride_along_for_anchor(REPO, ANCHOR)
        assert members[0].state == "released"
        released_row = _member_row()
        assert released_row is not None
        assert released_row["state"] == STATE_WAITING

    def test_a_released_member_can_ride_again_later(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        cli("remove", REPO, str(ANCHOR))
        assert load_ride_along_for_anchor(REPO, ANCHOR)[0].state == "released"

        # The release handed #101 back a plain row of its own (per
        # `test_remove_releases_members_immediately`) — drop it again
        # before the anchor's second launch, so THIS tick's one-slot
        # repo capacity goes to the anchor rather than racing #101's own
        # now-ordinary row for it. That race is real queue behaviour
        # (an operator watching it play out would see #101 launch solo
        # this tick, and the anchor simply wait its turn) — not what
        # this test is pinning down, which is that a released member is
        # still a candidate the NEXT time its anchor proposes.
        cli("remove", REPO, str(MEMBER))

        cli("add", REPO, str(ANCHOR))
        cli("tick")

        members = load_ride_along_for_anchor(REPO, ANCHOR)
        assert members[-1].state == "riding"
        assert members[-1].member_issue == MEMBER


# ── dependents wait on the anchor ───────────────────────────────────────────


class TestDependentsWaitOnTheAnchor:
    DEPENDENT = 103

    def test_a_dependent_on_the_member_waits_then_launches_once_the_anchor_is_done(
        self, cli, coord_db, launches, github_stub,
    ):
        cli("add", REPO, str(self.DEPENDENT), "--after", f"{REPO}#{MEMBER}")
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        assert load_ride_along_for_anchor(REPO, ANCHOR)[0].state == "riding"

        # The bundle forms on the SAME tick the anchor launches — the
        # dependent's own verdict was already computed earlier in that
        # same walk (position order), off the pre-bundle snapshot, so it
        # reads `blocked` for this one tick. A second tick re-derives it
        # fresh against the now-saved bundle and settles it to `waiting`
        # (deferred on the anchor, not stuck).
        cli("tick")
        dependent_row = get_drive_queue_entry(REPO, self.DEPENDENT)
        assert dependent_row["state"] == STATE_WAITING

        # Only the anchor ever launches while the bundle is in flight.
        assert len(launches) == 1
        assert str(self.DEPENDENT) not in " ".join(launches[0])

        from coord.state import update_drive_queue_entry

        update_drive_queue_entry(REPO, ANCHOR, state=STATE_DONE)
        cli("tick")

        # The dependent is now launchable — nothing holds its `after=`
        # edge any longer.
        assert len(launches) == 2
        assert str(self.DEPENDENT) in " ".join(launches[1])

    def test_a_dependent_on_the_member_reads_blocked_for_one_tick_after_the_bundle_forms(
        self, cli, coord_db, launches, github_stub,
    ):
        # The same-tick snapshot gap documented above, pinned down on its
        # own: right after the bundle forms, the dependent's own verdict
        # (computed earlier in that tick's position-order walk, off the
        # pre-bundle snapshot) is `blocked`, not `waiting` — and the very
        # next tick re-derives it fresh and clears it. If a later change
        # makes the dependent durably stuck at `blocked` instead of
        # self-healing on the next tick, this is the test that catches
        # it.
        cli("add", REPO, str(self.DEPENDENT), "--after", f"{REPO}#{MEMBER}")
        cli("add", REPO, str(ANCHOR))
        cli("tick")
        assert (
            get_drive_queue_entry(REPO, self.DEPENDENT)["state"]
            == STATE_BLOCKED
        )
        cli("tick")
        assert (
            get_drive_queue_entry(REPO, self.DEPENDENT)["state"]
            == STATE_WAITING
        )


# ── unit: storage round-trip + schema migration ─────────────────────────────


class TestRideAlongMemberStorage:
    def test_round_trips_through_save_and_load(self, coord_db):
        members = [
            RideAlongMember(
                anchor_repo=REPO,
                anchor_issue=ANCHOR,
                member_issue=MEMBER,
                title="Member",
                position=1,
                state="riding",
                reason="after #100",
                original_after=(f"{REPO}#50",),
                original_position=2,
            ),
        ]
        save_ride_along(REPO, ANCHOR, members)

        loaded = load_ride_along_for_anchor(REPO, ANCHOR)
        assert len(loaded) == 1
        assert loaded[0].anchor_repo == REPO
        assert loaded[0].anchor_issue == ANCHOR
        assert loaded[0].member_issue == MEMBER
        assert loaded[0].title == "Member"
        assert loaded[0].position == 1
        assert loaded[0].state == "riding"
        assert loaded[0].reason == "after #100"
        assert loaded[0].original_after == (f"{REPO}#50",)
        assert loaded[0].original_position == 2

        riding = load_riding_members(["riding"])
        assert len(riding) == 1
        assert load_riding_members(["done"]) == []

        set_ride_along_state(REPO, ANCHOR, "done")
        assert load_ride_along_for_anchor(REPO, ANCHOR)[0].state == "done"
        assert load_riding_members(["riding"]) == []

    def test_save_ride_along_replaces_the_whole_bundle(self, coord_db):
        save_ride_along(
            REPO, ANCHOR,
            [RideAlongMember(anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER)],
        )
        save_ride_along(
            REPO, ANCHOR,
            [RideAlongMember(anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=102)],
        )
        loaded = load_ride_along_for_anchor(REPO, ANCHOR)
        assert [m.member_issue for m in loaded] == [102]


class TestSchemaMigration:
    def test_migration_from_v34_applies_cleanly(self, coord_db):
        import coord.db as db_mod

        conn = db_mod.get_connection()
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='ride_along_members'"
        ).fetchone()
        assert row is not None


# ── dashboard summary wiring ────────────────────────────────────────────────
#
# `GET /api/drive-queue`'s `summary` must count a row waiting on a riding
# ride-along member the same way a live tick does — the dashboard-server
# counterpart to `tests/test_tranche_after_edges_4227.py`'s
# `TestDashboardQueueSummary` for tranches.


class TestDashboardQueueSummary:
    @pytest.fixture
    def rw_db(self, tmp_path):
        """A thread-safe (file-backed) ``coord.db`` override — `TestClient`
        runs the handler on a worker thread, which the autouse in-memory
        connection cannot be shared with."""
        import sqlite3

        from coord import db
        from coord.db import _ensure_schema

        conn = sqlite3.connect(str(tmp_path / "rw.db"), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        _ensure_schema(conn)
        db.override_connection(conn)
        yield conn

    def test_eligible_excludes_a_row_waiting_on_a_riding_member(
        self, rw_db, monkeypatch
    ) -> None:
        from starlette.testclient import TestClient

        from coord.config import Config
        from coord.dashboard.server import build_app
        from coord.models import Machine, Repo
        from coord.state import enqueue_drive_queue

        monkeypatch.setattr(
            "coord.dashboard.server.WEBAPP_DIST", Path("/nonexistent/dist"),
        )
        config = Config(
            repos=[Repo(name=REPO, github="acme/api")],
            machines=[Machine(
                name="laptop", host="laptop.tailnet", repos=[REPO],
                repo_paths={REPO: "/tmp/api"},
            )],
        )
        enqueue_drive_queue(REPO, 900, after=[f"{REPO}#{MEMBER}"])
        client = TestClient(build_app(config))

        before = client.get("/api/drive-queue").json()["summary"]
        assert before["eligible"] == 1

        save_ride_along(REPO, ANCHOR, [
            RideAlongMember(
                anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER,
                state="riding",
            ),
        ])
        after = client.get("/api/drive-queue").json()["summary"]
        assert after["eligible"] == 0
        assert after["level"] == "normal"


# ── pure functions: unit coverage over the models directly ─────────────────


class TestPureHelpers:
    def _riding(self, state: str = "riding") -> RideAlongMember:
        return RideAlongMember(
            anchor_repo=REPO, anchor_issue=ANCHOR, member_issue=MEMBER, state=state,
        )

    def test_ride_along_riding_members_only_counts_riding(self) -> None:
        riding = ride_along_riding_members([self._riding("riding"), self._riding("done")])
        assert riding == {f"{REPO}#{MEMBER}": f"{REPO}#{ANCHOR}"}

    def test_ride_along_prereq_members_includes_done_but_not_released(self) -> None:
        members = ride_along_prereq_members(
            [self._riding("done"), RideAlongMember(
                anchor_repo=REPO, anchor_issue=200, member_issue=201, state="released",
            )]
        )
        assert members[f"{REPO}#{MEMBER}"] == f"{REPO}#{ANCHOR}"
        assert f"{REPO}#201" not in members

    def test_ride_along_settlement_shapes(self) -> None:
        assert ride_along_settlement(None) == "released"
        assert ride_along_settlement(STATE_FAILED) == "released"
        assert ride_along_settlement(STATE_DONE) == "done"
        assert ride_along_settlement(STATE_WAITING) is None


# ── _ride_along_triage_cleared: must match coord.dispatch's own predicate ──


class TestTriageClearedPredicate:
    """#4245 (review round 2): `_ride_along_triage_cleared` must reproduce
    `coord.dispatch.enforce_preflight_guard`'s exact ``matches and
    in_flight is None`` predicate, not a second, independently-derived
    answer to "has this issue's size triage already cleared" (#2096)."""

    def _board_with(self, *assignments):
        from coord.models import Board, Repo

        board = Board(repos=[Repo(name=REPO, github="john/api")], machines=[])
        for a in assignments:
            (board.active if a.status not in TERMINAL_STATUSES else board.completed).append(a)
        return board

    def test_terminal_plus_in_flight_is_not_cleared(self, monkeypatch) -> None:
        # One terminal triage assignment AND one still in-flight re-dispatch
        # for the SAME issue: `coord.dispatch`'s own predicate reads this as
        # NOT cleared (`in_flight is not None`), and the hook must agree —
        # disagreeing here is exactly what let a bundle form, delete the
        # riders' queue rows, and settle them `"done"` on an anchor whose
        # triage was never actually resolved.
        from coord.decomposition_chat import size_triage_review_target_for
        from coord.models import Assignment

        target = size_triage_review_target_for(ANCHOR)
        board = self._board_with(
            Assignment(
                machine_name="dellserver", repo_name=REPO, issue_number=ANCHOR,
                issue_title="size triage", status="done", type="review",
                review_target=target,
            ),
            Assignment(
                machine_name="dellserver", repo_name=REPO, issue_number=ANCHOR,
                issue_title="size triage", status="running", type="review",
                review_target=target,
            ),
        )
        monkeypatch.setattr("coord.board_service.read_board", lambda: board)

        from coord.commands.drive_queue import _ride_along_triage_cleared

        assert _ride_along_triage_cleared(REPO, ANCHOR) is False

    def test_terminal_only_is_cleared(self, monkeypatch) -> None:
        from coord.decomposition_chat import size_triage_review_target_for
        from coord.models import Assignment

        target = size_triage_review_target_for(ANCHOR)
        board = self._board_with(
            Assignment(
                machine_name="dellserver", repo_name=REPO, issue_number=ANCHOR,
                issue_title="size triage", status="done", type="review",
                review_target=target,
            ),
        )
        monkeypatch.setattr("coord.board_service.read_board", lambda: board)

        from coord.commands.drive_queue import _ride_along_triage_cleared

        assert _ride_along_triage_cleared(REPO, ANCHOR) is True

    def test_never_triaged_is_not_cleared(self, monkeypatch) -> None:
        board = self._board_with()
        monkeypatch.setattr("coord.board_service.read_board", lambda: board)

        from coord.commands.drive_queue import _ride_along_triage_cleared

        assert _ride_along_triage_cleared(REPO, ANCHOR) is False
