"""#4284 slice 4 (#4288) — "don't merge the unverified native check".

Covers the four pieces this slice adds:

* ``coord.models.NATIVE_EVIDENCE_PARK_MARKER``/``is_native_evidence_park_
  reason`` — the SAME sibling shape as ``POLICY_REFUSAL_MARKER``/
  ``PREMISE_REFUSAL_MARKER``/``NEEDS_DECOMPOSITION_MARKER``/
  ``UPSTREAM_GAP_PARK_MARKER``.
* ``coord.review.is_native_evidence_missing_mechanical_verdict`` — the one
  predicate that tells a #4287 mechanically-recorded "native evidence
  missing" verdict apart from an ordinary reviewer finding, so
  ``coord/drive.py`` never re-derives the mechanical check itself.
* ``coord.drive._decide_review``'s routing branch: a worker fix round is
  never dispatched for this finding, and the drive always parks durably
  with ``NATIVE_EVIDENCE_PARK_MARKER`` — with different human-facing
  remediation text depending on whether a capability-matched machine
  exists somewhere or not — never a bare WAIT (nothing yet dispatches the
  #4286 evidence leg automatically or re-checks it on the next poll, so a
  WAIT would loop silently until the drive deadline) and never a merge.
* ``coord.drive_queue``'s parked pre-pass recognising the marker so a
  parked row never silently resumes to ``waiting``.

Reuses ``tests/test_drive.py``'s ``FakeVerifier``/``step``/``work_tested``/
``requested_changes`` helpers directly — the same sibling-module pattern
``tests/test_drive_mechanic_edge.py`` already uses — rather than inlining
yet another copy of ``IssueState`` construction into this (separately
scoped) file.
"""

from __future__ import annotations

import coord.dispatch as dispatch_mod
import coord.drive as drive_mod
import coord.state as state_mod
from coord.drive import EXIT_TERMINAL_FAILURE, RUN
from coord.drive_queue import (
    STATE_PARKED,
    STATE_RUNNING,
    BoardView,
    IssueFacts,
    QueueEntry,
    entry_key,
    plan_tick,
)
from coord.models import NATIVE_EVIDENCE_PARK_MARKER, is_native_evidence_park_reason
from coord.review import (
    NATIVE_EVIDENCE_MISSING_VERDICT_LABEL,
    is_native_evidence_missing_mechanical_verdict,
)
from tests.test_drive import requested_changes, step

REPO = "quadrapost"

_MISSING_REASON = (
    f"{NATIVE_EVIDENCE_MISSING_VERDICT_LABEL}: "
    "(no native-evidence comment with a window capture)"
)


# ═══════════════════════════════════════════════════════════════════════════
# coord.models — the park marker
# ═══════════════════════════════════════════════════════════════════════════


def test_native_evidence_park_marker_round_trips():
    reason = (
        "review requested changes because native evidence is missing — "
        f"no capability-matched machine is available {NATIVE_EVIDENCE_PARK_MARKER}"
    )
    assert is_native_evidence_park_reason(reason)


def test_native_evidence_park_marker_absent_for_other_reasons():
    assert not is_native_evidence_park_reason("blocked: merge conflict")
    assert not is_native_evidence_park_reason("")
    assert not is_native_evidence_park_reason(None)


# ═══════════════════════════════════════════════════════════════════════════
# coord.review — the mechanical-verdict predicate
# ═══════════════════════════════════════════════════════════════════════════


def test_is_native_evidence_missing_mechanical_verdict_true_for_the_real_shape():
    assert is_native_evidence_missing_mechanical_verdict("mechanical", _MISSING_REASON)


def test_is_native_evidence_missing_mechanical_verdict_false_for_other_mechanical_kinds():
    """A DIFFERENT #3180/#3674 mechanical short-circuit (sealed path,
    coordinator doc, ...) must never be mistaken for this one — each
    routes to a different remedy."""
    assert not is_native_evidence_missing_mechanical_verdict(
        "mechanical", "sealed path(s) violated: tests/acceptance/x.py"
    )


def test_is_native_evidence_missing_mechanical_verdict_false_for_an_ordinary_reviewer_finding():
    """A real reviewer's own request-changes verdict — verdict_source is
    never "mechanical" — must not match even if its prose happens to
    mention native evidence; only the #4287 short-circuit sets this
    specific (source, reason) pair."""
    assert not is_native_evidence_missing_mechanical_verdict(None, _MISSING_REASON)
    assert not is_native_evidence_missing_mechanical_verdict("agent", _MISSING_REASON)
    assert not is_native_evidence_missing_mechanical_verdict("mechanical", None)
    assert not is_native_evidence_missing_mechanical_verdict("mechanical", "")


# ═══════════════════════════════════════════════════════════════════════════
# coord.drive._decide_review — route or park, never an ordinary fix round
# ═══════════════════════════════════════════════════════════════════════════


def _patch_native_routing(monkeypatch, *, routed_machine):
    """Stub the three live reads `_any_native_evidence_host_available`
    makes — `build_board()`/`_load_config_for_drive()` need only return
    SOMETHING (their return values are opaque pass-throughs to the stubbed
    `route_native_evidence_host` below, never inspected), and
    `route_native_evidence_host` itself is the one answer under test."""
    monkeypatch.setattr(state_mod, "build_board", lambda: object())
    monkeypatch.setattr(drive_mod, "_load_config_for_drive", lambda path: object())
    monkeypatch.setattr(
        dispatch_mod,
        "route_native_evidence_host",
        lambda **kwargs: routed_machine,
    )


def _native_evidence_missing_state(**kw):
    base = dict(
        review_verdict_source="mechanical",
        review_verdict_source_reason=_MISSING_REASON,
    )
    base.update(kw)
    return requested_changes(**base)


def test_native_evidence_missing_with_a_capable_host_parks_never_merges(monkeypatch):
    """Never a `coord fix` dispatch for this finding — a worker sandbox has
    no display, so it can only reproduce the identical mechanical verdict.
    A capable host exists somewhere, but nothing in coord/ dispatches the
    #4286 evidence leg automatically yet, and nothing re-checks a later
    evidence comment on the next poll — so a bare WAIT here would loop
    silently until the drive deadline (#4288 review). This dies with the
    park marker, exactly like the no-host case below, just with different
    human-facing remediation text."""
    _patch_native_routing(monkeypatch, routed_machine="macmini")
    action = step(_native_evidence_missing_state())
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert NATIVE_EVIDENCE_PARK_MARKER in action.message
    assert "native evidence" in action.message
    assert "#4284" in action.message
    assert action.command == ()


def test_native_evidence_missing_with_no_capable_host_parks_and_never_merges(monkeypatch):
    """No capability-matched machine anywhere — #4284's "never merge the
    unverified native check" dies with the park marker embedded, exactly
    like `POLICY_REFUSAL_MARKER`/`PREMISE_REFUSAL_MARKER`/
    `NEEDS_DECOMPOSITION_MARKER`, rather than merging or looping on a fix
    round forever."""
    _patch_native_routing(monkeypatch, routed_machine=None)
    action = step(_native_evidence_missing_state())
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert NATIVE_EVIDENCE_PARK_MARKER in action.message
    assert action.command == ()


def test_native_evidence_missing_checks_every_known_backend_before_parking(monkeypatch):
    """A capable host for the LAST backend tried (in `sorted()` order) must
    still be found — `_any_native_evidence_host_available` tries every
    known native-UI capability, not just the first. Routing "windows" (the
    last of `sorted(KNOWN_BACKEND_CAPABILITIES)` == ["gtk", "macos",
    "windows"]) means a loop that stopped after the first backend would
    wrongly report no host available."""
    calls: list[str] = []

    def fake_route(*, capability, **kwargs):
        calls.append(capability)
        return "winbox" if capability == "windows" else None

    monkeypatch.setattr(state_mod, "build_board", lambda: object())
    monkeypatch.setattr(drive_mod, "_load_config_for_drive", lambda path: object())
    monkeypatch.setattr(dispatch_mod, "route_native_evidence_host", fake_route)

    action = step(_native_evidence_missing_state())
    assert action.is_exit
    assert NATIVE_EVIDENCE_PARK_MARKER in action.message
    assert calls == ["gtk", "macos", "windows"]  # every backend tried, in order


def test_native_evidence_missing_fails_open_on_a_board_read_failure(monkeypatch):
    """A transient board/config read failure must never be mistaken for
    "no host exists" — that would claim the stronger, unbacked "no host
    anywhere" remediation text. It fails open to the "host available"
    park message, never to a merge either way."""

    def boom():
        raise RuntimeError("daemon unreachable")

    monkeypatch.setattr(state_mod, "build_board", boom)
    action = step(_native_evidence_missing_state())
    assert action.is_exit
    assert action.exit_code == EXIT_TERMINAL_FAILURE
    assert NATIVE_EVIDENCE_PARK_MARKER in action.message


def test_an_ordinary_request_changes_verdict_still_dispatches_a_fix():
    """Regression guard: a REAL reviewer's own request-changes verdict
    (verdict_source unset — the overwhelming majority) must fall through
    to the ordinary `coord fix` dispatch exactly as before this slice."""
    action = step(requested_changes())
    assert action.kind == RUN
    assert action.command == ("fix", "r1")


# ═══════════════════════════════════════════════════════════════════════════
# coord.drive_queue — the parked pre-pass never silently resumes this park
# ═══════════════════════════════════════════════════════════════════════════

NATIVE_EVIDENCE_PARK_REASON = (
    "drive exited for quadrapost#37 (exit_code=1): review requested changes "
    "because native evidence is missing, and no capability-matched machine "
    f"is available for ANY native backend right now {NATIVE_EVIDENCE_PARK_MARKER}"
)


def _entry(issue: int, **kw) -> QueueEntry:
    base: dict = {"repo": REPO, "issue": issue, "position": issue}
    base.update(kw)
    return QueueEntry(**base)


def _board(*, merged: tuple[int, ...] = ()) -> BoardView:
    facts = {
        entry_key(REPO, issue): IssueFacts(known=True, merged=True)
        for issue in merged
    }
    return BoardView(issues=facts)


def test_a_needs_native_evidence_leg_parks_without_spending_an_attempt():
    entries = [_entry(37, state=STATE_RUNNING, attempts=0)]
    plan = plan_tick(
        entries, _board(), capacity=1,
        exit_reasons={entry_key(REPO, 37): NATIVE_EVIDENCE_PARK_REASON},
    )
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "parked"
    assert reconcile.updates["state"] == STATE_PARKED
    assert "attempts" not in reconcile.updates
    assert plan.launch is None
    assert NATIVE_EVIDENCE_PARK_REASON in reconcile.updates["last_reason"]


def test_a_parked_native_evidence_leg_does_not_auto_resume_next_tick():
    """Without the #4288 pre-pass check this reads exactly like a cleared
    CI park and would flip back to `waiting` with `attempts` reset,
    relaunching a worker straight into a fix round that sandbox can never
    satisfy — reproducing the identical mechanical verdict every tick."""
    entries = [
        _entry(37, state="parked", attempts=0, last_reason=NATIVE_EVIDENCE_PARK_REASON)
    ]
    plan = plan_tick(entries, _board(), capacity=1)
    assert plan.reconciles == ()  # left alone — still parked
    assert plan.launch is None


def test_a_parked_native_evidence_leg_still_reconciles_to_done_if_it_lands_by_hand():
    """A human dispatching the capture by hand and merging out of band must
    not leave the entry parked forever — the #2055 landed-check still
    applies on top of #4288, same as every other park shape."""
    entries = [
        _entry(37, state="parked", attempts=0, last_reason=NATIVE_EVIDENCE_PARK_REASON)
    ]
    plan = plan_tick(entries, _board(merged=(37,)), capacity=1)
    reconcile = plan.reconciles[0]
    assert reconcile.outcome == "done"
