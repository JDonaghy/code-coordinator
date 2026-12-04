"""#4301: a low-load #3182 fan-out smoke timeout must never spend a fix
round on a branch with nothing to fix.

quadraui#3193 (PR#3219) and quadraui#3227 (PR#3230) each had their macOS
fan-out leg alone time out at a LOW host load while every sibling leg (and
PR CI) stayed green — the stage legitimately runs ~18 minutes, past the
configured smoke timeout, on a cold or partly warm target. Before this,
`coord.smoke.finalize_smoke_fanout` folded that leg's own "failed" verdict
straight into the aggregate, `coord.drive._decide_test`'s #4130 infra-retry
tier exhausted its SAME-timeout retry budget (every retry also timed out —
a structural mismatch, not a transient blip), and the row fell through to
an ordinary `coord fix` round against code that was never actually broken,
twice in one night, each time blocking every downstream quadraui row behind
the #2972 fix-round ceiling.
"""

from __future__ import annotations

import pytest

from coord import state
from coord.board_doctor import (
    CAUSE_SMOKE_TIMEOUT_GREEN,
    SMOKE_TIMEOUT_GREEN_ACTION_EVIDENCE,
    StuckRow,
    _reclassify_smoke_timeout_green,
    _resolve_smoke_timeout_green_evidence,
)
from coord.config import Config, SmokeRule, SmokeTestsConfig
from coord.models import Assignment, Board, Machine, Repo
from coord.smoke import (
    SMOKE_TIMEOUT_RETRY_MULTIPLIER,
    _capability_matched_machines,
    _dispatch_smoke_fanout,
    finalize_smoke_fanout,
    infra_timeout_leg,
    low_load_timeout_leg,
    partition_capability_requirements,
    smoke_timeout_green_cause,
    smoke_timeout_retried_capability_sets,
    smoke_timeout_retry_marker,
)

# ── low_load_timeout_leg: the pure load-magnitude classifier ───────────────


def test_low_load_timeout_leg_recognizes_a_load_below_one_per_core() -> None:
    # quadraui#3227/PR#3230's own figures: 5.46 across 8 cores.
    reason = "headless smoke: timed out, exit=-1 (host load at kill: 1m=5.46, cores=8)"
    assert low_load_timeout_leg(reason) == (5.46, 8)


def test_low_load_timeout_leg_returns_none_at_or_above_one_per_core() -> None:
    reason = "headless smoke: timed out, exit=-1 (host load at kill: 1m=8.0, cores=8)"
    assert low_load_timeout_leg(reason) is None


def test_low_load_timeout_leg_returns_none_for_a_high_load_timeout() -> None:
    # A busy host — load >= roughly 2x cores — must fall through to
    # #4130's existing, unscoped handling untouched.
    reason = "headless smoke: timed out, exit=-1 (host load at kill: 1m=20.00, cores=8)"
    assert low_load_timeout_leg(reason) is None


def test_low_load_timeout_leg_returns_none_for_unknown_load() -> None:
    reason = "headless smoke: timed out, exit=-1 (host load at kill: unknown)"
    assert low_load_timeout_leg(reason) is None


def test_low_load_timeout_leg_returns_none_for_a_genuine_failure() -> None:
    assert low_load_timeout_leg("2 Win32 unit tests regressed") is None


def test_low_load_timeout_leg_returns_none_for_no_reason() -> None:
    assert low_load_timeout_leg(None) is None


# ── infra_timeout_leg: #4321's output-aware classifier ─────────────────────

#: quadraui#3241's own figures: 1m=9.62, cores=8 — 1.2x cores, which
#: `low_load_timeout_leg` already refuses (load >= 1x cores) but which
#: `infra_timeout_leg` can still grant from the leg's own log.
SATURATED_LOAD_REASON = (
    "headless smoke: timed out, exit=-1 (host load at kill: 1m=9.62, cores=8)"
)
#: 3x cores — above `infra_timeout_leg`'s own generous
#: (`INFRA_TIMEOUT_LOAD_CEILING_MULTIPLIER`) ceiling.
VERY_HIGH_LOAD_REASON = (
    "headless smoke: timed out, exit=-1 (host load at kill: 1m=24.00, cores=8)"
)
NO_VERDICT_LOG = (
    "running 42 tests\n"
    "test foo::bar ... ok\n"
    "(killed by the smoke timeout before any stage finished)\n"
)
FAILED_STAGE_LOG = (
    "running 42 tests\n"
    "test foo::bar ... FAILED\n"
    "test result: FAILED. 41 passed; 1 failed\n"
    "FAILED STAGES (stage order, first is likely root): cargo test\n"
)


def test_infra_timeout_leg_grants_a_saturated_load_with_no_printed_verdict() -> None:
    assert infra_timeout_leg(SATURATED_LOAD_REASON, NO_VERDICT_LOG) == (9.62, 8)


def test_infra_timeout_leg_refuses_a_printed_stage_failure() -> None:
    # Same load the previous test grants at — a REPORTED failure before the
    # kill must never be waved through as infra just because load was low.
    assert infra_timeout_leg(SATURATED_LOAD_REASON, FAILED_STAGE_LOG) is None


def test_infra_timeout_leg_keeps_todays_behaviour_above_the_generous_ceiling() -> None:
    # 3x cores, even with a clean no-verdict log: #4130's existing handling,
    # untouched.
    assert infra_timeout_leg(VERY_HIGH_LOAD_REASON, NO_VERDICT_LOG) is None


def test_infra_timeout_leg_degrades_to_low_load_timeout_leg_with_no_log() -> None:
    # No log at all (never persisted, or a read failure): never silently
    # grants more than `low_load_timeout_leg`'s own load-only verdict.
    assert infra_timeout_leg(SATURATED_LOAD_REASON, None) is None
    assert infra_timeout_leg(SATURATED_LOAD_REASON, "") is None
    assert infra_timeout_leg(LOW_LOAD_REASON, None) == (5.46, 8)


def test_infra_timeout_leg_returns_none_for_a_genuine_failure_reason() -> None:
    assert infra_timeout_leg("2 Win32 unit tests regressed", FAILED_STAGE_LOG) is None


def test_infra_timeout_leg_returns_none_for_no_reason() -> None:
    assert infra_timeout_leg(None, NO_VERDICT_LOG) is None


# ── infra_timeout_leg: a truncated log must fail closed (#4321 review) ─────
#
# Production reaches `test_output/<leg_id>.txt` already truncated TWICE:
# `coord.agent._tail_text` to 8000 chars (splicing a `"...[truncated, "`
# marker in), then `coord.progress._extract_smoke_verdict_from_text`'s own
# `coord.revalidate._tail` call cuts that again to the last 4000 chars
# (`"…(truncated)…"`), dropping everything else — including a real stage
# failure that printed early and then scrolled out as later stages ran. A
# clean `extract_failure_evidence(log).failed_stages` read of what's left
# then means "no failure survived truncation", not "no stage failed" —
# `infra_timeout_leg` must refuse to call that infra.

#: A 20-stage runner shape (quadraui's own `FAILED STAGES` runner): stage 3
#: fails and prints its error, then 17 more stages of passing cargo output
#: scroll it out of the stored log's own tail before the timeout hits.
_STAGE_3_FAILURE = "error: test failed, to rerun pass '--lib tests::widget_resize'\n"
_LATER_STAGE_NOISE = "   Compiling crate-n v0.1.0\n    Finished dev [unoptimized] target(s)\n" * 200
TRUNCATED_LOG_WITH_SCROLLED_OUT_FAILURE = (
    f"stage 1/20: cargo fmt --check ... ok\n"
    f"stage 2/20: cargo clippy ... ok\n"
    f"stage 3/20: cargo test --lib ... {_STAGE_3_FAILURE}"
    f"{_LATER_STAGE_NOISE}"
    "...[truncated, 41203 chars omitted — first 2000 + last 6000 shown]...\n"
    "stage 20/20: cargo doc ... ok\n"
    "(killed by the smoke timeout before the summary printed)\n"
)
#: Same shape, but truncated by `coord.revalidate._tail`'s tail-only marker
#: instead — the SECOND truncation layer, applied on top of the first.
TRUNCATED_LOG_WITH_TAIL_ONLY_MARKER = (
    "…(truncated)…\n"
    "stage 20/20: cargo doc ... ok\n"
    "(killed by the smoke timeout before the summary printed)\n"
)


def test_infra_timeout_leg_refuses_a_truncated_log_even_with_a_scrolled_out_failure() -> None:
    # The failure is still IN the text (so `extract_failure_evidence` could
    # in principle find it), but a truncation marker is present, so this
    # must not rely on a clean `failed_stages` read either way — refuse.
    assert (
        infra_timeout_leg(SATURATED_LOAD_REASON, TRUNCATED_LOG_WITH_SCROLLED_OUT_FAILURE)
        is None
    )


def test_infra_timeout_leg_refuses_a_truncated_log_with_no_visible_failure() -> None:
    # The blocking case from the #4321 review: the real failure has been
    # cut away entirely, so there is nothing left in the text to find —
    # must still refuse rather than reading that absence as "no failure".
    assert infra_timeout_leg(SATURATED_LOAD_REASON, TRUNCATED_LOG_WITH_TAIL_ONLY_MARKER) is None


def test_infra_timeout_leg_still_grants_an_untruncated_clean_log() -> None:
    # Sanity: the fail-closed rule is about truncation, not length — an
    # untruncated log with no verdict line still grants, same as before.
    long_clean_log = "test foo::bar ... ok\n" * 500
    assert infra_timeout_leg(SATURATED_LOAD_REASON, long_clean_log) == (9.62, 8)


def test_infra_timeout_leg_refuses_a_printed_test_assertion_without_a_stages_summary() -> None:
    # #4321 review (non-blocking): a `thread '...' panicked at ...` line
    # printed before the kill is a real failure even when the command never
    # reached its own `FAILED STAGES`/`test result:` tally line.
    log = (
        "running 3 tests\n"
        "thread 'tests::widget_resize' panicked at 'assertion failed'\n"
        "(killed before the tally printed)\n"
    )
    assert infra_timeout_leg(SATURATED_LOAD_REASON, log) is None


# ── the retry-tally marker round-trips ──────────────────────────────────────


def test_smoke_timeout_retry_marker_round_trips() -> None:
    marker = smoke_timeout_retry_marker({"macos"})
    assert smoke_timeout_retried_capability_sets(marker) == frozenset({"macos"})


def test_smoke_timeout_retried_capability_sets_empty_for_no_marker() -> None:
    assert smoke_timeout_retried_capability_sets("Test stage running (#3182)") == frozenset()
    assert smoke_timeout_retried_capability_sets(None) == frozenset()


def test_smoke_timeout_green_cause_requires_skipped_and_the_marker() -> None:
    from coord.smoke import SMOKE_TIMEOUT_SKIPPED_MARKER

    reason = f"[[smoke-fanout:x]]\n{SMOKE_TIMEOUT_SKIPPED_MARKER}: capability set(s) macos..."
    assert smoke_timeout_green_cause("skipped", reason) is True
    assert smoke_timeout_green_cause("failed", reason) is False
    assert smoke_timeout_green_cause("skipped", "Test stage skipped: unrelated") is False
    assert smoke_timeout_green_cause(None, None) is False


# ── finalize_smoke_fanout: the #3182 fold itself ────────────────────────────


LOW_LOAD_REASON = (
    "headless smoke: timed out, exit=-1 (host load at kill: 1m=5.46, cores=8)"
)
HIGH_LOAD_REASON = (
    "headless smoke: timed out, exit=-1 (host load at kill: 1m=20.00, cores=8)"
)


def _seed_fanout_parent(*, parent_id: str = "w-fanout") -> None:
    work = Assignment(
        assignment_id=parent_id, machine_name="dell64", repo_name="api",
        issue_number=7, issue_title="cross-platform fix", type="work",
        status="done", branch="issue-7",
    )
    state._record_dispatched_assignment_local(assignment=work, repo_github="acme/api")


def _seed_leg(*, leg_id: str, repo_state: str | None, reason: str | None) -> None:
    leg = Assignment(
        assignment_id=leg_id, machine_name="dell64", repo_name="api",
        issue_number=7, issue_title="[smoke:x] leg", type="smoke",
        status="done" if repo_state not in (None, "running") else "running",
        branch="issue-7", review_of_assignment_id="w-fanout",
    )
    state._record_dispatched_assignment_local(assignment=leg, repo_github="acme/api")
    if repo_state is not None or reason is not None:
        state.record_test_verdict(assignment_id=leg_id, test_state=repo_state, test_reason=reason)


def test_low_load_timeout_with_passing_sibling_clears_for_retry(coord_db) -> None:
    """#4301 acceptance: no fix leg — the aggregate never becomes
    `test_state="failed"` — and the failing leg's own row is cleared so
    the fan-out dispatcher picks it back up."""
    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", repo_state="failed", reason=LOW_LOAD_REASON)
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=macos]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [macos]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") is None
    assert state.load_assignment_test_state("leg-b") is None
    retried = smoke_timeout_retried_capability_sets(state.load_assignment_test_reason("w-fanout"))
    assert retried == frozenset({"macos"})


def test_low_load_timeout_retry_marker_keeps_the_environmental_tally(coord_db) -> None:
    from coord.smoke import environmental_smoke_legs, environmental_smoke_tally

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", repo_state="failed", reason=LOW_LOAD_REASON)
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=macos]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            f"[gtk]; [macos].\n{environmental_smoke_tally(2)} (2 of 3 ...)"
        ),
    )

    finalize_smoke_fanout("w-fanout")

    reason = state.load_assignment_test_reason("w-fanout")
    assert environmental_smoke_legs(reason) == 2
    assert smoke_timeout_retried_capability_sets(reason) == frozenset({"macos"})


def test_second_low_load_timeout_at_the_same_head_records_skipped(coord_db) -> None:
    """#4301 acceptance: a SECOND low-load timeout (the retry already
    spent) parks at `skipped`, never `failed`, and never a fix round."""
    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="passed", reason="ok")
    _seed_leg(leg_id="leg-c", repo_state="failed", reason=LOW_LOAD_REASON)
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-c=macos]]\n"
            f"{smoke_timeout_retry_marker({'macos'})}: already retried once."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") == "skipped"
    reason = state.load_assignment_test_reason("w-fanout")
    assert smoke_timeout_green_cause("skipped", reason) is True
    assert "macos" in (reason or "")


def test_high_load_timeout_keeps_the_ordinary_failed_fold(coord_db) -> None:
    """Scoping: a high-load timeout (>= roughly 2x cores) is NOT this
    shape — #4130's existing "failed" fold is unchanged."""
    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", repo_state="failed", reason=HIGH_LOAD_REASON)
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason="[[smoke-fanout:leg-a=gtk,leg-b=macos]]\nTest stage running (#3182).",
    )

    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") == "failed"


def test_saturated_load_timeout_with_no_printed_verdict_clears_for_retry(
    coord_db,
) -> None:
    """#4321 acceptance: a timeout at a SATURATED (not merely low) load,
    with no verdict line and no reported stage failure in the leg's own
    log, is still infra — no fix leg, cleared for a fresh (bigger-timeout)
    dispatch, exactly like a low-load timeout already was."""
    from coord.confirm_test import write_test_output_file

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", repo_state="failed", reason=SATURATED_LOAD_REASON)
    write_test_output_file("leg-b", NO_VERDICT_LOG)
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=macos]]\n"
            "Test stage running across 2 capability-partition leg(s) (#3182): "
            "[gtk]; [macos]."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") is None
    assert state.load_assignment_test_state("leg-b") is None
    retried = smoke_timeout_retried_capability_sets(state.load_assignment_test_reason("w-fanout"))
    assert retried == frozenset({"macos"})


def test_saturated_load_timeout_with_a_printed_stage_failure_gives_a_fix_leg(
    coord_db,
) -> None:
    """#4321 acceptance: the SAME saturated-load timeout, but the leg's own
    log shows a stage actually reported a failure before the kill — a real
    failure, never infra just because the load was explainable by the
    build itself. Falls straight through to the ordinary "failed" fold, so
    a fix leg is still what gets dispatched downstream."""
    from coord.confirm_test import write_test_output_file

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", repo_state="failed", reason=SATURATED_LOAD_REASON)
    write_test_output_file("leg-b", FAILED_STAGE_LOG)
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason="[[smoke-fanout:leg-a=gtk,leg-b=macos]]\nTest stage running (#3182).",
    )

    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") == "failed"


def test_very_high_load_timeout_with_no_printed_verdict_keeps_the_ordinary_failed_fold(
    coord_db,
) -> None:
    """#4321 acceptance: a load far above the generous ceiling (here 3x
    cores) keeps today's behaviour even with a clean, no-verdict log — the
    widened signal still has a ceiling."""
    from coord.confirm_test import write_test_output_file

    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", repo_state="failed", reason=VERY_HIGH_LOAD_REASON)
    write_test_output_file("leg-b", NO_VERDICT_LOG)
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason="[[smoke-fanout:leg-a=gtk,leg-b=macos]]\nTest stage running (#3182).",
    )

    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") == "failed"


def test_low_load_timeout_with_no_passing_sibling_keeps_the_ordinary_failed_fold(
    coord_db,
) -> None:
    """Scoping: every leg failing (none green) is not "sibling passed" —
    falls through to the ordinary fold, unchanged."""
    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="failed", reason=LOW_LOAD_REASON)
    _seed_leg(leg_id="leg-b", repo_state="failed", reason=LOW_LOAD_REASON)
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason="[[smoke-fanout:leg-a=gtk,leg-b=macos]]\nTest stage running (#3182).",
    )

    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") == "failed"


def test_mixed_low_load_and_genuine_failure_keeps_the_ordinary_failed_fold(
    coord_db,
) -> None:
    """Scoping: ONE failing leg is a genuine failure (not a low-load
    timeout) — the whole fold stays `"failed"`, never partially retried."""
    _seed_fanout_parent()
    _seed_leg(leg_id="leg-a", repo_state="passed", reason="ok")
    _seed_leg(leg_id="leg-b", repo_state="failed", reason=LOW_LOAD_REASON)
    _seed_leg(leg_id="leg-c", repo_state="failed", reason="2 Win32 unit tests regressed")
    state.record_test_verdict(
        assignment_id="w-fanout", test_state="running",
        test_reason=(
            "[[smoke-fanout:leg-a=gtk,leg-b=macos,leg-c=windows]]\n"
            "Test stage running (#3182)."
        ),
    )

    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") == "failed"


# ── _dispatch_smoke_fanout: the retried partition gets the bigger timeout ──


@pytest.fixture
def repo() -> Repo:
    return Repo(
        name="api", github="acme/api", depends_on=[], default_branch="main",
        test_command="make test",
    )


def _machine(name: str, host: str, *, caps: list[str], path: str = "/work/api") -> Machine:
    return Machine(
        name=name, host=host, capabilities=caps, repos=["api"],
        repo_paths={"api": path},
    )


def _completed(*, repo_name: str = "api", branch: str = "issue-7") -> Assignment:
    return Assignment(
        machine_name="dell64", repo_name=repo_name, issue_number=7,
        issue_title="cross-platform fix", briefing="Worker briefing",
        assignment_id="w-fanout", status="done", branch=branch,
        dispatched_at=0.0, finished_at=1.0, type="work",
    )


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._p = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._p


class _MultiHostClient:
    """Fake httpx client — per-host `/assign` behaviour (mirrors
    `tests/test_smoke.py`'s own fixture of the same name)."""

    def __init__(self, *, assign: dict[str, dict]) -> None:
        self._assign = assign
        self.calls: list[tuple[str, dict]] = []

    @staticmethod
    def _host(url: str) -> str:
        return url.split("//", 1)[1].split(":", 1)[0]

    def get(self, url, *, timeout) -> _FakeResp:
        return _FakeResp({})

    def post(self, url, *, json, timeout) -> _FakeResp:
        self.calls.append((url, json))
        return _FakeResp(self._assign.get(self._host(url), {"id": "smoke-ok"}))


def test_dispatch_smoke_fanout_retries_timed_out_partition_at_double_timeout(
    repo: Repo, coord_db,
) -> None:
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            timeout_seconds=600,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    diff = ["quadraui/src/gtk/a.rs", "quadraui/src/macos/c.rs"]

    def _capable_for(caps: list[str]) -> bool:
        return bool(_capability_matched_machines(caps, "api", cfg))

    partitions, unroutable = partition_capability_requirements(
        diff, cfg.smoke_tests.capability_rules, _capable_for,
    )
    assert not unroutable

    completed = _completed()
    state._record_dispatched_assignment_local(assignment=completed, repo_github="acme/api")

    # Round 1: both partitions dispatch at the ordinary timeout.
    client_a = _MultiHostClient(assign={
        "dell64.tail": {"id": "leg-gtk-a"},
        "macmini.tail": {"id": "leg-macos-a"},
    })
    legs_a = _dispatch_smoke_fanout(
        completed, Board(), cfg, touched=diff, partitions=partitions,
        http_client=client_a,
    )
    assert {a.assignment_id for a in legs_a} == {"leg-gtk-a", "leg-macos-a"}
    by_machine_a = {a.machine_name: a for a in legs_a}
    assert "- Timeout: 600s" in by_machine_a["macmini"].briefing

    # The macOS leg times out at a low host load; the gtk leg passes.
    state.record_test_verdict(
        assignment_id="leg-gtk-a", test_state="passed", test_reason="ok",
    )
    state.record_test_verdict(
        assignment_id="leg-macos-a", test_state="failed", test_reason=LOW_LOAD_REASON,
    )
    finalize_smoke_fanout("w-fanout")
    assert state.load_assignment_test_state("w-fanout") is None
    assert state.load_assignment_test_state("leg-macos-a") is None

    # Round 2: the macOS partition's claim was released and its own leg
    # cleared — a fresh, empty `Board()` (same "two racing ticks never
    # share in-memory state" shape `tests/test_smoke.py`'s own concurrent-
    # tick tests use) still finds it retryable, this time at
    # SMOKE_TIMEOUT_RETRY_MULTIPLIER x the ordinary timeout. The gtk
    # partition's claim is still held (never released — it passed), so it
    # is correctly left alone rather than re-dispatched.
    client_b = _MultiHostClient(assign={"macmini.tail": {"id": "leg-macos-b"}})
    legs_b = _dispatch_smoke_fanout(
        completed, Board(), cfg, touched=diff, partitions=partitions,
        http_client=client_b,
    )
    assert {a.assignment_id for a in legs_b} == {"leg-macos-b"}
    doubled = 600 * SMOKE_TIMEOUT_RETRY_MULTIPLIER
    assert f"- Timeout: {doubled}s" in legs_b[0].briefing


def test_second_low_load_timeout_survives_a_real_redispatch_and_records_skipped(
    repo: Repo, coord_db,
) -> None:
    """#4301 review: the retry marker `finalize_smoke_fanout` stamps on the
    parent must survive the REAL redispatch path — `_dispatch_smoke_fanout`
    calling `coord.state.merge_smoke_fanout_manifest` — not just a
    hand-seeded `test_reason` (what the unit-level `finalize_smoke_fanout`
    tests above exercise). Dispatch, low-load timeout, finalize, redispatch,
    low-load timeout again, finalize: must end at `skipped`, never looping
    back to "first timeout" forever.
    """
    cfg = Config(
        repos=[repo],
        machines=[
            _machine("dell64", "dell64.tail", caps=["gtk"], path="/d/api"),
            _machine("macmini", "macmini.tail", caps=["macos"], path="/m/api"),
        ],
        smoke_tests=SmokeTestsConfig(
            auto_queue=True,
            timeout_seconds=600,
            capability_rules=[
                SmokeRule(files=["quadraui/src/gtk/"], requires=["gtk"]),
                SmokeRule(files=["quadraui/src/macos/"], requires=["macos"]),
            ],
        ),
    )
    diff = ["quadraui/src/gtk/a.rs", "quadraui/src/macos/c.rs"]

    def _capable_for(caps: list[str]) -> bool:
        return bool(_capability_matched_machines(caps, "api", cfg))

    partitions, unroutable = partition_capability_requirements(
        diff, cfg.smoke_tests.capability_rules, _capable_for,
    )
    assert not unroutable

    completed = _completed()
    state._record_dispatched_assignment_local(assignment=completed, repo_github="acme/api")

    # Round 1: both partitions dispatch; the macOS leg times out at a low
    # host load while gtk passes.
    legs_a = _dispatch_smoke_fanout(
        completed, Board(), cfg, touched=diff, partitions=partitions,
        http_client=_MultiHostClient(assign={
            "dell64.tail": {"id": "leg-gtk-a"},
            "macmini.tail": {"id": "leg-macos-a"},
        }),
    )
    assert {a.assignment_id for a in legs_a} == {"leg-gtk-a", "leg-macos-a"}
    state.record_test_verdict(
        assignment_id="leg-gtk-a", test_state="passed", test_reason="ok",
    )
    state.record_test_verdict(
        assignment_id="leg-macos-a", test_state="failed", test_reason=LOW_LOAD_REASON,
    )
    finalize_smoke_fanout("w-fanout")
    assert state.load_assignment_test_state("w-fanout") is None
    retried = smoke_timeout_retried_capability_sets(
        state.load_assignment_test_reason("w-fanout"),
    )
    assert retried == frozenset({"macos"})

    # Round 2: the real redispatch path — `_dispatch_smoke_fanout` doubles
    # the timeout for the retried partition and then calls
    # `coord.state.merge_smoke_fanout_manifest` to re-stamp the parent
    # "running". That merge write must NOT drop the retry marker it just
    # read.
    legs_b = _dispatch_smoke_fanout(
        completed, Board(), cfg, touched=diff, partitions=partitions,
        http_client=_MultiHostClient(assign={"macmini.tail": {"id": "leg-macos-b"}}),
    )
    assert {a.assignment_id for a in legs_b} == {"leg-macos-b"}
    retried_after_merge = smoke_timeout_retried_capability_sets(
        state.load_assignment_test_reason("w-fanout"),
    )
    assert retried_after_merge == frozenset({"macos"})

    # The retried leg times out again, at the same (now doubled) timeout,
    # still at a low host load.
    state.record_test_verdict(
        assignment_id="leg-macos-b", test_state="failed", test_reason=LOW_LOAD_REASON,
    )
    finalize_smoke_fanout("w-fanout")

    assert state.load_assignment_test_state("w-fanout") == "skipped"
    reason = state.load_assignment_test_reason("w-fanout")
    assert smoke_timeout_green_cause("skipped", reason) is True
    assert "macos" in (reason or "")


# ── coord.board_doctor: the smoke-timeout-green reclassifier ───────────────


def _row(key: str, cause: str, *, fresh: bool = True) -> StuckRow:
    return StuckRow(
        queue="drive-queue", key=key, state="stuck", cause=cause,
        confidence="high", evidence=(f"cause={cause}",), fresh=fresh,
    )


def _seed_ceiling_blocked_entry(repo_name: str, issue_number: int) -> None:
    state.enqueue_drive_queue(repo_name, issue_number, after=[])
    state.update_drive_queue_entry(
        repo_name, issue_number, state="blocked",
        last_reason="giving up after 2 fix rounds (#2972)",
    )


_SKIPPED_REASON = (
    "[[smoke-fanout:leg-a=gtk,leg-b=macos]]\n"
    "smoke-timeout-skipped (#4301): capability set(s) macos timed out at a "
    "low host load twice in a row at this head..."
)


def test_fix_round_ceiling_row_with_green_ci_gets_smoke_timeout_green_cause(
    coord_db,
) -> None:
    _seed_ceiling_blocked_entry("acme/widgets", 201)
    row = _row("acme/widgets#201", "test-failed-at-ceiling")

    [out] = _reclassify_smoke_timeout_green(
        [row],
        work_test_state_by_key={"acme/widgets#201": "skipped"},
        work_test_reason_by_key={"acme/widgets#201": _SKIPPED_REASON},
        pr_ci_green_by_key={"acme/widgets#201": True},
    )

    assert out.cause == CAUSE_SMOKE_TIMEOUT_GREEN
    assert out.evidence[:-2] == row.evidence
    assert SMOKE_TIMEOUT_GREEN_ACTION_EVIDENCE in out.evidence


def test_smoke_timeout_green_requires_pr_ci_green(coord_db) -> None:
    _seed_ceiling_blocked_entry("acme/widgets", 202)
    row = _row("acme/widgets#202", "test-failed-at-ceiling")

    [out] = _reclassify_smoke_timeout_green(
        [row],
        work_test_state_by_key={"acme/widgets#202": "skipped"},
        work_test_reason_by_key={"acme/widgets#202": _SKIPPED_REASON},
        pr_ci_green_by_key={"acme/widgets#202": False},
    )

    assert out == row


def test_smoke_timeout_green_requires_the_fix_round_ceiling(coord_db) -> None:
    # Not seeded as ceiling-blocked — a row with budget left is untouched.
    state.enqueue_drive_queue("acme/widgets", 203, after=[])
    row = _row("acme/widgets#203", "test-failed-at-ceiling")

    [out] = _reclassify_smoke_timeout_green(
        [row],
        work_test_state_by_key={"acme/widgets#203": "skipped"},
        work_test_reason_by_key={"acme/widgets#203": _SKIPPED_REASON},
        pr_ci_green_by_key={"acme/widgets#203": True},
    )

    assert out == row


def test_smoke_timeout_green_requires_the_4301_skipped_shape(coord_db) -> None:
    _seed_ceiling_blocked_entry("acme/widgets", 204)
    row = _row("acme/widgets#204", "test-failed-at-ceiling")

    [out] = _reclassify_smoke_timeout_green(
        [row],
        work_test_state_by_key={"acme/widgets#204": "failed"},
        work_test_reason_by_key={"acme/widgets#204": "2 Win32 unit tests regressed"},
        pr_ci_green_by_key={"acme/widgets#204": True},
    )

    assert out == row


# ── coord.board_doctor: _resolve_smoke_timeout_green_evidence ──────────────


def test_resolve_smoke_timeout_green_evidence_filters_before_any_ci_call(
    monkeypatch,
) -> None:
    """#4301 review: `_ci_green_for_sha` — up to 3 GitHub calls — must never
    run for a row that isn't even the #4301 shape, which is almost every
    row ever on a real board."""
    cfg = Config(repos=[
        Repo(name="api", github="acme/api", depends_on=[], default_branch="main"),
    ], machines=[])
    board = Board()
    board.completed.append(
        Assignment(
            assignment_id="w-1", machine_name="dell64", repo_name="api",
            issue_number=1, issue_title="unrelated", type="work",
            status="done", branch="b1", test_state="failed",
            test_reason="2 Win32 unit tests regressed", test_head_sha="sha-1",
        )
    )

    calls: list[str] = []

    def _fake_ci_green(repo_github, branch, head_sha, config) -> bool:
        calls.append(head_sha)
        return True

    monkeypatch.setattr("coord.smoke._ci_green_for_sha", _fake_ci_green)

    work_state, work_reason, ci_green = _resolve_smoke_timeout_green_evidence(board, cfg)

    assert calls == []
    assert work_state == {}
    assert work_reason == {}
    assert ci_green == {}


def test_resolve_smoke_timeout_green_evidence_prefers_the_most_recent_match(
    monkeypatch,
) -> None:
    """#4301 review: a row that went through a bounce/retry has several
    work assignments for the same issue — this must keep the MOST RECENT
    one matching the #4301 shape, never "first found" (in practice the
    issue's oldest)."""
    cfg = Config(repos=[
        Repo(name="api", github="acme/api", depends_on=[], default_branch="main"),
    ], machines=[])
    board = Board()
    stale_reason = (
        "[[smoke-fanout:leg-a=gtk,leg-b=macos]]\n"
        "smoke-timeout-skipped (#4301): capability set(s) macos — stale round."
    )
    fresh_reason = (
        "[[smoke-fanout:leg-c=gtk,leg-d=macos]]\n"
        "smoke-timeout-skipped (#4301): capability set(s) macos — fresh round."
    )
    board.completed.append(
        Assignment(
            assignment_id="w-old", machine_name="dell64", repo_name="api",
            issue_number=9, issue_title="cross-platform fix", type="work",
            status="done", branch="b9", test_state="skipped",
            test_reason=stale_reason, test_head_sha="sha-old",
            dispatched_at=0.0, finished_at=1.0,
        )
    )
    board.completed.append(
        Assignment(
            assignment_id="w-new", machine_name="dell64", repo_name="api",
            issue_number=9, issue_title="cross-platform fix", type="work",
            status="done", branch="b9", test_state="skipped",
            test_reason=fresh_reason, test_head_sha="sha-new",
            dispatched_at=2.0, finished_at=3.0,
        )
    )

    seen_shas: list[str] = []

    def _fake_ci_green(repo_github, branch, head_sha, config) -> bool:
        seen_shas.append(head_sha)
        return head_sha == "sha-new"

    monkeypatch.setattr("coord.smoke._ci_green_for_sha", _fake_ci_green)

    work_state, work_reason, ci_green = _resolve_smoke_timeout_green_evidence(board, cfg)

    assert seen_shas == ["sha-new"]
    assert work_state["api#9"] == "skipped"
    assert work_reason["api#9"] == fresh_reason
    assert ci_green["api#9"] is True


# ── coord.board_doctor_policy: the position-0 requeue action ───────────────


def _queue_order() -> list[int]:
    return [e["issue_number"] for e in sorted(state.list_drive_queue(), key=lambda e: e["position"])]


def test_smoke_timeout_green_is_an_auto_tier_drive_queue_requeue() -> None:
    from coord.board_doctor import TIER_AUTO
    from coord.board_doctor_policy import ALLOWLIST, policy_tier_of

    assert ALLOWLIST[CAUSE_SMOKE_TIMEOUT_GREEN] == "drive_queue_requeue"
    assert policy_tier_of(CAUSE_SMOKE_TIMEOUT_GREEN) == TIER_AUTO


def test_smoke_timeout_green_row_is_requeued_at_position_zero(coord_db) -> None:
    from coord.board_doctor_policy import AUTO_DISPATCHERS
    from coord.drive_queue import fix_round_ceiling_blocked_for_issue

    state.enqueue_drive_queue("acme/widgets", 301, after=[])
    state.enqueue_drive_queue("acme/widgets", 302, after=[])
    _seed_ceiling_blocked_entry("acme/widgets", 303)
    assert _queue_order() == [301, 302, 303]
    assert fix_round_ceiling_blocked_for_issue("acme/widgets", 303)

    row = _row("acme/widgets#303", CAUSE_SMOKE_TIMEOUT_GREEN)
    assert AUTO_DISPATCHERS[CAUSE_SMOKE_TIMEOUT_GREEN](row) is True

    assert _queue_order() == [303, 301, 302]
    assert not fix_round_ceiling_blocked_for_issue("acme/widgets", 303)
    assert state.board_doctor_fixit_rebudget_spent("acme/widgets", 303) is True


def test_smoke_timeout_green_requeue_is_once_per_issue(coord_db) -> None:
    from coord.board_doctor_policy import AUTO_DISPATCHERS

    state.enqueue_drive_queue("acme/widgets", 311, after=[])
    _seed_ceiling_blocked_entry("acme/widgets", 312)
    state.record_board_doctor_fixit_rebudget_spent("acme/widgets", 312)

    row = _row("acme/widgets#312", CAUSE_SMOKE_TIMEOUT_GREEN)
    assert AUTO_DISPATCHERS[CAUSE_SMOKE_TIMEOUT_GREEN](row) is False
    assert _queue_order() == [311, 312]


def test_smoke_timeout_green_requeue_refuses_a_stale_diagnosis(coord_db) -> None:
    from coord.board_doctor_policy import AUTO_DISPATCHERS

    state.enqueue_drive_queue("acme/widgets", 321, after=[])
    _seed_ceiling_blocked_entry("acme/widgets", 322)

    row = _row("acme/widgets#322", CAUSE_SMOKE_TIMEOUT_GREEN, fresh=False)
    assert AUTO_DISPATCHERS[CAUSE_SMOKE_TIMEOUT_GREEN](row) is False
    assert _queue_order() == [321, 322]
    assert state.board_doctor_fixit_rebudget_spent("acme/widgets", 322) is False


def test_smoke_timeout_green_requeue_noops_once_no_longer_ceiling_blocked(
    coord_db,
) -> None:
    from coord.board_doctor_policy import AUTO_DISPATCHERS

    state.enqueue_drive_queue("acme/widgets", 331, after=[])
    state.enqueue_drive_queue("acme/widgets", 332, after=[])  # budget left

    row = _row("acme/widgets#332", CAUSE_SMOKE_TIMEOUT_GREEN)
    assert AUTO_DISPATCHERS[CAUSE_SMOKE_TIMEOUT_GREEN](row) is False
    assert _queue_order() == [331, 332]
    assert state.board_doctor_fixit_rebudget_spent("acme/widgets", 332) is False


def test_sweep_drive_queue_requeue_keeps_its_slot_without_a_position(coord_db) -> None:
    from coord.board_doctor_permissions import sweep_drive_queue_requeue

    for n in (341, 342, 343):
        state.enqueue_drive_queue("acme/widgets", n, after=[])

    result = sweep_drive_queue_requeue("acme/widgets", 342)

    assert result["requeued"] is True
    assert _queue_order() == [341, 342, 343]
