"""`coord release propagate --drain` counts honestly.

`_run_drain` (`coord/commands/release.py`) must never report "every host
reached the target" while a host is paused or unreachable. Two hosts sit
outside `_drain_remaining_hosts`'s cordon bookkeeping entirely:

* a host `release_verify.gather` cannot reach at all is never cordoned the
  FIRST time that happens — an unreadable version is never proof of drift
  (`release_cordon.classify_hosts`) — so it is invisible to
  `_drain_remaining_hosts` even though its version was never confirmed;
* a host an operator paused (`coord pause`) IS cordoned like any other
  behind host, but another poll will never un-pause it, so waiting the full
  `--give-up-after` window on it alone buys nothing.

`rp.record_skip_reasons`/`rp.render_drain_outcome` close both: they read
THIS attempt's own lanes directly, independent of the cordon bucket, and
turn "nothing left behind" into an honest "R/M hosts reached; skipped: ..."
whenever a host is still outstanding. This module tests that two ways — the
pure classification helpers in `coord/release_propagate.py` directly (a
"fake fleet" needs nothing but a few dict literals), and `_run_drain` itself
driven with a stubbed `release_propagate.callback`, the same style
`tests/test_cli_release_propagate.py`'s other `_run_drain` regression tests
already use for exactly this function.
"""

from __future__ import annotations

import pytest

from coord import release_propagate as rp
from coord.commands import release as release_cmd


# ── pure helpers (`coord/release_propagate.py`) ───────────────────────────


def test_lane_skip_reason_recognises_a_paused_host():
    lane = {
        "lane": "-", "host": "macmini", "ok": None,
        "detail": "deferred — machine paused: macmini (explicit coord pause)",
    }
    assert rp.lane_skip_reason(lane) == "paused"


def test_lane_skip_reason_recognises_an_unreachable_host():
    lane = {"lane": "-", "host": "macmini", "ok": False, "detail": "unreachable: timed out"}
    assert rp.lane_skip_reason(lane) == "unreachable"


@pytest.mark.parametrize(
    "detail",
    [
        "already on v0.5.914",
        "deferred — live headless assignment: dellserver#42",
        "would roll (behind target)",
        "",
    ],
)
def test_lane_skip_reason_ignores_everything_else(detail):
    """A host busy for a reason that resolves on its own (a live assignment,
    an interactive session) must not be classified as a permanent skip —
    only an explicit pause or an outright-unreachable host are."""
    assert rp.lane_skip_reason({"lane": "-", "host": "h1", "ok": None, "detail": detail}) is None


def test_record_skip_reasons_reads_every_flagged_host_off_the_lanes():
    record = rp.PropagationRecord(
        started_at=0.0,
        lanes=[
            {"lane": "-", "host": "h1", "ok": None, "detail": "already on v0.5.914"},
            {"lane": "-", "host": "macmini", "ok": None,
             "detail": "deferred — machine paused: macmini (explicit coord pause)"},
            {"lane": "-", "host": "dell64", "ok": False, "detail": "unreachable: timed out"},
        ],
    )
    assert rp.record_skip_reasons(record) == {"macmini": "paused", "dell64": "unreachable"}


def test_lane_hosts_is_the_union_of_every_lane_host():
    record = rp.PropagationRecord(
        started_at=0.0,
        lanes=[
            {"lane": "-", "host": "h1", "ok": None, "detail": "already on v0.5.914"},
            {"lane": "python", "host": "h2", "ok": True, "detail": "rolled"},
            {"lane": "tui", "host": "h2", "ok": True, "detail": "rolled"},
        ],
    )
    assert rp.lane_hosts(record) == {"h1", "h2"}


def test_render_drain_outcome_unchanged_message_with_nothing_skipped():
    assert (
        rp.render_drain_outcome(total_hosts=4, skipped={}, attempt=3)
        == "[drain] every host reached the target after 3 attempt(s)"
    )


def test_render_drain_outcome_names_every_skip_honestly():
    msg = rp.render_drain_outcome(
        total_hosts=4, skipped={"macmini": "paused"}, attempt=1,
    )
    assert msg == "[drain] 3/4 hosts reached the target; skipped: macmini (paused)"


def test_render_drain_outcome_sorts_multiple_skips():
    msg = rp.render_drain_outcome(
        total_hosts=4, skipped={"macmini": "paused", "dell64": "unreachable"}, attempt=1,
    )
    assert "dell64 (unreachable)" in msg
    assert "macmini (paused)" in msg
    assert msg.index("dell64") < msg.index("macmini")


# ── `_run_drain`, fake-fleet style ────────────────────────────────────────


def _lane(host: str, detail: str, *, ok: bool | None = None) -> dict:
    return {"lane": "-", "host": host, "ok": ok, "detail": detail}


def test_drain_reports_a_paused_host_as_skipped_right_away(monkeypatch, capsys):
    """3 of 4 hosts are current; `macmini` is explicitly paused. Polling
    again cannot change that, so `_run_drain` must say so on attempt 1 —
    never silently spend the (deliberately generous) `--give-up-after`
    window on a host an operator told it to leave alone."""

    def _fake_attempt(**kwargs):
        record = rp.PropagationRecord(
            started_at=0.0, target_version="0.5.914", status=rp.STATUS_DEFERRED,
            lanes=[
                _lane("dellserver", "already on v0.5.914"),
                _lane("precision", "already on v0.5.914"),
                _lane("elitebook", "already on v0.5.914"),
                _lane("macmini", "deferred — machine paused: macmini (explicit coord pause)"),
            ],
            cordons={
                "cordoned": ["macmini"], "uncordoned": [],
                "stuck_in_cooldown": [], "collateral_spared": [], "unknown": [],
            },
        )
        exc = SystemExit(0)
        exc.record = record
        raise exc

    monkeypatch.setattr(release_cmd.release_propagate, "callback", _fake_attempt)
    slept: list[float] = []
    monkeypatch.setattr(release_cmd, "_sleep", lambda s: slept.append(s))

    with pytest.raises(SystemExit) as exc_info:
        release_cmd._run_drain(
            deadline_seconds=3600.0, poll_seconds=15.0, do_cordon=True, as_json=False,
        )
    out = capsys.readouterr()
    assert exc_info.value.code == rp.DRAIN_PARTIAL_EXIT_CODE
    assert exc_info.value.code != 0
    assert not slept, "a pure-pause outcome must not wait for another poll"
    combined = out.out + out.err
    assert "3/4 hosts reached the target" in combined
    assert "skipped: macmini (paused)" in combined
    assert "every host reached the target" not in combined


def test_drain_reports_an_unreachable_host_as_skipped_not_converged(monkeypatch, capsys):
    """Same fleet, but `macmini` timed out instead of being paused — never
    cordoned on this (first) attempt, since an unreadable version is never
    proof of drift, so `_drain_remaining_hosts` alone reads `remaining` as
    empty and `record_skip_reasons` is the only thing that still names it.
    `--give-up-after` still gets the full window (unlike a pause, the next
    poll might actually reach it) — set to 0 here so the test doesn't need
    to sleep for real."""

    def _fake_attempt(**kwargs):
        record = rp.PropagationRecord(
            started_at=0.0, target_version="0.5.914", status=rp.STATUS_DEFERRED,
            lanes=[
                _lane("dellserver", "already on v0.5.914"),
                _lane("precision", "already on v0.5.914"),
                _lane("elitebook", "already on v0.5.914"),
                _lane("macmini", "unreachable: timed out", ok=False),
            ],
            cordons={
                "cordoned": [], "uncordoned": [],
                "stuck_in_cooldown": [], "collateral_spared": [], "unknown": [],
            },
        )
        exc = SystemExit(0)
        exc.record = record
        raise exc

    monkeypatch.setattr(release_cmd.release_propagate, "callback", _fake_attempt)
    slept: list[float] = []
    monkeypatch.setattr(release_cmd, "_sleep", lambda s: slept.append(s))

    with pytest.raises(SystemExit) as exc_info:
        release_cmd._run_drain(
            deadline_seconds=0.0, poll_seconds=1.0, do_cordon=True, as_json=False,
        )
    out = capsys.readouterr()
    assert exc_info.value.code != 0
    assert slept, "unreachable must still get a real retry before giving up"
    combined = out.out + out.err
    assert "3/4 hosts reached the target" in combined
    assert "skipped: macmini (unreachable)" in combined
    assert "every host reached the target" not in combined


def test_drain_all_hosts_reached_keeps_todays_message_and_exit_0(monkeypatch, capsys):
    """No skips at all — the plain convergence message and exit 0."""

    def _fake_attempt(**kwargs):
        record = rp.PropagationRecord(
            started_at=0.0, target_version="0.5.914", status=rp.STATUS_VERIFIED,
            lanes=[
                _lane("dellserver", "already on v0.5.914"),
                _lane("precision", "already on v0.5.914"),
                _lane("elitebook", "already on v0.5.914"),
                _lane("macmini", "already on v0.5.914"),
            ],
            cordons={
                "cordoned": [], "uncordoned": [],
                "stuck_in_cooldown": [], "collateral_spared": [], "unknown": [],
            },
        )
        exc = SystemExit(0)
        exc.record = record
        raise exc

    monkeypatch.setattr(release_cmd.release_propagate, "callback", _fake_attempt)
    monkeypatch.setattr(release_cmd, "_sleep", lambda s: pytest.fail("must not poll again"))

    with pytest.raises(SystemExit) as exc_info:
        release_cmd._run_drain(
            deadline_seconds=60.0, poll_seconds=1.0, do_cordon=True, as_json=False,
        )
    out = capsys.readouterr()
    assert exc_info.value.code == 0
    assert "every host reached the target after 1 attempt(s)" in out.out
