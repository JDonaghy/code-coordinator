"""Black-box CLI tests for `coord drive-queue` (#1754, DQ-2) — the acceptance bar.

Drives the REAL Click CLI against a seeded board + queue and asserts on its
rendered output, per this repo's CLAUDE.md ("every PR that changes user-visible
behavior must ship a black-box test that drives the running app"). The
``cli-pytest`` shape: seed, invoke `coord drive-queue ...`, assert on stdout.

WHAT IS AND IS NOT MOCKED. The queue and the board are REAL — rows go into the
same `coord.db` schema `coord serve` uses, and the tick reads them back through
DQ-1's routed accessors and `coord.drive_state.BoardFetcher`. Exactly two
process boundaries are stubbed, both of which are "the world", not logic:

* `coord.drive.list_drive_sessions` — a `tmux list-sessions` subprocess;
* the `coord drive --tmux` launch subprocess itself.

`plan_tick` is never called directly here — every assertion goes through the
CLI, so a broken flag, a bad render, or an unrouted write fails these tests.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from coord import state
from coord.cli import main
from coord.models import NEEDS_DECOMPOSITION_MARKER, Assignment
from coord.drive import tmux_session_alive as _REAL_TMUX_SESSION_ALIVE
from coord.commands.drive_queue import _existing_pr_match as _REAL_EXISTING_PR_MATCH
from coord.drive_queue import (
    DEFAULT_MAX_ATTEMPTS,
    DISPATCH_FAILURE_MIN_BACKOFF_SECONDS,
    DRIVE_STARTUP_GRACE_SECONDS,
    PARK_STALE_SECONDS,
    QUEUE_ALERT_ISSUE,
    QUEUE_ALERT_REPO,
    STATE_BLOCKED,
    STATE_RUNNING,
    QueueEntry,
)
from tests import backends
from tests.backends import set_board_meta
from tests.conftest import block_log_records

#: The genuine `coord.state.apply_issue_labels`, captured at import time —
#: before `_default_pipeline_labels` (autouse) replaces the module attribute
#: with an inert no-op. A test that needs the REAL seam chain
#: (state -> `_apply_issue_labels_local` -> `github_ops`) monkeypatches this
#: back in; see `test_add_labels_gh_with_the_resolved_slug_...`.
_REAL_APPLY_ISSUE_LABELS = state.apply_issue_labels

# `_REAL_TMUX_SESSION_ALIVE` (imported above): the genuine
# `coord.drive.tmux_session_alive`, captured at import time — before
# `tests/conftest.py`'s suite-wide `_no_live_tmux_driver_probe` (autouse,
# #3282) defaults it to "nothing is alive". The one test that wants a REAL
# local tmux probe (`test_remove_stops_a_live_driver_from_dispatching_
# further`) restores it, same capture-and-restore shape as
# `_REAL_APPLY_ISSUE_LABELS` above.

REPO = "claude-coordinator"
# A SECOND repo, so #1972's per-repo capacity has something to be per-repo
# about: the whole point is that a quadraui entry can ride alongside an
# in-progress claude-coordinator one.
OTHER_REPO = "quadraui"

#: How far to age a died-and-now-backing-off entry so that its NEXT tick is
#: clear of BOTH clock gates such an entry sits behind: #1794's startup grace
#: (`DRIVE_STARTUP_GRACE_SECONDS`) and #2273's dispatch-failure backoff floor
#: (`DISPATCH_FAILURE_MIN_BACKOFF_SECONDS`).
#:
#: DERIVED from the two constants on purpose, rather than written as the plain
#: number it used to be. Both were 300.0 until #3145 widened the backoff floor
#: to 660.0 (to outlast `coord.agent.PRE_STASH_BUILD_TIMEOUT_SECONDS`), and at
#: that moment every site below that had hardcoded `DRIVE_STARTUP_GRACE_SECONDS
#: + 60` stopped clearing the backoff — the two windows had only ever been
#: equal by coincidence, so a bump to one silently stranded the relaunch tick
#: inside the other and five tests started asserting `waiting` where they meant
#: `running`/`blocked`. Deriving it means the next move of either constant
#: re-paces these tests instead of breaking them.
#:
#: Only for the sites that must clear the WIDENED (dispatch-failure) floor.
#: Tests whose death reason already names a merge-gate block deliberately keep
#: `DRIVE_STARTUP_GRACE_SECONDS + 60`: `_is_merge_gate_block_reason` exempts
#: them from the widened floor (#2424), and using this longer age there would
#: hide that carve-out by clearing the wide window they are pinned NOT to be in.
PAST_BOTH_RETRY_GATES_SECONDS = (
    max(DRIVE_STARTUP_GRACE_SECONDS, DISPATCH_FAILURE_MIN_BACKOFF_SECONDS) + 60
)


def _pre_stash_build_stall_seconds() -> float:
    """The mirror image of the constant above, and the age the widened floor
    actually exists to cover: the far end of a full-length pre-stash build
    (`coord.agent.PRE_STASH_BUILD_TIMEOUT_SECONDS`), the best-documented cause
    of the agent stall #3145 is about. A died entry aged this far must STILL
    be backing off — otherwise its one remaining attempt is spent inside the
    very stall that killed the first.

    Anchored to the AGENT's ceiling rather than derived from
    `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` on purpose: a value derived from
    the floor would slide along with it and could never observe the floor
    being narrowed, which is the one regression worth catching here. (The
    arithmetic half of the same invariant — that the floor is wider than this
    ceiling at all — is
    `tests/test_drive_queue.py::test_the_dispatch_failure_backoff_outlasts_a_pre_stash_build_stall`.)

    A function, with the import inside it, because `coord.agent` is a heavy
    module these CLI tests otherwise never touch.
    """
    from coord.agent import PRE_STASH_BUILD_TIMEOUT_SECONDS  # noqa: PLC0415

    return PRE_STASH_BUILD_TIMEOUT_SECONDS


_CONFIG_YAML = f"""\
repos:
  - name: {REPO}
    github: john/claude-coordinator
    default_branch: main
  - name: {OTHER_REPO}
    github: john/quadraui
    default_branch: main
machines:
  - name: dellserver
    host: dellserver
    repos: [{REPO}, {OTHER_REPO}]
"""


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "coordinator.yml"
    path.write_text(_CONFIG_YAML)
    return path


@pytest.fixture
def cli(config_file: Path):
    """Invoke `coord drive-queue <args...>` with the seeded config."""

    def run(*args: str):
        return CliRunner().invoke(
            main, ["drive-queue", *args, "--config", str(config_file)]
        )

    return run


# ── board seeding (real rows in the real schema) ─────────────────────────────


@pytest.fixture
def seed(coord_db):
    """Write `assignments` / `issues` rows the tick will actually read back."""

    def _seed(
        *,
        issues: dict[int, str] | None = None,
        assignments: list[dict[str, Any]] | None = None,
        repo: str = REPO,
    ) -> None:
        for number, issue_state in (issues or {}).items():
            backends.upsert_issue(
                coord_db, repo_name=repo, number=number, title=f"issue {number}",
                state=issue_state,
            )
        for index, row in enumerate(assignments or []):
            coord_db.execute(
                "INSERT INTO assignments "
                "(assignment_id, repo_name, issue_number, issue_title, "
                " machine_name, type, status, dispatched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    # Repo-qualified so a test can seed BOTH repos without the
                    # second call colliding on the assignment_id primary key.
                    row.get("assignment_id", f"a-{repo}-{index}"),
                    repo,
                    row["issue_number"],
                    f"issue {row['issue_number']}",
                    "dellserver",
                    row.get("type", "work"),
                    row["status"],
                    100.0 + index,
                ),
            )
        coord_db.commit()

    return _seed


@pytest.fixture(autouse=True)
def no_tmux(monkeypatch):
    """No live drive sessions unless a test says otherwise."""
    monkeypatch.setattr("coord.drive.list_drive_sessions", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _default_pipeline_labels(monkeypatch):
    """#2839: `add` now also projects `coord`/`status:ready` onto the issue
    via `coord.state.apply_issue_labels` — default that to an inert no-op for
    every test in this file that doesn't care about it (the overwhelming
    majority).

    Without this, `add`'s real label write falls through to `github_ops._gh`
    and, in any test that has ALSO mocked `subprocess.run` (the `launches`
    fixture below, used to capture `coord drive --tmux` argvs across the
    file), lands in that SAME capture — `subprocess.run` is one singleton
    module attribute, so a mock installed for one caller is a mock for
    every caller, `gh` included (see conftest's `_no_live_gh` docstring).
    That polluted `launches` with spurious `gh issue view`/`gh issue edit`
    entries for every test that calls `add` before asserting on `launches`.

    The dedicated `labels` fixture (see the #2839 section below) requests
    this same seam explicitly and, being function-scoped with no dependency
    on this one, resolves after it — so its more specific mock simply
    overrides this default for the handful of tests that actually assert on
    the label call.
    """
    monkeypatch.setattr(
        "coord.state.apply_issue_labels", lambda *a, **k: ([], False)
    )


@pytest.fixture(autouse=True)
def _default_live_issue_sync(monkeypatch):
    """#4365: `add` now ALSO forces a live `github_ops.get_issue` re-read
    for an entry whose cache already shows a merged/closed witness (see
    `_cached_facts_may_be_stale_merged_or_closed`) — default that to an
    inert no-op for every test in this file that doesn't care about it,
    for the exact same reason as `_default_pipeline_labels` right above:
    a real `gh issue view` falling through to `github_ops._gh` lands in
    the SAME `subprocess.run` capture the `launches` fixture uses for
    `coord drive --tmux` argvs, and several `tick`/`reconcile` tests
    `add` an already-merged/closed issue before asserting `launches == []`.

    The two tests that actually exercise this refresh (see the #4365
    section above) monkeypatch `coord.github_ops.get_issue` themselves,
    which — same resolution-order note as `_default_pipeline_labels` —
    simply overrides this default.
    """
    monkeypatch.setattr("coord.github_ops.get_issue", lambda *a, **k: {})


@pytest.fixture(autouse=True)
def tick_lock(monkeypatch, tmp_path) -> Path:
    """Give every test its own tick lock.

    `drive_queue_lock_path()` resolves under the REAL `~/.coord`, so without
    this the suite (a) writes into the developer's home and (b) — worse — two
    concurrent pytest runs on one machine would contend for the same flock and
    one of them would take the "another tick is running" early return, turning
    every tick assertion into a coin flip.
    """
    path = tmp_path / "drive-queue.lock"
    monkeypatch.setattr("coord.filelock.drive_queue_lock_path", lambda: path)
    return path


@pytest.fixture
def evaluation_marker(tmp_path):
    """Seed #3413's last-completed-evaluation clock at a chosen age.

    The real thing only advances when a tick reaches the far side of
    `plan_tick`, so simulating "the queue has not been evaluated in 20
    minutes" by actually waiting 20 minutes is not an option. This writes the
    marker directly (the same JSON `_note_drive_queue_evaluation` writes) and
    returns the absolute timestamp it used, so a test can assert the clock
    later moved PAST it.

    Redirection to `tmp_path` is already guaranteed by conftest's autouse
    `_no_real_drive_queue_evaluation_state`; this fixture only sets the
    marker's CONTENTS, never its location.
    """

    def _seed(*, age_seconds: float) -> float:
        from coord.commands import drive_queue as drive_queue_cmd

        stamped_at = time.time() - age_seconds
        drive_queue_cmd._write_drive_queue_evaluation(
            {"last_evaluated_at": stamped_at, "escalated_at": None}
        )
        return stamped_at

    return _seed


@pytest.fixture(autouse=True)
def block_log(monkeypatch, tmp_path) -> Path:
    """Give every test its own #2235 Phase-0 stall log.

    Same hazard, same fix as `tick_lock` above: `block_log_path()` resolves
    under the REAL `~/.coord`, so without this the suite would append test
    fixtures into the operator's actual two-week evidence file — the one whose
    whole value is that every row in it really happened.
    """
    path = tmp_path / "queue-block-log.jsonl"
    monkeypatch.setenv("COORD_BLOCK_LOG", str(path))
    return path


# #3898 review: `block_log_records` moved to `tests/conftest.py` — this
# module and `tests/test_cli_merge.py` each carried a byte-identical copy.


@pytest.fixture
def live_sessions(monkeypatch):
    def _set(*issues: int) -> None:
        monkeypatch.setattr(
            "coord.drive.list_drive_sessions",
            lambda *a, **k: [{"repo": REPO, "issue": n} for n in issues],
        )

    return _set


class _Launches(list):
    """Captured `coord drive --tmux` argvs, plus the exit the stub should fake."""

    outcome: dict[str, Any]


@pytest.fixture
def launches(monkeypatch) -> _Launches:
    """Capture the `coord drive --tmux` argv instead of running it.

    `subprocess.run` is a single process-wide symbol, so this stub sees
    every subprocess call this module makes — not just the drive launch.
    Since #3282, `remove` also shells out to plain ``tmux`` (``has-session``/
    ``kill-session``, to stop a driver it is orphaning) — a call this fixture
    predates and must not swallow into the launch outcome. Bare ``tmux ...``
    argvs are passed to a fixed "nothing there" default (``has-session``
    exits 1: no session; ``kill-session`` likewise, though `remove`'s own
    tests patch `coord.interactive.tmux_session_alive` directly and never
    reach this path) rather than recorded — `captured` stays exactly what
    its name says, the launch argv only.
    """
    captured = _Launches()
    captured.outcome = {"returncode": 0, "stderr": ""}

    class _Result:
        def __init__(self, returncode: int = 0, stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = ""
            self.stderr = stderr

    def fake_run(argv, **_kw):
        if argv and argv[0] == "tmux":
            return _Result(returncode=1)  # no such session — not a launch
        captured.append(list(argv))
        return _Result(captured.outcome["returncode"], captured.outcome["stderr"])

    monkeypatch.setattr("coord.commands.drive_queue.subprocess.run", fake_run)
    return captured


def queued(issue: int) -> dict | None:
    return state._get_drive_queue_entry_local(REPO, issue)


# ── add ──────────────────────────────────────────────────────────────────────


def test_drive_queue_is_registered_with_every_verb():
    assert "drive-queue" in main.commands
    assert set(main.commands["drive-queue"].commands) == {
        "add", "list", "remove", "move", "status", "tick", "resume",
        "overlap-report", "block-log", "diagnose", "log-intervention",
        # #2607: the roll-pending marker's operator escape hatch.
        "cancel-roll",
        # #3236: the apply-verdict gate's accountable-release verb.
        "apply-verdict",
        # #3339: the refused_premise unblock verb.
        "clear-refusal",
        # #3758: the board-doctor scheduled-sweep harness.
        "sweep",
        # #3875: the board-doctor decision log read-back verb.
        "doctor-log",
        # #3881: the daemon-host investigator's one audited action wrapper.
        "doctor-act",
        # #4216: the per-row out-of-band-rescue note.
        "note",
    }


def test_add_writes_a_row_visible_in_list(cli):
    result = cli("add", REPO, "1650", "--machine", "dellserver", "--after", "1645")
    assert result.exit_code == 0, result.output
    assert f"{REPO}#1650" in result.output

    listed = cli("list")
    assert listed.exit_code == 0, listed.output
    assert f"{REPO}#1650" in listed.output
    assert "machine=dellserver" in listed.output
    assert f"after={REPO}#1645" in listed.output


def test_list_shows_stacked_on_for_a_stacked_row(cli):
    """#4489/#4498: `stacked_on` (`<repo>#<issue>@<sha>`, #4497) is the
    in-flight pre-req a row's Work leg actually branched from instead of
    the repo's base branch — `list` must surface it so an operator can see
    which rows the merge gate is holding, and why."""
    assert cli("add", REPO, "1650").exit_code == 0
    state.update_drive_queue_entry(
        REPO, 1650, stacked_on=f"{REPO}#1645@deadbeef",
    )

    listed = cli("list")
    assert listed.exit_code == 0, listed.output
    assert f"stacked_on={REPO}#1645@deadbeef" in listed.output


def test_list_omits_stacked_on_for_an_ordinary_row(cli):
    """#4489's own regression bar: a row that never stacked (every row in
    a repo with the `stacking: false` default) must not grow a
    `stacked_on=` bit at all."""
    assert cli("add", REPO, "1650").exit_code == 0

    listed = cli("list")
    assert listed.exit_code == 0, listed.output
    assert "stacked_on=" not in listed.output


def test_add_resolves_a_bare_after_against_the_entrys_repo(cli):
    assert cli("add", REPO, "1654", "--after", "1650").exit_code == 0
    assert queued(1654)["after_json"] == [f"{REPO}#1650"]


def test_add_accepts_a_qualified_cross_repo_after(cli):
    assert cli("add", REPO, "1654", "--after", "quadraui#302").exit_code == 0
    assert queued(1654)["after_json"] == ["quadraui#302"]


def test_add_with_a_cycle_exits_non_zero_and_writes_nothing(cli):
    assert cli("add", REPO, "1650", "--after", "1654").exit_code == 0
    before = state._list_drive_queue_local()

    result = cli("add", REPO, "1654", "--after", "1650")
    assert result.exit_code != 0
    assert "cycle" in result.output
    assert state._list_drive_queue_local() == before


def test_add_refuses_a_self_edge(cli):
    result = cli("add", REPO, "1650", "--after", "1650")
    assert result.exit_code != 0
    assert "itself" in result.output
    assert state._list_drive_queue_local() == []


def test_add_refuses_a_repo_coordinator_yml_never_heard_of(cli):
    result = cli("add", "not-a-repo", "1")
    assert result.exit_code != 0
    assert "not in coordinator.yml" in result.output
    assert state._list_drive_queue_local() == []


def test_add_refuses_a_malformed_after_entry(cli):
    result = cli("add", REPO, "1654", "--after", "nonsense")
    assert result.exit_code != 0
    assert "malformed" in result.output
    assert state._list_drive_queue_local() == []


# ── #4365: `add` forces a live re-read of a STALE merged/closed issue ───────
#
# `coord drive-queue remove` + `add` is the documented remedy for a reopened
# issue, but neither write used to touch the SEPARATE `issues` cache row
# `IssueFacts.landed`/`.reopened` reads off — only `coord serve`'s own
# periodic issues-sync tick refreshed that, so a requeue landing between
# ticks kept reading whatever that tick last cached (coord-tui#134: a
# `merged` row surviving a reopen for ~50 minutes, re-latching the freshly
# re-queued entry straight to `done`).


def test_add_force_refreshes_a_stale_merged_issue_from_a_live_reopen(
    cli, seed, monkeypatch, coord_db
):
    # The cache currently thinks 1753 is closed, off a merged work-like row
    # — exactly the stale shape `remove` + `add` on a reopened issue hits.
    seed(
        issues={1753: "closed"},
        assignments=[{"issue_number": 1753, "status": "merged"}],
    )

    calls: list[tuple[str, int]] = []

    def _fake_get_issue(repo_github, issue_number):
        calls.append((repo_github, issue_number))
        return {
            "number": issue_number,
            "title": "t",
            "body": "",
            "state": "OPEN",
            "milestone": None,
            "labels": [],
            "stateReason": "REOPENED",
        }

    monkeypatch.setattr("coord.github_ops.get_issue", _fake_get_issue)

    result = cli("add", REPO, "1753")
    assert result.exit_code == 0, result.output
    # Resolved via `cfg`, not the bare coordinator.yml `name:` (#2839's same
    # concern — `gh` needs `[HOST/]OWNER/REPO`).
    assert calls == [("john/claude-coordinator", 1753)]

    row = coord_db.execute(
        "SELECT state, state_reason FROM issues WHERE repo_name = ? AND number = ?",
        (REPO, 1753),
    ).fetchone()
    assert row["state"] == "open"
    assert row["state_reason"] == "reopened"


def test_add_does_not_force_a_live_read_for_an_issue_that_never_merged_or_closed(
    cli, monkeypatch
):
    """The common path (a fresh issue, never done before) must stay exactly
    as cheap as before #4365 — no GitHub round trip when the cache has
    nothing stale to correct.
    """
    calls: list[Any] = []
    monkeypatch.setattr(
        "coord.github_ops.get_issue",
        lambda *a, **k: calls.append(a) or {},
    )

    result = cli("add", REPO, "1650")
    assert result.exit_code == 0, result.output
    assert calls == []


# ── #2839: enqueueing projects `coord` + `status:ready` onto the issue ───────
#
# Pipeline membership IS the `coord` label (`coord untrack`'s own help text)
# but `drive_queue_add` used to write only the board row — GitHub never heard
# about it, so a queued issue could sit invisible in the Pipeline until an
# operator ran `coord track` by hand. This mirrors `coord track`'s own label
# write on every `add`: idempotent (asserted via `test_add_writes_a_row...`'s
# sibling below re-running cleanly), non-blocking on a GitHub outage, and
# never re-applied to an entry that is already running (#2821 was mid-drive
# with `coord` but no `status:*` — forcing `status:ready` back onto it would
# misrepresent it as not-yet-started).


@pytest.fixture
def labels(monkeypatch):
    """Capture ``coord.state.apply_issue_labels`` calls instead of touching GitHub."""
    calls: list[dict[str, Any]] = []

    def _fake(repo_name, issue_number, *, add, remove, repo_github=None):
        calls.append(
            {
                "repo_name": repo_name,
                "issue_number": issue_number,
                "add": add,
                "remove": remove,
                "repo_github": repo_github,
            }
        )
        return (sorted(add), True)

    monkeypatch.setattr("coord.state.apply_issue_labels", _fake)
    return calls


def test_add_applies_coord_and_status_ready_on_a_fresh_issue(cli, labels):
    result = cli("add", REPO, "1650")
    assert result.exit_code == 0, result.output
    assert len(labels) == 1
    call = labels[0]
    assert call["repo_name"] == REPO
    assert call["issue_number"] == 1650
    assert call["add"] == {"coord", "status:ready"}
    assert call["remove"] == {"status:refining", "status:backlog"}
    # #2839 review: the RESOLVED GitHub slug, not the bare coordinator.yml
    # `name:`. The two diverge in `_CONFIG_YAML` above exactly as they do in
    # this repo's own `coordinator.example.yml` (`name: code-coordinator` vs
    # `github: JDonaghy/claude-coordinator`), and `gh issue edit --repo`
    # requires `[HOST/]OWNER/REPO` — handing it `claude-coordinator` errors
    # out, so the label would never land for precisely the repos #2839 was
    # filed about.
    assert call["repo_github"] == "john/claude-coordinator"


def test_add_survives_a_failing_label_write(cli, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("gh unreachable")

    monkeypatch.setattr("coord.state.apply_issue_labels", _boom)
    result = cli("add", REPO, "1650")
    assert result.exit_code == 0, result.output
    assert f"{REPO}#1650" in result.output
    # The board row is the source of truth for queue membership — it must
    # land even though the label write (a projection of it) failed.
    assert queued(1650) is not None


def test_add_labels_gh_with_the_resolved_slug_not_the_local_repo_name(cli, monkeypatch):
    """#2839 review (blocking): the slug that actually reaches the forge.

    The `labels` fixture above stubs `coord.state.apply_issue_labels`, so it
    can only see what the CLI *asked* for — it cannot catch a `repo_github`
    that is wrong by the time `gh` runs. This test un-stubs that seam and
    lets the real `apply_issue_labels` ->
    `_apply_issue_labels_local` -> `github_ops.change_issue_labels` chain run,
    stubbing only the last hop (which shells out to
    `gh issue edit --repo <slug>`, and `gh` rejects anything that is not
    `[HOST/]OWNER/REPO`).

    `_CONFIG_YAML` deliberately diverges `name: claude-coordinator` from
    `github: john/claude-coordinator`, the same way this repo's own
    `coordinator.example.yml` does. If `add` ever regresses to passing
    `repo_github=None`, `_apply_issue_labels_local`'s `repo_github or
    repo_name` fallback hands `gh` the bare local name, `gh` errors, and the
    best-effort helper silently swallows it — the #2839 label never lands,
    only now without a traceback.
    """
    seen: list[str] = []

    def _fake_change_issue_labels(slug, issue_number, *, add, remove):
        seen.append(slug)
        return (sorted(add), True)

    monkeypatch.setattr("coord.state.apply_issue_labels", _REAL_APPLY_ISSUE_LABELS)
    monkeypatch.setattr(
        "coord.github_ops.change_issue_labels", _fake_change_issue_labels
    )

    result = cli("add", REPO, "1650")
    assert result.exit_code == 0, result.output
    assert seen == ["john/claude-coordinator"]


def test_add_survives_a_config_that_will_not_load(cli, monkeypatch, labels):
    """#2839 review (iteration 1): a config-load failure must not kill `add`.

    `_load_config` reports a `ConfigError` — a thin client's
    `fetch_remote_config` timing out against a momentarily-unreachable board
    daemon, a briefly-unreadable `coordinator.yml` — as `click.echo(...)` +
    `sys.exit(2)`, i.e. `SystemExit`, which is a `BaseException` and so
    escapes a bare `except Exception`. The enqueue must still succeed (the
    board row is the source of truth), and the label write must still be
    attempted, degraded to an unresolved slug rather than skipped.
    """
    from coord.commands import _common

    def _boom_exit(*_a, **_k):
        raise SystemExit(2)

    monkeypatch.setattr(_common, "_load_config", _boom_exit)

    result = cli("add", REPO, "1650")
    assert result.exit_code == 0, result.output
    assert queued(1650) is not None
    assert len(labels) == 1
    assert labels[0]["add"] == {"coord", "status:ready"}
    # No config to resolve `name:` -> `github:` with, and `claude-coordinator`
    # is not itself a slug, so this degrades to the `repo_name` fallback
    # rather than inventing one.
    assert labels[0]["repo_github"] is None


@pytest.mark.parametrize(
    ("repo_arg", "expected"),
    [
        # Known local name -> its `github:` slug, even when the two diverge.
        (REPO, "john/claude-coordinator"),
        # Unknown to coordinator.yml but already a slug: usable as-is (the
        # same fallback `_resolve_repo_slug` validates).
        ("someone/untracked-repo", "someone/untracked-repo"),
        # Unknown AND not a slug: unresolvable, so say so instead of guessing.
        ("typo-repo", None),
    ],
)
def test_resolve_repo_slug_best_effort(config_file: Path, repo_arg, expected):
    """The non-fatal sibling of `_resolve_repo_slug` never calls `sys.exit`."""
    from coord.commands._common import _load_config, resolve_repo_slug_best_effort

    cfg = _load_config(config_file)
    assert resolve_repo_slug_best_effort(cfg, repo_arg) == expected
    # `config=None` (the fail-open path) degrades, it does not explode.
    assert resolve_repo_slug_best_effort(None, repo_arg) == (
        repo_arg if "/" in repo_arg else None
    )


def test_add_does_not_relabel_an_already_running_entry(cli, labels):
    assert cli("add", REPO, "1650").exit_code == 0
    labels.clear()
    state.update_drive_queue_entry(REPO, 1650, state=STATE_RUNNING)

    result = cli("add", REPO, "1650", "--machine", "dellserver")
    assert result.exit_code == 0, result.output
    assert labels == []


# ── #2247: predicted file-overlap ordering ───────────────────────────────────
#
# The acceptance bar from the issue, driven end to end through the real CLI:
# two issues declaring the same file are ORDERED (never refused), an unrelated
# pair still runs in parallel, and an issue that declares nothing behaves
# exactly as it did before the feature existed.


@pytest.fixture
def declare(coord_db):
    """Give an issue a `## Files` block in the local issue cache."""

    def _declare(number: int, *files: str, repo: str = REPO) -> None:
        body = "## Files\n" + "".join(f"- `{f}`\n" for f in files)
        backends.upsert_issue(
            coord_db, repo_name=repo, number=number, title=f"issue {number}",
            body=body, state="open",
        )
        coord_db.commit()

    return _declare


@pytest.fixture
def branch_diff(monkeypatch):
    """Stub the ONE process boundary the predictor's ground-truth leg uses."""

    def _set(mapping: dict[str, list[str]]) -> None:
        monkeypatch.setattr(
            "coord.github_ops.get_compare_files",
            lambda repo, base, head: mapping.get(head),
        )

    return _set


def test_two_issues_declaring_the_same_file_are_ordered_not_refused(cli, declare):
    declare(306, "quadraui/tests/tui_example_driver.rs")
    declare(307, "quadraui/tests/tui_example_driver.rs")

    assert cli("add", REPO, "306").exit_code == 0
    result = cli("add", REPO, "307")

    assert result.exit_code == 0, result.output
    assert queued(307)["after_json"] == [f"{REPO}#306"]
    # The REASON is recorded, not just the edge — an unexplained auto-`--after`
    # is one an operator deletes.
    assert "predicted file overlap (#2247)" in result.output
    assert "tui_example_driver.rs" in result.output
    assert "predicted file overlap (#2247)" in queued(307)["last_reason"]
    # ORDER, never REFUSE: the incumbent is untouched and both rows are queued.
    assert queued(306)["after_json"] == []
    assert len(state._list_drive_queue_local()) == 2


def test_a_surface_only_collision_yields_no_after_edge(tmp_path: Path, declare):
    """#4154: `drive-queue add` must not chain `--after` on a collision that
    falls entirely on a declared `integration_surfaces` path (#4151) —
    unlike the plain-file collision above, two branches that only touch a
    mechanically-regenerated fixture are not doing conflicting work."""
    config_path = tmp_path / "coordinator.yml"
    config_path.write_text(
        f"""\
repos:
  - name: {REPO}
    github: john/claude-coordinator
    default_branch: main
    integration_surfaces:
      - paths: [scripts/backend_loc_baseline.json]
        regen: "python3 scripts/backend_loc_ratchet.py --write"
        check: "python3 scripts/backend_loc_ratchet.py"
machines:
  - name: dellserver
    host: dellserver
    repos: [{REPO}]
"""
    )

    def run(*args: str):
        return CliRunner().invoke(
            main, ["drive-queue", *args, "--config", str(config_path)]
        )

    declare(306, "scripts/backend_loc_baseline.json")
    declare(307, "scripts/backend_loc_baseline.json")

    assert run("add", REPO, "306").exit_code == 0
    result = run("add", REPO, "307")

    assert result.exit_code == 0, result.output
    assert queued(307)["after_json"] == []
    assert "overlap" not in result.output


def test_an_unrelated_pair_still_runs_in_parallel(cli, declare):
    declare(306, "coord/drive_queue.py")
    declare(307, "tui/src/main.rs")

    assert cli("add", REPO, "306").exit_code == 0
    result = cli("add", REPO, "307")

    assert result.exit_code == 0, result.output
    assert queued(307)["after_json"] == []
    assert "overlap" not in result.output


def test_an_issue_that_declares_nothing_behaves_exactly_as_before(cli, declare):
    declare(306, "coord/drive_queue.py")
    assert cli("add", REPO, "306").exit_code == 0

    result = cli("add", REPO, "307")  # no issue row at all → no prediction
    assert result.exit_code == 0, result.output
    assert queued(307)["after_json"] == []


def test_overlap_ordering_can_be_opted_out_of(cli, declare):
    declare(306, "coord/drive_queue.py")
    declare(307, "coord/drive_queue.py")
    assert cli("add", REPO, "306").exit_code == 0

    result = cli("add", REPO, "307", "--no-predict-overlap")
    assert result.exit_code == 0, result.output
    assert queued(307)["after_json"] == []


# ── #2339: the zero-commit-ADVISORY preflight on `add` ───────────────────────
#
# space-invaders#3: five `drive-queue add`/relaunch cycles over ~8 hours
# against a work row that had been terminally ADVISORY since the first one.
# Only `coord retry <aid>` clears that row, and nothing in `add`'s output had
# ever named it — the operator found the cause by reading a run log by hand.


def _advisory_row(issue: int, aid: str = "adv-1") -> dict:
    return {"issue_number": issue, "status": "advisory", "assignment_id": aid}


def test_add_names_coord_retry_for_a_terminal_advisory_work_row(cli, seed):
    seed(issues={3: "open"}, assignments=[_advisory_row(3, "adv-space-3")])

    result = cli("add", REPO, "3")

    assert result.exit_code == 0, result.output
    # The write still happened — this is an advisory, never a refusal.
    assert queued(3) is not None
    assert "queued claude-coordinator#3" in result.output
    # ... and the one command that actually clears the row is named, with the
    # real assignment id, not a placeholder the operator has to go look up.
    assert "coord retry adv-space-3" in result.output
    assert "ADVISORY" in result.output
    assert "#1606" in result.output


def test_add_says_nothing_extra_for_an_ordinary_issue(cli, seed):
    seed(issues={3: "open"}, assignments=[{"issue_number": 3, "status": "running"}])

    result = cli("add", REPO, "3")

    assert result.exit_code == 0, result.output
    assert "coord retry" not in result.output
    assert result.output.strip() == "queued claude-coordinator#3"


def test_add_onto_a_blocked_entry_says_it_did_not_requeue_it(cli, seed):
    seed(issues={3: "open"}, assignments=[_advisory_row(3, "adv-space-3")])
    assert cli("add", REPO, "3").exit_code == 0
    state._update_drive_queue_entry_local(
        REPO,
        3,
        state=STATE_BLOCKED,
        attempts=2,
        last_reason=(
            "work adv-space-3 exited ADVISORY with no commits on its branch "
            "(2/2 attempts) — nothing was pushed, so there is nothing to test"
        ),
    )

    result = cli("add", REPO, "3")

    assert result.exit_code == 0, result.output
    # The upsert leaves run state alone, so the entry is still blocked and
    # will NOT launch — say so instead of echoing a bare "queued".
    assert queued(3)["state"] == STATE_BLOCKED
    assert queued(3)["attempts"] == 2
    assert "did NOT requeue it" in result.output
    assert f"coord drive-queue remove {REPO} 3" in result.output
    # And the root cause is still named ahead of the mechanical reset.
    assert "coord retry adv-space-3" in result.output
    assert "zero commits" in result.output


def test_add_preflight_survives_an_unreadable_board(cli, seed, monkeypatch):
    seed(issues={3: "open"}, assignments=[_advisory_row(3)])
    monkeypatch.setattr(
        "coord.drive_state.BoardFetcher.fetch",
        lambda self: (_ for _ in ()).throw(RuntimeError("daemon down")),
    )

    result = cli("add", REPO, "3")

    assert result.exit_code == 0, result.output
    assert "queued claude-coordinator#3" in result.output


# ── #2377/#4554: don't refuse — resume on an already-fixed PR instead ───────
#
# The live incident #2377 first closed: claude-coordinator#2283's drive-queue
# entry was `blocked` on the #2363 empty-branch-death signature, and the
# recommended remedy was a blind `coord drive-queue remove 2283 && coord
# drive-queue add 2283` — blind to PR #2353 already carrying the correctly
# re-authored, all-green work. `_existing_pr_match` owns the real `gh pr
# list` + checks read (covered separately via `coord.github_ops`); these
# mock it directly at the one chokepoint `add` calls through, same posture
# `test_add_preflight_survives_an_unreadable_board` above takes for the board
# fetch.
#
# #4554: `add` used to REFUSE outright for both the green and red shapes
# here, which dropped the row entirely and left every `--after` dependent
# waiting on a prerequisite nothing queued any more (quadraui#4102/#4139).
# `add` now queues the row instead, echoing a resume note describing what
# the next dispatch will do (fix forward, or straight to merge) rather than
# refusing — but only once it has confirmed the board actually carries a
# work-like row for this (repo, issue), the one fact that makes resuming on
# the matched PR's branch safe (#4554 review). Every test below seeds one
# via `seed(assignments=[...])` for exactly that reason; the "no board work
# row" refusal this guards gets its OWN coverage further down.


def test_add_accepts_a_requeue_over_an_already_green_pr_and_resumes_toward_merge(
    cli, seed, monkeypatch
):
    from coord.drive_queue import ExistingPrMatch

    seed(
        issues={2283: "open"},
        assignments=[{"issue_number": 2283, "status": "done"}],
    )
    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=2353,
            branch="test-author-ms-65-slice-2283",
            url="https://github.com/example/claude-coordinator/pull/2353",
            all_green=True,
        ),
    )

    result = cli("add", REPO, "2283")

    assert result.exit_code == 0, result.output
    assert "2353" in result.output
    assert "coord merge --only" in result.output
    assert "drive-queue remove" not in result.output
    # Queued, never left unowned.
    assert queued(2283) is not None


def test_add_accepts_a_requeue_over_a_pr_with_red_checks_and_resumes_toward_a_fix(
    cli, seed, monkeypatch
):
    """#4554: a red/stale-checks PR no longer refuses the `add` either — the
    next dispatch resumes on the SAME branch (`state.work_aid` is already
    set from the leg that produced it) and `decide()` dispatches a fix
    forward from the red check(s), never a new Work leg."""
    from coord.drive_queue import ExistingPrMatch

    seed(
        issues={2283: "open"},
        assignments=[{"issue_number": 2283, "status": "failed"}],
    )
    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=2353,
            branch="test-author-ms-65-slice-2283",
            url="https://github.com/example/claude-coordinator/pull/2353",
            all_green=False,
        ),
    )

    result = cli("add", REPO, "2283")

    assert result.exit_code == 0, result.output
    assert "2353" in result.output
    assert "fix forward" in result.output
    assert "coord merge --only" not in result.output
    assert queued(2283) is not None


def test_add_proceeds_normally_when_no_existing_pr_matches(cli, seed, monkeypatch):
    """Today's only behaviour, unchanged, when the #2377 check finds
    nothing — explicit here (rather than relying only on the fail-open
    `gh`-less default) so a future change to `_existing_pr_match` can't
    silently start refusing every `add`."""
    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: None,
    )
    seed(issues={3: "open"})

    result = cli("add", REPO, "3")

    assert result.exit_code == 0, result.output
    assert "queued claude-coordinator#3" in result.output
    assert queued(3) is not None


def test_add_refuses_an_existing_pr_with_no_board_work_row(cli, seed, monkeypatch):
    """#4554 review: `existing_pr_add_resume_note`'s whole "safe to
    resume" claim rests on the board already carrying a WORK_LIKE row for
    this (repo, issue) — `decide()` only ever resumes on the existing
    branch when `state.work_aid` is set, and `project()` takes that
    straight off the board's own assignment rows, never off the PR. A PR
    can exist on the conventional branch with NO such row at all: one a
    human authored by hand, one filed under a different issue key, or one
    created outside the coordinator entirely. Queuing over one of those
    would dispatch a fresh Work leg and clobber it — exactly the #2377
    clobber this add must still refuse, the one case `add` no longer gets
    to skip that refusal for."""
    from coord.drive_queue import ExistingPrMatch

    seed(issues={2283: "open"})  # no `assignments=` — no board work row
    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=2353,
            branch="test-author-ms-65-slice-2283",
            url="https://github.com/example/claude-coordinator/pull/2353",
            all_green=True,
        ),
    )

    result = cli("add", REPO, "2283")

    assert result.exit_code != 0
    assert "refusing to queue claude-coordinator#2283" in result.output
    assert "2353" in result.output
    assert "no work/fix leg on record" in result.output
    assert queued(2283) is None


def test_add_on_a_repo_with_no_ci_at_all_does_not_refuse_the_existing_pr(
    cli, seed, monkeypatch
):
    """#4479: a repo with zero GitHub Actions workflows (the
    beekeeper-quadraui fork) can never produce a non-empty `gh pr checks`
    response for ANY PR — `_existing_pr_match`'s own `all_green` used to read
    every such empty check list as unconditionally not-green, which refused
    `add` forever with no way to clear it (the reported incident: #18, #20,
    #21, #22, #23 each needed a manual remove+add).

    `_no_existing_pr_match` (conftest, autouse) defaults `_existing_pr_match`
    to "no PR found" for every other test in this file — restored here to
    the genuine implementation (`_REAL_EXISTING_PR_MATCH`, imported at
    module load time, before any monkeypatching) so the fix at the
    `github_ops`/`GitHubCi` boundary this test actually targets is exercised
    for real, not bypassed."""
    seed(
        issues={2283: "open"},
        assignments=[{"issue_number": 2283, "status": "done"}],
    )
    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match", _REAL_EXISTING_PR_MATCH
    )
    monkeypatch.setattr(
        "coord.github_ops.find_open_pr_for_branch_patterns",
        lambda repo_github, patterns: {
            "number": 2353,
            "headRefName": "issue-2283-foo",
            "url": "https://github.com/john/claude-coordinator/pull/2353",
        },
    )
    monkeypatch.setattr(
        "coord.ci_github.GitHubCi.list_checks_for_pr",
        lambda self, repo, number: [],
    )
    monkeypatch.setattr(
        "coord.ci_github.GitHubCi.expects_checks",
        lambda self, repo, number: False,
    )

    result = cli("add", REPO, "2283")

    assert result.exit_code == 0, result.output
    assert "queued claude-coordinator#2283" in result.output


def test_add_on_a_repo_that_declares_ci_resumes_toward_a_fix_on_empty_checks(
    cli, seed, monkeypatch
):
    """The sibling case: a repo that DOES declare CI but reports zero checks
    for the existing PR is #1904's `checks_absent` reading — CI was expected
    and never showed up, not "no CI gate" — so `_existing_pr_match` still
    reads `all_green=False` here. #4554: that no longer refuses the `add`
    either; it queues and resumes toward a fix forward like any other red
    PR."""
    seed(
        issues={2283: "open"},
        assignments=[{"issue_number": 2283, "status": "failed"}],
    )
    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match", _REAL_EXISTING_PR_MATCH
    )
    monkeypatch.setattr(
        "coord.github_ops.find_open_pr_for_branch_patterns",
        lambda repo_github, patterns: {
            "number": 2353,
            "headRefName": "issue-2283-foo",
            "url": "https://github.com/john/claude-coordinator/pull/2353",
        },
    )
    monkeypatch.setattr(
        "coord.ci_github.GitHubCi.list_checks_for_pr",
        lambda self, repo, number: [],
    )
    monkeypatch.setattr(
        "coord.ci_github.GitHubCi.expects_checks",
        lambda self, repo, number: True,
    )

    result = cli("add", REPO, "2283")

    assert result.exit_code == 0, result.output
    assert "2353" in result.output
    assert "fix forward" in result.output
    assert queued(2283) is not None


def test_add_metadata_update_on_a_waiting_entry_with_a_matching_pr_is_not_refused(
    cli, seed, monkeypatch
):
    """Review finding on #2377: the existing-PR refusal must only gate the
    two shapes that can actually relaunch a drive (a fresh insert, or a
    requeue over an already-stuck `blocked`/`failed` row) — not an ordinary
    metadata upsert over a live `waiting` entry. #1753's own queue row
    already pushed a healthy, not-yet-green PR on the expected Work -> Test
    -> Review -> Merge path by the time an operator tweaks `--hold-after`;
    that must keep working."""
    from coord.drive_queue import ExistingPrMatch

    seed(issues={1753: "open"})
    cli("add", REPO, "1753")
    assert queued(1753)["state"] == "waiting"

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=4242,
            branch="issue-1753-some-fix",
            url="https://github.com/example/claude-coordinator/pull/4242",
            all_green=True,
        ),
    )

    result = cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")

    assert result.exit_code == 0, result.output
    assert queued(1753)["hold_after"] == 1
    assert queued(1753)["hold_reason"] == "deploy"


def test_add_metadata_update_on_a_running_entry_with_a_matching_pr_is_not_refused(
    cli, seed, monkeypatch
):
    """Same as above, but for a `running` entry — the common, healthy case
    the review finding calls out explicitly: a worker is still mid-flight on
    its own branch/PR and an operator changes `--machine` or similar without
    requesting any relaunch."""
    from coord.drive_queue import ExistingPrMatch

    seed(issues={1753: "open"})
    cli("add", REPO, "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state=STATE_RUNNING)

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=4242,
            branch="issue-1753-some-fix",
            url="https://github.com/example/claude-coordinator/pull/4242",
            all_green=True,
        ),
    )

    result = cli("add", REPO, "1753", "--machine", "dellserver")

    assert result.exit_code == 0, result.output
    assert queued(1753)["state"] == STATE_RUNNING
    assert queued(1753)["machine"] == "dellserver"


def test_add_accepts_a_requeue_over_an_already_blocked_entry_with_a_green_pr(
    cli, seed, monkeypatch
):
    """#4554: the one case an in-place `add` IS used for a relaunch-adjacent
    purpose — bumping `--max-fix-rounds` on an already-stuck row (#2972) —
    used to hit the #2377 refusal; it now queues the row and resumes toward
    merge instead, the same as a true fresh insert does."""
    from coord.drive_queue import ExistingPrMatch

    seed(
        issues={1753: "open"},
        assignments=[{"issue_number": 1753, "status": "done"}],
    )
    cli("add", REPO, "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state=STATE_BLOCKED)

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=4242,
            branch="issue-1753-some-fix",
            url="https://github.com/example/claude-coordinator/pull/4242",
            all_green=True,
        ),
    )

    result = cli("add", REPO, "1753", "--max-fix-rounds", "3")

    assert result.exit_code == 0, result.output
    assert "4242" in result.output
    assert f"coord merge --only {REPO}#1753" in result.output
    assert queued(1753) is not None


def test_add_accepts_a_requeue_over_a_blocked_entry_with_a_green_pr_missing_gates(
    cli, seed, monkeypatch
):
    """#3539's actual end-to-end fix, driven through the real CLI: the exact
    shape `test_add_still_refuses_a_requeue_over_an_already_blocked_entry_
    with_a_green_pr` above pins as a REFUSAL (a `blocked` entry with a green
    matching PR) must now instead be ACCEPTED when that PR's Test and/or
    Review were never recorded — the quadraui#1109/PR#1253 incident: CI
    green, `coord gates` showing both BLOCKED, and the old 'merge it
    instead' advice impossible (`coord merge --only` itself refused). The
    `add` must succeed and print the new resume note naming the PR and the
    still-missing gate(s), never the #2377 refusal exception."""
    from coord.drive_queue import ExistingPrMatch

    seed(
        issues={1753: "open"},
        assignments=[{"issue_number": 1753, "status": "done"}],
    )
    cli("add", REPO, "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state=STATE_BLOCKED)

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=4242,
            branch="issue-1753-some-fix",
            url="https://github.com/example/claude-coordinator/pull/4242",
            all_green=True,
            missing_gates=("review", "test"),
        ),
    )

    result = cli("add", REPO, "1753", "--max-fix-rounds", "3")

    assert result.exit_code == 0, result.output
    assert "4242" in result.output
    assert "resuming on existing PR #4242" in result.output
    assert "review and test" in result.output
    assert "gates are not yet recorded" in result.output
    assert f"coord gates {REPO} 1753" in result.output
    # Accepted, not refused — never the #2377 merge-it exception text.
    assert f"coord merge --only {REPO}#1753" not in result.output
    assert queued(1753) is not None


def test_add_over_a_blocked_entry_writes_an_operator_requeued_block_log_event(
    cli, seed, monkeypatch, block_log
):
    """The attribution tests in `tests/test_board_doctor.py` build the
    block-log events directly and bypass the command entirely — this
    drives the actual `coord drive-queue add` invocation through the
    Click runner and confirms IT is what writes the `operator_requeued`
    event, not just that `operator_resolution_event` works when called by
    hand."""
    from coord.drive_queue import ExistingPrMatch

    seed(
        issues={1753: "open"},
        assignments=[{"issue_number": 1753, "status": "done"}],
    )
    cli("add", REPO, "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state=STATE_BLOCKED)

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=4242,
            branch="issue-1753-some-fix",
            url="https://github.com/example/claude-coordinator/pull/4242",
            all_green=True,
            missing_gates=("review", "test"),
        ),
    )

    result = cli("add", REPO, "1753", "--max-fix-rounds", "3")
    assert result.exit_code == 0, result.output

    records = block_log_records(block_log)
    resolve_records = [r for r in records if r.get("event") == "resolve"]
    assert len(resolve_records) == 1
    assert resolve_records[0]["key"] == f"{REPO}#1753"
    assert resolve_records[0]["resolution"] == "operator_requeued"
    assert resolve_records[0]["human_acted"] is True
    assert resolve_records[0]["from_state"] == STATE_BLOCKED


def test_add_resume_note_names_a_single_missing_gate_in_the_singular(
    cli, seed, monkeypatch
):
    """Same accept path, but only ONE gate missing — the note's wording must
    track the singular/plural split (`existing_pr_resume_note`'s own
    ``'gate is' if len(...) == 1 else 'gates are'`` branch)."""
    from coord.drive_queue import ExistingPrMatch

    seed(
        issues={1753: "open"},
        assignments=[{"issue_number": 1753, "status": "done"}],
    )

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=4242,
            branch="issue-1753-some-fix",
            url="https://github.com/example/claude-coordinator/pull/4242",
            all_green=True,
            missing_gates=("test",),
        ),
    )

    result = cli("add", REPO, "1753")

    assert result.exit_code == 0, result.output
    assert "resuming on existing PR #4242" in result.output
    assert "test gate is not yet recorded" in result.output


def test_blocked_escalation_command_proposes_merge_over_requeue_when_pr_is_green(
    monkeypatch, config_file,
):
    """The exact #2283 incident, pinned at the function the tick's escalation
    writer actually calls — the one field (`drive_escalations.
    proposed_command`) `coord decide`'s one-key execution and the
    `decisions` report's "Recommended" option both read verbatim."""
    from coord.commands.drive_queue import _blocked_escalation_command
    from coord.drive_queue import ExistingPrMatch, entry_key

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=2353,
            branch="test-author-ms-65-slice-2283",
            url="https://github.com/example/claude-coordinator/pull/2353",
            all_green=True,
        ),
    )
    reason = (
        "acceptance author aid-1 exited DONE, but its branch "
        "'test-author-ms-65-slice-2283' carries no commits, 3 time(s) in a "
        "row (budget 3, #2334) — nothing was authored, so there is no slice "
        "to land, and retrying has not produced a different outcome.\n"
        "   inspect: coord log aid-1 --machine dellserver\n"
        "   this needs an operator decision: re-author by hand (coord "
        "acceptance author claude-coordinator 65 --issue 2283), or re-run "
        "coord drive with --no-acceptance to skip JIT authoring."
    )
    key = entry_key(REPO, 2283)

    command = _blocked_escalation_command(None, key, reason, config_path=config_file)

    assert command == f"coord merge --only {REPO}#2283"
    assert "drive-queue remove" not in command
    assert "drive-queue add" not in command


def test_blocked_escalation_command_still_requeues_when_no_pr_matches(
    monkeypatch, config_file,
):
    """#2377's unconditional default, pinned at the same function: no PR on
    the conventional branch name(s) — today's `remove && add` requeue,
    unchanged."""
    from coord.commands.drive_queue import _blocked_escalation_command
    from coord.drive_queue import entry_key

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: None,
    )
    reason = (
        "work adv-1 exited ADVISORY with no commits on its branch "
        "(3/3 attempts) — nothing was pushed, so there is nothing to test, "
        "review, or merge, and retrying has not produced a different outcome."
    )
    key = entry_key(REPO, 1762)

    command = _blocked_escalation_command(None, key, reason, config_path=config_file)

    assert command == (
        f"coord drive-queue remove {REPO} 1762 && coord drive-queue add {REPO} 1762"
    )


def test_blocked_escalation_command_proposes_a_plain_add_when_pr_is_green_but_ungated(
    monkeypatch, config_file,
):
    """#3539's non-blocking follow-up: a green PR whose gates were never
    recorded makes `existing_pr_relaunch_remedy` return `None` for a REASON
    other than 'no PR matched' (see that function's own docstring). This
    call site must not conflate the two `None` shapes and fall through to
    `_requeue_command`'s blind `remove && add` — that would discard a
    completed, green work cycle for nothing. It must propose a plain `add`
    (no `remove` first) instead, same as the #3539 `drive-queue add` fix
    itself resumes on."""
    from coord.commands.drive_queue import _blocked_escalation_command
    from coord.drive_queue import ExistingPrMatch, entry_key

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=1253,
            branch="issue-1109-fix",
            url="https://github.com/example/quadraui/pull/1253",
            all_green=True,
            missing_gates=("review", "test"),
        ),
    )
    reason = (
        "work adv-1 exited ADVISORY with no commits on its branch "
        "(3/3 attempts) — nothing was pushed, so there is nothing to test, "
        "review, or merge, and retrying has not produced a different outcome."
    )
    key = entry_key(OTHER_REPO, 1109)

    command = _blocked_escalation_command(None, key, reason, config_path=config_file)

    assert command == f"coord drive-queue add {OTHER_REPO} 1109"
    assert "remove" not in command


# ── #3719: what a refusal park's escalation proposes ────────────────────────
#
# `_refusal_park_escalation_command` delegates the mechanical half to
# `_blocked_escalation_command` (so #2377's open-PR check and #3539's
# plain-`add` carve-out apply) and prepends `clear-refusal` ONLY when the
# delegated tail would actually redispatch AND the refusal is a premise one.
# That branch selector is a substring sniff on the tail, so both of its
# negative legs are pinned here: a wording change in
# `existing_pr_relaunch_remedy`/`merge_gate_remedy_command` that silently
# flipped either direction would otherwise leave the suite green.


def test_refusal_park_command_prepends_clear_refusal_for_a_premise_requeue(
    monkeypatch, config_file,
):
    """The positive leg: premise refusal, nothing dispatched out of band, so
    the tail is the blind requeue — `coord drive`'s `decide()` reads the
    latest work row's own status, so the requeue must be preceded by the
    `clear-refusal` that records the premise holds now (#3339)."""
    from coord.commands.drive_queue import _refusal_park_escalation_command
    from coord.drive_queue import entry_key

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: None,
    )
    command = _refusal_park_escalation_command(
        None, entry_key(REPO, 4219), "refused on the issue's own false premise",
        "premise", config_path=config_file,
    )

    assert command.startswith(f"coord drive-queue clear-refusal {REPO} 4219 ")
    assert command.index("clear-refusal") < command.index("drive-queue remove")
    assert command.endswith(
        f"coord drive-queue remove {REPO} 4219 && coord drive-queue add {REPO} 4219"
    )


def test_refusal_park_command_omits_clear_refusal_for_a_policy_refusal(
    monkeypatch, config_file,
):
    """A `refused_policy` verdict (#2234) has no `clear-refusal` equivalent —
    it is cleared by retargeting the GitHub issue by hand, which no CLI
    command expresses — so the proposed command is the delegated tail
    unchanged. #2871's stale-refusal bypass makes that plain requeue
    genuinely work once the retarget lands."""
    from coord.commands.drive_queue import _refusal_park_escalation_command
    from coord.drive_queue import entry_key

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: None,
    )
    command = _refusal_park_escalation_command(
        None, entry_key(REPO, 4220), "refused: the deliverable is coordinator-only",
        "policy", config_path=config_file,
    )

    assert command == (
        f"coord drive-queue remove {REPO} 4220 && coord drive-queue add {REPO} 4220"
    )
    assert "clear-refusal" not in command


def test_refusal_park_command_omits_clear_refusal_when_the_tail_wont_redispatch(
    monkeypatch, config_file,
):
    """#2377's leg, reached through a premise refusal: an out-of-band green PR
    already exists for this entry, so the tail is `coord merge --only` and
    nothing is redispatched. Prepending `clear-refusal` there would assert a
    rechecked premise to unblock a dispatch that is not going to happen."""
    from coord.commands.drive_queue import _refusal_park_escalation_command
    from coord.drive_queue import ExistingPrMatch, entry_key

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: ExistingPrMatch(
            number=4321,
            branch="issue-4219-prereq-landed",
            url="https://github.com/example/claude-coordinator/pull/4321",
            all_green=True,
        ),
    )
    command = _refusal_park_escalation_command(
        None, entry_key(REPO, 4219), "refused on the issue's own false premise",
        "premise", config_path=config_file,
    )

    assert command == f"coord merge --only {REPO}#4219"
    assert "clear-refusal" not in command


def test_a_declared_file_is_checked_against_a_live_branchs_real_diff(
    cli, declare, seed, branch_diff,
):
    # Ground truth, not a second guess: #2230 has a branch, so its footprint is
    # the compare API's answer — #2234 never declared anything.
    seed(
        issues={2230: "open"},
        assignments=[{"issue_number": 2230, "status": "running"}],
    )
    from coord.db import get_connection

    get_connection().execute(
        "UPDATE assignments SET branch = 'issue-2230' WHERE issue_number = 2230"
    )
    get_connection().commit()
    branch_diff({"issue-2230": ["coord/drive_queue.py", "tests/test_drive_queue.py"]})
    declare(2234, "coord/drive_queue.py")

    result = cli("add", REPO, "2234")
    assert result.exit_code == 0, result.output
    assert queued(2234)["after_json"] == [f"{REPO}#2230"]
    assert "[branch]" in result.output


def test_an_inferred_edge_never_fails_an_add_it_would_cycle(cli, declare):
    declare(306, "coord/drive_queue.py")
    declare(307, "coord/drive_queue.py")
    assert cli("add", REPO, "306").exit_code == 0
    # Operator declares the reverse edge explicitly; the inferred one would
    # close a cycle, so it is DROPPED — the add still succeeds.
    result = cli("add", REPO, "307", "--after", "306")
    assert result.exit_code == 0, result.output
    assert cli("add", REPO, "306", "--after", "307").exit_code != 0

    result = cli("add", REPO, "306")
    assert result.exit_code == 0, result.output
    assert queued(306)["after_json"] == []


# ── #2603: prediction provenance + --reject-after ────────────────────────────
#
# #2247's prediction printed its CONCLUSION but never its INPUTS — a stale
# prediction and a correct one rendered identically. These drive the real
# CLI end to end and assert on the actual provenance text an operator reads
# at enqueue time: the candidate's own declared files, a `[branch]` edge's
# compared head SHA and liveness-check outcome, a `[declared]` edge's cache
# age, and the narrower `--reject-after` escape hatch.


def test_the_candidates_own_declared_files_are_named_in_the_reason(cli, declare):
    declare(306, "coord/foo.py")
    assert cli("add", REPO, "306").exit_code == 0

    declare(307, "coord/foo.py")
    result = cli("add", REPO, "307")

    assert result.exit_code == 0, result.output
    assert "this entry's own declared files" in result.output
    assert "coord/foo.py" in result.output


def test_reject_after_drops_one_named_edge_but_applies_the_other(cli, declare):
    declare(306, "coord/foo.py")
    declare(307, "coord/bar.py")
    assert cli("add", REPO, "306").exit_code == 0
    assert cli("add", REPO, "307").exit_code == 0

    declare(308, "coord/foo.py", "coord/bar.py")
    result = cli("add", REPO, "308", "--reject-after", "306")

    assert result.exit_code == 0, result.output
    # Only the NOT-rejected edge is actually applied...
    assert queued(308)["after_json"] == [f"{REPO}#307"]
    # ...and the rejection itself is acknowledged, naming the edge that was
    # dropped, so an operator's --reject-after never looks like a silent
    # no-op.
    assert f"rejected via --reject-after (not applied): {REPO}#306" in result.output
    assert f"{REPO}#307" in result.output


def test_reject_after_that_drops_every_edge_still_says_so(cli, declare):
    declare(306, "coord/foo.py")
    assert cli("add", REPO, "306").exit_code == 0

    declare(307, "coord/foo.py")
    result = cli("add", REPO, "307", "--reject-after", "306")

    assert result.exit_code == 0, result.output
    assert queued(307)["after_json"] == []
    assert f"rejected via --reject-after (not applied): {REPO}#306" in result.output


def test_branch_edge_names_the_compared_branch_and_head_sha(
    cli, declare, seed, branch_diff, monkeypatch,
):
    seed(
        issues={2230: "open"},
        assignments=[{"issue_number": 2230, "status": "running"}],
    )
    from coord.db import get_connection

    get_connection().execute(
        "UPDATE assignments SET branch = 'issue-2230' WHERE issue_number = 2230"
    )
    get_connection().commit()
    branch_diff({"issue-2230": ["coord/drive_queue.py"]})
    monkeypatch.setattr(
        "coord.github_ops.get_branch_sha",
        lambda repo, branch: "abcdef1234567890" if branch == "issue-2230" else None,
    )
    declare(2234, "coord/drive_queue.py")

    result = cli("add", REPO, "2234")

    assert result.exit_code == 0, result.output
    # The branch AND the actual compared SHA (short form), not just the fact
    # that a branch compare happened.
    assert "issue-2230@abcdef1" in result.output


def test_branch_edge_flags_an_unconfirmed_liveness_check(
    cli, declare, seed, branch_diff, monkeypatch,
):
    seed(
        issues={2230: "open"},
        assignments=[{"issue_number": 2230, "status": "running"}],
    )
    from coord.db import get_connection

    get_connection().execute(
        "UPDATE assignments SET branch = 'issue-2230' WHERE issue_number = 2230"
    )
    get_connection().commit()
    branch_diff({"issue-2230": ["coord/drive_queue.py"]})
    # #2602's terminal (closed/merged) check itself blows up — the branch is
    # still trusted (fail-open), but #2603 says so rather than implying the
    # liveness check actually ran and confirmed the branch was still open.
    monkeypatch.setattr(
        "coord.github_ops.work_is_terminal",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gh unreachable")),
    )
    declare(2234, "coord/drive_queue.py")

    result = cli("add", REPO, "2234")

    assert result.exit_code == 0, result.output
    assert queued(2234)["after_json"] == [f"{REPO}#2230"]
    assert "liveness check failed" in result.output


def test_declared_edge_names_how_old_the_cached_body_was(cli, declare):
    declare(306, "coord/drive_queue.py")
    assert cli("add", REPO, "306").exit_code == 0

    from coord.db import get_connection

    conn = get_connection()
    two_hours_ago = time.time() - 7200
    conn.execute(
        "UPDATE issues SET synced_at = ? WHERE repo_name = ? AND number = ?",
        (two_hours_ago, REPO, 306),
    )
    conn.commit()

    declare(307, "coord/drive_queue.py")
    result = cli("add", REPO, "307")

    assert result.exit_code == 0, result.output
    assert (
        f"{REPO}#306's declared list was read from a cache synced" in result.output
    )
    assert "2h ago" in result.output


def test_a_rejected_declared_edges_cache_age_note_is_not_shown(cli, declare):
    # Review of the first #2603 iteration: `_declared_overlap_age_notes` used
    # to walk EVERY predicted overlap, so a `--reject-after`-dropped edge
    # could still print a cache-age note describing a comparison the operator
    # never sees applied. It must stay silent about anything not actually in
    # `after=`.
    declare(306, "coord/drive_queue.py")
    assert cli("add", REPO, "306").exit_code == 0

    from coord.db import get_connection

    conn = get_connection()
    two_hours_ago = time.time() - 7200
    conn.execute(
        "UPDATE issues SET synced_at = ? WHERE repo_name = ? AND number = ?",
        (two_hours_ago, REPO, 306),
    )
    conn.commit()

    declare(307, "coord/drive_queue.py")
    result = cli("add", REPO, "307", "--reject-after", "306")

    assert result.exit_code == 0, result.output
    assert queued(307)["after_json"] == []
    assert "declared list was read from a cache synced" not in result.output
    assert f"rejected via --reject-after (not applied): {REPO}#306" in result.output


# ── #2601: fanout warning + fresh-body re-read ───────────────────────────────


def test_a_bare_directory_declaration_warns_about_high_fanout(cli, declare):
    # `tests/` matches every one of these disjoint, precisely-declared files —
    # a real match under #2247's directory rule (still ORDERED, never
    # refused), but a signal-free one that deserves a warning, not silence.
    for i, number in enumerate((401, 402, 403, 404)):
        declare(number, f"tests/test_worker_{i}.py")
        assert cli("add", REPO, str(number)).exit_code == 0

    declare(405, "tests/")
    result = cli("add", REPO, "405")

    assert result.exit_code == 0, result.output
    assert "warning:" in result.output
    assert "`tests/`" in result.output
    assert "4 entries" in result.output
    # ORDER, never REFUSE — every one of the four is still applied.
    assert len(queued(405)["after_json"]) == 4


def test_a_directory_declaration_under_the_fanout_threshold_does_not_warn(cli, declare):
    declare(410, "tests/test_a.py")
    declare(411, "tests/test_b.py")
    assert cli("add", REPO, "410").exit_code == 0
    assert cli("add", REPO, "411").exit_code == 0

    declare(412, "tests/")
    result = cli("add", REPO, "412")

    assert result.exit_code == 0, result.output
    assert "warning:" not in result.output


# ── #3258: a Files heading that parses to zero paths must say so ────────────


def test_a_files_heading_that_parses_to_nothing_warns(cli, coord_db):
    # No bullets, no bare paths, no table — just prose under the heading.
    # Before #3258 this was byte-identical to declaring nothing at all.
    backends.upsert_issue(
        coord_db, repo_name=REPO, number=420, title="issue 420",
        body="## Files\nSee the PR description for the affected files.\n",
        state="open",
    )
    coord_db.commit()

    result = cli("add", REPO, "420")

    assert result.exit_code == 0, result.output
    assert "warning:" in result.output
    assert "#3258" in result.output
    assert "zero paths" in result.output
    # ORDER, never REFUSE — the entry still queues with no `after`.
    assert queued(420)["after_json"] == []


def test_a_well_formed_files_heading_does_not_trigger_the_malformed_warning(
    cli, declare,
):
    declare(421, "coord/overlap_predict.py")

    result = cli("add", REPO, "421")

    assert result.exit_code == 0, result.output
    assert "#3258" not in result.output


# ── #4008: `## Files` naming a coordinator-owned doc warns at enqueue ───────


def test_declaring_claude_md_in_files_warns_at_enqueue(cli, declare):
    declare(430, "coord/review.py", "CLAUDE.md")

    result = cli("add", REPO, "430")

    assert result.exit_code == 0, result.output
    assert "warning:" in result.output
    assert "coordinator-owned doc" in result.output
    assert "`CLAUDE.md`" in result.output
    assert "#2966" in result.output
    # ORDER/ADVISE, never REFUSE — the entry still queues.
    assert queued(430) is not None


def test_a_files_heading_with_no_coordinator_doc_does_not_warn(cli, declare):
    declare(431, "coord/review.py", "coord/dispatch.py")

    result = cli("add", REPO, "431")

    assert result.exit_code == 0, result.output
    assert "coordinator-owned doc" not in result.output


def test_no_predict_overlap_does_not_silence_the_coordinator_doc_warning(cli, declare):
    """`--no-predict-overlap`'s own help text promises only to skip #2247's
    file-overlap ORDERING — the coordinator-owned-doc warning is an
    unrelated signal and must still fire."""
    declare(432, "coord/review.py", "CLAUDE.md")

    result = cli("add", REPO, "432", "--no-predict-overlap")

    assert result.exit_code == 0, result.output
    assert "coordinator-owned doc" in result.output
    assert "`CLAUDE.md`" in result.output


def test_coordinator_doc_warning_still_fires_for_a_repo_the_config_cant_resolve(
    monkeypatch,
):
    """#4008 review: `coordinator_owned_docs(None)` deliberately still
    returns the fleet-wide default even when the repo can't be resolved
    (its own #1388-style fail-open posture) — the enqueue-time warning must
    not go silent in exactly the case the review gate would still reject."""
    from coord.commands.drive_queue import _coordinator_doc_declared_warning
    from coord.config import Config

    monkeypatch.setattr(Config, "repo", lambda self, name: None)
    cfg = Config(repos=[], machines=[])

    note = _coordinator_doc_declared_warning(cfg, "unknown-repo", "## Files\n- `CLAUDE.md`\n")

    assert note != ""
    assert "CLAUDE.md" in note


def test_editing_the_issue_live_narrows_a_stale_bare_directory_declaration(
    cli, declare, monkeypatch,
):
    # #2601: the cache still holds the old, bare `tests/` declaration — but
    # the author has since edited the issue directly on the tracker (`gh
    # issue edit`, which never mirrors into coord's cache) to a specific file
    # that touches neither #510 nor #511. A re-`add` must predict from the
    # LIVE body, not the stale cached one that would otherwise chain it
    # behind both.
    declare(510, "tests/test_a.py")
    declare(511, "tests/test_b.py")
    assert cli("add", REPO, "510").exit_code == 0
    assert cli("add", REPO, "511").exit_code == 0

    declare(512, "tests/")
    monkeypatch.setattr(
        "coord.github_ops.get_issue",
        lambda repo, number: {"body": "## Files\n- `coord/only_mine.py`\n"},
    )

    result = cli("add", REPO, "512")

    assert result.exit_code == 0, result.output
    assert queued(512)["after_json"] == []
    assert "predicted file overlap" not in result.output
    assert "warning:" not in result.output
    # The live body is mirrored into the cache, not just used for this call.
    from coord.db import get_connection

    row = get_connection().execute(
        "SELECT body FROM issues WHERE repo_name = ? AND number = ?", (REPO, 512),
    ).fetchone()
    assert "only_mine.py" in row["body"]


def test_a_live_refresh_failure_falls_back_to_cache_with_a_staleness_note(
    cli, declare, monkeypatch,
):
    declare(520, "coord/only_mine.py")
    monkeypatch.setattr(
        "coord.github_ops.get_issue",
        lambda repo, number: (_ for _ in ()).throw(RuntimeError("gh unreachable")),
    )

    result = cli("add", REPO, "520")

    assert result.exit_code == 0, result.output
    assert "note: predicted from a cached issue body" in result.output


def test_an_issue_with_no_cached_declaration_never_triggers_a_live_fetch(
    cli, monkeypatch,
):
    calls: list[int] = []
    monkeypatch.setattr(
        "coord.github_ops.get_issue",
        lambda repo, number: calls.append(number) or {"body": ""},
    )
    # No `## Files` block at all — the common case #2247's docstring is
    # built around; this must stay a pure cache read with zero GitHub calls.
    assert cli("add", REPO, "521").exit_code == 0
    assert calls == []


def test_overlap_report_scores_a_prediction_against_the_real_diffs(
    cli, declare, seed, branch_diff,
):
    declare(306, "coord/drive_queue.py")
    declare(307, "coord/drive_queue.py")
    assert cli("add", REPO, "306").exit_code == 0
    assert cli("add", REPO, "307").exit_code == 0

    # Before either branch exists the claim is unscoreable — which is NOT a
    # false positive.
    unknown = cli("overlap-report", "--json")
    assert unknown.exit_code == 0, unknown.output
    payload = json.loads(unknown.output)
    assert payload["unknown"] == 1
    assert payload["precision"] is None

    seed(
        issues={306: "open", 307: "open"},
        assignments=[
            {"issue_number": 306, "status": "running"},
            {"issue_number": 307, "status": "running"},
        ],
    )
    from coord.db import get_connection

    conn = get_connection()
    conn.execute("UPDATE assignments SET branch = 'issue-306' WHERE issue_number = 306")
    conn.execute("UPDATE assignments SET branch = 'issue-307' WHERE issue_number = 307")
    conn.commit()
    branch_diff({
        "issue-306": ["coord/drive_queue.py"],
        "issue-307": ["coord/drive_queue.py"],
    })

    scored = cli("overlap-report", "--json")
    assert scored.exit_code == 0, scored.output
    payload = json.loads(scored.output)
    assert payload["confirmed"] == 1
    assert payload["false_positive"] == 0
    assert payload["precision"] == 1.0


def test_overlap_report_records_a_false_positive_when_the_diffs_disagree(
    cli, declare, seed, branch_diff,
):
    declare(306, "coord/drive_queue.py")
    declare(307, "coord/drive_queue.py")
    assert cli("add", REPO, "306").exit_code == 0
    assert cli("add", REPO, "307").exit_code == 0

    seed(
        issues={306: "open", 307: "open"},
        assignments=[
            {"issue_number": 306, "status": "running"},
            {"issue_number": 307, "status": "running"},
        ],
    )
    from coord.db import get_connection

    conn = get_connection()
    conn.execute("UPDATE assignments SET branch = 'issue-306' WHERE issue_number = 306")
    conn.execute("UPDATE assignments SET branch = 'issue-307' WHERE issue_number = 307")
    conn.commit()
    # Neither branch actually touched what its issue declared.
    branch_diff({"issue-306": ["coord/a.py"], "issue-307": ["coord/b.py"]})

    result = cli("overlap-report")
    assert result.exit_code == 0, result.output
    assert "false-positive" in result.output
    # The verdict is durable, not just printed — that is what makes the
    # predictor's accuracy measurable rather than assumed.
    from coord.audit import query_audit_log

    scored = query_audit_log(event_type="overlap_scored")["entries"]
    assert [e["details"]["outcome"] for e in scored] == ["false-positive"]


def test_list_is_empty_before_anything_is_queued(cli):
    result = cli("list")
    assert result.exit_code == 0
    assert "empty" in result.output


def test_list_json_emits_the_raw_rows(cli):
    cli("add", REPO, "1650")
    result = cli("list", "--json")
    assert result.exit_code == 0
    rows = json.loads(result.output)
    assert [r["issue_number"] for r in rows] == [1650]
    assert rows[0]["after_json"] == []  # a real list on the wire, never a string


def test_list_with_repo_filter_does_not_crash(cli):
    """#4025: `--repo` took the `all_entries = ... else entries_from_rows(
    list_drive_queue())` branch, which referenced `list_drive_queue` without
    importing it into `drive_queue_list`'s scope — an unconditional
    `NameError` on every `--repo`-filtered call, never just the diagnosis
    path. Must render the same row the unfiltered form does."""
    cli("add", REPO, "1650")
    result = cli("list", "--repo", REPO)
    assert result.exit_code == 0, result.output
    assert f"{REPO}#1650" in result.output


# ── #2133: `last_reason` is a snapshot, never re-validated — its rendering
# must carry its own age so it can never be mistaken for a current diagnosis.
# Reproduces the shape of the #2104 incident: a `blocked` entry's reason was
# captured once and then read, ~3 hours later, as if it still described the
# present.


def _backdate_reason(coord_db, issue: int, seconds: float) -> None:
    """Age a queued entry's `reason_at` (and, since #2273's post-review fix,
    its `retry_backoff_at`) by *seconds* directly in SQLite — simulating a
    `last_reason`/backoff-window snapshot captured that long ago. Bypasses
    `update_drive_queue_entry` (which always stamps "now") on purpose: this
    is standing in for the wall-clock time that has genuinely elapsed since
    a real tick wrote the reason, exactly as `_backdate` does for
    `launched_at` above.

    Both columns are aged together rather than adding a second helper:
    `retry_backoff_at` is the column `_retry_backoff_reason` (#2273) actually
    measures its window from — `reason_at` alone stopped being enough the
    moment the backoff-deferral's own per-tick status write started
    re-stamping it every tick (the "moving target" bug this fix closes) — but
    every existing caller of this helper wants "time has passed since the
    last write" for ONE of the two concerns `reason_at`/`retry_backoff_at`
    now split, and ageing the other one too is inert for callers that don't
    care about it (a `blocked`/`parked` entry with `attempts == 0` is never
    consulted by `_retry_backoff_reason` at all; a `waiting` entry backing
    off after a real death has no reason to want `reason_at`'s display age
    and its backoff window at different ages).
    """
    aged = time.time() - seconds
    coord_db.execute(
        "UPDATE drive_queue SET reason_at = ?, retry_backoff_at = ? "
        "WHERE repo_name = ? AND issue_number = ?",
        (aged, aged, REPO, issue),
    )
    coord_db.commit()


def test_list_shows_no_age_for_a_freshly_written_reason(cli):
    cli("add", REPO, "1650")
    state._update_drive_queue_entry_local(
        REPO, 1650, state="blocked", last_reason="checks_failed: test (3.12)"
    )
    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "checks_failed: test (3.12)" in result.output
    assert "0s ago" in result.output, (
        "a reason written this instant must still carry SOME age marker — "
        "the point is that a reader never has to guess whether an age is "
        "being shown at all:\n" + result.output
    )


def test_list_ages_a_stale_park_reason_instead_of_showing_it_bare(cli, coord_db):
    """The #2104 reproduction: a `blocked` reason captured hours ago must
    read as history, not as a live diagnosis of the current blocker."""
    cli("add", REPO, "1650")
    state._update_drive_queue_entry_local(
        REPO, 1650, state="blocked", last_reason="checks_failed: test (3.12)"
    )
    _backdate_reason(coord_db, 1650, 3 * 3600 + 60)  # ~3h ago, clear of rounding

    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "checks_failed: test (3.12)" in result.output, (
        "the reason text itself must still be legible:\n" + result.output
    )
    assert "(3h ago)" in result.output, (
        "#2133: a stale `last_reason` rendered without its age is exactly "
        "the trap that misdirected the #2104 diagnosis — the queue text "
        "pointed at CI while the real, later blocker (a review verdict) "
        "went unmentioned:\n" + result.output
    )


def test_list_json_carries_reason_at_for_a_client_to_render_its_own_age(cli, coord_db):
    cli("add", REPO, "1650")
    state._update_drive_queue_entry_local(
        REPO, 1650, state="blocked", last_reason="checks_failed"
    )
    _backdate_reason(coord_db, 1650, 90.0)

    rows = json.loads(cli("list", "--json").output)
    assert rows[0]["last_reason"] == "checks_failed"
    assert rows[0]["reason_at"] == pytest.approx(time.time() - 90.0, abs=5.0)


def test_list_omits_age_for_a_reason_with_no_capture_time(cli, coord_db):
    """A row predating #2133's migration (or written straight to the table by
    hand) has `reason_at IS NULL` — the renderer must not fabricate an age
    for it, just show the bare reason exactly as it always has."""
    cli("add", REPO, "1650")
    coord_db.execute(
        "UPDATE drive_queue SET state = 'blocked', last_reason = 'legacy reason', "
        "reason_at = NULL WHERE repo_name = ? AND issue_number = ?",
        (REPO, 1650),
    )
    coord_db.commit()

    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "legacy reason" in result.output
    assert "ago" not in result.output, (
        "no `reason_at` means no age can be computed — inventing one would "
        "be worse than showing nothing:\n" + result.output
    )


# ── #2183: a blocked row's `after=` must not misreport its cause ────────────
#
# quadraui#542, 2026-08-13: a `blocked` row led with `after=<merged pre-req>`,
# reading as "blocked on a dependency that already merged" (stale, self-
# resolving) when the real, unrelated cause — a red slice PR — sat on a `last:`
# line beneath it. The sibling row (the quadraui#492 shape) was genuinely
# blocked BY its pre-req and rendered identically, so nothing on either row
# distinguished the two very different remedies.


def _row_for(output: str, key: str) -> str:
    """The `list` summary line for *key* (not its `last:`/`remedy:` lines)."""
    match = re.search(rf"^\s*\d+\s+{re.escape(key)}\s+.*$", output, re.MULTILINE)
    assert match, f"no row for {key} in:\n{output}"
    return match.group(0)


def test_blocked_row_drops_a_merged_prereq_and_leads_with_its_own_cause(
    cli, seed
):
    """The exact #2183 regression: `after=` named a merged pre-req while the
    real block was an unrelated drive failure. Must fail before the fix."""
    seed(
        issues={1650: "closed", 1654: "open"},
        assignments=[{"issue_number": 1650, "status": "merged"}],
    )
    cli("add", REPO, "1654", "--after", "1650")
    own_reason = (
        f"drive exited for {REPO}#1654 (exit_code=1): the JIT acceptance "
        "slice could not be landed — no work can be dispatched until it "
        "merges: merge attempted 3 times without landing"
    )
    state._update_drive_queue_entry_local(
        REPO, 1654, state="blocked", last_reason=own_reason, attempts=2
    )

    result = cli("list")
    assert result.exit_code == 0, result.output
    row = _row_for(result.output, f"{REPO}#1654")

    # Rule 1: the merged pre-req is gone from the row entirely — showing it
    # is the exact misinformation #2183 reports.
    assert "after=" not in row, row
    assert f"{REPO}#1650" not in row, row

    # Rule 2: the row itself leads with the REAL (own) cause, not a bare
    # "blocked" that sends the reader hunting for the reason.
    assert "blocked:" in row, row
    assert "JIT acceptance slice" in row, row

    # The full reason is still available on its own line, unabridged.
    assert own_reason in result.output

    # Rule 4: the fact that the `after=` graph above won't self-heal is
    # stated on the row's own output, not buried in an unrelated entry's
    # hand-written note. (#2230 changed the wording from an unqualified
    # "is terminal" — the row's MERGE GATE, unlike its `after=` graph, now
    # can self-heal — but the remove+add remedy for a genuinely-dead `after=`
    # graph is unchanged.)
    assert "never re-checked on its own" in result.output
    assert "remove" in result.output and "add" in result.output


def test_blocked_row_purely_by_an_unsatisfiable_prereq_is_unchanged(cli, seed):
    """The #492 control case: genuinely blocked BY an unsatisfiable pre-req
    must keep showing that pre-req and its "will never satisfy" reason —
    and must NOT get the own-cause treatment #542's row gets."""
    seed(
        issues={1650: "closed", 1654: "open"},
        assignments=[{"issue_number": 1650, "status": "merged"}],
    )
    # 1654 (the #542 shape): blocked for its own, unrelated reason.
    cli("add", REPO, "1654", "--after", "1650")
    state._update_drive_queue_entry_local(
        REPO, 1654, state="blocked", last_reason="drive exited: unrelated own failure"
    )
    # 1660 (the #492 shape): declares BOTH the merged pre-req and the
    # now-blocked 1654 as pre-reqs — its only real blocker is 1654.
    cli("add", REPO, "1660", "--after", "1650,1654")
    dep_reason = f"pre-req {REPO}#1654 is queued but blocked — it will never satisfy"
    state._update_drive_queue_entry_local(
        REPO, 1660, state="blocked", last_reason=dep_reason
    )

    result = cli("list")
    assert result.exit_code == 0, result.output
    row = _row_for(result.output, f"{REPO}#1660")

    # The merged pre-req (1650) still drops out (rule 1 applies everywhere)…
    assert f"{REPO}#1650" not in row, row
    # …but the genuinely-unsatisfiable one (1654) still renders, unchanged.
    assert f"after={REPO}#1654" in row, row
    # This row is dependency-caused: no own-cause colon on the state token.
    assert "blocked:" not in row, row
    assert f"      last" in result.output
    assert dep_reason in result.output


def test_blocked_row_purely_by_an_unsatisfiable_prereq_gets_the_2362_note(
    cli, seed
):
    """#2404: unlike a `blocked` row whose own cause is unrelated to its
    `after=` graph (genuinely "never re-checked on its own" — see the #542
    control case above), a row blocked purely because a named pre-req is
    itself `blocked`/`failed` DOES get re-checked automatically every tick
    (#2362): the moment that pre-req lands, this row resumes to `waiting` on
    its own. `list`'s remedy line must say so instead of sending an operator
    to a needless (or racing) manual `remove`+`add`."""
    seed(issues={1650: "open"})
    # 1650: blocked for its own, unrelated reason — nothing re-checks this.
    cli("add", REPO, "1650")
    state._update_drive_queue_entry_local(
        REPO, 1650, state="blocked", last_reason="drive session died"
    )
    # 1654 (the #492 shape): blocked ONLY because its pre-req (1650) is
    # itself blocked — the exact shape #2362's tick sweep auto-resumes.
    cli("add", REPO, "1654", "--after", "1650")
    dep_reason = f"pre-req {REPO}#1650 is queued but blocked — it will never satisfy"
    state._update_drive_queue_entry_local(
        REPO, 1654, state="blocked", last_reason=dep_reason
    )

    result = cli("list")
    assert result.exit_code == 0, result.output

    # 1650 has no `after=` at all, so #2183's diagnosis (and any remedy
    # line) never applies to it — nothing to assert there beyond it existing.
    assert _row_for(result.output, f"{REPO}#1650")

    # Split the transcript at 1654's own row header — 1654 is the last
    # (only remaining) row, so everything from there on is exactly ITS
    # block (summary/last:/note lines), never 1650's.
    idx_1654 = result.output.index(f"{REPO}#1654")
    block_1650 = result.output[:idx_1654]
    block_1654 = result.output[idx_1654:]

    # 1654's remedy line is the new #2362 note, not the stale "never
    # re-checked on its own" advice — this row auto-resumes without an
    # operator.
    assert "IS re-checked automatically every tick (#2362)" in block_1654
    assert "no operator remove+add needed" in block_1654
    assert "never re-checked on its own" not in block_1654

    # #2404 review (non-blocking finding): #2230's merge-gate note must NOT
    # also print for this row. `_blocked_gate_reading` returns `None` — no
    # evidence — for an entry that never reached the merge queue, which is
    # exactly what a purely `after=`-caused block is; showing it here would
    # stack two auto-recheck notes citing two different issue numbers under
    # one row, one of which has nothing to say about this row's real cause.
    assert "re-checked against the merge gate automatically (#2230)" not in block_1654

    # …but an ordinary blocked row whose cause is unrelated to its `after=`
    # graph (1650, blocked on "drive session died") still gets #2230's note
    # exactly as before — this exclusion is scoped to the #2362 shape only.
    assert "re-checked against the merge gate automatically (#2230)" in block_1650


def test_list_cascades_an_unconfirmed_probe_failure_through_a_two_hop_after_chain(
    cli, seed,
):
    """#3369: the vimcode#1059..#1069 incident. #1059 itself is `blocked` on
    #2806's explicitly-retryable "gate could not be read this tick" verdict
    — its OWN text says so. #1060 is chained `--after` #1059 and #1061 is
    chained `--after` #1060 (two hops from the unconfirmed probe failure),
    both still sitting on disk with the pre-#3368 frozen "it will never
    satisfy" verdict, exactly as a real queue looks the tick after a probe
    failure and before the next tick's sweep has re-derived them.

    #3368 already fixed the ONE-hop case (#1060 reading #1059's own text
    directly). But `list`'s #2183 re-diagnosis computes every row's
    dependency reason off a single static snapshot of `states`/`last_reason`
    — so #1061's diagnosis saw #1060 as plain `blocked` with the OLD literal
    "it will never satisfy" text (which does not itself match #2806's
    marker), and rendered #1061 as permanently unsatisfiable too, even
    though a live tick — which mutates `states` as it walks the chain in
    position order — would resume BOTH #1060 and #1061 to `waiting` in the
    very same tick. `list` must never show a bleaker verdict than the next
    real tick would compute."""
    seed(issues={1059: "open", 1060: "open", 1061: "open"})
    cli("add", REPO, "1059")
    root_reason = (
        f"{REPO}#1059's merge gate could not be read this tick (no "
        "merge-queue row for this entry, even after the self-heal enqueue "
        "attempt) — this is NOT a confirmed-still-shut gate, only a failed "
        "probe; #2230's sweep will try again next tick rather than "
        "guessing (#2806)"
    )
    state._update_drive_queue_entry_local(
        REPO, 1059, state="blocked", last_reason=root_reason, attempts=2,
    )
    cli("add", REPO, "1060", "--after", "1059")
    state._update_drive_queue_entry_local(
        REPO,
        1060,
        state="blocked",
        last_reason=f"pre-req {REPO}#1059 is queued but blocked — it will never satisfy",
        attempts=2,
    )
    cli("add", REPO, "1061", "--after", "1060,1059")
    state._update_drive_queue_entry_local(
        REPO,
        1061,
        state="blocked",
        last_reason=f"pre-req {REPO}#1060 is queued but blocked — it will never satisfy",
        attempts=1,
    )

    result = cli("list")
    assert result.exit_code == 0, result.output

    row_1060 = _row_for(result.output, f"{REPO}#1060")
    row_1061 = _row_for(result.output, f"{REPO}#1061")
    idx_1060 = result.output.index(row_1060)
    idx_1061 = result.output.index(row_1061)
    block_1060 = result.output[idx_1060:idx_1061]
    block_1061 = result.output[idx_1061:]

    # Neither dependent may render the terminal "it will never satisfy"
    # verdict any more — #1059's own text already says its block is a
    # retryable probe failure, not a confirmed-still-shut gate, and that
    # honesty must survive both hops.
    assert "it will never satisfy" not in block_1060
    assert "it will never satisfy" not in block_1061
    # #1060 is one hop from the unconfirmed probe failure, so its own fresh
    # verdict names it explicitly.
    assert "retrying" in block_1060 or "unconfirmed probe failure" in block_1060
    # #1061 is two hops away: its own immediate pre-req (#1060) is no longer
    # itself `blocked`/`failed` in this same cascaded reading, so its honest
    # verdict is an ordinary "still waiting on #1060" deferral rather than a
    # repeat of the specific probe-failure wording — the point is only that
    # it must never overclaim permanence about a chain that is, in fact,
    # about to resume on its own.
    assert "waiting on" in block_1061 and REPO in block_1061


def test_a_blocked_entry_resumes_and_launches_once_a_live_recheck_confirms_its_prereq_landed(
    cli, seed, launches, monkeypatch,
):
    """#2602 tick-level regression: coord-portal#145/#149/#150's exact
    incident shape (2026-08-22) — a pre-req's PR merged and its issue closed,
    leaving it out of BOTH the `issues` and `assignments` tables faster than
    anything re-synced the cached board, so `_resolve_prereqs` reads it as
    "unknown issue" and blocks permanently. Before this fix that verdict
    never healed; now a live `github_ops.work_is_terminal` re-check taken
    THIS tick resumes the entry straight into a fresh launch — no operator
    `remove` + `add`."""
    # Deliberately no `issues` row and no `assignments` row for 1650 at all —
    # the cached board has nothing to say about it, exactly the incident.
    seed(issues={1654: "open"})
    cli("add", REPO, "1654", "--after", "1650")
    dep_reason = (
        f"pre-req {REPO}#1650 is not queued, not merged and not open on the "
        "board (unknown issue, or the board has not synced it — try "
        "`coord sync`)"
    )
    state._update_drive_queue_entry_local(
        REPO, 1654, state="blocked", last_reason=dep_reason, attempts=2,
    )

    import coord.github_ops as github_ops

    monkeypatch.setattr(
        github_ops,
        "work_is_terminal",
        lambda repo_github, issue_number, branch, **_kw: (
            repo_github == "john/claude-coordinator" and issue_number == 1650
        ),
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    entry = queued(1654)
    assert entry["state"] == "running"  # resumed straight into a fresh launch
    assert entry["attempts"] == 0
    assert len(launches) == 1, launches


_TEST_ROUTING_REASON = (
    "the Test stage for claude-coordinator#3600-work is BLOCKED: Test stage "
    "cannot be routed: every machine that declares capability [gtk] for "
    "repo 'claude-coordinator' is paused or inside its quiet-hours window "
    "right now: desktop-a. (#2636) — coord.smoke.dispatch_smoke found no "
    "capability-matched machine and recorded 'blocked' rather than "
    "re-probing a broken fleet on every tick (#1672). It will not try "
    "again on its own, so waiting for a verdict here waits forever "
    "(#2019). Fix the fleet (or the capability rules), then clear the "
    "marker."
)


def test_a_test_routing_dead_end_self_clear_also_resets_the_assignments_test_state(
    cli, seed, launches, coord_db, monkeypatch,
):
    """#3695 review finding 1: the tick-level self-clear's
    `test_routing_recovered` reconcile only ever flows through
    `_apply_writes` -> `update_drive_queue_entry`, which can touch nothing
    but the DRIVE QUEUE row's own columns. Left alone, the parent work
    assignment's `test_state`/`test_reason` would stay at their stale
    `blocked` reading forever — `dispatch_pending_smoke` skips any row
    whose `test_state` already reads `blocked`, and
    `coord.dead_end.detect_dead_end` would re-observe that same stale
    reading and re-raise the dead end on its very next look — so the
    self-clear this issue exists to add would silently do nothing in
    production. The fix calls `coord.state.reset_work_test_state` — the
    exact function `coord diagnose --stage test --reset` itself calls
    (see `_reset_test_stage`) — from the tick's own write path, and records
    an audit row so the auto-recovery is visible without a human having
    had to run the manual reset."""
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={3600: "open"})
    cli("add", REPO, "3600")
    state._update_drive_queue_entry_local(
        REPO, 3600, state="blocked", last_reason=_TEST_ROUTING_REASON, attempts=2,
    )
    # Clear of #3695's 10-minute re-check grace window, so this tick's live
    # probe reading is actually consulted instead of held.
    _backdate_reason(coord_db, 3600, 3600)

    coord_db.execute(
        "INSERT INTO assignments "
        "(assignment_id, repo_name, issue_number, issue_title, machine_name, "
        " type, status, test_state, test_reason, dispatched_at) "
        "VALUES (?, ?, ?, ?, 'dellserver', 'work', 'dispatched', 'blocked', ?, ?)",
        (
            "a-claude-coordinator-3600-work",
            REPO,
            3600,
            "issue 3600",
            (
                "stale Test-stage routing dead end — the exact reading "
                "this fix exists to clear"
            ),
            50.0,
        ),
    )
    coord_db.commit()

    key = f"{REPO}#3600"
    monkeypatch.setattr(
        drive_queue_cmd,
        "_fetch_live_test_routing_clear",
        lambda entries, config_path: (
            {key: True},
            {key: "a capability-matched machine is now free and healthy"},
        ),
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output

    entry = queued(3600)
    assert entry["state"] == "running"  # resumed straight into a fresh launch
    assert entry["attempts"] == 0
    assert len(launches) == 1, launches

    row = coord_db.execute(
        "SELECT test_state, test_reason FROM assignments "
        "WHERE repo_name = ? AND issue_number = ?",
        (REPO, 3600),
    ).fetchone()
    assert row["test_state"] is None, (
        "the self-clear must call reset_work_test_state so a stale "
        "`blocked` test_state does not keep dispatch_pending_smoke/"
        "detect_dead_end re-observing it forever"
    )
    assert row["test_reason"] is None

    audit_row = coord_db.execute(
        "SELECT event_type, repo, issue FROM audit_log "
        "WHERE event_type = 'test_routing_recovered'"
    ).fetchone()
    assert audit_row is not None, "the auto self-clear must leave an audit trail"
    assert audit_row["repo"] == REPO
    assert audit_row["issue"] == 3600


def _seed_test_routing_dead_end(cli, seed, coord_db, issue: int = 3601) -> None:
    """A `blocked` queue row carrying a Test-stage routing dead-end reason,
    past #3695's re-check grace window, with the matching work assignment
    parked on a stale `blocked` `test_state` — the exact pre-tick state the
    self-clear acts on."""
    seed(issues={issue: "open"})
    cli("add", REPO, str(issue))
    state._update_drive_queue_entry_local(
        REPO, issue, state="blocked", last_reason=_TEST_ROUTING_REASON, attempts=2,
    )
    _backdate_reason(coord_db, issue, 3600)
    coord_db.execute(
        "INSERT INTO assignments "
        "(assignment_id, repo_name, issue_number, issue_title, machine_name, "
        " type, status, test_state, test_reason, dispatched_at) "
        "VALUES (?, ?, ?, ?, 'dellserver', 'work', 'dispatched', 'blocked', ?, ?)",
        (
            f"a-claude-coordinator-{issue}-work",
            REPO,
            issue,
            f"issue {issue}",
            "stale Test-stage routing dead end",
            50.0,
        ),
    )
    coord_db.commit()


@pytest.mark.parametrize(
    "fake_reset, observed",
    [
        # The write blew up outright (locked db, migration drift, ...).
        pytest.param(
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")),
            "raised RuntimeError",
            id="reset-raises",
        ),
        # The write ran but matched nothing — e.g. the assignment row this
        # dead end came from is not a `work`-like type any more.
        pytest.param(lambda *a, **k: 0, "matched no work assignment row", id="reset-no-rows"),
        # The nastiest shape: the call reports rows updated, yet a re-read
        # still finds `test_state` set. Only a post-write OBSERVATION catches
        # this one — the return value alone says "success".
        pytest.param(lambda *a, **k: 1, "STILL set on re-read", id="reset-silent-noop"),
    ],
)
def test_an_unconfirmed_test_state_reset_never_reports_a_self_clear(
    cli, seed, launches, coord_db, monkeypatch, fake_reset, observed,
):
    """#3695 review round 2 (epic #2096 — "report success only from a
    post-action observation"). The self-clear's queue-row write and its
    `test_routing_recovered` audit row used to fire unconditionally: the
    reset's return value was discarded and any exception swallowed by a bare
    `except: pass`. A reset that raised, matched no row, or silently failed
    to persist therefore left the assignment's `test_state` reading `blocked`
    — poisoning `build_gate_report`/`dispatch_pending_smoke` exactly as
    before — while the audit log and `last_reason` both claimed the dead end
    had self-cleared, and a fresh Work leg was launched straight into the
    unchanged gate.

    Now the reset is observed (bound return value + a
    `test_reset_candidates` re-read, mirroring
    `coord.diagnose._reset_test_stage`): an unconfirmed clear records NO
    `test_routing_recovered` row, puts the entry BACK to `blocked` with its
    original `(#1672)`/`(#2019)` cause intact, and launches nothing."""
    import coord.state as state_mod
    from coord.commands import drive_queue as drive_queue_cmd

    _seed_test_routing_dead_end(cli, seed, coord_db)
    key = f"{REPO}#3601"
    monkeypatch.setattr(
        drive_queue_cmd,
        "_fetch_live_test_routing_clear",
        lambda entries, config_path: (
            {key: True},
            {key: "a capability-matched machine is now free and healthy"},
        ),
    )
    monkeypatch.setattr(state_mod, "reset_work_test_state", fake_reset)

    result = cli("tick")
    assert result.exit_code == 0, result.output

    recovered = coord_db.execute(
        "SELECT count(*) AS n FROM audit_log "
        "WHERE event_type = 'test_routing_recovered'"
    ).fetchone()
    assert recovered["n"] == 0, (
        "a reset that was never observed to land must NOT be audited as a "
        "self-clear (#2096)"
    )
    unconfirmed = coord_db.execute(
        "SELECT event_type, repo, issue, summary, details_json FROM audit_log "
        "WHERE event_type = 'test_routing_recovery_unconfirmed'"
    ).fetchone()
    assert unconfirmed is not None, (
        "the failed self-clear still has to be visible to an operator"
    )
    assert unconfirmed["repo"] == REPO and unconfirmed["issue"] == 3601
    assert observed in (unconfirmed["details_json"] or "")

    entry = queued(3601)
    assert entry["state"] == "blocked", (
        "leaving it `waiting` launches a Work leg into a Test gate still "
        "reading `blocked`"
    )
    assert entry["attempts"] == 2  # pre-tick budget, nothing progressed
    assert observed in entry["last_reason"]
    # The original cause — and the markers every later tick classifies on —
    # survive the honest note layered on top of it.
    assert "(#1672)" in entry["last_reason"]
    assert "(#2019)" in entry["last_reason"]
    assert launches == [], launches
    assert "not confirmed" in result.output


# ── #4004: a Work-dispatch credential-probe refusal self-clears the moment
# a capable machine probes routable again, tick-level. ──────────────────────

_CREDENTIAL_REFUSAL_REASON = (
    "drive exited for claude-coordinator#3700 (exit_code=5): dispatch "
    "failed: machine 'precision' failed a live health/credential probe — "
    "not routable (#3371/#3376): re-authenticate (`claude` or `claude "
    "setup-token`) on that host, or approve/assign this to a different "
    "machine. [credential-probe-refusal #4004]"
)


def test_a_credential_probe_refusal_self_clears_and_launches(
    cli, seed, launches, coord_db, monkeypatch,
):
    """Tick-level wiring: `_fetch_live_credential_routing_clear`'s reading
    reaches `plan_tick` and resumes the row straight into a fresh launch —
    the quadraui#2361 incident, fixed."""
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={3700: "open"})
    cli("add", REPO, "3700")
    state._update_drive_queue_entry_local(
        REPO, 3700, state="blocked", last_reason=_CREDENTIAL_REFUSAL_REASON,
        attempts=2,
    )
    _backdate_reason(coord_db, 3700, 3600)

    key = f"{REPO}#3700"
    monkeypatch.setattr(
        drive_queue_cmd,
        "_fetch_live_credential_routing_clear",
        lambda entries, config_path: (
            {key: True}, {key: "'macmini' now probes routable"},
        ),
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output

    entry = queued(3700)
    assert entry["state"] == "running"  # resumed straight into a fresh launch
    assert entry["attempts"] == 0
    assert len(launches) == 1, launches

    audit_row = coord_db.execute(
        "SELECT event_type, repo, issue FROM audit_log "
        "WHERE event_type = 'credential_routing_recovered'"
    ).fetchone()
    assert audit_row is not None, "the auto self-clear must leave an audit trail"
    assert audit_row["repo"] == REPO
    assert audit_row["issue"] == 3700


def test_a_credential_probe_refusal_stays_blocked_while_still_unroutable(
    cli, seed, launches, coord_db, config_file, monkeypatch,
):
    """A live re-check that actually RUNS (a capable machine with a
    configured `repo_path` exists) but reports every candidate still
    refused leaves the row blocked — "no live opinion" (and "still
    refused") never means "assume clear."

    The shared `_CONFIG_YAML` fixture declares `dellserver` for this repo
    but configures no `repo_paths` at all, which would exclude it from
    `_fetch_live_credential_routing_clear`'s own candidate filter before a
    single probe ever runs and leave this test asserting on an empty
    candidate list rather than a genuine "probed and still refused"
    reading. Overriding the config with a real `repo_paths` entry, and
    monkeypatching the actual probe to refuse, makes the candidate filter
    find a real machine and the live probe genuinely run and say no."""
    config_file.write_text(
        _CONFIG_YAML + f"    repo_paths: {{{REPO}: /tmp/{REPO}}}\n"
    )
    monkeypatch.setattr("coord.network.claude_credential_reachable", lambda m: False)

    seed(issues={3701: "open"})
    cli("add", REPO, "3701")
    state._update_drive_queue_entry_local(
        REPO, 3701, state="blocked",
        last_reason=_CREDENTIAL_REFUSAL_REASON.replace("3700", "3701"),
        attempts=2,
    )
    _backdate_reason(coord_db, 3701, 3600)

    result = cli("tick")
    assert result.exit_code == 0, result.output

    entry = queued(3701)
    assert entry["state"] == "blocked"
    assert entry["attempts"] == 2
    assert launches == [], launches


def test_fetch_live_credential_routing_clear_probes_capable_machines_only(
    monkeypatch,
):
    """Unit-level pin of the shell fetcher's own candidate filter and
    short-circuit-on-first-pass behaviour, independent of the CLI/tick
    plumbing above."""
    from coord.commands import drive_queue as drive_queue_cmd
    from coord.config import Config
    from coord.drive_queue import QueueEntry
    from coord.models import Machine

    entries = [
        QueueEntry(
            repo=REPO, issue=3702, position=1, state="blocked",
            last_reason=_CREDENTIAL_REFUSAL_REASON.replace("3700", "3702"),
        )
    ]

    cfg = Config(
        repos=[],
        machines=[
            Machine(
                name="precision", host="precision.tailnet", repos=[REPO],
                repo_paths={REPO: "/home/user/src/claude-coordinator"},
            ),
            Machine(
                name="macmini", host="macmini.tailnet", repos=[REPO],
                repo_paths={REPO: "/home/user/src/claude-coordinator"},
            ),
            Machine(name="other-repo-only", host="oro.tailnet", repos=["other"]),
        ],
    )
    monkeypatch.setattr(
        "coord.commands._common._load_config", lambda config_path: cfg,
    )

    probed: list[str] = []

    def fake_reachable(machine):
        probed.append(machine.name)
        return machine.name == "macmini"

    monkeypatch.setattr(
        "coord.network.claude_credential_reachable", fake_reachable,
    )

    clear, reasons = drive_queue_cmd._fetch_live_credential_routing_clear(
        entries, None,
    )
    key = f"{REPO}#3702"
    assert clear == {key: True}
    assert "macmini" in reasons[key]
    assert "other-repo-only" not in probed


def test_a_dependent_is_released_when_its_prereq_is_wrongly_stuck_running(
    cli, seed, launches, monkeypatch,
):
    """#2850 end-to-end: the reported vimcode#536/#673 incident shape. The
    pre-req (1650) sits in the queue under a BOGUS `running` row — exactly
    what a drive that exited 0 having merged and then got requeued anyway
    looks like — while the cached board's `issues` row for it still reads
    "open" (the sync that would flip it hasn't caught up yet). Before this
    fix, `_resolve_prereqs` read `states[dep] == "running"` and returned
    "waiting on ... (queued, running)" unconditionally — the `running` row
    shadowed the SAME live re-check that already resolves a pre-req merely
    ABSENT from the queue (`test_a_blocked_entry_resumes_...` above) — so
    the dependent (1654) sat blocked for as long as the bogus row
    persisted. A live `github_ops.work_is_terminal` re-check taken THIS
    tick must release the dependent regardless of what the pre-req's own
    queue row claims."""
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650")
    cli("add", REPO, "1654", "--after", "1650")

    # Simulate the bogus post-merge `running` row directly — a drive that
    # exited 0 having merged and was requeued, exactly the #2850 symptom
    # fixes 1/2 (in `coord.drive_queue`) now prevent from ever happening;
    # this test pins the DEPENDENT side even if some other cause ever
    # leaves a pre-req wrongly `running` again.
    state._update_drive_queue_entry_local(REPO, 1650, state="running", attempts=1)

    import coord.github_ops as github_ops

    monkeypatch.setattr(
        github_ops,
        "work_is_terminal",
        lambda repo_github, issue_number, branch, **_kw: (
            repo_github == "john/claude-coordinator" and issue_number == 1650
        ),
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    dependent = queued(1654)
    assert dependent["state"] == "running"  # launched, not blocked/deferred
    assert len(launches) == 1, launches

    # #2850 fix 1/2: the pre-req's own bogus `running` row is ALSO
    # corrected in the SAME tick — reconciled to `done`, not left standing
    # to requeue yet another dead-air relaunch.
    prereq = queued(1650)
    assert prereq["state"] == "done"


def test_a_dependent_launches_when_its_open_unqueued_prereqs_branch_already_merged(
    cli, seed, launches, monkeypatch,
):
    """#4480: the beekeeper-quadraui#20-23 shape — the pre-req's PR was
    hand-merged into a fork's non-default branch, so its issue stays open
    forever (`Closes #N` never fires) and it was never itself queued (no
    board row to find at all, unlike #2850's bogus-`running`-row shape
    above). `facts.landed`/`facts.open` alone can never see this; only a
    live, BRANCH-SCOPED `pr_is_merged` probe can — `work_is_terminal`'s own
    issue-closed check is a guaranteed no-op against an issue the cache
    already shows open."""
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1654", "--after", "1650")

    import coord.github_ops as github_ops

    monkeypatch.setattr(
        github_ops,
        "list_remote_branch_names",
        lambda repo_github: (
            {"issue-1650-fix"} if repo_github == "john/claude-coordinator" else set()
        ),
    )
    monkeypatch.setattr(
        github_ops,
        "pr_is_merged",
        lambda repo_github, branch: (
            repo_github == "john/claude-coordinator" and branch == "issue-1650-fix"
        ),
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    dependent = queued(1654)
    assert dependent["state"] == "running"  # launched, not deferred forever
    assert len(launches) == 1, launches


def test_a_dependent_still_defers_when_its_reopened_prereqs_old_branch_merged(
    cli, seed, launches, monkeypatch, coord_db
):
    """#4480 review: a REOPENED pre-req must not be released by the
    branch-scoped `pr_is_merged` probe even though its OLD `issue-N-*`
    branch tip is still the stale merged commit. `IssueFacts.landed`
    already refuses a bare `merged` witness once the issue is open AND
    carries GitHub's own `reopened` state reason (#3384/#3380 — a PR
    merged with its goal unmet, reopened, and every `--after` entry
    released anyway on the strength of that stale merge). The live probe
    this fix adds (`_fetch_live_prereq_terminal`'s `open_targets` loop)
    must answer the SAME way, not re-introduce the #3380 shape through a
    second "has this landed?" check that disagrees with `IssueFacts.
    landed`."""
    seed(issues={1654: "open"})
    backends.upsert_issue(
        coord_db, repo_name=REPO, number=1650, title="issue 1650",
        state="open", state_reason="reopened",
    )
    coord_db.commit()
    cli("add", REPO, "1654", "--after", "1650")

    import coord.github_ops as github_ops

    monkeypatch.setattr(
        github_ops,
        "list_remote_branch_names",
        lambda repo_github: (
            {"issue-1650-fix"} if repo_github == "john/claude-coordinator" else set()
        ),
    )
    monkeypatch.setattr(
        github_ops,
        "pr_is_merged",
        lambda repo_github, branch: (
            repo_github == "john/claude-coordinator" and branch == "issue-1650-fix"
        ),
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    dependent = queued(1654)
    assert dependent["state"] == "waiting"  # NOT released on the stale merge
    assert launches == []


def test_a_leaf_blocked_entry_with_no_dependents_reconciles_to_done_via_a_live_recheck(
    cli, seed, launches, monkeypatch,
):
    """#3368: the vimcode#1059 incident — a `blocked` row's OWN issue merges
    out of band (an operator's `coord drive` to completion) while the cached
    board's `issues` row hasn't caught up yet. #2055's landed-check trusted
    only `board.facts(key).landed`, the very cache #2602/#2850 already
    learned NOT to trust unconditionally for a DEPENDENT's view of a
    pre-req — but nothing gave THIS row's own key the same live re-check
    unless some OTHER entry's `after=` happened to name it.  A leaf blocked
    row (nothing queued behind it, exactly #1059's shape — it was the FIRST
    of a six-long dependent chain, not itself an `after=` dependency of
    anything already `waiting`/`blocked`) had no live check racing for it at
    all and stayed `blocked` forever, even after two full ticks."""
    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    state._update_drive_queue_entry_local(
        REPO,
        1650,
        state="blocked",
        last_reason="review 0ef720978ec3 failed 1 retr(ies)",
        attempts=2,
    )

    import coord.github_ops as github_ops

    monkeypatch.setattr(
        github_ops,
        "work_is_terminal",
        lambda repo_github, issue_number, branch, **_kw: (
            repo_github == "john/claude-coordinator" and issue_number == 1650
        ),
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    entry = queued(1650)
    assert entry["state"] == "done"
    assert "#3368" in entry["last_reason"]


def test_list_with_no_after_is_unaffected_by_the_2183_diagnosis(cli):
    """A `blocked` entry that never declared any `after=` at all keeps
    rendering exactly as it always has — no board dependency, no remedy
    line, no own-cause relabeling."""
    cli("add", REPO, "1650")
    state._update_drive_queue_entry_local(
        REPO, 1650, state="blocked", last_reason="exhausted retries"
    )

    result = cli("list")
    assert result.exit_code == 0, result.output
    row = _row_for(result.output, f"{REPO}#1650")
    assert row.strip().endswith("blocked"), row
    assert "after=" not in row
    assert "remedy:" not in result.output
    assert "exhausted retries" in result.output


# ── remove / move ────────────────────────────────────────────────────────────


def test_remove_drops_the_row_and_renumbers(cli):
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    assert cli("remove", REPO, "1650").exit_code == 0
    rows = state._list_drive_queue_local()
    assert [(r["issue_number"], r["position"]) for r in rows] == [(1654, 0)]


def test_remove_of_an_unqueued_issue_exits_non_zero(cli):
    result = cli("remove", REPO, "9999")
    assert result.exit_code != 0
    assert "not in the drive queue" in result.output


def test_remove_dismisses_the_entrys_own_drive_queue_escalation(cli, seed, launches):
    """#4085: `remove` IS the "cause went away" signal — a human just acted
    on the one-key fix the escalation itself proposed — so it must not wait
    for the NEXT tick's own reaping pass to notice the row is gone."""
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650")
    # (#2972) marks this a PERMANENT block reason — excluded from the
    # #3983 "unreachable wait" auto-reset a plain made-up reason would
    # otherwise hit on this very tick, before `1654`'s own unsatisfiable
    # verdict is ever written. See `_block_1654_on_1650`'s docstring below
    # for the full explanation (duplicated here rather than shared, since
    # that helper is declared later in this file, after the `tick` tests).
    state._update_drive_queue_entry_local(
        REPO, 1650, state="blocked",
        last_reason="drive exited too many times — giving up (#2972)",
    )
    cli("add", REPO, "1654", "--after", "1650")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert state._get_drive_escalation_local(REPO, 1654) is not None

    result = cli("remove", REPO, "1654")
    assert result.exit_code == 0, result.output
    assert state._get_drive_escalation_local(REPO, 1654) is None


def test_remove_leaves_a_differently_staged_escalation_on_the_same_issue_untouched(
    cli, seed,
):
    """`remove` is only the "cause went away" signal for THIS tick's own
    `QUEUE_ALERT_STAGE` record — `drive_escalations` is one row per
    `(repo, issue)` and `coord drive`'s own `--stage merge`/dead-end
    writes, `checks_stale`, and `board-doctor:<queue>` can all leave a
    record on this exact key for a cause the drive queue knows nothing
    about. Dropping the queue row must not silently destroy that record;
    mirrors `coord.board_doctor_policy.dismiss_resolved_escalation`'s own
    "only an escalation this module itself filed" guard."""
    seed(issues={1654: "open"})
    cli("add", REPO, "1654")
    state._record_drive_escalation_local(
        REPO, 1654, stage="checks_stale", reason="checks have been pending too long",
        gate_readings="", proposed_command=f"coord merge --only {REPO} 1654",
    )

    result = cli("remove", REPO, "1654")

    assert result.exit_code == 0, result.output
    escalation = state._get_drive_escalation_local(REPO, 1654)
    assert escalation is not None
    assert escalation["stage"] == "checks_stale"


# ── clear-refusal (#3339) ────────────────────────────────────────────────────
#
# `coord retry`/the printed #3164 remedy both used to name `drive-queue
# remove` as the way to clear a terminal `refused_premise` row — which does
# nothing, because the block lives on the BOARD work row, not the queue
# entry. These assert the actual fix: an explicit, auditable assertion
# ("I rechecked, the premise holds now") recorded on the assignment itself.


def test_clear_refusal_records_the_recheck_on_the_refused_assignment(cli, seed, coord_db):
    seed(assignments=[{"issue_number": 1650, "status": "refused_premise"}])
    result = cli(
        "clear-refusal", REPO, "1650", "--reason", "quadraui#971 landed",
    )
    assert result.exit_code == 0, result.output
    assert "recorded recheck" in result.output
    assert "a-claude-coordinator-0" in result.output
    row = coord_db.execute(
        "SELECT premise_rechecked_at, premise_rechecked_reason, status "
        "FROM assignments WHERE assignment_id = ?",
        ("a-claude-coordinator-0",),
    ).fetchone()
    assert row["premise_rechecked_at"] is not None
    assert row["premise_rechecked_reason"] == "quadraui#971 landed"
    # The write is additive: it does not itself resurrect the terminal
    # `refused_premise` status — `decide()` reads BOTH columns together.
    assert row["status"] == "refused_premise"


def test_clear_refusal_accepts_a_needs_decomposition_assignment(cli, seed, coord_db):
    """#3996: `clear-refusal` is no longer `refused_premise`-only — a
    `needs_decomposition` row records the identical columns, which
    `coord.drive.decide()`'s `needs_decomposition` branch reads back as
    license to dispatch fresh work."""
    seed(assignments=[{"issue_number": 1650, "status": "needs_decomposition"}])
    result = cli(
        "clear-refusal", REPO, "1650", "--reason",
        "split into quadraui#2408-2410, re-scoped to part 4",
    )
    assert result.exit_code == 0, result.output
    assert "recorded recheck" in result.output
    row = coord_db.execute(
        "SELECT premise_rechecked_at, premise_rechecked_reason, status "
        "FROM assignments WHERE assignment_id = ?",
        ("a-claude-coordinator-0",),
    ).fetchone()
    assert row["premise_rechecked_at"] is not None
    assert row["premise_rechecked_reason"] == (
        "split into quadraui#2408-2410, re-scoped to part 4"
    )
    assert row["status"] == "needs_decomposition"


def test_clear_refusal_of_a_non_refused_assignment_exits_non_zero(cli, seed):
    seed(assignments=[{"issue_number": 1650, "status": "done"}])
    result = cli("clear-refusal", REPO, "1650", "--reason", "landed")
    assert result.exit_code != 0
    assert "not one of" in result.output
    assert "'done'" in result.output


def test_clear_refusal_of_an_issue_with_no_work_row_exits_non_zero(cli):
    result = cli("clear-refusal", REPO, "9999", "--reason", "landed")
    assert result.exit_code != 0
    assert "no work assignment found" in result.output


def test_clear_refusal_requires_a_nonempty_reason(cli, seed):
    seed(assignments=[{"issue_number": 1650, "status": "refused_premise"}])
    result = cli("clear-refusal", REPO, "1650", "--reason", "   ")
    assert result.exit_code != 0
    assert "must not be empty" in result.output


@pytest.mark.parametrize(
    "reason",
    [
        "<describe why the premise now holds>",
        "...",
        "…",
        "the prerequisite <name it> has landed",
    ],
)
def test_clear_refusal_rejects_a_still_templated_reason(cli, seed, coord_db, reason):
    """The recorded recheck is "a human's explicit, auditable assertion …
    never inferred" (`coord/drive.py`'s `decide()`), and `coord drive`
    dispatches fresh paid work off its mere presence. Several surfaces print
    the remediation chain WITH a placeholder in the `--reason` — `coord
    diagnose`'s `refused_premise` finding, the premise park reason, and the
    #3719 refusal-park escalation's `proposed_command`, which `coord escalate
    run` shells out blind. Copying one verbatim must fail here rather than
    record the template text as the assertion."""
    seed(assignments=[{"issue_number": 1650, "status": "refused_premise"}])

    result = cli("clear-refusal", REPO, "1650", "--reason", reason)

    assert result.exit_code != 0, result.output
    assert "still the placeholder text" in result.output
    row = coord_db.execute(
        "SELECT premise_rechecked_at, premise_rechecked_reason FROM assignments "
        "WHERE assignment_id = ?",
        ("a-claude-coordinator-0",),
    ).fetchone()
    assert row["premise_rechecked_at"] is None
    assert row["premise_rechecked_reason"] is None


def test_the_refusal_escalations_own_proposed_command_fails_closed(
    cli, seed, coord_db, monkeypatch, config_file,
):
    """`drive_escalations.proposed_command` is executed BLIND: `coord escalate
    run` shells the whole string out with no confirmation prompt and, unless
    it exits non-zero, dismisses the escalation as resolved. So the premise
    remedy's placeholder `--reason` is only safe while `clear-refusal` keeps
    rejecting it — this reads the placeholder back out of the command the
    sweep actually proposes and asserts a blind run dies on the FIRST step,
    before any requeue and with no fabricated recheck recorded."""
    import shlex

    from coord.commands.drive_queue import _refusal_park_escalation_command
    from coord.drive_queue import entry_key

    monkeypatch.setattr(
        "coord.commands.drive_queue._existing_pr_match",
        lambda config_path, repo, issue: None,
    )
    proposed = _refusal_park_escalation_command(
        None, entry_key(REPO, 1650), "refused on the issue's own false premise",
        "premise", config_path=config_file,
    )
    first_step, _, requeue = proposed.partition(" && ")
    argv = shlex.split(first_step)
    assert argv[:4] == ["coord", "drive-queue", "clear-refusal", REPO]
    assert "drive-queue add" in requeue  # the step that must never be reached
    reason = argv[argv.index("--reason") + 1]

    seed(assignments=[{"issue_number": 1650, "status": "refused_premise"}])
    result = cli("clear-refusal", REPO, "1650", "--reason", reason)

    assert result.exit_code != 0, result.output
    row = coord_db.execute(
        "SELECT premise_rechecked_at FROM assignments WHERE assignment_id = ?",
        ("a-claude-coordinator-0",),
    ).fetchone()
    assert row["premise_rechecked_at"] is None


# ── remove owns the driver it orphans (#3282) ───────────────────────────────
#
# Before this fix, `remove` deleted only the queue row: a driver already
# running for that issue never re-checks whether its own row still exists,
# so it kept dispatching worker legs — for an issue with no representation
# left in any queue view — until an operator noticed by accident. These
# assert that (a) a live session is actually killed and its death confirmed
# by a FRESH probe taken after the kill (#2096 — never trust the subprocess
# exit code alone), and (b) a session that can't be confirmed dead makes
# `remove` fail loudly (non-zero, names the session) instead of printing the
# same success line the incident's silent case did. The kill itself now
# lives in `coord.drive.stop_live_driver_session` (moved there in the #3282
# review so `coord.state.dequeue_drive_queue`'s daemon branch AND the
# dashboard's local fallback share the exact same seam the CLI uses — see
# that function's docstring), so these patch `coord.drive.tmux_session_alive`
# / `coord.drive.subprocess.run` rather than this module's own.
#
# `test_remove_stops_a_live_driver_from_dispatching_further` below is the
# other half the #3282 review asked for by name: "assert no new assignment
# is created for the issue after a remove — the actual failure here was a
# dispatch ten minutes later, so assert on that, not just on process
# absence." A mocked `tmux_session_alive`/`subprocess.run` pair (as every
# other test here uses) can only prove `remove` ASKED tmux to kill the right
# name — it says nothing about whether doing so actually stops further work.
# That test runs a REAL local tmux session standing in for a driver that
# "dispatches a leg" once per tick, kills it through the real, unmocked
# `stop_live_driver_session` -> `tmux kill-session` path, and asserts the
# dispatch marker goes flat afterwards — precisely what a dispatch ten
# minutes later would have falsified.


def test_remove_kills_a_live_driver_session(cli, monkeypatch):
    cli("add", REPO, "1650")
    session = f"coord-drive-{REPO}-1650"
    alive_probes: list[str] = []

    def fake_alive(name, *, host=None):
        alive_probes.append(name)
        # Alive on the pre-kill check; confirmed dead on the POST-kill
        # re-probe (#2096) — never trust `kill-session`'s exit code alone.
        return len(alive_probes) == 1

    kill_calls: list[list[str]] = []

    def fake_run(argv, **_kw):
        kill_calls.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("coord.drive.tmux_session_alive", fake_alive)
    monkeypatch.setattr("coord.drive.subprocess.run", fake_run)

    result = cli("remove", REPO, "1650")

    assert result.exit_code == 0, result.output
    assert f"removed {REPO}#1650 from the drive queue" in result.output
    assert f"killed driver session {session!r}" in result.output
    assert kill_calls == [["tmux", "kill-session", "-t", session]]
    assert alive_probes == [session, session]  # pre-kill, then post-kill
    assert queued(1650) is None


def test_remove_with_no_live_driver_is_unchanged(cli, monkeypatch):
    cli("add", REPO, "1650")
    # Explicit even though the suite-wide `_no_live_tmux_driver_probe`
    # default (tests/conftest.py) already makes this the case — this test's
    # whole point is "nothing alive", so it says so rather than relying on
    # an ambient default it doesn't otherwise reference.
    monkeypatch.setattr("coord.drive.tmux_session_alive", lambda *a, **k: False)

    kill_calls: list[list[str]] = []
    monkeypatch.setattr(
        "coord.drive.subprocess.run",
        lambda argv, **_kw: kill_calls.append(list(argv)),
    )

    result = cli("remove", REPO, "1650")

    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"removed {REPO}#1650 from the drive queue"
    assert kill_calls == []  # nothing alive, nothing to kill
    assert queued(1650) is None


def test_remove_reports_failure_loudly_when_the_driver_cannot_be_killed(cli, monkeypatch):
    cli("add", REPO, "1650")
    session = f"coord-drive-{REPO}-1650"
    # Still alive on both the pre-kill check AND the post-kill re-probe: the
    # `kill-session` call "succeeded" (returncode 0) but nothing died.
    monkeypatch.setattr("coord.drive.tmux_session_alive", lambda *a, **k: True)
    monkeypatch.setattr(
        "coord.drive.subprocess.run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, returncode=0, stdout="", stderr=""),
    )

    result = cli("remove", REPO, "1650")

    assert result.exit_code != 0
    assert session in result.output
    assert "still" in result.output
    # The bug this closes: never print the bare success line while a driver
    # may still be dispatching.
    assert f"removed {REPO}#1650 from the drive queue\n" not in result.output
    # The row itself is dequeued regardless — that's a separate, cheap, and
    # idempotent DB write; only the best-effort tmux cleanup failed.
    assert queued(1650) is None


def test_remove_reports_failure_when_kill_session_itself_errors(cli, monkeypatch):
    cli("add", REPO, "1650")
    monkeypatch.setattr("coord.drive.tmux_session_alive", lambda *a, **k: True)

    def boom(argv, **_kw):
        raise OSError("tmux: command not found")

    monkeypatch.setattr("coord.drive.subprocess.run", boom)

    result = cli("remove", REPO, "1650")

    assert result.exit_code != 0
    assert "coord-drive-" in result.output
    assert "tmux: command not found" in result.output


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real local tmux binary")
def test_remove_stops_a_live_driver_from_dispatching_further(cli, tmp_path, monkeypatch):
    """#3282 review (blocking): "assert no new assignment is created for the
    issue after a remove — the actual failure here was a dispatch ten
    minutes later, so assert on that, not just on process absence."

    Every other test in this section mocks BOTH `tmux_session_alive` and the
    kill subprocess, which can only prove `remove` ASKED tmux to kill the
    right name. This one runs a REAL local tmux session standing in for a
    driver that "dispatches a leg" by appending a line to a marker file once
    per tick, forever, until killed — then calls `remove` through the real,
    unmocked `coord.drive.stop_live_driver_session` -> `tmux kill-session`
    path (restoring the suite-wide `_no_live_tmux_driver_probe` default,
    same pattern as `_REAL_APPLY_ISSUE_LABELS` above) and asserts the marker
    file's line count goes flat afterwards — exactly what a dispatch ten
    minutes later would have falsified.
    """
    monkeypatch.setattr("coord.drive.tmux_session_alive", _REAL_TMUX_SESSION_ALIVE)

    cli("add", REPO, "1650")
    session = f"coord-drive-{REPO}-1650"
    marker = tmp_path / "dispatches.log"
    script = (
        "import pathlib, time\n"
        f"p = pathlib.Path({str(marker)!r})\n"
        "while True:\n"
        "    with p.open('a') as f:\n"
        "        f.write('leg\\n')\n"
        "    time.sleep(0.1)\n"
    )
    launch = subprocess.run(
        ["tmux", "new-session", "-d", "-s", session, sys.executable, "-c", script],
        capture_output=True, text=True, timeout=10.0,
    )
    assert launch.returncode == 0, launch.stderr
    try:
        # Give the fake driver a moment to actually start "dispatching" —
        # at least two legs, so the post-remove check below has a baseline
        # that could plausibly have kept growing.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if marker.exists() and marker.read_text().count("leg") >= 2:
                break
            time.sleep(0.05)
        assert marker.exists() and marker.read_text().count("leg") >= 2, (
            "fake driver never dispatched its first legs"
        )

        result = cli("remove", REPO, "1650")
        assert result.exit_code == 0, result.output
        assert f"killed driver session {session!r}" in result.output

        after_remove = marker.read_text().count("leg")
        time.sleep(0.6)  # several multiples of the fake driver's 0.1s tick
        assert marker.read_text().count("leg") == after_remove, (
            "the 'driver' kept dispatching after remove reported it killed "
            "the session — the exact #3282 incident (a fresh work leg "
            "dispatched ten minutes after an operator removed the row)"
        )
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", session], capture_output=True, text=True,
        )


def test_move_reorders_the_queue(cli):
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    assert cli("move", REPO, "1654", "--to", "0").exit_code == 0
    rows = state._list_drive_queue_local()
    assert [r["issue_number"] for r in rows] == [1654, 1650]


# ── tick: the launch decision ────────────────────────────────────────────────


def test_dry_run_names_the_launch_and_the_defer_reason_and_mutates_nothing(
    cli, seed, launches
):
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650", "--machine", "dellserver")
    cli("add", REPO, "1654", "--after", "1650")
    before = state._list_drive_queue_local()

    result = cli("tick", "--dry-run")
    assert result.exit_code == 0, result.output
    assert f"would launch {REPO}#1650 on dellserver" in result.output
    # …and the defer reason for the tail names the pre-req by number.
    assert f"defer {REPO}#1654" in result.output
    assert f"waiting on {REPO}#1650" in result.output
    assert launches == []
    assert state._list_drive_queue_local() == before


def test_tick_launches_the_head_and_marks_it_running(cli, seed, launches):
    seed(issues={1650: "open"})
    cli("add", REPO, "1650", "--machine", "dellserver")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "launched" in result.output

    argv = launches[0]
    assert argv[-6:] == ["drive", REPO, "1650", "--tmux", "--machine", "dellserver"] or (
        "--tmux" in argv and "--machine" in argv
    )
    assert "drive" in argv and "1650" in argv and "--tmux" in argv

    entry = queued(1650)
    assert entry["state"] == "running"
    assert entry["session_name"] == f"coord-drive-{REPO}-1650"
    assert entry["launched_at"]


def test_tick_launches_the_later_entry_when_the_head_is_unsatisfied(
    cli, seed, launches
):
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650", "--after", "1654")
    cli("add", REPO, "1654")
    # 1654 is queued and waiting, so 1650 defers; 1654 itself is eligible.
    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "1654" in " ".join(launches[0])

    listed = cli("list")
    # Original order preserved — a deferral never reorders (#1750 design note).
    positions = [r["issue_number"] for r in state._list_drive_queue_local()]
    assert positions == [1650, 1654]
    assert "deferrals=1" in listed.output
    assert f"waiting on {REPO}#1654" in listed.output


def test_tick_with_nothing_eligible_exits_zero_and_records_one_alert(
    cli, seed, launches
):
    seed(issues={})
    cli("add", REPO, "1650", "--after", "quadraui#302")
    cli("add", REPO, "1654", "--after", "quadraui#303")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert launches == []
    assert "no launch" in result.output

    status = cli("status")
    assert "alert:" in status.output
    assert "nothing eligible" in status.output
    # Exactly one queue-level record, not one per entry.
    assert state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)


def test_an_unsatisfiable_prereq_blocks_without_consuming_an_attempt(
    cli, seed, launches
):
    seed(issues={})
    cli("add", REPO, "1654", "--after", "quadraui#302")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    entry = queued(1654)
    assert entry["state"] == "blocked"
    assert entry["attempts"] == 0
    assert "quadraui#302" in entry["last_reason"]
    # …and it escalates against its OWN issue, not the synthetic queue key.
    escalation = state._get_drive_escalation_local(REPO, 1654)
    assert escalation is not None
    assert "drive-queue remove" in escalation["proposed_command"]


def test_a_merged_prereq_unblocks_the_dependent_entry(cli, seed, launches):
    seed(
        issues={1650: "closed", 1654: "open"},
        assignments=[{"issue_number": 1650, "status": "merged"}],
    )
    cli("add", REPO, "1654", "--after", "1650")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "1654" in " ".join(launches[0])


# ── #4085: reaping a tick's own per-entry `drive-queue`-stage escalations ───
#
# `_escalate` (stage=`QUEUE_ALERT_STAGE`) writes a per-entry record exactly
# once — the tick an entry FIRST reaches `blocked`/`parked` — and nothing
# re-checks it afterwards. Before this, a row that resumed to `waiting` on a
# satisfiable `after=` edge, was removed and re-added, or left the queue
# entirely left that record open forever, burying genuinely live
# escalations behind stale ones (quadraui#2825-#2877's 18 stale "it will
# never satisfy" records, 2026-11-22).


def _block_1654_on_1650(cli, seed) -> str:
    """Seed `1650` as `blocked` for an unrelated, PERMANENT reason, then
    add `1654` `--after 1650` so a tick's own `_resolve_prereqs` reads it
    as unsatisfiable. Returns the exact "it will never satisfy" reason
    `_escalate` is expected to record for `1654`.

    `1650`'s own reason carries the `(#2972)` fix-round-ceiling marker
    (`is_permanent_block_reason`) deliberately — a reason WITHOUT one of
    `_PERMANENT_BLOCK_MARKERS` is itself a #3983 "unreachable wait" this
    same tick auto-resets to `waiting` on sight (nothing real — no branch,
    no PR, no live gate reading — stands behind it), which would resolve
    `1654`'s own unsatisfiable verdict before it is ever even written,
    leaving nothing here for this module's reap pass to reap.
    """
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650")
    state._update_drive_queue_entry_local(
        REPO, 1650, state="blocked",
        last_reason="drive exited too many times — giving up (#2972)",
    )
    cli("add", REPO, "1654", "--after", "1650")
    return f"pre-req {REPO}#1650 is queued but blocked — it will never satisfy"


def test_tick_reaps_an_unsatisfiable_prereq_escalation_once_the_dependent_resumes(
    cli, seed, launches,
):
    dep_reason = _block_1654_on_1650(cli, seed)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    entry = queued(1654)
    assert entry["state"] == "blocked"
    assert entry["last_reason"] == dep_reason
    escalation = state._get_drive_escalation_local(REPO, 1654)
    assert escalation is not None
    assert "it will never satisfy" in escalation["reason"]

    # The pre-req's own cause clears (an operator fixes it, or #2230's own
    # sweep resumes it) — #2756's partial resume reads 1654's unsatisfiable
    # condition as cleared and puts it back to `waiting`, a satisfiable
    # edge, even though 1650 has not fully landed yet.
    state._update_drive_queue_entry_local(
        REPO, 1650, state="waiting", last_reason="", attempts=0,
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert queued(1654)["state"] != "blocked"
    assert state._get_drive_escalation_local(REPO, 1654) is None


def test_tick_reaps_an_orphan_escalation_with_no_queue_row_at_all(cli, seed):
    """An escalation whose entry has since left the queue entirely (removed
    out of band, or never added — a dangling record from a prior host/DB
    state) is reaped on the very next tick, same as a row that resumed."""
    from coord.drive_queue import QUEUE_ALERT_STAGE

    seed(issues={})
    state._record_drive_escalation_local(
        REPO, 2532, stage=QUEUE_ALERT_STAGE,
        reason=f"pre-req {REPO}#9 is queued but blocked — it will never satisfy",
        gate_readings="", proposed_command=f"coord drive-queue remove {REPO} 2532",
    )
    assert state._get_drive_escalation_local(REPO, 2532) is not None

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert state._get_drive_escalation_local(REPO, 2532) is None


def test_a_record_rewritten_this_same_tick_is_never_reaped(cli):
    """#4085's own "never dismiss a record this same tick just (re)wrote"
    constraint. Exercised directly against the reap pass (rather than
    through a `tick` invocation) because the ordinary escalation paths all
    write the queue row's `last_reason` and the escalation's `reason` from
    the exact same string in the exact same call — a genuine production
    tick can never show the generic "last_reason/state looks resolved"
    check a FALSE positive on a key it just wrote. This proves the
    `escalated_this_tick` guard holds even against that otherwise-resolved-
    looking shape, not merely against a shape the generic check would
    already have preserved on its own."""
    from coord.commands.drive_queue import _reap_resolved_drive_queue_escalations
    from coord.drive_queue import QUEUE_ALERT_STAGE

    cli("add", REPO, "1654")
    # The row itself looks fully resolved — `waiting`, no trace of the old
    # reason — exactly the shape the reap pass would otherwise dismiss.
    state._update_drive_queue_entry_local(
        REPO, 1654, state="waiting", last_reason="",
    )
    state._record_drive_escalation_local(
        REPO, 1654, stage=QUEUE_ALERT_STAGE,
        reason="pre-req claude-coordinator#1650 is queued but blocked — "
        "it will never satisfy",
        gate_readings="", proposed_command=f"coord drive-queue remove {REPO} 1654",
    )

    _reap_resolved_drive_queue_escalations({(REPO, 1654)})

    assert state._get_drive_escalation_local(REPO, 1654) is not None


def test_a_failed_queue_read_dismisses_nothing(cli, seed, launches, monkeypatch):
    """Only dismiss from a confirmed read — a queue read that fails this
    tick (a daemon hiccup, a locked DB) must leave every escalation record
    exactly as it found it, never guess."""
    dep_reason = _block_1654_on_1650(cli, seed)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert state._get_drive_escalation_local(REPO, 1654) is not None

    # A satisfiable edge, same as the sibling resume test — were the reap
    # pass's own fresh read to succeed, this record would be reaped.
    state._update_drive_queue_entry_local(
        REPO, 1650, state="waiting", last_reason="", attempts=0,
    )

    real_list_drive_queue = state.list_drive_queue
    calls = {"n": 0}

    def _flaky(*args, **kwargs):
        calls["n"] += 1
        # The tick's OWN primary read (step 1) must still succeed — only
        # the reap pass's later, SECOND read fails.
        if calls["n"] >= 2:
            raise RuntimeError("board daemon unreachable")
        return real_list_drive_queue(*args, **kwargs)

    monkeypatch.setattr(state, "list_drive_queue", _flaky)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    escalation = state._get_drive_escalation_local(REPO, 1654)
    assert escalation is not None
    assert escalation["reason"] == dep_reason


def test_a_fail_soft_thin_client_queue_read_dismisses_nothing(monkeypatch):
    """`coord.client.fetch_drive_queue` (what `coord.state.list_drive_queue`
    routes through once `board_service` is configured) fails SOFT to `[]`
    on ANY daemon failure — a 404 from a daemon predating the
    `/drive-queue` route, a network error, bad JSON, or a genuinely empty
    queue, all collapsed to the same empty list by that function's own
    docstring. A single such transient must not look like the queue
    draining to nothing and reap every open per-entry escalation in the
    fleet — this is the failure mode the raising sibling test above does
    NOT cover, since it never raises. Exercised directly against the reap
    pass, through its own `fetch_drive_queue_result` confirmation seam."""
    import coord.board_service as board_service
    from coord.client import DriveQueueRead, ServiceConfig
    from coord.commands.drive_queue import _reap_resolved_drive_queue_escalations
    from coord.drive_queue import QUEUE_ALERT_STAGE

    state._record_drive_escalation_local(
        REPO, 1654, stage=QUEUE_ALERT_STAGE,
        reason="pre-req claude-coordinator#1650 is queued but blocked — "
        "it will never satisfy",
        gate_readings="", proposed_command=f"coord drive-queue remove {REPO} 1654",
    )

    monkeypatch.setattr(
        board_service, "resolve", lambda: ServiceConfig(url="http://daemon.example")
    )
    monkeypatch.setattr(
        "coord.client.fetch_drive_queue_result",
        lambda *args, **kwargs: DriveQueueRead(
            ok=False, entries=[], error="HTTP 404 from http://daemon.example/drive-queue"
        ),
    )

    _reap_resolved_drive_queue_escalations(set())

    assert state._get_drive_escalation_local(REPO, 1654) is not None


def test_other_escalation_stages_are_never_touched_by_the_reap_pass():
    """The reap pass is scoped to `QUEUE_ALERT_STAGE` only. `checks_stale`
    and `board-doctor:<queue>` records already have their OWN, independent
    cleanup passes — exercised directly against the reap pass (rather than
    through a `tick` invocation, which would also run those other sweeps
    and dismiss an orphan `checks_stale`/`board-doctor` record on its own,
    making it impossible to tell which pass did the dismissing) so this
    proves THIS pass's own stage filter, specifically."""
    from coord.commands.drive_queue import _reap_resolved_drive_queue_escalations

    # Both look, by this pass's OWN criteria, exactly like a reapable
    # orphan — no matching drive-queue row for either key at all.
    state._record_drive_escalation_local(
        REPO, 7777, stage="checks_stale", reason="stale",
        gate_readings="", proposed_command="coord merge --only x 7777",
    )
    state._record_drive_escalation_local(
        REPO, 8888, stage="board-doctor:some-queue", reason="needs a human",
        gate_readings="", proposed_command="coord escalate run x 8888",
    )

    _reap_resolved_drive_queue_escalations(set())

    assert state._get_drive_escalation_local(REPO, 7777) is not None
    assert state._get_drive_escalation_local(REPO, 8888) is not None


# ── tick: capacity ───────────────────────────────────────────────────────────


def test_tick_at_capacity_launches_nothing(cli, seed, launches, live_sessions):
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")
    live_sessions(1650)

    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    assert launches == []
    assert "1/1 occupied" in result.output


def test_a_deadline_expired_drive_still_counts_against_capacity(
    cli, seed, launches
):
    """#1660 / the 2026-08-01 incident.

    `coord drive` exited EXIT_DEADLINE, so its tmux session is gone — but the
    work is still running on the fleet. A session count says "free"; the board
    says "occupied", and the board is what this must believe.
    """
    seed(
        issues={1650: "open", 1654: "open"},
        assignments=[{"issue_number": 1650, "status": "running"}],
    )
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")
    # no live_sessions() call — the tmux session is GONE.

    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    assert launches == []
    assert "1/1 occupied" in result.output
    assert "still ACTIVE on the board" in result.output
    # The row is held as `running`, not requeued behind an attempt.
    entry = queued(1650)
    assert entry["state"] == "running"
    assert entry["attempts"] == 0


def test_a_finished_drive_is_reconciled_done_and_frees_its_slot(
    cli, seed, launches
):
    seed(
        issues={1650: "closed", 1654: "open"},
        assignments=[{"issue_number": 1650, "status": "merged"}],
    )
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")

    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    assert queued(1650)["state"] == "done"
    assert "1654" in " ".join(launches[0])


# ── tick: --reconcile-only (#2110) ───────────────────────────────────────────
#
# The missing primitive the stop-the-timer-to-roll-the-fleet sequence needed:
# update the queue's view of reality (a finished `running` row moves to
# `done`) without ever starting a new `coord drive`. Both halves need a test,
# since launching is the failure mode a bug here would reintroduce.


def test_reconcile_only_marks_a_finished_entry_done_and_launches_nothing(
    cli, seed, launches
):
    seed(
        issues={1650: "closed", 1654: "open"},
        assignments=[{"issue_number": 1650, "status": "merged"}],
    )
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")

    result = cli("tick", "--reconcile-only")
    assert result.exit_code == 0, result.output
    assert "--reconcile-only" in result.output
    assert queued(1650)["state"] == "done"
    # The eligible successor is NOT launched — that is the entire point.
    assert launches == []
    assert queued(1654)["state"] == "waiting"


def test_max_parallel_zero_behaves_exactly_like_reconcile_only(
    cli, seed, launches
):
    seed(
        issues={1650: "closed", 1654: "open"},
        assignments=[{"issue_number": 1650, "status": "merged"}],
    )
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")

    result = cli("tick", "--max-parallel", "0")
    assert result.exit_code == 0, result.output
    assert queued(1650)["state"] == "done"
    assert launches == []


def test_reconcile_only_leaves_a_genuinely_live_drive_running(
    cli, seed, launches, live_sessions
):
    """A healthy in-flight drive must not be disturbed by a reconcile-only
    run — this is "update the view of reality", not "clear every row"."""
    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")
    live_sessions(1650)

    result = cli("tick", "--reconcile-only")
    assert result.exit_code == 0, result.output
    assert queued(1650)["state"] == "running"
    assert launches == []


def test_reconcile_only_raises_no_queue_level_alert(cli, seed, launches):
    """A stalled-looking queue under a normal tick would escalate (#1754);
    a reconcile-only run must not, since it never even attempts the capacity
    walk that decides whether anything is eligible to launch."""
    seed(issues={1650: "open"})
    cli("add", REPO, "1650")

    result = cli("tick", "--reconcile-only")
    assert result.exit_code == 0, result.output
    assert (
        state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
        is None
    )


# ── tick: per-repo capacity (#1972) ──────────────────────────────────────────


def test_a_second_repo_launches_alongside_an_in_progress_repo(
    cli, seed, launches, live_sessions
):
    """#1972's acceptance scenario, through the real CLI.

    Capacity 3. One claude-coordinator drive is in progress, several more
    claude-coordinator entries are queued behind it, and a quadraui entry sits
    at the BACK. The tick must ride the quadraui entry alongside the running
    one instead of launching a same-repo neighbour (which could stale its Test
    verdict) or idling behind the queue.
    """
    seed(issues={1650: "open", 1654: "open", 1655: "open"})
    seed(issues={302: "open"}, repo=OTHER_REPO)
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    cli("add", REPO, "1655")
    cli("add", OTHER_REPO, "302")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")
    live_sessions(1650)

    result = cli("tick", "--max-parallel", "3")
    assert result.exit_code == 0, result.output
    assert len(launches) == 1, launches
    assert OTHER_REPO in launches[0] and "302" in launches[0]
    assert f"{OTHER_REPO}#302" in result.output

    # The passed-over same-repo entries DEFERRED: still waiting, still in
    # position, no attempt spent, and the reason names the per-repo limit.
    for issue, position in ((1654, 1), (1655, 2)):
        row = queued(issue)
        assert row["state"] == "waiting"
        assert row["position"] == position
        assert row["attempts"] == 0
        assert "at its limit (1/1)" in row["last_reason"]

    # No escalation: a repo waiting on its own in-flight drive is the queue
    # working, not a stall.
    assert (
        state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
        is None
    )


def test_dry_run_explains_the_per_repo_occupancy(
    cli, seed, launches, live_sessions
):
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")
    live_sessions(1650)

    result = cli("tick", "--max-parallel", "3", "--dry-run")
    assert result.exit_code == 0, result.output
    assert f"per-repo: {REPO} 1/1" in result.output
    assert "counted from board state" in result.output
    assert "at its limit (1/1)" in result.output
    assert launches == []
    assert queued(1654)["deferrals"] == 0  # --dry-run mutates nothing


def test_the_per_repo_ceiling_is_configurable_from_the_cli(
    cli, seed, launches, live_sessions
):
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650")
    cli("add", REPO, "1654")
    state._update_drive_queue_entry_local(REPO, 1650, state="running")
    live_sessions(1650)

    result = cli("tick", "--max-parallel", "3", "--max-parallel-per-repo", "2")
    assert result.exit_code == 0, result.output
    assert len(launches) == 1, launches
    assert "1654" in " ".join(launches[0])


def test_a_negative_per_repo_ceiling_is_refused(cli):
    result = cli("tick", "--max-parallel-per-repo", "-1")
    assert result.exit_code != 0
    assert "--max-parallel-per-repo" in result.output


# ── tick: the startup grace window (#1794) ───────────────────────────────────
#
# The `no_tmux` fixture above IS the incident's false negative: it makes
# `list_drive_sessions()` return `[]`, exactly as the real one does for
# "tmux unavailable" / "no server running" / "the call timed out" — and
# exactly as it did on 2026-08-03, 40s after a healthy launch.


def _backdate(issue: int, seconds: float) -> None:
    """Age a queued entry's `launched_at` by *seconds*, as if time had passed.

    #2273: also ages `reason_at` AND (post-review fix) `retry_backoff_at` by
    the same *seconds* — a died entry's next attempt is now paced by real
    wall-clock time since its `retry` reconcile was recorded
    (`_retry_backoff_reason`, keyed on `retry_backoff_at` — see that
    function's docstring for why NOT `reason_at`), not just by tick cadence,
    so a test simulating "this much time has genuinely passed" before its
    NEXT tick has to age every field together or the tick under test would
    see a fresh anchor and defer instead of proceeding. Neither column is one
    of `update_drive_queue_entry`'s whitelisted-for-arbitrary-values fields
    (both are auto-stamped/tick-owned — see `_backdate_reason` above, which
    this mirrors) so it goes through raw SQL rather than
    `_update_drive_queue_entry_local`. Harmless for a fresh entry that has
    never retried (neither column is consulted until `attempts >= 1`).
    """
    state._update_drive_queue_entry_local(
        REPO, issue, launched_at=time.time() - seconds
    )
    conn = state.get_connection()
    aged = time.time() - seconds
    conn.execute(
        "UPDATE drive_queue SET reason_at = ?, retry_backoff_at = ? "
        "WHERE repo_name = ? AND issue_number = ?",
        (aged, aged, REPO, issue),
    )
    conn.commit()


def _die_and_relaunch(cli, coord_db, issue: int) -> None:
    """Simulate one full #2273 retry cycle against a currently-`running`
    entry: the drive is detected dead (one attempt spent, the entry backs
    off) and, once the backoff elapses, a fresh drive comes back up — the
    entry ends this call `running` again, one attempt heavier.

    Before #2273 "died and relaunched" was ONE tick; a test that needs a
    SECOND death detected against a genuinely live session (not just a
    spent attempt sitting `waiting`) now needs two — this is that pair,
    factored out because several existing regression tests simulate more
    than one death in sequence.

    The relaunch is ASSERTED here, not assumed. This helper's whole contract
    is "the entry ends this call `running`", and every caller's later
    assertions (`attempts == 2`, `state == "blocked"`, an escalation row) are
    only meaningful if it held. When #3145 widened
    `DISPATCH_FAILURE_MIN_BACKOFF_SECONDS` past the ageing this helper used
    to hardcode, the second `tick` silently did nothing and five callers
    failed far downstream on a confusing `'waiting' == 'blocked'` — none of
    them at the step that actually broke. Checking the postcondition where it
    is produced turns that into one honest failure at the real site.
    """
    _backdate(issue, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")  # retry: attempt spent, backs off
    _backdate_reason(coord_db, issue, PAST_BOTH_RETRY_GATES_SECONDS)
    cli("tick")  # backoff cleared: relaunches
    entry = queued(issue)
    assert entry["state"] == STATE_RUNNING, (
        f"_die_and_relaunch did not relaunch {REPO}#{issue}: state="
        f"{entry['state']!r} attempts={entry['attempts']} "
        f"last_reason={entry['last_reason']!r}"
    )


def test_back_to_back_ticks_launch_exactly_one_drive(cli, seed, launches):
    """THE regression for #1794.

    This is `docs/DRIVE_QUEUE.md` §2's install sequence in miniature:
    `systemctl --user enable --now …timer` fires one tick, and the runbook's
    own verification step (`systemctl --user start …service`) fires another
    seconds later. Asserted by COUNTING launches, not by the absence of an
    error message — the 2026-08-03 duplicate exited 0.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762", "--machine", "dellserver")

    first = cli("tick")
    assert first.exit_code == 0, first.output
    second = cli("tick")
    assert second.exit_code == 0, second.output

    assert len(launches) == 1, launches
    entry = queued(1762)
    assert entry["state"] == "running"
    assert entry["attempts"] == 0
    # The exact failure signature from the journal must be gone.
    assert "died without landing the work" not in second.output
    assert "retry" not in second.output
    assert "starting" in second.output
    # #3388: no `--max-parallel` given, so the global ceiling is derived from
    # this config's fleet shape — 2 repos * the default 1/repo ceiling,
    # clamped to `concurrency.max_workers` (2) — rather than the old
    # hardcoded 1. One entry occupying a slot out of that derived capacity
    # of 2 is exactly what "exactly one drive, and the ceiling did not
    # collapse to 1 just because only one repo has anything queued" looks
    # like; see coord.drive_queue.default_max_parallel.
    assert "1/2 occupied" in second.output


def test_a_still_starting_drive_is_reported_not_escalated(cli, seed, launches):
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    # Occupying a slot is the queue working — no queue-level alert for it.
    queue_alert = state._get_drive_escalation_local(
        QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE
    )
    assert queue_alert is None
    assert state._get_drive_escalation_local(REPO, 1762) is None
    assert "still starting" in queued(1762)["last_reason"]


def test_a_drive_genuinely_dead_past_the_window_still_retries(cli, seed, launches):
    """The window delays death detection by one interval; it never removes it.

    #2273 changed what happens immediately after: a `retry` reconciled THIS
    tick no longer relaunches in the SAME tick (see
    `test_a_relaunch_after_retry_waits_out_the_2273_backoff` right below for
    that spacing itself) — it still gets requeued and its attempt is still
    spent, which is what this test now pins.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "died without landing the work" in result.output
    # No relaunch THIS tick — #2273's backoff paces it (see below).
    assert len(launches) == 1, launches
    entry = queued(1762)
    assert entry["state"] == "waiting"
    assert entry["attempts"] == 1


def test_a_relaunch_after_retry_waits_out_the_2273_backoff(
    cli, seed, launches, coord_db
):
    """The spacing itself, end to end: a THIRD tick, run before the backoff
    has elapsed, still does not relaunch; ageing `reason_at` past it lets a
    FOURTH tick relaunch normally.

    #3145 adds the middle step that makes the WIDTH of the window observable
    from the CLI, not just the existence of a window: a tick aged out to the
    far end of a full-length pre-stash build
    (`coord.agent.PRE_STASH_BUILD_TIMEOUT_SECONDS`) must ALSO still defer.
    Without it this test passes against any floor at all — including the
    300.0s floor that produced the incident, where this entry's one remaining
    attempt would be spent inside the very agent stall that killed the first.
    Now the deferral has a verdict that can fail.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")  # retries; does not relaunch (pinned above)
    assert len(launches) == 1, launches

    still_backing_off = cli("tick")
    assert still_backing_off.exit_code == 0, still_backing_off.output
    assert len(launches) == 1, launches  # still paced
    assert queued(1762)["state"] == "waiting"

    # A full-length pre-stash build has now elapsed since the death — far
    # past the plain 60s tier, and the exact stall length the widened floor
    # exists to outlast. Still no relaunch.
    _backdate_reason(coord_db, 1762, _pre_stash_build_stall_seconds())
    inside_widened = cli("tick")
    assert inside_widened.exit_code == 0, inside_widened.output
    assert len(launches) == 1, (
        "relaunched while a full-length pre-stash build could still be "
        "holding the agent — the retry budget is being spent inside one "
        f"stall window again (#3145): {launches}"
    )
    assert queued(1762)["state"] == "waiting"

    _backdate_reason(coord_db, 1762, PAST_BOTH_RETRY_GATES_SECONDS)
    relaunched = cli("tick")
    assert relaunched.exit_code == 0, relaunched.output
    assert len(launches) == 2, launches
    entry = queued(1762)
    assert entry["state"] == "running"
    assert entry["attempts"] == 1


def test_a_dead_drives_own_exit_reason_reaches_the_queue_row(
    cli, seed, launches, coord_db
):
    """#1845/#1844, end-to-end: when the drive itself recorded why it
    stopped — a `drive_exited` audit row written before `coord drive`
    returned — the tick must carry THAT reason forward instead of
    overwriting it with "drive session died". The audit row is exactly
    what `coord.drive.Driver.run` already writes on every exit; the tick
    just wasn't reading it.

    Checked on the retry tick's OUTPUT (a successful relaunch blanks
    `last_reason` back to "" a moment later, same as any other retry — see
    `test_back_to_back_ticks_launch_exactly_one_drive`) and on the FINAL
    blocked row's `last_reason`, which is the one an operator actually goes
    looking at afterwards.

    #2273 inserts a real relaunch step between the two deaths: a `retry`
    no longer relaunches in the same tick, so the SECOND death has to be
    simulated against a session that came back up AFTER the #2273 backoff
    cleared, not the same tick as the first.
    """
    from coord.audit import record_audit

    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")

    def _own_reason(n: int) -> str:
        return (
            f"drive exited for claude-coordinator#1762 (exit_code=1): "
            f"merge attempted 3 times without landing (attempt {n})."
        )

    launched_at = queued(1762)["launched_at"]
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=_own_reason(1), repo=REPO, issue=1762,
        ts=launched_at + 5,
    )
    first_retry = cli("tick")
    assert first_retry.exit_code == 0, first_retry.output
    assert _own_reason(1) in first_retry.output
    assert "died without landing the work" not in first_retry.output
    assert queued(1762)["attempts"] == 1
    assert queued(1762)["state"] == "waiting"  # backing off, not relaunched yet

    # Wait out #2273's backoff, then relaunch — attempts stays 1, a fresh
    # session comes up.
    _backdate_reason(coord_db, 1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    relaunch = cli("tick")
    assert relaunch.exit_code == 0, relaunch.output
    assert queued(1762)["state"] == "running"
    assert queued(1762)["attempts"] == 1

    launched_at = queued(1762)["launched_at"]
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=_own_reason(2), repo=REPO, issue=1762,
        ts=launched_at + 5,
    )
    second_retry = cli("tick")
    assert second_retry.exit_code == 0, second_retry.output

    entry = queued(1762)
    assert entry["state"] == "blocked"
    assert entry["attempts"] == 2
    assert _own_reason(2) in entry["last_reason"]
    assert "died without landing the work" not in entry["last_reason"]
    assert state._get_drive_escalation_local(REPO, 1762) is not None


def test_a_review_fix_budget_stop_relaunches_with_a_budget_that_can_dispatch(
    cli, seed, launches, coord_db
):
    """#4117 end-to-end: a drive that died on `_decide_review`'s "review
    requested changes after N fix round(s) this drive — stopping" give-up
    must come back with a `--max-fix-rounds` the relaunched drive can
    actually SPEND, not just a `waiting` row.

    The row sits exactly at the #2972 lifetime ceiling (3 work legs
    against `--max-fix-rounds 2`), because the fix rounds this drive
    already spent on an earlier Test failure are the same lifetime figure
    the ceiling counts. Two separate decisions have to go the right way
    for the still-unanswered review fix to reach a worker, and they are
    made by different functions reading the same death text:
    `_reconcile_running`'s ceiling check (retry, not a permanent
    `(#2972)` block) and `_launch_argv`'s `--max-fix-rounds` resolution.
    Exempting only the first one yields a relaunch launched with
    `--max-fix-rounds 0`, which dies on `coord drive`'s own identical
    check having dispatched nothing — an idle row that burns a tmux
    launch per tick, which is the quadraui#2870 incident this closes. So
    the assertion is on the relaunch ARGV, the one observation that shows
    the remedy can reach a dispatch.
    """
    from coord.audit import record_audit
    from coord.drive_queue import entry_key

    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650", "--machine", "dellserver",
               "--max-fix-rounds", "2").exit_code == 0
    assert cli("tick").exit_code == 0
    assert queued(1650)["state"] == "running"

    # This drive's own history: the initial work leg plus the 2 fix rounds
    # it spent on an earlier Test failure — `legs_at_enqueue` was stamped
    # at 0 by the `add` above, so all 3 count against this row's budget.
    seed(assignments=[
        {"issue_number": 1650, "type": "work", "status": "done"}
        for _ in range(3)
    ])

    own_reason = (
        f"drive exited for {entry_key(REPO, 1650)} (exit_code=1): review "
        "requested changes after 2 fix round(s) this drive — stopping.\n"
        "   (review iteration 1/5 is NOT exhausted; this drive's own "
        "--max-fix-rounds is.)"
    )
    launched_at = queued(1650)["launched_at"]
    _backdate(1650, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=own_reason, repo=REPO, issue=1650,
        ts=launched_at + 5,
    )

    retry = cli("tick")
    assert retry.exit_code == 0, retry.output
    row = queued(1650)
    assert row["state"] == "waiting"
    assert row["attempts"] == 1
    assert "(#2972)" not in row["last_reason"]
    assert len(launches) == 1, launches  # paced by #2273's backoff, not yet

    _backdate_reason(coord_db, 1650, PAST_BOTH_RETRY_GATES_SECONDS)
    relaunch = cli("tick")
    assert relaunch.exit_code == 0, relaunch.output
    assert queued(1650)["state"] == "running"
    assert len(launches) == 2, launches

    argv = launches[1]
    assert "--max-fix-rounds" in argv, argv
    # The row's own per-drive figure, not the lifetime remainder of 0 —
    # `coord drive` dies on `fix_rounds >= max_fix_rounds` before
    # dispatching anything at 0.
    assert argv[argv.index("--max-fix-rounds") + 1] == "2", argv


def test_a_fix_round_ceiling_block_investigates_in_the_same_tick(
    cli, seed, launches, monkeypatch,
):
    """#4210 acceptance: the tick that blocks a row on the #2972 fix-round
    ceiling also runs the board doctor's failure-edge pass for that row, so
    a branch-specific Test failure reaches the investigate tier in minutes
    rather than waiting up to an hour for the scheduled sweep.

    The #4202 incident is exactly the gap this closes: the row was blocked
    at 01:27 and the hourly sweeps at 00:49 and 01:50 both misread it, so
    nothing acted at the failure edge at all.

    Setup mirrors the #4117 ceiling test above — 3 work legs against
    `--max-fix-rounds 2`, then a plain drive death that earns no ceiling
    exemption — so the `(#2972)` block is produced by the REAL tick, not
    written by hand. Only two things are stubbed, both "the world" rather
    than logic: the doctor's own `gh`/board classification walk (its own
    end-to-end coverage lives in tests/test_board_doctor.py), and the
    registered dispatcher for the cause, so this asserts the row reached
    the investigate tier without starting a real `claude -p` leg.
    """
    from coord import board_doctor, board_doctor_policy
    from coord.audit import record_audit
    from coord.drive_queue import entry_key
    from coord.models import Board

    key = entry_key(REPO, 1650)

    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650", "--machine", "dellserver",
               "--max-fix-rounds", "2").exit_code == 0
    assert cli("tick").exit_code == 0
    assert queued(1650)["state"] == "running"

    seed(assignments=[
        {"issue_number": 1650, "type": "work", "status": "done"}
        for _ in range(3)
    ])

    own_reason = (
        f"drive exited for {key} (exit_code=1): test still failing after 2 "
        "fix round(s) — stopping."
    )
    launched_at = queued(1650)["launched_at"]
    _backdate(1650, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=own_reason, repo=REPO, issue=1650,
        ts=launched_at + 5,
    )

    # The doctor's classification of that row, once it looks: a real,
    # branch-specific Test failure on a row already at the ceiling.
    failure_row = board_doctor.StuckRow(
        queue="drive-queue", key=key, state=STATE_BLOCKED,
        cause=board_doctor.CAUSE_TEST_FAILED_AT_CEILING, confidence="high",
        evidence=("failing_test=tests/test_thin_client_board_audit.py::test_x",),
        fresh=True,
    )
    monkeypatch.setattr(
        board_doctor, "_collect_rows_with_board",
        lambda **_: ([failure_row], Board()),
    )
    investigated: list[str] = []
    monkeypatch.setitem(
        board_doctor_policy.AUTO_DISPATCHERS,
        board_doctor.CAUSE_TEST_FAILED_AT_CEILING,
        lambda row: investigated.append(row.key) or True,
    )

    ceiling = cli("tick")
    assert ceiling.exit_code == 0, ceiling.output
    row = queued(1650)
    assert row["state"] == STATE_BLOCKED
    assert "(#2972)" in row["last_reason"]
    # The block and the investigation happened in the SAME tick.
    assert investigated == [key], ceiling.output
    assert "test-failure edge" in ceiling.output
    # No relaunch: the edge pass dispatches a fix-it leg through the
    # doctor, never another `coord drive --tmux`.
    assert len(launches) == 1, launches


def test_a_reconcile_only_tick_never_runs_the_test_failure_edge_pass(
    cli, seed, launches, monkeypatch,
):
    """`--reconcile-only` promises to start nothing new, and a fix-it leg
    is something new — so the same-tick failure-edge pass is skipped there
    even though the `(#2972)` block itself is still written.
    """
    from coord import board_doctor, board_doctor_policy
    from coord.audit import record_audit
    from coord.drive_queue import entry_key
    from coord.models import Board

    key = entry_key(REPO, 1650)

    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650", "--machine", "dellserver",
               "--max-fix-rounds", "2").exit_code == 0
    assert cli("tick").exit_code == 0
    seed(assignments=[
        {"issue_number": 1650, "type": "work", "status": "done"}
        for _ in range(3)
    ])
    launched_at = queued(1650)["launched_at"]
    _backdate(1650, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=(
            f"drive exited for {key} (exit_code=1): test still failing after "
            "2 fix round(s) — stopping."
        ),
        repo=REPO, issue=1650, ts=launched_at + 5,
    )

    failure_row = board_doctor.StuckRow(
        queue="drive-queue", key=key, state=STATE_BLOCKED,
        cause=board_doctor.CAUSE_TEST_FAILED_AT_CEILING, confidence="high",
        fresh=True,
    )
    monkeypatch.setattr(
        board_doctor, "_collect_rows_with_board",
        lambda **_: ([failure_row], Board()),
    )
    investigated: list[str] = []
    monkeypatch.setitem(
        board_doctor_policy.AUTO_DISPATCHERS,
        board_doctor.CAUSE_TEST_FAILED_AT_CEILING,
        lambda row: investigated.append(row.key) or True,
    )

    result = cli("tick", "--reconcile-only")
    assert result.exit_code == 0, result.output
    assert "(#2972)" in queued(1650)["last_reason"]
    assert investigated == []
    assert "test-failure edge" not in result.output


def test_a_thin_client_tick_declines_the_test_failure_edge_pass_out_loud(
    cli, seed, launches, monkeypatch,
):
    """A tick is safe to run from any machine that can reach the board
    daemon, but the failure-edge pass reads the daemon host's queues and
    board directly (same constraint `drive-queue sweep` states). On a thin
    client it must decline and SAY SO, not sweep an empty queue and not go
    silent — the daemon host's own tick still covers the row.
    """
    from coord import board_doctor, board_doctor_policy
    from coord.audit import record_audit
    from coord.drive_queue import entry_key

    key = entry_key(REPO, 1650)

    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650", "--machine", "dellserver",
               "--max-fix-rounds", "2").exit_code == 0
    assert cli("tick").exit_code == 0
    seed(assignments=[
        {"issue_number": 1650, "type": "work", "status": "done"}
        for _ in range(3)
    ])
    launched_at = queued(1650)["launched_at"]
    _backdate(1650, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=(
            f"drive exited for {key} (exit_code=1): test still failing after "
            "2 fix round(s) — stopping."
        ),
        repo=REPO, issue=1650, ts=launched_at + 5,
    )

    monkeypatch.setattr("coord.board_service.is_remote", lambda: True)

    def _must_not_run(**_):
        raise AssertionError("a thin client must not run the edge sweep")

    monkeypatch.setattr(board_doctor, "run_test_failure_edge_sweep", _must_not_run)
    investigated: list[str] = []
    monkeypatch.setitem(
        board_doctor_policy.AUTO_DISPATCHERS,
        board_doctor.CAUSE_TEST_FAILED_AT_CEILING,
        lambda row: investigated.append(row.key) or True,
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "(#2972)" in queued(1650)["last_reason"]
    assert investigated == []
    assert "not running the same-tick Test-failure-edge pass" in result.output
    assert f"{REPO}#1650" in result.output


def test_a_premise_refusal_park_escalates_exactly_once(
    cli, seed, launches, coord_db, monkeypatch,
):
    """#3719: a premise refusal (#3164) parks the entry, but unlike a
    `merge_ci_pending` park it never clears itself — `plan_tick`'s
    STATE_PARKED pre-pass just `continue`s on it forever (see
    `test_a_parked_policy_refusal_does_not_auto_resume_next_tick` in
    tests/test_drive_queue.py). Before this issue, that meant the entry
    sat parked and invisible until an operator happened to go looking in
    `coord drive-queue list`. The very tick that first parks it must now
    also write a `drive_escalations` row naming the human decision needed
    (confirm the premise now holds) and, as the mechanical half, a
    `clear-refusal` ahead of the requeue — `coord drive`'s `decide()` keys
    off the latest work assignment's own status column, so a bare requeue
    without first clearing the refusal would just die on it again. Because
    the pre-pass never re-emits a `Reconcile` for an already-parked entry, a
    second tick must NOT write a second escalation.
    """
    from coord.audit import record_audit
    from coord.models import PREMISE_REFUSAL_MARKER
    from coord import state as state_module

    calls = []
    real_record = state_module.record_drive_escalation

    def _spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real_record(*args, **kwargs)

    monkeypatch.setattr(state_module, "record_drive_escalation", _spy)

    seed(issues={4219: "open"})
    cli("add", REPO, "4219")
    cli("tick")

    reason = (
        f"drive exited for {REPO}#4219 (exit_code=1): work 721861c90bf3 "
        "refused on the issue's own false premise rather than doing the "
        f"dispatched work — the worker did the CORRECT thing (#3164). "
        f"{PREMISE_REFUSAL_MARKER}"
    )
    launched_at = queued(4219)["launched_at"]
    _backdate(4219, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=reason, repo=REPO, issue=4219,
        ts=launched_at + 5,
    )
    result = cli("tick")
    assert result.exit_code == 0, result.output

    entry = queued(4219)
    assert entry["state"] == "parked"
    assert entry["attempts"] == 0

    escalation = state._get_drive_escalation_local(REPO, 4219)
    assert escalation is not None
    proposed = escalation["proposed_command"]
    assert "coord drive-queue clear-refusal" in proposed
    assert "coord drive-queue remove" in proposed
    assert "coord drive-queue add" in proposed
    # The clear-refusal must run BEFORE the requeue it precedes, or the
    # requeue's own redispatch races the still-unset premise-recheck flag.
    assert proposed.index("clear-refusal") < proposed.index("remove")
    assert PREMISE_REFUSAL_MARKER in escalation["reason"]
    assert "refusal=premise" in escalation["gate_readings"]
    first_created_at = escalation["created_at"]
    assert len(calls) == 1, calls

    # A second tick: the entry stays parked, no second escalation write.
    second = cli("tick")
    assert second.exit_code == 0, second.output
    assert queued(4219)["state"] == "parked"
    still = state._get_drive_escalation_local(REPO, 4219)
    assert still is not None
    assert still["created_at"] == first_created_at
    # The actual write call count — not just the preserved `created_at` —
    # is the assertion that would fail if the sweep re-escalated.
    assert len(calls) == 1, calls


def test_exhausted_ci_stale_escalation_proposes_revalidate_not_a_requeue(
    cli, seed, launches, coord_db, config_file
):
    """#3016 regression fixture — the exact claude-coordinator#2983 shape
    (2026-08-31), rendered end-to-end through the real `coord drive-queue
    tick` -> escalation write -> `coord escalate list` path: a merge-gate
    death whose OWN reason already names `coord merge --revalidate` as the
    fix must not have the escalation's `proposed_command` — the ONE field a
    one-click "Run proposed fix" menu actually runs — propose the blanket
    `drive-queue remove && add` requeue instead. #2424 already fixed the
    parallel misdirection in the `reason` prose; this pins the field that
    executes.
    """
    from coord.audit import record_audit

    seed(issues={2983: "open"})
    cli("add", REPO, "2983")
    cli("tick")

    def _own_reason(n: int) -> str:
        return (
            f"drive exited for {REPO}#2983 (exit_code=1): merge attempted "
            f"3 times without landing.\n"
            "   Last board state: status='PENDING' reason='CI stale: checks "
            "predate the current base (...); auto-rerun budget exhausted "
            "(2/2) — re-run CI (`coord merge --revalidate`) before merging'"
            f" (attempt {n})"
        )

    launched_at = queued(2983)["launched_at"]
    _backdate(2983, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=_own_reason(1), repo=REPO, issue=2983,
        ts=launched_at + 5,
    )
    cli("tick")

    _backdate_reason(coord_db, 2983, DRIVE_STARTUP_GRACE_SECONDS + 60)
    relaunch = cli("tick")
    assert relaunch.exit_code == 0, relaunch.output
    assert queued(2983)["state"] == "running"

    launched_at = queued(2983)["launched_at"]
    _backdate(2983, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=_own_reason(2), repo=REPO, issue=2983,
        ts=launched_at + 5,
    )
    second_retry = cli("tick")
    assert second_retry.exit_code == 0, second_retry.output

    entry = queued(2983)
    assert entry["state"] == "blocked"

    listing = CliRunner().invoke(
        main, ["escalate", "list", "--config", str(config_file)]
    )
    assert listing.exit_code == 0, listing.output
    assert f"{REPO} #2983" in listing.output
    assert "coord merge --revalidate" in listing.output
    assert f"--only {REPO}#2983" in listing.output
    assert "drive-queue remove" not in listing.output
    assert "drive-queue add" not in listing.output

    escalation = state._get_drive_escalation_local(REPO, 2983)
    assert escalation is not None
    proposed = escalation["proposed_command"]
    assert proposed == f"coord merge --revalidate --only {REPO}#2983"


def test_a_size_triage_pending_refusal_parks_and_resumes_on_verdict(
    cli, seed, launches, coord_db,
):
    """#3971, end-to-end — the quadraui#2304 incident reproduced and fixed.
    `coord.dispatch.enforce_preflight_guard`'s "a size-triage review is
    running ... retry once it posts its verdict" refusal carries the SAME
    `EXIT_DISPATCH_REFUSED` exit code as the genuinely permanent refusal
    pinned by the test just below, but it is TEMPORARY: the row must PARK,
    not BLOCK, with `attempts` untouched, while the triage leg is in
    flight, and must resume to `waiting` — and relaunch, same tick — the
    first tick after that leg's own `review_target` assignment goes
    terminal. No queue surgery, no cascaded `blocked` on any `after=`
    dependent.
    """
    from coord.audit import record_audit
    from coord.decomposition_chat import (
        SIZE_TRIAGE_PENDING_MARKER,
        size_triage_review_target_for,
    )
    from coord.drive import EXIT_DISPATCH_REFUSED

    seed(issues={2304: "open"})
    cli("add", REPO, "2304")
    cli("tick")
    assert queued(2304)["attempts"] == 0

    refusal = (
        "drive exited for claude-coordinator#2304 (exit_code="
        f"{EXIT_DISPATCH_REFUSED}): dispatch failed: issue #2304 flagged "
        "by the preflight size scorer (score 4/4): 3 file(s) declared. A "
        "size-triage review is running on 'dellserver' "
        "(review_target='size-triage-2304') — retry once it posts its "
        f"verdict. {SIZE_TRIAGE_PENDING_MARKER}"
    )
    launched_at = queued(2304)["launched_at"]
    _backdate(2304, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=refusal, repo=REPO, issue=2304,
        ts=launched_at + 5,
        details={"exit_code": EXIT_DISPATCH_REFUSED, "error": refusal},
    )

    # The triage leg itself is still on the board, non-terminal.
    review_target = size_triage_review_target_for(2304)
    coord_db.execute(
        "INSERT INTO assignments "
        "(assignment_id, repo_name, issue_number, issue_title, "
        " machine_name, type, status, review_target, dispatched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "triage-2304", REPO, 2304, "[size-triage] issue 2304",
            "dellserver", "review", "running", review_target, launched_at + 1,
        ),
    )
    coord_db.commit()

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert len(launches) == 1, launches  # parked, not retried — no relaunch

    entry = queued(2304)
    assert entry["state"] == "parked"
    assert entry["attempts"] == 0
    assert SIZE_TRIAGE_PENDING_MARKER in entry["last_reason"]

    # The triage leg posts its verdict and goes terminal.
    coord_db.execute(
        "UPDATE assignments SET status = 'done' WHERE assignment_id = ?",
        ("triage-2304",),
    )
    coord_db.commit()

    resumed = cli("tick")
    assert resumed.exit_code == 0, resumed.output
    assert len(launches) == 2, launches  # resumed AND relaunched, same tick

    entry = queued(2304)
    assert entry["state"] == "running"
    assert entry["attempts"] == 0


def _size_triage_parked_entry(issue: int):
    """A `parked`-on-size-triage-pending queue entry, for the shell-half
    tests below."""
    from coord.decomposition_chat import SIZE_TRIAGE_PENDING_MARKER
    from coord.drive_queue import STATE_PARKED, QueueEntry

    return QueueEntry(
        repo=REPO, issue=issue, position=1, state=STATE_PARKED,
        last_reason=(
            f"issue #{issue} flagged by the preflight size scorer — retry "
            f"once it posts its verdict. {SIZE_TRIAGE_PENDING_MARKER}"
        ),
    )


def _triage_row(issue: int, status: str, *, repo: str = REPO) -> dict:
    from coord.decomposition_chat import size_triage_review_target_for

    return {
        "assignment_id": f"triage-{issue}",
        "repo_name": repo,
        "issue_number": issue,
        "type": "review",
        "status": status,
        "review_target": size_triage_review_target_for(issue),
    }


def test_fetch_size_triage_pending_reads_the_routed_board_not_the_local_db(
    monkeypatch,
):
    """#3971 shell half, #615: the triage leg's status must come from the
    board payload `_fetch_board_payload` resolves — the daemon's `GET
    /board` on a thin client, the local DB only when no `board_service` is
    configured — never from a direct `coord.state.build_board`, which
    silently reads an empty board on a thin client. `build_board` is
    booby-trapped here, so a regression back to the local read fails this
    test rather than quietly answering "nothing in flight"."""
    import coord.commands.drive_queue as dq
    import coord.state as state_mod

    def exploding_build_board():
        raise AssertionError("build_board must not be called — read is routed")

    monkeypatch.setattr(state_mod, "build_board", exploding_build_board)
    monkeypatch.setattr(
        dq, "_fetch_board_payload",
        lambda: {"assignments": [_triage_row(2304, "running")]},
    )

    entry = _size_triage_parked_entry(2304)
    assert dq._fetch_size_triage_pending([entry]) == {entry.key: True}


def test_fetch_size_triage_pending_clears_once_the_triage_leg_is_terminal(
    monkeypatch,
):
    import coord.commands.drive_queue as dq

    monkeypatch.setattr(
        dq, "_fetch_board_payload",
        lambda: {"assignments": [_triage_row(2304, "done")]},
    )

    entry = _size_triage_parked_entry(2304)
    assert dq._fetch_size_triage_pending([entry]) == {entry.key: False}


def test_fetch_size_triage_pending_ignores_a_same_target_row_in_another_repo(
    monkeypatch,
):
    """`review_target` is only unique within a repo — a still-running
    `size-triage-2304` in a DIFFERENT repo must not keep this entry
    parked, and must not be mistaken for this one's verdict either."""
    import coord.commands.drive_queue as dq

    monkeypatch.setattr(
        dq, "_fetch_board_payload",
        lambda: {
            "assignments": [
                _triage_row(2304, "running", repo="other-repo"),
                _triage_row(2304, "done"),
            ]
        },
    )

    entry = _size_triage_parked_entry(2304)
    assert dq._fetch_size_triage_pending([entry]) == {entry.key: False}


def test_fetch_size_triage_pending_fails_closed_on_an_unreadable_board(
    monkeypatch,
):
    """An unreadable board is not evidence that the triage finished: the
    entry stays parked rather than resuming Work dispatch against an issue
    a paid triage session may still be about to split."""
    import coord.commands.drive_queue as dq

    def boom():
        raise RuntimeError("daemon unreachable")

    monkeypatch.setattr(dq, "_fetch_board_payload", boom)

    entry = _size_triage_parked_entry(2304)
    assert dq._fetch_size_triage_pending([entry]) == {entry.key: True}


def test_fetch_size_triage_pending_ignores_other_parks_and_reads_no_board(
    monkeypatch,
):
    """No board read at all on a tick where nothing is parked this way —
    the common case."""
    import coord.commands.drive_queue as dq
    from coord.drive_queue import STATE_PARKED, QueueEntry

    def boom():
        raise AssertionError("no board read when nothing is parked on triage")

    monkeypatch.setattr(dq, "_fetch_board_payload", boom)

    entry = QueueEntry(
        repo=REPO, issue=2304, position=1, state=STATE_PARKED,
        last_reason="CI running: checks pending",
    )
    assert dq._fetch_size_triage_pending([entry]) == {}


def test_a_permanent_dispatch_refusal_blocks_on_the_first_tick_no_attempt_spent(
    cli, seed, launches,
):
    """#1844, end-to-end. The regression test built from the exact #1817
    shape: `coord drive` refused a dispatch on a deterministic pre-dispatch
    guard (`enforce_oracle_readiness`) and exited `EXIT_DISPATCH_REFUSED`,
    recorded as `details.exit_code` on its own `drive_exited` audit row
    (exactly what `coord.drive.Driver._drive_exit_summary` writes after this
    issue's `coord/drive.py` fix). The tick must NOT treat this like the
    genuine-death case (`test_a_dead_drives_own_exit_reason_reaches_the_
    queue_row` above): straight to `blocked`, `attempts` UNCHANGED — not
    incremented once and then reset, literally never touched — and
    `last_reason` must carry the guard's own remedy.
    """
    from coord.audit import record_audit
    from coord.drive import EXIT_DISPATCH_REFUSED

    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    assert queued(1762)["attempts"] == 0

    refusal = (
        "drive exited for claude-coordinator#1762 (exit_code="
        f"{EXIT_DISPATCH_REFUSED}): dispatch failed: Issue #1762 is part of "
        "oracle-opted-in milestone ms-51 (Gate A satisfied) but has no "
        "acceptance slice yet — run `coord acceptance author "
        "claude-coordinator <tracking_issue> --issue 1762` first."
    )
    launched_at = queued(1762)["launched_at"]
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=refusal, repo=REPO, issue=1762,
        ts=launched_at + 5,
        details={"exit_code": EXIT_DISPATCH_REFUSED, "error": refusal},
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert refusal in result.output
    # NOT the retry path: no second launch, no requeue.
    assert len(launches) == 1, launches
    assert "died without landing the work" not in result.output

    entry = queued(1762)
    assert entry["state"] == "blocked"
    assert entry["attempts"] == 0
    assert refusal in entry["last_reason"]
    assert "coord acceptance author" in entry["last_reason"]
    assert state._get_drive_escalation_local(REPO, 1762) is not None


def test_a_confirmed_merge_exit_marks_done_and_never_relaunches(
    cli, seed, launches,
):
    """#2850, end-to-end: the reported vimcode#536 incident. A drive that
    exits 0 having genuinely MERGED (its own `drive_exited` audit summary
    carries `coord.models.MERGE_LANDED_MARKER`, exactly what
    `coord.drive.decide`'s "terminal: merged" branch now writes) must mark
    the queue entry `done` on the very first tick that observes it — NOT
    fall through to the generic death diagnosis and requeue a second launch
    for work that is already finished. Before this fix the tick's own log
    read `exit_code=0: ✓ MERGED … has landed` and STILL requeued it
    "(attempt 1/2)" and relaunched — a bogus `running` row that then
    shadowed every `--after` dependent chained onto it.
    """
    from coord.audit import record_audit
    from coord.models import MERGE_LANDED_MARKER

    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    assert len(launches) == 1, launches

    merged_reason = (
        "drive exited for claude-coordinator#1762 (exit_code=0): ✓ MERGED "
        f"— issue-1762-example has landed on develop\n   {MERGE_LANDED_MARKER}"
    )
    launched_at = queued(1762)["launched_at"]
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    record_audit(
        tier="business", category="drive", event_type="drive_exited",
        actor="drive", summary=merged_reason, repo=REPO, issue=1762,
        ts=launched_at + 5,
        details={"exit_code": 0, "reason": merged_reason},
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "done" in result.output.lower()
    # NOT the retry path: no second launch was ever spawned for this issue.
    assert len(launches) == 1, launches

    entry = queued(1762)
    assert entry["state"] == "done"
    assert entry["attempts"] == 0  # never spent — this was never a death
    assert MERGE_LANDED_MARKER in (entry["last_reason"] or "")


# ── #1891: `parked` — a missing CI verdict must not consume merge budget ────
#
# Black-box per this repo's CLAUDE.md: drives the queue through a simulated
# pending-CI window (a `merge_queue` row persisted the SAME way a real `coord
# merge` attempt would leave it after observing `checks_pending`) and asserts
# on `coord drive-queue list`/`status`'s RENDERED output, not just internal
# counters — a held queue must not look like an idle one.


def _seed_ci_pending_merge_row(coord_db, issue: int, *, reason: str = "CI running: build") -> None:
    """A `merge_queue` row shaped the way a live `coord merge --only` attempt
    leaves it after observing `checks_pending` — `entry.state` stays
    ``pending`` (unchanged, per `merge_queue.process()`), only `error`
    carries the `CI_PENDING_PREFIX`-tagged reason. This is exactly what
    `_local_merge_queue_rows()` reads back for a standalone/local-DB tick
    (this test suite's environment — no daemon `board_service` configured).
    """
    coord_db.execute(
        "INSERT INTO merge_queue "
        "(assignment_id, repo_name, repo_github, branch, target_branch, "
        " issue_number, issue_title, state, error, enqueued_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (
            f"w{issue}", REPO, "john/claude-coordinator", f"work-{issue}", "main",
            issue, f"issue {issue}", reason, time.time(),
        ),
    )
    coord_db.commit()


def test_a_parked_entry_renders_distinctly_from_waiting_and_blocked(
    cli, seed, launches, coord_db,
):
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    assert queued(1762)["state"] == "running"

    _seed_ci_pending_merge_row(coord_db, 1762)
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "parked" in result.output
    assert "CI running: build" in result.output

    entry = queued(1762)
    assert entry["state"] == "parked"
    assert entry["attempts"] == 0  # the whole point: never spent

    listing = cli("list")
    assert re.search(r"claude-coordinator#1762\s+parked", listing.output)
    assert "waiting" not in listing.output
    assert "blocked" not in listing.output

    status = cli("status")
    assert "1 parked" in status.output
    assert "blocked" not in status.output
    # No escalation of any kind — parked is quiet by design, unlike blocked.
    assert state._get_drive_escalation_local(REPO, 1762) is None
    assert (
        state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
        is None
    )


def test_a_parked_entry_resumes_and_launches_once_ci_reports_no_operator(
    cli, seed, launches, coord_db,
):
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _seed_ci_pending_merge_row(coord_db, 1762)
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")
    assert queued(1762)["state"] == "parked"

    # Checks report — clear the persisted signal exactly as the NEXT live
    # `coord merge` attempt (or a fresh `_gate_refresher` pass) would once
    # GitHub reports a real conclusion. No `coord drive-queue` command is
    # involved — the very next tick is the only thing that runs.
    coord_db.execute(
        "UPDATE merge_queue SET error = NULL WHERE issue_number = ?", (1762,)
    )
    coord_db.commit()

    result = cli("tick")
    assert result.exit_code == 0, result.output
    entry = queued(1762)
    assert entry["state"] == "running"  # resumed straight into a fresh launch
    assert entry["attempts"] == 0
    assert len(launches) == 2, launches

    status = cli("status")
    assert "parked" not in status.output
    assert "1 running" in status.output


def test_a_still_parked_entry_stays_parked_across_a_quiet_tick(
    cli, seed, launches, coord_db,
):
    """No regression: a tick that fires while CI is STILL pending leaves the
    entry exactly where it was — no relaunch, no write, no drift."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _seed_ci_pending_merge_row(coord_db, 1762)
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")
    assert queued(1762)["state"] == "parked"
    assert len(launches) == 1, launches

    result = cli("tick")
    assert result.exit_code == 0, result.output
    entry = queued(1762)
    assert entry["state"] == "parked"
    assert entry["attempts"] == 0
    assert len(launches) == 1, launches  # no second launch attempt


def test_a_merge_ci_pending_park_never_escalates(cli, seed, launches, coord_db):
    """#3719's sweep targets only the two causes a human must decide
    (policy/premise refusal) — a `merge_ci_pending` park is self-healing
    (the pre-pass in `plan_tick` resumes it the moment CI reports), so it
    must never write a `drive_escalations` row, no matter how many quiet
    ticks it sits through."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _seed_ci_pending_merge_row(coord_db, 1762)
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")
    assert queued(1762)["state"] == "parked"
    assert state._get_drive_escalation_local(REPO, 1762) is None

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert queued(1762)["state"] == "parked"
    assert state._get_drive_escalation_local(REPO, 1762) is None


# ── #2158: a park must have an exit that is not the merge it blocks ────────
#
# #1891's resume predicate was refreshable ONLY by a live `coord merge`
# attempt — the raw `merge_queue.error` string above is written by
# `merge_queue.process()` and by nothing else — and a parked entry by
# definition runs none. So the predicate that RELEASES the park was refreshed
# only by the action the park WITHHOLDS.
#
# claude-coordinator#2138, 2026-08-12 (UTC): CI run 31570947900 completed
# green at 06:48:51; the park below was written at 06:49:32 quoting "CI
# running: no-gh-on-path, test (3.13), test (3.12)"; the entry then held that
# 41-second-stale reading for 7h25m over a fully satisfied gate, invisible in
# every tick's output, until an unrelated merge happened to rewrite the board.
# Both tests here are that entry — one per exit the fix gives it.


@pytest.fixture
def board_merge_plan(monkeypatch):
    """Put a `merge_plan` section into the tick's `/board` payload.

    This suite's lane is the standalone/local-DB one, which has none: the
    plan is computed, not stored, so `_local_merge_queue_rows()` backfills the
    raw table only (see its docstring). This stands in for the DAEMON lane,
    where `GET /board` ships a `merge_plan[]` carrying `_entry_gate_status`'s
    fresh re-derivation plus `summarize_counts`'s CI rollup on every build.

    What it deliberately does NOT touch is `merge_queue.error` — that stays
    exactly as the parking `coord merge` attempt left it, which is the whole
    point: the entry must resume with no live merge having run in between.
    """
    from coord.drive_state import BoardFetcher

    real_fetch = BoardFetcher.fetch
    rows: list[dict] = []

    def fetch_with_plan(self, *args, **kwargs):
        payload = real_fetch(self, *args, **kwargs)
        if isinstance(payload, dict):
            payload = {**payload, "merge_plan": list(rows)}
        return payload

    monkeypatch.setattr(BoardFetcher, "fetch", fetch_with_plan, raising=True)

    def _set(*plan_rows: dict) -> None:
        rows[:] = list(plan_rows)

    return _set


def _plan_row(issue: int, *, reason=None, passed=0, failed=0, running=0) -> dict:
    """One `/board` `merge_plan` row as `serve_app` ships it — `asdict` of a
    `PlannedMerge`, so `ci_summary` is a nested `CiCheckSummary` dict."""
    return {
        "repo_name": REPO,
        "issue_number": issue,
        "reason": reason,
        "ci_summary": {
            "passed": passed,
            "failed": failed,
            "running": running,
            "failed_names": [],
            "first_failed_url": None,
        },
    }


def _park(cli, seed, coord_db, issue: int = 2138) -> None:
    """Drive a fresh entry all the way into `parked` on pending CI."""
    seed(issues={issue: "open"})
    cli("add", REPO, str(issue))
    cli("tick")
    _seed_ci_pending_merge_row(
        coord_db,
        issue,
        reason="CI running: no-gh-on-path, test (3.13), test (3.12)",
    )
    _backdate(issue, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")
    assert queued(issue)["state"] == "parked"


def test_a_parked_entry_resumes_when_the_boards_own_ci_rollup_reports_green(
    cli, seed, launches, coord_db, board_merge_plan,
):
    """THE #2158 regression.

    CI finishes and the board's next build sees it: the plan re-derives this
    entry clean and its `ci_summary` shows all 8 checks green. The raw
    `merge_queue.error` is UNCHANGED — no `coord merge` has run, and none can,
    because the entry is parked. The very next `drive-queue tick` must resume
    it anyway.
    """
    _park(cli, seed, coord_db)
    assert len(launches) == 1, launches

    # 06:48:51 — the run completes, all green. Nothing else happens: no
    # operator, no merge, no other command. The raw row still says "CI
    # running: ..." and will say so forever.
    board_merge_plan(_plan_row(2138, reason=None, passed=8))
    persisted = coord_db.execute(
        "SELECT error FROM merge_queue WHERE issue_number = ?", (2138,)
    ).fetchone()
    assert persisted["error"].startswith("CI running:")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    entry = queued(2138)
    assert entry["state"] == "running"  # resumed straight into a fresh launch
    assert entry["attempts"] == 0  # …and still free, per #1891
    assert len(launches) == 2, launches

    status = cli("status")
    assert "parked" not in status.output


def test_a_park_the_boards_rollup_still_calls_pending_does_not_hot_loop(
    cli, seed, launches, coord_db, board_merge_plan,
):
    """The other half: CI genuinely still running is not evidence against the
    park — it agrees with it. No resume, no relaunch, whatever the clock says
    (this park is backdated 30h, far past `PARK_STALE_SECONDS`, and a reading
    the board re-derives every build is never stale)."""
    _park(cli, seed, coord_db)
    board_merge_plan(_plan_row(2138, reason="CI running: test (3.12)", running=1))
    _backdate_reason(coord_db, 2138, 30 * 3600)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert queued(2138)["state"] == "parked"
    assert len(launches) == 1, launches
    assert "1 parked" in cli("status").output


def test_a_park_that_can_never_refresh_itself_ages_out_and_relaunches(
    cli, seed, launches, coord_db,
):
    """The second exit, for the lane where no rollup can ever arrive.

    No `merge_plan` section at all — the daemon-host tick, this suite's own
    default lane. The reading holding this park has no read-path writer in
    existence, so past `PARK_STALE_SECONDS` the tick stops believing it rather
    than holding a possibly-mergeable entry forever.
    """
    _park(cli, seed, coord_db)
    _backdate_reason(coord_db, 2138, PARK_STALE_SECONDS + 60)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "#2158" in result.output
    entry = queued(2138)
    assert entry["state"] == "running"
    assert entry["attempts"] == 0  # ageing out spends nothing either
    assert len(launches) == 2, launches


def test_a_park_younger_than_the_ceiling_is_left_alone(
    cli, seed, launches, coord_db,
):
    """The ceiling is a backstop, not a second CI timeout — a park inside it
    behaves exactly as it did before #2158."""
    _park(cli, seed, coord_db)
    _backdate_reason(coord_db, 2138, PARK_STALE_SECONDS - 120)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert queued(2138)["state"] == "parked"
    assert len(launches) == 1, launches


# ── #2182: a park is bounded (#2158) but was never RE-CHECKED — a cleared
# gate waited up to the 45-minute ceiling even though `coord merge --plan`
# could answer correctly on demand the whole time.
#
# claude-coordinator#2159, 2026-08-13: at 03:25:46 UTC, `coord merge
# --dry-run` for a parked entry read READY (no gate objection) while `coord
# drive-queue list`, reading the SAME board a moment later, still read
# `parked`. The root cause (confirmed by reading the tick's own board-fetch
# path, not merely suspected): the daemon host — the ONLY machine that ever
# runs this tick (`docs/AGENT_OPERATIONS.md`) — reads the local DB directly
# and never computes a `merge_plan` section at all (see
# `coord.commands.drive_queue._local_merge_queue_rows`'s docstring), so
# `IssueFacts.merge_ci_pending_live` is unconditionally `False` there and
# only the #2158 ceiling could ever have released the park — never CI
# actually reporting.
#
# These tests exercise the REAL live re-check (`coord.merge_queue.
# entry_gate_status`, called by `_fetch_live_ci_gate`), not a pre-injected
# `merge_plan` row the way `board_merge_plan` above stands in for the
# daemon-fronted lane — this suite's default lane (no daemon, no
# `board_service`) IS the exact lane #2159 hit.


_NO_GATES_CONFIG_YAML = f"""\
repos:
  - name: {REPO}
    github: john/claude-coordinator
    default_branch: main
  - name: {OTHER_REPO}
    github: john/quadraui
    default_branch: main
machines:
  - name: dellserver
    host: dellserver
    repos: [{REPO}, {OTHER_REPO}]
reviews:
  enabled: false
pipeline:
  default_gates: []
"""


@pytest.fixture
def cli_no_gates(tmp_path: Path):
    """Same shape as `cli` above, but review/smoke are OFF.

    #2182's live re-check calls the REAL `coord.merge_queue.
    entry_gate_status` — the same function `coord merge --plan` uses — which
    evaluates review/smoke BEFORE it ever reaches the CI gate under test
    here. `config_file`'s default gate list (`["test", "review", "merge"]`,
    `reviews.enabled: true` by default) would block every re-check on a
    verdict these tests never seed — a different, real gate, just not the
    one #2182 is about. A genuinely-parked entry in production already
    cleared review/smoke to reach the CI block in the first place (that is
    the gate order `entry_gate_status` evaluates in); these tests start
    past that point on purpose, same as `_seed_ci_pending_merge_row` above
    already does for the pre-#2182 machinery.
    """
    path = tmp_path / "coordinator-no-gates.yml"
    path.write_text(_NO_GATES_CONFIG_YAML)

    def run(*args: str):
        return CliRunner().invoke(main, ["drive-queue", *args, "--config", str(path)])

    return run


class _FakeLiveCi:
    """Stands in for the live backend `coord.ci_store.build_ci_store` would
    normally construct (`coord.ci_github.GitHubCi`) — a real `gh` client,
    which these tests must never touch."""

    def __init__(self, state: dict) -> None:
        self._state = state

    @property
    def is_available(self) -> bool:
        return True

    def list_checks_for_pr(self, repo: str, number: int) -> list:
        return list(self._state["checks"])

    def expects_checks(self, repo: str, number: int) -> bool:
        return True


@pytest.fixture
def live_ci_backend(monkeypatch):
    """Fake the live `ci_store`/`github_ops` seam #2182's re-check calls.

    Patches `coord.ci_store.build_ci_store` (what constructs the live
    backend) and the three `coord.github_ops` functions the CI gate reaches
    for once the checks themselves resolve (`get_branch_commit_timestamp`
    for the #1851 staleness check, `get_pr_commit_messages` for the #1318
    epic-closing-keyword gate, and `check_pr_mergeable` for the #1877 /
    #2380 "is this PR actually CONFLICTING?" disambiguation) — the same
    seams `tests/test_board_read_path.py` fakes for the equivalent
    `/board`-side gate. Returns a setter, `live_ci_backend(checks,
    mergeable=...)`.

    `mergeable` defaults to `None` — GitHub's own "still computing /
    unknown" verdict, which every gate treats as inconclusive, so the
    default leaves the pre-#2380 reading of every scenario here untouched.
    Pass `mergeable=False` for the #2380 case (a DIRTY/CONFLICTING PR,
    whose `gh pr checks` fetch fails because GitHub can never build a merge
    ref for it). Faking it matters beyond convenience: `launches`
    monkeypatches `subprocess.run` process-wide, so an unfaked probe would
    (a) really shell out to `gh` from a unit test and (b) land in
    `launches` as a phantom extra "launch".
    """
    import coord.ci_store as ci_store_module
    import coord.github_ops as github_ops

    state: dict = {"checks": [], "mergeable": None}
    monkeypatch.setattr(
        ci_store_module, "build_ci_store", lambda t, **_kw: _FakeLiveCi(state)
    )
    # A small, fixed base-commit timestamp: every check below starts well
    # after it, so the #1851 staleness gate reads "fresh", not "stale".
    monkeypatch.setattr(
        github_ops, "get_branch_commit_timestamp", lambda repo, branch: 1.0
    )
    monkeypatch.setattr(github_ops, "get_pr_commit_messages", lambda repo, n: [])
    monkeypatch.setattr(
        github_ops, "check_pr_mergeable", lambda repo, n: state["mergeable"]
    )

    def _set(checks: list, *, mergeable: bool | None = None) -> None:
        state["checks"] = checks
        state["mergeable"] = mergeable

    return _set


def _green_check(name: str = "test (3.12)"):
    from coord.ci_store import CheckRun

    return CheckRun(
        name=name, status="completed", conclusion="success",
        url="", run_id="1", started_at=100.0, completed_at=160.0,
    )


def _failed_check(name: str = "test (3.12)"):
    from coord.ci_store import CheckRun

    return CheckRun(
        name=name, status="completed", conclusion="failure",
        url="", run_id="1", started_at=100.0, completed_at=160.0,
    )


def _running_check(name: str = "test (3.12)"):
    from coord.ci_store import CheckRun

    return CheckRun(
        name=name, status="in_progress", conclusion=None,
        url="", run_id="1", started_at=100.0, completed_at=None,
    )


def _park_with_pr(
    cli, seed, coord_db, issue: int = 2159, pr_number: int = 42,
    reason: str = "CI running: test (3.12)",
) -> None:
    """`_park` above, plus a `pr_number` on the raw row.

    #2182's live re-check (unlike the pre-#2182 machinery it falls back to)
    needs a PR to ask the CI backend about — exactly what a real `coord
    merge` attempt would already have set on this row before ever parking
    it (the CI gate only writes a `CI running:`/`CI infra:` error when
    `entry.pr_number` is truthy in the first place).

    *reason* defaults to the plain CI-pending shape; pass a
    `CI_FLAKY_PREFIX`-tagged one (#2252, "CI re-checking: ...") to exercise
    that sibling park instead (#4384).
    """
    seed(issues={issue: "open"})
    cli("add", REPO, str(issue))
    cli("tick")
    _seed_ci_pending_merge_row(coord_db, issue, reason=reason)
    coord_db.execute(
        "UPDATE merge_queue SET pr_number = ? WHERE issue_number = ?",
        (pr_number, issue),
    )
    coord_db.commit()
    _backdate(issue, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")
    assert queued(issue)["state"] == "parked"


def test_a_parked_entry_resumes_on_a_live_gate_recheck_well_inside_the_ceiling(
    cli_no_gates, seed, launches, coord_db, live_ci_backend,
):
    """THE #2182 regression, reproduced rather than injected.

    CI reports green seconds after the park — nowhere near
    `PARK_STALE_SECONDS` — and no live `coord merge` runs in between. Before
    #2182 this entry would sit `parked` until the 45-minute ceiling; now the
    very next tick asks the live gate itself (the same call `coord merge
    --plan` makes) and resumes immediately.
    """
    _park_with_pr(cli_no_gates, seed, coord_db)
    assert len(launches) == 1, launches

    live_ci_backend([_green_check()])

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    entry = queued(2159)
    assert entry["state"] == "running"  # resumed straight into a fresh launch
    assert entry["attempts"] == 0  # #1891: still free — no attempt spent
    assert len(launches) == 2, launches

    status = cli_no_gates("status")
    assert "parked" not in status.output


def test_a_ci_flaky_park_resumes_on_a_live_gate_recheck_well_inside_the_ceiling(
    cli_no_gates, seed, launches, coord_db, live_ci_backend,
):
    """THE #4384 regression, reproduced rather than injected.

    claude-coordinator#4384, 2026-12-11 (quadraui#3338): an entry parked on
    #2252's "CI re-checking: ... — re-running once before treating as
    broken" (`CI_FLAKY_PREFIX`) sat for 2h12m after the rerun GitHub had
    actually launched already reported `pass` — `_fetch_live_ci_gate`'s
    `targets` filter named only `is_ci_pending_reason`/`is_ci_infra_reason`/
    `is_ci_unreadable_reason`, so a #2252 park was never handed to the live
    re-check #2182 built for exactly this shape, and could only ever clear
    via the 45-minute `PARK_STALE_SECONDS` ceiling (or later, if the
    daemon-host tick's own stale-reading fallback also missed it). Fixed by
    adding `is_ci_flaky_reason` to that filter, mirroring the three
    siblings it already covers.
    """
    _park_with_pr(
        cli_no_gates, seed, coord_db,
        reason=(
            "CI re-checking: gtk (build, test, clippy) (failure) — "
            "re-running once before treating as broken (1/1, #2252)"
        ),
    )
    assert len(launches) == 1, launches

    live_ci_backend([_green_check(name="gtk (build, test, clippy)")])

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    entry = queued(2159)
    assert entry["state"] == "running"  # resumed straight into a fresh launch
    assert entry["attempts"] == 0  # #1891: still free — no attempt spent
    assert len(launches) == 2, launches

    status = cli_no_gates("status")
    assert "parked" not in status.output


def test_a_parked_entry_with_ci_still_genuinely_running_stays_parked(
    cli_no_gates, seed, launches, coord_db, live_ci_backend,
):
    """The #1891 property must survive #2182 unchanged: CI genuinely still
    running is not evidence against the park — the live re-check agrees
    with it, every tick, with no hot-loop relaunch."""
    _park_with_pr(cli_no_gates, seed, coord_db)
    live_ci_backend([_running_check()])

    for _ in range(3):
        result = cli_no_gates("tick")
        assert result.exit_code == 0, result.output
        assert queued(2159)["state"] == "parked"
        assert len(launches) == 1, launches  # no second launch, ever

    assert "1 parked" in cli_no_gates("status").output


def test_a_parked_entry_resumes_once_ci_reports_a_confirmed_failure(
    cli_no_gates, seed, launches, coord_db, live_ci_backend,
):
    """#2556, reproduced rather than injected.

    coord-portal#131 (live, 2026-08-22): a row parked on "CI running: e2e
    smoke (playwright)" never noticed the check it was watching completed as
    FAILURE — it stayed `parked`, with `last_reason` still reading "CI
    running: ..." over an hour after the run finished. The #2182 live
    re-check correctly asks GitHub again every tick, but collapsed "still
    running" and "confirmed failed" into the same "stay parked" branch,
    because both merely fail to read `PLAN_READY`. A completed run — even a
    red one — satisfies this entry's own park promise ("the queue resumes it
    automatically once they do [report]"); it must resume and let the normal
    `waiting`/launch path route the failure through `coord drive`'s existing
    checks_failed handling, exactly like any other red-CI entry.
    """
    _park_with_pr(cli_no_gates, seed, coord_db)
    assert "CI running" in (queued(2159)["last_reason"] or "")

    live_ci_backend([_failed_check()])

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    # The resume itself is visible in this tick's own reconcile line — the
    # entry then launches in the SAME tick (like the #2182 green-check case
    # above), which clears `last_reason` to "" on success, so the CI-failed
    # reading is only observable in the tick's rendered output, not the
    # post-launch row.
    assert "resumed" in result.output
    assert "CI failed" in result.output
    entry = queued(2159)
    assert entry["state"] != "parked", entry  # no longer wedged
    assert entry["attempts"] == 0  # #1891/#2273: still free — no attempt spent
    assert len(launches) == 2, launches  # resumed straight into a fresh launch

    assert "parked" not in cli_no_gates("status").output


def test_a_parked_entrys_reason_is_corrected_when_github_is_unreachable(
    cli_no_gates, seed, launches, coord_db, live_ci_backend,
):
    """#2347, reproduced rather than injected.

    A parked entry, still CONFIRMED blocked by this tick's own live
    re-check — but the live re-check itself could not reach GitHub (a
    transient `gh pr checks` HTTP 503, exactly the #1525 synthetic
    "could not read CI status" stand-in) — must have `last_reason`
    corrected to say so. Before #2347, #1891/#1892's "still shut ⇒ no
    reconcile, no write, nothing to report" rule left the ORIGINAL "CI
    running: ..." reason frozen on every such tick — indistinguishable from
    genuine CI-pending — which is exactly the observed live incident this
    issue is named for: a fully green, mergeable PR sat parked behind a run
    of transient GitHub API 503s with no operator-visible signal of the
    real cause.
    """
    _park_with_pr(cli_no_gates, seed, coord_db)
    assert "CI running" in (queued(2159)["last_reason"] or "")

    from coord.ci_github import _unreadable_check
    live_ci_backend([
        _unreadable_check(
            REPO, 2159, "HTTP 503: No server is currently available"
        )
    ])

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    entry = queued(2159)
    assert entry["state"] == "parked"  # still blocked — not resumed
    assert entry["attempts"] == 0  # no attempt spent
    assert "GitHub could not be reached" in (entry["last_reason"] or "")
    assert len(launches) == 1, launches  # no relaunch triggered

    listing = cli_no_gates("list").output
    assert "GitHub could not be reached" in listing

    # And once GitHub answers again with a real result, the park still
    # resolves normally — the transient misclassification did not wedge it.
    live_ci_backend([_green_check()])
    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert queued(2159)["state"] == "running"


def test_a_parked_entry_whose_pr_is_confirmed_conflicting_stops_waiting_on_ci(
    cli_no_gates, seed, launches, coord_db, live_ci_backend,
):
    """#2380 at the drive-queue tick: the SAME unreadable check list as the
    #2347 test above, but GitHub's `mergeable` field reads CONFLICTING.

    That combination is not a transient outage and never becomes readable
    on its own — GitHub cannot build a merge ref for a conflicting PR, so
    `gh pr checks` has nothing to read, forever. Parking on "retry the CI
    read" therefore wedges the entry until the 45-minute ceiling, every
    ceiling, with zero forward progress (the live incident: claude-
    coordinator#2375 / PR #2379 parked 6x). The live re-check must stop
    treating it as still-blocked-on-CI and let the entry move again, so the
    merge path can route it to the #241 conflict-fix dispatch.
    """
    _park_with_pr(cli_no_gates, seed, coord_db)
    assert queued(2159)["state"] == "parked"
    assert len(launches) == 1, launches

    from coord.ci_github import _unreadable_check
    live_ci_backend(
        [_unreadable_check(REPO, 2159, "HTTP 503: No server is currently available")],
        mergeable=False,
    )

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    entry = queued(2159)
    assert entry["state"] != "parked", entry  # no longer wedged on a dead read
    from coord.merge_queue import is_ci_unreadable_reason
    assert not is_ci_unreadable_reason(entry["last_reason"] or ""), entry
    assert "parked" not in cli_no_gates("status").output


def test_a_live_ready_wins_even_over_a_stale_cached_plan_reading(
    cli_no_gates, seed, launches, coord_db, live_ci_backend, board_merge_plan,
):
    """#2182's acceptance bar, stated directly: the live re-check is
    authoritative over the CACHED board reading, not merely over its
    absence. The board's own `merge_plan` section here still says pending
    (not yet refreshed since the park — the #2158 unrefreshable case this
    suite's `board_merge_plan` fixture stands in for), which pre-#2182
    would hold the park for the full ceiling regardless of what a live
    check would say. The live gate — the same one `coord merge --plan`
    reads on demand — wins anyway: the queue must never report `parked`
    once it agrees."""
    _park_with_pr(cli_no_gates, seed, coord_db)
    board_merge_plan(_plan_row(2159, reason="CI running: test (3.12)", running=1))
    live_ci_backend([_green_check()])

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert queued(2159)["state"] == "running"


# ── #2350: Merge-only fast path — a gate-cleared entry whose board already
# shows Test passed and Review approved attempts `coord merge --only`
# directly from the tick, instead of paying for a fresh `coord drive --tmux`
# relaunch. Reuses `_park_with_pr`/`live_ci_backend` from #2182 above for the
# live-gate-clear half; the new half is the board-recorded Test/Review
# evidence `_fetch_merge_only_ready` reads.


def _seed_merge_only_evidence(coord_db, issue: int, work_aid: str) -> None:
    """Board rows #2350's `_fetch_merge_only_ready` needs: `board_initialized`
    (so `_load_board()` returns a real `Board` instead of `None` — this
    suite's raw-SQL `seed()` never calls the real `save_board()` write path
    that would otherwise set it), a `type="work"` row carrying
    `test_state="passed"`, and a `type="review"` row carrying
    `review_verdict="approve"` chained to it via `review_of_assignment_id` —
    matching `coord.merge_queue.has_passed_test`/`has_approved_review`'s own
    read shape.
    """
    set_board_meta(coord_db, "board_initialized", "1")
    coord_db.execute(
        "INSERT INTO assignments "
        "(assignment_id, repo_name, issue_number, issue_title, machine_name, "
        " type, status, test_state, dispatched_at) "
        "VALUES (?, ?, ?, ?, 'dellserver', 'work', 'done', 'passed', ?)",
        (work_aid, REPO, issue, f"issue {issue}", 50.0),
    )
    coord_db.execute(
        "INSERT INTO assignments "
        "(assignment_id, repo_name, issue_number, issue_title, machine_name, "
        " type, status, review_of_assignment_id, review_verdict, dispatched_at) "
        "VALUES (?, ?, ?, ?, 'dellserver', 'review', 'done', ?, 'approve', ?)",
        (f"rev-{issue}", REPO, issue, f"issue {issue}", work_aid, 60.0),
    )
    coord_db.commit()


class _MergeOnlyRuns:
    """Captured argvs from BOTH subprocess shapes the tick can spawn —
    `coord drive --tmux` (`_launch_argv`) and `coord merge --only`
    (`_merge_only_argv`, #2350) — bucketed by which one each call was.

    `land_on_next_merge_call(coord_db, issue)` arms the DB side effect a
    REAL `coord merge --only` would have left behind on success (the
    merge_queue row flipping to `merged`) for the very next `merge` call
    the fake subprocess sees — `_merge_only_landed` reads exactly that row,
    never the subprocess's exit code alone (see its docstring for why).
    Leaving it un-armed is how the race/failure tests simulate an attempt
    that ran (exit 0) but did not land the merge.
    """

    def __init__(self) -> None:
        self.drive: list[list[str]] = []
        self.merge: list[list[str]] = []
        self._land: tuple | None = None

    def land_on_next_merge_call(self, coord_db, issue: int) -> None:
        self._land = (coord_db, issue)

    def _run(self, argv, **_kw):
        if "merge" in argv and "--only" in argv:
            self.merge.append(list(argv))
            if self._land is not None:
                db, issue = self._land
                self._land = None
                db.execute(
                    "UPDATE merge_queue SET state = 'merged' WHERE issue_number = ?",
                    (issue,),
                )
                db.commit()
        else:
            self.drive.append(list(argv))

        class _Result:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Result()


@pytest.fixture
def merge_only_runs(monkeypatch) -> _MergeOnlyRuns:
    runs = _MergeOnlyRuns()
    monkeypatch.setattr("coord.commands.drive_queue.subprocess.run", runs._run)
    return runs


def test_a_parked_entry_with_gate_test_review_all_clear_merges_directly_from_the_tick(
    cli_no_gates, seed, coord_db, live_ci_backend, merge_only_runs,
):
    """The happy path: Test passed, Review approved, and the live gate reads
    clear — the tick attempts `coord merge --only` directly, lands it, and
    the entry reaches `done` without ever relaunching a drive session.

    Uses `merge_only_runs`, not the `launches` fixture, for BOTH subprocess
    shapes: both patch the same `coord.commands.drive_queue.subprocess.run`
    seam, and only one patch can be live at a time.
    """
    _park_with_pr(cli_no_gates, seed, coord_db)
    _seed_merge_only_evidence(coord_db, 2159, "w2159")
    live_ci_backend([_green_check()])
    assert len(merge_only_runs.drive) == 1  # `_park_with_pr`'s own setup launch
    merge_only_runs.land_on_next_merge_call(coord_db, 2159)

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "merge --only" in result.output  # rendered plan line (#2350)

    entry = queued(2159)
    assert entry["state"] == "done"
    assert "#2350" in (entry["last_reason"] or "")

    # No relaunch this tick: still just `_park_with_pr`'s one drive launch —
    # this tick spent a merge call, not a launch.
    assert len(merge_only_runs.drive) == 1, merge_only_runs.drive
    assert len(merge_only_runs.merge) == 1, merge_only_runs.merge


def test_a_parked_merge_only_race_falls_back_to_an_ordinary_relaunch(
    cli_no_gates, seed, coord_db, live_ci_backend, merge_only_runs,
):
    """The failure/race case: the live gate read clear enough to attempt the
    fast path, but the merge itself did not land (the queue row's own state
    never flips to `merged` — a genuine race, or an attempt this single
    bounded try can't resolve). Falls back to EXACTLY the pre-#2350
    `resumed` shape: `waiting`, no attempt spent — never worse than before
    #2350 existed, and never a double-spent `coord drive --tmux` attempt."""
    _park_with_pr(cli_no_gates, seed, coord_db)
    _seed_merge_only_evidence(coord_db, 2159, "w2159")
    live_ci_backend([_green_check()])
    # Deliberately never arm `land_on_next_merge_call` — the merge_queue row
    # stays `pending`, exactly the "attempt did not land it" reading
    # `_merge_only_landed` reports back to the tick.

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output

    entry = queued(2159)
    assert entry["state"] == "waiting"
    assert entry["attempts"] == 0  # no double-spend of attempts (#2350)
    assert "#2350" in (entry["last_reason"] or "")

    # Never a `coord drive --tmux` relaunch spent on the race itself — only
    # the bounded `coord merge --only` attempt ran this tick.
    assert len(merge_only_runs.drive) == 1, merge_only_runs.drive
    assert len(merge_only_runs.merge) == 1, merge_only_runs.merge


# ── #2535: auto-fire a CI re-run for a merge-queue entry blocked SOLELY on
# stale-but-green checks with an already-approved review — no drive-queue row
# needed at all, since this scans the merge queue directly. Fixtures below are
# deliberately self-contained (not `live_ci_backend`, which fixes the base
# timestamp to always read FRESH — the opposite of what a staleness scenario
# needs, and whose fake CI stand-in has no `rerun_for_pr` to assert calls on).


def _seed_pending_merge_row(
    coord_db, issue: int, *, pr_number: int, ci_stale_reruns: int = 0,
    assignment_type: str = "work",
) -> None:
    """A bare `merge_queue` row — no drive-queue counterpart — PENDING, with
    a PR number (required for `ci_revalidation_candidates` to consider it at
    all) and an optional pre-spent `ci_stale_reruns` budget."""
    coord_db.execute(
        "INSERT INTO merge_queue "
        "(assignment_id, repo_name, repo_github, branch, target_branch, "
        " issue_number, issue_title, state, pr_number, enqueued_at, "
        " ci_stale_reruns, assignment_type) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
        (
            f"w{issue}", REPO, "john/claude-coordinator", f"work-{issue}", "main",
            issue, f"issue {issue}", pr_number, time.time(), ci_stale_reruns,
            assignment_type,
        ),
    )
    coord_db.commit()


class _FakeStaleCi:
    """Stands in for the live backend, like `live_ci_backend`'s `_FakeLiveCi`
    — but with a `rerun_for_pr` that records its calls (#2182's fake has
    none, since nothing before #2535 ever needed the tick to trigger one)."""

    is_available = True

    def __init__(self, rerun_calls: list) -> None:
        self._rerun_calls = rerun_calls

    def list_checks_for_pr(self, repo: str, number: int) -> list:
        from coord.ci_store import CheckRun

        return [CheckRun(
            name="build", status="completed", conclusion="success",
            url="", run_id="1", started_at=100.0, completed_at=160.0,
        )]

    def expects_checks(self, repo: str, number: int) -> bool:
        return True

    def rerun_for_pr(self, repo: str, number: int) -> bool:
        self._rerun_calls.append((repo, number))
        return True


@pytest.fixture
def stale_ci_backend(monkeypatch):
    """Fakes the #1851 staleness shape directly: a green check that
    `started_at` well BEFORE the base's own commit timestamp — the base
    moved out from under an already-green PR. Returns the list of
    `(repo, pr_number)` pairs `rerun_for_pr` was called with.
    """
    import coord.ci_store as ci_store_module
    import coord.github_ops as github_ops
    from coord.github_ops import GhBranchUpdateConflictError

    rerun_calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        ci_store_module, "build_ci_store", lambda t, **_kw: _FakeStaleCi(rerun_calls)
    )
    # The check above started at 100.0; the base's own commit landed at
    # 1000.0 — well AFTER, so `_ci_checks_are_stale` reads True.
    monkeypatch.setattr(
        github_ops, "get_branch_commit_timestamp", lambda repo, branch: 1000.0
    )
    monkeypatch.setattr(github_ops, "get_pr_commit_messages", lambda repo, n: [])
    monkeypatch.setattr(github_ops, "check_pr_mergeable", lambda repo, n: None)

    # Default: GitHub reports a conflict, so a test that reaches the
    # mechanical branch update falls through to the stale-rebase worker.
    def _confirmed_conflict(*_args, **_kwargs):
        raise GhBranchUpdateConflictError("PullRequest::RebaseConflictError")

    monkeypatch.setattr(github_ops, "update_pr_branch", _confirmed_conflict)
    return rerun_calls


def test_auto_revalidate_surfaces_but_never_reruns_an_entry_blocked_on_stale_checks(
    cli_no_gates, coord_db, stale_ci_backend,
):
    """The #2530/#2534 shape, unattended: a PENDING entry with a PR, review
    already satisfied (`cli_no_gates` disables the review requirement —
    the same minimal "sole blocker is CI" shape
    `TestCiRevalidationCandidates` uses in tests/test_merge_queue.py), and
    CI checks that are green but predate the current base.

    #3266: the tick used to fire a `gh run rerun` for this shape — a
    same-base replay that can never clear a staleness reading (see
    `MAX_CI_STALE_RERUNS`'s comment in `coord/merge_queue.py`). It now only
    records the block for an operator to see; no rerun, no queue mutation.
    """
    _seed_pending_merge_row(coord_db, 2534, pr_number=42)

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output

    assert stale_ci_backend == []  # #3266: never reruns for staleness
    row = coord_db.execute(
        "SELECT ci_stale_reruns, error FROM merge_queue WHERE issue_number = ?",
        (2534,),
    ).fetchone()
    assert row["ci_stale_reruns"] == 0  # never touched by this call site any more
    assert row["error"] is None  # never mutated — reporting only, see docstring

    from coord.audit import query_audit_log

    entries = query_audit_log(event_type="merge_checks_stale_parked")["entries"]
    assert len(entries) == 1
    assert entries[0]["issue"] == 2534
    assert entries[0]["repo"] == REPO

    # #3396 review: the escalation's `proposed_command` must be a command
    # `coord escalate run` can actually execute — `--only` is a single-value
    # Click option that takes the durable `repo#issue` key (#1477), not two
    # space-separated positional-looking tokens (Click would reject the
    # latter with "Got unexpected extra argument").
    escalation = state._get_drive_escalation_local(REPO, 2534)
    assert escalation is not None
    assert escalation["proposed_command"] == f"coord merge --only {REPO}#2534"


def test_auto_revalidate_keeps_surfacing_an_already_exhausted_entry(
    cli_no_gates, coord_db, stale_ci_backend,
):
    """A row that carries a nonzero `ci_stale_reruns` from before #3266
    (or from a live `process()` attempt on an old build) must still get
    reported every tick — this call site no longer reads that counter at
    all, so a pre-existing nonzero value neither blocks nor changes its
    (always rerun-free) behaviour."""
    from coord.merge_queue import MAX_CI_STALE_RERUNS

    _seed_pending_merge_row(
        coord_db, 2534, pr_number=42, ci_stale_reruns=MAX_CI_STALE_RERUNS
    )

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output

    assert stale_ci_backend == []  # no rerun triggered
    row = coord_db.execute(
        "SELECT ci_stale_reruns FROM merge_queue WHERE issue_number = ?",
        (2534,),
    ).fetchone()
    assert row["ci_stale_reruns"] == MAX_CI_STALE_RERUNS  # unchanged, unread

    from coord.audit import query_audit_log

    entries = query_audit_log(event_type="merge_checks_stale_parked")["entries"]
    assert len(entries) == 1
    assert entries[0]["issue"] == 2534

    # #3396 review: same `proposed_command` check as the sibling test above —
    # this path (dispatch declined) writes the escalation too.
    escalation = state._get_drive_escalation_local(REPO, 2534)
    assert escalation is not None
    assert escalation["proposed_command"] == f"coord merge --only {REPO}#2534"


# ── #3396: auto-revalidate now DISPATCHES the stale-rebase worker, rather
# than only ever reporting the block — see `_run_auto_revalidate_checks_
# stale`'s docstring. `coord.conflict_fix.dispatch_conflict_fix` itself is
# stubbed (never a real `/assign` POST) — the SAME seam
# `tests/test_stalled_pipeline.py`'s equivalent `coord.notify` arm tests use,
# since this tick's local import binds it fresh on every call.


def test_auto_revalidate_dispatches_a_stale_rebase_worker_with_no_live_drive(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """#3396 acceptance: a gate-READY `checks_stale` row with NO drive-queue
    counterpart at all (this row is a bare `merge_queue` entry, exactly like
    quadraui#1001 after its owning drive exhausted its attempts and exited)
    still gets the SAME stale-rebase worker a live drive or `coord notify`'s
    stalled-pipeline sweep would dispatch — no operator action."""
    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")

    fix_assignment = Assignment(
        machine_name="dellserver", repo_name=REPO, issue_number=2534,
        issue_title="[stale-rebase-fix] issue 2534", assignment_id="cf-3396",
        status="pending", type="conflict-fix",
    )
    stub = MagicMock(return_value=fix_assignment)
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", stub)

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "dispatched a stale-rebase conflict-fix" in result.output
    assert "cf-3396" in result.output

    stub.assert_called_once()
    _, call_kwargs = stub.call_args
    assert call_kwargs["stale_rebase"] is True

    from coord.audit import query_audit_log

    entries = query_audit_log(
        event_type="merge_checks_stale_auto_rebase_dispatched"
    )["entries"]
    assert len(entries) == 1
    assert entries[0]["issue"] == 2534

    # Never escalated — a fresh dispatch is progress, not a stuck block.
    assert state._get_drive_escalation_local(REPO, 2534) is None


def test_auto_revalidate_dismisses_a_prior_decline_escalation_once_dispatch_succeeds(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """#3396 review: an EARLIER tick may have already written a
    `checks_stale` escalation for this entry (dispatch declined that time —
    no machine, no repo_path). Once a LATER tick finds dispatch available
    and actually fires the stale-rebase worker, that stale "needs a human"
    record must not keep sitting in `coord escalate list`/the TUI — the
    entry now has a worker actively running against it, not a stuck block
    only a human can move."""
    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    state._record_drive_escalation_local(
        REPO, 2534, stage="checks_stale",
        reason="dispatch declined: no machine available",
        gate_readings="gate: READY",
        proposed_command=f"coord merge --only {REPO}#2534",
    )
    assert state._get_drive_escalation_local(REPO, 2534) is not None

    fix_assignment = Assignment(
        machine_name="dellserver", repo_name=REPO, issue_number=2534,
        issue_title="[stale-rebase-fix] issue 2534", assignment_id="cf-3396b",
        status="pending", type="conflict-fix",
    )
    stub = MagicMock(return_value=fix_assignment)
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", stub)

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "dispatched a stale-rebase conflict-fix" in result.output

    assert state._get_drive_escalation_local(REPO, 2534) is None


# ── #4511: the mechanical branch-update attempt tried BEFORE either of the
# two tests above's worker fallback ─────────────────────────────────────────


def test_auto_revalidate_mechanical_update_lands_without_a_worker(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """#4511 acceptance: a content-identical mechanical update clears the
    row with no `claude -p` leg at all — `dispatch_conflict_fix` is never
    even called."""
    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    shas = {"branch": "old-sha"}
    monkeypatch.setattr(
        github_ops, "get_branch_sha", lambda repo, branch, **_kw: shas["branch"]
    )
    monkeypatch.setattr(
        github_ops, "get_branch_patch_id", lambda repo, base, branch: "same-patch"
    )

    def _apply_update(*_args, **_kwargs):
        shas["branch"] = "new-sha"

    monkeypatch.setattr(github_ops, "update_pr_branch", _apply_update)

    dispatch_stub = MagicMock()
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", dispatch_stub)

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "GitHub updated the branch mechanically" in result.output
    dispatch_stub.assert_not_called()

    from coord.audit import query_audit_log

    entries = query_audit_log(event_type="merge_checks_stale_mechanical_update")["entries"]
    assert len(entries) == 1
    assert entries[0]["details"]["outcome"] == "updated"
    assert query_audit_log(event_type="merge_checks_stale_auto_rebase_dispatched")[
        "entries"
    ] == []


def test_auto_revalidate_mechanical_race_is_left_for_the_next_tick(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """A concurrent push racing the mechanical update's `expected_head_sha`
    overwrites nothing and dispatches no worker — this tick just leaves it
    for the next one."""
    import coord.github_ops as github_ops
    from coord.github_ops import GhBranchUpdateRaceError

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "old-sha")

    def _raise_race(*_args, **_kwargs):
        raise GhBranchUpdateRaceError("head sha didn't match the current head ref.")

    monkeypatch.setattr(github_ops, "update_pr_branch", _raise_race)

    dispatch_stub = MagicMock()
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", dispatch_stub)

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "mechanical branch update race" in result.output
    dispatch_stub.assert_not_called()
    assert state._get_drive_escalation_local(REPO, 2534) is None


def test_auto_revalidate_mechanical_conflict_falls_back_to_the_worker(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """A genuine conflict GitHub cannot apply mechanically still falls back
    to the stale-rebase worker, exactly like before #4511."""
    import coord.github_ops as github_ops
    from coord.github_ops import GhBranchUpdateConflictError

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "old-sha")

    def _raise_conflict(*_args, **_kwargs):
        raise GhBranchUpdateConflictError("PullRequest::RebaseConflictError")

    monkeypatch.setattr(github_ops, "update_pr_branch", _raise_conflict)

    fix_assignment = Assignment(
        machine_name="dellserver", repo_name=REPO, issue_number=2534,
        issue_title="[stale-rebase-fix] issue 2534", assignment_id="cf-4511",
        status="pending", type="conflict-fix",
    )
    stub = MagicMock(return_value=fix_assignment)
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", stub)

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "dispatched a stale-rebase conflict-fix" in result.output
    stub.assert_called_once()


def test_auto_revalidate_mechanical_attempts_count_toward_the_retry_cap(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """#4511 acceptance: mechanical updates count toward the SAME cap a
    worker's own failed attempts do — enough losing mechanical races must
    escalate exactly like enough losing worker attempts already do, even
    though a mechanical attempt creates no board assignment to count."""
    from coord.conflict_fix import MAX_STALE_REBASE_RACE_ATTEMPTS
    from coord.github_ops import GhBranchUpdateRaceError
    from coord.merge_queue import mechanical_rebase_attempts

    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "old-sha")

    def _raise_race(*_args, **_kwargs):
        raise GhBranchUpdateRaceError("head sha didn't match the current head ref.")

    monkeypatch.setattr(github_ops, "update_pr_branch", _raise_race)
    dispatch_stub = MagicMock()
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", dispatch_stub)
    # Back-to-back ticks would otherwise sit inside the settle window.
    monkeypatch.setattr("coord.notify.STALE_REBASE_DEBOUNCE_SECONDS", 0.0)

    for _ in range(MAX_STALE_REBASE_RACE_ATTEMPTS):
        result = cli_no_gates("tick")
        assert result.exit_code == 0, result.output

    assert mechanical_rebase_attempts("w2534") == MAX_STALE_REBASE_RACE_ATTEMPTS
    dispatch_stub.assert_not_called()

    # The cap-th tick's own escalation already fired inside the loop above
    # (every race is left for "the next tick" until the cap trips); one
    # more tick must now escalate immediately, WITHOUT even attempting the
    # mechanical update again.
    update_calls: list = []
    monkeypatch.setattr(
        github_ops, "update_pr_branch",
        lambda *a, **kw: update_calls.append((a, kw)),
    )
    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "needs a human" in result.output
    assert update_calls == []
    dispatch_stub.assert_not_called()


def test_auto_revalidate_mechanical_attempt_is_debounced_across_ticks(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """A second tick inside the #3536 settle window does not try the
    mechanical update again."""
    from coord.github_ops import GhBranchUpdateRaceError

    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "old-sha")
    update_calls: list = []

    def _raise_race(*args, **kwargs):
        update_calls.append((args, kwargs))
        raise GhBranchUpdateRaceError("head sha didn't match the current head ref.")

    monkeypatch.setattr(github_ops, "update_pr_branch", _raise_race)
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", MagicMock())

    assert cli_no_gates("tick").exit_code == 0
    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "settle window" in result.output
    assert len(update_calls) == 1


def test_auto_revalidate_escalates_once_a_prior_stale_rebase_attempt_failed(
    cli_no_gates, coord_db, stale_ci_backend,
):
    """#3396 item 2: once a conflict-fix already failed against this exact
    block (the retry cap `has_prior_conflict_fix` enforces), re-diagnosing it
    every ~3 minutes forever — the issue's own reported symptom — must stop.
    It escalates into the durable `drive_escalations` table instead, the
    same one `coord escalate list`/`coord escalate run` already serve."""
    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    coord_db.execute(
        "INSERT INTO assignments "
        "(assignment_id, repo_name, issue_number, issue_title, machine_name, "
        " type, status, review_of_assignment_id, dispatched_at) "
        "VALUES (?, ?, ?, ?, 'dellserver', 'conflict-fix', 'failed', ?, ?)",
        ("cf-prior", REPO, 2534, "issue 2534", "w2534", 200.0),
    )
    coord_db.commit()

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "needs a human" in result.output

    escalation = state._get_drive_escalation_local(REPO, 2534)
    assert escalation is not None
    assert escalation["stage"] == "checks_stale"
    assert escalation["proposed_command"] == f"coord merge --only {REPO}#2534"

    from coord.audit import query_audit_log

    entries = query_audit_log(event_type="merge_checks_stale_human_required")["entries"]
    assert len(entries) == 1
    assert entries[0]["issue"] == 2534


def test_auto_revalidate_dismisses_a_stale_escalation_once_the_block_clears(
    cli_no_gates, coord_db, stale_ci_backend,
):
    """The other half of #3396 item 2: an escalation must not outlive the
    condition it describes, or `coord escalate list` rots into exactly the
    kind of noise the issue's own `alert: (none)` complaint was about in the
    other direction. Nothing in the merge queue names issue 9999 any more
    (resolved since the escalation was written) — the tick's cleanup pass
    must drop it even though this run finds zero `checks_stale` candidates."""
    state._record_drive_escalation_local(
        REPO, 9999, stage="checks_stale", reason="stale",
        gate_readings="", proposed_command="coord merge --only x 9999",
    )
    assert state._get_drive_escalation_local(REPO, 9999) is not None

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output

    assert state._get_drive_escalation_local(REPO, 9999) is None


def test_auto_revalidate_skips_an_entry_whose_pr_already_merged(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """#4520: the `candidates` list this tick computed at the top of the
    function is a snapshot — it can predate a sibling `coord merge`/a human
    landing this exact PR by the time the per-entry loop gets to it
    (quadraui#4084/PR #4088 merged two minutes before a tick still logged
    it `checks_stale` and dispatched a stale-rebase conflict-fix against
    it, #4511). A live re-check right before acting on the entry must skip
    it entirely: no `checks_stale` line, no dispatch, no escalation."""
    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    # `tests/conftest.py`'s autouse `_non_terminal_work` stubs
    # `work_is_terminal` to always read `False` (#522: so no unrelated test
    # accidentally shells out to `gh`) — re-patch it directly to simulate
    # the merged-PR shape, the same opt-in its own docstring documents.
    monkeypatch.setattr("coord.github_ops.work_is_terminal", lambda *a, **k: True)

    stub = MagicMock()
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", stub)

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output
    assert "checks_stale" not in result.output
    stub.assert_not_called()
    assert state._get_drive_escalation_local(REPO, 2534) is None

    from coord.audit import query_audit_log

    # Not just "no new escalation" — no attempt was even recorded for it.
    assert query_audit_log(event_type="merge_checks_stale_parked")["entries"] == []
    assert (
        query_audit_log(event_type="merge_checks_stale_auto_rebase_dispatched")[
            "entries"
        ]
        == []
    )


def test_auto_revalidate_live_merge_check_does_not_trust_a_sealed_path_tracking_issue(
    cli_no_gates, coord_db, stale_ci_backend, monkeypatch,
):
    """Review finding on #4520: the live re-check above must pass
    `trust_issue_closed=trust_issue_closed_for(entry.assignment_type)` to
    `work_is_terminal`, not the default `True`. For a sealed-path author
    entry (`test-author`/`mock-author`), `issue_number` is the milestone's
    *tracking* issue, which is closed for most of the milestone's life
    regardless of whether this entry's own branch ever landed (#2639) — the
    default would read it as terminal and silently skip remediation on every
    tick."""
    _seed_pending_merge_row(
        coord_db, 2534, pr_number=42, assignment_type="test-author",
    )
    set_board_meta(coord_db, "board_initialized", "1")

    calls: list[tuple[tuple, bool]] = []

    def _fake_work_is_terminal(*args, trust_issue_closed=True, **_k):
        calls.append((args, trust_issue_closed))
        return False

    monkeypatch.setattr(
        "coord.github_ops.work_is_terminal", _fake_work_is_terminal,
    )

    result = cli_no_gates("tick")
    assert result.exit_code == 0, result.output

    # Other `work_is_terminal` call sites in the same tick (e.g. the
    # `--after` pre-req probe) legitimately keep the default `True` — this
    # asserts only on the live re-check this issue added, keyed on the
    # 2534 issue number this test's own row carries.
    our_calls = [
        tic for args, tic in calls
        if args[:2] == ("john/claude-coordinator", 2534)
    ]
    assert our_calls == [False], calls


# ── #3859: checks_stale sibling-merge race — reservation instead of
# escalating straight to `merge_checks_stale_human_required` ───────────────
#
# quadraui#1961's timeline: a `[stale-rebase-fix]` conflict-fix FAILED once
# against a base that has since moved again (a sibling PR merged). Before
# #3859, `has_prior_conflict_fix` read that failure as "the retry cap is
# spent" forever, regardless of whether the base had moved since — so this
# tick escalated to a human even though a fresh rebase against the NEW base
# would have succeeded (and, in the real incident, later did — just too
# late, after the drive itself had already burned its own attempt budget).

_STALE_RACE_CONFIG_YAML = f"""\
repos:
  - name: {REPO}
    github: john/claude-coordinator
    default_branch: main
    board_doctor:
      stale_race: true
  - name: {OTHER_REPO}
    github: john/quadraui
    default_branch: main
machines:
  - name: dellserver
    host: dellserver
    repos: [{REPO}, {OTHER_REPO}]
reviews:
  enabled: false
pipeline:
  default_gates: []
board_doctor:
  stale_race: true
"""


@pytest.fixture
def cli_stale_race(tmp_path: Path):
    """Same shape as `cli_no_gates`, with #3859's checks-stale-race
    disposition opted into fleet-wide AND for `REPO`."""
    path = tmp_path / "coordinator-stale-race.yml"
    path.write_text(_STALE_RACE_CONFIG_YAML)

    def run(*args: str):
        return CliRunner().invoke(main, ["drive-queue", *args, "--config", str(path)])

    return run


_STALE_RACE_OPTED_OUT_CONFIG_YAML = _STALE_RACE_CONFIG_YAML.replace(
    "    board_doctor:\n      stale_race: true\n",
    "    board_doctor:\n      stale_race: false\n",
)


@pytest.fixture
def cli_stale_race_opted_out(tmp_path: Path):
    """Same fleet-wide switch as `cli_stale_race`, but `REPO` itself has
    explicitly opted OUT (#4023: the per-repo switch now defaults `True`,
    so a repo must set `stale_race: false` to get this pre-#3859 behaviour
    for the reservation half of the feature — the base-SHA-aware retry cap
    and the absolute cap both still apply regardless of this opt-out; only
    the merge-gate reservation does not)."""
    path = tmp_path / "coordinator-stale-race-opted-out.yml"
    path.write_text(_STALE_RACE_OPTED_OUT_CONFIG_YAML)

    def run(*args: str):
        return CliRunner().invoke(main, ["drive-queue", *args, "--config", str(path)])

    return run


def _seed_failed_stale_rebase_attempt(
    coord_db, issue: int, *, dispatched_base_sha: str, dispatched_at: float = 200.0,
    attempt: int = 0,
) -> None:
    """A FAILED `[stale-rebase-fix]` conflict-fix for *issue*'s merge-queue
    row, with its own dispatch-time target base stamped into its briefing —
    the one durable record `_dispatched_base_sha` (`coord/conflict_fix.py`)
    reads to tell "the base is still the one this attempt targeted" apart
    from "a sibling merge has since moved it again". *attempt* lets a test
    seed more than one prior attempt for the same issue with distinct
    ``assignment_id``s."""
    coord_db.execute(
        "INSERT INTO assignments "
        "(assignment_id, repo_name, issue_number, issue_title, machine_name, "
        " type, status, review_of_assignment_id, dispatched_at, briefing) "
        "VALUES (?, ?, ?, ?, 'dellserver', 'conflict-fix', 'failed', ?, ?, ?)",
        (
            f"cf-{issue}-{attempt}", REPO, issue, f"[stale-rebase-fix] issue {issue}",
            f"w{issue}", dispatched_at,
            f"# Stale-CI rebase\nReason: CI stale\n"
            f"Target base SHA: {dispatched_base_sha}\n",
        ),
    )
    coord_db.commit()


def test_stale_race_dispatches_a_fresh_rebase_instead_of_escalating_when_base_moved(
    cli_stale_race, coord_db, stale_ci_backend, monkeypatch,
):
    """#3859 acceptance: an approved/Test-passed row whose prior
    `[stale-rebase-fix]` attempt failed against an OLD base, with the base
    having moved again since (a sibling merge landed) must reserve the
    repo's merge gate and dispatch a FRESH stale-rebase — never
    `merge_checks_stale_human_required` — because the failure is stale
    evidence about a block that no longer exists."""
    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    _seed_failed_stale_rebase_attempt(coord_db, 2534, dispatched_base_sha="old-sha-1")
    set_board_meta(coord_db, "board_initialized", "1")
    # The base has moved AGAIN since the failed attempt (a sibling merge) —
    # the live read now returns a DIFFERENT SHA than the failed attempt's.
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "new-sha-2")

    fix_assignment = Assignment(
        machine_name="dellserver", repo_name=REPO, issue_number=2534,
        issue_title="[stale-rebase-fix] issue 2534", assignment_id="cf-fresh",
        status="pending", type="conflict-fix",
    )
    stub = MagicMock(return_value=fix_assignment)
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", stub)

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output
    assert "dispatched a stale-rebase conflict-fix" in result.output
    assert "needs a human" not in result.output

    from coord.audit import query_audit_log

    assert query_audit_log(event_type="merge_checks_stale_human_required")["entries"] == []
    assert state._get_drive_escalation_local(REPO, 2534) is None

    reservation = state.get_merge_reservation(REPO)
    assert reservation is not None
    assert reservation["holder"] == f"{REPO}#2534"


def test_stale_race_mechanical_update_waits_behind_a_sibling_reservation(
    cli_stale_race, coord_db, stale_ci_backend, monkeypatch,
):
    """#3859 stays in front of the mechanical update: while a sibling holds
    the repo's merge-gate reservation, this row is not rebased (the sibling
    would merge, move the base, and stale the fresh CI)."""
    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "old-sha")
    update_calls: list = []
    monkeypatch.setattr(
        github_ops, "update_pr_branch", lambda *a, **kw: update_calls.append((a, kw)),
    )
    dispatch_stub = MagicMock()
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", dispatch_stub)
    # A live sibling candidate: the release pass only frees reservations
    # whose holder is no longer a candidate.
    _seed_pending_merge_row(coord_db, 2600, pr_number=43)
    state.reserve_merge_slot(REPO, f"{REPO}#2600", ttl_seconds=3600)
    monkeypatch.setattr("coord.merge_queue.MECHANICAL_REBASE_READBACK_DELAYS", (0.0,))

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output

    assert f"{REPO} #2534" in result.output
    assert "deferring" in result.output
    calls_for_2534 = [c for c in update_calls if 42 in c[0]]
    assert calls_for_2534 == []
    assert state.get_merge_reservation(REPO)["holder"] == f"{REPO}#2600"


def test_stale_race_mechanical_update_keeps_the_reservation_until_merge(
    cli_stale_race, coord_db, stale_ci_backend, monkeypatch,
):
    """After a mechanical update this row keeps holding the reservation
    while CI runs on the new head, as a dispatched worker would."""
    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    shas = {"branch": "old-sha"}
    monkeypatch.setattr(
        github_ops, "get_branch_sha", lambda repo, branch, **_kw: shas["branch"]
    )
    monkeypatch.setattr(
        github_ops, "get_branch_patch_id", lambda repo, base, branch: "same-patch"
    )

    def _apply_update(*_args, **_kwargs):
        shas["branch"] = "new-sha"

    monkeypatch.setattr(github_ops, "update_pr_branch", _apply_update)
    dispatch_stub = MagicMock()
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", dispatch_stub)

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output
    assert "GitHub updated the branch mechanically" in result.output
    dispatch_stub.assert_not_called()
    reservation = state.get_merge_reservation(REPO)
    assert reservation is not None
    assert reservation["holder"] == f"{REPO}#2534"


def test_stale_race_still_escalates_when_the_base_has_not_moved(
    cli_stale_race, coord_db, stale_ci_backend, monkeypatch,
):
    """The human_required escalation still fires for a GENUINE block — the
    base is the SAME one the failed attempt already targeted, so a fresh
    rebase cannot do anything a CI re-run couldn't. The text must not claim
    "(same base)" it cannot independently confirm true or false beyond this
    check — #3859 just drops that clause instead of asserting it."""
    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    _seed_failed_stale_rebase_attempt(coord_db, 2534, dispatched_base_sha="same-sha")
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "same-sha")

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output
    assert "needs a human" in result.output
    assert "same base" not in result.output

    from coord.audit import query_audit_log

    entries = query_audit_log(event_type="merge_checks_stale_human_required")["entries"]
    assert len(entries) == 1
    assert entries[0]["issue"] == 2534
    assert state.get_merge_reservation(REPO) is None


def test_stale_race_hits_the_absolute_retry_cap_and_escalates(
    cli_stale_race, coord_db, stale_ci_backend, monkeypatch,
):
    """#3859 review (blocking #1): the base-move skip has no ceiling of its
    own — each of these MAX_STALE_REBASE_RACE_ATTEMPTS prior attempts was
    dispatched against a base that has since moved AGAIN (so, on its own,
    `has_prior_conflict_fix` would wave every one of them through as stale
    evidence rather than a genuine block). Once the row has accumulated
    that many stale-rebase rows it must escalate with a "lost N races"
    reason instead of dispatching a 6th paid leg, and must release any
    merge-gate reservation it held — a human is now responsible for it, not
    a sibling waiting out the TTL behind it."""
    from coord.conflict_fix import MAX_STALE_REBASE_RACE_ATTEMPTS

    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    for i in range(MAX_STALE_REBASE_RACE_ATTEMPTS):
        _seed_failed_stale_rebase_attempt(
            coord_db, 2534, dispatched_base_sha=f"old-sha-{i}", attempt=i,
        )
    set_board_meta(coord_db, "board_initialized", "1")
    # The live base differs from every prior attempt's own dispatched base —
    # each one, in isolation, reads as stale evidence (base moved again),
    # not a genuine block.
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "newest-sha")
    state.reserve_merge_slot(REPO, f"{REPO}#2534", ttl_seconds=3600)

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output
    assert "lost" in result.output
    assert f"{MAX_STALE_REBASE_RACE_ATTEMPTS} stale-rebase races" in result.output
    assert "needs a human" in result.output

    from coord.audit import query_audit_log

    entries = query_audit_log(event_type="merge_checks_stale_human_required")["entries"]
    assert len(entries) == 1
    assert entries[0]["issue"] == 2534
    assert entries[0]["details"]["stale_rebase_attempts"] == MAX_STALE_REBASE_RACE_ATTEMPTS
    # The reservation this row held is released, not left dangling for a
    # sibling to wait out the full TTL behind a row that just paged a human.
    assert state.get_merge_reservation(REPO) is None


def test_stale_race_releases_its_reservation_on_a_dispatch_decline(
    cli_stale_race, coord_db, stale_ci_backend, monkeypatch,
):
    """#3859 review (blocking #2): the decline path leaks a reservation
    exactly like the escalation path did before this fix — assert it is
    released here too."""
    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "sha-x")
    monkeypatch.setattr(
        "coord.conflict_fix.dispatch_conflict_fix", MagicMock(return_value=None)
    )
    state.reserve_merge_slot(REPO, f"{REPO}#2534", ttl_seconds=3600)

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output
    assert "dispatch declined" in result.output

    assert state.get_merge_reservation(REPO) is None


def test_stale_race_defers_when_reserve_merge_slot_loses_the_claim_race(
    cli_stale_race, coord_db, stale_ci_backend, monkeypatch,
):
    """#3859 review (blocking #3): `reserve_merge_slot` returning `False` —
    a concurrent tick/sweep claimed the slot between this tick's read and
    its own write — must be honored, not treated as success just because
    no exception was raised (epic #2096: derive "proceeding is safe" from
    the observed result of the claim)."""
    import coord.github_ops as github_ops
    import coord.state as state_mod

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "sha-x")
    monkeypatch.setattr(state_mod, "reserve_merge_slot", lambda *a, **kw: False)
    stub = MagicMock(return_value=None)
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", stub)

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output
    assert "lost the race to claim" in result.output
    stub.assert_not_called()


def test_stale_race_reservation_cleanup_releases_when_holder_is_no_longer_live(
    cli_stale_race, coord_db, stale_ci_backend,
):
    """Mirrors `test_auto_revalidate_dismisses_a_stale_escalation_once_the_
    block_clears` for the reservation (#3859 review's test-gap note): a
    reservation whose holder stopped being a `checks_stale` candidate
    (merged, or the base stopped moving) must be released even though this
    tick finds zero live candidates — not left dangling for the full TTL."""
    set_board_meta(coord_db, "board_initialized", "1")
    state.reserve_merge_slot(REPO, f"{REPO}#2534", ttl_seconds=3600)
    assert state.get_merge_reservation(REPO) is not None

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output

    assert state.get_merge_reservation(REPO) is None


def test_stale_race_opted_out_repo_still_dispatches_but_never_reserves(
    cli_stale_race_opted_out, coord_db, stale_ci_backend, monkeypatch,
):
    """The reservation is opt-OUT per repo (#4023); the base-SHA-aware
    retry cap is not gated at all. A repo that has explicitly opted out of
    `board_doctor.stale_race` still gets the #3859 base-move-aware dispatch
    (unchanged either way) but never acquires a merge-gate reservation for
    it."""
    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    _seed_failed_stale_rebase_attempt(coord_db, 2534, dispatched_base_sha="old-sha-1")
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "new-sha-2")

    fix_assignment = Assignment(
        machine_name="dellserver", repo_name=REPO, issue_number=2534,
        issue_title="[stale-rebase-fix] issue 2534", assignment_id="cf-fresh",
        status="pending", type="conflict-fix",
    )
    stub = MagicMock(return_value=fix_assignment)
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", stub)

    result = cli_stale_race_opted_out("tick")
    assert result.exit_code == 0, result.output
    assert "dispatched a stale-rebase conflict-fix" in result.output

    assert state.get_merge_reservation(REPO) is None


def test_stale_race_second_sibling_row_defers_its_stale_rebase_dispatch(
    cli_stale_race, coord_db, stale_ci_backend, monkeypatch,
):
    """With a reservation held, a second `checks_stale` row in the SAME
    repo is held out of THIS tick's stale-rebase dispatcher — deferred, not
    dispatched and not escalated, with a reason naming the reserving row —
    instead of racing it for a sibling-merge-invalidated CI re-run.

    This is NOT the merge gate itself: neither row here is merge-ready (both
    are still `checks_stale`), and nothing in `coord.merge_queue.process()`
    consults this reservation — see that module for the actual merge gate.
    What this covers is narrower: the ordering between two rebase dispatches
    in one tick."""
    import coord.github_ops as github_ops

    _seed_pending_merge_row(coord_db, 2534, pr_number=42)
    _seed_pending_merge_row(coord_db, 2535, pr_number=43)
    set_board_meta(coord_db, "board_initialized", "1")
    monkeypatch.setattr(github_ops, "get_branch_sha", lambda repo, branch, **_kw: "sha-x")

    fix_assignment = Assignment(
        machine_name="dellserver", repo_name=REPO, issue_number=2534,
        issue_title="[stale-rebase-fix] issue 2534", assignment_id="cf-first",
        status="pending", type="conflict-fix",
    )
    stub = MagicMock(return_value=fix_assignment)
    monkeypatch.setattr("coord.conflict_fix.dispatch_conflict_fix", stub)

    result = cli_stale_race("tick")
    assert result.exit_code == 0, result.output
    assert "dispatched a stale-rebase conflict-fix" in result.output
    assert f"deferring to {REPO}'s merge-gate reservation held by {REPO}#2534" in result.output

    # Only ONE dispatch happened this tick — the second row waited instead
    # of also racing a stale-rebase worker.
    stub.assert_called_once()

    reservation = state.get_merge_reservation(REPO)
    assert reservation is not None
    assert reservation["holder"] == f"{REPO}#2534"
    assert state._get_drive_escalation_local(REPO, 2535) is None


def test_a_repeatedly_dead_drive_still_reaches_blocked_and_escalates(
    cli, seed, launches, coord_db
):
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _die_and_relaunch(cli, coord_db, 1762)  # attempt 1: dies, waits out the
    # #2273 backoff, relaunches
    assert queued(1762)["state"] == "running"
    assert queued(1762)["attempts"] == 1
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)

    result = cli("tick")  # attempt 2: dies again, exhausted -> blocked
    assert result.exit_code == 0, result.output
    entry = queued(1762)
    assert entry["state"] == "blocked"
    assert entry["attempts"] == 2
    assert state._get_drive_escalation_local(REPO, 1762) is not None


# ── #2806: "could not read this gate" vs "read it, still shut" ──────────────
#
# vimcode#555 sat `blocked` across four ticks with its merge gate fully
# clear because `_fetch_live_blocked_gate`'s probe came back with no
# evidence for it — silently, and rendered identically to a gate the sweep
# had genuinely re-confirmed still shut (both collapsed into the same
# untouched row, no report, no write). This is the shell-level pin: once a
# `blocked` entry has a real merge-queue row + PR (so #2230's sweep targets
# it, unlike the #2589 pre-dispatch shape which never gets a PR at all), a
# probe that raises must produce a DISTINCT, escalated report instead of
# silence — and must still not resume the entry, since a failed probe is no
# more evidence of "clear" than it is of "shut".


def test_a_blocked_entrys_gate_probe_that_raises_reports_unreadable_not_still_shut(
    cli, seed, launches, coord_db, monkeypatch,
):
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _die_and_relaunch(cli, coord_db, 1762)  # attempt 1: dies, backs off, relaunches
    assert queued(1762)["state"] == "running"
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    result = cli("tick")  # attempt 2: dies again, exhausted -> blocked
    assert result.exit_code == 0, result.output
    assert queued(1762)["state"] == "blocked"

    # A real merge-queue row with a PR — exactly the shape #2230's sweep
    # targets (unlike #2589's pre-dispatch shape, which never gets one).
    # Deliberately no `error` text (unlike `_seed_ci_pending_merge_row`): a
    # CI-pending-shaped `error` would give the CHEAP board-only fallback
    # (`facts.merge_ci_pending`) its own "confirmed still shut" reading,
    # which correctly outranks "unreadable" — this test wants the live
    # probe's raise to be the ONLY signal available.
    coord_db.execute(
        "INSERT INTO merge_queue "
        "(assignment_id, repo_name, repo_github, branch, target_branch, "
        " issue_number, issue_title, state, pr_number, enqueued_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (
            "w1762", REPO, "john/claude-coordinator", "work-1762", "main",
            1762, "issue 1762", 42, time.time(),
        ),
    )
    coord_db.commit()

    import coord.merge_queue as mq

    def _raise(*_a, **_k):
        raise RuntimeError("gh api rate limited")

    monkeypatch.setattr(mq, "entry_gate_status", _raise)

    result = cli("tick")
    assert result.exit_code == 0, result.output

    entry = queued(1762)
    # No evidence either way -> no guess, no resume, no relaunch.
    assert entry["state"] == "blocked"
    reason = entry["last_reason"] or ""
    assert "could not be read" in reason
    assert "entry_gate_status raised" in reason
    assert "#2806" in reason
    # Must not read like a confirmed-still-shut gate (`_reconcile_blocked`'s
    # other wording) — the whole point is the two must not look alike.
    assert "reads clear" not in reason

    escalation = state._get_drive_escalation_local(REPO, 1762)
    assert escalation is not None
    assert "could not be read" in escalation["reason"]


def _fake_cfg():
    import types

    return types.SimpleNamespace(
        ci_store=types.SimpleNamespace(type="github", host=None, token_env=None)
    )


def test_fetch_live_blocked_gate_self_heals_a_target_with_no_queue_row_yet(
    monkeypatch, coord_db,
):
    """#2806's actual root-cause fix: a `blocked` target with no
    `coord.merge_queue` row yet — the vimcode#555 race, where the board
    turned gate-clear before `enqueue_approved_work`'s own independent
    schedule (the daemon's passive tick) had a chance to run — gets ONE
    bounded self-heal `enqueue_approved_work` call THIS tick, mirroring
    `coord merge --only`'s own #1845 fix for the identical race, before the
    shell concedes there is nothing to read."""
    import types

    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_blocked_gate
    from coord.drive_queue import STATE_BLOCKED, QueueEntry, entry_key

    entry = QueueEntry(
        repo=REPO, issue=555, position=1, state=STATE_BLOCKED,
        last_reason="drive session died without landing the work, launched "
        "90s ago (attempt 2/2) — giving up",
    )

    calls = {"enqueue": 0}
    rows: list = []

    def fake_load_queue():
        return list(rows)

    def fake_enqueue_approved_work(cfg, board):
        calls["enqueue"] += 1
        rows.append(
            types.SimpleNamespace(repo_name=REPO, issue_number=555, pr_number=99)
        )
        return ["w555"]

    def fake_entry_gate_status(q, board, cfg, ci_store, gh_ops):
        return mq.PLAN_READY, None

    monkeypatch.setattr(mq, "load_queue", fake_load_queue)
    monkeypatch.setattr(mq, "enqueue_approved_work", fake_enqueue_approved_work)
    monkeypatch.setattr(mq, "entry_gate_status", fake_entry_gate_status)
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons, unreadable = _fetch_live_blocked_gate([entry], None)

    assert calls["enqueue"] == 1
    assert overrides == {entry_key(REPO, 555): False}  # PLAN_READY -> resumable
    assert unreadable == {}


def test_fetch_live_blocked_gate_suppresses_the_no_row_note_for_a_pre_dispatch_reason(
    monkeypatch, coord_db,
):
    """#2589/#2635: when the self-heal above STILL finds no queue row — the
    honest, expected, permanent answer for a genuine pre-dispatch failure
    (no branch/PR was ever created) — the shell must not surface an
    "unreadable" note for it: that entry has its own, more specific
    terminal note already (`coord drive-queue list`'s #2589 rendering), and
    "could not be read" would misleadingly imply a retry might help."""
    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_blocked_gate
    from coord.drive_queue import STATE_BLOCKED, QueueEntry

    entry = QueueEntry(
        repo=REPO, issue=2569, position=1, state=STATE_BLOCKED,
        last_reason=(
            "drive exited for claude-coordinator#2569 (exit_code=3): "
            "deadline of 240m exceeded (2/2 attempts) — giving up — no "
            "assignment was ever created for this run (#2273): likely an "
            "infrastructure/dispatch-layer failure, not a code defect"
        ),
    )

    monkeypatch.setattr(mq, "load_queue", lambda: [])
    monkeypatch.setattr(mq, "enqueue_approved_work", lambda cfg, board: [])
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons, unreadable = _fetch_live_blocked_gate([entry], None)

    assert overrides == {}
    assert unreadable == {}  # suppressed — not "unreadable", not "still shut"


def test_fetch_live_blocked_gate_excludes_a_never_dispatched_after_blocked_row(
    monkeypatch, coord_db,
):
    """#3874: an entry whose ONLY cause is `_resolve_prereqs`'s own
    unsatisfiable `after=` verdict (`is_unsatisfiable_prereq_reason`) must
    never become a probe target at all — not merely have its "unreadable"
    note suppressed after the fact the way a pre-dispatch death reason does.
    `coord.drive_queue._reconcile_blocked_after` is the only thing entitled
    to resolve this row (from the `after=` graph, on this or a later tick);
    probing a merge gate for it is a category error for the identical
    reason a pre-dispatch death reason already gets this treatment — there
    is no branch, no PR and no merge-queue row to ever read."""
    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_blocked_gate
    from coord.drive_queue import STATE_BLOCKED, QueueEntry, entry_key

    dep_key = entry_key(REPO, 2034)
    entry = QueueEntry(
        repo=REPO, issue=2035, position=1, state=STATE_BLOCKED,
        after=(dep_key,),
        last_reason=f"pre-req {dep_key} is queued but blocked — it will never satisfy",
    )

    load_queue_calls = []
    monkeypatch.setattr(mq, "load_queue", lambda: load_queue_calls.append(1) or [])
    monkeypatch.setattr(mq, "enqueue_approved_work", lambda cfg, board: [])
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons, unreadable = _fetch_live_blocked_gate([entry], None)

    assert overrides == {}
    assert reasons == {}
    assert unreadable == {}
    # Excluded before the function even tries to build a board/config/queue
    # for this tick's targets — `load_queue` is never called at all.
    assert load_queue_calls == []


def test_fetch_live_blocked_gate_unreadable_causes_all_log_at_warning(
    monkeypatch, coord_db, caplog,
):
    """#2806 review follow-up: this repo has ZERO `logging.basicConfig`/
    `setLevel`/`addHandler`/`dictConfig` calls anywhere (see
    `test_missing_test_coverage_nudge_reaches_stderr_with_zero_logging_config`
    in `tests/test_review.py` for the subprocess-level proof), so the root
    logger sits at Python's default WARNING floor with no handler attached
    in production — a `log.info(...)` call is silently dropped and never
    reaches `journalctl`. `_fetch_live_blocked_gate`'s docstring claims
    every "gate unreadable" cause is "logged here, so `journalctl` names the
    actual cause instead of silence" — this pins that claim by asserting
    ALL of them log at WARNING (not just the two that always did), using
    `caplog`'s DEFAULT level with no override, exactly like the `coord.review`
    precedent this mirrors."""
    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_blocked_gate
    from coord.drive_queue import STATE_BLOCKED, QueueEntry, entry_key

    # Entry A: no queue row, and the #2806 self-heal enqueue itself fails —
    # exercises BOTH the self-heal-failure site and the resulting "no
    # merge-queue row" site (the row is still absent afterward).
    entry_a = QueueEntry(
        repo=REPO, issue=601, position=1, state=STATE_BLOCKED,
        last_reason="drive session died without landing the work, launched "
        "90s ago (attempt 2/2) — giving up",
    )
    # Entry B: a queue row exists but has no PR number yet.
    entry_b = QueueEntry(
        repo=REPO, issue=602, position=2, state=STATE_BLOCKED,
        last_reason="drive session died without landing the work, launched "
        "90s ago (attempt 2/2) — giving up",
    )

    import types

    row_b = types.SimpleNamespace(repo_name=REPO, issue_number=602, pr_number=None)

    def fake_load_queue():
        return [row_b]

    def fake_enqueue_approved_work(cfg, board):
        raise RuntimeError("db is locked")

    monkeypatch.setattr(mq, "load_queue", fake_load_queue)
    monkeypatch.setattr(mq, "enqueue_approved_work", fake_enqueue_approved_work)
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons, unreadable = _fetch_live_blocked_gate([entry_a, entry_b], None)

    assert overrides == {}
    assert set(unreadable) == {
        entry_key(REPO, 601), entry_key(REPO, 602),
    }

    sweep_records = [
        rec for rec in caplog.records if "blocked-gate sweep (#2806)" in rec.message
    ]
    # One for the self-heal failure, one each for entry A's still-missing
    # row and entry B's missing PR number.
    assert len(sweep_records) == 3, caplog.text
    assert all(rec.levelname == "WARNING" for rec in sweep_records), caplog.text


# ── #3012: an acceptance-slice's merge row is keyed to the EPIC, not the ────
# slice — the blocked-gate sweep must resolve it via `for_issue_number`
#
# coord-portal#164, 2026-08-31: the merge_queue row for an oracle-loop
# acceptance slice is keyed on `issue_number` = the milestone/epic issue
# (`merge_queue.enqueue`/`refresh_entry_assignment` set it straight from
# `assignment.issue_number`), never the slice's own issue. The drive-queue
# entry for the slice is keyed on the SLICE issue, so `queue_by_key.get(e.key)`
# always missed it — reported "no merge-queue row for this entry" (reads as
# "retry might help") even though the row existed and was sitting in a
# genuinely terminal state (`human_required`) that no retry could ever clear.
# `coord gates` already resolves this via `effective_issue_number` (the
# `for_issue_number` on the underlying assignment); the sweep must too.


def test_fetch_live_blocked_gate_finds_an_acceptance_slices_row_keyed_to_the_epic(
    monkeypatch, coord_db,
):
    """A merge-queue row booked to the epic (#160) but FOR the slice (#164,
    via the assignment's `for_issue_number`) must be found when probing the
    slice's own blocked drive-queue entry — not reported unreadable."""
    import types

    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_blocked_gate
    from coord.drive_queue import STATE_BLOCKED, QueueEntry, entry_key

    entry = QueueEntry(
        repo=REPO, issue=164, position=1, state=STATE_BLOCKED,
        last_reason="drive session died without landing the work, launched "
        "90s ago (attempt 2/2) — giving up",
    )

    # The merge-queue row: booked to the epic (#160), same as coord-portal#164
    # actually recorded it.
    row = types.SimpleNamespace(
        repo_name=REPO, issue_number=160, pr_number=42, assignment_id="a3ab4b929",
    )
    # The board assignment behind that row: booked to #160, but FOR #164.
    slice_assignment = types.SimpleNamespace(
        assignment_id="a3ab4b929", issue_number=160, for_issue_number=164,
    )
    fake_board = types.SimpleNamespace(active=[], completed=[slice_assignment])

    def fake_entry_gate_status(q, board, cfg, ci_store, gh_ops):
        assert q is row  # the epic-keyed row, resolved via for_issue_number
        return mq.PLAN_BLOCKED, "checks failed: e2e smoke (playwright) (failure)"

    monkeypatch.setattr(mq, "load_queue", lambda: [row])
    monkeypatch.setattr(mq, "entry_gate_status", fake_entry_gate_status)
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: fake_board)
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons, unreadable = _fetch_live_blocked_gate([entry], None)

    # Found and read — NOT "could not be read". The gate is confirmed still
    # shut (still blocked), which is the true, reportable state.
    assert unreadable == {}
    assert overrides == {entry_key(REPO, 164): True}


# ── #3460: a genuinely still-shut merge gate must never render as an ───────
# "unconfirmed probe failure"
#
# claude-coordinator#3460 (quadraui#1081, 2026-09-27): a `blocked` entry
# whose Work fails the review/smoke gates NEVER earns a merge-queue row —
# `enqueue_approved_work`'s own self-heal above only enqueues gate-CLEAR
# work (`coord/merge_queue.py:4973`) — so the pre-#3460 shell reported
# EXACTLY the entries most worth confirming "still shut" as "unreadable"
# instead. These pin the fix: the sweep resolves the branch's winning work
# row directly and evaluates it with the same gates `enqueue_approved_work`
# itself checks, rather than conceding defeat the instant no queue row
# exists.


def test_fetch_live_blocked_gate_confirms_still_shut_via_the_winning_work_row_with_no_queue_row(
    monkeypatch, coord_db,
):
    """The exact quadraui#1081 shape: a done work row with Test failed and
    (implicitly, via the mocked `merge_gate_failures`) a request-changes
    review, no merge-queue row at all. Must land in the CONFIRMED
    still-shut dict, naming the failing gates — never in `unreadable`."""
    import types

    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_blocked_gate
    from coord.drive_queue import STATE_BLOCKED, QueueEntry, entry_key
    from coord.models import Assignment, Board

    entry = QueueEntry(
        repo=REPO, issue=1081, position=1, state=STATE_BLOCKED,
        last_reason=(
            "fix-round ceiling reached across relaunches: 3 work leg(s) "
            "already run — giving up"
        ),
    )
    work = Assignment(
        machine_name="m1", repo_name=REPO, issue_number=1081, issue_title="t",
        assignment_id="w1081", type="work", status="done",
        branch="issue-1081-x", test_state="failed",
    )
    fake_board = Board(active=[], completed=[work])

    def fake_repo(name):
        return types.SimpleNamespace(
            name=name, github="john/claude-coordinator",
            develop_branch=None, default_branch="main",
        )

    cfg = types.SimpleNamespace(
        ci_store=types.SimpleNamespace(type="github", host=None, token_env=None),
        repo=fake_repo,
    )

    failures = [
        mq.MergeGateFailure(
            gate="review", reason="review required but not approved",
            waiver_flag="--skip-review",
        ),
        mq.MergeGateFailure(
            gate="smoke", reason="test verdict missing", waiver_flag="--skip-smoke",
        ),
    ]

    monkeypatch.setattr(mq, "load_queue", lambda: [])
    monkeypatch.setattr(mq, "enqueue_approved_work", lambda cfg, board: [])
    monkeypatch.setattr(mq, "live_gate_entry", lambda a, repo_github, target_branch, gh_ops: a)
    monkeypatch.setattr(
        mq, "merge_gate_failures",
        lambda a, config, board, gh_ops=None, stop_early=False: list(failures),
    )
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: cfg)
    monkeypatch.setattr(state_mod, "load_board", lambda: fake_board)
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons, unreadable = _fetch_live_blocked_gate([entry], None)

    key = entry_key(REPO, 1081)
    assert overrides == {key: True}
    assert "review" in reasons[key]
    assert "smoke" in reasons[key]
    assert key not in unreadable


def test_fetch_live_blocked_gate_confirms_still_shut_for_a_queue_row_with_no_pr_yet(
    monkeypatch, coord_db,
):
    """A merge-queue row DOES exist, but has no PR number yet (a BLOCKED row
    `coord merge`'s own auto-enqueue loop created, #1695). `entry_gate_
    status` must still be called directly — its review/smoke/uat checks
    don't need a PR (#1150: only CI is per-PR) — so a PLAN_BLOCKED verdict
    here is confirmed still shut, never "merge-queue row has no PR number
    yet"."""
    import types

    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_blocked_gate
    from coord.drive_queue import STATE_BLOCKED, QueueEntry, entry_key

    entry = QueueEntry(
        repo=REPO, issue=1081, position=1, state=STATE_BLOCKED,
        last_reason="drive session died without landing the work, launched "
        "90s ago (attempt 2/2) — giving up",
    )
    row = types.SimpleNamespace(repo_name=REPO, issue_number=1081, pr_number=None)

    def fake_entry_gate_status(q, board, cfg, ci_store, gh_ops):
        assert q is row
        return mq.PLAN_BLOCKED, "review not approved"

    monkeypatch.setattr(mq, "load_queue", lambda: [row])
    monkeypatch.setattr(mq, "entry_gate_status", fake_entry_gate_status)
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons, unreadable = _fetch_live_blocked_gate([entry], None)

    key = entry_key(REPO, 1081)
    assert overrides == {key: True}
    assert reasons[key] == "review not approved"
    assert key not in unreadable
    assert "no PR number" not in str(unreadable)


# ── #3577: the `running` sibling of the live CI/blocked gate re-derivation ──
#
# `_reconcile_running`'s #2972 fix-round-ceiling exemption needs to know
# whether a merge-stage death's gate is PLAN_READY, but the daemon-host
# tick's board never populates `merge_plan` (`facts.merge_gate_status` is
# always `""` there) — the exact gap #2182/#2230 already closed for
# `parked`/`blocked` via `_fetch_live_ci_gate`/`_fetch_live_blocked_gate`.
# `_fetch_live_running_merge_gate` is the same fix, one queue state over.


def test_fetch_live_running_merge_gate_confirms_plan_ready_for_a_merge_stage_death(
    monkeypatch, coord_db,
):
    """The vimcode#1703/PR#1714 shape: a `running` entry's own exit THIS
    tick named a merge-gate block, and a live `entry_gate_status` call
    confirms `PLAN_READY` — `overrides[key]` must read `False` (not still
    blocked), so `_reconcile_running`'s ceiling exemption has real evidence
    to act on."""
    import types

    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_running_merge_gate
    from coord.drive_queue import STATE_RUNNING, QueueEntry, entry_key

    entry = QueueEntry(repo=REPO, issue=1714, position=1, state=STATE_RUNNING)
    key = entry_key(REPO, 1714)
    exit_reasons = {
        key: f"drive exited for {key} (exit_code=1): merge attempted 3 "
        "times without landing."
    }
    row = types.SimpleNamespace(repo_name=REPO, issue_number=1714, pr_number=1714)

    def fake_entry_gate_status(q, board, cfg, ci_store, gh_ops):
        assert q is row
        return mq.PLAN_READY, None

    monkeypatch.setattr(mq, "load_queue", lambda: [row])
    monkeypatch.setattr(mq, "entry_gate_status", fake_entry_gate_status)
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons = _fetch_live_running_merge_gate([entry], exit_reasons, None)

    assert overrides == {key: False}
    assert reasons == {}


def test_fetch_live_running_merge_gate_confirms_still_blocked(monkeypatch, coord_db):
    """Same merge-gate-shaped death, but the live read confirms the gate is
    NOT ready (e.g. Review came back request-changes on the latest SHA) —
    `overrides[key]` must read `True`, carrying the reason, so the ceiling
    still applies."""
    import types

    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_running_merge_gate
    from coord.drive_queue import STATE_RUNNING, QueueEntry, entry_key

    entry = QueueEntry(repo=REPO, issue=1650, position=1, state=STATE_RUNNING)
    key = entry_key(REPO, 1650)
    exit_reasons = {
        key: f"drive exited for {key} (exit_code=1): merge attempted 3 "
        "times without landing."
    }
    row = types.SimpleNamespace(repo_name=REPO, issue_number=1650, pr_number=1650)

    def fake_entry_gate_status(q, board, cfg, ci_store, gh_ops):
        return mq.PLAN_BLOCKED, "review not approved"

    monkeypatch.setattr(mq, "load_queue", lambda: [row])
    monkeypatch.setattr(mq, "entry_gate_status", fake_entry_gate_status)
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons = _fetch_live_running_merge_gate([entry], exit_reasons, None)

    assert overrides == {key: True}
    assert reasons == {key: "review not approved"}


def test_fetch_live_running_merge_gate_confirms_plan_ready_for_a_deadline_exit(
    monkeypatch, coord_db,
):
    """#4332: a `running` entry's own exit THIS tick named #4120's
    deadline-exit shape (own deadline exceeded, review approved, Test
    passed) — NOT a `_is_merge_gate_block_reason` shape — must still be a
    target: before this test's fix, only the merge-gate-block shapes made
    it into `targets`, so this exact death got no live probe at all and
    `_reconcile_running`'s #4332 exemption had nothing fresh to confirm
    `PLAN_READY` with. `overrides[key]` must read `False`, the same
    confirmation the merge-gate-block shape already gets."""
    import types

    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_running_merge_gate
    from coord.drive_queue import STATE_RUNNING, QueueEntry, entry_key

    entry = QueueEntry(repo=REPO, issue=4120, position=1, state=STATE_RUNNING)
    key = entry_key(REPO, 4120)
    exit_reasons = {
        key: f"drive exited for {key} (exit_code=3): deadline of 240m "
        "exceeded — review approved and Test passed; the only gate still "
        "open is merge/CI (#4120): no work/fix leg is owed here, this is "
        "a merge-only wait, not a fix-round ceiling"
    }
    row = types.SimpleNamespace(repo_name=REPO, issue_number=4120, pr_number=4120)

    def fake_entry_gate_status(q, board, cfg, ci_store, gh_ops):
        assert q is row
        return mq.PLAN_READY, None

    monkeypatch.setattr(mq, "load_queue", lambda: [row])
    monkeypatch.setattr(mq, "entry_gate_status", fake_entry_gate_status)
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons = _fetch_live_running_merge_gate([entry], exit_reasons, None)

    assert overrides == {key: False}
    assert reasons == {}


def test_fetch_live_running_merge_gate_self_heals_a_target_with_no_queue_row_yet(
    monkeypatch, coord_db,
):
    """#4332: a deadline-exit target, unlike a merge-gate-block one, carries
    no guarantee `enqueue_approved_work` has ever run against it (nothing
    about dying on its own wall-clock deadline implies `coord merge` ever
    tried and failed). A missing queue row triggers the SAME bounded
    self-heal `_fetch_live_blocked_gate` already pays for (#2806) rather
    than silently dropping the entry."""
    import types

    import coord.board_service as board_service
    import coord.ci_store as ci_store_mod
    import coord.commands._common as common
    import coord.merge_queue as mq
    import coord.state as state_mod
    from coord.commands.drive_queue import _fetch_live_running_merge_gate
    from coord.drive_queue import STATE_RUNNING, QueueEntry, entry_key

    entry = QueueEntry(repo=REPO, issue=4121, position=1, state=STATE_RUNNING)
    key = entry_key(REPO, 4121)
    exit_reasons = {
        key: f"drive exited for {key} (exit_code=3): deadline of 240m "
        "exceeded — review approved and Test passed; the only gate still "
        "open is merge/CI (#4120): no work/fix leg is owed here, this is "
        "a merge-only wait, not a fix-round ceiling"
    }
    row = types.SimpleNamespace(repo_name=REPO, issue_number=4121, pr_number=4121)
    # Empty before the self-heal, populated after — asserts the self-heal
    # actually ran rather than the row having been there all along.
    queues = {"calls": 0}

    def fake_load_queue():
        queues["calls"] += 1
        return [row] if queues["calls"] > 1 else []

    def fake_enqueue_approved_work(cfg, board):
        return [entry_key(REPO, 4121)]

    def fake_entry_gate_status(q, board, cfg, ci_store, gh_ops):
        assert q is row
        return mq.PLAN_READY, None

    monkeypatch.setattr(mq, "load_queue", fake_load_queue)
    monkeypatch.setattr(mq, "enqueue_approved_work", fake_enqueue_approved_work)
    monkeypatch.setattr(mq, "entry_gate_status", fake_entry_gate_status)
    monkeypatch.setattr(board_service, "resolve", lambda: None)
    monkeypatch.setattr(common, "_load_config", lambda path: _fake_cfg())
    monkeypatch.setattr(state_mod, "load_board", lambda: object())
    monkeypatch.setattr(ci_store_mod, "build_ci_store", lambda *a, **k: object())

    overrides, reasons = _fetch_live_running_merge_gate([entry], exit_reasons, None)

    assert queues["calls"] == 2
    assert overrides == {key: False}
    assert reasons == {}


def test_fetch_live_running_merge_gate_skips_entries_without_a_merge_gate_exit(
    monkeypatch, coord_db,
):
    """A `running` entry whose own exit was NOT merge-gate-shaped (an
    ordinary drive death) is not a target at all — no live call is paid
    for it, and the pre-#3577 `facts.merge_gate_status` fallback stays in
    charge for `_reconcile_running`."""
    from coord.commands.drive_queue import _fetch_live_running_merge_gate
    from coord.drive_queue import STATE_RUNNING, QueueEntry, entry_key

    entry = QueueEntry(repo=REPO, issue=99, position=1, state=STATE_RUNNING)
    key = entry_key(REPO, 99)
    exit_reasons = {key: "drive session died without landing the work"}

    overrides, reasons = _fetch_live_running_merge_gate([entry], exit_reasons, None)

    assert overrides == {}
    assert reasons == {}


def test_fetch_live_running_merge_gate_is_a_noop_on_a_thin_client(
    monkeypatch, coord_db,
):
    """Gated the same way as its `_fetch_live_ci_gate`/
    `_fetch_live_blocked_gate` siblings: a thin client's live `/board`
    already serves a populated `merge_plan`, so this never even imports
    `load_board`."""
    import coord.board_service as board_service
    from coord.commands.drive_queue import _fetch_live_running_merge_gate
    from coord.drive_queue import STATE_RUNNING, QueueEntry, entry_key

    entry = QueueEntry(repo=REPO, issue=1714, position=1, state=STATE_RUNNING)
    key = entry_key(REPO, 1714)
    exit_reasons = {
        key: f"drive exited for {key} (exit_code=1): merge attempted 3 "
        "times without landing."
    }

    monkeypatch.setattr(board_service, "resolve", lambda: object())

    overrides, reasons = _fetch_live_running_merge_gate([entry], exit_reasons, None)

    assert overrides == {}
    assert reasons == {}


# ── tick: the cross-host guard (#1870) ───────────────────────────────────────
#
# 2026-08-06: a drive launched by hand on `elitebook` was 47 minutes into a
# healthy run when the timer's own tick, on `dellserver`, checked its LOCAL
# tmux, found nothing, and launched a duplicate. `launch_host` is stamped at
# launch time and compared against the ticking host's own identity before a
# `running` entry is ever allowed to reconcile to `retry`.


def test_tick_stamps_the_launching_hosts_identity(cli, seed, launches, monkeypatch):
    monkeypatch.setattr("socket.gethostname", lambda: "dellserver")
    seed(issues={1811: "open"})
    cli("add", REPO, "1811")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert queued(1811)["launch_host"] == "dellserver"


def test_a_tick_on_a_different_host_never_reaps_a_healthy_remote_drive(
    cli, seed, launches, monkeypatch
):
    """THE regression for #1870 — the elitebook/dellserver duplicate launch."""
    monkeypatch.setattr("socket.gethostname", lambda: "elitebook")
    seed(issues={1811: "open"})
    cli("add", REPO, "1811")
    cli("tick")
    assert len(launches) == 1
    assert queued(1811)["launch_host"] == "elitebook"
    _backdate(1811, DRIVE_STARTUP_GRACE_SECONDS + 2841)

    # The timer's own tick, on a DIFFERENT machine.
    monkeypatch.setattr("socket.gethostname", lambda: "dellserver")
    result = cli("tick")

    assert result.exit_code == 0, result.output
    assert "unknown" in result.output
    assert "elitebook" in result.output
    assert "died without landing the work" not in result.output
    # No second drive, no consumed attempt, no escalation — a healthy remote
    # drive must come out of this tick exactly as it went in.
    assert len(launches) == 1, launches
    entry = queued(1811)
    assert entry["state"] == "running"
    assert entry["attempts"] == 0
    assert state._get_drive_escalation_local(REPO, 1811) is None
    assert state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE) is None


def test_a_tick_on_the_launching_host_still_detects_a_genuine_death(
    cli, seed, launches, monkeypatch
):
    """The guard must not swallow a REAL death on the entry's own host."""
    monkeypatch.setattr("socket.gethostname", lambda: "dellserver")
    seed(issues={1811: "open"})
    cli("add", REPO, "1811")
    cli("tick")
    _backdate(1811, DRIVE_STARTUP_GRACE_SECONDS + 60)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "died without landing the work" in result.output
    # #2273: the attempt is spent, but the relaunch is paced — no SECOND
    # launch in this same tick (see `_die_and_relaunch` for that half).
    assert len(launches) == 1, launches
    assert queued(1811)["attempts"] == 1
    assert queued(1811)["state"] == "waiting"


def test_an_entry_launched_before_1870_keeps_the_pre_1870_behaviour(
    cli, seed, launches, monkeypatch
):
    """A row with no recorded `launch_host` degrades to today's behaviour."""
    monkeypatch.setattr("socket.gethostname", lambda: "dellserver")
    seed(issues={1811: "open"})
    cli("add", REPO, "1811")
    state._update_drive_queue_entry_local(
        REPO, 1811, state="running", launched_at=time.time()
    )
    assert queued(1811)["launch_host"] in (None, "")
    _backdate(1811, DRIVE_STARTUP_GRACE_SECONDS + 60)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "died without landing the work" in result.output
    assert queued(1811)["attempts"] == 1


def test_group_help_no_longer_claims_bare_host_independence():
    result = CliRunner().invoke(main, ["drive-queue", "--help"])
    assert result.exit_code == 0, result.output
    assert "safe to run at any time and from any machine that can reach" not in (
        result.output
    )
    assert "1870" in result.output


def test_tick_help_no_longer_claims_bare_host_independence():
    result = CliRunner().invoke(main, ["drive-queue", "tick", "--help"])
    assert result.exit_code == 0, result.output
    assert "safe to run at any time and from any machine that can reach" not in (
        result.output
    )
    assert "1870" in result.output


def test_a_requeued_entry_is_never_relaunched_inside_the_window(
    cli, seed, launches
):
    """The launch-side guard, driven through the CLI.

    Whatever puts a just-launched entry back in `waiting` — a stale retry, a
    hand edit, a launch whose exit code lied — the tick must not start a
    second `coord drive` for it. `coord drive`'s per-issue flock stays the
    last line of defence; the queue must not need it.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    assert len(launches) == 1
    state._update_drive_queue_entry_local(REPO, 1762, state="waiting")

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert len(launches) == 1, launches
    assert "second `coord drive` is refused" in result.output


# ── tick: the lock and the fail-closed board ─────────────────────────────────


@pytest.mark.posix_only
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="FileLock is backed by fcntl.flock() (coord/filelock.py) — POSIX-only "
    "advisory locking, no Windows lock backend implemented yet",
)
def test_tick_with_a_held_flock_exits_zero_without_touching_the_queue(
    cli, seed, launches, tick_lock
):
    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    before = state._list_drive_queue_local()

    from coord.filelock import FileLock

    lock = FileLock(tick_lock)
    lock.acquire(timeout=0.0)
    try:
        result = cli("tick")
    finally:
        lock.release()

    assert result.exit_code == 0, result.output
    assert "another drive-queue tick is running" in result.output
    assert launches == []
    assert state._list_drive_queue_local() == before


@pytest.mark.posix_only
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="FileLock is backed by fcntl.flock() (coord/filelock.py) — POSIX-only "
    "advisory locking, no Windows lock backend implemented yet",
)
def test_a_queue_that_has_gone_unevaluated_fails_a_tick_that_cannot_take_the_lock(
    cli, seed, launches, tick_lock, evaluation_marker
):
    """#3413 defect 2: the timer-driven tick silently stopped launching while
    reporting success.

    `coord-drive-queue.timer` fired every ~3 minutes, its
    `coord-drive-queue.service` run reported `Result=success` every time, and
    yet queue rows went 23-60 minutes without a single re-evaluation. A tick
    that merely LOSES the race for the lock must stay quiet — that is the
    routine "previous tick still working" case
    `test_tick_with_a_held_flock_exits_zero_without_touching_the_queue`
    (immediately above) pins down, and this must never break it.

    What must NOT stay quiet is a tick that cannot take the lock while the
    queue has ALREADY gone a full window without any tick completing an
    evaluation. That combination is a provable no-op stacked on a provably
    unevaluated queue, and it must fail rather than adding one more
    `Result=success` — plus leave a durable record, so an operator (or the
    notifier) has something to act on beyond a queue that has gone quiet.

    Note what is measured: seconds since the last COMPLETED EVALUATION, a
    single cross-process timestamp. Deliberately not an unbroken
    lock-contention streak — `deploy/coord-drive-queue.service` sets
    `TimeoutStartSec=300` and `flock` is kernel-released on process death
    (`coord/filelock.py`), so a streak keyed on one holder resets every time
    systemd kills a hung tick and a fresh (possibly equally doomed) one
    acquires, and would never accumulate past a few minutes.
    """
    from coord.commands import drive_queue as drive_queue_cmd
    from coord.filelock import FileLock

    seed(issues={1650: "open"})
    cli("add", REPO, "1650")

    evaluation_marker(
        age_seconds=drive_queue_cmd.DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS + 1.0
    )

    lock = FileLock(tick_lock)
    lock.acquire(timeout=0.0)
    try:
        result = cli("tick")
    finally:
        lock.release()

    assert result.exit_code != 0, result.output
    assert "another drive-queue tick is running" in result.output
    assert launches == []
    assert state._get_drive_queue_entry_local(REPO, 1650)["state"] == "waiting"

    escalation = state._get_drive_escalation_local(
        drive_queue_cmd.EVALUATION_STALE_ALERT_REPO,
        drive_queue_cmd.EVALUATION_STALE_ALERT_ISSUE,
    )
    assert escalation is not None
    assert "evaluation" in escalation["reason"].lower()

    # And the recovery side: a tick that CAN take the lock evaluates, stamps
    # the clock, and goes back to exiting 0 — the escalation is a report on
    # the gap, never a latch that keeps failing once it has fired.
    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert launches and "1650" in " ".join(launches[0])


@pytest.mark.posix_only
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="FileLock is backed by fcntl.flock() (coord/filelock.py) — POSIX-only "
    "advisory locking, no Windows lock backend implemented yet",
)
def test_a_fresh_evaluation_clock_keeps_a_lock_miss_quiet_and_exit_zero(
    cli, seed, launches, tick_lock, evaluation_marker
):
    """#3413: the guard must not make routine contention loud.

    Two ticks seconds apart — the timer firing while the previous tick is
    still working — is normal and must stay a quiet exit-0 no-op. Only the
    combination "cannot take the lock AND the queue has gone a full window
    unevaluated" fails. This pins the other side of that condition: with a
    FRESH evaluation clock, losing the lock is silent success, exactly as
    before #3413.
    """
    from coord.filelock import FileLock

    seed(issues={1651: "open"})
    cli("add", REPO, "1651")

    evaluation_marker(age_seconds=5.0)

    lock = FileLock(tick_lock)
    lock.acquire(timeout=0.0)
    try:
        result = cli("tick")
    finally:
        lock.release()

    assert result.exit_code == 0, result.output
    assert "another drive-queue tick is running" in result.output
    assert launches == []


def test_a_stale_evaluation_clock_is_reported_even_when_the_tick_then_succeeds(
    cli, seed, launches, evaluation_marker
):
    """#3413: the hand-run tick that "fixed it" must not erase the evidence.

    In the incident the operator eventually ran `coord drive-queue tick` by
    hand; it launched immediately and the alert cleared "in the same breath",
    leaving nothing behind to say the queue had just spent the better part of
    an hour un-evaluated. A tick that DOES take the lock while the clock is
    stale therefore records the gap and warns — but still does its work and
    still exits 0, because failing a run that is actively fixing the problem
    would be the wrong signal.
    """
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1652: "open"})
    cli("add", REPO, "1652")

    evaluation_marker(
        age_seconds=drive_queue_cmd.DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS + 1.0
    )

    result = cli("tick")

    assert result.exit_code == 0, result.output
    assert launches and "1652" in " ".join(launches[0])

    escalation = state._get_drive_escalation_local(
        drive_queue_cmd.EVALUATION_STALE_ALERT_REPO,
        drive_queue_cmd.EVALUATION_STALE_ALERT_ISSUE,
    )
    assert escalation is not None
    assert "15+ minutes" in escalation["reason"]


def test_a_tick_that_completes_an_evaluation_stamps_the_clock(
    cli, seed, launches, evaluation_marker
):
    """#3413: the clock advances on EVALUATION, not on "the process ran".

    This is the property that makes the guard survive across separate holder
    PIDs, which is the whole reason it replaced an unbroken-contention
    streak: a tick that dies (or is killed by `TimeoutStartSec=300`) before
    `plan_tick` returns leaves the previous stamp untouched, so the gap this
    guard measures keeps growing across as many doomed processes as it takes.
    Only reaching the far side of `plan_tick` moves it.
    """
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1653: "open"})
    cli("add", REPO, "1653")

    stale_at = evaluation_marker(age_seconds=4000.0)

    result = cli("tick")
    assert result.exit_code == 0, result.output

    stamped = drive_queue_cmd._read_drive_queue_evaluation()
    assert stamped is not None
    assert stamped["last_evaluated_at"] > stale_at
    # A completed evaluation also ends the escalation episode, so a LATER
    # staleness window escalates afresh instead of being deduplicated
    # against one that has already been resolved.
    assert stamped["escalated_at"] is None


def test_a_roll_held_tick_does_not_stamp_the_clock_as_an_evaluation(
    cli, seed, launches, evaluation_marker, live_sessions
):
    """#3413 review: the hold that made the first cut of this guard blind.

    An active `RollPending` marker forces `reconcile_only` on EVERY periodic
    tick, and a capacity-0 tick returns at `plan_tick`'s step 3 — BEFORE the
    step-4 `waiting` walk that is the only thing re-stamping a row's
    `reason_at`. Such a tick still reaches the far side of `plan_tick`,
    applies its writes and exits 0 (`Result=success`), which is exactly what
    the incident's journal showed while rows aged 23-60 minutes.

    The earlier implementation stamped the evaluation clock unconditionally
    right there, so a roll — whose default TTL is a full hour — reset the
    clock every ~3 minutes for that entire window and the 900s bar could
    never be crossed. This asserts the clock does NOT move for a tick that
    walked nothing, which is what makes the guard able to fail at all for
    the cause the incident's own timeline fits best.
    """
    from coord.commands import drive_queue as drive_queue_cmd
    from coord.drive_queue import RollPending

    # A BUSY queue: 1659 is genuinely running, so the pending roll waits for
    # the inter-drive gap instead of firing immediately (#2587) — which is
    # what keeps the marker armed and the tick held, the state under test.
    seed(issues={1655: "open", 1659: "open"})
    cli("add", REPO, "1659")
    cli("add", REPO, "1655")
    state._update_drive_queue_entry_local(REPO, 1659, state="running")
    live_sessions(1659)

    stale_at = evaluation_marker(age_seconds=300.0)
    drive_queue_cmd.write_roll_pending(
        RollPending(target_version="0.5.502", set_at=time.time(), reason="propagate")
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    # The defining property of the hold: nothing was launched, nothing walked.
    assert launches == []
    assert queued(1655)["state"] == "waiting"

    stamped = drive_queue_cmd._read_drive_queue_evaluation()
    assert stamped is not None
    # THE assertion. Pre-fix this had advanced to ~now.
    assert stamped["last_evaluated_at"] == stale_at
    # ...and the hold is recorded honestly instead, under its own name.
    assert "0.5.502" in stamped["held_reason"]
    # The FIRST observed held tick establishes the epoch and excuses nothing,
    # so the 300s that elapsed before the roll was armed still count.
    assert stamped["held_seconds"] == 0.0
    assert (
        drive_queue_cmd._drive_queue_evaluation_staleness(time.time()) >= 300.0
    )


def test_a_long_roll_pauses_the_clock_but_the_gap_before_it_still_counts(
    cli, seed, launches, evaluation_marker, live_sessions
):
    """#3413 review: a hold PAUSES the clock; it never rewinds it.

    Two halves, both load-bearing, and they pull in opposite directions —
    which is why neither a plain "stamp it" nor a plain "skip it" is right:

    * A roll may legitimately hold the queue for up to
      `ROLL_PENDING_DEFAULT_TTL_SECONDS` (3600s). Ticks held across that
      window must not accumulate staleness, or every roll longer than 15
      minutes would escalate — so the gap between successive held ticks is
      credited.
    * Time before the hold was ever observed is NOT credited. A queue that
      had already silently stopped walking, and only then had a roll armed
      over the top of it, must still be caught — otherwise the hold becomes
      a laundering path for exactly the defect being measured.
    """
    from coord.commands import drive_queue as drive_queue_cmd
    from coord.drive_queue import RollPending

    seed(issues={1656: "open", 1660: "open"})
    cli("add", REPO, "1660")
    cli("add", REPO, "1656")
    state._update_drive_queue_entry_local(REPO, 1660, state="running")
    live_sessions(1660)

    # The queue had ALREADY gone a full window without being walked before
    # the roll was armed — the laundering case.
    evaluation_marker(
        age_seconds=drive_queue_cmd.DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS + 60.0
    )
    drive_queue_cmd.write_roll_pending(
        RollPending(target_version="0.5.502", set_at=time.time(), reason="propagate")
    )

    first = cli("tick")
    assert first.exit_code == 0, first.output
    assert launches == []

    # The pre-hold staleness survived the held tick and is still reported.
    assert (
        drive_queue_cmd._drive_queue_evaluation_staleness(time.time())
        >= drive_queue_cmd.DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS
    )
    escalation = state._get_drive_escalation_local(
        drive_queue_cmd.EVALUATION_STALE_ALERT_REPO,
        drive_queue_cmd.EVALUATION_STALE_ALERT_ISSUE,
    )
    assert escalation is not None, "a hold must not launder pre-hold staleness"

    # Now the other half: pretend the hold has been observed for a while, and
    # confirm that elapsed held time IS credited rather than counted against
    # the queue. Back-date `held_since` by 10 minutes — the shape two held
    # ticks 10 minutes apart produce.
    marker = drive_queue_cmd._read_drive_queue_evaluation()
    before_held = marker["held_seconds"]
    marker["held_since"] = time.time() - 600.0
    drive_queue_cmd._write_drive_queue_evaluation(marker)

    second = cli("tick")
    assert second.exit_code == 0, second.output
    assert launches == []

    after = drive_queue_cmd._read_drive_queue_evaluation()
    assert after["held_seconds"] >= before_held + 599.0, (
        "the gap between two observed-held ticks must be credited, or a "
        "legitimate hour-long roll would escalate"
    )


def test_the_clock_resumes_after_a_roll_lifts_instead_of_starting_over(
    cli, seed, launches, evaluation_marker, live_sessions
):
    """#3413: coming out of a hold must not hand the queue a fresh start.

    This is the incident's own shape end to end. dellserver was rolled to
    v0.5.502 — a hold — and when the roll finished the queue still did not
    resume; `coord drive-queue status` kept reporting a cordon that had been
    cleared, every row's `reason_at` kept aging, and the timer kept
    reporting success every 3 minutes.

    If leaving a hold reset the clock, the post-roll silence would start
    counting from zero and the guard would be 15 minutes late on every roll
    — or, if the queue never walked again, permanently blind. Instead the
    clock resumes from where the hold paused it, so a post-roll queue that
    fails to walk is caught on the normal schedule.
    """
    from coord.commands import drive_queue as drive_queue_cmd
    from coord.drive_queue import RollPending

    seed(issues={1657: "open", 1661: "open"})
    cli("add", REPO, "1661")
    cli("add", REPO, "1657")
    state._update_drive_queue_entry_local(REPO, 1661, state="running")
    live_sessions(1661)

    evaluation_marker(age_seconds=600.0)
    drive_queue_cmd.write_roll_pending(
        RollPending(target_version="0.5.502", set_at=time.time(), reason="propagate")
    )

    held = cli("tick")
    assert held.exit_code == 0, held.output
    assert launches == []

    # The roll completes and the marker is cleared — the real "uncordoned
    # and rolled" moment from the incident report.
    drive_queue_cmd.clear_roll_pending()

    paused_age = drive_queue_cmd._drive_queue_evaluation_staleness(time.time())
    assert paused_age >= 600.0, "leaving a hold must not rewind the clock"

    # And the queue really does resume: free the slot the busy row held, and
    # the very next tick walks, launches the waiting row, and only THEN is
    # the clock allowed to reset. This is the half the incident never got to
    # — the alert promised it and it did not happen.
    cli("remove", REPO, "1661")
    live_sessions()
    resumed = cli("tick")
    assert resumed.exit_code == 0, resumed.output
    assert launches and "1657" in " ".join(launches[0])

    after = drive_queue_cmd._read_drive_queue_evaluation()
    assert after["held_seconds"] == 0.0
    assert after["held_since"] is None
    assert drive_queue_cmd._drive_queue_evaluation_staleness(time.time()) < 60.0


def test_an_explicit_reconcile_only_tick_does_not_claim_an_evaluation(
    cli, seed, launches, evaluation_marker
):
    """#3413 review: `--reconcile-only` walks nothing either.

    Same step-3 early return as the roll-pending hold above, reached by the
    operator's own flag rather than by a marker (`--reconcile-only` and
    `--max-parallel 0` are the same request). It reconciles, it exits 0, and
    it must not claim the queue was evaluated.
    """
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1658: "open"})
    cli("add", REPO, "1658")

    stale_at = evaluation_marker(age_seconds=200.0)

    result = cli("tick", "--reconcile-only")
    assert result.exit_code == 0, result.output
    assert launches == []

    stamped = drive_queue_cmd._read_drive_queue_evaluation()
    assert stamped is not None
    assert stamped["last_evaluated_at"] == stale_at
    assert "reconcile-only" in stamped["held_reason"]


def test_dry_run_reports_the_stale_clock_without_resetting_or_recording_it(
    cli, seed, launches, evaluation_marker
):
    """#3413: the diagnostic must not paper over what it was run to find.

    `coord drive-queue tick --dry-run` is precisely what the operator
    reached for during the incident ("capacity: 1/8 occupied... would launch
    claude-coordinator#3405"). It applies no writes, so no row's `reason_at`
    moves — which means it must NOT stamp the last-completed-evaluation
    clock either. If it did, running the diagnostic would silently reset the
    very staleness it was invoked to investigate, and the next real tick
    would go back to looking healthy.

    It must still *say* so, though: warning on stderr is the single most
    useful thing this command can tell someone whose queue has gone quiet.
    And per `--dry-run`'s contract it records nothing durable.
    """
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1654: "open"})
    cli("add", REPO, "1654")

    stale_at = evaluation_marker(
        age_seconds=drive_queue_cmd.DRIVE_QUEUE_EVALUATION_STALE_AFTER_SECONDS + 1.0
    )

    result = cli("tick", "--dry-run")

    assert result.exit_code == 0, result.output
    assert launches == []
    assert "has walked the queue" in result.output

    # The clock is untouched — the staleness survives the diagnostic.
    stamped = drive_queue_cmd._read_drive_queue_evaluation()
    assert stamped is not None
    assert stamped["last_evaluated_at"] == stale_at

    # And nothing durable was written, so a real tick still escalates.
    assert (
        state._get_drive_escalation_local(
            drive_queue_cmd.EVALUATION_STALE_ALERT_REPO,
            drive_queue_cmd.EVALUATION_STALE_ALERT_ISSUE,
        )
        is None
    )


def test_an_unreadable_board_aborts_without_launching(
    cli, seed, launches, monkeypatch
):
    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    before = state._list_drive_queue_local()

    def boom(self):
        raise RuntimeError("board daemon unreachable")

    monkeypatch.setattr("coord.drive_state.BoardFetcher.fetch", boom)

    result = cli("tick")
    assert result.exit_code != 0
    assert "aborting without launching" in result.output
    assert launches == []
    assert state._list_drive_queue_local() == before


# ── #2159: a transient board-read lock retries instead of failing the tick ──


def test_a_transient_locked_board_read_retries_and_the_tick_still_launches(
    cli, seed, launches, monkeypatch
):
    """Two `database is locked` reads followed by a real one must not abort
    the tick — the read is idempotent, so the bounded retry recovers it and
    the tick completes exactly as an unretried, first-try success would."""
    import sqlite3

    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1650: "open"})
    cli("add", REPO, "1650", "--machine", "dellserver")

    real_fetch = drive_queue_cmd._fetch_board_view
    calls = {"n": 0}

    def flaky() -> drive_queue_cmd.BoardView:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_fetch()

    monkeypatch.setattr(drive_queue_cmd, "_fetch_board_view", flaky)
    slept: list[float] = []
    monkeypatch.setattr(drive_queue_cmd.time, "sleep", slept.append)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert calls["n"] == 3
    assert len(slept) == 2  # backed off between attempts 1→2 and 2→3
    assert "recovered after 2 retry" in result.output

    # The tick did real work — not a silent no-op — exactly like an unretried
    # success would.
    assert "launched" in result.output
    assert launches and "1650" in " ".join(launches[0])
    assert queued(1650)["state"] == "running"


def test_a_board_read_still_locked_past_the_retry_budget_aborts_as_before(
    cli, seed, launches, monkeypatch
):
    """The retry budget is bounded — a lock that never clears must still
    abort the tick with the pre-#2159 message, not spin forever or no-op."""
    import sqlite3

    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    before = state._list_drive_queue_local()

    calls = {"n": 0}

    def always_locked() -> drive_queue_cmd.BoardView:
        calls["n"] += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(drive_queue_cmd, "_fetch_board_view", always_locked)
    monkeypatch.setattr(drive_queue_cmd.time, "sleep", lambda _s: None)

    result = cli("tick")
    assert result.exit_code != 0
    assert "aborting without launching" in result.output
    assert "database is locked" in result.output
    assert calls["n"] == drive_queue_cmd._BOARD_READ_RETRY_ATTEMPTS
    assert launches == []
    assert state._list_drive_queue_local() == before


# ── #2972 review: a `leg_counts()` failure must not silently defeat the
#    fix-round ceiling — lock contention retries, anything else warns loudly
#    (rather than defaulting `work_leg_count` to 0 indistinguishably from
#    "this entry's budget is untouched").


def test_leg_counts_lock_contention_retries_via_the_board_read_retry_wrapper(
    cli, seed, launches, monkeypatch
):
    """A `database is locked` failure from `leg_counts()` — not just from the
    rest of the board read — must propagate out of `_fetch_board_view` so
    `_fetch_board_view_with_retry`'s existing bounded retry actually sees and
    retries it, instead of being swallowed one layer too early into a
    default `work_leg_count=0` for the tick (the #2972 review finding)."""
    import sqlite3

    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1650: "open"})
    cli("add", REPO, "1650", "--machine", "dellserver")

    real_leg_counts = state.leg_counts
    calls = {"n": 0}

    def flaky_leg_counts():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_leg_counts()

    monkeypatch.setattr(state, "leg_counts", flaky_leg_counts)
    monkeypatch.setattr(drive_queue_cmd.time, "sleep", lambda _s: None)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert calls["n"] == 3
    assert "recovered after 2 retry" in result.output
    assert "launched" in result.output
    assert queued(1650)["state"] == "running"


def test_leg_counts_non_lock_failure_warns_and_degrades_to_zero_not_silence(
    cli, seed, launches, monkeypatch
):
    """A `leg_counts()` failure that ISN'T lock contention (e.g. the daemon
    unreachable on a thin client) can't be fixed by a retry, so the tick
    still proceeds with `work_leg_count` defaulted to 0 — but it must print a
    visible warning, so a persistent failure here reads as "ceiling data
    unreadable" rather than being indistinguishable from a genuinely fresh
    entry (the #2972 review finding)."""
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1650: "open"})
    cli("add", REPO, "1650", "--machine", "dellserver")

    def broken_leg_counts():
        raise RuntimeError("board daemon unreachable")

    monkeypatch.setattr(state, "leg_counts", broken_leg_counts)
    monkeypatch.setattr(drive_queue_cmd.time, "sleep", lambda _s: None)

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "warning: could not read drive-queue leg counts" in result.output
    assert "board daemon unreachable" in result.output
    assert "work_leg_count defaulting to 0" in result.output
    # The tick still did real work — the degrade is fail-soft, not fail-closed.
    assert "launched" in result.output
    assert queued(1650)["state"] == "running"


# ── #3463: `list`'s `fix_rounds=` renders spend, not "every leg incl. the
#    initial one against budget+1" — and never clamps an overrun back to a
#    reassuring `N/N`.


def test_list_renders_fix_rounds_as_spent_over_max_not_legs_over_budget_plus_one(
    cli, seed
):
    """`--max-fix-rounds 4` — a row that has run 1 work + 4 fix legs (5 legs
    total) must render `fix_rounds=4/4` (4 fix rounds spent of 4 allowed),
    never the pre-#3463 `5/5` (every leg, including the unconditional
    initial one, against `max_fix_rounds + 1`)."""
    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650", "--max-fix-rounds", "4").exit_code == 0
    # The row's own history accrues AFTER it is declared — `legs_at_enqueue`
    # was stamped at 0 by the `add` above, so every one of these counts as
    # this row's own spend.
    seed(assignments=[
        {"issue_number": 1650, "type": "work", "status": "done"}
        for _ in range(5)
    ])

    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "fix_rounds=4/4" in result.output
    assert "fix_rounds=5/5" not in result.output


def test_list_renders_zero_spent_for_a_fresh_row_with_only_its_initial_leg(
    cli, seed
):
    """A fresh `--max-fix-rounds 5` row with only its initial (unconditional)
    work leg has spent NO fix rounds yet — `fix_rounds=0/5`, never the
    pre-#3463 `1/6`."""
    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650", "--max-fix-rounds", "5").exit_code == 0
    seed(assignments=[{"issue_number": 1650, "type": "work", "status": "running"}])

    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "fix_rounds=0/5" in result.output
    assert "fix_rounds=1/6" not in result.output


def test_list_marks_an_overrun_row_rather_than_clamping_to_n_over_n(cli, seed):
    """A row that dispatched PAST its own ceiling (the #3454 leak this issue
    also reports) must stay visibly an overrun — never silently clamp back
    down to a reassuring `budget/budget`."""
    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650", "--max-fix-rounds", "2").exit_code == 0
    # 1 work + 5 more legs = 6 total, 5 fix rounds spent against a 2-round
    # allowance — well past the ceiling.
    seed(assignments=[
        {"issue_number": 1650, "type": "work", "status": "done"}
        for _ in range(6)
    ])

    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "fix_rounds=5/2!" in result.output
    assert "fix_rounds=2/2" not in result.output
    assert "fix_rounds=3/3" not in result.output


# ── #3847: `list` surfaces the board-doctor fix-it tier's lifetime
#    one-shot auto-rebudget the same way it already surfaces `resumes=`
#    and `fix_rounds=` — diagnosable from the queue, not just a sweep's
#    own journal.


def test_list_shows_fixit_rebudget_spent_once_recorded(cli, seed):
    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650").exit_code == 0
    state.record_board_doctor_fixit_rebudget_spent(REPO, 1650)

    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "fixit_rebudget=spent" in result.output


def test_list_omits_fixit_rebudget_bit_when_never_spent(cli, seed):
    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650").exit_code == 0

    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "fixit_rebudget=" not in result.output


def test_list_fixit_rebudget_read_failure_does_not_break_list(cli, seed, monkeypatch):
    # Best-effort read: a failure here must never turn a working `list`
    # into a broken one.
    seed(issues={1650: "open"})
    assert cli("add", REPO, "1650").exit_code == 0

    def boom(repo_name, issue_number):
        raise RuntimeError("state unreachable")

    monkeypatch.setattr(state, "board_doctor_fixit_rebudget_spent", boom)

    result = cli("list")
    assert result.exit_code == 0, result.output
    assert "fixit_rebudget=" not in result.output


def test_a_failed_launch_is_a_consumed_attempt_not_a_running_entry(
    cli, seed, launches
):
    # #1606: `--tmux` exits 0 only once the session is live, so a non-zero exit
    # means nothing is running.
    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    launches.outcome["returncode"] = 1
    launches.outcome["stderr"] = "tmux: no server running"

    result = cli("tick")
    assert result.exit_code != 0
    entry = queued(1650)
    assert entry["state"] == "waiting"
    assert entry["attempts"] == 1
    assert not entry["session_name"]
    assert "tmux: no server running" in entry["last_reason"]


def test_the_tick_defers_an_unpinned_entry_with_no_eligible_host(
    cli, seed, launches, monkeypatch,
):
    """#3600: wired through the real `coord drive-queue tick` — when the
    shell's own `_fetch_no_eligible_host` reports a repo as having no
    surviving candidate, nothing is spawned for it at all, and a later tick
    (once the fleet is reported eligible again) launches normally."""
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1650: "open"})
    cli("add", REPO, "1650")

    monkeypatch.setattr(
        drive_queue_cmd, "_fetch_no_eligible_host",
        lambda entries, config_path: {REPO: "every host ... is paused or cordoned"},
    )
    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert launches == []
    entry = queued(1650)
    assert entry["state"] == "waiting"
    assert entry["attempts"] == 0

    monkeypatch.setattr(
        drive_queue_cmd, "_fetch_no_eligible_host", lambda entries, config_path: {},
    )
    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert launches and "1650" in " ".join(launches[0])


def test_a_no_eligible_host_launch_failure_spends_no_attempt(
    cli, seed, launches, monkeypatch,
):
    """#3600's launch-time safety net: a residual race between this tick's
    own `no_eligible_host` precheck and the moment the launch subprocess
    actually resolved its machine (every capable host became paused or
    cordoned in that window) must not be charged against the entry's
    attempts — the exact failure mode that sent quadraui#1102/#1103 to
    `blocked` while a `--dry-run` run, moments later, resolved cleanly.

    Review round 1: the free pass is now granted off a POST-launch
    RE-OBSERVATION (a fresh `_fetch_no_eligible_host([target], ...)` call,
    right after the failed launch — epic #2096, "a verdict must come from a
    post-action observation"), never off a substring match against the
    failed subprocess's captured stderr. Monkeypatched here at that exact
    seam rather than driving a real paused fleet (matching every other
    `_fetch_cordons`/`_fetch_no_eligible_host` test in this module), but
    unlike the pre-review-round-1 version this no longer cares what the
    stderr text says — any non-zero exit is excused as long as the
    re-observation still reports the repo.
    """
    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    launches.outcome["returncode"] = 2
    launches.outcome["stderr"] = "tmux: no server running"

    from coord.commands import drive_queue as drive_queue_cmd

    # The FIRST call is `plan_tick`'s own precheck, at the top of the tick —
    # it must report "eligible" so the entry actually reaches the launch
    # subprocess instead of being deferred earlier by that unrelated path.
    # The SECOND call is the launch handler's post-launch RE-OBSERVATION —
    # that one reports "no eligible host", which is what grants the free
    # pass this test is actually about.
    calls = {"n": 0}

    def _fake_no_eligible_host(entries, config_path):
        calls["n"] += 1
        if calls["n"] == 1:
            return {}
        return {
            REPO: "every host that can run claude-coordinator is paused, "
            "cordoned, or unreachable right now (#3600)",
        }

    monkeypatch.setattr(
        drive_queue_cmd, "_fetch_no_eligible_host", _fake_no_eligible_host,
    )

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert calls["n"] == 2, "the launch handler must re-observe exactly once"
    entry = queued(1650)
    assert entry["state"] == "waiting"
    assert entry["attempts"] == 0
    assert not entry["session_name"]
    assert "no eligible host at launch time" in entry["last_reason"]
    assert "#3600" in entry["last_reason"]
    # Review non-blocking finding: the free pass must move `deferrals`, like
    # every other benign `plan_tick` deferral — before this fix it left the
    # counter untouched, so nothing could answer "how long has this been
    # happening?".
    assert entry["deferrals"] == 1


def test_a_launch_failure_unrelated_to_eligibility_still_spends_an_attempt(
    cli, seed, launches, monkeypatch,
):
    """The #1906 provider-mismatch message ("no unpaused machine advertises
    provider ... for {repo}") and an ordinary crash both used to slip past
    attempt-charging under the old substring match (it matched on the
    shared "no unpaused machine" prefix). `_fetch_no_eligible_host` never
    flags a provider mismatch — it only ever reports pause/cordon/
    unreachable — so the post-launch re-observation correctly reports
    nothing for this repo, and the failure falls through to the ordinary,
    bounded, attempt-charging path instead of free-passing forever."""
    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    launches.outcome["returncode"] = 2
    launches.outcome["stderr"] = (
        "no unpaused machine advertises provider 'codex' for "
        "claude-coordinator — pass --machine, or add the capability"
    )

    from coord.commands import drive_queue as drive_queue_cmd

    monkeypatch.setattr(
        drive_queue_cmd, "_fetch_no_eligible_host", lambda entries, config_path: {},
    )

    result = cli("tick")
    assert result.exit_code != 0
    entry = queued(1650)
    assert entry["state"] == "waiting"
    assert entry["attempts"] == 1
    assert "no unpaused machine advertises provider" in entry["last_reason"]


def test_the_no_eligible_host_free_pass_is_capped_so_the_row_can_still_block(
    cli, seed, launches, monkeypatch,
):
    """Review round 1's bound on the free pass: once `deferrals` has
    already reached `_NO_ELIGIBLE_HOST_FREE_PASS_MAX_DEFERRALS`, a condition
    that keeps re-confirming "no eligible host" stops being excused —
    otherwise a cordon left in place for days (or a fleet-health flap that
    never recovers) would free-pass this row FOREVER: it never leaves
    `waiting`, so `attempts` never reaches `DEFAULT_MAX_ATTEMPTS`, it never
    reaches `blocked`, and nothing escalates (#2096's "a gate must be able
    to fail")."""
    from coord.commands.drive_queue import _NO_ELIGIBLE_HOST_FREE_PASS_MAX_DEFERRALS

    seed(issues={1650: "open"})
    cli("add", REPO, "1650")
    state.update_drive_queue_entry(
        REPO, 1650, deferrals=_NO_ELIGIBLE_HOST_FREE_PASS_MAX_DEFERRALS,
    )
    launches.outcome["returncode"] = 2
    launches.outcome["stderr"] = "tmux: no server running"

    from coord.commands import drive_queue as drive_queue_cmd

    # Same split as the free-pass test above: the precheck (1st call) must
    # report "eligible" so the entry reaches the launch subprocess at all;
    # the post-launch re-observation (2nd call) keeps reporting "no
    # eligible host" — genuinely true, not a misfire — but `deferrals` has
    # already reached the cap, so this must charge an attempt anyway.
    calls = {"n": 0}

    def _fake_no_eligible_host(entries, config_path):
        calls["n"] += 1
        if calls["n"] == 1:
            return {}
        return {REPO: "every host ... paused or cordoned"}

    monkeypatch.setattr(
        drive_queue_cmd, "_fetch_no_eligible_host", _fake_no_eligible_host,
    )

    result = cli("tick")
    assert result.exit_code != 0
    entry = queued(1650)
    assert entry["state"] == "waiting"
    assert entry["attempts"] == 1


# ── status ───────────────────────────────────────────────────────────────────


def test_status_counts_by_state_after_a_real_tick(cli, seed, launches):
    seed(issues={1650: "open", 1654: "open"})
    cli("add", REPO, "1650")
    cli("add", REPO, "1654", "--after", "1650")

    assert cli("tick").exit_code == 0
    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "1 running · 1 waiting" in result.output


def test_status_json_carries_the_counts_and_the_alert(cli, seed, launches):
    seed(issues={})
    cli("add", REPO, "1650", "--after", "quadraui#302")
    cli("tick")

    result = cli("status", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["total"] == 1
    assert payload["counts"]["blocked"] == 1
    assert "nothing eligible" in payload["alert"]["reason"]


def test_status_on_an_empty_queue_says_so(cli):
    result = cli("status")
    assert result.exit_code == 0
    assert "empty" in result.output
    assert "alert: (none)" in result.output


# ── #2944: `status`'s `alert:` line for a guaranteed-false wait ─────────────
#
# claude-coordinator#2900/#2907: an entry with `attempts=0` sat `blocked` for
# 10h/22.7h with `status` reading `alert: (none)` the whole time — because
# the per-tick alert this line otherwise shows only fires when a tick has
# NOTHING to launch anywhere, and a busy queue kept launching other entries
# fine. These drive the real CLI end to end with no tick at all (the alert
# must be visible from `status` alone, not conditional on ever running one),
# manipulating only the tick-owned columns a real tick would eventually
# write, via the same seam `update_drive_queue_entry` uses.


def test_status_alert_reports_a_wedged_never_dispatched_blocked_entry(cli):
    cli("add", REPO, "2900")
    state._update_drive_queue_entry_local(
        REPO, 2900, state="blocked", attempts=0, deferrals=207,
        last_reason="exhausted 2/2 attempts",
    )

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "alert: (none)" not in result.output
    assert f"{REPO}#2900" in result.output
    assert "207 deferrals" in result.output
    assert "coord drive-queue remove" in result.output
    assert "coord drive-queue add" in result.output


def test_status_alert_json_also_carries_the_wedged_entry(cli):
    cli("add", REPO, "2900")
    state._update_drive_queue_entry_local(
        REPO, 2900, state="blocked", attempts=0, deferrals=207,
    )

    result = cli("status", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["alert"] is not None
    assert f"{REPO}#2900" in payload["alert"]["reason"]
    # Same key a tick-raised escalation uses (coord.state's `drive_escalations`
    # shape — see tests/test_cli_drive_queue.py's other `proposed_command`
    # assertions) so a JSON consumer of `alert` has one shape regardless of
    # which of the two sources produced it (#2096).
    assert "coord drive-queue remove" in payload["alert"]["proposed_command"]
    assert "coord drive-queue add" in payload["alert"]["proposed_command"]
    assert "command" not in payload["alert"]


def test_status_alert_does_not_trip_for_a_fresh_transient_block(cli):
    """Below the grace threshold (deferrals), a `blocked attempts=0` entry
    reads exactly like it did before #2944 — a real alert here on the FIRST
    tick an entry lands in `blocked` at all would be a false positive, not a
    signal."""
    cli("add", REPO, "2901")
    state._update_drive_queue_entry_local(
        REPO, 2901, state="blocked", attempts=0, deferrals=2,
    )

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "alert: (none)" in result.output


def test_status_alert_does_not_trip_for_a_real_merge_gate_wait(cli):
    """`attempts > 0` means the entry WAS dispatched — a long `blocked` wait
    is a legitimate wait on a real merge gate, never this alert's business."""
    cli("add", REPO, "2902")
    state._update_drive_queue_entry_local(
        REPO, 2902, state="blocked", attempts=2, deferrals=500,
        last_reason="merge gate still shut",
    )

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "alert: (none)" in result.output


# ── #2978: a wedged root with dependents chained behind it — the alert must
# name the root only, not the dependents, and the fix is remove+add on the
# root alone. This is the exact claude-coordinator#2978 ms-5 incident: an
# `attempts > 0` root that exhausted its budget on #2273 dispatch-layer
# deaths (never got as far as creating an assignment), with eight dependents
# blocked behind it on an unsatisfiable `after=` — a shape #2756's
# `_reconcile_blocked_after` self-heals on its own the moment the root
# clears, so it must never be named here either.


def test_status_alert_names_the_root_only_not_the_chained_dependents(cli):
    cli("add", REPO, "161")
    state._update_drive_queue_entry_local(
        REPO, 161, state="blocked", attempts=2, deferrals=1,
        last_reason=(
            "drive session died without landing the work (2/2 attempts) — "
            "giving up — no assignment was ever created for this run "
            "(#2273): likely an infrastructure/dispatch-layer failure, not "
            "a code defect"
        ),
    )
    root_key = f"{REPO}#161"
    for issue in range(162, 170):
        cli("add", REPO, str(issue), "--after", "161")
        state._update_drive_queue_entry_local(
            REPO, issue, state="blocked", attempts=0, deferrals=40,
            last_reason=(
                f"pre-req {root_key} is queued but blocked — it will never "
                "satisfy"
            ),
        )

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "alert: (none)" not in result.output
    assert root_key in result.output
    for issue in range(162, 170):
        assert f"{REPO}#{issue}" not in result.output
    assert "coord drive-queue remove" in result.output
    assert "coord drive-queue add" in result.output
    assert "self-heal" in result.output


# ── #3983: a `parked` needs-decomposition root straining a dependent chain ──
#
# The quadraui#2341 incident: a worker parked the row `needs_decomposition`
# (#3931) with `attempts=0`, and 13 other rows sat `waiting` chained behind it
# via `after=`. `status` read `alert: (none)` for ~13h — this root is
# `parked`, not `blocked`, and the dependents are `waiting` (never dispatched,
# so they carry none of #2978's own "pre-req ... it will never satisfy"
# caption), neither of which the earlier #2944/#2978 regressions above cover.

# Composed from `NEEDS_DECOMPOSITION_MARKER` rather than hand-copied — a row
# this test builds must keep matching `is_needs_decomposition_reason` if the
# marker text itself ever changes, the same guarantee the sibling test in
# tests/test_drive_queue.py already has.
_NEEDS_DECOMPOSITION_PARK_REASON = (
    "pre-dispatch refusal on assignment claude-coordinator-2341-x (needs_"
    "decomposition, 13h old) — the worker concluded the issue itself needs "
    "epic decomposition rather than one leg of work; the worker did the "
    "CORRECT thing. Needs the coordinator: decompose the issue into "
    "the proposed sub-issues (posted to the issue — see the worker's own "
    "split proposal) and close or re-scope this one. Once replaced, dispatch "
    "the new sub-issues normally; this row does not auto-resume.\n"
    "   inspect: coord log claude-coordinator-2341-x --machine dellserver\n"
    f"   {NEEDS_DECOMPOSITION_MARKER}"
    " — parking without spending an attempt; needs the coordinator, "
    "not a relaunch — decompose the issue into the proposed sub-issues "
    "(posted to the issue) and close or re-scope this one, then dispatch "
    "the replacements normally."
)


def test_status_alert_fires_for_a_parked_needs_decomposition_root_with_a_chain(cli):
    cli("add", REPO, "2341")
    state._update_drive_queue_entry_local(
        REPO, 2341, state="parked", attempts=0, deferrals=380,
        last_reason=_NEEDS_DECOMPOSITION_PARK_REASON,
    )
    root_key = f"{REPO}#2341"
    for issue in range(3000, 3013):
        cli("add", REPO, str(issue), "--after", "2341")

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "alert: (none)" not in result.output
    assert root_key in result.output
    assert "380 deferrals" in result.output
    assert "13 dependent" in result.output
    # #3983 review: names the CAUSE (#3979's classification) and how long
    # the row has sat this way, not just the bare state/deferral count.
    assert "needs-decomposition" in result.output
    assert ", stuck " in result.output
    # ... and never proposes the one remedy the row's own reason already
    # says a relaunch cannot satisfy — `remove`+`add` would just re-launch
    # the drive straight back into the identical park.
    assert "coord drive-queue remove" not in result.output
    assert "decompose the issue" in result.output

    result_json = cli("status", "--json")
    payload = json.loads(result_json.output)
    assert "remove" not in payload["alert"]["proposed_command"]
    assert payload["alert"]["proposed_command"] == "coord drive-queue list --repo claude-coordinator"


def test_status_alert_fires_for_a_parked_needs_decomposition_root_with_no_dependents(cli):
    """Same root, no chain behind it — still alerts, but the line must not
    claim a blocked chain that does not exist."""
    cli("add", REPO, "2341")
    state._update_drive_queue_entry_local(
        REPO, 2341, state="parked", attempts=0, deferrals=380,
        last_reason=_NEEDS_DECOMPOSITION_PARK_REASON,
    )

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "alert: (none)" not in result.output
    assert f"{REPO}#2341" in result.output
    assert "380 deferrals" in result.output
    assert "needs-decomposition" in result.output
    assert "coord drive-queue remove" not in result.output
    # No chain behind this root — the per-entry "N dependent entries chained
    # behind it will self-heal" note (`describe_unreachable_wait`'s own
    # trailing clause, only added when `dependents` is non-zero) must not
    # appear when there is nothing to self-heal.
    assert "dependent entr" not in result.output
    assert "self-heal" not in result.output


# ── #3983: a tick's own benign "nothing eligible to launch" write must not ──
# mask the #2944/#2978 finding underneath it. The quadraui#2341 incident: the
# 13 dependents above never reach `blocked` (`_resolve_prereqs` treats a
# `parked` pre-req as an ordinary deferral, not the unsatisfiable shape a
# `blocked`/`failed` one gets), so every tick re-wrote step 4's no-remedy
# sentinel over the root's own finding — this is the escalation record a
# real tick persists in that exact shape, built directly rather than via a
# real `tick` invocation (no live tmux/gh boundary to stub for this).


def test_status_alert_survives_a_benign_per_tick_no_remedy_write(cli):
    from coord.drive_queue import (
        QUEUE_ALERT_ISSUE,
        QUEUE_ALERT_NO_REMEDY_COMMAND,
        QUEUE_ALERT_REPO,
        QUEUE_ALERT_STAGE,
    )
    from coord.state import record_drive_escalation

    cli("add", REPO, "2341")
    state._update_drive_queue_entry_local(
        REPO, 2341, state="parked", attempts=0, deferrals=380,
        last_reason=_NEEDS_DECOMPOSITION_PARK_REASON,
    )
    root_key = f"{REPO}#2341"
    for issue in range(3000, 3013):
        cli("add", REPO, str(issue), "--after", "2341")
    record_drive_escalation(
        QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE,
        stage=QUEUE_ALERT_STAGE,
        reason="nothing eligible to launch: considered 13 waiting entries, 3 free slot(s)",
        gate_readings="",
        proposed_command=QUEUE_ALERT_NO_REMEDY_COMMAND,
    )

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "alert: (none)" not in result.output
    assert root_key in result.output
    assert "13 dependent" in result.output


# ── deploy gates (#1757) ─────────────────────────────────────────────────────
#
# The acceptance bar for `--hold-after`.  `merged != live`: a queue that
# launches the next entry the moment the previous one merges fires work that
# depends on a PyPI release / a `coord-serve` restart / a rebuilt binary well
# before any of those exist.  Every test below drives the REAL CLI; the only
# things stubbed remain the two process boundaries the module docstring names,
# plus (here) the `resume_when` probe, which is itself a subprocess.


@pytest.fixture
def probes(monkeypatch):
    """Fake `resume_when` outcomes without spawning a shell.

    Keyed by entry key so a test can hold one gate and pass another. Records
    every invocation so "the tick ran the probe" is assertable, not assumed.
    """

    calls: list[str] = []
    outcomes: dict[str, bool] = {}

    def fake_probe(entry):
        from coord.drive_queue import ProbeResult

        calls.append(entry.resume_when)
        ok = outcomes.get(entry.key, False)
        return ProbeResult(entry.key, ok, "exit 0" if ok else "exit 7: not deployed yet")

    monkeypatch.setattr("coord.commands.drive_queue._run_resume_probe", fake_probe)
    return type("P", (), {"calls": calls, "outcomes": outcomes})()


def _land(seed, issue: int) -> None:
    """Make the board say `issue` merged, the way a finished drive would."""
    seed(
        issues={issue: "closed"},
        assignments=[{"issue_number": issue, "status": "merged"}],
    )


# ── add: flags and validation ────────────────────────────────────────────────


def test_add_hold_after_stores_the_flag_and_reason_and_list_renders_both(cli):
    reason = "release + upgrade ~/.coord-venv on dellserver + restart coord-serve"
    result = cli("add", REPO, "1753", "--hold-after", "--hold-reason", reason)
    assert result.exit_code == 0, result.output

    entry = queued(1753)
    assert entry["hold_after"] == 1
    assert entry["hold_reason"] == reason
    # Armed at enqueue — the gate exists before the entry ever runs.
    assert entry["hold_state"] == "armed"

    listed = cli("list")
    assert listed.exit_code == 0, listed.output
    assert "hold=armed" in listed.output
    assert reason in listed.output


def test_add_stores_the_resume_when_probe(cli):
    probe = "curl -sf http://dellserver:7435/drive-queue"
    assert cli("add", REPO, "1753", "--hold-after", "--resume-when", probe).exit_code == 0
    assert queued(1753)["resume_when"] == probe
    assert probe in cli("list").output


def test_resume_when_without_hold_after_is_a_usage_error_not_a_silent_noop(cli):
    result = cli("add", REPO, "1753", "--resume-when", "true")
    assert result.exit_code != 0
    assert "--resume-when" in result.output
    assert "--hold-after" in result.output
    assert state._list_drive_queue_local() == []


def test_hold_reason_without_hold_after_is_also_refused(cli):
    result = cli("add", REPO, "1753", "--hold-reason", "deploy first")
    assert result.exit_code != 0
    assert state._list_drive_queue_local() == []


def test_re_adding_without_hold_after_withdraws_the_gate(cli):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    assert cli("add", REPO, "1753").exit_code == 0
    entry = queued(1753)
    assert entry["hold_after"] == 0
    assert entry["hold_state"] == ""


# ── add: --scope (#2186) ──────────────────────────────────────────────────────


def test_add_hold_after_defaults_to_entry_scope(cli):
    result = cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    assert result.exit_code == 0, result.output
    assert queued(1753)["hold_scope"] == "entry"
    # The default scope is quiet in `list` — only a non-default one is worth
    # a word (see the fleet-scope test below).
    assert "fleet" not in cli("list").output


def test_add_hold_after_can_declare_fleet_scope(cli):
    result = cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy", "--scope", "fleet",
    )
    assert result.exit_code == 0, result.output
    assert "fleet-wide" in result.output
    assert queued(1753)["hold_scope"] == "fleet"

    listed = cli("list")
    assert listed.exit_code == 0, listed.output
    assert "scope=fleet" in listed.output
    assert "fleet-wide" in listed.output


def test_readd_without_repeating_scope_fleet_warns_of_the_downgrade(cli):
    """A silent narrowing of an already-fleet-scoped gate must not be
    silent (review non-blocking finding on #2186): re-adding #1753 with
    `--hold-after` but no `--scope fleet` writes `hold_scope=entry` again
    (fail-closed to the narrower scope is correct), but the operator gets a
    warning rather than discovering the downgrade later."""
    first = cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy", "--scope", "fleet",
    )
    assert first.exit_code == 0, first.output
    assert queued(1753)["hold_scope"] == "fleet"

    second = cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    assert second.exit_code == 0, second.output
    assert queued(1753)["hold_scope"] == "entry"
    assert "warning" in second.output
    assert "fleet" in second.output


def test_readd_repeating_scope_fleet_does_not_warn(cli):
    first = cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy", "--scope", "fleet",
    )
    assert first.exit_code == 0, first.output

    second = cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy", "--scope", "fleet",
    )
    assert second.exit_code == 0, second.output
    assert queued(1753)["hold_scope"] == "fleet"
    assert "warning" not in second.output


def test_first_add_with_default_scope_does_not_warn(cli):
    result = cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    assert result.exit_code == 0, result.output
    assert "warning" not in result.output


def test_scope_fleet_without_hold_after_is_refused(cli):
    result = cli("add", REPO, "1753", "--scope", "fleet")
    assert result.exit_code != 0
    assert "--hold-after" in result.output
    assert state._list_drive_queue_local() == []


def test_scope_rejects_a_value_other_than_entry_or_fleet(cli):
    result = cli(
        "add", REPO, "1753", "--hold-after", "--hold-reason", "d", "--scope", "queue",
    )
    assert result.exit_code != 0
    assert state._list_drive_queue_local() == []


# ── tick: the gate fires, and #2186 scopes what it blocks ────────────────────


def test_2186_a_fired_gate_does_not_block_an_unrelated_eligible_entry(
    cli, seed, launches
):
    """THE #2186 acceptance test: default scope is `entry`, not `fleet`.

    Free capacity, a fully eligible #1754 that has NO `--after` relationship
    to #1753 — it launches in the same tick, even though #1753's gate just
    fired. This is the exact incident: one issue's deploy dependency must not
    idle the rest of the fleet.
    """
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "restart coord-serve")
    cli("add", REPO, "1754")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    seed(
        issues={1753: "closed", 1754: "open"},
        assignments=[{"issue_number": 1753, "status": "merged"}],
    )

    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    assert "1754" in " ".join(launches[0])
    assert queued(1753)["state"] == "done"
    assert queued(1753)["hold_state"] == "fired"
    assert queued(1753)["hold_scope"] == "entry"
    assert queued(1754)["state"] == "running"

    # The gate fired, but scoped — no fleet-wide "QUEUE HELD" alert.
    alert = state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
    assert alert is None
    assert state._get_drive_escalation_local(REPO, 1753) is None


def test_a_fired_gate_still_blocks_its_own_after_dependent(cli, seed, launches):
    """The other half of #2186: scoping the hold must not remove it."""
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "restart coord-serve")
    cli("add", REPO, "1754", "--after", "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    seed(
        issues={1753: "closed", 1754: "open"},
        assignments=[{"issue_number": 1753, "status": "merged"}],
    )

    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    assert launches == []
    assert queued(1753)["state"] == "done"
    assert queued(1753)["hold_state"] == "fired"
    # #1754 WAS touched — deferred, with a live reason, not silently frozen.
    assert queued(1754)["state"] == "waiting"
    assert queued(1754)["deferrals"] == 1
    assert "restart coord-serve" in queued(1754)["last_reason"]

    # Deferring #1754 is not itself the fleet-wide "QUEUE HELD" alert — it IS
    # the queue's ordinary "nothing eligible" alert, since #1754 is the only
    # entry left waiting.
    alert = state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
    assert alert is not None
    assert "restart coord-serve" in alert["gate_readings"]


def test_a_fleet_scoped_gate_launches_nothing_even_with_an_eligible_successor(
    cli, seed, launches
):
    """The pre-#2186 whole-queue stop, preserved for an explicit --scope=fleet."""
    cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "restart coord-serve", "--scope", "fleet",
    )
    cli("add", REPO, "1754")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    seed(
        issues={1753: "closed", 1754: "open"},
        assignments=[{"issue_number": 1753, "status": "merged"}],
    )

    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    assert launches == []
    assert queued(1753)["state"] == "done"
    assert queued(1753)["hold_state"] == "fired"
    assert queued(1753)["hold_scope"] == "fleet"
    # 1754 was NOT touched — not launched, not deferred, not blocked.
    assert queued(1754)["state"] == "waiting"
    assert queued(1754)["deferrals"] == 0

    # Exactly one alert, and it carries the operator's own reason verbatim.
    alert = state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
    assert alert is not None
    assert "restart coord-serve" in alert["reason"]
    assert "resume" in alert["proposed_command"]
    assert state._get_drive_escalation_local(REPO, 1753) is None


def test_a_hold_does_not_decay_across_ticks(cli, seed, launches):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    cli("add", REPO, "1754", "--after", "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    seed(
        issues={1753: "closed", 1754: "open"},
        assignments=[{"issue_number": 1753, "status": "merged"}],
    )

    for _ in range(3):
        assert cli("tick").exit_code == 0
    assert launches == []
    assert queued(1753)["hold_state"] == "fired"


def test_status_reports_the_hold_and_its_reason(cli, seed, launches):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "restart coord-serve")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    _land(seed, 1753)
    cli("tick")

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "HELD" in result.output
    assert "restart coord-serve" in result.output
    assert "coord drive-queue resume" in result.output

    payload = json.loads(cli("status", "--json").output)
    assert [h["key"] for h in payload["held"]] == [f"{REPO}#1753"]


def test_status_names_a_roll_pending_hold_past_the_4564_threshold(cli, seed):
    """#4564: `v0.5.1011 nightly-window` held every launch for 3653s/19
    ticks with `coord drive-queue status` saying nothing past its routine
    `roll pending: ...` line — no holder named, no sense that this had gone
    on long enough to be an incident. Past the threshold, `status` now
    says so outright, by name."""
    from coord.commands import drive_queue as drive_queue_cmd
    from coord.drive_queue import ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS, RollPending

    cli("add", REPO, "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    drive_queue_cmd.write_roll_pending(
        RollPending(
            target_version="0.5.1011",
            set_at=time.time() - ROLL_PENDING_HOLD_ALERT_AFTER_SECONDS - 1.0,
            reason="nightly-window",
        )
    )

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "launch held: roll pending: v0.5.1011" in result.output
    assert f"{REPO}#1753" in result.output
    assert "held for" in result.output

    payload = json.loads(cli("status", "--json").output)
    assert payload["roll_pending_hold"] is not None
    assert f"{REPO}#1753" in payload["roll_pending_hold"]


def test_status_says_nothing_extra_for_a_fresh_roll_pending_hold(cli, seed):
    """Below the #4564 threshold, `status` keeps the pre-#4564, non-alarming
    rendering — `RollPending`'s own "must never read as broken" rule for a
    hold that has not yet gone on long enough to be one."""
    from coord.commands import drive_queue as drive_queue_cmd
    from coord.drive_queue import RollPending

    cli("add", REPO, "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    drive_queue_cmd.write_roll_pending(
        RollPending(target_version="0.5.1011", set_at=time.time(), reason="nightly-window")
    )

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "roll pending: v0.5.1011" in result.output
    assert "launch held" not in result.output

    payload = json.loads(cli("status", "--json").output)
    assert payload["roll_pending_hold"] is None


# ── resume ───────────────────────────────────────────────────────────────────


def test_resume_clears_the_hold_and_the_very_next_tick_launches(
    cli, seed, launches
):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    cli("add", REPO, "1754", "--after", "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    seed(
        issues={1753: "closed", 1754: "open"},
        assignments=[{"issue_number": 1753, "status": "merged"}],
    )
    cli("tick")
    assert launches == []

    released = cli("resume")
    assert released.exit_code == 0, released.output
    assert f"{REPO}#1753" in released.output
    assert queued(1753)["hold_state"] == "released"
    # The entry stays in the queue as history — the RELEASE is what unblocks.
    assert queued(1753)["state"] == "done"

    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert "1754" in " ".join(launches[0])


def test_resume_with_nothing_held_exits_non_zero(cli):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    result = cli("resume")
    assert result.exit_code != 0
    assert "no deploy gate" in result.output
    # An armed-but-unfired gate is untouched — resume must not disarm it.
    assert queued(1753)["hold_state"] == "armed"


def test_resume_can_name_one_entry(cli, seed, launches):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    _land(seed, 1753)
    cli("tick")

    assert cli("resume", REPO, "9999").exit_code != 0
    assert queued(1753)["hold_state"] == "fired"
    assert cli("resume", REPO, "1753").exit_code == 0
    assert queued(1753)["hold_state"] == "released"


# ── --resume-when auto-release ───────────────────────────────────────────────


def test_a_failing_probe_keeps_the_gate_held_with_a_rising_attempt_count(
    cli, seed, launches, probes
):
    cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy",
        "--resume-when", "curl -sf http://dellserver:7435/drive-queue",
    )
    cli("add", REPO, "1754", "--after", "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    seed(
        issues={1753: "closed", 1754: "open"},
        assignments=[{"issue_number": 1753, "status": "merged"}],
    )

    # Tick 1 FIRES the gate; per the design the probe does not run yet.
    cli("tick")
    assert probes.calls == []
    assert queued(1753)["hold_probes"] == 0

    for expected in (1, 2, 3):
        assert cli("tick").exit_code == 0
        assert queued(1753)["hold_probes"] == expected
        # #2186: the gate is entry-scoped by default, so the queue-level
        # alert is the ordinary "nothing eligible" one raised by #1754's own
        # deferral (the only entry left waiting) — not a fleet-wide
        # `QUEUE HELD`. Either way it carries the rising attempt count.
        alert = state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
        assert f"attempt {expected} failed" in alert["gate_readings"]
        assert f"attempt {expected} failed" in queued(1754)["last_reason"]

    assert launches == []
    assert len(probes.calls) == 3
    # #2186: #1754 was re-evaluated (and its reason re-written) EVERY tick —
    # the fix for the incident's stale, hours-old `last:` text.
    assert queued(1754)["deferrals"] >= 3
    assert "failed 3×" in cli("status").output


def test_a_passing_probe_releases_and_launches_in_the_same_tick(
    cli, seed, launches, probes
):
    cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy",
        "--resume-when", "curl -sf http://dellserver:7435/drive-queue",
    )
    cli("add", REPO, "1754", "--after", "1753")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    seed(
        issues={1753: "closed", 1754: "open"},
        assignments=[{"issue_number": 1753, "status": "merged"}],
    )
    cli("tick")               # fires
    assert launches == []

    probes.outcomes[f"{REPO}#1753"] = True
    result = cli("tick")      # probes, releases, AND launches — one tick
    assert result.exit_code == 0, result.output
    assert queued(1753)["hold_state"] == "released"
    assert "1754" in " ".join(launches[0])
    # The HELD alert must not survive the release.
    assert state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE) is None


def test_a_cleared_cordon_drops_its_stale_queue_alert(cli, seed, launches, monkeypatch):
    """#2381: a cordon alert must not outlive the cordon.

    The clear-on-resolve path used to be gated on `any(h.outcome ==
    "released" for h in plan.holds)` — the deploy-gate-hold case only — so a
    cordon (which raises `plan.alert` but never touches `plan.holds`) left
    its escalation record behind forever once it lifted: `status` (and
    anything reading the same record — the `decisions` report, the TUI)
    kept reporting "cordoned: draining" long after the fleet had rolled and
    resumed real work.
    """
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1650: "open"})
    cli("add", REPO, "1650")

    monkeypatch.setattr(drive_queue_cmd, "_local_host_id", lambda: "testhost")
    monkeypatch.setattr(
        drive_queue_cmd, "_fetch_cordons",
        lambda: {"testhost": "cordoned: draining for v0.9.9"},
    )
    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert launches == []
    alert = state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
    assert alert is not None and "cordoned" in alert["reason"]

    # The cordon lifts; nothing else about the queue changed.
    monkeypatch.setattr(drive_queue_cmd, "_fetch_cordons", lambda: {})
    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert launches and "1650" in " ".join(launches[0])
    assert state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE) is None


def test_status_shows_how_long_a_persistent_cordon_alert_has_held(
    cli, seed, launches, monkeypatch
):
    """#3413: a cordon alert that survives several ticks unbroken must say
    so — presenting the stored reason bare, with no age at all, is what let
    a cleared cordon's alert read as current for ~20 minutes after the real
    cordon had lifted (nothing distinguished "just noticed" from "been true
    the whole time"). Two ticks that both still see the SAME cordon must
    report an age that reflects the FIRST tick, not the most recent one.
    """
    from coord.commands import drive_queue as drive_queue_cmd

    seed(issues={1650: "open"})
    cli("add", REPO, "1650")

    monkeypatch.setattr(drive_queue_cmd, "_local_host_id", lambda: "testhost")
    monkeypatch.setattr(
        drive_queue_cmd, "_fetch_cordons",
        lambda: {"testhost": "cordoned: draining for v0.9.9"},
    )
    result = cli("tick")
    assert result.exit_code == 0, result.output
    assert launches == []

    time.sleep(0.05)
    result = cli("tick")  # same cordon, second tick — a renewal, not new
    assert result.exit_code == 0, result.output
    assert launches == []

    status_json = json.loads(cli("status", "--json").output)
    assert status_json["alert"] is not None
    assert status_json["alert_age_seconds"] is not None
    # Measured from the FIRST tick's `created_at`, not reset by the second.
    assert status_json["alert_age_seconds"] >= 0.05

    text = cli("status").output
    assert "alert:" in text
    assert "held" in text and "straight" in text


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="_run_resume_probe's timeout kill goes through os.killpg/getpgid + "
    "signal.SIGKILL (coord/commands/drive_queue.py) — process-group reaping "
    "is POSIX-only until Job Objects land, owned by #1163, not this issue",
)
def test_a_hanging_probe_is_killed_and_treated_as_a_failure(cli, seed, launches):
    """The REAL `_run_resume_probe`, against a command that never returns.

    A wedged probe must not wedge the tick — a tick that stops ticking is
    indistinguishable from a queue with nothing to do.
    """
    import time as _time

    from coord.commands import drive_queue as dq

    cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy",
        "--resume-when", "sleep 120",
    )
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    _land(seed, 1753)
    cli("tick")  # fires

    original = dq.RESUME_PROBE_TIMEOUT_SECONDS
    dq.RESUME_PROBE_TIMEOUT_SECONDS = 0.4
    try:
        started = _time.monotonic()
        result = cli("tick")
        elapsed = _time.monotonic() - started
    finally:
        dq.RESUME_PROBE_TIMEOUT_SECONDS = original

    assert result.exit_code == 0, result.output
    assert elapsed < 20.0, "the probe timeout did not bound the tick"
    assert queued(1753)["hold_state"] == "fired"
    assert queued(1753)["hold_probes"] == 1
    assert launches == []


def test_dry_run_does_not_run_the_probe(cli, seed, launches, probes):
    cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy", "--resume-when", "true",
    )
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    _land(seed, 1753)
    cli("tick")

    result = cli("tick", "--dry-run")
    assert result.exit_code == 0, result.output
    assert probes.calls == []
    assert "--dry-run" in result.output


# ── apply-verdict gate (#3236) ────────────────────────────────────────────────
#
# "merged is not applied": the drive-queue's --hold-after primitive, extended
# with an OBSERVED apply verdict so `coord gates`/`list`/`status` can tell
# merged-not-applied apart from applied apart from apply-failed — and a
# destroy/replace terraform plan is refused --resume-when outright, no
# exceptions.


def test_add_refuses_resume_when_with_a_manually_declared_destructive_plan(cli):
    result = cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy",
        "--terraform-destructive", "--resume-when", "true",
    )
    assert result.exit_code != 0
    assert "resume-when" in result.output
    assert "destructive" in result.output.lower()


def test_add_stores_the_destructive_flag_and_list_renders_it(cli):
    result = cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy", "--terraform-destructive",
    )
    assert result.exit_code == 0, result.output
    assert queued(1753)["plan_destructive"] == 1

    listed = cli("list")
    assert listed.exit_code == 0, listed.output
    assert "DESTRUCTIVE" in listed.output
    assert "apply-verdict" in listed.output


def test_add_refuses_resume_when_with_a_destructive_plan_json(cli, tmp_path):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps({
        "resource_changes": [{"change": {"actions": ["delete"]}}]
    }))
    result = cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy",
        "--terraform-plan-json", str(plan_path),
        "--resume-when", "true",
    )
    assert result.exit_code != 0
    assert "resume-when" in result.output
    assert queued(1753) is None  # refused before the write


def test_add_accepts_resume_when_with_a_purely_additive_plan_json(cli, tmp_path):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps({
        "resource_changes": [{"change": {"actions": ["create"]}}]
    }))
    result = cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy",
        "--terraform-plan-json", str(plan_path), "--resume-when", "true",
    )
    assert result.exit_code == 0, result.output
    assert queued(1753)["plan_destructive"] == 0
    assert queued(1753)["resume_when"] == "true"


def test_a_destructive_gate_ignores_a_passing_resume_when_probe(
    cli, seed, launches, probes
):
    """THE #3236 acceptance test, driven through the real tick: a
    destructive gate must stay held even though its probe reports success —
    contrast with the ordinary `--resume-when` auto-release tests above,
    which DO launch on the very same probe outcome."""
    key = f"{REPO}#1753"
    cli(
        "add", REPO, "1753",
        "--hold-after", "--hold-reason", "deploy", "--terraform-destructive",
    )
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    _land(seed, 1753)
    probes.outcomes[key] = True

    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    entry = queued(1753)
    assert entry["state"] == "done"
    assert entry["hold_state"] == "fired"
    # The probe was never even run for a destructive entry.
    assert probes.calls == []


def test_apply_verdict_applied_records_and_releases_the_gate(cli, seed, launches):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    _land(seed, 1753)
    cli("tick")
    assert queued(1753)["hold_state"] == "fired"

    result = cli("apply-verdict", REPO, "1753", "--applied", "--reason", "clean run")
    assert result.exit_code == 0, result.output
    entry = queued(1753)
    assert entry["apply_verdict"] == "applied"
    assert entry["apply_verdict_reason"] == "clean run"
    assert entry["apply_verdict_at"] is not None
    assert entry["hold_state"] == "released"


def test_apply_verdict_apply_failed_records_but_does_not_release(cli, seed, launches):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    _land(seed, 1753)
    cli("tick")

    result = cli(
        "apply-verdict", REPO, "1753", "--apply-failed", "--reason", "state locked"
    )
    assert result.exit_code == 0, result.output
    entry = queued(1753)
    assert entry["apply_verdict"] == "apply_failed"
    assert entry["apply_verdict_reason"] == "state locked"
    # The gate stays held — a failed apply is not a deploy.
    assert entry["hold_state"] == "fired"

    # And the queue really does stay held: the dependent does not launch.
    cli("add", REPO, "1754", "--after", "1753")
    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    assert launches == []


def test_apply_verdict_requires_a_verdict_flag(cli):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    result = cli("apply-verdict", REPO, "1753")
    assert result.exit_code != 0
    assert "--applied" in result.output


def test_apply_verdict_refuses_an_entry_with_no_gate_declared(cli):
    cli("add", REPO, "1753")
    result = cli("apply-verdict", REPO, "1753", "--applied")
    assert result.exit_code != 0
    assert "no deploy gate" in result.output


def test_apply_verdict_refuses_an_entry_not_in_the_queue(cli):
    result = cli("apply-verdict", REPO, "9999", "--applied")
    assert result.exit_code != 0
    assert "not in the drive queue" in result.output


def test_status_reports_merged_not_applied_before_any_verdict(cli, seed, launches):
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    state._update_drive_queue_entry_local(REPO, 1753, state="running")
    _land(seed, 1753)
    cli("tick")

    result = cli("status")
    assert result.exit_code == 0, result.output
    assert "merged, not yet applied" in result.output


# ── the gate never doubles up with the escalation path ───────────────────────


def test_a_hold_after_entry_that_ends_blocked_raises_no_second_alert(
    cli, seed, launches
):
    """`blocked` already stops the queue — two alerts for one condition is
    how an alert channel gets muted."""
    cli("add", REPO, "1753", "--hold-after", "--hold-reason", "deploy")
    state._update_drive_queue_entry_local(
        REPO, 1753, state="running", attempts=1
    )
    # Board says: no session, no merge, no active work → the drive died.
    seed(issues={1753: "open"})

    result = cli("tick", "--max-parallel", "1")
    assert result.exit_code == 0, result.output
    entry = queued(1753)
    assert entry["state"] == "blocked"
    # The gate never fired: it fires on `done` only.
    assert entry["hold_state"] == "armed"

    # The per-issue escalation exists…
    assert state._get_drive_escalation_local(REPO, 1753) is not None
    # …and the queue-level record is the ordinary stall line, not a HELD one.
    alert = state._get_drive_escalation_local(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
    assert alert is None or "HELD" not in alert["reason"]


# ── #2235 Phase 0: the stall log ─────────────────────────────────────────────
#
# 2026-08-14's triage found seven blocked/parked entries and, in FIVE of them,
# a stated block reason that named a symptom rather than the cause. That
# finding gates Phase 1's entire scope, and it was reconstructed by hand from
# one morning. These tests pin the recorder that measures it continuously.
#
# The recorder is instrumentation and nothing else: every assertion below that
# checks queue state (`attempts`, `state`, escalations) is there to prove the
# log changed no decision, which is Phase 0's hard constraint.


def test_an_entry_that_reaches_blocked_lands_in_the_stall_log(
    cli, seed, launches, block_log, coord_db
):
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _die_and_relaunch(cli, coord_db, 1762)  # attempt 1: dies, relaunches —
    # neither `waiting` nor `running` is a STALL_STATE, so this adds no
    # block-log record of its own (see `coord.block_log.STALL_STATES`).
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)

    result = cli("tick")  # attempt 2: dies again, exhausted -> blocked
    assert result.exit_code == 0, result.output
    assert queued(1762)["state"] == "blocked"

    records = block_log_records(block_log)
    assert [r["event"] for r in records] == ["enter"]
    assert records[0]["key"] == f"{REPO}#1762"
    assert records[0]["state"] == "blocked"
    # Verbatim: the comparison against what the release later reveals IS the
    # measurement, so the reason must not be normalised on the way in.
    assert records[0]["stated_reason"]
    assert records[0]["true_cause"] == ""


def test_a_parked_entry_and_its_own_release_are_both_recorded(
    cli, seed, launches, coord_db, block_log
):
    """One episode, two records — the #1891 shape, start to finish.

    This is the category #2235 predicts is already handled by mechanism (the
    park costs no attempt and releases itself), so the log has to be able to
    show it costing zero interventions rather than merely not complaining.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _seed_ci_pending_merge_row(coord_db, 1762)
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")
    assert queued(1762)["state"] == "parked"

    coord_db.execute(
        "UPDATE merge_queue SET error = NULL WHERE issue_number = ?", (1762,)
    )
    coord_db.commit()
    cli("tick")
    assert queued(1762)["state"] == "running"

    records = block_log_records(block_log)
    assert [r["event"] for r in records] == ["enter", "resolve"]
    assert records[0]["state"] == "parked"
    assert records[1]["human_acted"] is False
    assert records[1]["resolution"] == "auto_resumed"
    assert "ci-reported" in records[1]["true_cause"]


def test_removing_a_blocked_entry_is_recorded_as_a_human_intervention(
    cli, seed, launches, block_log
):
    """`remove && add` is the documented one-key fix, so it IS the metric.

    #2235's success measure is interventions per night; without this record
    the only interventions the log could ever see are the ones the queue
    performed on itself, and the number would trend to zero by omission.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    state._update_drive_queue_entry_local(
        REPO, 1762, state="blocked", attempts=2, last_reason="advisory — 0 commits"
    )

    result = cli("remove", REPO, "1762")
    assert result.exit_code == 0, result.output

    records = block_log_records(block_log)
    assert [r["event"] for r in records] == ["resolve"]
    assert records[0]["human_acted"] is True
    assert records[0]["source"] == "operator"
    assert records[0]["stated_reason"] == "advisory — 0 commits"


def test_removing_a_healthy_entry_is_not_counted_as_an_intervention(
    cli, seed, launches, block_log
):
    """Housekeeping is not a rescue.

    Counting every `remove` would inflate the one number the plan wants to
    watch fall, and an inflated baseline makes any later improvement
    unfalsifiable.
    """
    cli("add", REPO, "1762")
    result = cli("remove", REPO, "1762")
    assert result.exit_code == 0, result.output
    assert block_log_records(block_log) == []


def test_a_launch_that_never_reaches_tmux_is_recorded_too(
    cli, seed, launches, block_log
):
    """stick-demo#1's row: "dispatch failed", blocked OUTSIDE the tick plan."""
    launches.outcome = {"returncode": 1, "stderr": "agent repo list frozen"}
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    state._update_drive_queue_entry_local(REPO, 1762, attempts=DEFAULT_MAX_ATTEMPTS - 1)

    result = cli("tick")
    assert result.exit_code != 0  # the branch re-raises, as it always has
    assert queued(1762)["state"] == "blocked"

    records = block_log_records(block_log)
    assert [r["event"] for r in records] == ["enter"]
    assert records[0]["outcome"] == "launch_failed"
    assert "agent repo list frozen" in records[0]["stated_reason"]
    # The recomputed post-write count, not the stale pre-tick snapshot.
    assert records[0]["attempts"] == DEFAULT_MAX_ATTEMPTS


def test_a_quiet_tick_writes_nothing_to_the_stall_log(cli, seed, launches, block_log):
    """A log that grows on healthy ticks is a log nobody reads by week two."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    assert queued(1762)["state"] == "running"
    assert block_log_records(block_log) == []


def test_the_stall_log_changes_no_queue_decision(
    cli, seed, launches, block_log, monkeypatch, coord_db
):
    """Phase 0's hard constraint, asserted directly.

    An unwritable log must cost the measurement and nothing else — the tick
    still blocks the entry, still spends exactly the attempts it would have,
    and still escalates.
    """
    # A path whose parent is a regular file: every filesystem call blows up.
    wall = block_log.parent / "wall"
    wall.write_text("x")
    monkeypatch.setenv("COORD_BLOCK_LOG", str(wall / "log.jsonl"))

    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _die_and_relaunch(cli, coord_db, 1762)  # attempt 1: dies, relaunches
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)

    result = cli("tick")  # attempt 2: dies again, exhausted -> blocked
    assert result.exit_code == 0, result.output
    entry = queued(1762)
    assert entry["state"] == "blocked"
    assert entry["attempts"] == 2
    assert state._get_drive_escalation_local(REPO, 1762) is not None


def test_block_log_reports_the_stated_reason_beside_the_true_cause(
    cli, seed, launches, coord_db, block_log
):
    """The report's whole job: put the two columns next to each other."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    cli("tick")
    _seed_ci_pending_merge_row(coord_db, 1762)
    _backdate(1762, DRIVE_STARTUP_GRACE_SECONDS + 60)
    cli("tick")
    coord_db.execute(
        "UPDATE merge_queue SET error = NULL WHERE issue_number = ?", (1762,)
    )
    coord_db.commit()
    cli("tick")

    result = cli("block-log")
    assert result.exit_code == 0, result.output
    assert f"{REPO}#1762" in result.output
    assert "stated:" in result.output
    assert "cause:" in result.output
    # The pair that only means anything together.
    assert "0 needed a human" in result.output
    assert "0 still stalled" in result.output


def test_block_log_json_carries_the_summary_and_every_episode(
    cli, seed, launches, block_log
):
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    state._update_drive_queue_entry_local(
        REPO, 1762, state="blocked", attempts=2, last_reason="stale test verdict"
    )
    cli("remove", REPO, "1762")

    result = cli("block-log", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["summary"]["human_acted"] == 0  # no `enter` was ever logged…
    assert payload["episodes"] == []  # …so the orphan `resolve` is dropped
    assert payload["days"] == 14.0


def test_block_log_on_an_empty_log_says_so_rather_than_printing_nothing(
    cli, block_log
):
    result = cli("block-log")
    assert result.exit_code == 0, result.output
    assert "no stalls recorded" in result.output


# ── #2540: `log-intervention` — the human-acted count's blind spot ──────────
#
# #2235's `human_acted` only ever recognised the drive-queue command surface
# itself (`remove`, a Gate-A sign-off). Real recovery routinely happens
# outside it entirely — a manual git rebase, a direct `coord test`/`coord
# merge --only`/`coord pr`/`coord fix`, a `systemctl`/`coord agent update` —
# none of which this process ever sees. These tests drive the explicit,
# lightweight logging command #2540 added for exactly that gap, through the
# real CLI end to end.


def _seed_enter(repo: str, issue: int, *, reason: str) -> None:
    """Write a bare #2235 `enter` record directly — the tick's own write path
    this suite otherwise exercises through a full `tick` run, skipped here
    because these tests are about `log-intervention`'s folding logic, not
    about how an entry comes to be blocked in the first place."""
    from coord import block_log as bl

    bl.record(
        [
            bl.enter_event(
                QueueEntry(repo=repo, issue=issue, state=STATE_BLOCKED),
                state=STATE_BLOCKED,
                reason=reason,
            )
        ]
    )


def test_log_intervention_warns_when_the_key_has_no_recorded_stall(cli, block_log):
    result = cli("log-intervention", REPO, "1762", "--category", "git-recovery")
    assert result.exit_code == 0, result.output
    assert "no recorded stall" in result.output
    # Still written — append-only, never silently dropped — just unattached.
    records = block_log_records(block_log)
    assert [r["event"] for r in records] == ["intervention"]
    assert records[0]["category"] == "git-recovery"


def test_log_intervention_flips_a_still_open_episode_to_human_acted(
    cli, block_log
):
    _seed_enter(REPO, 1762, reason="stale test verdict")

    result = cli(
        "log-intervention", REPO, "1762",
        "--category", "cli-recheck", "--note", "ran coord merge --only by hand",
    )
    assert result.exit_code == 0, result.output
    assert "cli-recheck" in result.output

    payload = json.loads(cli("block-log", "--json").output)
    (episode,) = payload["episodes"]
    assert episode["resolved"] is False
    assert episode["human_acted"] is True
    assert episode["intervention_categories"] == ["cli-recheck"]

    rendered = cli("block-log").output
    assert "STILL STALLED" in rendered
    assert "intervened: cli-recheck" in rendered


def test_log_intervention_survives_the_episode_auto_resolving_afterward(
    cli, block_log
):
    """The #2540 repro: an operator's manual fix lets the entry auto-release
    (a `2230`-style gate re-clear, say) — the mechanism the resolve record
    names must not blank out the human's own contribution."""
    from coord import block_log as bl

    _seed_enter(REPO, 1762, reason="checks_failed")
    cli(
        "log-intervention", REPO, "1762",
        "--category", "git-recovery", "--note", "resolved conflict, force-pushed",
    )
    bl.record(
        [
            bl.merge_only_fallback_event(
                QueueEntry(repo=REPO, issue=1762, state=STATE_BLOCKED),
                reason="(#2230) gate cleared",
            )
        ]
    )

    payload = json.loads(cli("block-log", "--json").output)
    (episode,) = payload["episodes"]
    assert episode["resolved"] is True
    assert episode["human_acted"] is True
    assert episode["intervention_categories"] == ["git-recovery"]
    # The mechanism's own account is untouched — #2540 adds a claim, it does
    # not overwrite the one the auto resolution already made.
    assert episode["true_cause"].startswith("gate-cleared-after-giveup")

    stats = payload["summary"]
    assert stats["human_acted"] == 1
    assert stats["human_acted_logged"] == 1

    rendered = cli("block-log").output
    assert "HUMAN" in rendered
    assert "logged: git-recovery" in rendered


def test_log_intervention_attaches_to_the_most_recent_episode_when_already_closed(
    cli, block_log
):
    """Logged minutes after the fix already landed — the common real-world
    order from #2540's own repro (fix by hand, THEN type the log line)."""
    from coord import block_log as bl

    _seed_enter(REPO, 1762, reason="checks_failed")
    bl.record(
        [
            bl.merge_only_fallback_event(
                QueueEntry(repo=REPO, issue=1762, state=STATE_BLOCKED),
                reason="(#2230) gate cleared",
            )
        ]
    )
    result = cli("log-intervention", REPO, "1762", "--category", "infra")
    assert result.exit_code == 0, result.output
    assert "no recorded stall" not in result.output

    payload = json.loads(cli("block-log", "--json").output)
    (episode,) = payload["episodes"]
    assert episode["resolved"] is True
    assert episode["human_acted"] is True
    assert episode["intervention_categories"] == ["infra"]


def test_log_intervention_reports_failure_when_the_write_does_not_land(
    cli, block_log
):
    """The #2540 review finding, reproduced directly: a failed append (full
    disk / read-only $HOME / etc.) must NOT print "logged" on the strength of
    "did not raise" alone — that is the exact "unconfirmed success" shape
    epic #2096's checklist forbids, and it is the worst possible failure mode
    for a command whose whole job is giving an operator a durable paper
    trail. Simulated here by chmod'ing the log file read-only, the same
    reproduction the reviewer used."""
    _seed_enter(REPO, 1762, reason="checks_failed")
    before = block_log_records(block_log)
    assert [r["event"] for r in before] == ["enter"]

    block_log.chmod(0o444)
    try:
        result = cli(
            "log-intervention", REPO, "1762",
            "--category", "infra", "--note", "should not land",
        )
    finally:
        block_log.chmod(0o644)

    assert result.exit_code != 0, result.output
    assert "failed to log intervention" in result.output
    assert "logged a " not in result.output
    assert "logged, but" not in result.output

    # The append genuinely did not happen — no false record left behind.
    after = block_log_records(block_log)
    assert [r["event"] for r in after] == ["enter"]


# ── #2276 Phase 1: the read-only diagnostician, end to end ───────────────────
#
# Phase 0's `block-log` above shows what the queue SAID. These drive
# `coord drive-queue diagnose` — the real Click command, the real sqlite
# board, the real block log — and assert on the rendered diagnosis.
#
# The stubbed boundary is `gh` and the live gate report, i.e. "the world",
# per this file's opening note. Every stub RECORDS its verb, so the
# zero-mutation test can assert that not one write verb was reached.


class _Check:
    def __init__(self, name: str, conclusion, status: str = "completed") -> None:
        self.name = name
        self.conclusion = conclusion
        self.status = status


class _Gate:
    def __init__(self, gate: str, ok: bool, reason=None) -> None:
        self.gate = gate
        self.required = True
        self.ok = ok
        self.reason = reason


class _GateReport:
    """Mirrors the fields of `coord.gates.GateReport` the diagnostician reads.

    `rows` is the per-assignment list: empty ONLY when the board held no
    assignment at all for the issue, which is the positive "never dispatched"
    reading `coord.queue_diagnose.LiveState.no_assignment_ever` is derived
    from. A world with a branch has been dispatched, so it carries a row.
    """

    def __init__(self, branch: str, decisions: list, rows: list | None = None) -> None:
        self.branch = branch
        self.decisions = decisions
        self.rows = [] if rows is None else list(rows)


@pytest.fixture
def gh_world(monkeypatch):
    """Stub every live read the diagnostician makes, recording each verb."""

    world: dict[str, Any] = {
        "pr_state": "OPEN",
        "pr": {"number": 77},
        "mergeable": True,
        "checks": [_Check("test", "success")],
        "gates": [_Gate("merge", True)],
        "branch": "issue-1762",
        # One dispatched work assignment, matching `branch` above. Set to []
        # to model an issue the board has never dispatched anything for.
        "rows": [object()],
        "calls": [],
    }

    def _record(verb: str):
        world["calls"].append(verb)

    monkeypatch.setattr(
        "coord.github_ops.get_pr_state_for_branch",
        lambda repo, branch: (_record("gh pr view --json state"), world["pr_state"])[1],
    )
    monkeypatch.setattr(
        "coord.github_ops.find_pr_for_branch",
        lambda repo, branch: (_record("gh pr list --state open"), world["pr"])[1],
    )
    monkeypatch.setattr(
        "coord.github_ops.check_pr_mergeable",
        lambda repo, number: (_record("gh pr view --json mergeable"), world["mergeable"])[1],
    )
    monkeypatch.setattr(
        "coord.ci_github.GitHubCi.list_checks_for_pr",
        lambda self, repo, number: (_record("gh pr checks"), world["checks"])[1],
    )
    monkeypatch.setattr(
        "coord.gates.build_gate_report",
        lambda *a, **k: (
            _record("coord gates"),
            _GateReport(world["branch"], world["gates"], world["rows"]),
        )[1],
    )
    return world


def _stall(issue: int, reason: str, block_log_path: Path, attempts: int = 2) -> None:
    """Put a real row in `blocked` and open its Phase-0 episode."""
    from coord import block_log as bl

    state._update_drive_queue_entry_local(
        REPO, issue, state="blocked", attempts=attempts, last_reason=reason
    )
    bl.record(
        [
            {
                "event": bl.EVENT_ENTER,
                "ts": time.time() - 3600,
                "key": f"{REPO}#{issue}",
                "state": "blocked",
                "stated_reason": reason,
                "true_cause": "",
                "human_acted": None,
            }
        ],
        path=block_log_path,
    )


def test_diagnose_contradicts_the_reason_the_queue_stated(
    cli, seed, block_log, gh_world
):
    """#2235's own row, driven end to end.

    The queue says "stale test verdict". GitHub says the branch is
    conflicting. The rendered diagnosis has to say so, out loud, rather than
    quietly agreeing with the queue.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "merge blocked: stale test verdict (2/2 attempts)", block_log)
    gh_world["mergeable"] = False

    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert f"{REPO}#1762 [blocked]" in result.output
    assert "stated: merge blocked: stale test verdict (2/2 attempts)" in result.output
    assert "cause:  merge-conflict (confidence high)" in result.output
    assert "CONTRADICTS the stated reason" in result.output
    # The evidence each conclusion rests on, named.
    assert "gh pr view #77: state=OPEN mergeable=NO" in result.output
    assert "1 contradicted the stated reason" in result.output
    assert "nothing was mutated" in result.output


def test_diagnose_says_unknown_rather_than_guessing_when_the_probes_fail(
    cli, seed, block_log, gh_world, monkeypatch
):
    """`unknown` is a first-class verdict with no penalty attached (#2276)."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "blocked: CI red, 2/2 attempts", block_log)

    def boom(*a, **k):
        raise RuntimeError("gh: could not resolve host github.com")

    monkeypatch.setattr("coord.github_ops.get_pr_state_for_branch", boom)
    monkeypatch.setattr("coord.gates.build_gate_report", boom)

    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert "cause:  unknown (confidence none)" in result.output
    assert "unknown is a verdict, not a failure" in result.output
    assert "CONTRADICTS" not in result.output
    assert "1 abstained (unknown)" in result.output


def test_the_diagnosis_lands_on_the_episode_the_block_log_reports(
    cli, seed, block_log, gh_world
):
    """The acceptance criterion, literally: `true_cause` where it used to read
    `(unresolved)`."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "blocked: CI red, 2/2 attempts", block_log)

    before = json.loads(cli("block-log", "--json").output)
    assert before["episodes"][0]["true_cause"] == ""
    assert before["summary"]["by_cause"] == {"(unresolved)": 1}

    assert cli("diagnose").exit_code == 0

    after = json.loads(cli("block-log", "--json").output)
    episode = after["episodes"][0]
    assert episode["true_cause"].startswith("nothing-blocking — ")
    assert episode["diagnosed_cause"] == "nothing-blocking"
    assert episode["resolved"] is False  # an observation, not an outcome
    assert after["summary"]["by_cause"] == {"nothing-blocking": 1}
    assert after["summary"]["diagnosis"]["diagnosed"] == 1
    assert after["summary"]["diagnosis"]["contradicted_stated_reason"] == 1

    rendered = cli("block-log").output
    assert "STILL STALLED" in rendered
    assert "cause:  nothing-blocking" in rendered
    assert "← CONTRADICTS the stated reason" in rendered
    assert "not yet measurable" in rendered  # nothing scorable has resolved


def test_a_full_diagnosis_pass_leaves_the_board_the_queue_and_github_untouched(
    cli, seed, block_log, gh_world, coord_db
):
    """#2276: *"Zero mutation is proven, not asserted."*

    Every table in the real schema is dumped before and after, and every `gh`
    verb the pass reached is checked against a read-only allowlist.
    """
    seed(issues={1762: "open"}, assignments=[{"issue_number": 1762, "status": "done"}])
    cli("add", REPO, "1762")
    cli("add", REPO, "1763")
    _stall(1762, "merge blocked: stale test verdict", block_log)
    _stall(1763, "blocked: CI red, 2/2 attempts", block_log)
    gh_world["mergeable"] = False

    before = list(coord_db.iterdump())
    result = cli("diagnose")
    after = list(coord_db.iterdump())

    assert result.exit_code == 0, result.output
    assert "2 diagnosed" in result.output
    # The board AND the queue, byte for byte. `iterdump` covers every table,
    # so this catches an attempt-counter bump or a `last_reason` rewrite just
    # as surely as a state flip.
    assert after == before

    # GitHub: only reads were reached. Asserting the allowlist rather than
    # "no writes happened" means a NEW verb added later fails this test until
    # someone has looked at it.
    assert set(gh_world["calls"]) <= {
        "gh pr view --json state",
        "gh pr list --state open",
        "gh pr view --json mergeable",
        "gh pr checks",
        "coord gates",
    }
    assert gh_world["calls"], "the pass did not actually probe anything"


def test_diagnose_dry_run_does_not_even_write_its_own_record(
    cli, seed, block_log, gh_world
):
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "blocked: CI red", block_log)
    before = block_log_records(block_log)

    result = cli("diagnose", "--dry-run")
    assert result.exit_code == 0, result.output
    assert "cause:" in result.output
    assert block_log_records(block_log) == before


def test_diagnose_spends_its_budget_once_and_then_declines(
    cli, seed, block_log, gh_world
):
    """#2272's shape: a diagnosis that concluded is not re-derived, so the
    command is safe to run in a loop."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "blocked: CI red", block_log)

    assert "1 diagnosed" in cli("diagnose").output
    second = cli("diagnose")
    assert second.exit_code == 0, second.output
    assert "nothing to diagnose" in second.output
    diagnoses = [
        r for r in block_log_records(block_log) if r.get("event") == "diagnosis"
    ]
    assert len(diagnoses) == 1


_UNREADABLE_GATE_REASON = (
    f"{REPO}#1762's merge gate could not be read this tick (no merge-queue "
    "row for this entry, even after the self-heal enqueue attempt) — this is "
    "NOT a confirmed-still-shut gate"
)


def test_diagnose_names_a_never_dispatched_row_through_the_cli(
    cli, seed, block_log, gh_world
):
    """#3874 end to end: a row that was never dispatched at all — `coord
    gates`' own board read completes and finds zero assignments, so there is
    no branch, no PR and no merge-queue row for any probe to ever read — is
    named rather than abstained on, so `coord drive-queue sweep` can act on
    it instead of burning the episode's diagnosis budget on `unknown`.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, _UNREADABLE_GATE_REASON, block_log, attempts=0)
    gh_world["rows"] = []  # the board holds no assignment for this issue
    gh_world["branch"] = ""

    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert "cause:  never-dispatched (confidence high)" in result.output
    assert "1 diagnosed" in result.output

    episode = json.loads(cli("block-log", "--json").output)["episodes"][0]
    assert episode["diagnosed_cause"] == "never-dispatched"


def test_diagnose_will_not_call_a_rate_limited_gate_probe_never_dispatched(
    cli, seed, block_log, gh_world, monkeypatch
):
    """The failing half of the same gate, which is what makes it a gate: the
    row's shape is identical to the test above, but `coord gates`' board read
    raises (the rate-limit/network flake `coord.github_throttle` exists for).
    The probe then knows nothing about whether anything was dispatched, so the
    verdict must stay `unknown` — never-dispatched is minted off a positive
    board reading, not off the absence of one.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, _UNREADABLE_GATE_REASON, block_log, attempts=0)

    def boom(*a, **k):
        raise TimeoutError("30s")

    monkeypatch.setattr("coord.gates.build_gate_report", boom)

    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert "cause:  unknown (confidence none)" in result.output
    assert "never-dispatched" not in result.output


def test_diagnose_on_a_quiet_queue_says_so_rather_than_printing_nothing(
    cli, block_log, gh_world
):
    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert "nothing to diagnose" in result.output


def test_diagnose_refuses_on_a_thin_client_rather_than_reading_an_empty_board(
    cli, monkeypatch
):
    """#615/#906 audit guard: everything diagnose reads lives on the daemon host.

    With a board service configured (thin client), the local block log, queue
    rows and board are all empty — a "diagnosis" of that would be a confident
    report about a queue that isn't there. The command must refuse loudly
    before touching any of them.
    """
    monkeypatch.setattr("coord.board_service.is_remote", lambda: True)

    result = cli("diagnose")
    assert result.exit_code != 0
    assert "run it there" in result.output


def test_diagnose_does_not_silently_cap_what_an_operator_asked_for(
    cli, seed, block_log, gh_world
):
    """The per-pass cap protects `coord serve`'s 30s tick. This is not on it.

    A cap here would diagnose four of six and print "4 diagnosed", which reads
    as "that was all of them" — a silent truncation.
    """
    from coord.queue_diagnose import MAX_DIAGNOSES_PER_PASS

    issues = list(range(1770, 1770 + MAX_DIAGNOSES_PER_PASS + 2))
    seed(issues={n: "open" for n in issues})
    for n in issues:
        cli("add", REPO, str(n))
        _stall(n, "blocked: CI red", block_log)

    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert f"{len(issues)} diagnosed" in result.output


def test_diagnose_wires_fleet_health_and_live_sessions_into_the_probe(
    cli, seed, block_log, gh_world, monkeypatch
):
    """#2276 review: the CLI entry point used to leave `fleet_health` and
    `live_sessions` at their `None` defaults, which makes `GhLiveProbe._health()`
    short-circuit to `(None, None, [])` for every entry — `dead-leg` and
    `agent-unreachable` were structurally unreachable verdicts from here.

    Assert the probe actually receives both, rather than trusting the
    docstring's claim that it asks the agent's `/health`.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "blocked: CI red, 2/2 attempts", block_log)

    monkeypatch.setattr(
        "coord.drive.list_drive_sessions",
        lambda *a, **k: [
            {
                "repo": REPO,
                "issue": 1762,
                "session_name": "coord-drive-dellserver-1762",
                "attached": True,
            }
        ],
    )

    from coord import queue_diagnose as qd

    captured: dict = {}
    real_cls = qd.GhLiveProbe

    def spy(*a, **k):
        captured.update(k)
        return real_cls(*a, **k)

    monkeypatch.setattr("coord.queue_diagnose.GhLiveProbe", spy)

    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert captured.get("live_sessions") == frozenset({"coord-drive-dellserver-1762"})
    # Not just "not None": the probe reads specific keys off these rows, so
    # pin the shape it is handed. `state` is the reachability signal — the
    # first cut of `_health()` looked for a `reachable` key that has never
    # existed here, and read every configured machine as reachable.
    rows = captured["fleet_health"]["machine_health"]
    assert [r["machine"] for r in rows] == ["dellserver"]
    assert "state" in rows[0] and "reachable" not in rows[0]


def test_diagnose_names_an_unreachable_machine_instead_of_nothing_blocking(
    cli, seed, block_log, gh_world
):
    """#2276 review, end to end: the machine that owns this entry is down.

    Every GitHub read comes back clean (`gh_world`'s defaults: OPEN,
    mergeable, green checks, clear gates), so before the `machine_health` row
    was actually read this rendered a confident `nothing-blocking` — "we
    looked and found no reason" — while the reason was sitting in the local
    health table. It must name the unreachable agent instead, and must NOT
    call it a `dead-leg`: no session is visible because nothing on that host
    is answering, not because the leg died on a healthy machine.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "blocked: CI red, 2/2 attempts", block_log)
    state._update_drive_queue_entry_local(
        REPO,
        1762,
        session_name="coord-drive-dellserver-1762",
        launch_host="dellserver",
    )
    state.save_machine_health(
        "dellserver",
        state="offline",
        reason="connection refused (agent not running?)",
        latency_ms=None,
        health=None,
        received_at=time.time(),
    )

    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert "cause:  agent-unreachable" in result.output
    assert "dead-leg" not in result.output
    assert "nothing-blocking" not in result.output
    assert "/health dellserver: NOT ANSWERING" in result.output


def test_diagnose_does_not_call_a_never_polled_machine_unreachable(
    cli, seed, block_log, gh_world
):
    """The abstention half. Nothing has ever written a `machine_health` row
    for `dellserver` here, so `_machine_health_rows` still emits one — with
    `state="unknown"`. That is "we have no reading", not "it is down", and it
    must not manufacture an `agent-unreachable` verdict.
    """
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "blocked: CI red, 2/2 attempts", block_log)
    state._update_drive_queue_entry_local(
        REPO,
        1762,
        session_name="coord-drive-dellserver-1762",
        launch_host="dellserver",
    )

    result = cli("diagnose")
    assert result.exit_code == 0, result.output
    assert "agent-unreachable" not in result.output
    assert "dead-leg" not in result.output
    assert "/health dellserver: not read" in result.output


# ── sweep (#3758): the scheduled board-doctor harness, driven end to end ────
#
# Same shape as the `diagnose` tests above — real queue, real block log,
# `gh` stubbed via `gh_world` — but through `coord drive-queue sweep`, which
# additionally walks the merge queue and persists per-(queue, key)
# convergence state in `board_meta` (`coord.board_doctor.sweep`).


def test_sweep_dry_run_classifies_a_real_stalled_row_and_persists_nothing(
    cli, seed, block_log, gh_world
):
    """The CLI entry point, not `coord.board_doctor.sweep` directly: a real
    queue row, a real block-log episode, `gh` answering through `gh_world`."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "merge blocked: stale test verdict (2/2 attempts)", block_log)
    gh_world["mergeable"] = False

    result = cli("sweep", "--dry-run")
    assert result.exit_code == 0, result.output
    # merge-conflict is #3769's investigate tier, not a direct alert: the
    # real policy dispatches a fix-it leg before paging a human, so the
    # tier is "auto" and the action label reflects that an investigate
    # dispatch would be attempted were this not --dry-run — "auto-dispatch",
    # not "no-dispatcher" (and never a "would-alert"/"alert" label, since
    # nothing in the alert tier runs for this cause at all).
    assert f"drive-queue:{REPO}#1762 cause=merge-conflict tier=auto" in result.output
    assert "action=auto-dispatch count=1" in result.output
    assert (
        "--dry-run: nothing was dispatched and no convergence state was persisted"
        in result.output
    )
    # Nothing in `board_meta` moved — a sweep right after this one must see
    # exactly the same, fresh (count=1) state.
    assert state.board_doctor_decisions() == []
    assert state.board_doctor_row_state("drive-queue", f"{REPO}#1762") == {}
    # --dry-run must not have written a `drive_escalations` row either.
    assert state.get_drive_escalation(REPO, 1762) is None


def test_sweep_records_a_real_decision_and_advances_convergence_on_rerun(
    cli, seed, block_log, gh_world
):
    """A non-dry-run sweep persists the decision log and the per-row
    convergence counter — and a second sweep on the SAME unresolved cause
    advances that counter rather than starting over."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "merge blocked: stale test verdict (2/2 attempts)", block_log)
    gh_world["mergeable"] = False

    first = cli("sweep")
    assert first.exit_code == 0, first.output
    assert "count=1" in first.output
    assert "row(s) observed and decided" in first.output

    logged = state.board_doctor_decisions()
    assert len(logged) == 1
    assert logged[0]["key"] == f"{REPO}#1762"
    assert logged[0]["cause"] == "merge-conflict"

    # #3918: merge-conflict is a mechanical C2 allow-list action now
    # (`conflict_fix_dispatch`), not the investigate tier — there is no
    # merge-queue entry for this row in this test's fixture (and no
    # resolvable `--config`/`$COORD_CONFIG` for the dispatcher's own config
    # load either way), so it declines as a confirmed noop. Unlike the old
    # investigate-tier `_investigate`, a mechanical allow-list dispatcher
    # has no alert-fallback of its own — a decline here leaves the row
    # exactly where the ordinary convergence counter tracks it, with no
    # `drive_escalations` write until that counter actually reaches
    # `CONVERGENCE_LIMIT`.
    assert logged[0]["action"] == "auto-dispatch-noop"
    assert state.get_drive_escalation(REPO, 1762) is None

    second = cli("sweep")
    assert second.exit_code == 0, second.output
    assert "count=2" in second.output
    decisions = state.board_doctor_decisions()
    assert len(decisions) == 2
    # Still under the convergence limit, so the mechanical dispatcher
    # (`conflict_fix_dispatch`) runs again on every sweep — it never
    # "performed" a dispatch (no merge-queue entry to act on), hence
    # "auto-dispatch-noop", not "converged-noop" (that label is reserved
    # for a row that is ALREADY escalated under the alert tier, or past
    # the convergence limit).
    assert decisions[-1]["action"] == "auto-dispatch-noop"
    assert "action=auto-dispatch-noop" in second.output
    assert state.get_drive_escalation(REPO, 1762) is None


def test_sweep_resolves_the_github_slug_for_a_dequeued_predicted_target(
    cli, monkeypatch,
):
    """The dequeued-and-open check this pass runs must address GitHub by
    the configured `github:` slug, never the local `coordinator.yml` repo
    name — this fixture's own REPO ("claude-coordinator") differs from its
    slug ("john/claude-coordinator") exactly the way the fleet's real repos
    do. A bare local name would make `gh` error, the check would read
    "could not tell" and fail closed, and the edge would be kept forever."""
    from coord.audit import record_audit
    from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED
    from coord.state import enqueue_drive_queue

    enqueue_drive_queue(REPO, 1762, after=[f"{REPO}#9999"])
    record_audit(
        tier="business",
        category=AUDIT_CATEGORY,
        event_type=EVENT_PREDICTED,
        actor="drive-queue",
        summary="predicted file overlap",
        repo=REPO,
        issue=1762,
        details={"applied_after": [f"{REPO}#9999"], "after": [f"{REPO}#9999"]},
    )
    seen_repos: list[str] = []

    def _get_issue_state(repo: str, issue: int) -> str:
        seen_repos.append(repo)
        return "open"

    monkeypatch.setattr("coord.github_ops.get_issue_state", _get_issue_state)

    result = cli("sweep")

    assert result.exit_code == 0, result.output
    assert seen_repos == ["john/claude-coordinator"]
    assert f"edge dropped: {REPO}#9999 (predicted, target dequeued)" in result.output
    [entry] = [
        e for e in state.list_drive_queue() if e["issue_number"] == 1762
    ]
    assert entry["after_json"] == []


def test_sweep_json_includes_dropped_predicted_after_edges(cli, monkeypatch):
    """The ``--json`` payload must carry the same drop note the text mode
    prints — a caller parsing JSON must see it too, not just a human
    reading stdout."""
    from coord.audit import record_audit
    from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED
    from coord.state import enqueue_drive_queue

    enqueue_drive_queue(REPO, 1763, after=[f"{REPO}#9998"])
    record_audit(
        tier="business",
        category=AUDIT_CATEGORY,
        event_type=EVENT_PREDICTED,
        actor="drive-queue",
        summary="predicted file overlap",
        repo=REPO,
        issue=1763,
        details={"applied_after": [f"{REPO}#9998"], "after": [f"{REPO}#9998"]},
    )
    monkeypatch.setattr("coord.github_ops.get_issue_state", lambda repo, issue: "open")

    result = cli("sweep", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dropped_predicted_after_edges"] == [
        f"{REPO}#1763: edge dropped: {REPO}#9998 (predicted, target dequeued)"
    ]


def test_sweep_reports_a_dropped_edge_even_with_nothing_else_stuck(cli, monkeypatch):
    """A sweep that observes no stuck drive-queue/merge-queue/baseline-red
    row must still surface a dropped predicted edge, not swallow it under
    the generic "nothing stuck" message."""
    from coord.audit import record_audit
    from coord.overlap_predict import AUDIT_CATEGORY, EVENT_PREDICTED
    from coord.state import enqueue_drive_queue

    enqueue_drive_queue(REPO, 1764, after=[f"{REPO}#9997"])
    record_audit(
        tier="business",
        category=AUDIT_CATEGORY,
        event_type=EVENT_PREDICTED,
        actor="drive-queue",
        summary="predicted file overlap",
        repo=REPO,
        issue=1764,
        details={"applied_after": [f"{REPO}#9997"], "after": [f"{REPO}#9997"]},
    )
    monkeypatch.setattr("coord.github_ops.get_issue_state", lambda repo, issue: "open")

    result = cli("sweep")

    assert result.exit_code == 0, result.output
    assert "nothing stuck" not in result.output
    assert f"edge dropped: {REPO}#9997 (predicted, target dequeued)" in result.output


# ── already-done verify (#4261): the CLI must surface `would-close`/`closed` ─
#
# `run_already_done_verify_sweep` itself (git checkout, `confirm_branch`,
# evidence parsing) is covered at the unit level in test_board_doctor.py;
# here `board_doctor.run_sweep` is stubbed wholesale, the same "the world,
# not logic" boundary this file's module docstring already draws around
# `gh`/tmux, so these tests exercise only what the CLI actually does with
# `SweepReport.already_done_verify` once the sweep hands it back.


def _stub_already_done_report(outcomes, *, dry_run=False):
    from coord.board_doctor import SweepReport

    def _fake_run_sweep(**kwargs):
        return SweepReport(
            sweep_id="s-already-done", dry_run=dry_run,
            rows_observed=1, already_done_verify=list(outcomes),
        )

    return _fake_run_sweep


def test_sweep_dry_run_reports_would_close_for_an_already_done_refusal(
    cli, monkeypatch,
):
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_already_done_report(
            [{
                "repo": REPO, "issue": 65, "action": "would-close",
                "detail": f"{REPO}#65: already-done premise refusal verified — ran and passed",
            }],
            dry_run=True,
        ),
    )

    result = cli("sweep", "--dry-run")

    assert result.exit_code == 0, result.output
    assert "nothing stuck" not in result.output
    assert "already-done premise refusal(s) verified:" in result.output
    assert f"{REPO}#65 action=would-close" in result.output


def test_sweep_reports_closed_for_a_verified_already_done_refusal(cli, monkeypatch):
    """A real (non-dry-run) run that closed an already-done refusal and
    touched nothing else must not fall through to "nothing stuck" — it
    just closed a GitHub issue."""
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_already_done_report([{
            "repo": REPO, "issue": 65, "action": "closed",
            "detail": f"{REPO}#65: already-done premise refusal verified — ran and passed",
            "removed": True,
        }]),
    )

    result = cli("sweep")

    assert result.exit_code == 0, result.output
    assert "nothing stuck" not in result.output
    assert "already-done premise refusal(s) verified:" in result.output
    assert f"{REPO}#65 action=closed" in result.output
    assert "row(s) observed and decided" in result.output


def test_sweep_json_includes_already_done_verify(cli, monkeypatch):
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_already_done_report([{
            "repo": REPO, "issue": 65, "action": "closed",
            "detail": f"{REPO}#65: already-done premise refusal verified — ran and passed",
            "removed": True,
        }]),
    )

    result = cli("sweep", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["already_done_verify"] == [{
        "repo": REPO, "issue": 65, "action": "closed",
        "detail": f"{REPO}#65: already-done premise refusal verified — ran and passed",
        "removed": True,
    }]


# ── duplicate-citation verify (#4482): sibling CLI surface to the
# already-done block above, for `SweepReport.duplicate_verify`.


def _stub_duplicate_report(outcomes, *, dry_run=False):
    from coord.board_doctor import SweepReport

    def _fake_run_sweep(**kwargs):
        return SweepReport(
            sweep_id="s-duplicate", dry_run=dry_run,
            rows_observed=1, duplicate_verify=list(outcomes),
        )

    return _fake_run_sweep


def test_sweep_dry_run_reports_would_close_for_a_duplicate_citation(
    cli, monkeypatch,
):
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_duplicate_report(
            [{
                "repo": REPO, "issue": 65, "action": "would-close",
                "detail": f"{REPO}#65: duplicate premise refusal verified — commit reachable",
            }],
            dry_run=True,
        ),
    )

    result = cli("sweep", "--dry-run")

    assert result.exit_code == 0, result.output
    assert "nothing stuck" not in result.output
    assert "duplicate-citing premise refusal(s) verified:" in result.output
    assert f"{REPO}#65 action=would-close" in result.output


def test_sweep_reports_closed_for_a_verified_duplicate_citation(cli, monkeypatch):
    """A real (non-dry-run) run that closed a duplicate-citing refusal and
    touched nothing else must not fall through to "nothing stuck"."""
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_duplicate_report([{
            "repo": REPO, "issue": 65, "action": "closed",
            "detail": f"{REPO}#65: duplicate premise refusal verified — commit reachable",
            "removed": True,
        }]),
    )

    result = cli("sweep")

    assert result.exit_code == 0, result.output
    assert "nothing stuck" not in result.output
    assert "duplicate-citing premise refusal(s) verified:" in result.output
    assert f"{REPO}#65 action=closed" in result.output
    assert "row(s) observed and decided" in result.output


def test_sweep_json_includes_duplicate_verify(cli, monkeypatch):
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_duplicate_report([{
            "repo": REPO, "issue": 65, "action": "closed",
            "detail": f"{REPO}#65: duplicate premise refusal verified — commit reachable",
            "removed": True,
        }]),
    )

    result = cli("sweep", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["duplicate_verify"] == [{
        "repo": REPO, "issue": 65, "action": "closed",
        "detail": f"{REPO}#65: duplicate premise refusal verified — commit reachable",
        "removed": True,
    }]


# ── pending upstream-gap verify (#4481): sibling CLI surface to the
# already-done/duplicate blocks above, for `SweepReport.
# pending_upstream_gap_verify`.


def _stub_pending_gap_report(outcomes, *, dry_run=False):
    from coord.board_doctor import SweepReport

    def _fake_run_sweep(**kwargs):
        return SweepReport(
            sweep_id="s-pending-gap", dry_run=dry_run,
            rows_observed=1, pending_upstream_gap_verify=list(outcomes),
        )

    return _fake_run_sweep


def test_sweep_dry_run_reports_would_queue_for_a_pending_gap(cli, monkeypatch):
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_pending_gap_report(
            [{
                "repo": "quadraui", "issue": 501, "downstream_repo": REPO,
                "downstream_issue": 65, "action": "would-queue",
                "detail": "confirmed real",
            }],
            dry_run=True,
        ),
    )

    result = cli("sweep", "--dry-run")

    assert result.exit_code == 0, result.output
    assert "nothing stuck" not in result.output
    assert "pending upstream-gap verification(s):" in result.output
    assert f"quadraui#501 (blocking {REPO}#65) action=would-queue" in result.output


def test_sweep_reports_closed_for_a_refuted_pending_gap(cli, monkeypatch):
    """A real (non-dry-run) run that closed a refuted upstream gap and
    touched nothing else must not fall through to "nothing stuck"."""
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_pending_gap_report([{
            "repo": "quadraui", "issue": 501, "downstream_repo": REPO,
            "downstream_issue": 65, "action": "closed",
            "detail": "refuted (already present); closed quadraui#501",
        }]),
    )

    result = cli("sweep")

    assert result.exit_code == 0, result.output
    assert "nothing stuck" not in result.output
    assert "pending upstream-gap verification(s):" in result.output
    assert f"quadraui#501 (blocking {REPO}#65) action=closed" in result.output
    assert "row(s) observed and decided" in result.output


def test_sweep_json_includes_pending_upstream_gap_verify(cli, monkeypatch):
    monkeypatch.setattr(
        "coord.board_doctor.run_sweep",
        _stub_pending_gap_report([{
            "repo": "quadraui", "issue": 501, "downstream_repo": REPO,
            "downstream_issue": 65, "action": "queued",
            "detail": "confirmed real",
        }]),
    )

    result = cli("sweep", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["pending_upstream_gap_verify"] == [{
        "repo": "quadraui", "issue": 501, "downstream_repo": REPO,
        "downstream_issue": 65, "action": "queued", "detail": "confirmed real",
    }]


def test_doctor_log_reads_back_recorded_decisions(cli):
    """The durable decision log, read through the CLI the same shape
    `sweep` writes it in — filterable, and summarizable."""
    from datetime import datetime, timezone

    state.record_board_doctor_decision(
        {
            "sweep_id": "s-1",
            "queue": "drive-queue",
            "key": f"{REPO}#1",
            "cause": "ci_red",
            "tier": "auto",
            "action": "auto-dispatch",
            "count": 1,
            "escalated": False,
            "confidence": "high",
            "evidence": [],
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    result = cli("doctor-log")
    assert result.exit_code == 0, result.output
    assert f"drive-queue:{REPO}#1" in result.output
    assert "cause=ci_red action=auto-dispatch" in result.output

    json_result = cli("doctor-log", "--json")
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.output)
    assert payload["entries"][0]["key"] == f"{REPO}#1"

    summary_result = cli("doctor-log", "--summary", "--json")
    assert summary_result.exit_code == 0, summary_result.output
    summary = json.loads(summary_result.output)
    assert summary["actions_taken"] == 1
    assert summary["rows_unstuck"] == 0
    assert summary["rows_still_stuck"] == 0
    assert summary["human_interventions_missed"] == 0


def test_doctor_log_surfaces_an_alert_tier_rows_full_diagnosis(cli):
    """An ``action=alert`` row's plain-text line also carries the live
    `drive_escalations` diagnosis (cause/evidence/attempts/options) the
    phone alert and the digest already get — not just the bare
    ``cause=.../action=alert`` `board_doctor_decisions` columns.
    """
    from datetime import datetime, timezone

    state.record_board_doctor_decision(
        {
            "sweep_id": "s-1",
            "queue": "drive-queue",
            "key": f"{REPO}#2",
            "cause": "gate-blocked",
            "tier": "alert",
            "action": "alert",
            "count": 1,
            "escalated": True,
            "confidence": "high",
            "evidence": [],
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    state.record_drive_escalation(
        REPO,
        2,
        stage="board-doctor:drive-queue",
        reason=" — a required gate is blocking merge; full diagnosis here",
        gate_readings="coord gates: blocked — review not approved",
        proposed_command="coord drive-queue diagnose --json",
    )

    result = cli("doctor-log")
    assert result.exit_code == 0, result.output
    assert f"drive-queue:{REPO}#2" in result.output
    assert "cause=gate-blocked action=alert" in result.output
    assert "full diagnosis here" in result.output


# ── #3881: doctor-act (the investigator's audited action wrapper) ───────────


def test_doctor_act_requeues_a_frozen_blocked_row(cli, coord_db):
    """#3881's quadraui#2035 shape: a row frozen in the drive queue with
    nothing live against it. `doctor-act requeue` takes it down and puts
    it back, and the audit log records why."""
    from coord.audit import query_audit_log

    state.enqueue_drive_queue(REPO, 101, machine="dellserver")

    result = cli(
        "doctor-act", "requeue", REPO, "101",
        "--reason", "frozen blocked row, nothing live against it",
    )

    assert result.exit_code == 0, result.output
    assert "acted=True" in result.output
    assert state.get_drive_queue_entry(REPO, 101) is not None

    log = query_audit_log(event_type="investigator_requeue", repo=REPO, issue=101)
    assert len(log["entries"]) == 1
    assert log["entries"][0]["details"]["reason"] == (
        "frozen blocked row, nothing live against it"
    )


def test_doctor_act_refuses_an_unknown_action_naming_the_closed_set(cli):
    result = cli("doctor-act", "bogus-verb", REPO, "1", "--reason", "x")

    assert result.exit_code != 0
    assert "unknown action" in result.output


def test_doctor_act_refuses_a_forbidden_verb(cli):
    result = cli("doctor-act", "force_merge", REPO, "1", "--reason", "x")

    assert result.exit_code != 0
    assert "unknown action" in result.output


def test_doctor_act_refuses_on_a_thin_client(cli, monkeypatch):
    monkeypatch.setattr("coord.board_service.is_remote", lambda: True)

    result = cli("doctor-act", "requeue", REPO, "1", "--reason", "x")

    assert result.exit_code != 0
    assert "run it there" in result.output


def test_doctor_act_bounce_requires_the_review_assignment_option(cli):
    result = cli("doctor-act", "bounce", REPO, "1", "--reason", "x")

    assert result.exit_code != 0
    assert "--review-assignment-id" in result.output


def test_doctor_log_summary_dedupes_rows_and_catches_a_missed_human_intervention(
    cli, block_log
):
    """`--summary`'s three outcome counters ``== 0`` on an empty log proves
    nothing — a key-shape mismatch between the decision log and the block
    log would degrade to the same "0 missed" silently. This drives both
    sides for real: one row the doctor mixed outcomes on across two sweeps
    (dedup-by-key, last-outcome-wins), one row a human unstuck that the
    decision log never mentions (must show up as missed), and one row a
    human unstuck that the doctor's own `auto-dispatch` already covers
    (must NOT show up as missed, even though its block-log episode is also
    `human_acted`)."""
    from datetime import datetime, timezone

    from coord import block_log as bl

    now = time.time()

    # Row #1: two sweeps, mixed outcomes for the SAME key — must count as
    # exactly one row, and the LAST (most recent) outcome wins: "unchanged".
    state.record_board_doctor_decision(
        {
            "sweep_id": "s-1",
            "queue": "drive-queue",
            "key": f"{REPO}#1",
            "cause": "ci_red",
            "tier": "auto",
            "action": "auto-dispatch",
            "count": 1,
            "escalated": False,
            "confidence": "high",
            "evidence": [],
            "recorded_at": datetime.fromtimestamp(now - 7200, tz=timezone.utc).isoformat(),
            "outcome": "progressed",
        }
    )
    state.record_board_doctor_decision(
        {
            "sweep_id": "s-2",
            "queue": "drive-queue",
            "key": f"{REPO}#1",
            "cause": "ci_red",
            "tier": "auto",
            "action": "auto-dispatch",
            "count": 2,
            "escalated": False,
            "confidence": "high",
            "evidence": [],
            "recorded_at": datetime.fromtimestamp(now - 3600, tz=timezone.utc).isoformat(),
            "outcome": "unchanged",
        }
    )
    # Row #1 ALSO has a human-acted block-log episode — but the decision
    # log above already shows an `auto-dispatch` against this exact key,
    # so it must not be double-counted as a missed intervention.
    bl.record(
        [
            {
                "event": bl.EVENT_ENTER, "ts": now - 7200, "key": f"{REPO}#1",
                "state": "blocked", "stated_reason": "ci red", "true_cause": "",
                "human_acted": None,
            },
            {
                "event": bl.EVENT_RESOLVE, "ts": now - 3600, "key": f"{REPO}#1",
                "state": "running", "from_state": "blocked",
                "stated_reason": "ci red", "resolution": "operator",
                "true_cause": "operator intervened", "human_acted": True,
                "release_reason": "", "outcome": "resumed",
            },
        ],
        path=block_log,
    )

    # Row #2: a human-acted episode the decision log never mentions at
    # all — this is the one that must surface as missed.
    bl.record(
        [
            {
                "event": bl.EVENT_ENTER, "ts": now - 5000, "key": f"{REPO}#2",
                "state": "blocked", "stated_reason": "merge conflict",
                "true_cause": "", "human_acted": None,
            },
            {
                "event": bl.EVENT_RESOLVE, "ts": now - 1000, "key": f"{REPO}#2",
                "state": "running", "from_state": "blocked",
                "stated_reason": "merge conflict", "resolution": "operator",
                "true_cause": "operator intervened", "human_acted": True,
                "release_reason": "", "outcome": "resumed",
            },
        ],
        path=block_log,
    )

    result = cli("doctor-log", "--summary", "--json")
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert summary["rows_unstuck"] == 0
    assert summary["rows_still_stuck"] == 1
    assert summary["human_interventions_missed"] == 1
    assert summary["human_interventions_missed_keys"] == [f"{REPO}#2"]


def test_doctor_log_summary_reports_pending_and_unstuck_by_other_buckets(
    cli, block_log
):
    """#3889: a row whose latest action-tracked decision still carries
    ``outcome: None`` (no later sweep has re-observed it yet) counts
    toward ``rows_pending`` — never ``rows_still_stuck``, which would
    claim knowledge nobody has yet. A row whose outcome is
    ``"progressed_by_other"`` (an operator action, or the ordinary drive
    loop, moved it first) counts toward ``rows_unstuck_by_other`` — never
    the doctor-credited ``rows_unstuck``.
    """
    from datetime import datetime, timezone

    now = time.time()

    # Pending: dispatched, no later sweep has filled in a verdict yet.
    state.record_board_doctor_decision(
        {
            "sweep_id": "s-1", "queue": "drive-queue", "key": f"{REPO}#10",
            "cause": "ci_red", "tier": "auto", "action": "auto-dispatch",
            "count": 1, "escalated": False, "confidence": "high",
            "evidence": [],
            "recorded_at": datetime.fromtimestamp(now - 60, tz=timezone.utc).isoformat(),
        }
    )

    # Unstuck by other: an operator action resolved it, not the doctor's
    # own confirmed action.
    state.record_board_doctor_decision(
        {
            "sweep_id": "s-2", "queue": "drive-queue", "key": f"{REPO}#11",
            "cause": "merge-conflict", "tier": "alert", "action": "alert",
            "count": 3, "escalated": True, "confidence": "medium",
            "evidence": [],
            "recorded_at": datetime.fromtimestamp(now - 7200, tz=timezone.utc).isoformat(),
            "outcome": "progressed_by_other",
        }
    )

    result = cli("doctor-log", "--summary", "--json")
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert summary["rows_pending"] == 1
    assert summary["rows_unstuck_by_other"] == 1
    assert summary["rows_unstuck"] == 0
    assert summary["rows_still_stuck"] == 0

    text_result = cli("doctor-log", "--summary")
    assert text_result.exit_code == 0, text_result.output
    assert "1 pending" in text_result.output
    assert "1 unstuck by other" in text_result.output


def test_doctor_log_on_an_empty_log_says_so_rather_than_printing_nothing(cli):
    result = cli("doctor-log")
    assert result.exit_code == 0, result.output
    assert "no board-doctor decisions recorded" in result.output


def test_doctor_log_backfill_outcomes_regrades_a_stale_regressed_entry(cli):
    """#3907: `--backfill-outcomes` re-grades an entry still open for a
    verdict (`regressed`, here) against the doctor's current per-row
    state before printing — a resolved row (no live counter tracked for
    it any more) flips to `progressed` without needing a fresh sweep."""
    from datetime import datetime, timezone

    key = f"{REPO}#950"
    state.record_board_doctor_decision(
        {
            "sweep_id": "s-1",
            "queue": "drive-queue",
            "key": key,
            "cause": "ci_red",
            "tier": "auto",
            "action": "auto-dispatch",
            "count": 1,
            "escalated": False,
            "confidence": "high",
            "evidence": [],
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    state.record_board_doctor_outcome("s-1", "drive-queue", key, "regressed")
    # No live counter for this row — it has already resolved (merged, in
    # the real incident this replays), just never re-graded.
    assert state.board_doctor_row_state("drive-queue", key) == {}

    result = cli("doctor-log", "--backfill-outcomes", "--json")
    assert result.exit_code == 0, result.output
    assert "backfilled 1 outcome(s)" in result.output

    payload = json.loads(result.output.splitlines()[-1])
    assert payload["entries"][0]["key"] == key
    assert payload["entries"][0]["outcome"] == "progressed"


def test_sweep_surfaces_a_live_but_idle_running_row(cli, seed, monkeypatch):
    """#3918 / quadraui#2160, end to end through the real `coord
    drive-queue sweep` command rather than `no_progress_rows` called
    directly: a `running` drive-queue row whose tmux session the fleet
    still reports alive, but whose own `coord drive` stall nudge says
    nothing has changed well past the no-progress threshold, must reach
    the sweep's output — not read as "making progress" just because a
    live session exists."""
    import time as _time

    from coord.notifier.store import record_nudge

    now = _time.time()
    session = f"coord-drive-{REPO}-1860"
    seed(issues={1860: "open"})
    cli("add", REPO, "1860")
    state._update_drive_queue_entry_local(
        REPO, 1860, state="running", session_name=session, launched_at=now - 10_000.0,
    )
    monkeypatch.setattr(
        "coord.drive.list_drive_sessions",
        lambda *a, **k: [{"repo": REPO, "issue": 1860, "session_name": session}],
    )
    record_nudge(REPO, 1860, at=now - 60.0, stalled_for=9_000.0)

    result = cli("sweep", "--json")
    assert result.exit_code == 0, result.output
    payload = _sweep_json(result.output)
    decisions = {d["key"]: d for d in payload["decisions"]}
    decision = decisions[f"{REPO}#1860"]
    assert decision["cause"] == "unknown"
    # `unknown` is investigate-eligible (`policy_tier_of` -> TIER_AUTO), and
    # `_investigate` has no resolvable `--config`/`$COORD_CONFIG` in this
    # test's process, so it falls back to `_alert_fallback` and reports
    # "auto-dispatch-noop" rather than "alert" — same posture
    # `test_sweep_reports_alert_failed_when_the_escalation_cannot_be_written`
    # documents for `ci_red`. The row still surfaces, which is the point:
    # the fallback alert itself gets through.
    assert decision["action"] == "auto-dispatch-noop"
    assert state.get_drive_escalation(REPO, 1860) is not None


def _sweep_json(output: str) -> dict:
    """The sweep report from `--json` output, ignoring any `warning:` lines.

    A dispatcher that could not deliver echoes its own warning on stderr
    before the report is printed, and the CliRunner folds stderr in.
    """
    return json.loads(output.strip().splitlines()[-1])


def test_sweep_reports_alert_failed_when_the_escalation_cannot_be_written(
    cli, seed, block_log, gh_world, monkeypatch
):
    """ci-red's investigate-tier dispatcher (`_investigate`) falls back to
    the SAME `_alert_fallback` escalation write as a direct alert would,
    and that write failing must not record the row as escalated —
    otherwise #3758's "escalate exactly once" contract suppresses every
    future attempt for that cause. #3918: merge-conflict moved OFF the
    investigate tier onto a mechanical allow-list action with no
    alert-fallback of its own, so this exercises the fallback through a
    cause that is still investigate-eligible."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "blocked: CI red, 2/2 attempts", block_log)
    gh_world["checks"] = [_Check("test", "failure")]

    real_record = state.record_drive_escalation

    def unavailable(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(state, "record_drive_escalation", unavailable)

    failed = cli("sweep")
    assert failed.exit_code == 0, failed.output
    # `_investigate` never performs a dispatch in this test's process (no
    # resolvable config), so it always falls back to `_alert_fallback` —
    # and here that fallback's own escalation write is the one broken by
    # the monkeypatch above, so it fails too. Either way `_investigate`
    # returns False, so the action is "auto-dispatch-noop", not an
    # "alert-failed" the alert tier never ran for this cause.
    assert "action=auto-dispatch-noop count=1" in failed.output
    assert "(escalated)" not in failed.output
    assert state.get_drive_escalation(REPO, 1762) is None
    assert state.board_doctor_row_state("drive-queue", f"{REPO}#1762")["escalated"] is False
    logged = state.board_doctor_decisions()
    assert logged[-1]["action"] == "auto-dispatch-noop"
    assert logged[-1]["escalated"] is False

    # The store comes back: the next sweep's fallback alert gets through
    # as a side effect of `_investigate`'s own fallback — but the
    # decision log still reflects the pre-dispatch escalation state and
    # `_investigate` still returns False (no leg was actually dispatched),
    # so the logged action/escalated fields don't flip to "alert"/True
    # just because the fallback alert itself landed this time.
    monkeypatch.setattr(state, "record_drive_escalation", real_record)
    recovered = cli("sweep", "--json")
    assert recovered.exit_code == 0, recovered.output
    payload = _sweep_json(recovered.output)
    assert [d["action"] for d in payload["decisions"]] == ["auto-dispatch-noop"]
    assert payload["decisions"][0]["escalated"] is False
    assert state.get_drive_escalation(REPO, 1762) is not None


def test_sweep_json_reports_alert_failed_for_an_undeliverable_alert(
    cli, seed, block_log, gh_world, monkeypatch
):
    """The same verdict is machine-readable, not text-only."""
    seed(issues={1762: "open"})
    cli("add", REPO, "1762")
    _stall(1762, "merge blocked: stale test verdict (2/2 attempts)", block_log)
    gh_world["mergeable"] = False

    def unavailable(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(state, "record_drive_escalation", unavailable)

    result = cli("sweep", "--json")
    assert result.exit_code == 0, result.output
    payload = _sweep_json(result.output)
    # #3918: merge-conflict is a mechanical allow-list action
    # (`conflict_fix_dispatch`) with no alert-fallback of its own — it
    # never even attempts the (here broken) escalation write, so the
    # action is "auto-dispatch-noop", not an "alert-failed" that would
    # imply the alert tier ran directly for this cause.
    assert [d["action"] for d in payload["decisions"]] == ["auto-dispatch-noop"]
    assert payload["decisions"][0]["escalated"] is False


# ── #3395: direction-aware overlap ordering against a QUEUED entry ──────────
#
# vimcode#1117 / vimcode#1090: both declared `src/harness.rs` and
# `src/tui_main/shell_app.rs`. #1090 was queued first and sat `waiting`
# behind a chain; #1117 was added later at `--position 0`, ahead of it. The
# predictor found the overlap but chained #1117 `--after` #1090 — the normal
# direction, correct only when the newcomer runs SECOND. Here it runs FIRST
# (that is the whole point of `--position 0`), so #1090 carried no edge
# naming #1117 and both ran concurrently: #1117 merged first and emptied a
# list in `src/harness.rs`; #1090's stale copy conflicted on merge (PR #1121,
# `HUMAN_REQUIRED`). These assert the edge lands on the INCUMBENT (#1090)
# instead, fixing the direction rather than merely detecting the collision
# (which unfixed `main` already does — see the module docstring's #3395
# paragraph).


def test_inserting_ahead_of_a_queued_overlap_orders_the_incumbent_after_it(
    cli, declare,
):
    # Queue A (files X, Y) — queued first, sits at position 0.
    declare(1090, "src/harness.rs", "src/tui_main/shell_app.rs")
    assert cli("add", REPO, "1090").exit_code == 0

    # Queue B (files X, Z) at --position 0, ahead of A. Fails against
    # unfixed main: the edge previously landed on B (`1117 after 1090`), not
    # on A — the newcomer positioned to run FIRST was the one made to wait.
    declare(1117, "src/harness.rs", "src/tui_main/shell_app.rs")
    result = cli("add", REPO, "1117", "--position", "0")

    assert result.exit_code == 0, result.output
    # The edge exists, and on the correct side: A (already queued, now
    # pushed behind B in dispatch order) waits on B, not the other way
    # around.
    assert queued(1090)["after_json"] == [f"{REPO}#1117"]
    assert queued(1117)["after_json"] == []
    # B is genuinely positioned first.
    positions = {r["issue_number"]: r["position"] for r in state._list_drive_queue_local()}
    assert positions[1117] < positions[1090]
    # The reason is recorded on the row that actually changed, and names why
    # the direction is reversed.
    assert "predicted file overlap (#2247)" in result.output
    assert f"ordered {REPO}#1090 --after {REPO}#1117" in result.output
    assert "positioned ahead of an existing queued entry" in result.output
    assert "predicted file overlap (#2247)" in queued(1090)["last_reason"]


def test_appending_after_a_queued_overlap_keeps_the_normal_forward_direction(
    cli, declare,
):
    # Same two declarations, but B appended at the tail (no --position) —
    # the ordinary case #2247's original tests already cover. Direction must
    # stay forward: B waits on A, since B genuinely runs second.
    declare(1090, "src/harness.rs", "src/tui_main/shell_app.rs")
    assert cli("add", REPO, "1090").exit_code == 0

    declare(1117, "src/harness.rs", "src/tui_main/shell_app.rs")
    result = cli("add", REPO, "1117")

    assert result.exit_code == 0, result.output
    assert queued(1117)["after_json"] == [f"{REPO}#1090"]
    assert queued(1090)["after_json"] == []


def test_reject_after_drops_a_reversed_edge_too(cli, declare):
    declare(1090, "src/harness.rs")
    assert cli("add", REPO, "1090").exit_code == 0

    declare(1117, "src/harness.rs")
    result = cli(
        "add", REPO, "1117", "--position", "0", "--reject-after", "1090",
    )

    assert result.exit_code == 0, result.output
    # Named by the OTHER entry's key either way — the operator doesn't need
    # to know which direction rule 2 picked to veto it.
    assert queued(1090)["after_json"] == []
    assert queued(1117)["after_json"] == []
    assert f"rejected via --reject-after (not applied): {REPO}#1090" in result.output


def test_repositioning_an_already_queued_entry_reevaluates_the_direction(
    cli, declare,
):
    # #3395 review: none of the tests above reposition an entry that is
    # ALREADY queued — they only insert a brand-new one at `--position 0`,
    # where there is nothing to remove first. Repositioning is exactly rule
    # 3's case, and it needs its own comparison: `_move_drive_queue_entry_
    # local` removes the target from its OLD slot before reinserting it,
    # shifting every entry originally after it down by one — a comparison
    # against the other entry's STALE, pre-removal position picks the WRONG
    # direction here.
    #
    # T queued first (position 0), O queued second (position 1), same
    # declared file. O's own `add` would normally auto-chain `O --after T`
    # (the ordinary forward case, correct at the time — T ran first) —
    # `--reject-after` skips that here so the queue starts with NO edge
    # between them, isolating what this test is actually about: the
    # direction rule 2 picks when T is repositioned, not whatever edge O's
    # own earlier `add` happened to leave behind.
    #
    # Re-adding T with `--position 1` is a SWAP, not "T stays ahead of O": O
    # ends up dispatching FIRST, T SECOND. The correct edge is therefore the
    # ordinary forward one (T --after O). Unfixed code compares T's
    # requested --position (1) against O's raw pre-move position (also 1),
    # calls that a tie, and reverses it (O --after T) — ordering the entry
    # that actually dispatches first to wait on the one that actually
    # dispatches second.
    declare(2001, "src/shared.rs")
    assert cli("add", REPO, "2001").exit_code == 0  # T, lands at position 0

    declare(2002, "src/shared.rs")
    assert (
        cli("add", REPO, "2002", "--reject-after", "2001").exit_code == 0
    )  # O, lands at position 1, no edge yet

    result = cli("add", REPO, "2001", "--position", "1")

    assert result.exit_code == 0, result.output
    positions = {r["issue_number"]: r["position"] for r in state._list_drive_queue_local()}
    assert positions[2002] < positions[2001]  # O genuinely runs first now
    assert queued(2001)["after_json"] == [f"{REPO}#2002"]  # forward: T after O
    assert queued(2002)["after_json"] == []


def test_a_reversed_edge_is_never_applied_against_an_in_flight_branch(
    cli, declare, seed, branch_diff,
):
    # A `[branch]` overlap (already running) must never reverse — it started
    # before this add regardless of queue position, so the newcomer always
    # waits on it, exactly like before #3395.
    seed(
        issues={2230: "open"},
        assignments=[{"issue_number": 2230, "status": "running"}],
    )
    from coord.db import get_connection

    get_connection().execute(
        "UPDATE assignments SET branch = 'issue-2230' WHERE issue_number = 2230"
    )
    get_connection().commit()
    branch_diff({"issue-2230": ["coord/drive_queue.py"]})
    declare(2234, "coord/drive_queue.py")

    result = cli("add", REPO, "2234", "--position", "0")

    assert result.exit_code == 0, result.output
    assert queued(2234)["after_json"] == [f"{REPO}#2230"]


# ── #4489/#4497: _fetch_stack_candidates ────────────────────────────────────


def test_fetch_stack_candidates_empty_when_no_repo_opted_in(tmp_path):
    """Costs nothing — no board/gh read at all — when no repo has set
    `pipeline.stacking`, which is every repo's default."""
    import coord.commands.drive_queue as dq
    from coord.drive_queue import STATE_WAITING, BoardView, QueueEntry, entry_key

    config_path = tmp_path / "coordinator.yml"
    config_path.write_text(
        "repos:\n"
        f"  - name: {REPO}\n    github: acme/api\n"
        "machines:\n"
        f"  - name: m\n    host: h\n    repos: [{REPO}]\n"
    )
    e = QueueEntry(
        repo=REPO, issue=1654, position=0,
        after=(entry_key(REPO, 1650),), state=STATE_WAITING,
    )
    assert dq._fetch_stack_candidates([e], BoardView(issues={}), config_path) == {}


def test_fetch_stack_candidates_returns_live_facts_for_the_single_unmet_edge(
    tmp_path, monkeypatch,
):
    import coord.commands.drive_queue as dq
    from coord.branch_model import StackPrereqFacts
    from coord.drive_queue import STATE_WAITING, BoardView, QueueEntry, entry_key

    config_path = tmp_path / "coordinator.yml"
    config_path.write_text(
        "repos:\n"
        f"  - name: {REPO}\n    github: acme/api\n"
        "machines:\n"
        f"  - name: m\n    host: h\n    repos: [{REPO}]\n"
        "pipeline:\n"
        "  stacking:\n"
        f"    {REPO}: true\n"
    )
    dep_key = entry_key(REPO, 1650)
    e = QueueEntry(repo=REPO, issue=1654, position=0, after=(dep_key,), state=STATE_WAITING)
    facts = StackPrereqFacts(
        repo=REPO, issue=1650, branch="issue-1650-x", head_sha="deadbeef",
        pr_open=True, approved=True,
    )
    monkeypatch.setattr("coord.board_service.read_board", lambda: object())
    monkeypatch.setattr(
        "coord.branch_model.gather_stack_prereq_facts",
        lambda dep, *, repo_github_for, board: facts if dep == dep_key else None,
    )
    result = dq._fetch_stack_candidates([e], BoardView(issues={}), config_path)
    assert result == {dep_key: facts}


def test_fetch_stack_candidates_skips_entries_with_two_unmet_edges(
    tmp_path, monkeypatch,
):
    """Bounded like every other `_fetch_live_*` helper: a `waiting` entry
    with more than one still-unmet edge never reaches the live `gh`/board
    read at all — `coord.branch_model.resolve_stacking_base` would decline
    it anyway, so there is nothing worth fetching facts for."""
    import coord.commands.drive_queue as dq
    from coord.drive_queue import STATE_WAITING, BoardView, QueueEntry, entry_key

    config_path = tmp_path / "coordinator.yml"
    config_path.write_text(
        "repos:\n"
        f"  - name: {REPO}\n    github: acme/api\n"
        "machines:\n"
        f"  - name: m\n    host: h\n    repos: [{REPO}]\n"
        "pipeline:\n"
        "  stacking:\n"
        f"    {REPO}: true\n"
    )
    e = QueueEntry(
        repo=REPO, issue=1654, position=0,
        after=(entry_key(REPO, 1650), entry_key(REPO, 1651)), state=STATE_WAITING,
    )

    def exploding_read_board():
        raise AssertionError("read_board must not be called — nothing qualifies")

    monkeypatch.setattr("coord.board_service.read_board", exploding_read_board)
    result = dq._fetch_stack_candidates([e], BoardView(issues={}), config_path)
    assert result == {}
