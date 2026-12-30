"""Tests for coord.state — proposal persistence."""

from __future__ import annotations

import json
import sqlite3
import time
import warnings

import pytest

from coord import db as db_mod
from coord import sql
from coord import state
from coord.models import Proposal
from coord.state import (
    save_proposals,
    load_proposals,
    clear_proposals,
    record_dispatched,
    record_test_verdict,
    record_uat_verdict,
    update_assignment_claude_session_id,
)
from tests import backends
from tests.test_db import (
    AbortOnErrorConn,
    abort_simulating_connection,
    schema_migrated_sqlite_connection,
)


@pytest.fixture
def proposals() -> list[Proposal]:
    return [
        Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=10,
            issue_title="Fix auth",
            rationale="best fit",
            files_likely=["auth.py"],
            briefing="Fix the auth module",
        ),
        Proposal(
            id=2,
            machine_name="server",
            repo_name="shared",
            issue_number=5,
            issue_title="Add logging",
            rationale="only option",
        ),
    ]


class TestStatePersistence:
    def test_save_and_load_roundtrip(self, coord_db, proposals: list[Proposal]) -> None:
        save_proposals(proposals)
        loaded = load_proposals()

        assert len(loaded) == 2
        assert loaded[0].id == 1
        assert loaded[0].machine_name == "laptop"
        assert loaded[0].files_likely == ["auth.py"]
        assert loaded[1].id == 2
        assert loaded[1].briefing == ""

    def test_load_empty_returns_empty(self, coord_db) -> None:
        assert load_proposals() == []

    def test_clear_removes_proposals(self, coord_db, proposals: list[Proposal]) -> None:
        save_proposals(proposals)
        assert len(load_proposals()) == 2
        clear_proposals()
        assert load_proposals() == []

    def test_clear_when_empty_is_noop(self, coord_db) -> None:
        clear_proposals()  # should not raise
        assert load_proposals() == []

    def test_save_replaces_previous(self, coord_db, proposals: list[Proposal]) -> None:
        save_proposals(proposals)
        save_proposals([proposals[0]])  # save only first
        loaded = load_proposals()
        assert len(loaded) == 1
        assert loaded[0].id == 1


class TestClaudeSessionId:
    """#315: claude_session_id column on the assignments table."""

    def test_schema_has_claude_session_id_column(self, coord_db) -> None:
        """The assignments table must have a claude_session_id column."""
        from coord.db import get_connection
        conn = get_connection()
        # #3083: PRAGMA has no Postgres equivalent — sql.table_columns is
        # the seam's portable spelling of "what columns does this table have".
        cols = {name for name, _type in sql.table_columns(conn, "assignments")}
        assert "claude_session_id" in cols, (
            "assignments table is missing claude_session_id column — "
            "check _migrate_add_columns in coord/db.py"
        )

    def test_update_assignment_claude_session_id(self, coord_db) -> None:
        """update_assignment_claude_session_id persists the value on the row."""
        # Insert a minimal assignment row using record_dispatched.
        proposal = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title="Chat test",
            rationale="test",
            briefing="hello",
            type="refinement",
        )
        assignment_id = "test-sess-001"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/api",
        )

        # Starts as NULL.
        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT claude_session_id FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row is not None
        assert row[0] is None

        # Persist the session ID.
        update_assignment_claude_session_id(assignment_id, "ses-xyz-42")

        row = conn.execute(
            "SELECT claude_session_id FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row[0] == "ses-xyz-42"

    def test_update_assignment_claude_session_id_noop_on_missing(self, coord_db) -> None:
        """Calling with a nonexistent assignment_id silently does nothing."""
        update_assignment_claude_session_id("no-such-id", "ses-123")  # must not raise

    def test_update_assignment_claude_session_id_noop_on_empty(self, coord_db) -> None:
        """Calling with empty strings silently does nothing."""
        update_assignment_claude_session_id("", "ses-123")  # must not raise
        update_assignment_claude_session_id("some-id", "")  # must not raise


class TestStopReason:
    """#2316: stop_reason column on the assignments table.

    The enabling persistence step — the agent already sent `stop_reason` on
    every terminal `/status` `completed` entry (see
    `coord.agent.AgentServer.list_assignments`), but the coordinator had
    nowhere to put it and dropped it on receipt. This is the "everything
    else is a read of it" column the issue's classification/comment work
    (coord/agent.py) build on.
    """

    def test_schema_has_stop_reason_column(self, coord_db) -> None:
        """The assignments table must have a stop_reason column."""
        from coord.db import get_connection
        conn = get_connection()
        # #3083: PRAGMA has no Postgres equivalent — sql.table_columns is
        # the seam's portable spelling of "what columns does this table have".
        cols = {name for name, _type in sql.table_columns(conn, "assignments")}
        assert "stop_reason" in cols, (
            "assignments table is missing stop_reason column — "
            "check _migrate_add_columns in coord/db.py"
        )

    def test_update_assignment_stop_reason_persists_the_value(self, coord_db) -> None:
        """update_assignment_stop_reason persists the value on the row."""
        from coord.state import update_assignment_stop_reason

        proposal = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=2316,
            issue_title="Truncation test",
            rationale="test",
            briefing="hello",
        )
        assignment_id = "test-stop-reason-001"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/api",
        )

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT stop_reason FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row is not None
        assert row[0] is None

        update_assignment_stop_reason(assignment_id, "length")

        row = conn.execute(
            "SELECT stop_reason FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row[0] == "length"

    def test_update_assignment_stop_reason_first_writer_wins(self, coord_db) -> None:
        """Idempotent: a second call with a different value is a no-op — a
        terminal row's stop reason cannot change after the fact, so a later
        reconcile tick re-observing the same /status entry must not clobber it."""
        from coord.state import update_assignment_stop_reason

        proposal = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=2316,
            issue_title="Truncation test",
            rationale="test",
            briefing="hello",
        )
        assignment_id = "test-stop-reason-002"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/api",
        )

        update_assignment_stop_reason(assignment_id, "end_turn")
        update_assignment_stop_reason(assignment_id, "length")  # must be ignored

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT stop_reason FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row[0] == "end_turn"

    def test_update_assignment_stop_reason_noop_on_missing(self, coord_db) -> None:
        """Calling with a nonexistent assignment_id silently does nothing."""
        from coord.state import update_assignment_stop_reason

        update_assignment_stop_reason("no-such-id", "length")  # must not raise

    def test_update_assignment_stop_reason_noop_on_empty(self, coord_db) -> None:
        """Calling with empty assignment_id/stop_reason silently does nothing."""
        from coord.state import update_assignment_stop_reason

        update_assignment_stop_reason("", "length")  # must not raise
        update_assignment_stop_reason("some-id", "")  # must not raise


class TestPremiseRechecked:
    """#3339: premise_rechecked_at/premise_rechecked_reason — the explicit
    operator assertion that clears a terminal `refused_premise` row.

    Unlike `refused_policy`, a premise refusal has no mechanical staleness
    check (rewriting the issue's title cannot make a missing prerequisite
    exist — see coord/drive.py's `decide()`), so this pair of columns is the
    ONLY signal that can make `decide()` dispatch fresh work instead of
    dying again on the same old refusal. Written by `coord drive-queue
    clear-refusal`, read back by `coord.drive_state.project` as
    `IssueState.work_premise_rechecked_at`/`_reason`.
    """

    def test_schema_has_premise_rechecked_columns(self, coord_db) -> None:
        from coord.db import get_connection
        conn = get_connection()
        cols = {name for name, _type in sql.table_columns(conn, "assignments")}
        assert "premise_rechecked_at" in cols, (
            "assignments table is missing premise_rechecked_at column — "
            "check _migrate_add_columns in coord/db.py"
        )
        assert "premise_rechecked_reason" in cols

    def test_mark_premise_rechecked_persists_the_value(self, coord_db) -> None:
        from coord.state import mark_premise_rechecked

        proposal = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=3339,
            issue_title="Premise recheck test",
            rationale="test",
            briefing="hello",
        )
        assignment_id = "test-premise-recheck-001"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/api",
        )

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT premise_rechecked_at, premise_rechecked_reason "
            "FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row is not None
        assert row[0] is None
        assert row[1] is None

        mark_premise_rechecked(assignment_id, "quadraui#971 landed")

        row = conn.execute(
            "SELECT premise_rechecked_at, premise_rechecked_reason "
            "FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row[0] is not None
        assert row[1] == "quadraui#971 landed"

    def test_mark_premise_rechecked_overwrites_on_a_second_call(self, coord_db) -> None:
        """Unlike stop_reason's first-writer-wins, a second assertion (e.g.
        correcting a typo'd upstream issue reference) must not be silently
        dropped — the operator's latest word on the matter should stand."""
        from coord.state import mark_premise_rechecked

        proposal = Proposal(
            id=1,
            machine_name="laptop",
            repo_name="api",
            issue_number=3339,
            issue_title="Premise recheck test",
            rationale="test",
            briefing="hello",
        )
        assignment_id = "test-premise-recheck-002"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/api",
        )

        mark_premise_rechecked(assignment_id, "first reason")
        mark_premise_rechecked(assignment_id, "corrected reason")

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT premise_rechecked_reason FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row[0] == "corrected reason"

    def test_mark_premise_rechecked_noop_on_missing(self, coord_db) -> None:
        """Calling with a nonexistent assignment_id silently does nothing."""
        from coord.state import mark_premise_rechecked

        mark_premise_rechecked("no-such-id", "landed")  # must not raise

    def test_mark_premise_rechecked_noop_on_empty(self, coord_db) -> None:
        """Calling with an empty assignment_id/reason silently does nothing."""
        from coord.state import mark_premise_rechecked

        mark_premise_rechecked("", "landed")  # must not raise
        mark_premise_rechecked("some-id", "")  # must not raise


class TestDispatchedByAssignmentId:
    """#2417: dispatched_by_assignment_id — the calling worker's own
    assignment id, captured from $COORD_ASSIGNMENT_ID at dispatch time, so a
    sibling assignment a worker's own turn spawns (`coord acceptance
    author`, `coord fix <other-id>`) is traceable back to the origin row
    instead of only discoverable by grepping the raw worker transcript.
    """

    def test_schema_has_dispatched_by_assignment_id_column(self, coord_db) -> None:
        from coord.db import get_connection
        conn = get_connection()
        # #3083: PRAGMA has no Postgres equivalent — sql.table_columns is
        # the seam's portable spelling of "what columns does this table have".
        cols = {name for name, _type in sql.table_columns(conn, "assignments")}
        assert "dispatched_by_assignment_id" in cols, (
            "assignments table is missing dispatched_by_assignment_id column — "
            "check _migrate_add_columns in coord/db.py"
        )

    def test_record_dispatched_captures_env_when_set(self, coord_db, monkeypatch) -> None:
        """A Proposal-based dispatch (coord fix's `_dispatch_followup`, plain
        `coord assign`, ...) picks up the calling worker's own assignment id
        from $COORD_ASSIGNMENT_ID — i.e. this dispatch happened FROM INSIDE
        that worker's own turn, not typed by a human."""
        monkeypatch.setenv("COORD_ASSIGNMENT_ID", "origin-work-001")
        proposal = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=42,
            issue_title="Fix auth", rationale="x",
        )
        record_dispatched(
            assignment_id="sibling-001", proposal=proposal, repo_github="acme/api",
        )

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT dispatched_by_assignment_id FROM assignments WHERE assignment_id=?",
            ("sibling-001",),
        ).fetchone()
        assert row[0] == "origin-work-001"

    def test_record_dispatched_none_when_env_unset(self, coord_db, monkeypatch) -> None:
        """A human typing `coord assign`/`coord fix` in their own shell never
        has $COORD_ASSIGNMENT_ID set — the column must stay NULL, not read as
        a phantom dispatch-by-worker."""
        monkeypatch.delenv("COORD_ASSIGNMENT_ID", raising=False)
        proposal = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=42,
            issue_title="Fix auth", rationale="x",
        )
        record_dispatched(
            assignment_id="sibling-002", proposal=proposal, repo_github="acme/api",
        )

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT dispatched_by_assignment_id FROM assignments WHERE assignment_id=?",
            ("sibling-002",),
        ).fetchone()
        assert row[0] is None

    def test_record_dispatched_assignment_captures_env_when_set(
        self, coord_db, monkeypatch
    ) -> None:
        """Mirrors the Proposal-path test above for the Assignment-based
        dispatch path (`coord.test_author.dispatch_test_author`'s
        `record_dispatched_assignment` call — the exact path coord-portal#119
        went through: a work session shelling out to `coord acceptance
        author`)."""
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        monkeypatch.setenv("COORD_ASSIGNMENT_ID", "b1b6f90ca426")
        record_dispatched_assignment(
            assignment=Assignment(
                assignment_id="41249c1cebbd", machine_name="precision",
                repo_name="coord-portal", issue_number=16,
                issue_title="[test-author] ms-16 slice #10", type="test-author",
            ),
            repo_github="acme/coord-portal",
        )

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT dispatched_by_assignment_id FROM assignments WHERE assignment_id=?",
            ("41249c1cebbd",),
        ).fetchone()
        assert row[0] == "b1b6f90ca426"

    def test_explicit_value_on_the_dataclass_wins_over_env(
        self, coord_db, monkeypatch
    ) -> None:
        """A caller that already set dispatched_by_assignment_id explicitly
        (none do today, but the seam supports it) is never clobbered by the
        env-derived default."""
        monkeypatch.setenv("COORD_ASSIGNMENT_ID", "some-other-worker")
        proposal = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=42,
            issue_title="Fix auth", rationale="x",
            dispatched_by_assignment_id="explicit-parent",
        )
        record_dispatched(
            assignment_id="sibling-003", proposal=proposal, repo_github="acme/api",
        )

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT dispatched_by_assignment_id FROM assignments WHERE assignment_id=?",
            ("sibling-003",),
        ).fetchone()
        assert row[0] == "explicit-parent"

    def test_audit_summary_names_the_dispatching_assignment(
        self, coord_db, monkeypatch
    ) -> None:
        """#2417's other half: `coord audit`'s default (non-JSON) table must
        show the link too, not just a --json details field — this is what
        let coord-portal#119's dispatch go unnoticed without grepping the raw
        transcript."""
        from coord.state import list_audit_log

        monkeypatch.setenv("COORD_ASSIGNMENT_ID", "origin-work-audit")
        proposal = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=42,
            issue_title="Fix auth", rationale="x",
        )
        record_dispatched(
            assignment_id="sibling-audit-001", proposal=proposal, repo_github="acme/api",
        )

        result = list_audit_log(assignment_id="sibling-audit-001")
        entries = result["entries"]
        assert len(entries) == 1
        assert "dispatched by assignment origin-work-audit" in entries[0]["summary"]
        assert entries[0]["details"]["dispatched_by_assignment_id"] == "origin-work-audit"

    def test_load_dispatched_surfaces_the_field(self, coord_db, monkeypatch) -> None:
        """The board-level reverse-lookup surface (`coord.state.load_dispatched`,
        which both `coord sessions`/`coord log` and the TUI's board payload
        read from) must carry the field so a consumer can find "which
        assignment dispatched me" without a raw-log grep."""
        from coord.state import load_dispatched

        monkeypatch.setenv("COORD_ASSIGNMENT_ID", "origin-work-load")
        proposal = Proposal(
            id=1, machine_name="laptop", repo_name="api", issue_number=42,
            issue_title="Fix auth", rationale="x",
        )
        record_dispatched(
            assignment_id="sibling-load-001", proposal=proposal, repo_github="acme/api",
        )

        rows = {r["assignment_id"]: r for r in load_dispatched()}
        assert rows["sibling-load-001"]["dispatched_by_assignment_id"] == "origin-work-load"


class TestRecordDispatchedAssignmentLockContention:
    """#2538: `_record_dispatched_assignment_local`'s INSERT is the one
    write in that function that's actually load-bearing (unlike the
    best-effort `_record_audit` call alongside it) — a concurrent writer
    (the daemon's own passive tick, another `coord merge`/`coord notify`
    invocation) holding the DB for a moment must not be fatal. It now
    retries transient `database is locked` collisions via
    `coord.db.retry_on_locked` before giving up.
    """

    class _FlakyConn:
        """Wraps a real (in-memory) connection, raising `database is
        locked` on the first *fail_times* `execute()` calls before
        delegating to the real one — simulates a concurrent writer holding
        the DB for a few moments.

        #2726: `_record_dispatched_assignment_local`'s INSERT now goes
        through `coord.sql.execute()`, which calls `conn.cursor()` then
        `cursor.execute()` rather than the sqlite3 connection-level
        `.execute()` shortcut — so `cursor()` must be implemented too, not
        just `execute()`. `__module__` is pinned to `"sqlite3"` so
        `coord.sql.detect_dialect` (keyed off `type(conn).__module__`)
        recognizes this fake as SQLite instead of raising
        `UnsupportedDialectError`.
        """

        __module__ = "sqlite3"

        def __init__(self, real_conn, fail_times: int) -> None:
            self._real = real_conn
            self._fail_times = fail_times
            self.calls = 0

        def cursor(self):
            return self

        def execute(self, *args, **kwargs):
            self.calls += 1
            if self.calls <= self._fail_times:
                import sqlite3

                raise sqlite3.OperationalError("database is locked")
            return self._real.execute(*args, **kwargs)

        def commit(self):
            return self._real.commit()

    def test_retries_through_transient_lock_then_persists(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        flaky = self._FlakyConn(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        record_dispatched_assignment(
            assignment=Assignment(
                assignment_id="ci-fix-2538", machine_name="laptop",
                repo_name="api", issue_number=9, issue_title="[fix-1] thing",
                type="work",
            ),
            repo_github="acme/api",
        )

        assert flaky.calls == 3  # two collisions, then the write that lands
        row = coord_db.execute(
            "SELECT status FROM assignments WHERE assignment_id=?",
            ("ci-fix-2538",),
        ).fetchone()
        assert row is not None, "assignment must be durably recorded once the lock clears"
        assert row["status"] == "running"

    def test_raises_once_the_retry_budget_is_exhausted(
        self, coord_db, monkeypatch
    ) -> None:
        """A lock that never clears within the bounded retry budget must
        still surface to the caller — `coord.auto_loop._dispatch_fix` is
        the layer responsible for turning that into a graceful "declined"
        rather than a crash, not this one silently swallowing it."""
        import sqlite3

        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        flaky = self._FlakyConn(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            record_dispatched_assignment(
                assignment=Assignment(
                    assignment_id="ci-fix-2538-b", machine_name="laptop",
                    repo_name="api", issue_number=9, issue_title="[fix-1] thing",
                    type="work",
                ),
                repo_github="acme/api",
            )


class TestRecordTestVerdictLockContention:
    """#2802: `_record_test_verdict_local`'s UPDATE(s) must ride out
    transient `database is locked` collisions the same way every
    neighbouring write in this module does (#2597/#2538) — the bug report
    was an assignment stranded at `test_state='running'` forever because
    the verdict write lost a lock race and raised straight through the
    caller with nothing left to retry it, since the caller has already run
    the test and has no reason to call back in.
    """

    class _FlakyConn:
        """Like `TestRecordDispatchedAssignmentLockContention._FlakyConn`,
        but also delegates `fetchone`/`fetchall`/etc. to the most recent
        real cursor: `_record_test_verdict_local` issues a `SELECT` right
        after its writes (to resolve the staleness anchor / audit-log
        fields), and `coord.sql.execute` returns the object `.cursor()`
        produced — this fake, standing in for the connection — as if it
        were that cursor, so it must forward the fetch methods too."""

        __module__ = "sqlite3"

        def __init__(self, real_conn, fail_times: int) -> None:
            self._real = real_conn
            self._fail_times = fail_times
            self.calls = 0
            self._last_cursor = None

        def cursor(self):
            return self

        def execute(self, *args, **kwargs):
            self.calls += 1
            if self.calls <= self._fail_times:
                import sqlite3

                raise sqlite3.OperationalError("database is locked")
            self._last_cursor = self._real.execute(*args, **kwargs)
            return self._last_cursor

        def commit(self):
            return self._real.commit()

        def __getattr__(self, name):
            if self._last_cursor is not None:
                return getattr(self._last_cursor, name)
            raise AttributeError(name)

    @staticmethod
    def _seed_assignment(coord_db, *, assignment_id="aid-lock") -> None:
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title, test_state) VALUES (?, 'm1', 'api', 1, 't', 'running')",
            (assignment_id,),
        )
        coord_db.commit()

    def test_retries_through_transient_lock_then_persists(
        self, coord_db, monkeypatch
    ) -> None:
        self._seed_assignment(coord_db)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        flaky = self._FlakyConn(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        record_test_verdict(assignment_id="aid-lock", test_state="passed")

        # Two collisions absorbed before the write lands — `_write` issues
        # more than one statement (test_state + the smoke_test mirror), so
        # this checks "retried at all" rather than pinning an exact count
        # that would drift with unrelated statements added to the writer.
        assert flaky.calls >= 3
        row = coord_db.execute(
            "SELECT test_state, smoke_test FROM assignments WHERE assignment_id=?",
            ("aid-lock",),
        ).fetchone()
        assert row is not None
        assert row["test_state"] == "passed", (
            "a verdict must land once the lock clears — never stranded at "
            "'running' by a lock collision"
        )
        assert row["smoke_test"] == "pass"

    def test_raises_once_the_retry_budget_is_exhausted(
        self, coord_db, monkeypatch
    ) -> None:
        """A lock that never clears must still surface to the caller
        (`notify.py`'s drain, which already knows how to log and move on)
        rather than being silently swallowed here — swallowing it would
        make the row look successfully updated when it wasn't."""
        self._seed_assignment(coord_db, assignment_id="aid-lock-b")
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        flaky = self._FlakyConn(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            record_test_verdict(assignment_id="aid-lock-b", test_state="passed")

        row = coord_db.execute(
            "SELECT test_state FROM assignments WHERE assignment_id=?",
            ("aid-lock-b",),
        ).fetchone()
        assert row is not None
        assert row["test_state"] == "running", (
            "the exhausted-retry row must be left exactly where the existing "
            "stuck-test_state='running' self-heal (coord/diagnose.py, "
            "coord/merge_queue.py's staleness window) already knows to find it"
        )


class TestRecordDispatchedAssignmentBranch:
    """#557: record_dispatched_assignment must persist the branch column so
    coord reattach can find it for the remote push-back finalize."""

    def test_branch_persisted_when_set(self, coord_db) -> None:
        """A fix/rework assignment created with branch=<name> must have that
        branch written to the DB row, not left as NULL."""
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment, get_connection

        assignment = Assignment(
            machine_name="precision",
            repo_name="myrepo",
            issue_number=514,
            issue_title="[fix-1] migrate terminal",
            assignment_id="971a1947ad91",
            status="running",
            branch="issue-514-migrate-terminal-onto-quadraui",
            type="work",
            provider_name="claude-pty",
            dispatched_at=0.0,
        )
        record_dispatched_assignment(
            assignment=assignment,
            repo_github="acme/myrepo",
        )

        conn = get_connection()
        row = conn.execute(
            "SELECT branch FROM assignments WHERE assignment_id=?",
            ("971a1947ad91",),
        ).fetchone()
        assert row is not None
        assert row[0] == "issue-514-migrate-terminal-onto-quadraui", (
            "record_dispatched_assignment must persist assignment.branch to the DB"
        )

    def test_branch_none_when_not_set(self, coord_db) -> None:
        """A review assignment (branch=None) must leave the DB branch as NULL."""
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment, get_connection

        assignment = Assignment(
            machine_name="precision",
            repo_name="myrepo",
            issue_number=514,
            issue_title="[review] migrate terminal",
            assignment_id="6873d9f346d0",
            status="running",
            branch=None,
            type="review",
            provider_name="claude-pty",
            dispatched_at=0.0,
        )
        record_dispatched_assignment(
            assignment=assignment,
            repo_github="acme/myrepo",
        )

        conn = get_connection()
        row = conn.execute(
            "SELECT branch FROM assignments WHERE assignment_id=?",
            ("6873d9f346d0",),
        ).fetchone()
        assert row is not None
        assert row[0] is None

    def test_redispatch_does_not_clear_existing_branch(self, coord_db) -> None:
        """ON CONFLICT: re-dispatching with branch=None must not overwrite a
        branch that was already recorded (COALESCE guard)."""
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment, get_connection

        # First dispatch — with a branch.
        assignment_v1 = Assignment(
            machine_name="precision",
            repo_name="myrepo",
            issue_number=1,
            issue_title="First dispatch",
            assignment_id="abc123",
            status="running",
            branch="issue-1-some-branch",
            type="work",
            dispatched_at=0.0,
        )
        record_dispatched_assignment(assignment=assignment_v1, repo_github="acme/myrepo")

        # Re-dispatch without a branch (e.g. a retry that doesn't know the branch).
        assignment_v2 = Assignment(
            machine_name="precision",
            repo_name="myrepo",
            issue_number=1,
            issue_title="Re-dispatch",
            assignment_id="abc123",
            status="running",
            branch=None,
            type="work",
            dispatched_at=1.0,
        )
        record_dispatched_assignment(assignment=assignment_v2, repo_github="acme/myrepo")

        conn = get_connection()
        row = conn.execute(
            "SELECT branch FROM assignments WHERE assignment_id=?",
            ("abc123",),
        ).fetchone()
        assert row is not None
        assert row[0] == "issue-1-some-branch", (
            "COALESCE must prevent a branch-less re-dispatch from clearing the existing branch"
        )


class TestReconcileBoardWriteHelpers:
    """#611/#609: targeted, idempotent UPDATE helpers used by the
    reconcile-merges sweep."""

    def _insert_done_work(
        self,
        *,
        assignment_id: str,
        branch: str | None,
        status: str = "done",
        review_state: str | None = None,
        assignment_type: str = "work",
    ) -> None:
        from coord.db import get_connection
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        assignment = Assignment(
            machine_name="laptop",
            repo_name="myrepo",
            issue_number=42,
            issue_title="t",
            assignment_id=assignment_id,
            status=status,
            branch=branch,
            type=assignment_type,
            dispatched_at=0.0,
        )
        record_dispatched_assignment(
            assignment=assignment, repo_github="acme/myrepo"
        )
        # record_dispatched_assignment always inserts status='running' (it
        # mirrors a fresh dispatch); set the desired terminal status directly.
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status=? WHERE assignment_id=?",
            (status, assignment_id),
        )
        if review_state is not None:
            conn.execute(
                "UPDATE assignments SET review_state=? WHERE assignment_id=?",
                (review_state, assignment_id),
            )
        conn.commit()

    def test_update_assignment_branch_backfills_when_empty(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import update_assignment_branch

        self._insert_done_work(assignment_id="bf1", branch=None)
        update_assignment_branch("bf1", "issue-42-fix")

        conn = get_connection()
        row = conn.execute(
            "SELECT branch FROM assignments WHERE assignment_id=?", ("bf1",)
        ).fetchone()
        assert row[0] == "issue-42-fix"

    def test_update_assignment_branch_does_not_clobber_existing(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import update_assignment_branch

        self._insert_done_work(assignment_id="bf2", branch="issue-42-original")
        update_assignment_branch("bf2", "issue-42-other")

        conn = get_connection()
        row = conn.execute(
            "SELECT branch FROM assignments WHERE assignment_id=?", ("bf2",)
        ).fetchone()
        assert row[0] == "issue-42-original"

    def test_update_assignment_branch_noop_on_empty_args(self, coord_db) -> None:
        from coord.state import update_assignment_branch

        update_assignment_branch("", "x")  # must not raise
        update_assignment_branch("some-id", "")  # must not raise

    def test_mark_assignment_merged_flips_done(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import mark_assignment_merged

        self._insert_done_work(assignment_id="mg1", branch="issue-42-fix")
        mark_assignment_merged("mg1")

        conn = get_connection()
        row = conn.execute(
            "SELECT status FROM assignments WHERE assignment_id=?", ("mg1",)
        ).fetchone()
        assert row[0] == "merged"

    def test_mark_assignment_merged_only_acts_on_done(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import mark_assignment_merged

        self._insert_done_work(
            assignment_id="mg2", branch="issue-42-fix", status="running"
        )
        mark_assignment_merged("mg2")

        conn = get_connection()
        row = conn.execute(
            "SELECT status FROM assignments WHERE assignment_id=?", ("mg2",)
        ).fetchone()
        assert row[0] == "running"

    def test_mark_assignment_merged_noop_on_empty_id(self, coord_db) -> None:
        from coord.state import mark_assignment_merged

        mark_assignment_merged("")  # must not raise

    def test_mark_work_review_settled_clears_pending(self, coord_db) -> None:
        """#951: a type=work row's review_state='pending' ghost flips to 'done'."""
        from coord.db import get_connection
        from coord.state import mark_work_review_settled

        self._insert_done_work(
            assignment_id="wrs1",
            branch="issue-42-fix",
            status="merged",
            review_state="pending",
        )
        mark_work_review_settled("wrs1")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?", ("wrs1",)
        ).fetchone()
        assert row[0] == "done"

    def test_mark_work_review_settled_only_acts_on_pending(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import mark_work_review_settled

        self._insert_done_work(
            assignment_id="wrs2",
            branch="issue-42-fix",
            status="merged",
            review_state="dispatched",
        )
        mark_work_review_settled("wrs2")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?", ("wrs2",)
        ).fetchone()
        assert row[0] == "dispatched"

    def test_mark_work_review_settled_ignores_non_work_type(self, coord_db) -> None:
        """Only type='work' rows are in scope — siblings are settled elsewhere (#894)."""
        from coord.db import get_connection
        from coord.state import mark_work_review_settled

        self._insert_done_work(
            assignment_id="wrs3",
            branch="issue-42-fix",
            status="done",
            review_state="pending",
            assignment_type="review",
        )
        mark_work_review_settled("wrs3")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?", ("wrs3",)
        ).fetchone()
        assert row[0] == "pending"

    def test_mark_work_review_settled_noop_on_empty_id(self, coord_db) -> None:
        from coord.state import mark_work_review_settled

        mark_work_review_settled("")  # must not raise

    def test_reset_work_review_state_covers_test_author(self, coord_db) -> None:
        """#1180: coord diagnose --stage review --reset routes through here
        regardless of which type the stage's `latest` row was — a wedged
        test-author row must actually get reset, not silently no-op. The
        caller (coord/diagnose.py) always knows the specific row being
        diagnosed, so it passes assignment_id for test-author/mock-author."""
        from coord.db import get_connection
        from coord.state import reset_work_review_state

        self._insert_done_work(
            assignment_id="ta-reset",
            branch="test-author-ms-37-slice-1115",
            status="done",
            review_state="done",
            assignment_type="test-author",
        )
        updated = reset_work_review_state("myrepo", 42, assignment_id="ta-reset")

        assert updated == 1
        conn = get_connection()
        row = conn.execute(
            "SELECT review_state, review_verdict FROM assignments "
            "WHERE assignment_id=?",
            ("ta-reset",),
        ).fetchone()
        assert row[0] == "pending"
        assert row[1] is None

    def test_reset_work_review_state_covers_mock_author(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import reset_work_review_state

        self._insert_done_work(
            assignment_id="ma-reset",
            branch="mock-author-ms-1",
            status="done",
            review_state="done",
            assignment_type="mock-author",
        )
        reset_work_review_state("myrepo", 42, assignment_id="ma-reset")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?",
            ("ma-reset",),
        ).fetchone()
        assert row[0] == "pending"

    def test_reset_work_review_state_still_ignores_review_type(self, coord_db) -> None:
        """The reset is issue-scoped over work/plan/test-author/mock-author —
        the type='review' rows themselves are handled by the sibling
        delete_assignments_for_issue call, not this function."""
        from coord.db import get_connection
        from coord.state import reset_work_review_state

        self._insert_done_work(
            assignment_id="rv-untouched",
            branch="issue-42-fix",
            status="done",
            review_state="done",
            assignment_type="review",
        )
        reset_work_review_state("myrepo", 42, assignment_id="rv-untouched")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?",
            ("rv-untouched",),
        ).fetchone()
        assert row[0] == "done"

    def test_reset_work_review_state_without_assignment_id_ignores_test_author(
        self, coord_db
    ) -> None:
        """Backward-compat default: no assignment_id given → test-author/
        mock-author rows are left untouched entirely (never issue-wide
        blasted) rather than risk wiping a sibling slice's approval."""
        from coord.db import get_connection
        from coord.state import reset_work_review_state

        self._insert_done_work(
            assignment_id="ta-noid",
            branch="test-author-ms-37-slice-1115",
            status="done",
            review_state="done",
            assignment_type="test-author",
        )
        updated = reset_work_review_state("myrepo", 42)

        assert updated == 0
        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?",
            ("ta-noid",),
        ).fetchone()
        assert row[0] == "done"

    def test_reset_work_review_state_multi_slice_does_not_wipe_sibling_approval(
        self, coord_db
    ) -> None:
        """#1180 review finding: a milestone tracking issue with multiple
        test-author slices (sharing issue_number) must only have the
        *targeted* slice's review reset — a sibling's genuinely approved
        review_verdict must survive untouched."""
        from coord.db import get_connection
        from coord.state import reset_work_review_state

        self._insert_done_work(
            assignment_id="ta-wedged",
            branch="test-author-ms-37-slice-1115",
            status="done",
            review_state="done",
            assignment_type="test-author",
        )
        self._insert_done_work(
            assignment_id="ta-approved",
            branch="test-author-ms-37-slice-1116",
            status="done",
            review_state="done",
            assignment_type="test-author",
        )
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET review_verdict='approve' WHERE assignment_id=?",
            ("ta-approved",),
        )
        conn.commit()

        updated = reset_work_review_state("myrepo", 42, assignment_id="ta-wedged")

        assert updated == 1
        wedged = conn.execute(
            "SELECT review_state, review_verdict FROM assignments WHERE assignment_id=?",
            ("ta-wedged",),
        ).fetchone()
        assert wedged[0] == "pending"
        assert wedged[1] is None
        sibling = conn.execute(
            "SELECT review_state, review_verdict FROM assignments WHERE assignment_id=?",
            ("ta-approved",),
        ).fetchone()
        assert sibling[0] == "done"
        assert sibling[1] == "approve"

    def _insert_review_row(
        self,
        *,
        assignment_id: str,
        branch: str,
        review_of_assignment_id: str | None = None,
        review_target: str | None = None,
        issue_number: int = 42,
    ) -> None:
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        review = Assignment(
            machine_name="laptop",
            repo_name="myrepo",
            issue_number=issue_number,
            issue_title="t",
            assignment_id=assignment_id,
            status="done",
            branch=branch,
            type="review",
            dispatched_at=0.0,
            review_of_assignment_id=review_of_assignment_id,
            review_target=review_target,
        )
        record_dispatched_assignment(assignment=review, repo_github="acme/myrepo")

    def test_delete_assignments_for_issue_scopes_review_by_review_of_assignment_id(
        self, coord_db
    ) -> None:
        """#1180: same aliasing hazard as reset_work_review_state — a
        milestone tracking issue with multiple test-author slices has one
        type='review' row per slice, all sharing issue_number. Deleting one
        slice's wedged review must not delete a sibling's already-approved
        review row."""
        from coord.db import get_connection
        from coord.state import delete_assignments_for_issue

        self._insert_review_row(
            assignment_id="rv-wedged",
            branch="test-author-ms-37-slice-1115",
            review_of_assignment_id="ta-wedged",
        )
        self._insert_review_row(
            assignment_id="rv-approved",
            branch="test-author-ms-37-slice-1116",
            review_of_assignment_id="ta-approved",
        )

        deleted = delete_assignments_for_issue(
            "myrepo", 42, types=("review",), review_of_assignment_id="ta-wedged"
        )

        assert deleted == 1
        conn = get_connection()
        remaining = conn.execute(
            "SELECT assignment_id FROM assignments WHERE type='review' ORDER BY assignment_id"
        ).fetchall()
        assert [r[0] for r in remaining] == ["rv-approved"]

    def test_delete_assignments_for_issue_without_filter_deletes_all(
        self, coord_db
    ) -> None:
        """Backward compat: omitting review_of_assignment_id preserves the
        original issue-wide blast (the pre-#1180 behavior for plain
        work/plan issues, where it's safe)."""
        from coord.db import get_connection
        from coord.state import delete_assignments_for_issue

        self._insert_review_row(
            assignment_id="rv-a", branch="issue-42-fix", review_of_assignment_id="w1",
        )
        self._insert_review_row(
            assignment_id="rv-b", branch="issue-42-fix", review_of_assignment_id="w1",
        )

        deleted = delete_assignments_for_issue("myrepo", 42, types=("review",))

        assert deleted == 2
        conn = get_connection()
        remaining = conn.execute(
            "SELECT assignment_id FROM assignments WHERE type='review'"
        ).fetchall()
        assert remaining == []

    def test_delete_assignments_for_issue_by_own_assignment_id(
        self, coord_db
    ) -> None:
        """#4427: a size-triage leg's `type='review'` row carries no
        `review_of_assignment_id` FK at all (it never reviewed another
        assignment) — `assignment_id` lets a caller delete that ONE row by
        its own id instead, leaving a sibling `type='review'` row for the
        same issue untouched."""
        from coord.db import get_connection
        from coord.state import delete_assignments_for_issue

        self._insert_review_row(
            assignment_id="size-triage-leg",
            branch="main",
            review_target="size-triage-77",
            issue_number=77,
        )
        self._insert_review_row(
            assignment_id="rv-other",
            branch="issue-77-fix",
            review_of_assignment_id="w1",
            issue_number=77,
        )

        deleted = delete_assignments_for_issue(
            "myrepo", 77, types=("review",), assignment_id="size-triage-leg",
        )

        assert deleted == 1
        conn = get_connection()
        remaining = conn.execute(
            "SELECT assignment_id FROM assignments WHERE type='review' ORDER BY assignment_id"
        ).fetchall()
        assert [r[0] for r in remaining] == ["rv-other"]

    def test_count_review_rows_for_reset_by_assignment_id(self, coord_db) -> None:
        """#4427: the re-read verification half of the same size-triage
        delete — counts by the row's own id rather than the FK."""
        from coord.state import count_review_rows_for_reset

        self._insert_review_row(
            assignment_id="size-triage-leg",
            branch="main",
            review_target="size-triage-77",
            issue_number=77,
        )

        assert (
            count_review_rows_for_reset(
                "myrepo", 77, assignment_id="size-triage-leg",
            )
            == 1
        )
        assert (
            count_review_rows_for_reset(
                "myrepo", 77, assignment_id="no-such-id",
            )
            == 0
        )


class TestPromoteAdvisoryWithCommits:
    """#3099: `coord.smoke.dispatch_pending_smoke` used to skip every
    ``status='advisory'`` row unconditionally (``if completed.status !=
    'done': continue``), even the #1357 false-positive shape where the
    branch demonstrably carries commits — `coord drive --accept-advisory`
    accepts that row and falls through to Test/Review/Merge, but the daemon
    never actually dispatched Test for it, so nothing downstream ever
    moved. `promote_advisory_with_commits` is the DB-level fix: it undoes
    the mis-classification directly, and this class covers its four
    contractual guarantees in isolation from the smoke-dispatch call site
    (covered separately in tests/test_smoke.py)."""

    def _insert_advisory_work(
        self,
        *,
        assignment_id: str,
        branch: str | None = "issue-3099-x",
        review_state: str | None = None,
    ) -> None:
        from coord.db import get_connection
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        assignment = Assignment(
            machine_name="laptop",
            repo_name="myrepo",
            issue_number=3099,
            issue_title="t",
            assignment_id=assignment_id,
            status="advisory",
            branch=branch,
            type="work",
            dispatched_at=0.0,
        )
        record_dispatched_assignment(assignment=assignment, repo_github="acme/myrepo")
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='advisory' WHERE assignment_id=?",
            (assignment_id,),
        )
        if review_state is not None:
            conn.execute(
                "UPDATE assignments SET review_state=? WHERE assignment_id=?",
                (review_state, assignment_id),
            )
        conn.commit()

    def test_promotes_advisory_to_done_and_clears_advisory_review_state(
        self, coord_db
    ) -> None:
        from coord.db import get_connection
        from coord.state import promote_advisory_with_commits

        self._insert_advisory_work(assignment_id="adv-1", review_state="advisory")

        updated = promote_advisory_with_commits("adv-1")

        assert updated is True
        conn = get_connection()
        row = conn.execute(
            "SELECT status, review_state FROM assignments WHERE assignment_id=?",
            ("adv-1",),
        ).fetchone()
        assert row[0] == "done"
        assert row[1] is None

    def test_leaves_a_non_advisory_review_state_untouched(self, coord_db) -> None:
        """Only the specific 'advisory' stamp (reconcile.py's own #448
        downgrade write) is cleared — a row that had already progressed to
        review_state='dispatched'/'done' some other way must not be
        silently reset."""
        from coord.db import get_connection
        from coord.state import promote_advisory_with_commits

        self._insert_advisory_work(assignment_id="adv-2", review_state="dispatched")

        promote_advisory_with_commits("adv-2")

        conn = get_connection()
        row = conn.execute(
            "SELECT status, review_state FROM assignments WHERE assignment_id=?",
            ("adv-2",),
        ).fetchone()
        assert row[0] == "done"
        assert row[1] == "dispatched"

    def test_is_a_noop_when_status_is_not_advisory(self, coord_db) -> None:
        """Scoped `WHERE status='advisory'` guard: calling this on a row
        some other writer already resolved a different way (a human's
        `coord retry`, a race) must not clobber that outcome."""
        from coord.db import get_connection
        from coord.state import promote_advisory_with_commits

        self._insert_advisory_work(assignment_id="adv-3")
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='failed' WHERE assignment_id=?",
            ("adv-3",),
        )
        conn.commit()

        updated = promote_advisory_with_commits("adv-3")

        assert updated is False
        row = conn.execute(
            "SELECT status FROM assignments WHERE assignment_id=?", ("adv-3",)
        ).fetchone()
        assert row[0] == "failed"

    def test_returns_false_for_unknown_assignment_id(self, coord_db) -> None:
        from coord.state import promote_advisory_with_commits

        assert promote_advisory_with_commits("does-not-exist") is False


class TestResetWedgedTestAuthorReview:
    """#1180: repairs a test-author/mock-author row whose review_state was
    stamped 'done' by a pre-#1150 work_is_terminal false positive (tracking-
    issue aliasing), leaving it permanently invisible to both
    dispatch_pending_reviews (which only reconsiders review_state in (None,
    'pending')) and the merge gate (which requires a real approved
    type='review' row)."""

    def _insert(
        self,
        *,
        assignment_id: str,
        assignment_type: str = "test-author",
        review_state: str | None = "done",
        review_verdict: str | None = None,
    ) -> None:
        from coord.db import get_connection
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        assignment = Assignment(
            machine_name="laptop",
            repo_name="myrepo",
            issue_number=1117,
            issue_title="t",
            assignment_id=assignment_id,
            status="done",
            branch="test-author-ms-37-slice-1115",
            type=assignment_type,
            dispatched_at=0.0,
        )
        record_dispatched_assignment(assignment=assignment, repo_github="acme/myrepo")
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', review_state=?, review_verdict=? "
            "WHERE assignment_id=?",
            (review_state, review_verdict, assignment_id),
        )
        conn.commit()

    def test_resets_wedged_test_author_row(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import reset_wedged_test_author_review

        self._insert(assignment_id="ta-w1")
        reset_wedged_test_author_review("ta-w1")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?",
            ("ta-w1",),
        ).fetchone()
        assert row[0] == "pending"

    def test_resets_wedged_mock_author_row(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import reset_wedged_test_author_review

        self._insert(assignment_id="ma-w1", assignment_type="mock-author")
        reset_wedged_test_author_review("ma-w1")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?",
            ("ma-w1",),
        ).fetchone()
        assert row[0] == "pending"

    def test_ignores_row_with_a_captured_verdict(self, coord_db) -> None:
        """A non-NULL review_verdict means a real review ran — not wedged."""
        from coord.db import get_connection
        from coord.state import reset_wedged_test_author_review

        self._insert(assignment_id="ta-w2", review_verdict="approve")
        reset_wedged_test_author_review("ta-w2")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?",
            ("ta-w2",),
        ).fetchone()
        assert row[0] == "done"

    def test_ignores_row_not_review_state_done(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import reset_wedged_test_author_review

        self._insert(assignment_id="ta-w3", review_state="pending")
        reset_wedged_test_author_review("ta-w3")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?",
            ("ta-w3",),
        ).fetchone()
        assert row[0] == "pending"

    def test_ignores_non_test_author_type(self, coord_db) -> None:
        """type='work' rows are out of scope — this helper is scoped to the
        JIT test-author/mock-author aliasing bug shape only."""
        from coord.db import get_connection
        from coord.state import reset_wedged_test_author_review

        self._insert(assignment_id="wk-w1", assignment_type="work")
        reset_wedged_test_author_review("wk-w1")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_state FROM assignments WHERE assignment_id=?",
            ("wk-w1",),
        ).fetchone()
        assert row[0] == "done"

    def test_noop_on_empty_id(self, coord_db) -> None:
        from coord.state import reset_wedged_test_author_review

        reset_wedged_test_author_review("")  # must not raise


class TestRepointReviewOfAssignmentId:
    """#3891: re-parents a ``type='review'`` row's ``review_of_assignment_id``
    onto a different work round — used by
    ``coord.auto_loop.propagate_review_verdict`` when a SCOPED re-review's
    recorded parent is a superseded round rather than the one it actually
    reviewed."""

    def _insert_review(self, *, assignment_id: str, review_of: str) -> None:
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        assignment = Assignment(
            machine_name="laptop",
            repo_name="myrepo",
            issue_number=1,
            issue_title="[review] t",
            assignment_id=assignment_id,
            status="done",
            branch="issue-1-fix",
            type="review",
            review_of_assignment_id=review_of,
            dispatched_at=0.0,
        )
        record_dispatched_assignment(assignment=assignment, repo_github="acme/myrepo")

    def test_repoints_a_review_row(self, coord_db) -> None:
        from coord.db import get_connection
        from coord.state import repoint_review_of_assignment_id

        self._insert_review(assignment_id="r-1", review_of="w-1")
        repoint_review_of_assignment_id("r-1", "fix-1")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_of_assignment_id FROM assignments WHERE assignment_id=?",
            ("r-1",),
        ).fetchone()
        assert row[0] == "fix-1"

    def test_ignores_non_review_type(self, coord_db) -> None:
        """Only ``type='review'`` rows may be re-parented — a work row's own
        ``review_of_assignment_id`` (which fix rounds use to point BACK at
        the work they fix) is a different field semantically and must never
        be touched by this helper."""
        from coord.db import get_connection
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment, repoint_review_of_assignment_id

        assignment = Assignment(
            machine_name="laptop",
            repo_name="myrepo",
            issue_number=1,
            issue_title="[fix-1] t",
            assignment_id="fix-1",
            status="done",
            branch="issue-1-fix",
            type="work",
            review_of_assignment_id="w-1",
            dispatched_at=0.0,
        )
        record_dispatched_assignment(assignment=assignment, repo_github="acme/myrepo")
        repoint_review_of_assignment_id("fix-1", "something-else")

        conn = get_connection()
        row = conn.execute(
            "SELECT review_of_assignment_id FROM assignments WHERE assignment_id=?",
            ("fix-1",),
        ).fetchone()
        assert row[0] == "w-1"

    def test_noop_on_missing_row(self, coord_db) -> None:
        from coord.state import repoint_review_of_assignment_id

        repoint_review_of_assignment_id("no-such-id", "fix-1")  # must not raise

    def test_noop_on_empty_ids(self, coord_db) -> None:
        from coord.state import repoint_review_of_assignment_id

        self._insert_review(assignment_id="r-2", review_of="w-1")
        repoint_review_of_assignment_id("", "fix-1")
        repoint_review_of_assignment_id("r-2", "")

        from coord.db import get_connection
        conn = get_connection()
        row = conn.execute(
            "SELECT review_of_assignment_id FROM assignments WHERE assignment_id=?",
            ("r-2",),
        ).fetchone()
        assert row[0] == "w-1"


class TestRecordDispatchedBranch:
    """#706: _record_dispatched_local must persist the branch column so
    completed work rows are never branch=NULL in the TUI."""

    def test_branch_derived_from_issue_title(self, coord_db) -> None:
        """branch is set to issue-{N}-{slug} when target_branch is not set."""
        from coord.agent import _slugify
        from coord.db import get_connection
        from coord.state import record_dispatched

        proposal = Proposal(
            id=1,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=706,
            issue_title="Record the work branch at dispatch",
            rationale="test",
            briefing="fix it",
            type="work",
        )
        assignment_id = "aid-706-auto"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

        conn = get_connection()
        row = conn.execute(
            "SELECT branch FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row is not None
        expected = f"issue-706-{_slugify('Record the work branch at dispatch')}"
        assert row[0] == expected, (
            f"branch should be {expected!r}, got {row[0]!r}"
        )

    def test_explicit_target_branch_is_used(self, coord_db) -> None:
        """When proposal.target_branch is set, that branch is recorded instead."""
        from coord.db import get_connection
        from coord.state import record_dispatched

        proposal = Proposal(
            id=2,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=706,
            issue_title="This title would normally be slugified",
            rationale="test",
            briefing="fix it",
            type="work",
            target_branch="issue-706-explicit-branch-override",
        )
        assignment_id = "aid-706-explicit"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

        conn = get_connection()
        row = conn.execute(
            "SELECT branch FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row is not None
        assert row[0] == "issue-706-explicit-branch-override", (
            "proposal.target_branch must be persisted verbatim"
        )

    def test_redispatch_does_not_clobber_branch(self, coord_db) -> None:
        """ON CONFLICT(assignment_id) DO NOTHING: a second call with the same
        assignment_id must NOT overwrite the branch that was already stored."""
        from coord.db import get_connection
        from coord.state import record_dispatched

        proposal_v1 = Proposal(
            id=3,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=706,
            issue_title="First dispatch",
            rationale="test",
            type="work",
        )
        assignment_id = "aid-706-nodupe"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal_v1,
            repo_github="acme/myrepo",
        )

        # Second call with a different title (would produce a different slug).
        proposal_v2 = Proposal(
            id=3,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=706,
            issue_title="Different title on redispatch",
            rationale="test",
            type="work",
        )
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal_v2,
            repo_github="acme/myrepo",
        )

        conn = get_connection()
        row = conn.execute(
            "SELECT branch FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        assert row is not None
        # Must still carry the FIRST dispatch's branch.
        from coord.agent import _slugify
        assert row[0] == f"issue-706-{_slugify('First dispatch')}", (
            "ON CONFLICT DO NOTHING must leave the original branch untouched"
        )


class TestRecordDispatchedMode:
    """#4233 (replacing #3681's label-only rule): _record_dispatched_local
    always records `mode="single"` on a freshly-dispatched row, regardless
    of the `coord:workflow`/`ultracode`/`coord:tranche` opt-in labels — the
    label decides what `coord.dispatch` tells the worker to attempt, not
    what this column records. `mode` only moves once a phase is actually
    observed — see `TestRecordWorkflowPhase` below."""

    def test_opted_in_work_leg_records_single_until_a_phase_runs(
        self, coord_db
    ) -> None:
        from coord.agent import WORKFLOW_LEG_LABEL
        from coord.state import load_assignment_mode, record_dispatched

        proposal = Proposal(
            id=10,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=3681,
            issue_title="Run this as a workflow",
            rationale="test",
            briefing="run it as a workflow",
            type="work",
            issue_labels=[WORKFLOW_LEG_LABEL],
        )
        assignment_id = "aid-3681-workflow"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

        assert load_assignment_mode(assignment_id) == "single"

    def test_opted_in_work_leg_surfaces_single_on_board_until_a_phase_runs(
        self, coord_db
    ) -> None:
        """The `mode` column must reach the actual board row
        (`coord.state.build_board`, via `coord._board_mapping.
        row_to_assignment`) -- not just `load_assignment_mode`'s own
        single-row read -- since that's the path the `/board` JSON payload
        and the TUI/dashboard go through."""
        from coord.agent import WORKFLOW_LEG_LABEL
        from coord.state import build_board, record_dispatched

        proposal = Proposal(
            id=13,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=3686,
            issue_title="Run this as a workflow too",
            rationale="test",
            briefing="run it as a workflow",
            type="work",
            issue_labels=[WORKFLOW_LEG_LABEL],
        )
        assignment_id = "aid-3686-workflow-board"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

        board = build_board()
        row = next(a for a in board.active if a.assignment_id == assignment_id)
        assert row.mode == "single"
        assert row.phases == []
        assert row.mode_degraded_reason is None

    def test_ultracode_work_leg_records_single_until_a_phase_runs(
        self, coord_db
    ) -> None:
        """#3722: `ultracode` implies the `coord:workflow` opt-in, but that
        alone still isn't enough to record "workflow" (#4233)."""
        from coord.state import load_assignment_mode, record_dispatched

        proposal = Proposal(
            id=14,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=3722,
            issue_title="Run this as a workflow via ultracode",
            rationale="test",
            briefing="run it thoroughly",
            type="work",
            issue_labels=["ultracode"],
        )
        assignment_id = "aid-3722-ultracode"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

        assert load_assignment_mode(assignment_id) == "single"

    def test_tranche_work_leg_records_single_until_a_phase_runs(
        self, coord_db
    ) -> None:
        """#4128: `coord:tranche` implies the `coord:workflow` opt-in, but
        (#4233) that alone still isn't enough to record "workflow" —
        `AssignmentSpec.tranche` (the wire field) is the separate question
        of which template a workflow leg runs."""
        from coord.state import load_assignment_mode, record_dispatched

        proposal = Proposal(
            id=15,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=4128,
            issue_title="Pilot the tranche template",
            rationale="test",
            briefing="run the tranche workflow",
            type="work",
            issue_labels=["coord:tranche"],
        )
        assignment_id = "aid-4128-tranche"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

        assert load_assignment_mode(assignment_id) == "single"

    def test_normal_work_leg_records_single(self, coord_db) -> None:
        from coord.state import load_assignment_mode, record_dispatched

        proposal = Proposal(
            id=11,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=3682,
            issue_title="A perfectly ordinary work leg",
            rationale="test",
            briefing="fix it",
            type="work",
        )
        assignment_id = "aid-3682-single"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

        assert load_assignment_mode(assignment_id) == "single"

    def test_label_on_non_work_proposal_does_not_opt_in(self, coord_db) -> None:
        """The `coord:workflow` label only opts in a `type="work"` dispatch
        (mirrors `coord.dispatch`'s own `proposal.type == "work"` gate for
        the wire-payload flag) — a review/test/fix leg carrying the same
        label (e.g. because it shares the underlying GitHub issue) must
        still record "single"."""
        from coord.agent import WORKFLOW_LEG_LABEL
        from coord.state import load_assignment_mode, record_dispatched

        proposal = Proposal(
            id=12,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=3683,
            issue_title="A review leg on a workflow issue",
            rationale="test",
            briefing="review it",
            type="review",
            issue_labels=[WORKFLOW_LEG_LABEL],
        )
        assignment_id = "aid-3683-review"
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

        assert load_assignment_mode(assignment_id) == "single"


class TestRecordWorkflowPhase:
    """#4233 (part 1 of #4220): `coord.state.record_workflow_phase` appends
    one `PhaseRecord` and recomputes `mode` from what has actually run."""

    def _dispatch(self, assignment_id: str, issue_number: int, *, labels=None) -> None:
        from coord.state import record_dispatched

        proposal = Proposal(
            id=issue_number,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=issue_number,
            issue_title=f"Issue {issue_number}",
            rationale="test",
            briefing="do it",
            type="work",
            issue_labels=labels or [],
        )
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

    def test_implement_phase_alone_leaves_mode_single(self, coord_db) -> None:
        from coord.models import PHASE_TYPE_IMPLEMENT, PhaseRecord
        from coord.state import load_assignment_mode, record_workflow_phase

        assignment_id = "aid-4233-implement-only"
        self._dispatch(assignment_id, 4233, labels=["coord:workflow"])

        record_workflow_phase(
            assignment_id,
            PhaseRecord(type=PHASE_TYPE_IMPLEMENT, cost_usd=0.5, duration_seconds=120.0),
        )

        assert load_assignment_mode(assignment_id) == "single"

    def test_review_phase_flips_mode_to_workflow(self, coord_db) -> None:
        from coord.models import (
            PHASE_TYPE_FIX,
            PHASE_TYPE_IMPLEMENT,
            PHASE_TYPE_REVIEW,
            PhaseRecord,
        )
        from coord.state import load_assignment_mode, record_workflow_phase

        assignment_id = "aid-4233-full-run"
        self._dispatch(assignment_id, 4234, labels=["coord:workflow"])

        record_workflow_phase(
            assignment_id,
            PhaseRecord(type=PHASE_TYPE_IMPLEMENT, cost_usd=1.0, duration_seconds=200.0),
        )
        assert load_assignment_mode(assignment_id) == "single"

        record_workflow_phase(
            assignment_id,
            PhaseRecord(
                type=PHASE_TYPE_REVIEW,
                cost_usd=0.3,
                duration_seconds=60.0,
                verdict="request-changes",
            ),
        )
        assert load_assignment_mode(assignment_id) == "workflow"

        record_workflow_phase(
            assignment_id,
            PhaseRecord(type=PHASE_TYPE_FIX, cost_usd=0.4, duration_seconds=90.0),
        )
        assert load_assignment_mode(assignment_id) == "workflow"

    def test_phase_records_round_trip_through_the_board(self, coord_db) -> None:
        """Acceptance: type/cost/duration/verdict for every recorded phase
        must survive a `build_board()` round-trip, exactly as read back by
        `coord._board_mapping.row_to_assignment`."""
        from coord.models import PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW, PhaseRecord
        from coord.state import build_board, record_workflow_phase

        assignment_id = "aid-4233-roundtrip"
        self._dispatch(assignment_id, 4235, labels=["coord:workflow"])

        record_workflow_phase(
            assignment_id,
            PhaseRecord(type=PHASE_TYPE_IMPLEMENT, cost_usd=1.25, duration_seconds=300.0),
        )
        record_workflow_phase(
            assignment_id,
            PhaseRecord(
                type=PHASE_TYPE_REVIEW,
                cost_usd=0.2,
                duration_seconds=45.0,
                verdict="approve",
            ),
        )

        board = build_board()
        row = next(a for a in board.active if a.assignment_id == assignment_id)
        assert row.mode == "workflow"
        assert len(row.phases) == 2
        assert row.phases[0] == PhaseRecord(
            type=PHASE_TYPE_IMPLEMENT, cost_usd=1.25, duration_seconds=300.0
        )
        assert row.phases[1] == PhaseRecord(
            type=PHASE_TYPE_REVIEW,
            cost_usd=0.2,
            duration_seconds=45.0,
            verdict="approve",
        )

    def test_unknown_assignment_id_is_a_noop(self, coord_db) -> None:
        from coord.models import PHASE_TYPE_REVIEW, PhaseRecord
        from coord.state import load_assignment_phases, record_workflow_phase

        # Must not raise even though no such row exists.
        record_workflow_phase("no-such-assignment", PhaseRecord(type=PHASE_TYPE_REVIEW))
        assert load_assignment_phases("no-such-assignment") == []


class TestRecordModeDegraded:
    """#4233: `coord.state.record_mode_degraded` records a fallback reason
    so a labelled leg that never ran a review phase reads
    "workflow-degraded" rather than silently "single"."""

    def _dispatch(self, assignment_id: str, issue_number: int) -> None:
        from coord.state import record_dispatched

        proposal = Proposal(
            id=issue_number,
            machine_name="precision",
            repo_name="myrepo",
            issue_number=issue_number,
            issue_title=f"Issue {issue_number}",
            rationale="test",
            briefing="do it",
            type="work",
            issue_labels=["coord:workflow"],
        )
        record_dispatched(
            assignment_id=assignment_id,
            proposal=proposal,
            repo_github="acme/myrepo",
        )

    def test_degraded_reason_without_a_review_phase_reads_workflow_degraded(
        self, coord_db
    ) -> None:
        from coord.state import load_assignment_mode, record_mode_degraded

        assignment_id = "aid-4233-degraded"
        self._dispatch(assignment_id, 4236)

        record_mode_degraded(assignment_id, "review dispatch found no capable machine")

        assert load_assignment_mode(assignment_id) == "workflow-degraded"

    def test_degraded_reason_surfaces_on_board(self, coord_db) -> None:
        from coord.state import build_board, record_mode_degraded

        assignment_id = "aid-4233-degraded-board"
        self._dispatch(assignment_id, 4237)
        record_mode_degraded(assignment_id, "fix dispatch fell back to single-agent")

        board = build_board()
        row = next(a for a in board.active if a.assignment_id == assignment_id)
        assert row.mode == "workflow-degraded"
        assert row.mode_degraded_reason == "fix dispatch fell back to single-agent"

    def test_a_later_review_phase_overrides_a_prior_degraded_reason(
        self, coord_db
    ) -> None:
        """A degraded fallback early in the run must not permanently cap the
        leg at "workflow-degraded" once a real review phase lands — see
        `coord.models.derive_leg_mode`'s priority order."""
        from coord.models import PHASE_TYPE_REVIEW, PhaseRecord
        from coord.state import (
            load_assignment_mode,
            record_mode_degraded,
            record_workflow_phase,
        )

        assignment_id = "aid-4233-degraded-then-recovered"
        self._dispatch(assignment_id, 4238)

        record_mode_degraded(assignment_id, "implement dispatch retried once")
        assert load_assignment_mode(assignment_id) == "workflow-degraded"

        record_workflow_phase(
            assignment_id,
            PhaseRecord(type=PHASE_TYPE_REVIEW, verdict="approve"),
        )
        assert load_assignment_mode(assignment_id) == "workflow"


class TestDeriveLegMode:
    """#4233: pure unit coverage for `coord.models.derive_leg_mode` itself,
    independent of any DB round-trip."""

    def test_no_phases_no_reason_is_single(self) -> None:
        from coord.models import derive_leg_mode

        assert derive_leg_mode([], None) == "single"

    def test_implement_and_fix_only_is_single(self) -> None:
        from coord.models import PHASE_TYPE_FIX, PHASE_TYPE_IMPLEMENT, derive_leg_mode
        from coord.models import PhaseRecord as PR

        phases = [PR(type=PHASE_TYPE_IMPLEMENT), PR(type=PHASE_TYPE_FIX)]
        assert derive_leg_mode(phases, None) == "single"

    def test_review_phase_is_workflow_even_with_degraded_reason_set(self) -> None:
        from coord.models import PHASE_TYPE_REVIEW, derive_leg_mode
        from coord.models import PhaseRecord as PR

        phases = [PR(type=PHASE_TYPE_REVIEW, verdict="approve")]
        assert derive_leg_mode(phases, "some earlier fallback") == "workflow"

    def test_degraded_reason_without_review_is_workflow_degraded(self) -> None:
        from coord.models import PHASE_TYPE_IMPLEMENT, derive_leg_mode
        from coord.models import PhaseRecord as PR

        phases = [PR(type=PHASE_TYPE_IMPLEMENT)]
        assert derive_leg_mode(phases, "no capable machine") == "workflow-degraded"

    def test_accepts_plain_dicts_not_just_phaserecords(self) -> None:
        """Callers reading straight off a decoded DB row hand this plain
        dicts, not re-wrapped `PhaseRecord`s — both shapes must work."""
        from coord.models import derive_leg_mode

        assert derive_leg_mode([{"type": "review"}], None) == "workflow"
        assert derive_leg_mode([{"type": "implement"}], None) == "single"


class TestThinClientLocalBoardGuard:
    """#659: save_board/load_board/build_board warn (or raise) on thin clients.

    This is the guard added in #659 so that the remaining local-board
    write/read sites in cli.py are loud about their un-routed status.
    Tests here verify:
    - thin client (board_service set) → UserWarning containing '#615'
    - thin client + COORD_STRICT_LOCAL_BOARD=1 → RuntimeError
    - daemon host (board_service unset) → no #615 warning emitted
    """

    def _make_empty_board(self):
        from coord.models import Board
        return Board(active=[], completed=[], round_number=0)

    def _set_thin_client(self, monkeypatch) -> None:
        """Make _board_service() return a non-None ServiceConfig."""
        import coord.client as cc
        monkeypatch.setattr(
            cc, "resolve_board_service",
            lambda *a, **k: cc.ServiceConfig("http://daemon:7435"),
        )

    def _set_daemon_host(self, monkeypatch) -> None:
        """Make _board_service() return None (daemon host / standalone)."""
        import coord.client as cc
        monkeypatch.setattr(cc, "resolve_board_service", lambda *a, **k: None)

    # ── save_board ────────────────────────────────────────────────────────────

    def test_save_board_warns_on_thin_client(self, coord_db, monkeypatch) -> None:
        from coord.state import save_board

        self._set_thin_client(monkeypatch)
        board = self._make_empty_board()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            save_board(board)

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert guard_warns, "save_board on thin client must emit a #615 UserWarning"
        msg = str(guard_warns[0].message)
        assert "save_board" in msg
        assert "wrote" in msg
        assert "daemon" in msg

    def test_save_board_raises_in_strict_mode(self, coord_db, monkeypatch) -> None:
        from coord.state import save_board

        self._set_thin_client(monkeypatch)
        monkeypatch.setenv("COORD_STRICT_LOCAL_BOARD", "1")
        board = self._make_empty_board()

        with pytest.raises(RuntimeError, match="#615"):
            save_board(board)

    def test_save_board_no_warning_on_daemon_host(self, coord_db, monkeypatch) -> None:
        from coord.state import save_board

        self._set_daemon_host(monkeypatch)
        board = self._make_empty_board()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            save_board(board)

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert not guard_warns, "save_board on daemon host must NOT emit a #615 warning"

    # ── load_board ────────────────────────────────────────────────────────────

    def test_load_board_warns_on_thin_client(self, coord_db, monkeypatch) -> None:
        from coord.state import load_board

        self._set_thin_client(monkeypatch)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            load_board()

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert guard_warns, "load_board on thin client must emit a #615 UserWarning"
        msg = str(guard_warns[0].message)
        assert "load_board" in msg
        assert "read" in msg

    def test_load_board_raises_in_strict_mode(self, coord_db, monkeypatch) -> None:
        from coord.state import load_board

        self._set_thin_client(monkeypatch)
        monkeypatch.setenv("COORD_STRICT_LOCAL_BOARD", "1")

        with pytest.raises(RuntimeError, match="#615"):
            load_board()

    def test_load_board_no_warning_on_daemon_host(self, coord_db, monkeypatch) -> None:
        from coord.state import load_board

        self._set_daemon_host(monkeypatch)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            load_board()

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert not guard_warns, "load_board on daemon host must NOT emit a #615 warning"

    # ── build_board ───────────────────────────────────────────────────────────

    def test_build_board_warns_on_thin_client(self, coord_db, monkeypatch) -> None:
        from coord.state import build_board

        self._set_thin_client(monkeypatch)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            build_board()

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert guard_warns, "build_board on thin client must emit a #615 UserWarning"
        msg = str(guard_warns[0].message)
        assert "build_board" in msg
        assert "read" in msg

    def test_build_board_raises_in_strict_mode(self, coord_db, monkeypatch) -> None:
        from coord.state import build_board

        self._set_thin_client(monkeypatch)
        monkeypatch.setenv("COORD_STRICT_LOCAL_BOARD", "1")

        with pytest.raises(RuntimeError, match="#615"):
            build_board()

    def test_build_board_no_warning_on_daemon_host(self, coord_db, monkeypatch) -> None:
        from coord.state import build_board

        self._set_daemon_host(monkeypatch)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            build_board()

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert not guard_warns, "build_board on daemon host must NOT emit a #615 warning"

    # ── warning content ───────────────────────────────────────────────────────

    def test_warning_carries_caller_info(self, coord_db, monkeypatch) -> None:
        """The warning message must include a caller-identifying frame string."""
        from coord.state import save_board

        self._set_thin_client(monkeypatch)
        board = self._make_empty_board()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            save_board(board)

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert guard_warns
        msg = str(guard_warns[0].message)
        # "Caller:" must appear followed by some module/file info.
        assert "Caller:" in msg
        assert "(" in msg and ":" in msg  # "module.fn (file.py:NN)"

    def test_strict_mode_does_not_fire_on_daemon_host(
        self, coord_db, monkeypatch
    ) -> None:
        """COORD_STRICT_LOCAL_BOARD=1 must be a no-op on the daemon host."""
        from coord.state import save_board

        self._set_daemon_host(monkeypatch)
        monkeypatch.setenv("COORD_STRICT_LOCAL_BOARD", "1")
        board = self._make_empty_board()

        # Must not raise — the guard is inactive on the daemon host.
        save_board(board)

    # ── #906: mark_notified / save_plan / load_dispatched ──────────────────────
    # The #906 review flagged these three guard extensions (added alongside
    # the original build_board/save_board/load_board triad above) as having
    # NO dedicated warn/raise/no-op coverage of their own — only the static
    # AST audit (test_thin_client_board_audit.py) exercised them. These close
    # that gap with the same triad shape used above.

    # #1493: mark_notified is no longer merely guarded — it's daemon-routed
    # (POST /notified), mirroring mark_review_posted /
    # mark_needs_attention_notified.  These replace the old warn/raise/no-warn
    # triad above (which asserted the OLD behavior: warn-then-write-locally,
    # the exact silent divergence #1493 fixed) with routing coverage.  Full
    # daemon-endpoint + post_orphaned_review_findings integration coverage
    # lives in tests/test_review_verdict_relay.py.

    def test_mark_notified_routes_to_daemon_when_service_configured(
        self, coord_db, monkeypatch
    ) -> None:
        import coord.client as cc
        from coord.state import mark_notified

        self._set_thin_client(monkeypatch)
        captured: dict = {}
        monkeypatch.setattr(
            cc,
            "post_record",
            lambda svc, path, payload, **kw: captured.update(
                path=path, payload=payload
            )
            or {"ok": True},
        )

        mark_notified("aid-1493", "completion", branch="issue-1-foo")

        assert captured["path"] == "/notified"
        assert captured["payload"] == {
            "assignment_id": "aid-1493",
            "event": "completion",
            "branch": "issue-1-foo",
            "failure_reason": None,
            "exit_code": None,
        }

        # Local DB must NOT have been written (empty local DB, thin-client).
        from coord.state import load_notified

        assert "aid-1493" not in load_notified()

    def test_mark_notified_writes_local_ledger_when_no_service(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import load_notified, mark_notified

        self._set_daemon_host(monkeypatch)

        mark_notified("aid-local", "completion")

        assert load_notified()["aid-local"]["event"] == "completion"

    def test_mark_notified_no_615_warning_either_way(self, coord_db, monkeypatch) -> None:
        """Neither branch emits the #615 guard warning any more (#1493)."""
        import coord.client as cc
        from coord.state import mark_notified

        self._set_thin_client(monkeypatch)
        monkeypatch.setattr(
            cc, "post_record", lambda svc, path, payload, **kw: {"ok": True}
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            mark_notified("aid-thin", "completion")
        assert not [w for w in caught if "#615" in str(w.message)]

        self._set_daemon_host(monkeypatch)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            mark_notified("aid-daemon", "completion")
        assert not [w for w in caught if "#615" in str(w.message)]

    def test_save_plan_warns_on_thin_client(self, coord_db, monkeypatch) -> None:
        from coord.state import save_plan

        self._set_thin_client(monkeypatch)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            save_plan("no-such-id", {"steps": [], "blockers": []})

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert guard_warns, "save_plan on thin client must emit a #615 UserWarning"
        assert "save_plan" in str(guard_warns[0].message)

    def test_save_plan_raises_in_strict_mode(self, coord_db, monkeypatch) -> None:
        from coord.state import save_plan

        self._set_thin_client(monkeypatch)
        monkeypatch.setenv("COORD_STRICT_LOCAL_BOARD", "1")

        with pytest.raises(RuntimeError, match="#615"):
            save_plan("no-such-id", {"steps": [], "blockers": []})

    def test_save_plan_no_warning_on_daemon_host(self, coord_db, monkeypatch) -> None:
        from coord.state import save_plan

        self._set_daemon_host(monkeypatch)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            save_plan("no-such-id", {"steps": [], "blockers": []})

        guard_warns = [w for w in caught if "#615" in str(w.message)]
        assert not guard_warns, "save_plan on daemon host must NOT emit a #615 warning"

    # #1493: load_dispatched is no longer merely guarded — it's daemon-routed
    # (reads GET /board, filtered to dispatched_at IS NOT NULL), mirroring
    # load_done_reviews_needing_post (#905). These replace the old
    # warn/raise/no-warn triad with routing coverage.

    def test_load_dispatched_reads_from_daemon_when_service_configured(
        self, coord_db, monkeypatch
    ) -> None:
        import coord.client as cc
        from coord.state import load_dispatched

        self._set_thin_client(monkeypatch)
        monkeypatch.setattr(
            cc,
            "fetch_board_payload",
            lambda svc, **kw: {
                "assignments": [
                    {
                        "assignment_id": "aid-905",
                        "machine_name": "precision",
                        "repo_name": "api",
                        "repo_github": "acme/api",
                        "issue_number": 42,
                        "issue_title": "t",
                        "status": "running",
                        "type": "work",
                        "dispatched_at": 12345.0,
                    },
                    {
                        # Never dispatched (e.g. a save_board-only test row) —
                        # must be excluded, matching the local SQL's
                        # dispatched_at IS NOT NULL filter.
                        "assignment_id": "aid-undispatched",
                        "dispatched_at": None,
                    },
                ]
            },
        )

        result = load_dispatched()
        assert [r["assignment_id"] for r in result] == ["aid-905"]
        assert result[0]["machine_name"] == "precision"
        assert result[0]["dispatched_at"] == 12345.0

    def test_load_dispatched_falls_back_to_local_when_no_service(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import load_dispatched, record_dispatched
        from coord.models import Proposal

        self._set_daemon_host(monkeypatch)
        record_dispatched(
            assignment_id="aid-local",
            proposal=Proposal(
                id=1,
                machine_name="laptop",
                repo_name="api",
                issue_number=1,
                issue_title="t",
                rationale="r",
                files_likely=[],
            ),
            repo_github="acme/api",
        )

        result = load_dispatched()
        assert any(r["assignment_id"] == "aid-local" for r in result)

    def test_load_dispatched_falls_back_to_local_on_daemon_error(
        self, coord_db, monkeypatch
    ) -> None:
        """If the daemon fetch raises, fall back to the local DB (best-effort)."""
        import coord.client as cc
        from coord.state import load_dispatched

        self._set_thin_client(monkeypatch)
        monkeypatch.setattr(
            cc,
            "fetch_board_payload",
            lambda svc, **kw: (_ for _ in ()).throw(RuntimeError("daemon down")),
        )

        # Empty local DB + unreachable daemon → empty list, not an exception.
        assert load_dispatched() == []

    def test_load_dispatched_no_615_warning_either_way(self, coord_db, monkeypatch) -> None:
        """Neither branch emits the #615 guard warning any more (#1493)."""
        import coord.client as cc
        from coord.state import load_dispatched

        self._set_thin_client(monkeypatch)
        monkeypatch.setattr(cc, "fetch_board_payload", lambda svc, **kw: {"assignments": []})
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            load_dispatched()
        assert not [w for w in caught if "#615" in str(w.message)]

        self._set_daemon_host(monkeypatch)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            load_dispatched()
        assert not [w for w in caught if "#615" in str(w.message)]


class TestSetAssignmentFailureReason:
    """#618: set_assignment_failure_reason() persists launch-failure info on the row."""

    def _insert_assignment(self, coord_db, assignment_id: str) -> None:
        """Insert a minimal running assignment row for testing."""
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        a = Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title="test issue",
            assignment_id=assignment_id,
            status="running",
            branch="issue-42-foo",
            type="work",
            dispatched_at=0.0,
        )
        record_dispatched_assignment(assignment=a, repo_github="acme/api")

    def test_schema_has_failure_reason_column(self, coord_db) -> None:
        """The assignments table must have a failure_reason column (#618)."""
        from coord.db import get_connection

        conn = get_connection()
        # #3083: PRAGMA has no Postgres equivalent — sql.table_columns is
        # the seam's portable spelling of "what columns does this table have".
        cols = {name for name, _type in sql.table_columns(conn, "assignments")}
        assert "failure_reason" in cols, (
            "assignments table is missing failure_reason column — "
            "check _migrate_add_columns in coord/db.py"
        )

    def test_persists_reason_and_marks_failed(self, coord_db) -> None:
        """set_assignment_failure_reason writes reason + flips status to 'failed'."""
        from coord.db import get_connection
        from coord.state import set_assignment_failure_reason

        aid = "test-fail-001"
        self._insert_assignment(coord_db, aid)
        set_assignment_failure_reason(aid, "branch already checked out at /some/path")

        conn = get_connection()
        row = conn.execute(
            "SELECT status, failure_reason, finished_at FROM assignments WHERE assignment_id=?",
            (aid,),
        ).fetchone()
        assert row is not None
        assert row["status"] == "failed"
        assert row["failure_reason"] == "branch already checked out at /some/path"
        assert row["finished_at"] is not None

    def test_long_reason_is_truncated_to_512_chars(self, coord_db) -> None:
        """Reasons longer than 512 chars are truncated, not rejected."""
        from coord.db import get_connection
        from coord.state import set_assignment_failure_reason

        aid = "test-fail-002"
        self._insert_assignment(coord_db, aid)
        long_reason = "x" * 1000
        set_assignment_failure_reason(aid, long_reason)

        conn = get_connection()
        row = conn.execute(
            "SELECT failure_reason FROM assignments WHERE assignment_id=?",
            (aid,),
        ).fetchone()
        assert row is not None
        assert len(row[0]) == 512

    def test_noop_on_empty_assignment_id(self, coord_db) -> None:
        """Calling with empty string silently does nothing."""
        from coord.state import set_assignment_failure_reason

        set_assignment_failure_reason("", "reason")  # must not raise

    def test_noop_on_missing_assignment_id(self, coord_db) -> None:
        """Calling with a non-existent ID silently does nothing."""
        from coord.state import set_assignment_failure_reason

        set_assignment_failure_reason("no-such-id", "reason")  # must not raise


# ── Durable issue_comments mirror (#873) ─────────────────────────────────────

class TestRecordIssueCommentCapture:
    def test_writes_local_row_with_parsed_marker_columns(self, coord_db) -> None:
        from coord.comments import format_completion
        from coord.state import record_issue_comment_capture

        body = format_completion(
            assignment_id="abc123",
            machine_name="macbook",
            repo_name="acme/api",
            issue_number=42,
            exit_code=0,
        )
        record_issue_comment_capture(
            repo_name="acme/api", issue_number=42, body=body, gh_comment_id=111,
        )
        row = coord_db.execute(
            "SELECT * FROM issue_comments WHERE gh_comment_id=111"
        ).fetchone()
        assert row is not None
        assert row["repo_name"] == "acme/api"
        assert row["issue_number"] == 42
        assert row["coord_event"] == "completion"
        assert row["coord_assignment_id"] == "abc123"
        assert row["machine"] == "macbook"
        assert row["body"] == body

    def test_non_coord_body_leaves_marker_columns_null(self, coord_db) -> None:
        from coord.state import record_issue_comment_capture

        record_issue_comment_capture(
            repo_name="acme/api", issue_number=1, body="just a human comment",
            gh_comment_id=222,
        )
        row = coord_db.execute(
            "SELECT * FROM issue_comments WHERE gh_comment_id=222"
        ).fetchone()
        assert row["coord_event"] is None
        assert row["coord_assignment_id"] is None

    def test_upsert_idempotent_on_gh_comment_id(self, coord_db) -> None:
        from coord.state import record_issue_comment_capture

        record_issue_comment_capture(
            repo_name="acme/api", issue_number=1, body="v1", gh_comment_id=333,
        )
        record_issue_comment_capture(
            repo_name="acme/api", issue_number=1, body="v2 (edited)", gh_comment_id=333,
        )
        rows = coord_db.execute(
            "SELECT body FROM issue_comments WHERE gh_comment_id=333"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["body"] == "v2 (edited)"

    def test_null_gh_comment_id_never_dedups(self, coord_db) -> None:
        """A comment id that couldn't be resolved (rare) still gets a
        durable row each call — no natural key to upsert against."""
        from coord.state import record_issue_comment_capture

        record_issue_comment_capture(repo_name="acme/api", issue_number=1, body="a")
        record_issue_comment_capture(repo_name="acme/api", issue_number=1, body="b")
        count = coord_db.execute(
            "SELECT COUNT(*) c FROM issue_comments WHERE gh_comment_id IS NULL"
        ).fetchone()["c"]
        assert count == 2

    def test_routes_to_daemon_when_service_set(self, coord_db, monkeypatch) -> None:
        from coord import client as cc
        from coord.state import record_issue_comment_capture

        monkeypatch.setattr(
            cc, "resolve_board_service",
            lambda *a, **k: cc.ServiceConfig("http://d:7435"),
        )
        captured: dict = {}
        monkeypatch.setattr(
            cc, "post_record",
            lambda svc, path, payload, **kw: captured.update(
                path=path, payload=payload
            ) or {"ok": True},
        )
        monkeypatch.setattr(
            cc, "request_resource",
            lambda *a, **k: pytest.fail(
                "an owner/repo-slugged repo_name is not addressable as a "
                "resource path segment — it must not be attempted (#1946)"
            ),
        )
        record_issue_comment_capture(
            repo_name="acme/api", issue_number=1, body="x", gh_comment_id=444,
        )
        # #1946: capture-at-write keys `issue_comments` on the gh SLUG, and
        # Starlette's {repo_name} converter cannot match a slash, so this one
        # seam stays on the RPC route by design — see
        # board_service.resource_addressable. Its telemetry is NOT evidence of
        # an unmigrated client.
        assert captured["path"] == "/issue-comments"
        assert captured["payload"]["action"] == "capture"
        assert captured["payload"]["gh_comment_id"] == 444
        # Routed → no local row created.
        assert coord_db.execute(
            "SELECT COUNT(*) c FROM issue_comments"
        ).fetchone()["c"] == 0


class TestSyncIssueComments:
    def test_sync_upserts_comments_from_github(self, coord_db, monkeypatch) -> None:
        from coord import github_ops
        from coord.state import sync_issue_comments

        fetched = [
            {
                "url": "https://github.com/acme/api/issues/7#issuecomment-1",
                "body": "human comment",
                "author": {"login": "someone"},
                "createdAt": "2026-07-02T01:27:50Z",
            },
            {
                "url": "https://github.com/acme/api/issues/7#issuecomment-2",
                "body": "<!-- coord:event=completion assignment=a1 machine=m -->\ndone",
                "author": {"login": "coord-bot"},
                "createdAt": "2026-07-02T02:00:00Z",
            },
        ]
        monkeypatch.setattr(github_ops, "get_issue_comments", lambda *a, **k: fetched)

        n = sync_issue_comments("api", 7, repo_github="acme/api")
        assert n == 2
        # #873 fix: rows must land under the GitHub slug (repo_github), not the
        # coordinator.yml config key (repo_name) — matching what capture-at-write
        # always stores, so both write paths agree on one convention.
        rows = coord_db.execute(
            "SELECT * FROM issue_comments WHERE repo_name='acme/api' AND issue_number=7 "
            "ORDER BY gh_comment_id"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["gh_comment_id"] == 1
        assert rows[0]["author"] == "someone"
        assert rows[0]["coord_event"] is None
        assert rows[1]["gh_comment_id"] == 2
        assert rows[1]["coord_event"] == "completion"
        assert rows[1]["coord_assignment_id"] == "a1"

    def test_sync_repo_name_matches_capture_at_write_convention(
        self, coord_db, monkeypatch
    ) -> None:
        """Regression for the #873 review finding: capture-at-write always
        receives the GitHub slug (real call sites pass ``repo.github``), so
        the backfill-sync path — invoked with the coordinator.yml config key
        as its first arg, e.g. ``sync_issue_comments(repo.name, ...,
        repo_github=repo.github)`` — must store rows under the *same* slug,
        not the config key. Otherwise a row's ``repo_name`` flips depending
        on which path last touched it (both upsert on ``gh_comment_id``),
        and callers filtering by exact ``repo_name`` silently see only half
        the comment history."""
        from coord import github_ops
        from coord.state import record_issue_comment_capture, sync_issue_comments

        # Capture-at-write path: always given the slug, per every real call site.
        record_issue_comment_capture(
            repo_name="acme/api", issue_number=7, body="from capture-at-write",
            gh_comment_id=1,
        )

        # Backfill-sync path: given the config key ("api") as repo_name, plus
        # the slug separately as repo_github — mirroring issues.py's real call.
        fetched = [{
            "url": "https://github.com/acme/api/issues/7#issuecomment-1",
            "body": "from sync (should self-heal, same gh_comment_id)",
            "author": {"login": "someone"},
            "createdAt": "2026-07-02T01:27:50Z",
        }]
        monkeypatch.setattr(github_ops, "get_issue_comments", lambda *a, **k: fetched)
        sync_issue_comments("api", 7, repo_github="acme/api")

        rows = coord_db.execute(
            "SELECT repo_name FROM issue_comments WHERE gh_comment_id=1"
        ).fetchall()
        # Same natural key (gh_comment_id) from both paths → exactly one row,
        # and it must be stored under the slug both paths agree on.
        assert len(rows) == 1
        assert rows[0]["repo_name"] == "acme/api"

    def test_sync_idempotent_rerun_no_dupes(self, coord_db, monkeypatch) -> None:
        from coord import github_ops
        from coord.state import sync_issue_comments

        fetched = [{
            "url": "https://github.com/acme/api/issues/7#issuecomment-9",
            "body": "hi", "author": {"login": "x"}, "createdAt": "2026-07-02T00:00:00Z",
        }]
        monkeypatch.setattr(github_ops, "get_issue_comments", lambda *a, **k: fetched)

        sync_issue_comments("api", 7, repo_github="acme/api")
        sync_issue_comments("api", 7, repo_github="acme/api")
        count = coord_db.execute(
            "SELECT COUNT(*) c FROM issue_comments WHERE gh_comment_id=9"
        ).fetchone()["c"]
        assert count == 1

    def test_sync_returns_zero_on_github_error(self, coord_db, monkeypatch) -> None:
        from coord import github_ops
        from coord.state import sync_issue_comments

        def _boom(*a, **k):
            raise RuntimeError("gh unreachable")

        monkeypatch.setattr(github_ops, "get_issue_comments", _boom)
        assert sync_issue_comments("api", 7, repo_github="acme/api") == 0

    def test_sync_routes_to_daemon_when_service_set(self, coord_db, monkeypatch) -> None:
        from coord import client as cc
        from coord.state import sync_issue_comments

        monkeypatch.setattr(
            cc, "resolve_board_service",
            lambda *a, **k: cc.ServiceConfig("http://d:7435"),
        )
        captured: dict = {}
        monkeypatch.setattr(
            cc, "request_resource",
            lambda svc, method, path, payload=None, **kw: captured.update(
                method=method, path=path, payload=payload
            ) or {"ok": True, "action": "sync", "synced": 3},
        )
        assert sync_issue_comments("api", 7, repo_github="acme/api") == 3
        # #1946: was POST /issue-comments. Unlike the capture seam, `sync`'s
        # repo_name is the SHORT name, so it is resource-addressable.
        assert (captured["method"], captured["path"]) == (
            "POST", "/issue/api/7/comments",
        )
        assert captured["payload"]["action"] == "sync"
        assert captured["payload"]["repo_github"] == "acme/api"


class TestListIssueNumbersWithAssignments:
    def test_local_reads_from_assignments_table(self, coord_db) -> None:
        from coord.state import list_issue_numbers_with_assignments

        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title) VALUES ('a1', 'm', 'api', 7, 't')"
        )
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title) VALUES ('a2', 'm', 'other-repo', 9, 't')"
        )
        coord_db.commit()
        assert list_issue_numbers_with_assignments("api") == {7}

    def test_missing_assignments_archive_table_is_tolerated(self, coord_db) -> None:
        """assignments_archive doesn't exist until housekeeping runs at
        least once — must not raise."""
        from coord.state import list_issue_numbers_with_assignments

        assert list_issue_numbers_with_assignments("api") == set()

    def test_routes_to_daemon_via_board_fetch(self, coord_db, monkeypatch) -> None:
        from coord import client as cc
        from coord.models import Assignment, Board
        from coord.state import list_issue_numbers_with_assignments

        monkeypatch.setattr(
            cc, "resolve_board_service",
            lambda *a, **k: cc.ServiceConfig("http://d:7435"),
        )
        board = Board(
            active=[Assignment(machine_name="m", repo_name="api", issue_number=5,
                                issue_title="t")],
            completed=[Assignment(machine_name="m", repo_name="api", issue_number=6,
                                   issue_title="t")],
        )
        monkeypatch.setattr(cc, "fetch_remote_board", lambda svc, **kw: board)
        assert list_issue_numbers_with_assignments("api") == {5, 6}


class TestLegCounts:
    """`coord.state.leg_counts` / `_leg_counts_local` (#3060).

    All-time per-issue assignment leg counts by type, keyed `"repo#N"` — the
    thing that replaces the misleading `drive_queue.attempts` relaunch
    counter. Mirrors `TestListIssueNumbersWithAssignments`'s union-across-
    `assignments`+`assignments_archive` coverage, since `_leg_counts_local`
    is built the same way for the same reason (#2983's archive trap).
    """

    @staticmethod
    def _insert(conn, table, assignment_id, repo, issue, atype):
        conn.execute(
            f"INSERT INTO {table} (assignment_id, machine_name, repo_name, "  # noqa: S608
            "issue_number, issue_title, type) VALUES (?, 'm', ?, ?, 't', ?)",
            (assignment_id, repo, issue, atype),
        )

    def test_local_counts_by_type_keyed_repo_hash_issue(self, coord_db) -> None:
        from coord.state import leg_counts

        self._insert(coord_db, "assignments", "a-1", "api", 7, "work")
        self._insert(coord_db, "assignments", "a-2", "api", 7, "work")
        self._insert(coord_db, "assignments", "a-3", "api", 7, "review")
        self._insert(coord_db, "assignments", "a-4", "other-repo", 9, "smoke")
        coord_db.commit()

        assert leg_counts() == {
            "api#7": {"work": 2, "review": 1},
            "other-repo#9": {"smoke": 1},
        }

    def test_missing_assignments_archive_table_is_tolerated(self, coord_db) -> None:
        """assignments_archive doesn't exist until housekeeping runs at least
        once — must not raise (mirrors the identical rule for
        `list_issue_numbers_with_assignments`)."""
        from coord.state import leg_counts

        assert leg_counts() == {}

    def test_spans_both_assignments_and_assignments_archive(self, coord_db) -> None:
        """#3060's "archive trap": a naive `SELECT ... FROM assignments`
        alone would undercount once `coord housekeeping` moves a terminal
        leg into `assignments_archive` — the whole point of this field is
        that the count does NOT shrink when that happens."""
        from coord.housekeeping import _ensure_archive_mirror
        from coord.state import leg_counts

        self._insert(coord_db, "assignments", "a-1", "api", 7, "work")
        coord_db.commit()
        _ensure_archive_mirror(coord_db, "assignments", "assignments_archive")
        coord_db.execute(
            "INSERT INTO assignments_archive SELECT * FROM assignments WHERE assignment_id='a-1'"
        )
        coord_db.execute("DELETE FROM assignments WHERE assignment_id='a-1'")
        self._insert(coord_db, "assignments", "a-2", "api", 7, "review")
        coord_db.commit()

        assert leg_counts() == {"api#7": {"work": 1, "review": 1}}

    def test_routes_to_daemon_when_board_service_set(self, coord_db, monkeypatch) -> None:
        from coord import client as cc
        from coord.state import leg_counts

        monkeypatch.setattr(
            cc, "resolve_board_service",
            lambda *a, **k: cc.ServiceConfig("http://d:7435"),
        )
        monkeypatch.setattr(
            cc, "fetch_leg_counts", lambda svc, **kw: {"api#7": {"work": 3}},
        )
        assert leg_counts() == {"api#7": {"work": 3}}


class TestCachedOpenIssues:
    """`coord.state.cached_open_issues` / `_cached_open_issues_local` (#3227).

    Backs `coord plans --lint-epics`'s scan over the locally-cached `issues`
    table (`coord/commands/plans.py`) — routes to the daemon when
    `board_service` is set, exactly like `get_issue_titles`/`leg_counts`, so
    a thin client's lint doesn't silently report "clean" against an empty
    local table it never had (review finding on #3227's first iteration).
    """

    def test_local_read_scoped_to_repo_names(self, coord_db) -> None:
        from coord.state import cached_open_issues, upsert_open_issues

        upsert_open_issues(
            "api",
            [{"number": 1, "title": "Epic: foo", "body": "", "labels": []}],
        )
        upsert_open_issues(
            "other-repo",
            [{"number": 2, "title": "Epic: bar", "body": "", "labels": []}],
        )

        issues = cached_open_issues({"api"})

        assert [(i["repo_name"], i["number"]) for i in issues] == [("api", 1)]

    def test_labels_decoded_to_plain_list(self, coord_db) -> None:
        from coord.state import cached_open_issues, upsert_open_issues

        upsert_open_issues(
            "api",
            [
                {
                    "number": 1,
                    "title": "Epic: foo",
                    "body": "",
                    "labels": [{"name": "epic"}],
                }
            ],
        )

        issues = cached_open_issues({"api"})

        assert issues[0]["labels"] == ["epic"]

    def test_body_field_is_carried_through(self, coord_db) -> None:
        """#3228: `coord plans --lint-stale-epics` needs each epic's own
        cached body to parse its declared children — the row must carry it,
        not just the title/state/labels #3227 originally needed."""
        from coord.state import cached_open_issues, upsert_open_issues

        upsert_open_issues(
            "api",
            [
                {
                    "number": 1,
                    "title": "Epic: foo",
                    "body": "## Sub-issues\n- [ ] #2\n",
                    "labels": [],
                }
            ],
        )

        issues = cached_open_issues({"api"})

        assert issues[0]["body"] == "## Sub-issues\n- [ ] #2\n"

    def test_empty_repo_names_short_circuits_to_empty_list(self, coord_db) -> None:
        from coord.state import cached_open_issues

        assert cached_open_issues(set()) == []
        assert cached_open_issues([]) == []

    def test_unreadable_db_degrades_to_empty_list_rather_than_raising(
        self, coord_db, monkeypatch
    ) -> None:
        """Mirrors `coord.reports._default_completed_source`'s "an unreadable
        board is an empty report" posture — a corrupt/unreadable local DB
        must not turn `coord plans --lint-epics` into a traceback."""
        from coord import state

        def _boom(*_a, **_k):
            raise sqlite3.OperationalError("no such table: issues")

        monkeypatch.setattr(state.sql, "execute", _boom)

        assert state.cached_open_issues({"api"}) == []

    def test_routes_to_daemon_when_board_service_set(self, coord_db, monkeypatch) -> None:
        from coord import client as cc
        from coord.state import cached_open_issues

        monkeypatch.setattr(
            cc, "resolve_board_service",
            lambda *a, **k: cc.ServiceConfig("http://d:7435"),
        )
        monkeypatch.setattr(
            cc,
            "fetch_cached_issues",
            lambda svc, names, **kw: [
                {
                    "repo_name": "api",
                    "number": 1,
                    "title": "Epic: x",
                    "state": "open",
                    "labels": [],
                }
            ],
        )

        assert cached_open_issues({"api"}) == [
            {
                "repo_name": "api",
                "number": 1,
                "title": "Epic: x",
                "state": "open",
                "labels": [],
            }
        ]


class TestUpsertOpenIssuesStateReason:
    """#3384: `_upsert_open_issues_local` persists GitHub's `stateReason` so
    `coord.drive_queue.IssueFacts.reopened` has something to read — see
    `coord.github_ops.get_open_issues`'s ``--json stateReason`` field."""

    def test_reopened_state_reason_is_persisted_lowercased(self, coord_db) -> None:
        from coord.state import upsert_open_issues

        upsert_open_issues(
            "api",
            [
                {
                    "number": 1,
                    "title": "t",
                    "body": "",
                    "labels": [],
                    "stateReason": "REOPENED",
                }
            ],
        )
        row = coord_db.execute(
            "SELECT state_reason FROM issues WHERE repo_name = ? AND number = ?",
            ("api", 1),
        ).fetchone()
        assert row["state_reason"] == "reopened"

    def test_absent_state_reason_persists_as_empty_string(self, coord_db) -> None:
        from coord.state import upsert_open_issues

        upsert_open_issues(
            "api", [{"number": 1, "title": "t", "body": "", "labels": []}]
        )
        row = coord_db.execute(
            "SELECT state_reason FROM issues WHERE repo_name = ? AND number = ?",
            ("api", 1),
        ).fetchone()
        assert row["state_reason"] == ""

    def test_a_second_sync_without_state_reason_clears_a_stale_reopened_flag(
        self, coord_db
    ) -> None:
        """A row's `state_reason` must track the LATEST sync, not stick at
        whatever the first sync happened to see — otherwise an issue that was
        reopened and then re-closed-and-reopened-without-a-reason (or simply
        re-synced after GitHub's own reason cleared) would read `reopened`
        forever."""
        from coord.state import upsert_open_issues

        upsert_open_issues(
            "api",
            [{"number": 1, "title": "t", "body": "", "labels": [],
              "stateReason": "reopened"}],
        )
        upsert_open_issues(
            "api", [{"number": 1, "title": "t", "body": "", "labels": []}]
        )
        row = coord_db.execute(
            "SELECT state_reason FROM issues WHERE repo_name = ? AND number = ?",
            ("api", 1),
        ).fetchone()
        assert row["state_reason"] == ""


class TestTestVerdictStalenessAnchor:
    """#1479: `record_test_verdict` best-effort captures test_head_sha /
    test_patch_id / test_base_sha alongside a terminal (passed/skipped)
    verdict, so `coord.merge_queue.has_smoke_verdict` can later detect a
    stale verdict (moved base or changed branch content)."""

    @staticmethod
    def _seed_assignment(coord_db, *, assignment_id="aid-1", branch="worker/aid-1"):
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title, branch) VALUES (?, 'm1', 'api', 1, 't', ?)",
            (assignment_id, branch),
        )
        coord_db.commit()

    @staticmethod
    def _config(monkeypatch, *, develop_branch=None):
        from coord import config as _config_mod
        from coord.models import Repo

        repo = Repo(name="api", github="acme/api", default_branch="main",
                    develop_branch=develop_branch)

        class _Cfg:
            def repo(self, name):
                return repo if name == "api" else None

        monkeypatch.setattr(_config_mod, "load", lambda *a, **k: _Cfg())
        return repo

    def test_stamps_anchor_fields_on_passed_verdict(self, coord_db, monkeypatch) -> None:
        self._seed_assignment(coord_db)
        self._config(monkeypatch)
        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha",
            lambda repo, branch: {"worker/aid-1": "branch-sha", "main": "main-sha"}[branch],
        )
        monkeypatch.setattr(
            "coord.github_ops.get_branch_patch_id", lambda repo, base, branch: "patch-id-1",
        )

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_head_sha, test_patch_id, test_base_sha "
            "FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_head_sha"] == "branch-sha"
        assert row["test_patch_id"] == "patch-id-1"
        assert row["test_base_sha"] == "main-sha"

    def test_load_assignment_test_anchors_reads_back_the_stamped_fields(
        self, coord_db, monkeypatch
    ) -> None:
        """#4505: `load_assignment_test_anchors` is the single-row read
        `coord.smoke.dispatch_pending_smoke` refreshes a row's #1479 anchors
        from (alongside `test_state`/`test_reason`) right before judging
        staleness — it must read back exactly what `record_test_verdict`
        just stamped, and a never-stamped row must read back `(None, None,
        None)` rather than raising."""
        from coord.state import load_assignment_test_anchors

        self._seed_assignment(coord_db)
        self._config(monkeypatch)
        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha",
            lambda repo, branch: {"worker/aid-1": "branch-sha", "main": "main-sha"}[branch],
        )
        monkeypatch.setattr(
            "coord.github_ops.get_branch_patch_id", lambda repo, base, branch: "patch-id-1",
        )

        assert load_assignment_test_anchors("aid-1") == (None, None, None)

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        assert load_assignment_test_anchors("aid-1") == (
            "branch-sha", "main-sha", "patch-id-1",
        )
        # An unknown assignment id degrades the same way, never raises.
        assert load_assignment_test_anchors("no-such-row") == (None, None, None)

    def test_stamps_anchor_fields_on_skipped_verdict(self, coord_db, monkeypatch) -> None:
        self._seed_assignment(coord_db)
        self._config(monkeypatch)
        monkeypatch.setattr("coord.github_ops.get_branch_sha", lambda repo, branch: "sha")
        monkeypatch.setattr(
            "coord.github_ops.get_branch_patch_id", lambda repo, base, branch: "patch",
        )

        record_test_verdict(assignment_id="aid-1", test_state="skipped")

        row = coord_db.execute(
            "SELECT test_base_sha FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_base_sha"] == "sha"

    def test_no_anchor_stamped_on_failed_verdict(self, coord_db, monkeypatch) -> None:
        """A 'failed' verdict already blocks the merge gate on its own — the
        extra `gh` round trips are skipped."""
        self._seed_assignment(coord_db)
        calls = []
        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha",
            lambda repo, branch: calls.append(branch) or "sha",
        )

        record_test_verdict(assignment_id="aid-1", test_state="failed", test_reason="boom")

        assert calls == []
        row = coord_db.execute(
            "SELECT test_base_sha FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_base_sha"] is None

    def test_gh_failure_leaves_anchor_null_without_raising(self, coord_db, monkeypatch) -> None:
        self._seed_assignment(coord_db)
        self._config(monkeypatch)
        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha",
            lambda repo, branch: (_ for _ in ()).throw(RuntimeError("gh unavailable")),
        )

        # Must not raise — the verdict write itself must still succeed.
        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_state, test_base_sha FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] == "passed"
        assert row["test_base_sha"] is None

    def test_retest_with_gh_exception_clears_stale_anchors_from_prior_verdict(
        self, coord_db, monkeypatch
    ) -> None:
        """#2706: a RE-test whose `gh` probes raise must NOT leave the
        PREVIOUS verdict's anchors standing. A prior passing verdict left
        real SHAs in these columns; if the re-test's probes fail and the
        write is skipped, the new verdict is silently attributed to a
        branch/base it never tested — worse than NULL, which the merge gate
        already treats as "staleness tracking unavailable" and skips."""
        self._seed_assignment(coord_db)
        coord_db.execute(
            "UPDATE assignments SET test_head_sha='stale-head', "
            "test_base_sha='stale-base', test_patch_id='stale-patch' "
            "WHERE assignment_id='aid-1'"
        )
        coord_db.commit()
        self._config(monkeypatch)
        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha",
            lambda repo, branch: (_ for _ in ()).throw(RuntimeError("rate limited")),
        )

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_state, test_head_sha, test_base_sha, test_patch_id "
            "FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] == "passed"
        assert row["test_head_sha"] is None
        assert row["test_base_sha"] is None
        assert row["test_patch_id"] is None

    def test_retest_with_probes_returning_none_clears_stale_anchors(
        self, coord_db, monkeypatch
    ) -> None:
        """The observed quadraui#595 failure mode: the probes don't raise,
        they just all come back `None` (a secondary rate-limit 403 that
        `get_branch_sha`/`get_branch_patch_id` swallow into `None` rather
        than raising). The old `if head is None and base is None and
        patch_id is None: return` guard treated this identically to "nothing
        to capture" and skipped the write — which is right for a first
        verdict (nothing to lose) but wrong for a re-test (loses the fact
        that the standing anchors are now stale)."""
        self._seed_assignment(coord_db)
        coord_db.execute(
            "UPDATE assignments SET test_head_sha='stale-head', "
            "test_base_sha='stale-base', test_patch_id='stale-patch' "
            "WHERE assignment_id='aid-1'"
        )
        coord_db.commit()
        self._config(monkeypatch)
        monkeypatch.setattr("coord.github_ops.get_branch_sha", lambda repo, branch: None)
        monkeypatch.setattr(
            "coord.github_ops.get_branch_patch_id", lambda repo, base, branch: None,
        )

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_head_sha, test_base_sha, test_patch_id "
            "FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_head_sha"] is None
        assert row["test_base_sha"] is None
        assert row["test_patch_id"] is None

    def test_repo_not_in_config_leaves_anchor_null(self, coord_db, monkeypatch) -> None:
        self._seed_assignment(coord_db)

        class _EmptyCfg:
            def repo(self, name):
                return None

        from coord import config as _config_mod
        monkeypatch.setattr(_config_mod, "load", lambda *a, **k: _EmptyCfg())

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_base_sha FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_base_sha"] is None

    def test_repo_not_in_config_on_retest_clears_stale_anchor(
        self, coord_db, monkeypatch
    ) -> None:
        """#2706: same guarantee as the `gh`-probe-failure cases, but for the
        repo-unresolvable-in-config path — it must also null out a prior
        verdict's anchors on a re-test rather than silently leaving them."""
        self._seed_assignment(coord_db)
        coord_db.execute(
            "UPDATE assignments SET test_head_sha='stale-head', "
            "test_base_sha='stale-base', test_patch_id='stale-patch' "
            "WHERE assignment_id='aid-1'"
        )
        coord_db.commit()

        class _EmptyCfg:
            def repo(self, name):
                return None

        from coord import config as _config_mod
        monkeypatch.setattr(_config_mod, "load", lambda *a, **k: _EmptyCfg())

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_head_sha, test_base_sha, test_patch_id "
            "FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_head_sha"] is None
        assert row["test_base_sha"] is None
        assert row["test_patch_id"] is None

    def test_milestone_repo_resolves_feature_branch_as_base(
        self, coord_db, monkeypatch
    ) -> None:
        """#934: a repo that opted into the develop/feature-branch git model
        resolves the milestone's feature/ms-NN branch as the base — not the
        flat default_branch — mirroring `enqueue_approved_work`."""
        self._seed_assignment(coord_db)
        self._config(monkeypatch, develop_branch="develop")
        monkeypatch.setattr(
            "coord.github_ops.get_issue",
            lambda repo, issue_number: {"milestone": {"number": 7}},
        )
        seen_bases = []

        def _get_sha(repo, branch):
            seen_bases.append(branch)
            return f"sha-for-{branch}"

        monkeypatch.setattr("coord.github_ops.get_branch_sha", _get_sha)
        monkeypatch.setattr(
            "coord.github_ops.get_branch_patch_id", lambda repo, base, branch: "patch",
        )

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_base_sha FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_base_sha"] == "sha-for-feature/ms-7"
        assert "feature/ms-7" in seen_bases

    def test_fresh_verdict_clears_persisted_stale_smoke_merge_error(
        self, coord_db, monkeypatch
    ) -> None:
        """#3917: a merge-queue entry parked on "smoke test verdict is
        stale" against the OLD branch head must not keep showing that error
        once a fresh terminal verdict's anchors are actually confirmed live
        — nothing but a real `coord merge` attempt used to clear it (#420),
        which is exactly what let quadraui#2173 re-test the same stale
        reading five times."""
        from coord import merge_queue as mq
        from coord.models import Assignment

        self._seed_assignment(coord_db)
        self._config(monkeypatch)
        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha",
            lambda repo, branch: {"worker/aid-1": "4fb8bea", "main": "main-sha"}[branch],
        )
        monkeypatch.setattr(
            "coord.github_ops.get_branch_patch_id",
            lambda repo, base, branch: "fdfcd8d",
        )

        work = Assignment(
            machine_name="m1", repo_name="api", issue_number=1, issue_title="t",
            assignment_id="aid-1", type="work", status="done", branch="worker/aid-1",
        )
        mq.enqueue(work, repo_github="acme/api", target_branch="main")
        items = mq.load_queue()
        items[0].error = (
            "smoke test verdict is stale: recorded against branch "
            "c6ef8e6, branch is now 4fb8bea — re-verify against the "
            "current base, then `coord test aid-1 --passed`"
        )
        mq.save_queue(items)

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        assert mq.load_queue()[0].error is None

    def test_failed_anchor_probe_does_not_clear_stale_smoke_merge_error(
        self, coord_db, monkeypatch
    ) -> None:
        """Only a CONFIRMED live observation (both anchor probes resolved)
        clears the stale-smoke error — a probe failure proves nothing
        moved, so the stale text must stand rather than being cleared on
        unconfirmed evidence."""
        from coord import merge_queue as mq
        from coord.models import Assignment

        self._seed_assignment(coord_db)
        self._config(monkeypatch)
        monkeypatch.setattr(
            "coord.github_ops.get_branch_sha",
            lambda repo, branch: (_ for _ in ()).throw(RuntimeError("gh unavailable")),
        )

        work = Assignment(
            machine_name="m1", repo_name="api", issue_number=1, issue_title="t",
            assignment_id="aid-1", type="work", status="done", branch="worker/aid-1",
        )
        mq.enqueue(work, repo_github="acme/api", target_branch="main")
        items = mq.load_queue()
        items[0].error = "smoke test verdict is stale: recorded against branch a, branch is now b"
        mq.save_queue(items)

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        assert mq.load_queue()[0].error is not None


class TestRecordTestVerdictToolchain:
    """#1629 (H-2): `test_toolchain` — the toolchain that produced a Test
    verdict — round-trips through `record_test_verdict` -> the DB -> the
    board projection, and a historical verdict with no toolchain renders as
    unknown rather than breaking anything."""

    @staticmethod
    def _seed_assignment(coord_db, *, assignment_id="aid-1"):
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title, branch) VALUES (?, 'm1', 'api', 1, 't', ?)",
            (assignment_id, f"worker/{assignment_id}"),
        )
        coord_db.commit()

    def test_toolchain_round_trips_through_the_db(self, coord_db) -> None:
        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1", test_state="passed", test_toolchain="rustc 1.95.0",
        )

        row = coord_db.execute(
            "SELECT test_state, test_toolchain FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] == "passed"
        assert row["test_toolchain"] == "rustc 1.95.0"

    def test_toolchain_round_trips_through_build_board(self, coord_db) -> None:
        from coord.state import build_board

        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1", test_state="failed",
            test_reason="boom", test_toolchain="python 3.12.4, node 20.11.0",
        )

        board = build_board()
        row = next(a for a in board.active if a.assignment_id == "aid-1")
        assert row.test_toolchain == "python 3.12.4, node 20.11.0"

    def test_omitted_toolchain_defaults_to_none(self, coord_db) -> None:
        """Every caller predating #1629 (and any that just doesn't have a
        toolchain to report) must keep working unchanged."""
        self._seed_assignment(coord_db)

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_toolchain FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_toolchain"] is None

    def test_a_later_verdict_without_a_toolchain_clears_the_old_one(self, coord_db) -> None:
        """test_toolchain describes THIS verdict — it must not survive a
        re-test that didn't resolve one, or a stale toolchain would
        misattribute the new result to hardware that didn't produce it."""
        self._seed_assignment(coord_db)
        record_test_verdict(
            assignment_id="aid-1", test_state="passed", test_toolchain="rustc 1.95.0",
        )

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        row = coord_db.execute(
            "SELECT test_toolchain FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_toolchain"] is None

    def test_historical_row_with_no_toolchain_column_value_is_none_not_a_crash(
        self, coord_db
    ) -> None:
        """A row written before #1629 has test_toolchain=NULL by construction
        (the ALTER TABLE migration adds the column with no default) — assert
        the read path (build_board -> Assignment) tolerates it."""
        from coord.state import build_board

        self._seed_assignment(coord_db, assignment_id="aid-old")
        coord_db.execute(
            "UPDATE assignments SET test_state='passed' WHERE assignment_id='aid-old'"
        )
        coord_db.commit()

        board = build_board()
        row = next(a for a in board.active if a.assignment_id == "aid-old")
        assert row.test_toolchain is None


class TestRecordTestVerdictInfraReclassification:
    """#3670: a `test_state="failed"` write whose `test_reason` describes an
    infrastructure outage (a Test-stage worktree deleted mid-run, a runner
    killed before it could report, no exit status ever produced) must be
    reclassified before it lands — cleared for an automatic Test-only
    re-dispatch, bounded by the same environmental retry budget every other
    Test-stage environmental death already uses (#3315), and WITHOUT ever
    recording the plain `"failed"` that would drive a `coord fix` round on
    code that was never actually tested."""

    @staticmethod
    def _seed_assignment(coord_db, *, assignment_id="aid-1"):
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title, branch, type, status) VALUES "
            "(?, 'm1', 'api', 1, 't', ?, 'work', 'done')",
            (assignment_id, f"worker/{assignment_id}"),
        )
        coord_db.commit()

    def test_infra_failure_is_cleared_for_retest_not_recorded_as_failed(
        self, coord_db,
    ) -> None:
        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1",
            test_state="failed",
            test_reason=(
                "worktree c376752262ba was deleted out from under the "
                "running pytest suite mid-run before an exit status was "
                "produced; infra issue, not a test result"
            ),
        )

        row = coord_db.execute(
            "SELECT test_state, test_reason, smoke_test FROM assignments "
            "WHERE assignment_id='aid-1'"
        ).fetchone()
        # Cleared, not failed — `dispatch_pending_smoke` picks a `None`
        # test_state right back up for a fresh Test-only re-dispatch; a
        # `coord fix` gate that only ever looks at `smoke_test == "fail"`
        # must see nothing to act on either.
        assert row["test_state"] is None
        assert row["smoke_test"] is None
        assert "reclassified as infrastructure" in row["test_reason"]
        assert "#3670" in row["test_reason"]

    def test_real_failure_with_exit_status_and_failing_tests_stays_failed(
        self, coord_db,
    ) -> None:
        """Acceptance: a genuine test failure — an exit status plus actual
        failing test names — must still reach `coord fix`, never get swept
        into the infra path."""
        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1",
            test_state="failed",
            test_reason=(
                "pytest exited 1: 2 failed, 10 passed — "
                "FAILED tests/test_widget.py::test_renders_border - "
                "AssertionError: expected 'X', got 'Y'"
            ),
        )

        row = coord_db.execute(
            "SELECT test_state, test_reason, smoke_test FROM assignments "
            "WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] == "failed"
        assert row["smoke_test"] == "fail"
        assert "FAILED tests/test_widget.py" in row["test_reason"]

    def test_infra_failure_tally_increments_across_consecutive_legs(
        self, coord_db,
    ) -> None:
        """The #3315 budget must be SHARED with every other Test-stage
        environmental death on this row, not a second, independent
        counter — consecutive infra deaths exhaust the same budget."""
        from coord.failure_class import ENVIRONMENTAL_RETRY_BUDGET

        self._seed_assignment(coord_db)
        reason = "no exit status was produced"

        for _ in range(ENVIRONMENTAL_RETRY_BUDGET - 1):
            record_test_verdict(
                assignment_id="aid-1", test_state="failed", test_reason=reason,
            )
            row = coord_db.execute(
                "SELECT test_state FROM assignments WHERE assignment_id='aid-1'"
            ).fetchone()
            assert row["test_state"] is None

        # The budget-th consecutive death parks the row instead of clearing
        # it for yet another automatic retry.
        record_test_verdict(
            assignment_id="aid-1", test_state="failed", test_reason=reason,
        )
        row = coord_db.execute(
            "SELECT test_state, test_reason FROM assignments "
            "WHERE assignment_id='aid-1'"
        ).fetchone()
        from coord.smoke import TEST_STATE_BLOCKED

        assert row["test_state"] == TEST_STATE_BLOCKED
        assert "retry budget" in row["test_reason"]
        assert "exhausted" in row["test_reason"]

    def test_no_work_assignment_is_created_by_infra_reclassification(
        self, coord_db,
    ) -> None:
        """Acceptance: an infra-classified Test failure never creates a
        `type="work"` row and never spends a fix round — it only ever
        touches its own row's `test_state`/`test_reason`."""
        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1",
            test_state="failed",
            test_reason="runner was killed before it could report",
        )

        rows = coord_db.execute(
            "SELECT assignment_id, type FROM assignments"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["assignment_id"] == "aid-1"
        assert rows[0]["type"] == "work"

    @pytest.mark.parametrize(
        "reason",
        [
            # KIND_NETWORK — a genuine test asserting on a named transport
            # token, or a parametrised pytest id carrying one.
            "pytest: 2 failed — AssertionError: Connection error raised "
            "unexpectedly by retry()",
            "FAILED test_named_transport_tokens[ECONNRESET] - "
            "AssertionError: expected retry, got raise",
            "fetch failed: AssertionError in test_http_client_retries",
            # KIND_API_ERROR — a worker legitimately reporting the status
            # its own test expected vs. got.
            "AssertionError: expected an api_error response body, got a "
            "plain 200",
            "FAILED test_provider_error_mapping - AssertionError: expected "
            "rate_limit_error, got overloaded_error",
        ],
    )
    def test_non_infra_environmental_signals_are_not_reclassified(
        self, coord_db, reason,
    ) -> None:
        """#3670 review (blocking): the reclassifier must gate on
        `KIND_INFRA` specifically, never the broader `is_environmental` —
        `test_reason` here is frequently the WORKER's own `SMOKE: fail ...`
        summary (`coord.notify`'s `test_reason=f"headless smoke:
        {verdict.reason}"`), so a genuine failing suite whose summary
        happens to contain a network/API wire token must still land
        `test_state="failed"` and stay reachable from `coord fix` — never
        silently erased into an unbounded retry loop."""
        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1", test_state="failed", test_reason=reason,
        )

        row = coord_db.execute(
            "SELECT test_state, test_reason, smoke_test FROM assignments "
            "WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] == "failed"
        assert row["smoke_test"] == "fail"
        assert row["test_reason"] == reason

    def test_stale_smoke_test_mirror_is_cleared_on_infra_reclassification(
        self, coord_db,
    ) -> None:
        """#3670 review (nit): a row that already carries `smoke_test='fail'`
        from an EARLIER genuine failure must not keep it once this leg's
        own failure is reclassified away from `"failed"` — `coord fix`
        gates on `smoke_test == "fail"`, so a stale mirror left in place
        would still drive the very fix round this reclassification exists
        to avoid."""
        self._seed_assignment(coord_db)

        # A genuine failure first — stamps the legacy mirror.
        record_test_verdict(
            assignment_id="aid-1", test_state="failed",
            test_reason="FAILED test_widget.py::test_x - AssertionError",
        )
        row = coord_db.execute(
            "SELECT smoke_test FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["smoke_test"] == "fail"

        # A later leg dies with an infra signature — must clear BOTH the
        # canonical test_state and the legacy smoke_test mirror.
        record_test_verdict(
            assignment_id="aid-1", test_state="failed",
            test_reason="no exit status was produced",
        )
        row = coord_db.execute(
            "SELECT test_state, smoke_test FROM assignments "
            "WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] is None
        assert row["smoke_test"] is None

    def test_fanout_parent_manifest_survives_an_infra_clear(self, coord_db) -> None:
        """#3670 review (blocking): the #3182 fan-out PARENT's own write
        (`coord.smoke.finalize_smoke_fanout` stamping the `[[smoke-fanout:
        ...]]` manifest in front of the aggregate verdict) must not be
        replaced wholesale by an infra clear — `_parse_fanout_manifest`/
        `finalize_smoke_fanout` need that manifest to find every sibling
        leg on a LATER re-stamp of this same round."""
        from coord.smoke import _encode_fanout_manifest, _parse_fanout_manifest

        self._seed_assignment(coord_db)
        manifest = _encode_fanout_manifest(
            [
                ("leg-macos", ("macos",), "make smoke"),
                ("leg-gtk", ("gtk", "windows"), "make smoke"),
            ]
        )
        record_test_verdict(
            assignment_id="aid-1",
            test_state="failed",
            test_reason=(
                f"{manifest}\nTest stage failed (#3182): capability set "
                "[macos] failed — runner was killed before it could report."
            ),
        )

        row = coord_db.execute(
            "SELECT test_state, test_reason FROM assignments "
            "WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] is None
        legs = _parse_fanout_manifest(row["test_reason"])
        assert legs is not None
        assert {leg_id for leg_id, _caps, _cmd in legs} == {"leg-macos", "leg-gtk"}

    def test_fanout_parent_infra_clear_releases_every_leg_smoke_claim(
        self, coord_db,
    ) -> None:
        """#3670 review (blocking): any writer that clears a fan-out
        parent's `test_state`/`test_reason` must also release the
        per-partition `smoke_claims` it names (mirrors
        `reset_work_test_state`, #3333) — otherwise `claim_smoke_dispatch`
        refuses the very next dispatch attempt for that partition even
        though the row now reads as "cleared for automatic re-dispatch"."""
        from coord.smoke import _encode_fanout_manifest

        self._seed_assignment(coord_db)
        manifest = _encode_fanout_manifest(
            [
                ("leg-macos", ("macos",), "make smoke"),
                ("leg-gtk", ("gtk", "windows"), "make smoke"),
            ]
        )
        assert state.claim_smoke_dispatch("aid-1", "macos") is True
        assert state.claim_smoke_dispatch("aid-1", "gtk+windows") is True

        record_test_verdict(
            assignment_id="aid-1",
            test_state="failed",
            test_reason=(
                f"{manifest}\nTest stage failed (#3182): capability set "
                "[macos] failed — runner was killed before it could report."
            ),
        )

        # Both partitions reclaimable — a fresh fan-out dispatch for this
        # round is never blocked by a claim the infra clear just orphaned.
        assert state.claim_smoke_dispatch("aid-1", "macos") is True
        assert state.claim_smoke_dispatch("aid-1", "gtk+windows") is True

    def test_mute_leg_tally_carries_forward_across_an_infra_clear(
        self, coord_db,
    ) -> None:
        """#3670 review: an infra clear must carry the #2272 mute-leg tally
        forward exactly like every OTHER environmental clear
        (`coord.reconcile.propagate_smoke_terminal_failure`'s single-leg
        branch) — dropping it would silently hand the row a fresh mute-leg
        budget every time an infra death interleaves with a mute leg."""
        from coord.smoke import mute_smoke_tally

        self._seed_assignment(coord_db)
        record_test_verdict(
            assignment_id="aid-1", test_state="running",
            test_reason=f"{mute_smoke_tally(1)} — Test stage running.",
        )

        record_test_verdict(
            assignment_id="aid-1", test_state="failed",
            test_reason="no exit status was produced",
        )

        row = coord_db.execute(
            "SELECT test_reason FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert mute_smoke_tally(1) in row["test_reason"]

    def test_abandoned_background_tally_carries_forward_across_an_infra_clear(
        self, coord_db,
    ) -> None:
        """#3737 review (blocking): an infra clear must carry the #3737
        abandoned-background tally forward exactly like the #2272 mute-leg
        tally above — this reclassify path is a second writer of
        `test_reason` on the SAME row the #3737 budget accrues against, and
        without re-stating it here an infra death interleaving with an
        abandoned-background leg would silently hand the row a fresh
        budget."""
        from coord.smoke import abandoned_background_smoke_tally

        self._seed_assignment(coord_db)
        record_test_verdict(
            assignment_id="aid-1", test_state="running",
            test_reason=(
                f"{abandoned_background_smoke_tally(2)} — Test stage running."
            ),
        )

        record_test_verdict(
            assignment_id="aid-1", test_state="failed",
            test_reason="no exit status was produced",
        )

        row = coord_db.execute(
            "SELECT test_reason FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert abandoned_background_smoke_tally(2) in row["test_reason"]


class TestRecordTestVerdictMirrorClearedOnRegression:
    """#4505: the legacy `smoke_test` mirror must never outlive the
    `test_state` it was derived from. A row whose `test_state` regresses
    back to `None` (a #3309 stale-verdict clear) or `"running"` (a fresh
    dispatch's stamp) previously left a PRIOR terminal verdict's mirror
    (`smoke_test='pass'`/`'fail'`) standing untouched — `coord.pipeline`'s
    status rendering and `coord fix`'s `smoke_test`-gated dispatch both read
    that stale mirror as a real, current verdict, producing the exact
    board-vs-gate disagreement #4505 reported: `coord gates` correctly
    blocks on "no verdict recorded" (it reads the canonical `test_state`
    column) while `coord status`/the dashboard show `smoke_passed`/
    `awaiting review` (they also consult the mirror)."""

    @staticmethod
    def _seed_assignment(coord_db, *, assignment_id="aid-1"):
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title, branch, type, status) VALUES "
            "(?, 'm1', 'api', 1, 't', ?, 'work', 'done')",
            (assignment_id, f"worker/{assignment_id}"),
        )
        coord_db.commit()

    def test_clearing_a_stale_passed_verdict_also_clears_the_mirror(
        self, coord_db,
    ) -> None:
        """Mirrors `dispatch_pending_smoke`'s own #3309 stale-verdict clear:
        `record_test_verdict(test_state=None, ...)` on a row that already
        carries `smoke_test='pass'` from an earlier terminal verdict."""
        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1", test_state="passed", test_reason="headless smoke",
        )
        row = coord_db.execute(
            "SELECT test_state, smoke_test FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] == "passed"
        assert row["smoke_test"] == "pass"

        record_test_verdict(
            assignment_id="aid-1", test_state=None,
            test_reason="Cleared a #1479-stale 'passed' Test verdict for re-dispatch.",
        )
        row = coord_db.execute(
            "SELECT test_state, smoke_test FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] is None
        assert row["smoke_test"] is None, (
            "a cleared test_state must never leave a stale 'pass' mirror "
            "behind — that is the exact board-vs-gate disagreement #4505 "
            "reported"
        )

    def test_stamping_running_over_a_prior_passed_verdict_clears_the_mirror(
        self, coord_db,
    ) -> None:
        """Mirrors `_dispatch_smoke_single_leg`'s `test_state='running'`
        dispatch stamp, which never supplies its own `smoke_test` and must
        not inherit a prior round's mirror."""
        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1", test_state="failed", test_reason="assertion failed",
        )
        row = coord_db.execute(
            "SELECT smoke_test FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["smoke_test"] == "fail"

        record_test_verdict(
            assignment_id="aid-1", test_state="running",
            test_reason="dispatched: Test stage running (#1426)",
        )
        row = coord_db.execute(
            "SELECT test_state, smoke_test FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] == "running"
        assert row["smoke_test"] is None, (
            "a fresh 'running' stamp must not leave an earlier round's "
            "'fail' mirror standing — that reads as a decided verdict on a "
            "leg that hasn't reported yet"
        )

    def test_fresh_dispatch_with_no_prior_verdict_leaves_mirror_null(
        self, coord_db,
    ) -> None:
        """The common, non-regressing case: a row's very first dispatch has
        no prior verdict to clear — `smoke_test` stays `NULL`, not touched
        either way."""
        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1", test_state="running",
            test_reason="dispatched: Test stage running (#1426)",
        )
        row = coord_db.execute(
            "SELECT test_state, smoke_test FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["test_state"] == "running"
        assert row["smoke_test"] is None


class TestRecordTestVerdictBaselineRedStreak:
    """#3386 (item 3 of #3378): `_record_test_verdict_local` is the single
    write choke point (#1337) both the automatic `SMOKE: baseline-red` path
    and the human `coord test --skipped ... --reason "baseline-red
    (#2170): ..."` remedy route through — so it is where the per-repo
    consecutive baseline-red streak must be kept, to guarantee neither path
    can dodge the count the way each independently rendered as an
    indistinguishable "passed" before #3378 item 2.

    Persisted in `board_meta` (see `record_baseline_red_classification`'s
    docstring), so `coord_db` (autouse, conftest.py) already gives every
    test here a private, isolated connection — no extra fixture needed.
    """

    @staticmethod
    def _seed_assignment(coord_db, *, assignment_id="aid-1", repo_name="api"):
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title, branch) VALUES (?, 'm1', ?, 1, 't', ?)",
            (assignment_id, repo_name, f"worker/{assignment_id}"),
        )
        coord_db.commit()

    def test_baseline_red_skip_increments_the_repo_streak(self, coord_db) -> None:
        from coord.state import baseline_red_streak

        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1", test_state="skipped",
            test_reason="baseline-red (#2170): pre-existing failures",
            test_confirmation="baseline_red",
        )

        assert baseline_red_streak("api") == 1

    def test_repeated_baseline_red_skips_accumulate_across_assignments(
        self, coord_db,
    ) -> None:
        from coord.state import baseline_red_streak

        self._seed_assignment(coord_db, assignment_id="aid-1")
        self._seed_assignment(coord_db, assignment_id="aid-2")

        for aid in ("aid-1", "aid-2"):
            record_test_verdict(
                assignment_id=aid, test_state="skipped",
                test_confirmation="baseline_red",
            )

        assert baseline_red_streak("api") == 2

    def test_structural_skip_does_not_touch_the_streak(self, coord_db) -> None:
        """No `test_confirmation` at all (#1076/#1152's ordinary
        "nothing to smoke-test" skip) says nothing about the merge base —
        must never be counted as a baseline-red classification."""
        from coord.state import baseline_red_streak

        self._seed_assignment(coord_db)

        record_test_verdict(
            assignment_id="aid-1", test_state="skipped",
            test_reason="contract/fixture-only, nothing to smoke-test",
        )

        assert baseline_red_streak("api") == 0

    def test_genuine_passed_verdict_clears_an_existing_streak(self, coord_db) -> None:
        from coord.state import baseline_red_streak, record_baseline_red_classification

        self._seed_assignment(coord_db, assignment_id="aid-1")
        record_baseline_red_classification("api")
        record_baseline_red_classification("api")
        assert baseline_red_streak("api") == 2

        record_test_verdict(assignment_id="aid-1", test_state="passed")

        assert baseline_red_streak("api") == 0

    def test_an_unconfirmed_passed_verdict_does_not_clear_the_streak(
        self, coord_db,
    ) -> None:
        """#3386 review: `test_confirmation="unconfirmed"` (#2464's
        no-independent-re-run-was-possible fallback, stamped by
        `coord.notify._confirmed_pass_verdict`) is a self-report, not
        evidence the merge base is clean. Clearing the streak on one of
        these would let an ordinary environmental hiccup (missing
        toolchain, timeout) on a later, unrelated assignment silently
        reset a repo already at the #3386 limit back to 0 — reproducing
        the exact silent bypass #3386 exists to close."""
        from coord.state import baseline_red_streak, record_baseline_red_classification

        self._seed_assignment(coord_db, assignment_id="aid-1")
        record_baseline_red_classification("api")
        record_baseline_red_classification("api")
        assert baseline_red_streak("api") == 2

        record_test_verdict(
            assignment_id="aid-1", test_state="passed",
            test_confirmation="unconfirmed",
        )

        assert baseline_red_streak("api") == 2

    def test_a_confirmed_passed_verdict_clears_the_streak(self, coord_db) -> None:
        """The positive case for the fix above: a genuinely confirmed
        `passed` (`test_confirmation="confirmed"`) is real evidence and
        must still clear the streak."""
        from coord.state import baseline_red_streak, record_baseline_red_classification

        self._seed_assignment(coord_db, assignment_id="aid-1")
        record_baseline_red_classification("api")

        record_test_verdict(
            assignment_id="aid-1", test_state="passed",
            test_confirmation="confirmed",
        )

        assert baseline_red_streak("api") == 0

    def test_a_failed_verdict_does_not_clear_the_streak(self, coord_db) -> None:
        """A `failed` verdict says the BRANCH is broken, not that the base
        is clean — must not reset a chronic baseline-red streak."""
        from coord.state import baseline_red_streak, record_baseline_red_classification

        self._seed_assignment(coord_db, assignment_id="aid-1")
        record_baseline_red_classification("api")

        record_test_verdict(
            assignment_id="aid-1", test_state="failed", test_reason="real failure",
        )

        assert baseline_red_streak("api") == 1

    def test_streak_is_tracked_per_repo(self, coord_db) -> None:
        from coord.state import baseline_red_streak

        self._seed_assignment(coord_db, assignment_id="aid-1", repo_name="api")
        self._seed_assignment(coord_db, assignment_id="aid-2", repo_name="web")

        record_test_verdict(
            assignment_id="aid-1", test_state="skipped",
            test_confirmation="baseline_red",
        )

        assert baseline_red_streak("api") == 1
        assert baseline_red_streak("web") == 0

    def test_literal_matches_the_canonical_confirm_test_constant(self) -> None:
        """`_record_test_verdict_local` compares `test_confirmation` against
        the literal `"baseline_red"` rather than importing
        `coord.confirm_test.TEST_CONFIRMATION_BASELINE_RED` (that would be a
        circular import: `coord.confirm_test` -> `coord.revalidate` ->
        `coord.merge_queue` -> `coord.state`). Pin the literal against the
        canonical constant so the two can never silently drift apart
        (#2096)."""
        from coord.confirm_test import TEST_CONFIRMATION_BASELINE_RED

        assert TEST_CONFIRMATION_BASELINE_RED == "baseline_red"

    def test_unconfirmed_literal_matches_the_canonical_confirm_test_constant(
        self,
    ) -> None:
        """Same circular-import constraint as the sibling pin above, for the
        `test_confirmation != "unconfirmed"` guard added on review: pin the
        literal against `coord.confirm_test.TEST_CONFIRMATION_UNCONFIRMED`
        so the two can never silently drift apart (#2096)."""
        from coord.confirm_test import TEST_CONFIRMATION_UNCONFIRMED

        assert TEST_CONFIRMATION_UNCONFIRMED == "unconfirmed"


class TestRecordUatVerdict:
    """#2687: `record_uat_verdict` — the single-row seam writer behind
    `coord uat <id> --passed|--failed`. Deliberately simpler than
    `record_test_verdict`: no legacy mirror column, no staleness anchor —
    see `coord.models.Assignment.uat_state`'s docstring for why."""

    @staticmethod
    def _seed_assignment(coord_db, *, assignment_id="aid-1", branch="worker/aid-1"):
        coord_db.execute(
            "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
            "issue_number, issue_title, branch) VALUES (?, 'm1', 'api', 1, 't', ?)",
            (assignment_id, branch),
        )
        coord_db.commit()

    def test_records_passed_verdict(self, coord_db) -> None:
        self._seed_assignment(coord_db)
        record_uat_verdict(assignment_id="aid-1", uat_state="passed")

        row = coord_db.execute(
            "SELECT uat_state, uat_reason FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["uat_state"] == "passed"
        assert row["uat_reason"] is None

    def test_records_failed_verdict_with_reason(self, coord_db) -> None:
        self._seed_assignment(coord_db)
        record_uat_verdict(
            assignment_id="aid-1", uat_state="failed", uat_reason="logo is cropped",
        )

        row = coord_db.execute(
            "SELECT uat_state, uat_reason FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["uat_state"] == "failed"
        assert row["uat_reason"] == "logo is cropped"

    def test_clearing_verdict_sets_null(self, coord_db) -> None:
        self._seed_assignment(coord_db)
        record_uat_verdict(assignment_id="aid-1", uat_state="passed")
        record_uat_verdict(assignment_id="aid-1", uat_state=None)

        row = coord_db.execute(
            "SELECT uat_state FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["uat_state"] is None

    def test_failed_verdict_adds_issue_context_entry(self, coord_db) -> None:
        # #2687: "a --failed verdict should read as actionable feedback on
        # the PR the same way a failed test verdict does" — carried into
        # the per-issue digest exactly like a failed Test-gate verdict is.
        self._seed_assignment(coord_db)
        record_uat_verdict(
            assignment_id="aid-1", uat_state="failed", uat_reason="logo is cropped",
        )

        rows = coord_db.execute(
            "SELECT body, source FROM issue_context WHERE repo_name='api' AND issue_number=1"
        ).fetchall()
        assert any(
            r["source"] == "uat" and "logo is cropped" in r["body"] for r in rows
        )

    def test_passed_verdict_round_trips_through_build_board(self, coord_db) -> None:
        from coord.state import build_board

        self._seed_assignment(coord_db)
        record_uat_verdict(assignment_id="aid-1", uat_state="passed")

        board = build_board()
        row = next(a for a in board.active if a.assignment_id == "aid-1")
        assert row.uat_state == "passed"

    def test_actor_defaults_to_operator(self, coord_db) -> None:
        # #3188: `coord uat` (and every pre-#3188 caller) never passes
        # `actor` -- must still read as "operator" on the board.
        self._seed_assignment(coord_db)
        record_uat_verdict(assignment_id="aid-1", uat_state="passed")

        row = coord_db.execute(
            "SELECT uat_actor FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["uat_actor"] == "operator"

    def test_customer_verdict_is_attributed(self, coord_db) -> None:
        # #3188: a portal preview sign-off records "customer" so the board
        # says who approved.
        self._seed_assignment(coord_db)
        record_uat_verdict(
            assignment_id="aid-1", uat_state="failed",
            uat_reason="wrong logo", actor="customer",
        )

        row = coord_db.execute(
            "SELECT uat_state, uat_reason, uat_actor FROM assignments "
            "WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["uat_state"] == "failed"
        assert row["uat_actor"] == "customer"

        digest_rows = coord_db.execute(
            "SELECT body FROM issue_context WHERE repo_name='api' AND issue_number=1"
        ).fetchall()
        assert any(
            "UAT FAILED (customer): wrong logo" in r["body"] for r in digest_rows
        )

    def test_operator_override_of_a_customer_verdict_preserves_the_prior_one(
        self, coord_db,
    ) -> None:
        # #3188: "do not silently widen the gate" -- an operator's
        # `--passed` must still work even after a customer's
        # `changes_requested`, but the customer's verdict must not vanish
        # with no trace: it is folded into `uat_prior` rather than dropped.
        self._seed_assignment(coord_db)
        record_uat_verdict(
            assignment_id="aid-1", uat_state="failed",
            uat_reason="wrong logo", actor="customer",
        )
        record_uat_verdict(assignment_id="aid-1", uat_state="passed", actor="operator")

        row = coord_db.execute(
            "SELECT uat_state, uat_actor, uat_prior FROM assignments "
            "WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["uat_state"] == "passed"
        assert row["uat_actor"] == "operator"
        prior = json.loads(row["uat_prior"])
        assert prior == {
            "state": "failed", "reason": "wrong logo", "actor": "customer",
        }

    def test_repeating_the_same_verdict_and_actor_does_not_touch_prior(
        self, coord_db,
    ) -> None:
        self._seed_assignment(coord_db)
        record_uat_verdict(assignment_id="aid-1", uat_state="passed", actor="operator")
        record_uat_verdict(assignment_id="aid-1", uat_state="passed", actor="operator")

        row = coord_db.execute(
            "SELECT uat_prior FROM assignments WHERE assignment_id='aid-1'"
        ).fetchone()
        assert row["uat_prior"] is None

    def test_uat_actor_and_uat_prior_excluded_from_whole_board_upsert(
        self, coord_db,
    ) -> None:
        """Same #1482 exclusion as `test_uat_state_excluded_from_whole_board_
        upsert` above, for the two #3188 columns: a stale `save_board()`
        snapshot (every `Assignment` defaults `uat_actor`/`uat_prior` to
        `None`) must never clobber a verdict already recorded through the
        dedicated seam writer."""
        from coord.models import Assignment, Board
        from coord.state import build_board, save_board

        self._seed_assignment(coord_db)
        record_uat_verdict(
            assignment_id="aid-1", uat_state="failed",
            uat_reason="wrong logo", actor="customer",
        )
        record_uat_verdict(assignment_id="aid-1", uat_state="passed", actor="operator")

        stale_snapshot = Board(active=[
            Assignment(
                machine_name="m1", repo_name="api", issue_number=1, issue_title="t",
                assignment_id="aid-1", branch="worker/aid-1",
                uat_state=None, uat_actor=None, uat_prior=None,
            ),
        ])
        save_board(stale_snapshot)

        board = build_board()
        row = next(a for a in board.active if a.assignment_id == "aid-1")
        assert row.uat_state == "passed"
        assert row.uat_actor == "operator"
        assert json.loads(row.uat_prior) == {
            "state": "failed", "reason": "wrong logo", "actor": "customer",
        }

    def test_uat_state_excluded_from_whole_board_upsert(self, coord_db) -> None:
        """Mirrors test_state's #1482 exclusion: a stale in-memory
        `save_board()` snapshot (no `uat_state` known to it — every
        `Assignment` defaults to `None`) must never clobber a verdict
        already recorded through the dedicated seam writer."""
        from coord.models import Assignment, Board
        from coord.state import build_board, save_board

        self._seed_assignment(coord_db)
        record_uat_verdict(assignment_id="aid-1", uat_state="passed")

        stale_snapshot = Board(active=[
            Assignment(
                machine_name="m1", repo_name="api", issue_number=1, issue_title="t",
                assignment_id="aid-1", branch="worker/aid-1", uat_state=None,
            ),
        ])
        save_board(stale_snapshot)

        board = build_board()
        row = next(a for a in board.active if a.assignment_id == "aid-1")
        assert row.uat_state == "passed"


class TestVerdictSourceRoundTrip:
    """#1956: `verdict_source`/`verdict_source_reason` round-trip through the
    whole-board upsert (`save_board` -> `_UPSERT_SQL`/`_assignment_upsert_params`
    -> `build_board` -> `row_to_assignment`) — the write path #1956's
    `coord.auto_loop` override stamps into, and every other whole-board saver
    (the periodic reconcile ticks chief among them) shares."""

    def test_round_trips_through_save_and_build_board(self, coord_db) -> None:
        from coord.models import Assignment, Board
        from coord.state import build_board, save_board

        review = Assignment(
            machine_name="precision",
            repo_name="api",
            issue_number=42,
            issue_title="[review] fix the thing",
            assignment_id="rev-vs-1",
            type="review",
            status="done",
            review_verdict="approve",
            verdict_source="overridden",
            verdict_source_reason="#476 approve-with-nits gate: blocking=0",
            dispatched_at=1.0,
            finished_at=2.0,
        )
        save_board(Board(active=[], completed=[review]))

        board = build_board()
        row = next(a for a in board.completed if a.assignment_id == "rev-vs-1")
        assert row.verdict_source == "overridden"
        assert row.verdict_source_reason == "#476 approve-with-nits gate: blocking=0"

    def test_once_set_a_later_upsert_without_it_does_not_erase_it(
        self, coord_db,
    ) -> None:
        """Mirrors review_verdict_original's own COALESCE-preserve guard
        (#1456): a later whole-board save from a path that doesn't know
        about provenance (agent reload, thin-client round-trip) must not
        silently erase a value already recorded."""
        from coord.models import Assignment, Board
        from coord.state import build_board, save_board

        review = Assignment(
            machine_name="precision",
            repo_name="api",
            issue_number=42,
            issue_title="[review] fix the thing",
            assignment_id="rev-vs-2",
            type="review",
            status="done",
            review_verdict="approve",
            verdict_source="recovered",
            verdict_source_reason="header missing, recovered from transcript",
            dispatched_at=1.0,
            finished_at=2.0,
        )
        save_board(Board(active=[], completed=[review]))

        # A later save of the SAME row with no provenance set (e.g. a stale
        # snapshot from a code path predating #1956).
        stale = Assignment(
            machine_name="precision",
            repo_name="api",
            issue_number=42,
            issue_title="[review] fix the thing",
            assignment_id="rev-vs-2",
            type="review",
            status="done",
            review_verdict="approve",
            dispatched_at=1.0,
            finished_at=2.0,
        )
        save_board(Board(active=[], completed=[stale]))

        board = build_board()
        row = next(a for a in board.completed if a.assignment_id == "rev-vs-2")
        assert row.verdict_source == "recovered"
        assert row.verdict_source_reason == "header missing, recovered from transcript"


class TestLoadReviewAssignmentsMissingCost:
    """#2476: coord.state.load_review_assignments_missing_cost — feeds the
    `coord backfill-review-cost` one-shot repair."""

    def _review(self, aid: str, *, status: str, cost_usd: float | None = None):
        from coord.models import Assignment

        return Assignment(
            machine_name="laptop", repo_name="api", issue_number=42,
            issue_title="[review] fix", assignment_id=aid, type="review",
            status=status, dispatched_at=1.0, finished_at=2.0,
            cost_usd=cost_usd,
        )

    def test_finds_terminal_review_with_null_cost(self, coord_db) -> None:
        from coord.models import Board
        from coord.state import load_review_assignments_missing_cost, save_board

        save_board(Board(active=[], completed=[self._review("m1", status="done")]))

        rows = load_review_assignments_missing_cost()
        assert [r["assignment_id"] for r in rows] == ["m1"]

    def test_excludes_row_that_already_has_cost(self, coord_db) -> None:
        from coord.models import Board
        from coord.state import load_review_assignments_missing_cost, save_board

        save_board(Board(
            active=[], completed=[self._review("m2", status="done", cost_usd=1.5)],
        ))

        rows = load_review_assignments_missing_cost()
        assert rows == []

    def test_excludes_zero_cost_row_too(self, coord_db) -> None:
        """cost_usd=0.0 is exactly as uncaptured as NULL — must still be a
        candidate (never actually written by the live capture path, which
        only ever writes cost > 0, but a defensive belt-and-suspenders
        check)."""
        from coord.models import Board
        from coord.state import load_review_assignments_missing_cost, save_board

        save_board(Board(
            active=[], completed=[self._review("m3", status="done", cost_usd=0.0)],
        ))

        rows = load_review_assignments_missing_cost()
        assert [r["assignment_id"] for r in rows] == ["m3"]

    def test_excludes_running_pending_and_finalizing(self, coord_db) -> None:
        """A still-in-flight or not-yet-promoted review has no final cost to
        recover yet — those are for the live path (or a later backfill run),
        not this one-shot repair."""
        from coord.models import Board
        from coord.state import load_review_assignments_missing_cost, save_board

        save_board(Board(active=[
            self._review("running1", status="running"),
            self._review("pending1", status="pending"),
            self._review("finalizing1", status="finalizing"),
        ], completed=[]))

        rows = load_review_assignments_missing_cost()
        assert rows == []

    def test_includes_failed_and_advisory(self, coord_db) -> None:
        """Cost capture is independent of whether the review's findings post
        succeeded — a failed/advisory review still spent real money and
        should still be recovered."""
        from coord.models import Board
        from coord.state import load_review_assignments_missing_cost, save_board

        save_board(Board(active=[], completed=[
            self._review("failed1", status="failed"),
            self._review("adv1", status="advisory"),
        ]))

        rows = {r["assignment_id"] for r in load_review_assignments_missing_cost()}
        assert rows == {"failed1", "adv1"}

    def test_filters_by_repo(self, coord_db) -> None:
        from coord.models import Assignment, Board
        from coord.state import load_review_assignments_missing_cost, save_board

        other_repo = Assignment(
            machine_name="laptop", repo_name="other", issue_number=1,
            issue_title="[review] fix", assignment_id="other1", type="review",
            status="done", dispatched_at=1.0, finished_at=2.0,
        )
        save_board(Board(
            active=[], completed=[self._review("api1", status="done"), other_repo],
        ))

        rows = load_review_assignments_missing_cost(repo_name="api")
        assert [r["assignment_id"] for r in rows] == ["api1"]


class TestCostCaptureState:
    """#3158: the tri-state ``cost_capture_state`` column — "captured" (set
    alongside a real ``cost_usd``), "unmeasured" (a full-log parse found
    nothing), and NULL ("uncaptured" — nobody has looked yet) must stay
    distinguishable, per #1763's "never silently priced at $0"."""

    def _assignment(self, aid: str) -> None:
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        record_dispatched_assignment(
            assignment=Assignment(
                assignment_id=aid, machine_name="laptop", repo_name="api",
                issue_number=1, issue_title="x", type="work", status="running",
                dispatched_at=1.0,
            ),
            repo_github="acme/api",
        )

    def test_update_assignment_cost_stamps_captured(self, coord_db) -> None:
        from coord.state import get_connection, update_assignment_cost

        self._assignment("c1")
        update_assignment_cost("c1", 2.5)

        row = get_connection().execute(
            "SELECT cost_usd, cost_capture_state FROM assignments "
            "WHERE assignment_id='c1'"
        ).fetchone()
        assert row["cost_usd"] == 2.5
        assert row["cost_capture_state"] == "captured"

    def test_mark_cost_unmeasured_sets_state_when_cost_still_null(
        self, coord_db,
    ) -> None:
        from coord.state import get_connection, mark_cost_unmeasured

        self._assignment("c2")
        mark_cost_unmeasured("c2")

        row = get_connection().execute(
            "SELECT cost_usd, cost_capture_state FROM assignments "
            "WHERE assignment_id='c2'"
        ).fetchone()
        assert row["cost_usd"] is None
        assert row["cost_capture_state"] == "unmeasured"

    def test_mark_cost_unmeasured_never_downgrades_a_captured_cost(
        self, coord_db,
    ) -> None:
        """A real captured cost must never be clobbered back to
        'unmeasured' — the guard is `cost_usd IS NULL`, checked at write
        time, not just "call update_assignment_cost first"."""
        from coord.state import (
            get_connection,
            mark_cost_unmeasured,
            update_assignment_cost,
        )

        self._assignment("c3")
        update_assignment_cost("c3", 4.0)
        mark_cost_unmeasured("c3")

        row = get_connection().execute(
            "SELECT cost_usd, cost_capture_state FROM assignments "
            "WHERE assignment_id='c3'"
        ).fetchone()
        assert row["cost_usd"] == 4.0
        assert row["cost_capture_state"] == "captured"


class TestLoadTerminalAssignmentsMissingCost:
    """#3158: coord.state.load_terminal_assignments_missing_cost — the
    fleet-wide, all-types generalization of #2476's review-only query,
    feeding `coord backfill-cost`."""

    def _row(
        self, aid: str, *, status: str = "done", type_: str = "work",
        cost_usd: float | None = None, repo_name: str = "api",
    ):
        from coord.models import Assignment

        return Assignment(
            machine_name="laptop", repo_name=repo_name, issue_number=1,
            issue_title="x", assignment_id=aid, type=type_,
            status=status, dispatched_at=1.0, finished_at=2.0,
            cost_usd=cost_usd,
        )

    def test_finds_terminal_work_row_with_null_cost(self, coord_db) -> None:
        from coord.models import Board
        from coord.state import load_terminal_assignments_missing_cost, save_board

        save_board(Board(active=[], completed=[
            self._row("w1", status="merged", type_="work"),
        ]))

        rows = load_terminal_assignments_missing_cost()
        assert [r["assignment_id"] for r in rows] == ["w1"]

    def test_includes_every_type_not_just_review(self, coord_db) -> None:
        from coord.models import Board
        from coord.state import load_terminal_assignments_missing_cost, save_board

        save_board(Board(active=[], completed=[
            self._row("w2", type_="work", status="merged"),
            self._row("s2", type_="smoke", status="failed"),
            self._row("r2", type_="review", status="done"),
            self._row("d2", type_="decomposition-chat", status="done"),
        ]))

        rows = {r["assignment_id"] for r in load_terminal_assignments_missing_cost()}
        assert rows == {"w2", "s2", "r2", "d2"}

    def test_excludes_row_marked_unmeasured(self, coord_db) -> None:
        """A row a previous backfill run already confirmed has nothing to
        give must not be re-fetched and re-parsed on every subsequent run."""
        from coord.models import Board
        from coord.state import (
            load_terminal_assignments_missing_cost,
            mark_cost_unmeasured,
            save_board,
        )

        save_board(Board(active=[], completed=[self._row("u1", status="failed")]))
        mark_cost_unmeasured("u1")

        rows = load_terminal_assignments_missing_cost()
        assert rows == []

    def test_excludes_running_pending_and_finalizing(self, coord_db) -> None:
        from coord.models import Board
        from coord.state import load_terminal_assignments_missing_cost, save_board

        save_board(Board(active=[
            self._row("running1", status="running"),
            self._row("pending1", status="pending"),
            self._row("finalizing1", status="finalizing", type_="review"),
        ], completed=[]))

        rows = load_terminal_assignments_missing_cost()
        assert rows == []

    def test_filters_by_repo(self, coord_db) -> None:
        from coord.models import Board
        from coord.state import load_terminal_assignments_missing_cost, save_board

        save_board(Board(active=[], completed=[
            self._row("api1", repo_name="api", status="merged"),
            self._row("other1", repo_name="other", status="merged"),
        ]))

        rows = load_terminal_assignments_missing_cost(repo_name="api")
        assert [r["assignment_id"] for r in rows] == ["api1"]


# ── #2597: cost/token capture rides out transient lock contention ──────────


class _FlakyConnProxy:
    """Wraps a real sqlite3 connection and makes its first *fail_times*
    ``execute()`` calls raise ``database is locked`` before delegating to
    the real connection — simulates a momentary collision with a concurrent
    writer without needing a genuine second OS-level connection against the
    in-memory ``coord_db`` fixture (which, being ``:memory:``, has no
    cross-connection contention to hold in the first place).

    #2726: the writers below now go through ``coord.sql.execute()``, which
    calls ``conn.cursor()`` then ``cursor.execute()`` rather than the
    sqlite3 connection-level ``.execute()`` shortcut — so ``cursor()`` must
    be implemented too, routed through a proxy cursor (below) that keeps
    the same counting/raising behavior. ``__module__`` is pinned to
    ``"sqlite3"`` so ``coord.sql.detect_dialect`` (keyed off
    ``type(conn).__module__``) recognizes this fake as SQLite instead of
    raising ``UnsupportedDialectError`` -- this only matters on the SQLite
    lane, since ``__getattr__`` below means ``coord.sql.unwrap()`` sees
    straight through this proxy to the real driver connection anyway (its
    ``getattr(conn, "_coord_seam_conn", None)`` probe forwards here and
    lands on the wrapped connection), so on the Postgres lane
    ``detect_dialect`` already resolves correctly off the real psycopg
    connection underneath.

    #3101: that "sees straight through" property is exactly why the retry
    delegation below must NOT go back through ``self._real.execute()``.
    Under ``COORD_TEST_BACKEND=postgres`` ``self._real`` is a
    ``coord.sql.TranslatingConnection`` (``tests/backends.py``'s
    ``_open_postgres``), and its own ``.execute()`` translates qmark
    (``?``) to pyformat (``%s``) again. Because ``detect_dialect`` already
    saw through to Postgres, ``coord.sql.execute()`` -- the seam the write
    under test calls -- had ALREADY translated the statement once before
    ever reaching this proxy. Delegating to ``self._real.execute()``
    therefore translated an already-``%s`` statement a second time,
    doubling every ``%`` into ``%%`` (``_qmark_to_pyformat``'s own
    percent-escaping rule, meant for a literal ``%`` already in the SQL,
    firing on a placeholder it had just created) and leaving psycopg with
    zero real placeholders against N bound parameters -- ``the query has 0
    placeholders but N parameters were passed``, the exact signature this
    class's tests were failing with. Going through ``self._real.cursor()``
    instead reaches the same raw driver cursor ``TranslatingConnection``
    itself would hand to a caller that didn't route through its
    ``.execute()`` -- untranslating, so the already-correctly-translated
    statement from the outer seam call reaches the driver exactly once, on
    both lanes.
    """

    __module__ = "sqlite3"

    def __init__(self, real_conn, fail_times: int) -> None:
        self._real = real_conn
        self._fail_times = fail_times
        self.calls = 0

    def execute(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self._fail_times:
            raise sqlite3.OperationalError("database is locked")
        return self._real.cursor().execute(*args, **kwargs)

    def cursor(self):
        return _FlakyCursorProxy(self)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _FlakyCursorProxy:
    """The cursor ``coord.sql.execute()``'s ``conn.cursor()`` call receives
    from :class:`_FlakyConnProxy` (#2726) — routes ``.execute()`` back
    through the proxy's own counting/raising logic instead of a real,
    unproxied cursor obtained straight from the underlying connection."""

    def __init__(self, proxy: "_FlakyConnProxy") -> None:
        self._proxy = proxy
        self._real_cursor = None

    def execute(self, *args, **kwargs):
        self._real_cursor = self._proxy.execute(*args, **kwargs)
        return self

    def __getattr__(self, name):
        return getattr(self._real_cursor, name)


def _dispatch_for_cost(coord_db, assignment_id: str = "aid-cost") -> None:
    proposal = Proposal(
        id=1, machine_name="laptop", repo_name="api", issue_number=7,
        issue_title="Fix thing", rationale="", briefing="Fix it",
    )
    record_dispatched(
        assignment_id=assignment_id, proposal=proposal, repo_github="acme/api",
    )


class TestUpdateAssignmentCostRetriesLockContention:
    """#2597: this write previously had no retry protection at all — a
    momentary lock collision (a concurrent writer holding the DB for a
    beat) raised straight out to `coord.notify._capture_cost`, which logs
    and swallows it, silently understating recorded spend for that
    assignment. Now rides out a transient collision the same way every
    other load-bearing write in this codebase does."""

    def test_retries_transient_contention_then_succeeds(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _update_assignment_cost_local

        _dispatch_for_cost(coord_db, "aid-cost-1")
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        _update_assignment_cost_local("aid-cost-1", 1.23)

        assert proxy.calls == 3
        row = coord_db.execute(
            "SELECT cost_usd FROM assignments WHERE assignment_id=?",
            ("aid-cost-1",),
        ).fetchone()
        assert row["cost_usd"] == 1.23

    def test_propagates_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch
    ) -> None:
        """Sustained (not momentary) contention still surfaces as an
        `OperationalError` to the caller — unchanged from before #2597,
        which only added the retry, not a new swallow. `_capture_cost`'s
        own try/except (coord/notify.py) is the existing best-effort net
        for this case."""
        from coord.state import _update_assignment_cost_local

        _dispatch_for_cost(coord_db, "aid-cost-2")
        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            _update_assignment_cost_local("aid-cost-2", 1.23)


class TestUpdateAssignmentTokensRetriesLockContention:
    """#2597: mirrors TestUpdateAssignmentCostRetriesLockContention — before
    this, EVERY OperationalError (a missing pre-migration column, or lock
    contention) was silently swallowed with no retry at all."""

    def test_retries_transient_contention_then_succeeds(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _update_assignment_tokens_local

        _dispatch_for_cost(coord_db, "aid-tok-1")
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        _update_assignment_tokens_local(
            "aid-tok-1", input_tokens=10, output_tokens=20,
            cache_creation_tokens=0, cache_read_tokens=0,
        )

        assert proxy.calls == 3
        row = coord_db.execute(
            "SELECT input_tokens, output_tokens FROM assignments "
            "WHERE assignment_id=?",
            ("aid-tok-1",),
        ).fetchone()
        assert row["input_tokens"] == 10
        assert row["output_tokens"] == 20

    def test_stays_silent_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch
    ) -> None:
        """Preserves this function's pre-#2597 best-effort contract (its
        docstring: "Silently swallows OperationalError") for the case that
        contract was written for — now also covering a lock that outlasts
        the retry budget, not just a genuinely missing column."""
        from coord.state import _update_assignment_tokens_local

        _dispatch_for_cost(coord_db, "aid-tok-2")
        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        # Must not raise.
        _update_assignment_tokens_local(
            "aid-tok-2", input_tokens=10, output_tokens=20,
            cache_creation_tokens=0, cache_read_tokens=0,
        )


class TestUpdateAssignmentTokensPersistsNumTurns:
    """#2786: `num_turns` rides the same write as the four token columns —
    parsed off the same final `result` event (`WorkerSummary.num_turns`,
    coord/worker_events.py) but previously never reached the DB at all."""

    def test_local_write_persists_num_turns(self, coord_db) -> None:
        from coord.state import _update_assignment_tokens_local

        _dispatch_for_cost(coord_db, "aid-turns-1")
        _update_assignment_tokens_local(
            "aid-turns-1", input_tokens=10_000, output_tokens=5_000,
            cache_creation_tokens=100_000, cache_read_tokens=11_300_000,
            num_turns=87,
        )
        row = coord_db.execute(
            "SELECT num_turns, cache_read_tokens FROM assignments WHERE assignment_id=?",
            ("aid-turns-1",),
        ).fetchone()
        assert row["num_turns"] == 87
        assert row["cache_read_tokens"] == 11_300_000

    def test_public_wrapper_persists_num_turns(self, coord_db) -> None:
        """`update_assignment_tokens` (the notify.py/reconcile.py-facing
        wrapper) threads `num_turns` through to the same local write when no
        board service is configured."""
        from coord.state import update_assignment_tokens

        _dispatch_for_cost(coord_db, "aid-turns-2")
        update_assignment_tokens(
            "aid-turns-2", input_tokens=1, output_tokens=1,
            cache_creation_tokens=1, cache_read_tokens=1, num_turns=42,
        )
        row = coord_db.execute(
            "SELECT num_turns FROM assignments WHERE assignment_id=?",
            ("aid-turns-2",),
        ).fetchone()
        assert row["num_turns"] == 42

    def test_a_row_predating_the_column_reads_zero_not_null(self, coord_db) -> None:
        """No backfill for historical rows (explicitly out of scope) — a
        never-written row must read as 0, the same convention the four
        token columns already use, not NULL."""
        _dispatch_for_cost(coord_db, "aid-turns-3")
        row = coord_db.execute(
            "SELECT num_turns FROM assignments WHERE assignment_id=?",
            ("aid-turns-3",),
        ).fetchone()
        assert row["num_turns"] == 0

    def test_all_zero_call_is_a_no_op(self, coord_db) -> None:
        """The existing guard (interactive/Max sessions produce no per-token
        data and must not overwrite 0 with 0) still applies when every
        argument, including `num_turns`, is 0 — no write is attempted at
        all, not even one that sets num_turns to the same 0 it already is."""
        from coord.state import _update_assignment_tokens_local

        _dispatch_for_cost(coord_db, "aid-turns-4")
        _update_assignment_tokens_local("aid-turns-4", num_turns=0)
        row = coord_db.execute(
            "SELECT num_turns FROM assignments WHERE assignment_id=?",
            ("aid-turns-4",),
        ).fetchone()
        assert row["num_turns"] == 0

    def test_num_turns_alone_is_enough_to_pass_the_guard(self, coord_db) -> None:
        """A non-zero `num_turns` with all four token counts at 0 still
        passes the "is there anything real to write" guard — the guard's
        job is to reject an all-zero, no-signal call, not to require tokens
        specifically."""
        from coord.state import _update_assignment_tokens_local

        _dispatch_for_cost(coord_db, "aid-turns-5")
        _update_assignment_tokens_local("aid-turns-5", num_turns=3)
        row = coord_db.execute(
            "SELECT num_turns FROM assignments WHERE assignment_id=?",
            ("aid-turns-5",),
        ).fetchone()
        assert row["num_turns"] == 3


# ── #2689: issue-tracker seam writes ride out transient lock contention,
# and never fail the call once the (irreversible) upstream GitHub write has
# already landed ─────────────────────────────────────────────────────────


class _BrokenConn:
    """A connection whose every ``execute()`` raises a non-contention
    `OperationalError` — simulates a real bug (schema drift, a typo in
    hand-written SQL) rather than transient lock contention, so it must
    surface immediately instead of being retried or swallowed.

    #2726: ``cursor()`` returns ``self`` so ``coord.sql.execute()``'s
    ``conn.cursor().execute()`` call still reaches this same raise;
    ``__module__`` is pinned to ``"sqlite3"`` so ``coord.sql.detect_dialect``
    recognizes this fake as SQLite instead of raising
    ``UnsupportedDialectError`` before the intended error ever fires.
    """

    __module__ = "sqlite3"

    def cursor(self):
        return self

    def execute(self, *args, **kwargs):
        raise sqlite3.OperationalError("no such column: bogus")


class TestCreateIssueLocalLockContention:
    """`_create_issue_local` does an irreversible GitHub write (the issue
    now exists) followed by a local cache-mirror write. Before #2689, any
    `OperationalError` on that second write — including transient lock
    contention from a concurrent writer elsewhere in the daemon — propagated
    out as a 503. The natural response (retry) filed a duplicate GitHub
    issue, because nothing told the caller the first call had actually
    succeeded."""

    @staticmethod
    def _mock_create_issue(monkeypatch, calls: list, number: int = 99) -> None:
        def _fake(repo, title, body, *, labels=None):
            calls.append((repo, title, body, labels))
            return {"number": number, "url": f"https://github.com/{repo}/issues/{number}"}

        monkeypatch.setattr("coord.github_ops.create_issue", _fake)

    def test_retries_transient_contention_then_returns_result(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _create_issue_local

        calls: list = []
        self._mock_create_issue(monkeypatch, calls)
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        result = _create_issue_local(
            "api", "new issue", "body", repo_github="acme/api"
        )

        assert result == {"number": 99, "url": "https://github.com/acme/api/issues/99"}
        assert len(calls) == 1, "GitHub create_issue must be called exactly once"
        assert proxy.calls == 3

    def test_returns_result_without_raising_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The duplicate-filing regression, asserted directly: even when the
        cache mirror never lands, the caller must see the created issue back
        — not a 503 that reads as "nothing happened" and invites a retry
        that creates a second issue on GitHub."""
        from coord.state import _create_issue_local

        calls: list = []
        self._mock_create_issue(monkeypatch, calls)
        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with caplog.at_level("ERROR", logger="coord.state"):
            result = _create_issue_local(
                "api", "new issue", "body", repo_github="acme/api"
            )

        assert result == {"number": 99, "url": "https://github.com/acme/api/issues/99"}
        assert len(calls) == 1, "GitHub create_issue must be called exactly once"
        assert any("2689" in rec.message for rec in caplog.records)

    def test_raises_on_non_contention_operational_error(
        self, coord_db, monkeypatch
    ) -> None:
        """A genuine bug in the hand-written cache-mirror SQL (schema drift,
        a typo) must still surface — only lock contention is absorbed."""
        from coord.state import _create_issue_local

        calls: list = []
        self._mock_create_issue(monkeypatch, calls)
        monkeypatch.setattr("coord.state.get_connection", lambda: _BrokenConn())

        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            _create_issue_local("api", "new issue", "body", repo_github="acme/api")
        assert len(calls) == 1, "the GitHub write already happened before the raise"


class TestEditIssueContentLocalLockContention:
    """Mirrors TestCreateIssueLocalLockContention for `_edit_issue_content_local`
    — the sibling the #2689 issue names as already sharing this exact shape."""

    @staticmethod
    def _mock_edit_issue(monkeypatch, calls: list) -> None:
        def _fake(repo, issue_number, *, title=None, body=None):
            calls.append((repo, issue_number, title, body))

        monkeypatch.setattr("coord.github_ops.edit_issue", _fake)

    def test_retries_transient_contention_then_returns_true(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _edit_issue_content_local

        calls: list = []
        self._mock_edit_issue(monkeypatch, calls)
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        result = _edit_issue_content_local(
            "api", 9, title="new title", repo_github="acme/api"
        )

        assert result is True
        assert calls == [("acme/api", 9, "new title", None)]
        assert proxy.calls == 3

    def test_returns_true_without_raising_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from coord.state import _edit_issue_content_local

        calls: list = []
        self._mock_edit_issue(monkeypatch, calls)
        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with caplog.at_level("ERROR", logger="coord.state"):
            result = _edit_issue_content_local(
                "api", 9, title="new title", repo_github="acme/api"
            )

        assert result is True
        assert len(calls) == 1, "the GitHub edit must not be retried"
        assert any("2689" in rec.message for rec in caplog.records)

    def test_raises_on_non_contention_operational_error(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _edit_issue_content_local

        calls: list = []
        self._mock_edit_issue(monkeypatch, calls)
        monkeypatch.setattr("coord.state.get_connection", lambda: _BrokenConn())

        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            _edit_issue_content_local(
                "api", 9, title="new title", repo_github="acme/api"
            )
        assert len(calls) == 1, "the GitHub write already happened before the raise"


class TestApplyIssueLabelsLocalLockContention:
    """Same shape as `_create_issue_local`: `github_ops.change_issue_labels`
    is the irreversible upstream write; the cache mirror (via
    `_update_issue_labels_local`) must not fail the call once it has
    landed."""

    def test_retries_transient_contention_then_returns_labels(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _apply_issue_labels_local

        monkeypatch.setattr(
            "coord.github_ops.change_issue_labels",
            lambda repo, num, *, add, remove: (["bug", "coord"], True),
        )
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        new_labels, changed = _apply_issue_labels_local(
            "api", 9, add={"coord"}, remove=set(), repo_github="acme/api"
        )

        assert (new_labels, changed) == (["bug", "coord"], True)
        assert proxy.calls == 3

    def test_returns_labels_without_raising_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from coord.state import _apply_issue_labels_local

        monkeypatch.setattr(
            "coord.github_ops.change_issue_labels",
            lambda repo, num, *, add, remove: (["bug", "coord"], True),
        )
        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with caplog.at_level("ERROR", logger="coord.state"):
            new_labels, changed = _apply_issue_labels_local(
                "api", 9, add={"coord"}, remove=set(), repo_github="acme/api"
            )

        assert (new_labels, changed) == (["bug", "coord"], True)
        # #2846: the guard moved into `_update_issue_labels_local` itself
        # (shared with the `/issue-labels` plural endpoint's direct caller),
        # so the log line it emits on exhaustion now cites #2846.
        assert any("2846" in rec.message for rec in caplog.records)


class TestUpdateIssueLabelsLocalDirectCallLockContention:
    """#2846: unlike `_apply_issue_labels_local` (`/issue-label`, already
    guarded by #2689), the `/issue-labels` plural endpoint calls
    `_update_issue_labels_local` DIRECTLY — its own frame had no guard at
    all before #2846. The GitHub label change it mirrors already happened
    (by the caller's own contract, see `update_issue_labels`'s docstring),
    so a lock outlasting the retry budget must not raise past this
    function either, exercised here with no `_apply_issue_labels_local` in
    the call stack at all."""

    def test_retries_transient_contention_then_returns_true(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _update_issue_labels_local

        coord_db.execute(
            "INSERT INTO issues (repo_name, number, title, body, state, labels, "
            "synced_at) VALUES ('api', 9, 't', 'b', 'open', '[]', 0)"
        )
        coord_db.commit()
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        updated = _update_issue_labels_local("api", 9, ["bug", "coord"])

        assert updated is True
        assert proxy.calls == 3

    def test_returns_false_without_raising_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from coord.state import _update_issue_labels_local

        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with caplog.at_level("ERROR", logger="coord.state"):
            updated = _update_issue_labels_local("api", 9, ["bug"])

        assert updated is False
        assert any("2846" in rec.message for rec in caplog.records)


class TestRecordIssueCommentCaptureLocalLockContention:
    """#2846: `_record_issue_comment_capture_local` is reached two ways —
    directly from the daemon's own `/issue-comment` route (via
    `_comment_on_issue_local` -> `github_ops.post_issue_comment`), and
    cross-module from ANY caller of `github_ops.post_issue_comment`
    (`_capture_comment_write`'s fail-open wrapper previously swallowed a
    lock immediately, with zero retry — this both retries first, matching
    every neighbouring mirror write, and covers the direct-HTTP-capture
    path via `/issue-comments`'s `capture` action, which had no fail-open
    net at all). The GitHub comment this mirrors has already posted by the
    time this runs."""

    def test_retries_transient_contention_then_writes_row(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _record_issue_comment_capture_local

        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        _record_issue_comment_capture_local(
            repo_name="api",
            issue_number=9,
            body="a comment",
            gh_comment_id=555,
            author="bot",
        )

        assert proxy.calls == 3
        row = coord_db.execute(
            "SELECT body FROM issue_comments WHERE gh_comment_id = 555"
        ).fetchone()
        assert row["body"] == "a comment"

    def test_swallows_without_raising_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from coord.state import _record_issue_comment_capture_local

        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with caplog.at_level("ERROR", logger="coord.state"):
            _record_issue_comment_capture_local(
                repo_name="api", issue_number=9, body="a comment", gh_comment_id=556,
            )

        assert any("2846" in rec.message for rec in caplog.records)
        row = coord_db.execute(
            "SELECT body FROM issue_comments WHERE gh_comment_id = 556"
        ).fetchone()
        assert row is None, "the row never landed -- exhaustion must not raise, not fake success"


class TestDriveQueueLocalWritesRetryLockContention:
    """#2846: the four `/drive-queue` local writers issued bare `sql.execute`
    calls with zero retry, unlike every neighbouring write in this module —
    a transient `database is locked` collision (a concurrent tick or a
    second operator action landing at the same moment) used to propagate
    straight out as a 503.

    Unlike the cache-mirror sites above, these writes are the primary
    record (there is no separate "it already happened on GitHub" fact to
    protect) and are idempotent by natural key (upsert-by-`(repo_name,
    issue_number)`, delete-by-key, update-by-key) — so extending the retry
    budget via `retry_on_locked` is pure upside, and a genuinely exhausted
    retry budget still surfaces a real error rather than fabricating
    success for a write that did not happen."""

    def test_enqueue_retries_transient_contention_then_succeeds(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _enqueue_drive_queue_local

        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        entry_id = _enqueue_drive_queue_local("api", 9)

        assert isinstance(entry_id, int)
        # enqueue issues more than one statement per attempt (a lookup then
        # an insert/update), so the exact count depends on how many of that
        # attempt's statements land before the injected failure -- what
        # matters is that it retried at all rather than raising on the
        # first collision.
        assert proxy.calls > 2

    def test_enqueue_propagates_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _enqueue_drive_queue_local

        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            _enqueue_drive_queue_local("api", 9)

    def test_dequeue_retries_transient_contention_then_succeeds(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _dequeue_drive_queue_local, _enqueue_drive_queue_local

        _enqueue_drive_queue_local("api", 9)
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        removed = _dequeue_drive_queue_local("api", 9)

        assert removed is True
        # dequeue issues more than one statement per attempt when a row is
        # actually removed (the delete, then a renumber pass) -- see the
        # enqueue test above for why this isn't an exact count.
        assert proxy.calls > 2

    def test_update_retries_transient_contention_then_succeeds(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _enqueue_drive_queue_local, _update_drive_queue_entry_local

        _enqueue_drive_queue_local("api", 9)
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        updated = _update_drive_queue_entry_local("api", 9, state="running")

        assert updated is True
        assert proxy.calls == 3

    def test_move_retries_transient_contention_then_succeeds(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _enqueue_drive_queue_local, _move_drive_queue_entry_local

        _enqueue_drive_queue_local("api", 9)
        _enqueue_drive_queue_local("api", 10)
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        moved = _move_drive_queue_entry_local("api", 10, 0)

        assert moved is True
        # move issues one statement per queue row being renumbered -- see
        # the enqueue test above for why this isn't an exact count.
        assert proxy.calls > 2

    def test_enqueue_with_position_survives_move_retry_exhaustion(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#2846 follow-up: `_enqueue_drive_queue_local(..., position=N)`
        commits the row write (its own `retry_on_locked`-guarded
        transaction) and only then calls `_move_drive_queue_entry_local` in
        a *separate* transaction. If that second call's own retry budget is
        exhausted by sustained contention, the enqueue must still report
        success -- the row already landed durably, so a 503 here would be
        the exact "already happened, told you it didn't" shape #2846 closed
        for the cache-mirror sites. The position not landing self-heals on
        the next explicit move/renumber."""
        from coord import state
        from coord.state import _enqueue_drive_queue_local, _get_drive_queue_entry_local

        def _always_locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(state, "_move_drive_queue_entry_local", _always_locked)

        with caplog.at_level("ERROR", logger="coord.state"):
            entry_id = _enqueue_drive_queue_local("api", 9, position=1)

        assert isinstance(entry_id, int)  # must not raise
        # The enqueue itself is durable even though the position move failed.
        assert _get_drive_queue_entry_local("api", 9) is not None
        assert any("2846" in rec.message for rec in caplog.records)

    def test_enqueue_with_position_propagates_non_lock_move_errors(
        self, coord_db, monkeypatch
    ) -> None:
        """A genuine (non-contention) error out of the move step is a real
        bug, not transient contention -- it must still surface, not be
        swallowed alongside the lock-contention case."""
        from coord import state
        from coord.state import _enqueue_drive_queue_local

        def _boom(*args, **kwargs):
            raise sqlite3.OperationalError("no such table: drive_queue")

        monkeypatch.setattr(state, "_move_drive_queue_entry_local", _boom)

        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            _enqueue_drive_queue_local("api", 9, position=1)


class TestEnqueueDriveQueueStampsLegsAtEnqueue:
    """#3463: `enqueue_drive_queue` must stamp the row's OWN baseline —
    the all-time WORK_LIKE leg count as of THIS `add` call — not leave it at
    `0` forever (which would make a re-added row read its predecessors'
    entire lifetime spend as its own, the exact quadraui#1081 misreport)."""

    @staticmethod
    def _seed_work_legs(coord_db, *, repo="api", issue=9, count=1, kind="work") -> None:
        for i in range(count):
            coord_db.execute(
                "INSERT INTO assignments (assignment_id, machine_name, repo_name, "
                "issue_number, issue_title, type) VALUES (?, 'm1', ?, ?, 't', ?)",
                (f"aid-{repo}-{issue}-{kind}-{i}", repo, issue, kind),
            )
        coord_db.commit()

    def test_fresh_row_with_no_history_stamps_zero(self, coord_db) -> None:
        from coord.state import _enqueue_drive_queue_local, _get_drive_queue_entry_local

        _enqueue_drive_queue_local("api", 9)
        assert _get_drive_queue_entry_local("api", 9)["legs_at_enqueue"] == 0

    def test_re_added_row_stamps_the_current_lifetime_count(self, coord_db) -> None:
        """The quadraui#1081 shape: 5 lifetime work legs already exist for
        this issue (from a predecessor row's history) before the row is
        (re-)declared — the new row's baseline must be 5, not 0."""
        from coord.state import _enqueue_drive_queue_local, _get_drive_queue_entry_local

        self._seed_work_legs(coord_db, count=5)
        _enqueue_drive_queue_local("api", 9)
        assert _get_drive_queue_entry_local("api", 9)["legs_at_enqueue"] == 5

    def test_updating_an_already_queued_row_re_stamps_the_baseline(
        self, coord_db
    ) -> None:
        """A second `enqueue_drive_queue` call against an already-queued row
        (the UPDATE branch, not INSERT) re-stamps `legs_at_enqueue` to
        whatever the lifetime count is NOW — an operator's explicit `add`
        always measures from "right now", never a stale baseline."""
        from coord.state import _enqueue_drive_queue_local, _get_drive_queue_entry_local

        _enqueue_drive_queue_local("api", 9)
        assert _get_drive_queue_entry_local("api", 9)["legs_at_enqueue"] == 0

        self._seed_work_legs(coord_db, count=3)
        _enqueue_drive_queue_local("api", 9, machine="m2")
        assert _get_drive_queue_entry_local("api", 9)["legs_at_enqueue"] == 3

    def test_only_work_like_types_count_toward_the_baseline(self, coord_db) -> None:
        """A `review`/`smoke` leg on the same issue must never inflate the
        baseline — same WORK_LIKE-only scoping `IssueFacts.work_leg_count`
        uses."""
        from coord.state import _enqueue_drive_queue_local, _get_drive_queue_entry_local

        self._seed_work_legs(coord_db, count=2, kind="work")
        self._seed_work_legs(coord_db, count=4, kind="review")
        self._seed_work_legs(coord_db, count=1, kind="smoke")
        _enqueue_drive_queue_local("api", 9)
        assert _get_drive_queue_entry_local("api", 9)["legs_at_enqueue"] == 2


class TestMilestoneLocalLockContention:
    """Same shape, for `_assign_issue_milestone_local` /
    `_unassign_issue_milestone_local`."""

    def test_assign_retries_transient_contention_without_raising(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _assign_issue_milestone_local

        monkeypatch.setattr("coord.github_ops.assign_issue_milestone", lambda *a, **k: None)
        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        _assign_issue_milestone_local(
            "api", 9, 3, milestone_title="v1", repo_github="acme/api"
        )  # must not raise

        assert proxy.calls == 3

    def test_assign_does_not_raise_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from coord.state import _assign_issue_milestone_local

        monkeypatch.setattr("coord.github_ops.assign_issue_milestone", lambda *a, **k: None)
        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with caplog.at_level("ERROR", logger="coord.state"):
            _assign_issue_milestone_local(
                "api", 9, 3, milestone_title="v1", repo_github="acme/api"
            )  # must not raise
        assert any("2689" in rec.message for rec in caplog.records)

    def test_unassign_does_not_raise_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from coord.state import _unassign_issue_milestone_local

        monkeypatch.setattr("coord.github_ops.unassign_issue_milestone", lambda *a, **k: None)
        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with caplog.at_level("ERROR", logger="coord.state"):
            _unassign_issue_milestone_local(
                "api", 9, repo_github="acme/api"
            )  # must not raise
        assert any("2689" in rec.message for rec in caplog.records)


class TestMarkReviewPostedLocalLockContention:
    """`_mark_review_posted_local` is pure local bookkeeping — no GitHub
    call inside it — but the review findings it records as "posted" were
    already posted to GitHub by its caller before this runs. This was the
    one confirmed *live* instance of the #2689 bug class (observed firing
    every few minutes on dellserver from `post_orphaned_review_findings`)."""

    def test_retries_transient_contention_without_raising(
        self, coord_db, monkeypatch
    ) -> None:
        from coord.state import _mark_review_posted_local

        proxy = _FlakyConnProxy(coord_db, fail_times=2)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        _mark_review_posted_local("aid-does-not-exist")  # must not raise
        # 2 failed UPDATE attempts + 1 successful UPDATE + the follow-up
        # SELECT this function does afterward (for the audit-log lookup).
        assert proxy.calls == 4

    def test_does_not_raise_once_retry_budget_is_exhausted(
        self, coord_db, monkeypatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from coord.state import _mark_review_posted_local

        proxy = _FlakyConnProxy(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: proxy)
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        with caplog.at_level("ERROR", logger="coord.state"):
            _mark_review_posted_local("aid-does-not-exist")  # must not raise
        assert any("2689" in rec.message for rec in caplog.records)


# ── #2726: the 10 `INSERT OR REPLACE` sites rewritten to `coord.sql.upsert()`
# (`ON CONFLICT ... DO UPDATE`) ──────────────────────────────────────────────
#
# Every affected table enforces its own PK (`notifications.assignment_id`,
# `plans.assignment_id`, `board_meta.key`), so a plain `INSERT` would already
# raise `IntegrityError` on a second write for the same key — that alone
# doesn't prove the seam rewrite preserved "second write replaces the first
# row in place" semantics (a bug here could just as easily raise
# `IntegrityError` on the second write, or a stray plain `INSERT` could crash
# instead of updating). These pin it directly: write twice with different
# payloads, assert exactly one row survives holding the *second* payload.


class TestUpsertSeamReplacesNotDuplicates:
    def test_mark_notified_second_call_replaces_not_duplicates(
        self, coord_db
    ) -> None:
        from coord.state import mark_notified

        mark_notified("aid-upsert", "plan")
        mark_notified("aid-upsert", "completion", branch="issue-1-fix")

        rows = coord_db.execute(
            "SELECT event, branch FROM notifications WHERE assignment_id=?",
            ("aid-upsert",),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["event"] == "completion"
        assert rows[0]["branch"] == "issue-1-fix"

    def test_save_plan_second_call_replaces_not_duplicates(self, coord_db) -> None:
        from coord.state import save_plan

        save_plan("aid-plan", {"steps": ["a"]})
        save_plan("aid-plan", {"steps": ["a", "b"]})

        rows = coord_db.execute(
            "SELECT plan_data FROM plans WHERE assignment_id=?", ("aid-plan",),
        ).fetchall()
        assert len(rows) == 1
        assert json.loads(rows[0]["plan_data"]) == {"steps": ["a", "b"]}

    def test_save_board_round_number_and_initialized_replace_not_duplicate(
        self, coord_db
    ) -> None:
        from coord.models import Board
        from coord.state import save_board

        save_board(Board(active=[], completed=[], round_number=1))
        save_board(Board(active=[], completed=[], round_number=2))

        rows = coord_db.execute(
            "SELECT key, value FROM board_meta WHERE key IN "
            "('round_number', 'board_initialized')"
        ).fetchall()
        by_key = {r["key"]: r["value"] for r in rows}
        assert by_key == {"round_number": "2", "board_initialized": "1"}

    def test_milestone_drain_register_is_idempotent_one_board_meta_row(
        self, coord_db
    ) -> None:
        from coord.state import list_milestone_drains, register_milestone_drain

        register_milestone_drain(repo_name="api", tracking_issue=1)
        register_milestone_drain(repo_name="api", tracking_issue=1)  # no-op re-register
        register_milestone_drain(repo_name="api", tracking_issue=2)

        rows = coord_db.execute(
            "SELECT value FROM board_meta WHERE key='milestone_drains'"
        ).fetchall()
        assert len(rows) == 1
        assert list_milestone_drains() == [
            {"repo_name": "api", "tracking_issue": 1},
            {"repo_name": "api", "tracking_issue": 2},
        ]

    def test_milestone_gate_save_and_delete_replace_one_board_meta_row(
        self, coord_db
    ) -> None:
        from coord.state import (
            delete_milestone_gate,
            list_milestone_gates,
            save_milestone_gate,
        )

        save_milestone_gate({"repo_name": "api", "tracking_issue": 1, "gate": "A"})
        save_milestone_gate({"repo_name": "api", "tracking_issue": 1, "gate": "B"})

        rows = coord_db.execute(
            "SELECT value FROM board_meta WHERE key='milestone_gates'"
        ).fetchall()
        assert len(rows) == 1
        assert list_milestone_gates() == [
            {"repo_name": "api", "tracking_issue": 1, "gate": "B"}
        ]

        delete_milestone_gate(repo_name="api", tracking_issue=1)
        rows = coord_db.execute(
            "SELECT value FROM board_meta WHERE key='milestone_gates'"
        ).fetchall()
        assert len(rows) == 1, "delete rewrites the same row rather than removing it"
        assert list_milestone_gates() == []

    def test_gate_a_approval_save_replaces_one_board_meta_row(self, coord_db) -> None:
        from coord.state import list_gate_a_approvals, save_gate_a_approval

        save_gate_a_approval(
            {"repo_name": "api", "milestone_number": 1, "verdict": "approve"}
        )
        save_gate_a_approval(
            {"repo_name": "api", "milestone_number": 1, "verdict": "reject"}
        )

        rows = coord_db.execute(
            "SELECT value FROM board_meta WHERE key='gate_a_approvals'"
        ).fetchall()
        assert len(rows) == 1
        assert [a["verdict"] for a in list_gate_a_approvals()] == ["reject"]

    def test_portal_link_save_replaces_one_board_meta_row(self, coord_db) -> None:
        from coord.state import list_portal_links, save_portal_link

        save_portal_link(
            {"repo_name": "api", "milestone_number": 1, "submission_id": "s1"}
        )
        save_portal_link(
            {"repo_name": "api", "milestone_number": 1, "submission_id": "s2"}
        )

        rows = coord_db.execute(
            "SELECT value FROM board_meta WHERE key='portal_links'"
        ).fetchall()
        assert len(rows) == 1
        assert [link["submission_id"] for link in list_portal_links()] == ["s2"]


# ── #2983: swallowed driver errors must leave the connection usable ─────────
#
# `coord.db.get_connection()` is a process-/thread-lived singleton, so these
# handlers do not just "swallow and carry on" for the rest of their own
# function -- on Postgres an un-rolled-back abort takes out every LATER
# statement in the process too, including ones in completely unrelated
# request handlers.


def _abort_conn_with_assignment_rows(
    monkeypatch: pytest.MonkeyPatch, *, drop: tuple[str, ...] = ()
) -> AbortOnErrorConn:
    """The `get_connection()` singleton, replaced by an abort-simulating stub
    over a real schema-migrated SQLite connection with one assignment row.

    `monkeypatch.setattr` rather than `db_mod.override_connection` so the
    autouse `coord_db` fixture's own connection is restored before its
    teardown runs.
    """
    real = schema_migrated_sqlite_connection(drop=drop)
    if "assignments" not in drop:
        sql.execute(
            real,
            "INSERT INTO assignments (assignment_id, repo_name, issue_number, "
            "issue_title, machine_name, status) VALUES (?, ?, ?, ?, ?, ?)",
            ("a-1", "demo", 42, "Demo issue", "laptop", "running"),
        )
        real.commit()
    conn = abort_simulating_connection(monkeypatch, real)
    monkeypatch.setattr(db_mod, "_conn", conn)
    return conn


class TestListIssueNumbersWithAssignmentsRollsBack:
    """`_list_issue_numbers_with_assignments_local` loops over
    ``("assignments", "assignments_archive")`` and `continue`s past a missing
    table **on the same connection**.  `assignments_archive` is created by
    `coord.housekeeping`, not `_ensure_schema`, so "it doesn't exist yet" is
    the ordinary case the comment names -- and on Postgres it aborted the
    transaction for everything that came afterwards."""

    def test_returns_live_issue_numbers_and_leaves_the_connection_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conn = _abort_conn_with_assignment_rows(monkeypatch)

        assert state._list_issue_numbers_with_assignments_local("demo") == {42}
        assert conn.rollbacks == 1  # the archive miss, recovered

        # The acceptance criterion: a further operation on the same
        # connection.  Pre-fix this raises "current transaction is aborted"
        # -- and it is the *shared singleton*, so every later caller in the
        # process saw it, not just this one.
        assert sql.execute(conn, "SELECT 1 AS ok").fetchone()["ok"] == 1

    def test_a_later_state_read_on_the_same_singleton_still_works(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The blast radius, spelled out: the very next `coord.state` call
        through `get_connection()` must not inherit the aborted transaction."""
        _abort_conn_with_assignment_rows(monkeypatch)

        state._list_issue_numbers_with_assignments_local("demo")

        assert state._list_issue_numbers_with_assignments_local("demo") == {42}


class TestBestEffortColumnSwallowsRollBack:
    """The three `update_assignment_*`-family handlers that swallow a
    "column may not exist on a pre-migration DB" error with a bare `pass` /
    `return` and no rollback."""

    def test_update_stop_reason_leaves_the_connection_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conn = _abort_conn_with_assignment_rows(monkeypatch, drop=("assignments",))

        state._update_assignment_stop_reason_local("a-1", "max_turns")

        assert conn.rollbacks == 1
        assert sql.execute(conn, "SELECT 1 AS ok").fetchone()["ok"] == 1

    def test_mark_interactive_leaves_the_connection_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conn = _abort_conn_with_assignment_rows(monkeypatch, drop=("assignments",))

        state._mark_assignment_interactive_local("a-1")

        assert conn.rollbacks == 1
        assert sql.execute(conn, "SELECT 1 AS ok").fetchone()["ok"] == 1

    def test_set_failure_reason_leaves_the_connection_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conn = _abort_conn_with_assignment_rows(monkeypatch, drop=("assignments",))

        state._set_assignment_failure_reason_local("a-1", "agent unreachable")

        assert conn.rollbacks == 1
        assert sql.execute(conn, "SELECT 1 AS ok").fetchone()["ok"] == 1


class TestListIssueNumbersWithAssignmentsOnRealPostgres:
    """The same regression against an actual Postgres server, when one is
    reachable -- `psycopg.errors.UndefinedTable` then
    `InFailedSqlTransaction`, the real shapes the stub above simulates."""

    def test_missing_archive_table_does_not_poison_the_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unavailable = backends.postgres_available()
        if unavailable:
            pytest.skip(f"no Postgres backend available: {unavailable}")

        session = backends.open_named_session(backends.BACKEND_POSTGRES)
        try:
            db_mod._ensure_schema(session.conn)
            sql.execute(
                session.conn,
                "INSERT INTO assignments (assignment_id, repo_name, issue_number, "
                "issue_title, machine_name, status) VALUES (?, ?, ?, ?, ?, ?)",
                ("a-1", "demo", 42, "Demo issue", "laptop", "running"),
            )
            session.conn.commit()
            monkeypatch.setattr(db_mod, "_conn", session.conn)

            assert state._list_issue_numbers_with_assignments_local("demo") == {42}
            assert sql.execute(session.conn, "SELECT 1 AS ok").fetchone()["ok"] == 1
        finally:
            monkeypatch.undo()
            session.close()


# ── #3113: atomic review-dispatch claim ─────────────────────────────────────


class TestReviewDispatchClaim:
    """`claim_review_dispatch` / `release_review_dispatch_claim`: the
    DB-level conditional insert that replaced `dispatch_review`'s old
    board-snapshot dedupe (`coord.claim.has_active_followup`), which raced —
    two coordinator passes each reading "no review in flight" from their own
    stale snapshot both dispatched a metered review for the same completed
    assignment (the vimcode#804 incident)."""

    def test_second_claim_for_the_same_assignment_loses(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        # Same DB, same key — simulates a second, concurrent dispatch_review
        # call racing the first: it must lose deterministically.
        assert state.claim_review_dispatch("w1") is False

    def test_claims_for_different_assignments_both_win(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        assert state.claim_review_dispatch("w2") is True

    def test_release_then_reclaim_succeeds(self, coord_db) -> None:
        """A legitimate later re-review of the same work assignment (the
        `coord review <id>` escape hatch) must not be permanently stranded
        once the first review concludes and releases its claim."""
        assert state.claim_review_dispatch("w1") is True
        state.release_review_dispatch_claim("w1")
        assert state.claim_review_dispatch("w1") is True

    def test_release_is_idempotent(self, coord_db) -> None:
        state.release_review_dispatch_claim("never-claimed")  # must not raise
        assert state.claim_review_dispatch("never-claimed") is True

    def test_empty_assignment_id_always_wins(self, coord_db) -> None:
        # Mirrors coord.claim.has_active_followup's own `of_assignment_id is
        # None` short-circuit — nothing to key a claim on, so never block.
        assert state.claim_review_dispatch("") is True
        assert state.claim_review_dispatch("") is True


class TestReviewClaimIsLeaked:
    """#4003: `review_claim_is_leaked` — the ONE predicate both
    `claim_review_dispatch`'s own self-heal and `coord.board_doctor`'s
    proactive gate-blocked/review_required action answer to."""

    @staticmethod
    def _backdate_claim(assignment_id: str, *, age_secs: float) -> None:
        conn = state.get_connection()
        sql.execute(
            conn,
            "UPDATE review_claims SET claimed_at=? WHERE of_assignment_id=?",
            (time.time() - age_secs, assignment_id),
        )
        conn.commit()

    def test_no_claim_at_all_is_not_leaked(self, coord_db) -> None:
        assert state.review_claim_is_leaked("never-claimed") is False

    def test_fresh_claim_is_not_leaked(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        assert state.review_claim_is_leaked("w1") is False

    def test_old_claim_with_no_review_row_is_leaked(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        self._backdate_claim(
            "w1", age_secs=state.REVIEW_CLAIM_LEAK_GRACE_SECS + 1.0
        )
        assert state.review_claim_is_leaked("w1") is True

    def test_old_claim_backed_by_a_live_review_is_not_leaked(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        _seed_review_row("r1", review_of_assignment_id="w1", status="running")
        self._backdate_claim(
            "w1", age_secs=state.REVIEW_CLAIM_LEAK_GRACE_SECS + 1.0
        )
        assert state.review_claim_is_leaked("w1") is False

    def test_old_lease_with_no_live_review_for_the_issue_is_leaked(
        self, coord_db,
    ) -> None:
        """A #4002 per-item lease's key (``item-lease:{repo}:{issue}``)
        never appears as any row's ``review_of_assignment_id`` -- the FK
        lookup the per-assignment branch uses can never find one, so this
        must resolve liveness against ``(repo_name, issue_number)`` instead
        of reading the structural absence as "leaked" regardless of age."""
        assert state.claim_review_item_lease("api", 7) is True
        self._backdate_claim(
            "item-lease:api:7", age_secs=state.REVIEW_CLAIM_LEAK_GRACE_SECS + 1.0
        )
        assert state.review_claim_is_leaked("item-lease:api:7") is True

    def test_old_lease_backed_by_a_live_review_for_the_issue_is_not_leaked(
        self, coord_db,
    ) -> None:
        """The exact shape `claim_review_item_dispatch_gate`'s docstring
        describes: the lease is held for the dispatched review leg's whole
        (often long) life -- a non-terminal `type="review"` row for the
        SAME (repo_name, issue_number) must keep it alive however old it
        gets, the same way a live review keeps a per-assignment claim
        alive."""
        assert state.claim_review_item_lease("api", 7) is True
        _seed_review_row("r1", review_of_assignment_id="w1", status="running")
        self._backdate_claim(
            "item-lease:api:7", age_secs=state.REVIEW_CLAIM_LEAK_GRACE_SECS + 1.0
        )
        assert state.review_claim_is_leaked("item-lease:api:7") is False


class TestLeakedReviewClaimSelfHeal:
    """#4003: `claim_review_dispatch` self-heals a `review_claims` row that
    outlived the dispatch that took it, instead of denying forever with the
    misleading "lost the atomic dispatch-claim race — #3113" reason.
    """

    @staticmethod
    def _backdate_claim(assignment_id: str, *, age_secs: float) -> None:
        conn = state.get_connection()
        sql.execute(
            conn,
            "UPDATE review_claims SET claimed_at=? WHERE of_assignment_id=?",
            (time.time() - age_secs, assignment_id),
        )
        conn.commit()

    def test_fresh_claim_with_no_review_row_still_denies(self, coord_db) -> None:
        """Inside the grace window, a claim with no review row yet is
        indistinguishable from an in-flight `claim_review_dispatch` call
        that has not yet reached `record_dispatched_assignment` — must
        still deny, not reclaim."""
        assert state.claim_review_dispatch("w1") is True
        self._backdate_claim("w1", age_secs=1.0)
        assert state.claim_review_dispatch("w1") is False

    def test_old_claim_with_no_review_row_is_reclaimed(self, coord_db) -> None:
        """Past the grace window, with no review row behind it, the claim
        has leaked — the next caller wins it instead of being denied
        forever."""
        assert state.claim_review_dispatch("w1") is True
        self._backdate_claim(
            "w1", age_secs=state.REVIEW_CLAIM_LEAK_GRACE_SECS + 1.0
        )
        assert state.claim_review_dispatch("w1") is True
        # The reclaim actually rewrote the row to this caller's own stamp —
        # a THIRD caller now loses to it immediately (fresh, no reclaim).
        assert state.claim_review_dispatch("w1") is False

    def test_old_claim_backed_by_a_live_review_still_denies(self, coord_db) -> None:
        """A claim can be old and still entirely legitimate — a review
        genuinely dispatched and still running. Must never be reclaimed out
        from under it."""
        assert state.claim_review_dispatch("w1") is True
        _seed_review_row("r1", review_of_assignment_id="w1", status="running")
        self._backdate_claim(
            "w1", age_secs=state.REVIEW_CLAIM_LEAK_GRACE_SECS + 1.0
        )
        assert state.claim_review_dispatch("w1") is False

    def test_old_claim_backed_by_a_terminal_review_is_reclaimed(self, coord_db) -> None:
        """A review that already reached a terminal status no longer makes
        this a live claim — `release_review_claim_if_row_is_review` is
        supposed to have released it already; if that release itself
        failed (the #3998 incident: `database is locked` on the deny
        path), this is the backstop that still recovers it."""
        assert state.claim_review_dispatch("w1") is True
        _seed_review_row("r1", review_of_assignment_id="w1", status="running")
        conn = state.get_connection()
        sql.execute(
            conn, "UPDATE assignments SET status=? WHERE assignment_id=?",
            ("done", "r1"),
        )
        conn.commit()
        self._backdate_claim(
            "w1", age_secs=state.REVIEW_CLAIM_LEAK_GRACE_SECS + 1.0
        )
        assert state.claim_review_dispatch("w1") is True

    def test_live_item_lease_is_never_reclaimed(self, coord_db) -> None:
        """#4002's per-item lease is held for the dispatched review leg's
        entire life, routinely far longer than
        `REVIEW_CLAIM_LEAK_GRACE_SECS` — a second dispatcher losing the
        lease race must keep denying rather than reclaiming it out from
        under the live review, which would silently re-open the duplicate-
        metered-review failure #4002 exists to prevent."""
        assert state.claim_review_item_lease("api", 7) is True
        _seed_review_row("r1", review_of_assignment_id="w1", status="running")
        self._backdate_claim(
            "item-lease:api:7", age_secs=state.REVIEW_CLAIM_LEAK_GRACE_SECS + 1.0
        )
        assert state.claim_review_item_lease("api", 7) is False


class TestReclaimLeakedReviewClaimOnRealPostgres:
    """`_reclaim_leaked_review_claim`'s confirmation against an actual
    Postgres server, when one is reachable. `review_claims.claimed_at` is
    declared ``REAL`` — SQLite's 8-byte double round-trips *stamp* exactly,
    which the in-memory ``coord_db`` fixture above can't tell apart from
    Postgres's 4-byte ``float4``, which can't."""

    def test_self_heal_reclaims_despite_float4_precision_loss(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        unavailable = backends.postgres_available()
        if unavailable:
            pytest.skip(f"no Postgres backend available: {unavailable}")

        session = backends.open_named_session(backends.BACKEND_POSTGRES)
        try:
            db_mod._ensure_schema(session.conn)
            monkeypatch.setattr(db_mod, "_conn", session.conn)

            assert state.claim_review_dispatch("w1") is True
            conn = state.get_connection()
            sql.execute(
                conn,
                "UPDATE review_claims SET claimed_at=? WHERE of_assignment_id=?",
                (time.time() - state.REVIEW_CLAIM_LEAK_GRACE_SECS - 1.0, "w1"),
            )
            conn.commit()

            # Before the dialect split, the UPDATE above committed
            # correctly but the read-back confirmation always compared
            # unequal on `float4`, so this returned `False` forever and
            # also reset `claimed_at` to a fresh stamp on every attempt —
            # the age clock never advancing far enough to retry.
            assert state.claim_review_dispatch("w1") is True
        finally:
            monkeypatch.undo()
            session.close()


class TestReleaseReviewDispatchClaimBestEffort:
    """#4003: `release_review_dispatch_claim` must never raise — every call
    site is itself a deny/failure path, and a release failure there must
    not crash the caller on top of whatever already went wrong. The #4003
    self-heal (`claim_review_dispatch` reclaiming a leaked row) is the
    backstop once the grace window passes."""

    def test_local_write_failure_is_swallowed_not_raised(
        self, coord_db, monkeypatch,
    ) -> None:
        assert state.claim_review_dispatch("w1") is True

        def _boom(_assignment_id: str) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(state, "_release_review_dispatch_claim_local", _boom)
        state.release_review_dispatch_claim("w1")  # must not raise

        # The claim is still held — the release genuinely failed — but the
        # caller completed instead of crashing.
        assert state.has_review_claim("w1") is True


class TestReviewDispatchClaimLockContention:
    """#3382: `_claim_review_dispatch_local` had neither `retry_on_locked`
    nor any undo. Unlike a plain failed statement (SQLite's SQLITE_BUSY,
    hit while acquiring the lock a write needs, applies nothing), a
    `conn.commit()` failure here happens AFTER the `INSERT OR IGNORE`
    already applied inside the still-open transaction — WAL-checkpoint
    contention can make COMMIT itself raise. With no undo, that
    just-applied insert sat pending on the shared, process-wide connection
    until a completely unrelated handler's next unrelated `commit()` swept
    it up — two `coord review` callers each saw their own `/review-claim`
    POST fail with 503, yet a `review_claims` row survived that neither of
    them ever actually won (the vimcode#1086 incident, wedged ~13.5h)."""

    class _CommitFlakyConn:
        """Wraps a real (in-memory) connection: `commit()` — not `execute()`
        — raises `database is locked` on the first *fail_times* calls,
        reproducing COMMIT itself hitting contention after the statement
        before it already applied. Every other `_FlakyConn` in this file
        fails at `execute()` instead, simulating a statement that never got
        to write anything — a different, already-handled shape.

        *during_first_failed_commit* is run once, just before the first
        `commit()` raises: SQLite's COMMIT blocks for up to `busy_timeout`
        (5s in production) before reporting SQLITE_BUSY, and this shared
        connection is one every other `_*_local` writer dispatched through
        `run_in_threadpool` also writes through — so another thread's own
        statement genuinely can land *inside* this write's critical section,
        not just before it. This hook makes that interleaving deterministic
        rather than raced: the ordering is the property under test, and a
        raced version would only sometimes exercise it.

        `cursor()` returns a thin tracking proxy (not the real cursor
        directly) so tests can assert on the exact statements #3382's
        row-scoped `coord.db.undo_pending_write` issues, the same way
        `commit_calls`/`rollback_calls` already let them assert on
        `commit()`/`rollback()`."""

        __module__ = "sqlite3"

        class _TrackingCursor:
            def __init__(self, outer, real_cursor) -> None:
                self._outer = outer
                self._real_cursor = real_cursor

            def execute(self, sql_text, params=()):  # noqa: ANN001
                self._outer.executed_sql.append(sql_text)
                return self._real_cursor.execute(sql_text, params)

            def __getattr__(self, name):  # noqa: ANN001,ANN204
                return getattr(self._real_cursor, name)

        def __init__(
            self, real_conn, fail_times: int, during_first_failed_commit=None,  # noqa: ANN001
        ) -> None:
            self._real = real_conn
            self._fail_times = fail_times
            self._during_first_failed_commit = during_first_failed_commit
            self.commit_calls = 0
            self.rollback_calls = 0
            self.executed_sql: list[str] = []

        def cursor(self):
            return self._TrackingCursor(self, self._real.cursor())

        def commit(self):
            self.commit_calls += 1
            if self.commit_calls <= self._fail_times:
                if self.commit_calls == 1 and self._during_first_failed_commit is not None:
                    self._during_first_failed_commit()
                raise sqlite3.OperationalError("database is locked")
            self._real.commit()

        def rollback(self):
            self.rollback_calls += 1
            self._real.rollback()

    def test_retries_through_a_commit_failure_then_reports_the_real_winner(
        self, coord_db, monkeypatch,
    ) -> None:
        """The insert genuinely applied on attempt 1. Without an undo
        before the retry, attempt 2's own `INSERT OR IGNORE` sees it as a
        conflict and reports `rowcount == 0` — a caller that actually won
        the claim being told it lost. Pre-fix, this raises immediately
        instead (no retry at all)."""
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        flaky = self._CommitFlakyConn(coord_db, fail_times=1)
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        assert state.claim_review_dispatch("w1") is True
        assert flaky.commit_calls == 2  # one failed commit, one that landed
        # #3382 review: the recovery is a row-scoped compensating statement,
        # not a whole-connection `conn.rollback()` (round 1) and not a
        # `ROLLBACK TO SAVEPOINT` (round 2) — neither can express "mine
        # only" on a connection several threads write through. So
        # `rollback_calls` stays 0, no savepoint statement is issued at all,
        # and the executed SQL shows exactly one compensating DELETE naming
        # this write's own row, for the single failed attempt.
        assert flaky.rollback_calls == 0
        assert not [s for s in flaky.executed_sql if "SAVEPOINT" in s]
        undos = [s for s in flaky.executed_sql if s.startswith("DELETE FROM review_claims")]
        assert len(undos) == 1
        assert "claimed_at=?" in undos[0]  # scoped to THIS attempt's own stamp

    def test_does_not_discard_a_genuinely_concurrent_writers_pending_row(
        self, coord_db, monkeypatch,
    ) -> None:
        """#3382 review round 1: `coord.db.get_connection()`'s connection is
        shared with every OTHER `_*_local` writer this process dispatches
        through `run_in_threadpool` on a real OS worker thread — not just
        this one. Simulates that: a second writer's own statement lands on
        the SAME shared connection BEFORE this claim write ever starts,
        standing in for another thread's own in-flight, not-yet-committed
        INSERT at the moment this write's own `conn.commit()` fails. An
        unconditional `conn.rollback()` would have discarded that writer's
        row along with this write's own abandoned insert — a caller who
        already got `sql.insert_ignore`'s success back would then see their
        OWN later `conn.commit()` either no-op or raise `cannot commit - no
        transaction is active` (this issue's own second logged symptom)."""
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        # A concurrent, unrelated writer's own statement — pending,
        # uncommitted — on the SAME shared connection, applied BEFORE the
        # claim write below ever touches it.
        sql.execute(
            coord_db,
            "INSERT OR IGNORE INTO review_claims (of_assignment_id, claimed_at) "
            "VALUES (?, ?)",
            ("concurrent-writer-row", 2.0),
        )

        flaky = self._CommitFlakyConn(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state.claim_review_dispatch("w1")

        # The concurrent writer's own row is untouched by our failed
        # attempts and retries — its own later commit (standing in for the
        # next Starlette handler thread reusing this process-wide
        # singleton) durably persists it exactly as if this claim write had
        # never touched the connection.
        coord_db.commit()

        rows = {
            r["of_assignment_id"]
            for r in sql.execute(
                coord_db, "SELECT of_assignment_id FROM review_claims"
            ).fetchall()
        }
        assert rows == {"concurrent-writer-row"}

    def test_does_not_discard_a_concurrent_writers_row_landing_mid_write(
        self, coord_db, monkeypatch,
    ) -> None:
        """#3382 review round 2, blocking finding. The round-1 test above
        seeds the other writer's statement BEFORE this write's critical
        section, which a savepoint-scoped undo survives. This one lands it
        INSIDE that section — while this write's own `commit()` is blocked
        on `busy_timeout`, which is exactly when another `run_in_threadpool`
        thread gets to run — and that is the case `ROLLBACK TO SAVEPOINT`
        cannot handle: it reverts the database to its state just after the
        savepoint, taking every statement issued since with it, whether the
        savepoint name is a shared literal or made unique per call.

        Fails against the savepoint-scoped shape this replaces (the
        concurrent writer's row is silently discarded, and its own caller
        still gets `{"ok": true}` back)."""
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        def another_threads_write() -> None:
            sql.execute(
                coord_db,
                "INSERT OR IGNORE INTO review_claims (of_assignment_id, claimed_at) "
                "VALUES (?, ?)",
                ("concurrent-writer-row", 2.0),
            )

        flaky = self._CommitFlakyConn(
            coord_db, fail_times=999, during_first_failed_commit=another_threads_write
        )
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state.claim_review_dispatch("w1")

        coord_db.commit()

        rows = {
            r["of_assignment_id"]
            for r in sql.execute(
                coord_db, "SELECT of_assignment_id FROM review_claims"
            ).fetchall()
        }
        assert rows == {"concurrent-writer-row"}

    def test_a_failed_release_undoes_only_its_own_row(
        self, coord_db, monkeypatch,
    ) -> None:
        """#3382 review round 2, the finding's own worked example, on the
        path it names as "not hypothetical": two worker machines completing
        two different review assignments at nearly the same moment each get
        their own `run_in_threadpool` thread and both reach
        `_release_review_dispatch_claim_local` for DIFFERENT
        `of_assignment_id`s.

        Thread A (this call) releases `w-a` and its commit fails; thread B's
        release of `w-b` lands mid-flight and its own commit follows. B's
        delete must stand — B never failed and never asked for anything to
        be undone — while A's must be undone, because A's caller was told
        (correctly) that its release did not land.

        Exercises `_release_review_dispatch_claim_local` directly rather
        than the public, #4003-best-effort `release_review_dispatch_claim`
        wrapper — this test is about the LOCAL write's own row-scoped undo,
        which still raises; the wrapper's own "never raises" contract has
        its own coverage in `TestReleaseReviewDispatchClaimBestEffort`."""
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        assert state.claim_review_dispatch("w-a") is True
        assert state.claim_review_dispatch("w-b") is True

        def thread_b_releases_its_own_claim() -> None:
            sql.execute(
                coord_db, "DELETE FROM review_claims WHERE of_assignment_id=?", ("w-b",)
            )

        flaky = self._CommitFlakyConn(
            coord_db, fail_times=999,
            during_first_failed_commit=thread_b_releases_its_own_claim,
        )
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state._release_review_dispatch_claim_local("w-a")

        coord_db.commit()  # thread B's own commit

        rows = {
            r["of_assignment_id"]
            for r in sql.execute(
                coord_db, "SELECT of_assignment_id FROM review_claims"
            ).fetchall()
        }
        # A's release failed honestly: its claim is still held (and still
        # releasable later), and B's release is real.
        assert rows == {"w-a"}

    def test_exhausted_retries_leave_no_phantom_row_for_a_later_commit(
        self, coord_db, monkeypatch,
    ) -> None:
        """The exact incident, as an acceptance test: a lock that never
        clears must still raise (an honest 503) — and must not leave the
        abandoned insert pending for some later, wholly unrelated write to
        durably persist when IT commits. Fails against unfixed `main`,
        where `_claim_review_dispatch_local` has no `except` at all around
        its `conn.commit()`."""
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        flaky = self._CommitFlakyConn(coord_db, fail_times=999)
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state.claim_review_dispatch("w1")

        # A later, wholly unrelated write on the SAME real connection —
        # standing in for the next Starlette handler thread to reuse this
        # process-wide singleton — must not durably commit the abandoned
        # insert above along with its own change.
        sql.execute(
            coord_db,
            "INSERT OR IGNORE INTO review_claims (of_assignment_id, claimed_at) "
            "VALUES (?, ?)",
            ("unrelated", 1.0),
        )
        coord_db.commit()

        row = sql.execute(
            coord_db,
            "SELECT COUNT(*) AS n FROM review_claims WHERE of_assignment_id=?",
            ("w1",),
        ).fetchone()
        assert row["n"] == 0


# ── #3206: a reaper-killed review's claim must not leak ─────────────────────


def _seed_review_row(
    assignment_id: str, *, review_of_assignment_id: str, status: str = "running",
) -> None:
    """Insert a real ``type="review"`` row FK'd to *review_of_assignment_id*,
    mirroring how `dispatch_review` actually creates one."""
    from coord.models import Assignment

    state.record_dispatched_assignment(
        assignment=Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=7,
            issue_title="[review] Some work",
            assignment_id=assignment_id,
            type="review",
            status=status,
            review_of_assignment_id=review_of_assignment_id,
        ),
        repo_github="acme/api",
    )


class TestReleaseReviewClaimIfRowIsReview:
    """`release_review_claim_if_row_is_review` (#3206): the ONE "is this a
    review row, and if so release the claim it took" check every seam
    capable of writing a review assignment's terminal status must share —
    see the function's own docstring for the split-brain #3206 closes."""

    def test_releases_claim_for_a_review_row(self, coord_db) -> None:
        _seed_review_row("rv1", review_of_assignment_id="w1")
        assert state.claim_review_dispatch("w1") is True

        state.release_review_claim_if_row_is_review("rv1")

        assert state.claim_review_dispatch("w1") is True  # released, reclaimable

    def test_noop_for_a_non_review_row(self, coord_db) -> None:
        """A `type="work"` (or any non-review) row must never release a
        claim — only its OWN review row's terminal write may."""
        from coord.models import Assignment

        state.record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="work", assignment_id="w1", type="work", status="done",
            ),
            repo_github="acme/api",
        )
        assert state.claim_review_dispatch("w1") is True

        state.release_review_claim_if_row_is_review("w1")

        # Still held — "w1" itself is the work row, not a review of it.
        assert state.claim_review_dispatch("w1") is False

    def test_noop_for_unknown_or_empty_id(self, coord_db) -> None:
        state.release_review_claim_if_row_is_review("")  # must not raise
        state.release_review_claim_if_row_is_review("does-not-exist")  # must not raise


class TestHasReviewClaim:
    """`has_review_claim` (#3206): the read side used by `coord diagnose
    --stage review` to cross-check a terminal review row against the claim
    table it can no longer trust the review row's own status to reflect."""

    def test_true_while_claimed(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        assert state.has_review_claim("w1") is True

    def test_false_after_release(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        state.release_review_dispatch_claim("w1")
        assert state.has_review_claim("w1") is False

    def test_false_when_never_claimed(self, coord_db) -> None:
        assert state.has_review_claim("never-claimed") is False

    def test_false_for_empty_id(self, coord_db) -> None:
        assert state.has_review_claim("") is False


class TestReviewClaimAgeSecs:
    """`review_claim_age_secs` (#3383): sibling read to `has_review_claim`
    used by `coord diagnose --stage review` to gate a claim release on age
    — a claim taken microseconds ago by an in-flight `claim_review_dispatch`
    call that hasn't inserted its review row yet must not be released as if
    it were a leak (the same false-positive window #3206 documents for the
    terminal-row case)."""

    def test_small_positive_age_while_freshly_claimed(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        age = state.review_claim_age_secs("w1")
        assert age is not None
        assert 0.0 <= age < 5.0

    def test_none_when_never_claimed(self, coord_db) -> None:
        assert state.review_claim_age_secs("never-claimed") is None

    def test_none_after_release(self, coord_db) -> None:
        assert state.claim_review_dispatch("w1") is True
        state.release_review_dispatch_claim("w1")
        assert state.review_claim_age_secs("w1") is None

    def test_none_for_empty_id(self, coord_db) -> None:
        assert state.review_claim_age_secs("") is None

    def test_clamps_a_future_claimed_at_to_zero_not_negative(self, coord_db) -> None:
        """Deterministic regression for the clamp: a claim stamped slightly
        ahead of ``time.time()`` (clock skew, or jitter from a different
        host — `_new_review_claim_stamp` explicitly covers two processes on
        different hosts) must report age 0.0, never negative. Unlike
        `test_small_positive_age_while_freshly_claimed`, this does not rely
        on timing — a 5-second-ahead stamp forces the negative-delta branch
        on every run, so a revert of the clamp fails this deterministically."""
        from coord.db import get_connection

        assert state.claim_review_dispatch("w1") is True
        conn = get_connection()
        conn.execute(
            "UPDATE review_claims SET claimed_at=? WHERE of_assignment_id=?",
            (time.time() + 5.0, "w1"),
        )
        conn.commit()
        assert state.review_claim_age_secs("w1") == 0.0

    def test_reflects_a_backdated_claim(self, coord_db) -> None:
        from coord.db import get_connection

        assert state.claim_review_dispatch("w1") is True
        conn = get_connection()
        conn.execute(
            "UPDATE review_claims SET claimed_at=? WHERE of_assignment_id=?",
            (time.time() - 3600.0, "w1"),
        )
        conn.commit()
        age = state.review_claim_age_secs("w1")
        assert age is not None
        assert age >= 3599.0


class TestMarkNotifiedReleasesLeakedReviewClaim:
    """#3206 root-cause regression: a review assignment reaped by
    `AgentServer._reap`'s SIGKILL max-wait ceiling writes its terminal
    `status="failed"` into the board via `coord notify`'s own agent-poll
    path (`coord.notify.post_transition` → `mark_notified` →
    `_mark_notified_local`) whenever no daemon reconcile tick observed the
    completion first. Before the fix, `_mark_notified_local` wrote the
    terminal status and stopped — unlike
    `coord.issue_store._update_local_state`, it never checked
    `review_claims` at all, so the claim was held FOREVER and every later
    `dispatch_review` for the same work assignment denied with the
    misleading #3113 'lost the atomic dispatch-claim race' reason even
    though nothing was racing (coord-tui#49, stuck ~11h)."""

    def test_event_failure_releases_the_claim(self, coord_db) -> None:
        from coord.comments import EVENT_FAILURE

        _seed_review_row("rv1", review_of_assignment_id="w1", status="running")
        assert state.claim_review_dispatch("w1") is True

        # Mirrors `coord.notify.post_transition`'s generic EVENT_FAILURE arm
        # (the one a `type="review"` reap-kill actually hits — there is no
        # review-specific EVENT_FAILURE branch in that elif chain).
        state.mark_notified(
            "rv1", EVENT_FAILURE, branch=None, failure_reason=None, exit_code=137,
        )

        assert state.claim_review_dispatch("w1") is True  # released, reclaimable

    def test_event_completion_releases_the_claim(self, coord_db) -> None:
        """Sibling case: a review that finishes cleanly (`EVENT_COMPLETION`)
        must release the claim through this same seam too — not just the
        failure path."""
        from coord.comments import EVENT_COMPLETION

        _seed_review_row("rv1", review_of_assignment_id="w1", status="running")
        assert state.claim_review_dispatch("w1") is True

        state.mark_notified("rv1", EVENT_COMPLETION, branch="issue-7-foo")

        assert state.claim_review_dispatch("w1") is True

    def test_override_event_composite_key_is_a_harmless_noop(self, coord_db) -> None:
        """`EVENT_STUCK`/`EVENT_NEEDS_ATTENTION`/etc. pass a composite
        `f"{aid}:stuck"`-style key that never matches a real assignment row
        — the claim-release lookup must tolerate that silently, exactly like
        the existing status UPDATE already does (see `_mark_notified_local`'s
        own #1036 comment)."""
        from coord.comments import EVENT_STUCK

        _seed_review_row("rv1", review_of_assignment_id="w1", status="running")
        assert state.claim_review_dispatch("w1") is True

        state.mark_notified("rv1:stuck", EVENT_STUCK)

        # Untouched — "rv1:stuck" matched no row, so nothing was released.
        assert state.claim_review_dispatch("w1") is False


# ── #2468: atomic review-POSTING claim ───────────────────────────────────────


class TestReviewPostClaim:
    """`claim_review_post` / `release_review_post_claim`: closes the #2468
    incident — the identical "Review Complete" comment posted twice, 4
    seconds apart, on #2288's round-4 review. `coord.notify.
    _try_parse_and_post_review` (the live completion path) and
    `coord.notify.post_orphaned_review_findings` (the orphan sweep) both
    query "done review, `review_posted_at IS NULL`" and only set
    `review_posted_at` AFTER posting — this is the DB-level conditional
    insert, mirroring #3113's `claim_review_dispatch`, that makes exactly one
    of two racing callers win the right to post."""

    def test_second_claim_for_the_same_assignment_loses(self, coord_db) -> None:
        assert state.claim_review_post("rv1") is True
        # Same DB, same key — simulates the live completion path and the
        # orphan sweep racing each other for the SAME review assignment: the
        # second caller must lose deterministically, never also post.
        assert state.claim_review_post("rv1") is False

    def test_claims_for_different_assignments_both_win(self, coord_db) -> None:
        assert state.claim_review_post("rv1") is True
        assert state.claim_review_post("rv2") is True

    def test_release_then_reclaim_succeeds(self, coord_db) -> None:
        """A failed post (both `gh pr review` and the issue-comment fallback
        raised) must not permanently strand the row unposted — releasing the
        claim lets a later retry win it again."""
        assert state.claim_review_post("rv1") is True
        state.release_review_post_claim("rv1")
        assert state.claim_review_post("rv1") is True

    def test_release_is_idempotent(self, coord_db) -> None:
        state.release_review_post_claim("never-claimed")  # must not raise
        assert state.claim_review_post("never-claimed") is True

    def test_empty_assignment_id_always_wins(self, coord_db) -> None:
        # Mirrors claim_review_dispatch's own empty-id short-circuit —
        # nothing to key a claim on, so never block.
        assert state.claim_review_post("") is True
        assert state.claim_review_post("") is True

    def test_successful_post_never_releases_the_claim(self, coord_db) -> None:
        """Deliberately asymmetric with the dispatch-claim's release-on-
        terminal-status behaviour: a successful post leaves the claim in
        place forever. That's harmless (`review_posted_at` being set already
        excludes the row from both callers' candidate queries), and NOT
        releasing it means a slow concurrent second caller that only checks
        the claim table — never GitHub itself — can't somehow still post a
        duplicate after the winner's `mark_review_posted` call lands."""
        assert state.claim_review_post("rv1") is True
        state.mark_review_posted("rv1")
        # No explicit release call for the success path — the claim is
        # still held, so a second attempt still loses.
        assert state.claim_review_post("rv1") is False


class TestReviewPostClaimRacesLiveAndOrphanPaths:
    """Issue #2468's own scope note: "Add a test that races the two paths."
    Simulates `_try_parse_and_post_review` (the live completion path) and
    `post_orphaned_review_findings` (the orphan sweep) both reaching the
    claim for the SAME assignment — exactly the #2288 round-4 incident."""

    def test_only_one_of_two_racing_posters_wins(self, coord_db) -> None:
        aid = "rv-2288-round4"

        live_path_won = state.claim_review_post(aid)
        orphan_sweep_won = state.claim_review_post(aid)

        # Exactly one of the two callers gets to post; the other must skip
        # rather than writing the byte-identical GitHub comment a second
        # time.
        assert live_path_won is True
        assert orphan_sweep_won is False
        assert (live_path_won, orphan_sweep_won).count(True) == 1

    def test_loser_retries_successfully_after_winner_fails_to_post(
        self, coord_db
    ) -> None:
        """If the winner's actual GitHub post then fails (e.g. a transient
        `gh` error) and releases its claim, a subsequent attempt — standing
        in for the next drain pass — must be able to win and post instead of
        the findings being silently lost forever."""
        aid = "rv-2288-round4"

        assert state.claim_review_post(aid) is True
        assert state.claim_review_post(aid) is False

        # Winner's post failed; it releases per `claim_review_post`'s own
        # contract (release ONLY on a failed post attempt).
        state.release_review_post_claim(aid)

        # A later pass can now win and post.
        assert state.claim_review_post(aid) is True


class TestNeedsDecompositionSplitClaim:
    """`claim_needs_decomposition_split` / `record_needs_decomposition_split_epic`
    / `release_needs_decomposition_split_claim`: closes #4077 (quadraui#2905) —
    the same `needs_decomposition` event comment posted twice, 7 seconds
    apart, by two overlapping coordinator passes, each of which read the
    original issue as still open and both filed a full split. Mirrors
    `claim_review_post`'s conditional-insert shape, but also carries the
    recorded epic number so a losing call can learn which epic already
    exists instead of just "someone else has this"."""

    def test_second_claim_for_the_same_assignment_loses(self, coord_db) -> None:
        claimed, epic = state.claim_needs_decomposition_split("ndc1")
        assert claimed is True
        assert epic is None
        # Same DB, same key — simulates the two overlapping deliveries of
        # one assignment's transition: the second caller must lose
        # deterministically, never also file a split.
        claimed, epic = state.claim_needs_decomposition_split("ndc1")
        assert claimed is False

    def test_loser_sees_no_epic_while_winner_still_in_flight(self, coord_db) -> None:
        """The production race: the second delivery's claim attempt arrives
        before the first attempt has filed anything at all — the exact gap
        a read-before-write check on GitHub cannot close. The loser must
        still lose, and see no epic number yet rather than blocking on the
        winner."""
        assert state.claim_needs_decomposition_split("ndc1") == (True, None)
        assert state.claim_needs_decomposition_split("ndc1") == (False, None)

    def test_loser_sees_winners_recorded_epic(self, coord_db) -> None:
        assert state.claim_needs_decomposition_split("ndc1") == (True, None)
        state.record_needs_decomposition_split_epic("ndc1", 999)
        assert state.claim_needs_decomposition_split("ndc1") == (False, 999)

    def test_claims_for_different_assignments_both_win(self, coord_db) -> None:
        assert state.claim_needs_decomposition_split("ndc1") == (True, None)
        assert state.claim_needs_decomposition_split("ndc2") == (True, None)

    def test_release_then_reclaim_succeeds(self, coord_db) -> None:
        """A claimed attempt that filed nothing (no split block, an
        unverifiable proposal, or the filer itself raising) must not
        permanently strand the assignment — releasing the claim lets a
        later legitimate retry win it again."""
        assert state.claim_needs_decomposition_split("ndc1") == (True, None)
        state.release_needs_decomposition_split_claim("ndc1")
        assert state.claim_needs_decomposition_split("ndc1") == (True, None)

    def test_release_is_idempotent(self, coord_db) -> None:
        state.release_needs_decomposition_split_claim("never-claimed")  # no raise
        assert state.claim_needs_decomposition_split("never-claimed") == (True, None)

    def test_empty_assignment_id_always_wins(self, coord_db) -> None:
        assert state.claim_needs_decomposition_split("") == (True, None)
        assert state.claim_needs_decomposition_split("") == (True, None)

    def test_successful_filing_never_releases_the_claim(self, coord_db) -> None:
        """Once an epic is recorded there is nothing left to retry — a
        slow concurrent second caller that only checks the claim table
        still loses, and now also learns the epic number."""
        assert state.claim_needs_decomposition_split("ndc1") == (True, None)
        state.record_needs_decomposition_split_epic("ndc1", 500)
        assert state.claim_needs_decomposition_split("ndc1") == (False, 500)

    def test_claim_routes_to_daemon_when_service_set(
        self, coord_db, monkeypatch
    ) -> None:
        """A thin client with `board_service` configured must POST the
        claim to the daemon rather than writing its own empty local DB —
        the whole point of routing through the canonical board for
        cross-process/cross-host atomicity."""
        from coord import client as cc

        captured: dict = {}
        monkeypatch.setattr(
            cc, "resolve_board_service",
            lambda *a, **k: cc.ServiceConfig("http://d:7435"),
        )
        monkeypatch.setattr(
            cc, "post_record",
            lambda svc, path, payload, **kw: captured.update(
                path=path, payload=payload
            ) or {"ok": True, "claimed": True, "epic_number": None},
        )

        claimed, epic = state.claim_needs_decomposition_split("ndc-remote")

        assert claimed is True
        assert epic is None
        assert captured["path"] == "/needs-decomposition-split-claim"
        assert captured["payload"]["assignment_id"] == "ndc-remote"
        # Local DB must NOT have been written (empty local DB, thin-client).
        row = coord_db.execute(
            "SELECT 1 FROM needs_decomposition_split_claims WHERE assignment_id=?",
            ("ndc-remote",),
        ).fetchone()
        assert row is None

    def test_record_and_release_route_to_daemon_when_service_set(
        self, coord_db, monkeypatch
    ) -> None:
        from coord import client as cc

        captured: list[dict] = []
        monkeypatch.setattr(
            cc, "resolve_board_service",
            lambda *a, **k: cc.ServiceConfig("http://d:7435"),
        )
        monkeypatch.setattr(
            cc, "post_record",
            lambda svc, path, payload, **kw: captured.append(
                {"path": path, "payload": payload}
            ) or {"ok": True},
        )

        state.record_needs_decomposition_split_epic("ndc-remote", 777)
        state.release_needs_decomposition_split_claim("ndc-remote")

        assert captured[0]["path"] == "/needs-decomposition-split-epic"
        assert captured[0]["payload"] == {
            "assignment_id": "ndc-remote", "epic_number": 777,
        }
        assert captured[1]["path"] == "/needs-decomposition-split-claim-release"
        assert captured[1]["payload"] == {"assignment_id": "ndc-remote"}
        # Neither write touched the local DB.
        row = coord_db.execute(
            "SELECT 1 FROM needs_decomposition_split_claims WHERE assignment_id=?",
            ("ndc-remote",),
        ).fetchone()
        assert row is None


# ── #3333: atomic smoke fan-out dispatch claim ───────────────────────────────


class TestSmokeDispatchClaim:
    """`claim_smoke_dispatch` / `release_smoke_dispatch_claim`: the
    per-capability-partition peer of #3113's `claim_review_dispatch`. Closes
    the quadraui#952 race — two ticks 8 seconds apart both read "no leg
    dispatched yet" via `coord.smoke._find_leg_for_partition` and both
    dispatched the same `[smoke:macos]` partition to a `max_workers=1`
    host."""

    def test_second_claim_for_the_same_partition_loses(self, coord_db) -> None:
        assert state.claim_smoke_dispatch("w1", "macos") is True
        # Same DB, same key — simulates a second, concurrent
        # _dispatch_smoke_fanout call racing the first: it must lose
        # deterministically.
        assert state.claim_smoke_dispatch("w1", "macos") is False

    def test_different_partitions_of_the_same_row_both_win(self, coord_db) -> None:
        """A fan-out legitimately dispatches several legs for ONE parent —
        one per capability partition — so the claim must be keyed on the
        PAIR, never on the work assignment id alone."""
        assert state.claim_smoke_dispatch("w1", "macos") is True
        assert state.claim_smoke_dispatch("w1", "gtk+windows") is True

    def test_claims_for_different_work_rows_both_win(self, coord_db) -> None:
        assert state.claim_smoke_dispatch("w1", "macos") is True
        assert state.claim_smoke_dispatch("w2", "macos") is True

    def test_release_then_reclaim_succeeds(self, coord_db) -> None:
        """A legitimate later retry of the same partition (an environmental
        death, or an operator `coord stop`) must not be permanently
        stranded once the leg that held the claim reaches a terminal
        status and releases it."""
        assert state.claim_smoke_dispatch("w1", "macos") is True
        state.release_smoke_dispatch_claim("w1", "macos")
        assert state.claim_smoke_dispatch("w1", "macos") is True

    def test_release_is_idempotent(self, coord_db) -> None:
        state.release_smoke_dispatch_claim("never-claimed", "macos")  # must not raise
        assert state.claim_smoke_dispatch("never-claimed", "macos") is True

    def test_empty_ids_always_win(self, coord_db) -> None:
        # Mirrors claim_review_dispatch's own falsy short-circuit — nothing
        # to key a claim on, so never block.
        assert state.claim_smoke_dispatch("", "macos") is True
        assert state.claim_smoke_dispatch("w1", "") is True


class TestSmokeDispatchClaimLockContention:
    """#3382: `_claim_smoke_dispatch_local` mirrors `_claim_review_dispatch_local`
    exactly — including the same missing `retry_on_locked`/undo before
    this fix. See `TestReviewDispatchClaimLockContention` for the full
    incident this shape reproduces; this pins the same fix for its sibling
    claim table."""

    def test_exhausted_retries_leave_no_phantom_row_for_a_later_commit(
        self, coord_db, monkeypatch,
    ) -> None:
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        flaky = TestReviewDispatchClaimLockContention._CommitFlakyConn(
            coord_db, fail_times=999
        )
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state.claim_smoke_dispatch("w1", "macos")

        sql.execute(
            coord_db,
            "INSERT OR IGNORE INTO smoke_claims "
            "(work_assignment_id, capability_partition, claimed_at) VALUES (?, ?, ?)",
            ("unrelated", "macos", 1.0),
        )
        coord_db.commit()

        row = sql.execute(
            coord_db,
            "SELECT COUNT(*) AS n FROM smoke_claims "
            "WHERE work_assignment_id=? AND capability_partition=?",
            ("w1", "macos"),
        ).fetchone()
        assert row["n"] == 0

    def test_does_not_discard_a_genuinely_concurrent_writers_pending_row(
        self, coord_db, monkeypatch,
    ) -> None:
        """Smoke-claim sibling of `TestReviewDispatchClaimLockContention.
        test_does_not_discard_a_genuinely_concurrent_writers_pending_row` —
        see that test's docstring for the #3382 review finding this pins."""
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        sql.execute(
            coord_db,
            "INSERT OR IGNORE INTO smoke_claims "
            "(work_assignment_id, capability_partition, claimed_at) VALUES (?, ?, ?)",
            ("concurrent-writer-row", "gtk", 2.0),
        )

        flaky = TestReviewDispatchClaimLockContention._CommitFlakyConn(
            coord_db, fail_times=999
        )
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state.claim_smoke_dispatch("w1", "macos")

        coord_db.commit()

        rows = {
            (r["work_assignment_id"], r["capability_partition"])
            for r in sql.execute(
                coord_db, "SELECT work_assignment_id, capability_partition FROM smoke_claims"
            ).fetchall()
        }
        assert rows == {("concurrent-writer-row", "gtk")}

    def test_does_not_discard_a_concurrent_writers_row_landing_mid_write(
        self, coord_db, monkeypatch,
    ) -> None:
        """Smoke-claim sibling of `TestReviewDispatchClaimLockContention.
        test_does_not_discard_a_concurrent_writers_row_landing_mid_write` —
        the #3382 round-2 finding: another thread's statement landing INSIDE
        this write's critical section (while its `commit()` is blocked on
        `busy_timeout`) is the case no transaction- or savepoint-scoped undo
        can survive."""
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)

        def another_threads_write() -> None:
            sql.execute(
                coord_db,
                "INSERT OR IGNORE INTO smoke_claims "
                "(work_assignment_id, capability_partition, claimed_at) VALUES (?, ?, ?)",
                ("concurrent-writer-row", "gtk", 2.0),
            )

        flaky = TestReviewDispatchClaimLockContention._CommitFlakyConn(
            coord_db, fail_times=999, during_first_failed_commit=another_threads_write
        )
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state.claim_smoke_dispatch("w1", "macos")

        coord_db.commit()

        rows = {
            (r["work_assignment_id"], r["capability_partition"])
            for r in sql.execute(
                coord_db, "SELECT work_assignment_id, capability_partition FROM smoke_claims"
            ).fetchall()
        }
        assert rows == {("concurrent-writer-row", "gtk")}

    def test_a_failed_release_undoes_only_its_own_row(
        self, coord_db, monkeypatch,
    ) -> None:
        """Smoke sibling of `TestReviewDispatchClaimLockContention.
        test_a_failed_release_undoes_only_its_own_row`: two fan-out legs for
        the same parent finishing at once (#3182 dispatches one leg per
        capability partition, so this is the normal shape, not a rare one)
        each reach `_release_smoke_dispatch_claim_local` on their own
        `run_in_threadpool` thread. The one whose commit fails must put back
        only ITS partition's row."""
        monkeypatch.setattr("coord.db.time.sleep", lambda s: None)
        assert state.claim_smoke_dispatch("w1", "macos") is True
        assert state.claim_smoke_dispatch("w1", "gtk") is True

        def other_leg_releases_its_own_partition() -> None:
            sql.execute(
                coord_db,
                "DELETE FROM smoke_claims WHERE work_assignment_id=? "
                "AND capability_partition=?",
                ("w1", "gtk"),
            )

        flaky = TestReviewDispatchClaimLockContention._CommitFlakyConn(
            coord_db, fail_times=999,
            during_first_failed_commit=other_leg_releases_its_own_partition,
        )
        monkeypatch.setattr("coord.state.get_connection", lambda: flaky)

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            state.release_smoke_dispatch_claim("w1", "macos")

        coord_db.commit()

        rows = {
            (r["work_assignment_id"], r["capability_partition"])
            for r in sql.execute(
                coord_db, "SELECT work_assignment_id, capability_partition FROM smoke_claims"
            ).fetchall()
        }
        assert rows == {("w1", "macos")}


# ── #3333: a smoke fan-out leg's terminal write must release its claim ──────


def _seed_smoke_leg_row(
    assignment_id: str,
    *,
    review_of_assignment_id: str,
    capabilities: tuple[str, ...] = ("macos",),
    status: str = "running",
) -> None:
    """Insert a real `type="smoke"` fan-out-leg row FK'd to
    *review_of_assignment_id*, mirroring how `_dispatch_smoke_fanout`
    actually creates one — including the `[smoke:<caps>]` issue_title tag
    `smoke_leg_capabilities` parses back off."""
    from coord.models import Assignment
    from coord.smoke import smoke_leg_issue_title

    state.record_dispatched_assignment(
        assignment=Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=7,
            issue_title=smoke_leg_issue_title("Some work", capabilities),
            assignment_id=assignment_id,
            type="smoke",
            status=status,
            review_of_assignment_id=review_of_assignment_id,
        ),
        repo_github="acme/api",
    )


class TestReleaseSmokeClaimIfRowIsSmokeLeg:
    """`release_smoke_claim_if_row_is_smoke_leg` (#3333): the ONE "is this a
    fan-out leg row, and if so release the partition claim it took" check —
    mirrors `release_review_claim_if_row_is_review` (#3206) exactly, for the
    Test stage."""

    def test_releases_claim_for_a_smoke_leg_row(self, coord_db) -> None:
        _seed_smoke_leg_row("leg1", review_of_assignment_id="w1", capabilities=("macos",))
        assert state.claim_smoke_dispatch("w1", "macos") is True

        state.release_smoke_claim_if_row_is_smoke_leg("leg1")

        assert state.claim_smoke_dispatch("w1", "macos") is True  # released, reclaimable

    def test_releases_the_fixed_tag_for_an_untagged_single_leg_smoke_row(
        self, coord_db,
    ) -> None:
        """#3920: an ordinary single-partition smoke row carries no
        `[smoke:...]` tag on its issue_title — it is claimed (if at all)
        under the fixed `SINGLE_LEG_SMOKE_PARTITION_TAG`, not a derived
        capability set, so releasing it must release THAT tag — and must
        never mistakenly touch an unrelated, genuinely-tagged partition's
        claim on the same work row."""
        from coord.models import Assignment
        from coord.smoke import SINGLE_LEG_SMOKE_PARTITION_TAG

        state.record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="[smoke] Some work", assignment_id="leg1",
                type="smoke", status="running", review_of_assignment_id="w1",
            ),
            repo_github="acme/api",
        )
        assert state.claim_smoke_dispatch("w1", SINGLE_LEG_SMOKE_PARTITION_TAG) is True
        assert state.claim_smoke_dispatch("w1", "macos") is True

        state.release_smoke_claim_if_row_is_smoke_leg("leg1")

        # The single-leg tag released — reclaimable.
        assert state.claim_smoke_dispatch("w1", SINGLE_LEG_SMOKE_PARTITION_TAG) is True
        # An unrelated, genuinely-tagged partition on the SAME work row is
        # untouched — still held.
        assert state.claim_smoke_dispatch("w1", "macos") is False

    def test_noop_for_a_non_smoke_row(self, coord_db) -> None:
        from coord.models import Assignment

        state.record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop", repo_name="api", issue_number=7,
                issue_title="work", assignment_id="w1", type="work", status="done",
            ),
            repo_github="acme/api",
        )
        assert state.claim_smoke_dispatch("w1", "macos") is True

        state.release_smoke_claim_if_row_is_smoke_leg("w1")

        # Still held — "w1" itself is the work row, not one of its legs.
        assert state.claim_smoke_dispatch("w1", "macos") is False

    def test_noop_for_unknown_or_empty_id(self, coord_db) -> None:
        state.release_smoke_claim_if_row_is_smoke_leg("")  # must not raise
        state.release_smoke_claim_if_row_is_smoke_leg("does-not-exist")  # must not raise


class TestMarkNotifiedReleasesLeakedSmokeClaim:
    """#3333 regression: a fan-out leg reaped (or `coord stop`-cancelled)
    writes its terminal `status="failed"` into the board via `coord
    notify`'s own agent-poll path (`_mark_notified_local`) whenever no
    daemon reconcile tick observed the completion first. Mirrors
    `TestMarkNotifiedReleasesLeakedReviewClaim` (#3206) for the Test
    stage."""

    def test_event_failure_releases_the_claim(self, coord_db) -> None:
        from coord.comments import EVENT_FAILURE

        _seed_smoke_leg_row("leg1", review_of_assignment_id="w1", status="running")
        assert state.claim_smoke_dispatch("w1", "macos") is True

        state.mark_notified(
            "leg1", EVENT_FAILURE, branch=None, failure_reason=None, exit_code=137,
        )

        assert state.claim_smoke_dispatch("w1", "macos") is True  # released, reclaimable

    def test_event_completion_releases_the_claim(self, coord_db) -> None:
        """Sibling case: a leg that finishes cleanly (`EVENT_COMPLETION`)
        must release the claim through this same seam too — not just the
        failure path."""
        from coord.comments import EVENT_COMPLETION

        _seed_smoke_leg_row("leg1", review_of_assignment_id="w1", status="running")
        assert state.claim_smoke_dispatch("w1", "macos") is True

        state.mark_notified("leg1", EVENT_COMPLETION, branch="issue-7-foo")

        assert state.claim_smoke_dispatch("w1", "macos") is True


class TestLoadAssignmentExitCode:
    """#3705: `load_assignment_exit_code` is how a caller holding only an
    `Assignment` (whose projection has no `exit_code`) reaches the dying
    worker's recorded process exit status — the evidence
    `propagate_smoke_terminal_failure` uses to tell a genuine work failure
    from a silent #1605 death."""

    def test_reads_back_a_recorded_non_zero_exit(self, coord_db) -> None:
        from coord.comments import EVENT_FAILURE

        _seed_smoke_leg_row("leg1", review_of_assignment_id="w1", status="running")
        state.mark_notified(
            "leg1", EVENT_FAILURE, branch=None, failure_reason=None, exit_code=1,
        )

        assert state.load_assignment_exit_code("leg1") == 1

    def test_absent_exit_status_reads_as_none(self, coord_db) -> None:
        """A row whose agent recorded no exit status at all — the #1605 shape
        — must read as `None`, never be invented as a zero."""
        _seed_smoke_leg_row("leg2", review_of_assignment_id="w1", status="running")

        assert state.load_assignment_exit_code("leg2") is None

    def test_unknown_or_empty_id_reads_as_none(self, coord_db) -> None:
        assert state.load_assignment_exit_code("does-not-exist") is None
        assert state.load_assignment_exit_code("") is None


class TestResetWorkTestStateReleasesSmokeClaims:
    """#3333: `coord diagnose --stage test --reset`'s whole point is forcing
    a fresh Test-stage dispatch — that must not be silently defeated by a
    `smoke_claims` row a phantom fan-out leg's own terminal-status write
    never got a chance to release (the leg died without a clean reap)."""

    def _seed_work_row_with_manifest(
        self, assignment_id: str = "w1", *, issue_number: int = 7,
    ) -> None:
        from coord.models import Assignment
        from coord.smoke import _encode_fanout_manifest

        state.record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop", repo_name="api", issue_number=issue_number,
                issue_title="Some work", assignment_id=assignment_id,
                type="work", status="done",
            ),
            repo_github="acme/api",
        )
        manifest = _encode_fanout_manifest(
            [
                ("leg-macos", ("macos",), "make smoke"),
                ("leg-gtk", ("gtk", "windows"), "make smoke"),
            ]
        )
        state.record_test_verdict(
            assignment_id=assignment_id,
            test_state="running",
            test_reason=f"{manifest}\nTest stage running across 2 legs.",
        )

    def test_reset_releases_every_claimed_partition_in_the_manifest(self, coord_db) -> None:
        self._seed_work_row_with_manifest()
        assert state.claim_smoke_dispatch("w1", "macos") is True
        assert state.claim_smoke_dispatch("w1", "gtk+windows") is True

        state.reset_work_test_state("api", 7, assignment_id="w1")

        # Both partitions reclaimable — a fresh dispatch is never blocked by
        # a claim the reset itself just orphaned.
        assert state.claim_smoke_dispatch("w1", "macos") is True
        assert state.claim_smoke_dispatch("w1", "gtk+windows") is True

    def test_reset_still_clears_the_verdict_when_nothing_is_claimed(self, coord_db) -> None:
        """The common case — every leg already released its own claim on
        completion — must be unaffected: the reset still clears
        test_state/test_reason exactly as before."""
        self._seed_work_row_with_manifest()

        updated = state.reset_work_test_state("api", 7, assignment_id="w1")

        assert updated == 1
        assert state.load_assignment_test_state("w1") is None

    def test_reset_without_assignment_id_still_works(self, coord_db) -> None:
        """The issue_number-only (`assignment_id=None`) path must not raise
        even though it can't target one specific row's manifest as
        precisely."""
        self._seed_work_row_with_manifest()
        assert state.claim_smoke_dispatch("w1", "macos") is True

        updated = state.reset_work_test_state("api", 7)

        assert updated == 1
        assert state.claim_smoke_dispatch("w1", "macos") is True

    def test_reset_also_releases_the_single_leg_claim(self, coord_db) -> None:
        """#3920: a single-leg row carries no `[[smoke-fanout:...]]` manifest
        for the loop above to parse at all, so the identical "phantom leg
        died without self-reporting" stranding needs its own unconditional
        release of the fixed `SINGLE_LEG_SMOKE_PARTITION_TAG`."""
        from coord.models import Assignment
        from coord.smoke import SINGLE_LEG_SMOKE_PARTITION_TAG

        state.record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop", repo_name="api", issue_number=9,
                issue_title="Some other work", assignment_id="w2",
                type="work", status="done",
            ),
            repo_github="acme/api",
        )
        state.record_test_verdict(
            assignment_id="w2", test_state="running",
            test_reason="dispatched: Test stage running (#1426)",
        )
        assert state.claim_smoke_dispatch("w2", SINGLE_LEG_SMOKE_PARTITION_TAG) is True

        updated = state.reset_work_test_state("api", 9, assignment_id="w2")

        assert updated == 1
        assert state.claim_smoke_dispatch(
            "w2", SINGLE_LEG_SMOKE_PARTITION_TAG,
        ) is True


# ── #3333 review: merge_smoke_fanout_manifest's atomic read-merge-write ─────


class TestMergeSmokeFanoutManifest:
    """`merge_smoke_fanout_manifest` (#3333 review): two `_dispatch_smoke_
    fanout` calls racing on DIFFERENT capability partitions of the SAME
    parent each reach the final manifest stamp with only their own PARTIAL
    `leg_manifest`. A plain `record_test_verdict` overwrite there (the
    pre-review code) let whichever call wrote last silently erase the
    other's real, live leg from the parent's `[[smoke-fanout:...]]`
    manifest forever. This is the read-merge-write primitive that closes
    that gap — tested directly here, independent of `_dispatch_smoke_fanout`
    itself (see tests/test_smoke.py for the end-to-end regression)."""

    def _seed_work_row(self, assignment_id: str = "w1", *, issue_number: int = 7) -> None:
        from coord.models import Assignment

        state.record_dispatched_assignment(
            assignment=Assignment(
                machine_name="laptop", repo_name="api", issue_number=issue_number,
                issue_title="Some work", assignment_id=assignment_id,
                type="work", status="done",
            ),
            repo_github="acme/api",
        )

    def test_first_merge_writes_running_with_the_new_entry(self, coord_db) -> None:
        self._seed_work_row()

        test_state, test_reason = state.merge_smoke_fanout_manifest(
            assignment_id="w1",
            new_entries=[("leg-macos", ("macos",), "make smoke")],
            total_partitions=2,
        )

        assert test_state == "running"
        assert "leg-macos" in (test_reason or "")
        assert state.load_assignment_test_state("w1") == "running"
        assert "leg-macos" in (state.load_assignment_test_reason("w1") or "")

    def test_second_merge_for_a_different_partition_keeps_the_first_leg(
        self, coord_db,
    ) -> None:
        """The exact quadraui#952-shaped gap: tick A's merge (macos) must
        survive tick B's later merge (gtk+windows) for the SAME parent —
        the second call's own `new_entries` never names macos at all, so a
        plain overwrite would drop it."""
        self._seed_work_row()
        state.merge_smoke_fanout_manifest(
            assignment_id="w1",
            new_entries=[("leg-macos", ("macos",), "make smoke")],
            total_partitions=2,
        )

        test_state, test_reason = state.merge_smoke_fanout_manifest(
            assignment_id="w1",
            new_entries=[("leg-gtk-win", ("gtk", "windows"), "make smoke")],
            total_partitions=2,
        )

        assert test_state == "running"
        assert "leg-macos" in (test_reason or "")
        assert "leg-gtk-win" in (test_reason or "")
        from coord.smoke import _parse_fanout_manifest

        legs = _parse_fanout_manifest(state.load_assignment_test_reason("w1"))
        assert legs is not None
        assert {leg_id for leg_id, _, _ in legs} == {"leg-macos", "leg-gtk-win"}

    def test_merge_order_does_not_matter(self, coord_db) -> None:
        """Whichever call runs LAST must still fold in every partition any
        earlier call already committed — not just the specific two-call
        ordering exercised above."""
        self._seed_work_row()
        state.merge_smoke_fanout_manifest(
            assignment_id="w1",
            new_entries=[("leg-gtk-win", ("gtk", "windows"), "make smoke")],
            total_partitions=2,
        )
        state.merge_smoke_fanout_manifest(
            assignment_id="w1",
            new_entries=[("leg-macos", ("macos",), "make smoke")],
            total_partitions=2,
        )

        from coord.smoke import _parse_fanout_manifest

        legs = _parse_fanout_manifest(state.load_assignment_test_reason("w1"))
        assert legs is not None
        assert {leg_id for leg_id, _, _ in legs} == {"leg-macos", "leg-gtk-win"}

    def test_never_clobbers_an_already_terminal_verdict(self, coord_db) -> None:
        """#1819: a terminal verdict already on the row (a human's `coord
        test` override, or `finalize_smoke_fanout` beating this call to it)
        must be returned UNCHANGED, never relaxed back to 'running'."""
        self._seed_work_row()
        state.record_test_verdict(
            assignment_id="w1", test_state="passed", test_reason="all green",
        )

        test_state, test_reason = state.merge_smoke_fanout_manifest(
            assignment_id="w1",
            new_entries=[("leg-macos", ("macos",), "make smoke")],
            total_partitions=2,
        )

        assert test_state == "passed"
        assert test_reason == "all green"
        assert state.load_assignment_test_state("w1") == "passed"
        assert state.load_assignment_test_reason("w1") == "all green"

    def test_still_returns_a_computed_value_when_the_row_does_not_exist(
        self, coord_db,
    ) -> None:
        """A caller (or a unit test) that hands in an `assignment_id` with
        no real DB row yet must still get back a value to mirror onto its
        own in-memory `Assignment` — mirrors every other verdict writer in
        this module tolerating a no-op UPDATE against an absent row."""
        test_state, test_reason = state.merge_smoke_fanout_manifest(
            assignment_id="does-not-exist",
            new_entries=[("leg-macos", ("macos",), "make smoke")],
            total_partitions=2,
        )

        assert test_state == "running"
        assert "leg-macos" in (test_reason or "")

    def test_empty_new_entries_is_a_noop(self, coord_db) -> None:
        self._seed_work_row()

        test_state, test_reason = state.merge_smoke_fanout_manifest(
            assignment_id="w1", new_entries=[], total_partitions=2,
        )

        assert (test_state, test_reason) == (None, None)
        assert state.load_assignment_test_state("w1") is None


# ── #3113: render_issue_context_entries exempts review findings from the
#    block-level char cap ───────────────────────────────────────────────────


class TestRenderIssueContextReviewFindingsExemption:
    def test_two_full_size_review_sections_both_survive_uncut(self) -> None:
        """#2466 widened `source="review"` context entries to carry a
        reviewer's full `## Blocking findings` section verbatim, but left
        `ISSUE_CONTEXT_MAX_CHARS` (2500) unaware of that — two racing
        reviews' blocking sections (~1.8KB + ~1.9KB in the vimcode#804
        incident) together exceeded the cap and the raw `block[:max_chars]`
        slice cut the second one off mid-word. Both must now survive whole."""
        first_finding = (
            "## Blocking findings\n\n"
            + "- missing RED statement in the acceptance test scaffold. " * 40
        )
        second_finding = (
            "## Blocking findings\n\n"
            + "- split_insert_undo_group() on every insert-mode arrow key "
            "makes finish_undo_group do an O(buffer) full-text clone per "
            "keystroke. " * 40
        )
        assert len(first_finding) > 1500
        assert len(second_finding) > 1500
        assert len(first_finding) + len(second_finding) > state.ISSUE_CONTEXT_MAX_CHARS

        entries = [
            {
                "id": 1, "pinned": False, "source": "review",
                "body": first_finding, "created_at": 1.0,
            },
            {
                "id": 2, "pinned": False, "source": "review",
                "body": second_finding, "created_at": 2.0,
            },
        ]
        out = state.render_issue_context_entries(entries)
        assert first_finding in out
        assert second_finding in out
        # Neither survived by accident from raising the cap globally — the
        # rendered block genuinely exceeds the nominal cap.
        assert len(out) > state.ISSUE_CONTEXT_MAX_CHARS
        assert "(truncated" not in out

    def test_non_review_entries_are_trimmed_to_protect_review_entries(self) -> None:
        """A huge `source="review"` entry must not silently balloon the
        briefing forever — ordinary (non-review) notes still yield first."""
        big_review = "## Blocking findings\n\n" + ("x" * (state.ISSUE_CONTEXT_MAX_CHARS + 500))
        entries = [
            {"id": 1, "pinned": False, "source": "review", "body": big_review, "created_at": 2.0},
            {"id": 2, "pinned": False, "source": "work", "body": "an ordinary note", "created_at": 1.0},
        ]
        out = state.render_issue_context_entries(entries)
        assert big_review in out
        assert "an ordinary note" not in out
        assert "trimmed" in out

    def test_review_entries_beyond_the_uncapped_limit_can_be_trimmed(self) -> None:
        """A heavily-iterated issue with MORE than
        `ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES` review entries must not be
        allowed to balloon every future briefing with unbounded uncapped
        review text — only the newest N stay protected; older ones fall back
        into the normal char-capped/droppable pool."""
        assert state.ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES == 4
        num_reviews = state.ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES + 2
        chunk = state.ISSUE_CONTEXT_MAX_CHARS  # each entry alone exceeds nothing,
        # but together they blow well past the cap.
        entries = [
            {
                "id": i,
                "pinned": False,
                "source": "review",
                "body": f"## Blocking findings\n\nfinding-{i} " + ("y" * (chunk // 3)),
                "created_at": float(i),
            }
            for i in range(1, num_reviews + 1)
        ]
        out = state.render_issue_context_entries(entries)
        # The newest N (highest created_at / id) survive whole and uncapped.
        newest_ids = range(num_reviews - state.ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES + 1, num_reviews + 1)
        for i in newest_ids:
            assert f"finding-{i} " in out
        # At least one of the oldest entries beyond the uncapped budget is
        # dropped/trimmed rather than rendered in full forever.
        oldest_ids = range(1, num_reviews - state.ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES + 1)
        assert any(f"finding-{i} " not in out for i in oldest_ids)
        assert "trimmed" in out

    def test_no_review_entries_behaves_exactly_as_before(self) -> None:
        """Regression guard: with no `source="review"` entries, ordering and
        truncation behavior is unchanged from pre-#3113."""
        entries = [
            {"id": 1, "pinned": True, "source": "operator", "body": "PIN dep #99", "created_at": 1.0},
            {"id": 2, "pinned": False, "source": "test", "body": "old note", "created_at": 2.0},
            {"id": 3, "pinned": False, "source": "work", "body": "new note", "created_at": 3.0},
        ]
        out = state.render_issue_context_entries(entries)
        lines = out.splitlines()
        assert lines[0].startswith("- 📌 PIN dep #99")
        assert "new note" in lines[1] and "old note" in lines[2]


# ── #3148: an approve resolves carried-forward blocking findings ────────────


class TestResolveIssueContextBySource:
    """`resolve_issue_context_by_source` is the non-destructive peer of
    `clear_issue_context_by_source` — it marks matching entries resolved IN
    PLACE (never deletes them) so the audit trail of "raised, then waived, by
    whom and when" survives, while the rendered digest shows the finding as
    settled rather than still outstanding."""

    def test_resolves_matching_unresolved_entries_only(self, coord_db) -> None:
        state.add_issue_context_entry(
            "api", 1, "Review requested changes — blocking findings:\nfoo",
            source="review",
        )
        state.add_issue_context_entry(
            "api", 1, "an unrelated non-review note", source="work",
        )

        resolved = state.resolve_issue_context_by_source(
            "api", 1, "review", note="approved in review aid-99"
        )
        assert resolved == 1

        entries = state.list_issue_context("api", 1)
        review_entry = next(e for e in entries if e["source"] == "review")
        other_entry = next(e for e in entries if e["source"] == "work")
        assert review_entry["resolved_at"] is not None
        assert review_entry["resolved_note"] == "approved in review aid-99"
        # A non-matching source is left completely untouched.
        assert other_entry["resolved_at"] is None
        assert other_entry["resolved_note"] is None

    def test_is_idempotent_and_does_not_overwrite_an_earlier_resolution(
        self, coord_db
    ) -> None:
        state.add_issue_context_entry(
            "api", 1, "blocking finding", source="review",
        )
        first = state.resolve_issue_context_by_source(
            "api", 1, "review", note="approved in review aid-1"
        )
        assert first == 1
        # A second resolve call (e.g. a duplicate approve capture) must not
        # re-count or clobber the original resolution note.
        second = state.resolve_issue_context_by_source(
            "api", 1, "review", note="approved in review aid-2"
        )
        assert second == 0
        entry = state.list_issue_context("api", 1)[0]
        assert entry["resolved_note"] == "approved in review aid-1"

    def test_no_matching_entries_is_a_harmless_no_op(self, coord_db) -> None:
        resolved = state.resolve_issue_context_by_source(
            "api", 1, "review", note="approved in review aid-1"
        )
        assert resolved == 0


class TestRenderIssueContextResolvedMarker:
    def test_resolved_entry_renders_with_resolved_marker(self) -> None:
        entries = [
            {
                "id": 1, "pinned": False, "source": "review",
                "body": "Review requested changes — blocking findings:\nfoo",
                "created_at": 1.0,
                "resolved_at": time.time(),
                "resolved_note": "approved in review aid-5",
            },
        ]
        out = state.render_issue_context_entries(entries)
        assert "✅ **RESOLVED**" in out
        assert "aid-5" in out

    def test_unresolved_entry_renders_without_resolved_marker(self) -> None:
        entries = [
            {
                "id": 1, "pinned": False, "source": "review",
                "body": "still outstanding", "created_at": 1.0,
                "resolved_at": None, "resolved_note": None,
            },
        ]
        out = state.render_issue_context_entries(entries)
        assert "RESOLVED" not in out

    def test_entries_missing_resolved_keys_render_unchanged(self) -> None:
        """Backward compatibility: entries from a pre-#3148 code path (or a
        daemon that hasn't upgraded yet) carry no resolved_at/resolved_note
        keys at all — must not KeyError."""
        entries = [
            {"id": 1, "pinned": False, "source": "review", "body": "x", "created_at": 1.0},
        ]
        out = state.render_issue_context_entries(entries)
        assert "RESOLVED" not in out
        assert "- x" in out


class TestUpsertIssueCommentLocal:
    """#2109: `_upsert_issue_comment_local` — post when no comment on the
    issue carries the SAME `coord:event=...` marker, else edit that one in
    place. Pins the decision at the layer that makes it, independent of any
    particular caller (`coord.merge_queue`'s own black-box coverage lives in
    `tests/test_merge_verification.py`)."""

    def _marked_body(self, event: str, **fields: str) -> str:
        extra = "".join(f" {k}={v}" for k, v in fields.items())
        return f"<!-- coord:event={event}{extra} -->\n## Note\n\nsomething"

    def test_posts_when_no_comment_exists_yet(self, monkeypatch) -> None:
        from coord import github_ops

        monkeypatch.setattr(github_ops, "get_issue_comments", lambda repo, n: [])
        calls = {}
        monkeypatch.setattr(
            github_ops, "post_issue_comment",
            lambda repo, n, body: calls.setdefault("post", (repo, n, body)),
        )
        monkeypatch.setattr(
            github_ops, "update_issue_comment",
            lambda *a, **kw: pytest.fail("must not update when nothing exists"),
        )

        body = self._marked_body("verification", issue=42)
        state._upsert_issue_comment_local("api", 42, body, repo_github="acme/api")

        assert calls["post"] == ("acme/api", 42, body)

    def test_updates_the_matching_comment_instead_of_posting_a_duplicate(
        self, monkeypatch,
    ) -> None:
        from coord import github_ops

        existing = self._marked_body("verification", issue=42, assignment="first")
        monkeypatch.setattr(
            github_ops, "get_issue_comments",
            lambda repo, n: [
                {"url": "https://github.com/acme/api/issues/42#issuecomment-777",
                 "body": existing},
                {"url": "https://github.com/acme/api/issues/42#issuecomment-778",
                 "body": "an unrelated human comment"},
            ],
        )
        monkeypatch.setattr(
            github_ops, "post_issue_comment",
            lambda *a, **kw: pytest.fail("must not post a duplicate"),
        )
        calls = {}
        monkeypatch.setattr(
            github_ops, "update_issue_comment",
            lambda repo, n, cid, body: calls.setdefault("update", (repo, n, cid, body)),
        )

        new_body = self._marked_body("verification", issue=42, assignment="second")
        state._upsert_issue_comment_local("api", 42, new_body, repo_github="acme/api")

        assert calls["update"] == ("acme/api", 42, 777, new_body)

    def test_unmarked_body_always_posts(self, monkeypatch) -> None:
        """A body with no coord marker at all has nothing to key an update
        on — always posts, never scans (let alone edits) anything."""
        from coord import github_ops

        monkeypatch.setattr(
            github_ops, "get_issue_comments",
            lambda *a, **kw: pytest.fail("must not scan when body carries no marker"),
        )
        calls = {}
        monkeypatch.setattr(
            github_ops, "post_issue_comment",
            lambda repo, n, body: calls.setdefault("post", (repo, n, body)),
        )

        state._upsert_issue_comment_local("api", 42, "plain text, no marker")

        assert calls["post"] == ("api", 42, "plain text, no marker")

    def test_scan_failure_falls_back_to_post(self, monkeypatch) -> None:
        from coord import github_ops

        monkeypatch.setattr(
            github_ops, "get_issue_comments",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("gh unreachable")),
        )
        calls = {}
        monkeypatch.setattr(
            github_ops, "post_issue_comment",
            lambda repo, n, body: calls.setdefault("post", (repo, n, body)),
        )

        body = self._marked_body("verification", issue=42)
        state._upsert_issue_comment_local("api", 42, body)

        assert calls["post"] == ("api", 42, body)


class TestPrMergeCiRerunBudget:
    """`coord pr merge`'s own one-shot CI re-run budget — a hand-opened PR has
    no `merge_queue` row to carry `ci_flaky_reruns` on, so this is a
    standalone `board_meta` row keyed on (repo, PR, head sha).

    `coord_db` (autouse, conftest.py) already gives every test here a
    private, isolated connection — no extra fixture needed.
    """

    def test_unattempted_pr_reads_as_not_yet_spent(self, coord_db) -> None:
        from coord.state import pr_merge_ci_rerun_already_attempted

        assert not pr_merge_ci_rerun_already_attempted("acme/api", 7, "sha1")

    def test_recording_an_attempt_makes_it_read_as_spent(self, coord_db) -> None:
        from coord.state import (
            pr_merge_ci_rerun_already_attempted,
            record_pr_merge_ci_rerun,
        )

        record_pr_merge_ci_rerun("acme/api", 7, "sha1")

        assert pr_merge_ci_rerun_already_attempted("acme/api", 7, "sha1")

    def test_budget_is_scoped_per_commit_sha(self, coord_db) -> None:
        """A later push lands a new head sha, so it gets a fresh budget even
        though the PR number is unchanged."""
        from coord.state import (
            pr_merge_ci_rerun_already_attempted,
            record_pr_merge_ci_rerun,
        )

        record_pr_merge_ci_rerun("acme/api", 7, "sha1")

        assert not pr_merge_ci_rerun_already_attempted("acme/api", 7, "sha2")

    def test_budget_is_scoped_per_repo_and_pr_number(self, coord_db) -> None:
        from coord.state import (
            pr_merge_ci_rerun_already_attempted,
            record_pr_merge_ci_rerun,
        )

        record_pr_merge_ci_rerun("acme/api", 7, "sha1")

        assert not pr_merge_ci_rerun_already_attempted("acme/web", 7, "sha1")
        assert not pr_merge_ci_rerun_already_attempted("acme/api", 8, "sha1")

    def test_map_is_pruned_to_its_size_limit(self, coord_db) -> None:
        """The oldest-recorded budgets are dropped once the map exceeds
        `PR_MERGE_CI_RERUN_LIMIT`, mirroring `BOARD_DOCTOR_LOG_LIMIT` — the
        row must never grow `board_meta` without bound."""
        from coord.state import (
            PR_MERGE_CI_RERUN_LIMIT,
            pr_merge_ci_rerun_already_attempted,
            record_pr_merge_ci_rerun,
        )

        for i in range(PR_MERGE_CI_RERUN_LIMIT + 1):
            record_pr_merge_ci_rerun("acme/api", i, f"sha{i}")

        assert not pr_merge_ci_rerun_already_attempted("acme/api", 0, "sha0")
        assert pr_merge_ci_rerun_already_attempted(
            "acme/api", PR_MERGE_CI_RERUN_LIMIT, f"sha{PR_MERGE_CI_RERUN_LIMIT}"
        )


class TestMergeReservation:
    """#3859: the per-repo merge-gate reservation board-doctor's
    checks-stale-race disposition uses to order sibling rows instead of
    letting them leapfrog each other."""

    def test_absent_reservation_reads_as_none(self, coord_db) -> None:
        from coord.state import get_merge_reservation

        assert get_merge_reservation("acme/api") is None

    def test_reserve_then_read_back(self, coord_db) -> None:
        from coord.state import get_merge_reservation, reserve_merge_slot

        assert reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=60) is True

        reservation = get_merge_reservation("acme/api")
        assert reservation is not None
        assert reservation["holder"] == "acme/api#7"

    def test_a_different_holder_is_refused_while_live(self, coord_db) -> None:
        from coord.state import reserve_merge_slot

        assert reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=60) is True
        # A different row cannot steal the reservation while it is live.
        assert reserve_merge_slot("acme/api", "acme/api#8", ttl_seconds=60) is False

    def test_the_same_holder_may_renew(self, coord_db) -> None:
        from coord.state import reserve_merge_slot

        assert reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=60) is True
        # Renewing its own reservation is not a conflict with itself.
        assert reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=120) is True

    def test_an_expired_reservation_reads_as_absent_and_may_be_reclaimed(
        self, coord_db, monkeypatch,
    ) -> None:
        import coord.state as state_mod
        from coord.state import get_merge_reservation, reserve_merge_slot

        now = [1_000_000.0]
        monkeypatch.setattr(state_mod.time, "time", lambda: now[0])

        assert reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=60) is True
        now[0] += 61  # past the TTL

        assert get_merge_reservation("acme/api") is None
        # A fresh holder may now claim the slot — the expired one does not
        # block it.
        assert reserve_merge_slot("acme/api", "acme/api#8", ttl_seconds=60) is True

    def test_release_only_releases_the_matching_holder(self, coord_db) -> None:
        from coord.state import (
            get_merge_reservation,
            release_merge_reservation,
            reserve_merge_slot,
        )

        reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=60)

        # A stale caller (lost the race to a later reservation it does not
        # know about) cannot release a row it no longer owns.
        assert release_merge_reservation("acme/api", "acme/api#8") is False
        assert get_merge_reservation("acme/api") is not None

        assert release_merge_reservation("acme/api", "acme/api#7") is True
        assert get_merge_reservation("acme/api") is None

    def test_release_with_no_holder_is_unconditional(self, coord_db) -> None:
        from coord.state import (
            get_merge_reservation,
            release_merge_reservation,
            reserve_merge_slot,
        )

        reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=60)
        assert release_merge_reservation("acme/api") is True
        assert get_merge_reservation("acme/api") is None

    def test_reservations_are_scoped_per_repo(self, coord_db) -> None:
        from coord.state import get_merge_reservation, reserve_merge_slot

        reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=60)
        assert get_merge_reservation("acme/web") is None

    def test_list_merge_reservations_omits_expired_entries(
        self, coord_db, monkeypatch,
    ) -> None:
        import coord.state as state_mod
        from coord.state import list_merge_reservations, reserve_merge_slot

        now = [2_000_000.0]
        monkeypatch.setattr(state_mod.time, "time", lambda: now[0])

        reserve_merge_slot("acme/api", "acme/api#7", ttl_seconds=60)
        reserve_merge_slot("acme/web", "acme/web#1", ttl_seconds=600)
        now[0] += 61

        live = list_merge_reservations()
        assert "acme/api" not in live
        assert live["acme/web"]["holder"] == "acme/web#1"

    def test_the_map_is_pruned_by_oldest_expiry_not_insertion_order(
        self, coord_db, monkeypatch,
    ) -> None:
        """#3859 review: a renewed reservation (re-assigning an existing
        key) must not be evicted ahead of entries that were never touched
        again, even though plain dict insertion order would put it first."""
        import coord.state as state_mod
        from coord.state import (
            MERGE_RESERVATION_LIMIT,
            get_merge_reservation,
            reserve_merge_slot,
        )

        now = [3_000_000.0]
        monkeypatch.setattr(state_mod.time, "time", lambda: now[0])

        # Fill to the limit, "acme/repo-0" first.
        for i in range(MERGE_RESERVATION_LIMIT):
            reserve_merge_slot(f"acme/repo-{i}", f"acme/repo-{i}#1", ttl_seconds=60)

        # Renew the FIRST entry — insertion-order eviction would now treat
        # every other entry as "more recent" than it, even though it is the
        # most-recently-written one and should be the LAST evicted.
        reserve_merge_slot("acme/repo-0", "acme/repo-0#1", ttl_seconds=600)

        # One brand-new repo pushes the map over the limit.
        reserve_merge_slot("acme/repo-new", "acme/repo-new#1", ttl_seconds=60)

        # The renewed entry survives (far-future expiry); the never-renewed
        # oldest-by-expiry entry is the one evicted instead.
        assert get_merge_reservation("acme/repo-0") is not None
        assert get_merge_reservation("acme/repo-1") is None
        assert get_merge_reservation("acme/repo-new") is not None


class TestRegradableBoardDoctorOutcomes:
    """#3907: :func:`coord.state.regradable_board_doctor_outcomes` —
    `pending_board_doctor_outcomes`'s already-graded counterpart, so a
    decision that read `unchanged`/`regressed` can still be revisited by a
    later sweep rather than staying wrong forever."""

    def _decision(self, **overrides) -> dict:
        base = {
            "sweep_id": "sweep-1",
            "queue": "drive-queue",
            "key": "acme/widgets#900",
            "cause": "ci_red",
            "tier": "auto",
            "action": "auto-dispatch",
            "count": 1,
            "escalated": False,
            "confidence": "high",
            "evidence": [],
            "recorded_at": "2030-01-01T00:00:00+00:00",
        }
        base.update(overrides)
        return base

    def test_only_unchanged_and_regressed_entries_are_returned(self, coord_db) -> None:
        state.record_board_doctor_decision(self._decision(key="acme/widgets#901"))
        state.record_board_doctor_outcome(
            "sweep-1", "drive-queue", "acme/widgets#901", "unchanged",
        )
        state.record_board_doctor_decision(self._decision(key="acme/widgets#902"))
        state.record_board_doctor_outcome(
            "sweep-1", "drive-queue", "acme/widgets#902", "regressed",
        )
        state.record_board_doctor_decision(self._decision(key="acme/widgets#903"))
        state.record_board_doctor_outcome(
            "sweep-1", "drive-queue", "acme/widgets#903", "progressed",
        )
        state.record_board_doctor_decision(self._decision(key="acme/widgets#904"))
        # Still outcome=None — `pending_board_doctor_outcomes`'s territory,
        # not this function's.

        keys = {d["key"] for d in state.regradable_board_doctor_outcomes()}
        assert keys == {"acme/widgets#901", "acme/widgets#902"}

    def test_empty_when_nothing_has_been_graded_yet(self, coord_db) -> None:
        state.record_board_doctor_decision(self._decision())
        assert state.regradable_board_doctor_outcomes() == []

    def test_board_doctor_decisions_outcomes_filter_matches_regradable(
        self, coord_db,
    ) -> None:
        state.record_board_doctor_decision(self._decision(key="acme/widgets#905"))
        state.record_board_doctor_outcome(
            "sweep-1", "drive-queue", "acme/widgets#905", "unchanged",
        )
        state.record_board_doctor_decision(self._decision(key="acme/widgets#906"))
        state.record_board_doctor_outcome(
            "sweep-1", "drive-queue", "acme/widgets#906", "progressed",
        )

        matched = state.board_doctor_decisions(outcomes=["unchanged", "regressed"])
        assert {d["key"] for d in matched} == {"acme/widgets#905"}
