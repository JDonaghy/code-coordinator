"""Tests for scripts/doctor_stall_audit.py (#4270).

The script is deliberately NOT part of the ``coord`` package (see its own
module docstring) — it reads `coord.db`'s sqlite file directly rather than
importing `coord`, so these tests import it via `sys.path` insertion, the
same pattern `tests/test_fleet_watchdog.py` uses for
`scripts/fleet_watchdog.py`.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import doctor_stall_audit as dsa  # noqa: E402


HOUR = 3600.0
DAY = 86400.0


def _decision(
    *,
    key: str,
    cause: str,
    action: str,
    ts: float,
    queue: str = "drive",
    tier: str = "auto",
    escalated: bool = False,
    outcome: str | None = None,
    state: str | None = None,
    last_reason: str | None = None,
    sweep_id: str = "sweep",
) -> dsa.DoctorDecision:
    evidence = []
    if state is not None:
        evidence.append(f"drive_queue.state={state}")
    if last_reason is not None:
        evidence.append(f"last_reason={last_reason}")
    return dsa.DoctorDecision(
        sweep_id=sweep_id,
        queue=queue,
        key=key,
        cause=cause,
        tier=tier,
        action=action,
        count=1,
        escalated=escalated,
        confidence="high",
        evidence=tuple(evidence),
        outcome=outcome,
        recorded_at_ts=ts,
    )


def _audit(
    *, ts: float, category: str, event_type: str, actor: str, repo: str, issue: int
) -> dsa.AuditEvent:
    return dsa.AuditEvent(
        ts=ts, category=category, event_type=event_type, actor=actor, repo=repo, issue=issue
    )


# ── Pure helpers ─────────────────────────────────────────────────────────


def test_evidence_field_extracts_prefixed_value():
    evidence = ("drive_queue.state=blocked", "last_reason=checks_failed: red CI")
    assert dsa.evidence_field(evidence, "drive_queue.state=") == "blocked"
    assert dsa.evidence_field(evidence, "last_reason=") == "checks_failed: red CI"
    assert dsa.evidence_field(evidence, "nope=") is None


@pytest.mark.parametrize(
    "spec,expected_seconds",
    [("7d", 7 * DAY), ("36h", 36 * HOUR), ("90m", 90 * 60.0), ("1.5d", 1.5 * DAY)],
)
def test_parse_window(spec, expected_seconds):
    assert dsa.parse_window(spec) == pytest.approx(expected_seconds)


def test_parse_window_rejects_garbage():
    with pytest.raises(ValueError):
        dsa.parse_window("not-a-window")


def test_transitive_dependent_count_walks_chain():
    dependents_of = {
        "repo#1": ["repo#2"],
        "repo#2": ["repo#3", "repo#4"],
    }
    assert dsa.transitive_dependent_count("repo#1", dependents_of) == 3
    assert dsa.transitive_dependent_count("repo#99", dependents_of) == 0


# ── Decision-level classification ───────────────────────────────────────


def test_decision_is_stuck_on_escalated_or_stuck_action_or_blocked_state():
    assert _decision(key="r#1", cause="x", action="converged-noop", ts=0).is_stuck
    assert _decision(key="r#1", cause="x", action="auto-dispatch", ts=0, escalated=True).is_stuck
    assert _decision(key="r#1", cause="x", action="auto-dispatch", ts=0, state="blocked").is_stuck
    assert not _decision(key="r#1", cause="x", action="auto-dispatch", ts=0, state="waiting").is_stuck


def test_decision_is_misclassified_requires_blocked_state():
    misclassified = _decision(
        key="r#1", cause="nothing-blocking", action="converged-noop", ts=0, state="blocked"
    )
    assert misclassified.is_misclassified

    # Same cause/action, but the row genuinely isn't blocked — not a
    # misclassification, just an accurate "nothing wrong" read.
    fine = _decision(
        key="r#1", cause="nothing-blocking", action="converged-noop", ts=0, state="waiting"
    )
    assert not fine.is_misclassified


# ── Scenario: quadrafiles#65 — premise refusal, alert-skipped x8, closed ──


def test_replay_quadrafiles_65_premise_refusal_resolved_by_close():
    key = "quadrafiles#65"
    t0 = 10 * DAY
    decisions = [
        _decision(
            key=key,
            cause="refused_premise",
            tier="alert",
            action="alert-skipped",
            state="parked",
            last_reason="refused_premise: prerequisite not merged yet",
            ts=t0 + i * HOUR,
        )
        for i in range(8)
    ]
    latest_ts = decisions[-1].recorded_at_ts

    rows = dsa.replay_rows(
        decisions,
        audit_events=[],
        issue_states={key: "closed"},
        premise_rechecks={},
        dependents_of={},
        since_ts=t0 - DAY,
    )

    assert len(rows) == 1
    row = rows[0]
    assert row.key == key
    assert row.blocked_or_parked
    assert len(row.alert_actions) == 8
    assert row.alert_delivered is False  # never actually delivered
    assert row.resolution.resolved_by == "operator"
    assert row.resolution.remedy == "issue closed"
    # 7 hourly gaps between the 8 sweeps.
    assert row.stall_hours == pytest.approx(7.0, abs=0.01)

    report = dsa.Report(rows=rows, window_days=7.0)
    alerts = report.alert_delivery()
    assert alerts == [
        {"key": key, "delivered": False, "skipped": 8, "delivered_count": 0}
    ]
    manual = report.manual_resolutions()
    assert manual == [{"remedy": "issue closed", "count": 1}]


# ── Scenario: quadraui#3200 — ceiling, resolved by hand push + re-add ────


def test_replay_quadraui_3200_ceiling_resolved_by_drive_queue_remove_add():
    key = "quadraui#3200"
    t0 = 5 * DAY
    decisions = [
        _decision(
            key=key,
            cause="fix-round-ceiling",
            tier="auto",
            action="no-dispatcher",
            state="blocked",
            last_reason="fix-round ceiling reached, rebudget spent",
            ts=t0 + i * 3 * HOUR,
        )
        for i in range(4)
    ]
    last_ts = decisions[-1].recorded_at_ts
    remove_event = _audit(
        ts=last_ts + HOUR,
        category="drive_queue",
        event_type="drive_queue_removed",
        actor="operator",
        repo="quadraui",
        issue=3200,
    )

    rows = dsa.replay_rows(
        decisions,
        audit_events=[remove_event],
        issue_states={},
        premise_rechecks={},
        dependents_of={key: ["quadraui#3201", "quadraui#3202"]},
        since_ts=t0 - DAY,
    )

    assert len(rows) == 1
    row = rows[0]
    assert row.dependents == 2
    assert row.resolution.resolved_by == "operator"
    assert row.resolution.remedy == "drive-queue remove/add"
    assert row.resolution.resolved_at_ts == remove_event.ts
    # From the first decision through the remove event.
    assert row.stall_hours == pytest.approx((remove_event.ts - decisions[0].recorded_at_ts) / 3600.0)

    report = dsa.Report(rows=rows, window_days=7.0)
    by_cause = report.stall_hours_by_cause()
    assert len(by_cause) == 1
    assert by_cause[0]["cause"] == "fix-round-ceiling"
    assert by_cause[0]["dependents"] == 2
    assert by_cause[0]["rows"] == 1
    manual = report.manual_resolutions()
    assert manual == [{"remedy": "drive-queue remove/add", "count": 1}]


def test_doctors_own_drive_queue_removal_is_not_credited_as_operator_remedy():
    """`coord.state._dequeue_drive_queue_local` writes `actor="system"` for
    every board-doctor-initiated removal — the exact bit that tells
    `coord.board_doctor`'s own stranded-prereq guard this wasn't a human
    decision (#4270 review). This script must not read it as one either.
    """
    key = "quadraui#9001"
    t0 = 5 * DAY
    decisions = [
        _decision(
            key=key,
            cause="fix-round-ceiling",
            tier="auto",
            action="no-dispatcher",
            state="blocked",
            last_reason="fix-round ceiling reached, rebudget spent",
            ts=t0 + i * 3 * HOUR,
        )
        for i in range(4)
    ]
    last_ts = decisions[-1].recorded_at_ts
    doctor_remove_event = _audit(
        ts=last_ts + HOUR,
        category="drive_queue",
        event_type="drive_queue_removed",
        actor="system",
        repo="quadraui",
        issue=9001,
    )

    rows = dsa.replay_rows(
        decisions,
        audit_events=[doctor_remove_event],
        issue_states={},
        premise_rechecks={},
        dependents_of={},
        since_ts=t0 - DAY,
    )

    assert len(rows) == 1
    row = rows[0]
    assert row.resolution.remedy != "drive-queue remove/add"

    report = dsa.Report(rows=rows, window_days=7.0)
    # Not counted as a manual-only resolution.
    assert report.manual_resolutions() == []


# ── Scenario: claude-coordinator#4261 — nothing-blocking while blocked ──


def test_replay_claude_coordinator_4261_misclassified_resolved_by_merge_only():
    key = "claude-coordinator#4261"
    t0 = 2 * DAY
    decisions = [
        _decision(
            key=key,
            cause="nothing-blocking",
            tier="auto",
            action="converged-noop",
            state="blocked",
            last_reason="merge-gate disagreement (#1526)",
            ts=t0 + i * HOUR,
        )
        for i in range(3)
    ]
    last_ts = decisions[-1].recorded_at_ts
    merge_event = _audit(
        ts=last_ts + 30 * 60.0,
        category="merge",
        event_type="merged",
        actor="coordinator",
        repo="claude-coordinator",
        issue=4261,
    )

    rows = dsa.replay_rows(
        decisions,
        audit_events=[merge_event],
        issue_states={},
        premise_rechecks={},
        dependents_of={},
        since_ts=t0 - DAY,
    )

    assert len(rows) == 1
    row = rows[0]
    assert len(row.misclassified_decisions) == 3
    # A merge event is recorded with the IDENTICAL `actor="coordinator"`
    # whether a human typed `coord merge`/`coord merge --only` or the merge
    # queue's own routine auto-drain landed it — #4270 review. Not credited
    # to "operator".
    assert row.resolution.resolved_by == "merged"
    assert row.resolution.remedy == "merge"

    report = dsa.Report(rows=rows, window_days=7.0)
    misclass = report.misclassifications()
    assert len(misclass) == 1
    assert misclass[0]["key"] == key
    assert misclass[0]["count"] == 3
    assert misclass[0]["causes"] == ["nothing-blocking"]
    assert misclass[0]["resolved_by"] == "merged"
    assert misclass[0]["remedy"] == "merge"
    # An auto-merge (or a human `coord merge`) is never counted as a
    # manual-only resolution — there is no signal to tell the two apart.
    assert report.manual_resolutions() == []


# ── Resolution precedence / inclusion filter edge cases ─────────────────


def test_row_still_stuck_at_latest_sweep_is_unresolved():
    key = "repo#1"
    t0 = 0.0
    decisions = [
        _decision(key=key, cause="x", action="converged-noop", state="blocked", ts=t0),
        _decision(key=key, cause="x", action="converged-noop", state="blocked", ts=t0 + 2 * HOUR),
    ]
    rows = dsa.replay_rows(
        decisions,
        audit_events=[],
        issue_states={},
        premise_rechecks={},
        dependents_of={},
        since_ts=t0 - DAY,
    )
    assert len(rows) == 1
    assert rows[0].resolution.resolved_by == "unresolved"


def test_doctor_own_confirmed_action_credited_as_doctor_not_operator():
    key = "repo#2"
    t0 = 0.0
    decisions = [
        _decision(
            key=key, cause="x", action="auto-dispatch", state="blocked", ts=t0, escalated=True
        ),
        _decision(
            key=key,
            cause="x",
            action="auto-dispatch",
            state="blocked",
            ts=t0 + HOUR,
            escalated=True,
            outcome="progressed",
        ),
    ]
    rows = dsa.replay_rows(
        decisions,
        audit_events=[],
        issue_states={},
        premise_rechecks={},
        dependents_of={},
        since_ts=t0 - DAY,
    )
    assert len(rows) == 1
    assert rows[0].resolution.resolved_by == "doctor"
    assert rows[0].resolution.remedy is None


def test_row_never_blocked_and_short_lived_is_excluded():
    key = "repo#3"
    t0 = 0.0
    decisions = [
        _decision(key=key, cause="x", action="investigate-deferred", state="waiting", ts=t0),
        _decision(
            key=key, cause="x", action="investigate-deferred", state="waiting", ts=t0 + 10 * 60.0
        ),
    ]
    rows = dsa.replay_rows(
        decisions,
        audit_events=[],
        issue_states={},
        premise_rechecks={},
        dependents_of={},
        since_ts=t0 - DAY,
    )
    assert rows == []


def test_row_stuck_over_60_minutes_without_blocked_state_is_included():
    key = "repo#4"
    t0 = 0.0
    decisions = [
        _decision(key=key, cause="x", action="investigate-deferred", state="waiting", ts=t0),
        _decision(
            key=key,
            cause="x",
            action="investigate-deferred",
            state="waiting",
            ts=t0 + 90 * 60.0,
        ),
    ]
    rows = dsa.replay_rows(
        decisions,
        audit_events=[],
        issue_states={},
        premise_rechecks={},
        dependents_of={},
        since_ts=t0 - DAY,
    )
    assert len(rows) == 1


def test_clear_refusal_resolution_from_premise_recheck_timestamp():
    key = "repo#5"
    t0 = 0.0
    decisions = [
        _decision(key=key, cause="x", action="converged-noop", state="blocked", ts=t0),
        _decision(key=key, cause="x", action="converged-noop", state="blocked", ts=t0 + 2 * HOUR),
    ]
    recheck_ts = t0 + 3 * HOUR
    rows = dsa.replay_rows(
        decisions,
        audit_events=[],
        issue_states={},
        premise_rechecks={key: recheck_ts},
        dependents_of={},
        since_ts=t0 - DAY,
    )
    assert len(rows) == 1
    assert rows[0].resolution.resolved_by == "operator"
    assert rows[0].resolution.remedy == "drive-queue clear-refusal"
    assert rows[0].resolution.resolved_at_ts == recheck_ts


def test_unattributed_resolution_when_row_drops_with_no_signal():
    key = "repo#6"
    t0 = 0.0
    decisions = [
        _decision(key=key, cause="x", action="converged-noop", state="blocked", ts=t0),
        _decision(key=key, cause="x", action="converged-noop", state="blocked", ts=t0 + 2 * HOUR),
        # A sentinel row for a DIFFERENT key, swept later — proves the
        # board-doctor kept running after repo#6 dropped out, so repo#6's
        # own absence from later sweeps means something resolved it, even
        # though no remedy signal says what.
        _decision(
            key="repo#other", cause="y", action="auto-dispatch", state="waiting",
            ts=t0 + 3 * HOUR,
        ),
    ]
    rows = dsa.replay_rows(
        decisions,
        audit_events=[],
        issue_states={},
        premise_rechecks={},
        dependents_of={},
        since_ts=t0 - DAY,
    )
    row6 = next(r for r in rows if r.key == key)
    assert row6.resolution.resolved_by == "operator"
    assert row6.resolution.remedy is None
    assert "unattributed" in row6.resolution.note


# ── Live-DB load path (sqlite fixture) ───────────────────────────────────


def _make_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "coord.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE board_doctor_log (
            id INTEGER PRIMARY KEY, sweep_id TEXT, queue TEXT, key TEXT,
            cause TEXT, tier TEXT, action TEXT, count INTEGER,
            escalated INTEGER, confidence TEXT, evidence_json TEXT,
            outcome TEXT, recorded_at TEXT, recorded_at_ts REAL
        );
        CREATE TABLE audit_log (
            id INTEGER PRIMARY KEY, ts REAL, tier TEXT, category TEXT,
            event_type TEXT, actor TEXT, repo TEXT, issue INTEGER,
            assignment_id TEXT, machine TEXT, summary TEXT, details_json TEXT
        );
        CREATE TABLE issues (
            repo_name TEXT, number INTEGER, title TEXT, body TEXT,
            state TEXT, labels TEXT, synced_at REAL,
            PRIMARY KEY (repo_name, number)
        );
        CREATE TABLE assignments (
            assignment_id TEXT PRIMARY KEY, repo_name TEXT,
            issue_number INTEGER, premise_rechecked_at REAL,
            premise_rechecked_reason TEXT
        );
        CREATE TABLE drive_queue (
            repo_name TEXT, issue_number INTEGER, after_json TEXT
        );
        """
    )
    import time as _time

    now = _time.time() - 5 * DAY
    conn.execute(
        "INSERT INTO board_doctor_log (sweep_id, queue, key, cause, tier, action, "
        "count, escalated, confidence, evidence_json, outcome, recorded_at, recorded_at_ts) "
        "VALUES (?, 'drive', 'myrepo#9', 'nothing-blocking', 'auto', 'converged-noop', "
        "1, 0, 'high', ?, NULL, 'x', ?)",
        ("sweep-1", json.dumps(["drive_queue.state=blocked", "last_reason=stuck"]), now),
    )
    conn.execute(
        "INSERT INTO board_doctor_log (sweep_id, queue, key, cause, tier, action, "
        "count, escalated, confidence, evidence_json, outcome, recorded_at, recorded_at_ts) "
        "VALUES (?, 'drive', 'myrepo#9', 'nothing-blocking', 'auto', 'converged-noop', "
        "2, 0, 'high', ?, NULL, 'x', ?)",
        ("sweep-2", json.dumps(["drive_queue.state=blocked", "last_reason=stuck"]), now + 2 * HOUR),
    )
    conn.execute(
        "INSERT INTO audit_log (ts, tier, category, event_type, actor, repo, issue, "
        "assignment_id, machine, summary, details_json) VALUES "
        "(?, 'business', 'drive_queue', 'drive_queue_removed', 'operator', 'myrepo', 9, "
        "NULL, NULL, 'removed', NULL)",
        (now + 3 * HOUR,),
    )
    conn.execute(
        "INSERT INTO drive_queue (repo_name, issue_number, after_json) VALUES "
        "('myrepo', 10, ?)",
        (json.dumps(["myrepo#9"]),),
    )
    conn.commit()
    conn.close()
    return db_path


def test_load_from_db_and_build_report_end_to_end(tmp_path):
    db_path = _make_db(tmp_path)
    since_ts = 90 * DAY
    report = dsa.build_report(db_path, since_ts=since_ts, window_days=7.0, repo=None)
    assert len(report.rows) == 1
    row = report.rows[0]
    assert row.key == "myrepo#9"
    assert row.dependents == 1
    assert row.resolution.resolved_by == "operator"
    assert row.resolution.remedy == "drive-queue remove/add"
    d = report.as_dict()
    assert d["rows"] == 1
    text = dsa.render_text(report)
    assert "myrepo#9" in text  # shows up in the misclassifications section
    assert "nothing-blocking" in text


def test_load_from_db_filters_by_repo(tmp_path):
    db_path = _make_db(tmp_path)
    since_ts = 90 * DAY
    report = dsa.build_report(db_path, since_ts=since_ts, window_days=7.0, repo="other-repo")
    assert report.rows == []


def test_main_end_to_end_json(tmp_path, capsys):
    db_path = _make_db(tmp_path)
    rc = dsa.main(["--since", "20d", "--db", str(db_path), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rows"] == 1
    assert out["misclassifications"][0]["key"] == "myrepo#9"


def test_main_text_output(tmp_path, capsys):
    db_path = _make_db(tmp_path)
    rc = dsa.main(["--since", "20d", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "stall-hours by cause" in out
    assert "misclassifications" in out


def test_main_missing_db_exits_nonzero(tmp_path, capsys):
    rc = dsa.main(["--db", str(tmp_path / "nope.db")])
    assert rc != 0


def test_main_bad_since_exits_nonzero(tmp_path):
    db_path = _make_db(tmp_path)
    rc = dsa.main(["--since", "banana", "--db", str(db_path)])
    assert rc != 0
