"""Black-box coverage for #4512's coordinator-bug auto-file sweep.

Every GitHub read/write and local-state read/write
:func:`~coord.board_doctor_autofile.run_autofile_sweep` performs is
injectable, so these tests drive the real function end to end against
simple in-memory fakes rather than mocking internals — the same "pin the
seam" posture :mod:`tests.test_board_doctor_permissions` already uses for
its own module.
"""

from __future__ import annotations

from collections import Counter

from coord import board_doctor_autofile as autofile
from coord import queue_diagnose
from coord.board_doctor import (
    ACTION_RESCOPE_REQUEUED,
    CAUSE_CEILING_BLOCKED_MERGEABLE,
    _coord_bug_cause_for_decision,
    _coordinator_repo_name,
    coord_bug_autofile_candidates,
    run_coord_bug_autofile_sweep,
)
from coord.board_doctor_autofile import CoordBugIncident
from coord.board_doctor_permissions import SAFE_TIER_ACTIONS
from coord.config import BoardDoctorConfig, Config, Repo


class FakeGithub:
    """A tiny in-memory stand-in for the coordinator repo's own issues."""

    def __init__(self) -> None:
        self.issues: dict[int, dict] = {}
        self.comments: dict[int, list[str]] = {}
        self._next = 1000

    def search_candidates(self, _repo: str) -> list[dict]:
        return [{"number": n} for n in self.issues]

    def get_issue(self, _repo: str, number: int) -> dict:
        return {"number": number, "body": self.issues[number]["body"]}

    def create_issue(self, _repo: str, title: str, body: str) -> dict:
        self._next += 1
        number = self._next
        self.issues[number] = {"title": title, "body": body}
        return {"number": number, "url": f"https://example.invalid/{number}"}

    def post_comment(self, _repo: str, number: int, body: str) -> None:
        self.comments.setdefault(number, []).append(body)


class FakeQueue:
    def __init__(self) -> None:
        self.added: list[tuple[str, int]] = []

    def add(self, repo: str, number: int) -> int:
        self.added.append((repo, number))
        return number


class FakeRecorder:
    def __init__(self) -> None:
        self.decisions: list[dict] = []

    def record(self, entry: dict) -> None:
        self.decisions.append(entry)

    def decisions_since(self, _since: float) -> list[dict]:
        return list(self.decisions)

    def reported_keys(self, coordinator_repo: str, coordinator_issue: int) -> set[str]:
        """Stand-in for :func:`autofile._default_reported_keys` — scans
        the SAME decisions this fake already records, the way the real
        default scans ``coord.state.board_doctor_decisions``."""
        target = f"{coordinator_repo}#{coordinator_issue}"
        keys: set[str] = set()
        for entry in self.decisions:
            if entry.get("key") != target:
                continue
            for key in entry.get("evidence") or ():
                if isinstance(key, str):
                    keys.add(key)
        return keys


class FakeAlerter:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, title: str, body: str) -> bool:
        self.sent.append((title, body))
        return True


def _incident(
    repo: str,
    issue: int,
    *,
    cause: str = autofile.CAUSE_STALE_VERDICT,
    detail: str = "coord/board_doctor.py:_issue_updated_at",
    streak: int = 0,
    ts: float = 0.0,
    streak_start: float = 0.0,
    streak_ts: tuple[float, ...] = (),
) -> CoordBugIncident:
    return CoordBugIncident(
        repo=repo, issue=issue, cause=cause, detail=detail, streak=streak, ts=ts,
        streak_start=streak_start, streak_ts=streak_ts,
    )


class FakeClosedMatches:
    """Stand-in for *find_closed_match* — a fingerprint -> closed-issue
    map, #4565's "was this already fixed" answer. Empty by default: no
    fingerprint ever matches a closed issue, the same as a fleet with no
    prior fix on file (see :func:`test_no_closed_match_files_as_before`)."""

    def __init__(self) -> None:
        self.matches: dict[str, dict] = {}

    def find(self, _coordinator_github_repo: str, fp: str) -> dict | None:
        return self.matches.get(fp)


def _harness(
    *, link_incident=None,
) -> tuple[FakeGithub, FakeQueue, FakeRecorder, FakeAlerter, dict]:
    gh = FakeGithub()
    queue = FakeQueue()
    rec = FakeRecorder()
    alerter = FakeAlerter()
    closed = FakeClosedMatches()
    kwargs: dict = dict(
        coordinator_repo="claude-coordinator",
        coordinator_github_repo="JDonaghy/code-coordinator",
        search_candidates=gh.search_candidates,
        get_issue=gh.get_issue,
        create_issue=gh.create_issue,
        post_comment=gh.post_comment,
        drive_queue_add=queue.add,
        link_incident=link_incident if link_incident is not None else (lambda *_a, **_k: None),
        record=rec.record,
        decisions_since=rec.decisions_since,
        reported_keys=rec.reported_keys,
        send_cap_alert=alerter.send,
        find_closed_match=closed.find,
    )
    return gh, queue, rec, alerter, kwargs


# ── the mechanism's own vocabulary ──────────────────────────────────────


def test_allowlisted_causes_resolve_canonically() -> None:
    assert autofile.canonical_cause("test-state-desync") == autofile.CAUSE_STALE_VERDICT
    for cause in autofile.AUTO_FILE_ALLOWLIST:
        assert autofile.is_eligible_cause(cause)
    assert autofile.is_eligible_cause("test-state-desync")
    assert not autofile.is_eligible_cause("some-unrelated-cause")


def test_fingerprint_ignores_per_incident_noise() -> None:
    a = autofile.fingerprint(
        autofile.CAUSE_STALE_VERDICT,
        "coord/board_doctor.py:_issue_updated_at sha abc1234 #42",
    )
    b = autofile.fingerprint(
        autofile.CAUSE_STALE_VERDICT,
        "coord/board_doctor.py:_issue_updated_at sha 9988776 #99",
    )
    assert a == b
    c = autofile.fingerprint(autofile.CAUSE_STALE_VERDICT, "a wholly different location")
    assert c != a


def test_fingerprint_marker_round_trips() -> None:
    fp = autofile.fingerprint(autofile.CAUSE_STALE_VERDICT, "x")
    body = f"intro\n{autofile.fingerprint_marker(fp)}\nmore text"
    assert autofile.parse_fingerprint_marker(body) == fp
    assert autofile.parse_fingerprint_marker("no marker here") is None


def test_file_coord_bug_is_a_safe_tier_action() -> None:
    assert "file_coord_bug" in SAFE_TIER_ACTIONS


# ── acceptance: two rows, one filing, queued ────────────────────────────


def test_two_distinct_rows_same_cause_files_one_issue_and_queues_it() -> None:
    gh, queue, rec, _alerter, kwargs = _harness()
    incidents = [_incident("quadraui", 4003), _incident("quadraui", 4046)]

    results = autofile.run_autofile_sweep(incidents, **kwargs)

    assert len(results) == 1
    result = results[0]
    assert result["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert result["issue_numbers"] == [("quadraui", 4003), ("quadraui", 4046)]
    coord_issue = result["coordinator_issue"]
    assert len(gh.issues) == 1
    body = gh.issues[coord_issue]["body"]
    assert autofile.fingerprint_marker(result["fingerprint"]) in body
    assert "quadraui#4003" in body
    assert "quadraui#4046" in body
    assert queue.added == [("claude-coordinator", coord_issue)]
    assert any(d["action"] == autofile.ACTION_FILED_AND_QUEUED for d in rec.decisions)


def test_single_row_below_the_escalation_streak_never_triggers() -> None:
    _gh, queue, _rec, _alerter, kwargs = _harness()
    incidents = [_incident("quadraui", 4003, streak=1)]

    results = autofile.run_autofile_sweep(incidents, **kwargs)

    assert results == []
    assert queue.added == []


def test_single_row_past_the_ladders_top_triggers_on_its_own() -> None:
    gh, _queue, _rec, _alerter, kwargs = _harness()
    incidents = [_incident("quadraui", 4003, streak=999)]

    results = autofile.run_autofile_sweep(
        incidents, escalation_streak_threshold=10, **kwargs
    )

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert len(gh.issues) == 1


# ── acceptance: `CAUSE_STUCK_UNCLASSIFIABLE` always needs the streak,
# even across two or more distinct rows ────────────────────────────────


def test_two_distinct_unknown_rows_below_streak_never_file() -> None:
    """#4557 review: `cause=unknown` names no specific defect signature, so
    two distinct rows each hitting it once (`streak=1`, well below the
    threshold) must NOT get the ordinary "two distinct rows" free pass —
    unlike every other allowlisted cause, this one still needs the
    consecutive-sweep streak even once a second row joins the group."""
    _gh, queue, _rec, _alerter, kwargs = _harness()
    incidents = [
        _incident("quadraui", 4003, cause=autofile.CAUSE_STUCK_UNCLASSIFIABLE, streak=1),
        _incident("quadraui", 4046, cause=autofile.CAUSE_STUCK_UNCLASSIFIABLE, streak=1),
    ]

    results = autofile.run_autofile_sweep(
        incidents, escalation_streak_threshold=10, **kwargs
    )

    assert results == []
    assert queue.added == []


def test_two_distinct_unknown_rows_past_streak_file_one_issue() -> None:
    """The same shape as the previous test, but one row's own streak has
    actually passed the ladder's top — this must still escalate, the same
    as a lone row past the threshold would."""
    gh, queue, _rec, _alerter, kwargs = _harness()
    incidents = [
        _incident("quadraui", 4003, cause=autofile.CAUSE_STUCK_UNCLASSIFIABLE, streak=1),
        _incident("quadraui", 4046, cause=autofile.CAUSE_STUCK_UNCLASSIFIABLE, streak=999),
    ]

    results = autofile.run_autofile_sweep(
        incidents, escalation_streak_threshold=10, **kwargs
    )

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert len(gh.issues) == 1
    assert queue.added == [("claude-coordinator", results[0]["coordinator_issue"])]


# ── acceptance: a third row with the same fingerprint comments, never files ──


def test_third_row_same_fingerprint_comments_instead_of_filing() -> None:
    gh, queue, _rec, _alerter, kwargs = _harness()
    first = autofile.run_autofile_sweep(
        [_incident("quadraui", 4003), _incident("quadraui", 4046)], **kwargs
    )
    coord_issue = first[0]["coordinator_issue"]
    assert len(gh.issues) == 1

    second = autofile.run_autofile_sweep(
        [
            _incident("quadraui", 4003),
            _incident("quadraui", 4046),
            _incident("quadraui", 4090),
        ],
        **kwargs,
    )

    assert len(second) == 1
    assert second[0]["action"] == autofile.ACTION_COMMENTED
    assert second[0]["coordinator_issue"] == coord_issue
    assert second[0]["issue_numbers"] == [("quadraui", 4090)]
    assert len(gh.issues) == 1  # no second issue filed
    # Only the NEW incident is reported — #4512 review: 4003/4046 were
    # already reported by the first sweep and must not repeat.
    assert "quadraui#4090" in gh.comments[coord_issue][0]
    assert "quadraui#4003" not in gh.comments[coord_issue][0]
    assert "quadraui#4046" not in gh.comments[coord_issue][0]
    # The comment never re-queues — queuing only ever happens on a fresh file.
    assert queue.added == [("claude-coordinator", coord_issue)]


def test_a_group_with_nothing_new_reports_and_writes_nothing() -> None:
    """Every incident of this fingerprint was already reported — the
    SAME set of rows recurring on consecutive sweeps must not add another
    comment (#4512 review)."""
    gh, queue, rec, _alerter, kwargs = _harness()
    first = autofile.run_autofile_sweep(
        [_incident("quadraui", 4003), _incident("quadraui", 4046)], **kwargs
    )
    coord_issue = first[0]["coordinator_issue"]
    comments_before = len(gh.comments.get(coord_issue, []))
    decisions_before = len(rec.decisions)

    second = autofile.run_autofile_sweep(
        [_incident("quadraui", 4003), _incident("quadraui", 4046)], **kwargs
    )

    assert second == []
    assert len(gh.comments.get(coord_issue, [])) == comments_before
    assert len(rec.decisions) == decisions_before
    assert queue.added == [("claude-coordinator", coord_issue)]


# ── acceptance: #4565 dedup against an already-closed same-fingerprint issue ──


def test_closed_issue_fixed_before_streak_start_files_nothing() -> None:
    """The fix landed before this group's own earliest incident — the
    group is stale evidence of the already-fixed bug, not a live
    regression. No candidate is produced, but exactly one decision is
    logged naming the closed issue."""
    gh, queue, rec, _alerter, kwargs = _harness()
    kwargs["find_closed_match"] = lambda *_a, **_k: {"number": 4527, "fixed_at": 1_000.0}
    incidents = [
        _incident("quadraui", 4003, ts=2_000.0),
        _incident("quadraui", 4046, ts=2_100.0),
    ]

    results = autofile.run_autofile_sweep(incidents, **kwargs)

    assert results == []
    assert gh.issues == {}
    assert gh.comments == {}
    assert queue.added == []
    assert len(rec.decisions) == 1
    decision = rec.decisions[0]
    assert decision["action"] == autofile.ACTION_SKIPPED_ALREADY_FIXED
    assert decision["key"] == "claude-coordinator#4527"
    assert decision["cause"] == autofile.CAUSE_STALE_VERDICT
    assert decision["evidence"] == [autofile._incident_key(inc) for inc in incidents]


def test_closed_issue_fixed_before_streak_start_skip_is_dry_run_silent() -> None:
    """#4565 review nit: the skip branch's `dry_run=True` posture must
    match every other disposition in this module — no write, no decision,
    no result."""
    gh, queue, rec, _alerter, kwargs = _harness()
    kwargs["find_closed_match"] = lambda *_a, **_k: {"number": 4527, "fixed_at": 1_000.0}
    incidents = [
        _incident("quadraui", 4003, ts=2_000.0),
        _incident("quadraui", 4046, ts=2_100.0),
    ]

    results = autofile.run_autofile_sweep(incidents, dry_run=True, **kwargs)

    assert results == []
    assert gh.issues == {}
    assert gh.comments == {}
    assert queue.added == []
    assert rec.decisions == []


def test_closed_issue_fixed_after_streak_start_comments_even_when_latest_ts_is_recent() -> None:  # noqa: E501
    """#4565 review (blocking): a row that was ALREADY stuck before the fix
    merged, and is still being flagged on every sweep since, must NOT be
    silently skipped as stale evidence. The row's latest decision `ts` is
    long after the fix (it is still being observed right now) — the OLD
    code compared `fixed_at` against `ts`-as-proxy, which reads as "the
    fix predates the streak" for nearly every real row (a `ts` still being
    updated is always recent), so it took the silent
    `ACTION_SKIPPED_ALREADY_FIXED` branch instead of commenting, exactly
    the #4565 review's blocking finding. `streak_start` (the row's own
    earliest sweep, `500.0` here — well BEFORE `fixed_at`) is what now
    drives the comparison, so this correctly falls through to the comment
    path instead."""
    gh, queue, rec, _alerter, kwargs = _harness()
    kwargs["find_closed_match"] = lambda *_a, **_k: {"number": 4527, "fixed_at": 1_000.0}
    incidents = [
        _incident("quadraui", 4003, streak_start=500.0, ts=500.0),
        # Still being flagged sweep after sweep, long after the fix
        # landed — but the STREAK itself began before the fix.
        _incident("quadraui", 4046, streak_start=500.0, ts=5_000.0, streak=50),
    ]

    results = autofile.run_autofile_sweep(incidents, **kwargs)

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_COMMENTED
    assert results[0]["coordinator_issue"] == 4527
    assert gh.issues == {}  # no second issue filed — not enough post-fix sweeps yet
    assert queue.added == []
    assert not any(d["action"] == autofile.ACTION_SKIPPED_ALREADY_FIXED for d in rec.decisions)


def test_closed_issue_fixed_after_streak_started_comments_not_files() -> None:
    """The fix landed mid-streak, and the recurrence since then hasn't yet
    persisted for `post_fix_escalation_sweeps` incidents — a comment is
    posted on the closed issue instead of filing a second one."""
    gh, queue, _rec, _alerter, kwargs = _harness()
    kwargs["find_closed_match"] = lambda *_a, **_k: {"number": 4527, "fixed_at": 1_000.0}
    incidents = [
        _incident("quadraui", 4003, ts=500.0),
        _incident("quadraui", 4046, ts=600.0),
    ]

    results = autofile.run_autofile_sweep(incidents, **kwargs)

    assert len(results) == 1
    result = results[0]
    assert result["action"] == autofile.ACTION_COMMENTED
    assert result["coordinator_issue"] == 4527
    assert gh.issues == {}  # no second issue filed
    assert queue.added == []
    assert "quadraui#4003" in gh.comments[4527][0]
    assert "quadraui#4046" in gh.comments[4527][0]


def test_closed_issue_fixed_after_streak_persists_past_threshold_files_new() -> None:
    """The streak started BEFORE the fix landed (so it began as genuine
    evidence of the original bug), and a SINGLE row's own recurrence has
    now persisted `post_fix_escalation_sweeps` SWEEPS past the fix's own
    landing time — the fix reads as insufficient, so a fresh issue is
    filed rather than commenting forever on the one that's already closed.

    #4565 review (blocking): this must hold for ONE row stuck across many
    sweeps, not just several distinct rows — `post_fix_escalation_sweeps`
    counts sweeps (`streak_ts` entries past `fixed_at`), never rows, since
    a single stuck row never grows a second distinct row no matter how
    long it stays stuck.
    """
    gh, queue, _rec, _alerter, kwargs = _harness()
    kwargs["find_closed_match"] = lambda *_a, **_k: {"number": 4527, "fixed_at": 1_000.0}
    # A lone row whose own streak predates the fix (streak_start=100) and
    # has been observed on 40 sweeps since the fix landed at ts=1_000.
    pre_fix_sweeps = tuple(float(t) for t in range(100, 1_000, 100))  # 9 sweeps
    post_fix_sweeps = tuple(float(t) for t in range(1_050, 5_050, 100))  # 40 sweeps
    streak_ts = pre_fix_sweeps + post_fix_sweeps
    incidents = [
        _incident(
            "quadraui", 4046,
            streak_start=streak_ts[0], streak_ts=streak_ts,
            ts=streak_ts[-1], streak=len(streak_ts),
        ),
    ]

    results = autofile.run_autofile_sweep(
        incidents, post_fix_escalation_sweeps=3, escalation_streak_threshold=10, **kwargs
    )

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert results[0]["coordinator_issue"] != 4527
    assert len(gh.issues) == 1
    assert queue.added == [("claude-coordinator", results[0]["coordinator_issue"])]


def test_closed_issue_fixed_after_streak_below_sweep_threshold_keeps_commenting() -> None:
    """The mirror of the previous test: the SAME lone, long-lived row, but
    fewer sweeps have elapsed since the fix than `post_fix_escalation_
    sweeps` requires — still just a comment, never a second issue, however
    long the row's OVERALL streak (pre- and post-fix combined) has run."""
    gh, queue, _rec, _alerter, kwargs = _harness()
    kwargs["find_closed_match"] = lambda *_a, **_k: {"number": 4527, "fixed_at": 1_000.0}
    streak_ts = (100.0, 200.0, 1_100.0, 1_200.0)  # only 2 sweeps past fixed_at
    incidents = [
        _incident(
            "quadraui", 4046,
            streak_start=streak_ts[0], streak_ts=streak_ts,
            ts=streak_ts[-1], streak=50,
        ),
    ]

    results = autofile.run_autofile_sweep(
        incidents, post_fix_escalation_sweeps=3, escalation_streak_threshold=10, **kwargs
    )

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_COMMENTED
    assert results[0]["coordinator_issue"] == 4527
    assert gh.issues == {}
    assert queue.added == []


def test_no_closed_match_files_as_before() -> None:
    """No prior closed issue at all (the default for every other test in
    this module) — existing filing behaviour is unchanged."""
    gh, queue, _rec, _alerter, kwargs = _harness()
    incidents = [_incident("quadraui", 4003), _incident("quadraui", 4046)]

    results = autofile.run_autofile_sweep(incidents, **kwargs)

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert len(gh.issues) == 1
    assert queue.added == [("claude-coordinator", results[0]["coordinator_issue"])]


def test_link_incident_targets_the_rows_own_github_repo() -> None:
    """#4512 review: the "tracked as #N" comment belongs on the row's OWN
    repo, never on the coordinator repo the new issue itself lives in."""
    calls: list[tuple[str, int, int]] = []

    def _link(incident, *, github_repo, coordinator_issue):
        calls.append((github_repo, incident.issue, coordinator_issue))

    gh, _queue, _rec, _alerter, kwargs = _harness(link_incident=_link)
    kwargs["resolve_row_github_repo"] = lambda repo_name: f"acme/{repo_name}"

    results = autofile.run_autofile_sweep(
        [_incident("quadraui", 4003), _incident("quadraui", 4046)], **kwargs
    )

    coord_issue = results[0]["coordinator_issue"]
    assert calls == [
        ("acme/quadraui", 4003, coord_issue),
        ("acme/quadraui", 4046, coord_issue),
    ]
    # Never the coordinator repo's own slug.
    assert all(repo != "JDonaghy/code-coordinator" for repo, _issue, _ci in calls)


# ── acceptance: the daily cap holds; a non-allowlisted cause never files ────


def test_daily_cap_files_without_queuing_past_the_limit_and_alerts_once() -> None:
    gh, queue, rec, alerter, kwargs = _harness()
    incidents = [
        _incident("repoA", 1, detail="loc-a"),
        _incident("repoA", 2, detail="loc-a"),
        _incident("repoB", 1, detail="loc-b"),
        _incident("repoB", 2, detail="loc-b"),
        _incident("repoC", 1, cause=autofile.CAUSE_REFUSAL_PREDATES_RESCOPE, detail="loc-c"),
        _incident("repoC", 2, cause=autofile.CAUSE_REFUSAL_PREDATES_RESCOPE, detail="loc-c"),
    ]

    results = autofile.run_autofile_sweep(incidents, max_per_day=2, **kwargs)

    actions = Counter(r["action"] for r in results)
    assert actions[autofile.ACTION_FILED_AND_QUEUED] == 2
    assert actions[autofile.ACTION_FILED_NOT_QUEUED] == 1
    assert len(gh.issues) == 3  # every group is filed regardless of the cap
    assert len(queue.added) == 2  # only the first two are queued
    cap_alerts = [d for d in rec.decisions if d["action"] == autofile.ACTION_CAP_ALERT_SENT]
    assert len(cap_alerts) == 1  # alerted once, not once per over-cap filing
    # #4512 review: "alert once" must actually reach a real alert route,
    # not just a local decision-log row.
    assert len(alerter.sent) == 1


def test_non_allowlisted_cause_never_files() -> None:
    gh, queue, _rec, _alerter, kwargs = _harness()
    incidents = [
        _incident("repo", 1, cause="not-on-the-allowlist"),
        _incident("repo", 2, cause="not-on-the-allowlist"),
    ]

    results = autofile.run_autofile_sweep(incidents, **kwargs)

    assert results == []
    assert gh.issues == {}
    assert queue.added == []


# ── no `gh` call outside the existing coordinator GitHub seam ───────────────


def test_default_wiring_only_ever_calls_coord_github_ops(monkeypatch) -> None:
    from coord import github_ops

    calls: list[str] = []
    monkeypatch.setattr(
        github_ops, "search_issues",
        lambda *a, **k: calls.append("search_issues") or [],
    )
    monkeypatch.setattr(
        github_ops, "create_issue",
        lambda *a, **k: calls.append("create_issue") or {"number": 4242, "url": "x"},
    )
    monkeypatch.setattr(
        github_ops, "post_issue_comment",
        lambda *a, **k: calls.append("post_issue_comment"),
    )
    monkeypatch.setattr(
        "coord.board_doctor_permissions.sweep_drive_queue_add",
        lambda *a, **k: calls.append("sweep_drive_queue_add") or 4242,
    )
    monkeypatch.setattr(
        "coord.state.record_board_doctor_decision",
        lambda *a, **k: calls.append("record_board_doctor_decision"),
    )

    results = autofile.run_autofile_sweep(
        [_incident("quadraui", 1), _incident("quadraui", 2)],
        coordinator_repo="claude-coordinator",
        coordinator_github_repo="JDonaghy/code-coordinator",
        link_incident=lambda *_a, **_k: None,
        decisions_since=lambda _since: [],
    )

    assert results[0]["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert "search_issues" in calls
    assert "create_issue" in calls
    assert "sweep_drive_queue_add" in calls


def test_a_failed_authorization_never_files_and_is_recorded(monkeypatch) -> None:
    gh, queue, _rec, _alerter, kwargs = _harness()

    def _raise(_action: str) -> None:
        raise RuntimeError("not authorized")

    monkeypatch.setattr(
        "coord.board_doctor_permissions.authorize_sweep_action", _raise,
    )

    results = autofile.run_autofile_sweep(
        [_incident("quadraui", 1), _incident("quadraui", 2)], **kwargs
    )

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_FILE_FAILED
    assert gh.issues == {}
    assert queue.added == []


# ── dry-run never writes ────────────────────────────────────────────────


def test_dry_run_classifies_without_any_write() -> None:
    gh, queue, rec, _alerter, kwargs = _harness()

    results = autofile.run_autofile_sweep(
        [_incident("quadraui", 4003), _incident("quadraui", 4046)],
        dry_run=True,
        **kwargs,
    )

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_WOULD_FILE
    assert gh.issues == {}
    assert queue.added == []
    assert rec.decisions == []


# ── issue body shape ─────────────────────────────────────────────────────


def test_issue_body_carries_marker_table_and_acceptance() -> None:
    incidents = [_incident("quadraui", 4003), _incident("quadraui", 4046)]
    fp = autofile.fingerprint(incidents[0].cause, incidents[0].detail)

    body = autofile.build_issue_body(cause=incidents[0].cause, fp=fp, incidents=incidents)

    assert autofile.fingerprint_marker(fp) in body
    assert "## Incidents" in body
    assert "## Where to look" in body
    assert "## Acceptance" in body
    assert "quadraui#4003" in body and "quadraui#4046" in body


# ── coord.board_doctor's own collector/wiring layer ─────────────────────


def _decision(
    *, key: str, cause: str, action: str, count: int = 1, queue: str = "drive-queue",
) -> dict:
    return {
        "key": key, "cause": cause, "action": action, "count": count,
        "queue": queue, "recorded_at": "2026-12-30T00:00:00+00:00",
    }


def test_converged_noop_premise_refusal_is_not_a_coordinator_bug() -> None:
    """#4527: a `CAUSE_PREMISE_REFUSAL` row's `"converged-noop"` decision is
    the ordinary alert-tier backoff quiescence (already escalated, re-alert
    not due yet) — `policy_tier_of` never routes this cause to the auto
    tier, so this is never evidence of a dispatcher silently giving up.
    Must map to nothing, however long the row's own streak runs, or the
    doctor auto-files a false "recurring coordinator bug" for a terminal
    park that is working exactly as designed."""
    mapped = _coord_bug_cause_for_decision(
        _decision(
            key="quadraui#1", cause=queue_diagnose.CAUSE_PREMISE_REFUSAL,
            action="converged-noop",
        )
    )
    assert mapped is None


def test_ceiling_blocked_mergeable_maps_to_infra_death_cause() -> None:
    mapped = _coord_bug_cause_for_decision(
        _decision(key="quadraui#1", cause=CAUSE_CEILING_BLOCKED_MERGEABLE, action="alert")
    )
    assert mapped == autofile.CAUSE_CEILING_SPENT_BY_INFRA_DEATH


def test_rescope_requeued_premise_refusal_maps_to_refusal_predates_rescope() -> None:
    mapped = _coord_bug_cause_for_decision(
        _decision(
            key="quadraui#1", cause=queue_diagnose.CAUSE_PREMISE_REFUSAL,
            action=ACTION_RESCOPE_REQUEUED,
        )
    )
    assert mapped == autofile.CAUSE_REFUSAL_PREDATES_RESCOPE


def test_unknown_cause_maps_to_stuck_unclassifiable() -> None:
    """#4557: a row whose diagnosis keeps abstaining (``cause=unknown``)
    is evidence of a coordinator-side gap too, with no *action* gate —
    unlike the premise-refusal mapping above, every ``CAUSE_UNKNOWN``
    decision counts, however it was dispatched."""
    mapped = _coord_bug_cause_for_decision(
        _decision(key="quadraui#1", cause=queue_diagnose.CAUSE_UNKNOWN, action="alert")
    )
    assert mapped == autofile.CAUSE_STUCK_UNCLASSIFIABLE


def test_an_unrecognised_decision_shape_maps_to_nothing() -> None:
    assert _coord_bug_cause_for_decision(
        _decision(key="quadraui#1", cause="some-other-cause", action="alert")
    ) is None


def test_candidates_drops_decisions_whose_key_does_not_parse_as_repo_issue() -> None:
    incidents = coord_bug_autofile_candidates(
        [_decision(key="not-a-row-key", cause=queue_diagnose.CAUSE_TEST_STALE, action="alert")]
    )
    assert incidents == []


def test_candidates_dedupes_a_streaking_rows_repeat_decisions() -> None:
    """A row that escalated every sweep for a day (``count=1..37``) must
    collapse to ONE incident — the latest decision — not one per sweep
    (#4512 review: a `count=37` streak used to add dozens of near-
    duplicate lines for the same ``repo#issue``)."""
    decisions = [
        {
            "key": "quadraui#4003", "cause": queue_diagnose.CAUSE_TEST_STALE,
            "action": "alert", "count": n, "queue": "drive-queue",
            "recorded_at": f"2026-12-30T00:{n:02d}:00+00:00",
        }
        for n in range(1, 38)
    ]

    incidents = coord_bug_autofile_candidates(decisions)

    assert len(incidents) == 1
    assert incidents[0].streak == 37  # the LATEST decision's own count


def test_candidates_streak_start_is_the_runs_own_first_sweep_not_the_latest_ts() -> None:
    """#4565 review (blocking): `streak_start` must be the earliest sweep
    of the CURRENT unbroken run, not the latest decision's own `ts` — a
    row flagged on 37 consecutive sweeps has a `streak_start` at sweep 1,
    however long it has been stuck since."""
    decisions = [
        {
            "key": "quadraui#4003", "cause": queue_diagnose.CAUSE_TEST_STALE,
            "action": "alert", "count": n, "queue": "drive-queue",
            "recorded_at": f"2026-12-30T00:{n:02d}:00+00:00",
        }
        for n in range(1, 38)
    ]

    incidents = coord_bug_autofile_candidates(decisions)

    assert len(incidents) == 1
    incident = incidents[0]
    first_ts = incident.streak_ts[0]
    last_ts = incident.streak_ts[-1]
    assert incident.streak_start == first_ts
    assert incident.streak_start < incident.ts
    assert incident.ts == last_ts
    assert len(incident.streak_ts) == 37


def test_candidates_streak_start_resets_after_a_gap_in_the_count() -> None:
    """A streak that cleared and restarted inside the window (count drops
    back to 1 partway through) must NOT carry the earlier run's own start
    forward — only the unbroken run ending at the latest decision counts
    as the CURRENT streak."""
    decisions = [
        {
            "key": "quadraui#4003", "cause": queue_diagnose.CAUSE_TEST_STALE,
            "action": "alert", "count": n, "queue": "drive-queue",
            "recorded_at": f"2026-12-30T00:{n:02d}:00+00:00",
        }
        for n in range(1, 6)
    ] + [
        # The streak cleared (count resets to 1) and restarted later.
        {
            "key": "quadraui#4003", "cause": queue_diagnose.CAUSE_TEST_STALE,
            "action": "alert", "count": n, "queue": "drive-queue",
            "recorded_at": f"2026-12-30T01:{n:02d}:00+00:00",
        }
        for n in range(1, 4)
    ]

    incidents = coord_bug_autofile_candidates(decisions)

    assert len(incidents) == 1
    incident = incidents[0]
    assert incident.streak == 3  # the latest run's own count
    assert len(incident.streak_ts) == 3  # only the restarted run, not the first 5
    assert incident.streak_start > incident.streak_ts[0] - 1  # sanity: within the restart
    assert incident.streak_start == incident.streak_ts[0]


def test_candidates_builds_one_incident_per_recognised_decision() -> None:
    decisions = [
        _decision(
            key="quadraui#4003", cause=queue_diagnose.CAUSE_TEST_STALE,
            action="alert", count=5,
        ),
        _decision(key="quadraui#9", cause="unrelated", action="alert"),
    ]
    incidents = coord_bug_autofile_candidates(decisions)
    assert len(incidents) == 1
    incident = incidents[0]
    assert incident.repo == "quadraui"
    assert incident.issue == 4003
    assert incident.cause == autofile.CAUSE_STALE_VERDICT
    assert incident.streak == 5


def test_candidates_never_builds_an_incident_for_a_premise_refusal_backoff_streak() -> None:
    """#4527 regression: even a long `CAUSE_PREMISE_REFUSAL`/``"converged-
    noop"`` streak (a terminal park re-alerting on its own exponential
    backoff, not a dispatcher failure) must never become a coordinator-bug
    candidate, however many consecutive sweeps observe it."""
    decisions = [
        {
            "key": "quadraui#3997", "cause": queue_diagnose.CAUSE_PREMISE_REFUSAL,
            "action": "converged-noop", "count": n, "queue": "drive-queue",
            "recorded_at": f"2026-12-30T00:{n:02d}:00+00:00",
        }
        for n in range(1, 13)
    ]

    assert coord_bug_autofile_candidates(decisions) == []


def test_coordinator_repo_name_resolves_by_github_slug_suffix() -> None:
    config = Config(
        repos=[
            Repo(name="quadraui", github="acme/quadraui"),
            Repo(name="claude-coordinator", github="JDonaghy/code-coordinator"),
        ],
        machines=[],
    )
    assert _coordinator_repo_name(config) == "claude-coordinator"


def test_coordinator_repo_name_is_none_when_not_configured() -> None:
    config = Config(repos=[Repo(name="quadraui", github="acme/quadraui")], machines=[])
    assert _coordinator_repo_name(config) is None


def test_run_coord_bug_autofile_sweep_end_to_end(monkeypatch) -> None:
    config = Config(
        repos=[Repo(name="claude-coordinator", github="JDonaghy/code-coordinator")],
        machines=[],
        board_doctor=BoardDoctorConfig(),
    )
    decisions = [
        _decision(
            key="quadraui#4003", cause=queue_diagnose.CAUSE_PREMISE_REFUSAL,
            action=ACTION_RESCOPE_REQUEUED,
        ),
        _decision(
            key="quadraui#4046", cause=queue_diagnose.CAUSE_PREMISE_REFUSAL,
            action=ACTION_RESCOPE_REQUEUED,
        ),
    ]

    gh = FakeGithub()
    queue = FakeQueue()
    rec = FakeRecorder()
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_search_candidates", gh.search_candidates,
    )
    monkeypatch.setattr("coord.board_doctor_autofile._default_get_issue", gh.get_issue)
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_create_issue", gh.create_issue,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_post_comment", gh.post_comment,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_drive_queue_add", queue.add,
    )
    monkeypatch.setattr("coord.board_doctor_autofile._default_record", rec.record)
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_decisions_since", rec.decisions_since,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_link_incident", lambda *a, **k: None,
    )

    results = run_coord_bug_autofile_sweep(config=config, decisions=decisions)

    assert len(results) == 1
    assert results[0]["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert len(gh.issues) == 1
    assert len(queue.added) == 1


def test_run_coord_bug_autofile_sweep_files_one_issue_for_a_persistent_unknown_streak(
    monkeypatch,
) -> None:
    """#4557: a row that logged ``cause=unknown`` for many consecutive
    sweeps — past the ladder's top — must produce exactly ONE filed issue,
    never one per sweep, even though every sweep in the window recorded
    its own decision row."""
    config = Config(
        repos=[Repo(name="claude-coordinator", github="JDonaghy/code-coordinator")],
        machines=[],
        board_doctor=BoardDoctorConfig(),
    )
    decisions = [
        _decision(
            key="quadraui#4003", cause=queue_diagnose.CAUSE_UNKNOWN,
            action="investigate-deferred", count=n,
        )
        for n in range(1, 13)
    ]

    gh = FakeGithub()
    queue = FakeQueue()
    rec = FakeRecorder()
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_search_candidates", gh.search_candidates,
    )
    monkeypatch.setattr("coord.board_doctor_autofile._default_get_issue", gh.get_issue)
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_create_issue", gh.create_issue,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_post_comment", gh.post_comment,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_drive_queue_add", queue.add,
    )
    monkeypatch.setattr("coord.board_doctor_autofile._default_record", rec.record)
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_decisions_since", rec.decisions_since,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_link_incident", lambda *a, **k: None,
    )

    results = run_coord_bug_autofile_sweep(config=config, decisions=decisions)

    assert len(results) == 1
    assert results[0]["cause"] == autofile.CAUSE_STUCK_UNCLASSIFIABLE
    assert results[0]["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert results[0]["issue_numbers"] == [("quadraui", 4003)]
    assert len(gh.issues) == 1
    assert len(queue.added) == 1


def test_run_coord_bug_autofile_sweep_files_nothing_below_the_streak(
    monkeypatch,
) -> None:
    """#4557 review: the gate must be able to FAIL too — a single row that
    has only just started abstaining (``count`` well below the ladder's
    top) must file nothing at all, the same way any other single-row,
    below-threshold incident would."""
    config = Config(
        repos=[Repo(name="claude-coordinator", github="JDonaghy/code-coordinator")],
        machines=[],
        board_doctor=BoardDoctorConfig(),
    )
    decisions = [
        _decision(
            key="quadraui#4003", cause=queue_diagnose.CAUSE_UNKNOWN,
            action="investigate-deferred", count=2,
        ),
    ]

    gh = FakeGithub()
    queue = FakeQueue()
    rec = FakeRecorder()
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_search_candidates", gh.search_candidates,
    )
    monkeypatch.setattr("coord.board_doctor_autofile._default_get_issue", gh.get_issue)
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_create_issue", gh.create_issue,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_post_comment", gh.post_comment,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_drive_queue_add", queue.add,
    )
    monkeypatch.setattr("coord.board_doctor_autofile._default_record", rec.record)
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_decisions_since", rec.decisions_since,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_reported_keys", rec.reported_keys,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_link_incident", lambda *a, **k: None,
    )

    results = run_coord_bug_autofile_sweep(config=config, decisions=decisions)

    assert results == []
    assert gh.issues == {}
    assert queue.added == []


def test_run_coord_bug_autofile_sweep_never_re_files_a_second_sweep(
    monkeypatch,
) -> None:
    """#4557 review: "never one per sweep" must hold across two SEPARATE
    sweep calls, not just within one call's own dedup-by-fingerprint — the
    second sweep must see the issue the first one filed (through the same
    search/``reported_keys`` fakes a real sweep would use) and comment,
    never file a second issue."""
    config = Config(
        repos=[Repo(name="claude-coordinator", github="JDonaghy/code-coordinator")],
        machines=[],
        board_doctor=BoardDoctorConfig(),
    )

    gh = FakeGithub()
    queue = FakeQueue()
    rec = FakeRecorder()
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_search_candidates", gh.search_candidates,
    )
    monkeypatch.setattr("coord.board_doctor_autofile._default_get_issue", gh.get_issue)
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_create_issue", gh.create_issue,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_post_comment", gh.post_comment,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_drive_queue_add", queue.add,
    )
    monkeypatch.setattr("coord.board_doctor_autofile._default_record", rec.record)
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_decisions_since", rec.decisions_since,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_reported_keys", rec.reported_keys,
    )
    monkeypatch.setattr(
        "coord.board_doctor_autofile._default_link_incident", lambda *a, **k: None,
    )

    first_decisions = [
        _decision(
            key="quadraui#4003", cause=queue_diagnose.CAUSE_UNKNOWN,
            action="investigate-deferred", count=n,
        )
        for n in range(1, 13)
    ]
    first = run_coord_bug_autofile_sweep(config=config, decisions=first_decisions)
    assert len(first) == 1
    assert first[0]["action"] == autofile.ACTION_FILED_AND_QUEUED
    assert len(gh.issues) == 1

    # The same row, one sweep later — a fresh decision (distinct
    # `recorded_at`, so it is a genuinely NEW incident, not the same one
    # already reported) still past the threshold.
    second_decisions = first_decisions + [
        {
            "key": "quadraui#4003", "cause": queue_diagnose.CAUSE_UNKNOWN,
            "action": "investigate-deferred", "count": 13, "queue": "drive-queue",
            "recorded_at": "2026-12-30T01:00:00+00:00",
        },
    ]
    second = run_coord_bug_autofile_sweep(config=config, decisions=second_decisions)

    assert len(second) == 1
    assert second[0]["action"] == autofile.ACTION_COMMENTED
    assert second[0]["coordinator_issue"] == first[0]["coordinator_issue"]
    assert len(gh.issues) == 1  # still no second issue filed


def test_run_coord_bug_autofile_sweep_disabled_by_config() -> None:
    config = Config(
        repos=[Repo(name="claude-coordinator", github="JDonaghy/code-coordinator")],
        machines=[],
        board_doctor=BoardDoctorConfig(auto_file=BoardDoctorConfig().auto_file),
    )
    config.board_doctor.auto_file.enabled = False
    decisions = [
        _decision(
            key="quadraui#4003", cause=queue_diagnose.CAUSE_PREMISE_REFUSAL,
            action=ACTION_RESCOPE_REQUEUED,
        ),
    ]

    assert run_coord_bug_autofile_sweep(config=config, decisions=decisions) == []
