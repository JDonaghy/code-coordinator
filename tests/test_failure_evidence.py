"""#4092: failure-evidence extractor — unit tests over captured logs.

Three fixtures under ``tests/fixtures/failure_evidence/``:

- ``cargo_multistage_middle_truncated.log`` — a multi-stage cargo run whose
  only failure sits in the middle, buried under enough padding either side
  that the existing head/tail ``_tail_text`` split (#3715) would drop it.
- ``clean_pass.log`` — every stage passes, but still exercises the two
  false-positive traps a green run routinely hits: a pytest ``-ra`` "short
  test summary info" banner with ``SKIPPED`` entries (no actual failure),
  and a cargo target that prints ``running 0 tests`` alongside others that
  ran real tests. The extractor must still report no stages, no errors, and
  every signal False.
- ``pytest_failure.log`` — a pytest run with one failing test and no cargo
  markers at all.

Plus direct (non-fixture) coverage for the ``compile_error``/``ratchet``/
``lint``/``no_tests_ran`` signals the three fixtures above don't each
exercise, and an integration check that :func:`coord.agent.run_plain_runner_
command` actually splices the extracted block into a truncated log.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from coord.failure_evidence import (
    FailureEvidence,
    FailureSignals,
    extract_failure_evidence,
    extract_rendered_evidence_block,
    failure_signature,
    format_evidence_block,
    is_bare_test_output,
    render_persisted_test_output,
)

FIXTURES = Path(__file__).parent / "fixtures" / "failure_evidence"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


# ── Fixture 1: middle-truncated multi-stage cargo log ──────────────────────


def test_cargo_multistage_names_the_right_stage() -> None:
    evidence = extract_failure_evidence(_read("cargo_multistage_middle_truncated.log"))
    assert evidence.failed_stages == ("cargo test --workspace --lib",)


def test_cargo_multistage_captures_panic_and_rustc_blocks() -> None:
    evidence = extract_failure_evidence(_read("cargo_multistage_middle_truncated.log"))
    assert "thread 'tests::test_widget_resize' panicked at" in evidence.errors
    assert "assertion `left == right` failed" in evidence.errors
    # The rustc block, including the `-->` location line the issue calls
    # out by name.
    assert "error[E0308]: mismatched types" in evidence.errors
    assert "--> src/widget.rs:120:9" in evidence.errors
    assert "test result: FAILED" in evidence.errors


def test_cargo_multistage_signals() -> None:
    evidence = extract_failure_evidence(_read("cargo_multistage_middle_truncated.log"))
    signals = evidence.signals.to_dict()
    assert signals["compile_error"] is True
    assert signals["test_assertion"] is True
    assert signals["ratchet"] is False
    assert signals["lint"] is False
    assert signals["no_tests_ran"] is False


def test_cargo_multistage_errors_are_bounded() -> None:
    evidence = extract_failure_evidence(_read("cargo_multistage_middle_truncated.log"))
    assert len(evidence.errors) < 8192 + 64


def test_cargo_multistage_survives_tail_truncation() -> None:
    """The acceptance bar this module exists for: a plain `_tail_text`-style
    head/tail split drops the failure, but splicing in the extracted block
    keeps it.
    """
    from coord.agent import _tail_text

    log = _read("cargo_multistage_middle_truncated.log")
    evidence = extract_failure_evidence(log)

    plain = _tail_text(log)
    assert "panicked at" not in plain  # the #3715 split alone loses it

    spliced = _tail_text(log, evidence=evidence)
    assert "panicked at" in spliced
    assert "error[E0308]" in spliced
    assert "cargo test --workspace --lib" in spliced


# ── Fixture 2: clean pass ────────────────────────────────────────────────


def test_clean_pass_has_no_stages_or_errors() -> None:
    evidence = extract_failure_evidence(_read("clean_pass.log"))
    assert evidence.failed_stages == ()
    assert evidence.errors == ""
    assert evidence.is_empty


def test_clean_pass_every_signal_false() -> None:
    evidence = extract_failure_evidence(_read("clean_pass.log"))
    assert evidence.signals == FailureSignals()


def test_clean_pass_formats_to_empty_block() -> None:
    evidence = extract_failure_evidence(_read("clean_pass.log"))
    assert format_evidence_block(evidence) == ""


def test_clean_pass_skip_banner_does_not_name_pytest_as_failed() -> None:
    # The fixture's `-ra` "short test summary info" banner + SKIPPED lines
    # must not, by themselves, be read as a pytest failure.
    log = _read("clean_pass.log")
    assert "short test summary info" in log
    assert "SKIPPED" in log
    evidence = extract_failure_evidence(log)
    assert evidence.failed_stages == ()


def test_clean_pass_zero_test_target_does_not_set_no_tests_ran() -> None:
    # The fixture's `running 0 tests` target sits alongside targets that ran
    # real tests — not every target running zero tests, so this must stay
    # False.
    log = _read("clean_pass.log")
    assert "running 0 tests" in log
    evidence = extract_failure_evidence(log)
    assert evidence.signals.no_tests_ran is False


# ── Fixture 3: pytest failure ────────────────────────────────────────────


def test_pytest_failure_names_pytest_as_the_stage() -> None:
    evidence = extract_failure_evidence(_read("pytest_failure.log"))
    assert evidence.failed_stages == ("pytest",)


def test_pytest_failure_captures_failed_and_assertion_lines() -> None:
    evidence = extract_failure_evidence(_read("pytest_failure.log"))
    assert "FAILED tests/test_widgets.py::test_widget_resize" in evidence.errors
    assert "E       assert 80 == 100" in evidence.errors


def test_pytest_failure_signals() -> None:
    evidence = extract_failure_evidence(_read("pytest_failure.log"))
    signals = evidence.signals.to_dict()
    assert signals["test_assertion"] is True
    assert signals["compile_error"] is False
    assert signals["lint"] is False
    assert signals["ratchet"] is False
    assert signals["no_tests_ran"] is False


# ── Direct (non-fixture) signal coverage ────────────────────────────────


def test_compile_error_signal_from_could_not_compile() -> None:
    log = (
        "   Compiling mycrate v0.1.0\n"
        "error[E0433]: failed to resolve: use of undeclared crate\n"
        " --> src/lib.rs:3:5\n"
        "  |\n"
        "3 |     foo::bar();\n"
        "  |     ^^^ use of undeclared crate `foo`\n"
        "\n"
        "error: could not compile `mycrate` (lib) due to 1 previous error\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.failed_stages == ("mycrate",)
    assert evidence.signals.compile_error is True
    assert "failed to resolve" in evidence.errors


def test_ratchet_signal() -> None:
    log = (
        "running coverage ratchet check\n"
        "FAIL: coverage may only shrink to 0, it grew from 82 to 79\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.signals.ratchet is True


# ── #4262: ratchet / readme_truth / wire-types staleness ───────────────────


def test_backend_loc_ratchet_over_row_is_a_ratchet_signal() -> None:
    """quadraui#2452: `scripts/backend_loc_ratchet.py`'s own tabular
    failure row, never matched by the "may only shrink|grew from N to N"
    wording."""
    log = (
        "running scripts/backend_loc_ratchet.py\n"
        "path                          loc    min    max\n"
        "quadraui-binding-core/src 15537 15496 15536 OVER\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.signals.ratchet is True
    assert evidence.signals.compile_error is False
    assert evidence.signals.generated_stale is False


def test_backend_loc_ratchet_under_row_is_also_a_ratchet_signal() -> None:
    log = "some/crate 100 50 200 UNDER\n"
    evidence = extract_failure_evidence(log)
    assert evidence.signals.ratchet is True


def test_readme_truth_doesnt_contain_is_a_ratchet_signal() -> None:
    """quadraui#2452: `tests/readme_truth.rs` failed with `doesn't contain
    "60 primitive"` — a generated-count-vs-README drift, the same
    ratchet-shaped signal as the tabular row above."""
    log = (
        "running 1 test\n"
        "thread 'readme_matches_source' panicked at tests/readme_truth.rs:12:5:\n"
        "README.md doesn't contain \"60 primitive\"\n"
        "test result: FAILED. 0 passed; 1 failed; finished in 0.01s\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.signals.ratchet is True


def test_wire_types_staleness_check_name_is_generated_stale_signal() -> None:
    """quadraui#3200: CI's only red check was "Wire types (generated .pyi /
    .d.ts) staleness + type-check", fixed by one `gen_wire_types.py` run."""
    log = (
        "##[group]Run python3 scripts/gen_wire_types.py --check\n"
        "Wire types (generated .pyi / .d.ts) staleness + type-check\n"
        "generated/types.pyi is out of date\n"
        "##[error]Process completed with exit code 1.\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.signals.generated_stale is True
    assert evidence.signals.ratchet is False


def test_wire_types_staleness_generic_wording_is_generated_stale_signal() -> None:
    log = "generated/types.d.ts is stale — run scripts/gen_wire_types.py\n"
    evidence = extract_failure_evidence(log)
    assert evidence.signals.generated_stale is True


def test_generated_stale_signal_round_trips_through_to_dict() -> None:
    evidence = extract_failure_evidence("generated/types.pyi is out of date\n")
    assert evidence.signals.to_dict()["generated_stale"] is True
    restored = FailureSignals.from_dict(evidence.signals.to_dict())
    assert restored == evidence.signals


def test_lint_signal_from_clippy_lint_id() -> None:
    log = (
        "=== stage: cargo clippy --all-targets -- -D warnings ===\n"
        "error: unused import: `std::fmt`\n"
        " --> src/lib.rs:1:5\n"
        "  |\n"
        "1 | use std::fmt;\n"
        "  |     ^^^^^^^^\n"
        "  |\n"
        "  = note: `-D unused-imports` implied by `-D warnings`\n"
        "  = note: #[deny(clippy::all)] on by default\n"
        "clippy::unused_imports\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.signals.lint is True


def test_lint_signal_is_not_set_by_a_stage_name_alone() -> None:
    # A stage merely NAMED "cargo fmt --check" that then passes must not
    # look like a lint failure just because the words appear in the log.
    log = "=== stage 1/8: cargo fmt --all -- --check ===\n=== stage 1/8 OK ===\n"
    evidence = extract_failure_evidence(log)
    assert evidence.signals.lint is False


def test_no_tests_ran_signal() -> None:
    log = "running 0 tests\n\ntest result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
    evidence = extract_failure_evidence(log)
    assert evidence.signals.no_tests_ran is True


def test_pytest_ra_banner_alone_is_not_a_failure() -> None:
    # `-ra` (this repo's own addopts) prints the "short test summary info"
    # banner for ANY non-passed outcome, including a plain SKIPPED — that
    # banner alone must never be read as a pytest failure.
    log = (
        "collected 10 items\n"
        "tests/test_x.py ..........                                        [100%]\n"
        "=========================== short test summary info =============================\n"
        "SKIPPED [1] tests/test_x.py:5: only fires off macOS\n"
        "============================ 9 passed, 1 skipped in 0.12s ========================\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.failed_stages == ()
    assert evidence.is_empty


def test_pytest_failed_tally_names_pytest_even_without_failed_line() -> None:
    # A closing tally line ("N failed, ...") is itself a real failure
    # indication, independent of a `FAILED <nodeid>` short-summary line.
    log = (
        "collected 2 items\n"
        "========================= 1 failed, 1 passed in 0.05s =====================\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.failed_stages == ("pytest",)


# ── Echo-trap defense ───────────────────────────────────────────────────────


def test_echoed_test_command_does_not_shadow_the_real_failed_stage() -> None:
    """A multi-stage runner's own `test_command` is routinely echoed into the
    log before it ever runs (a `set -x` trace, a script-source dump for a
    verbose failure report) — and that echo can itself contain the literal
    `FAILED STAGES (stage order, first is likely root): ...` phrasing as
    unexpanded template text, with no real failure behind it yet. This is
    the real production shape (#4092's extractor runs over the stored leg
    output exactly as `coord.notify._record_smoke_verdict` persists it,
    which never carries a trailing `SMOKE:` line of its own — that marker
    is a worker-transport detail stripped before storage). The FIRST
    occurrence here is exactly that echo; only the LAST is the real verdict,
    and it must win even with no further corroboration.
    """
    log = (
        "+ grep -A1 FAILED_STAGES ci-check.sh\n"
        "FAILED STAGES (stage order, first is likely root): $failed_list\n"
        "running stage 1/2: cargo fmt --check\n"
        "stage 1/2 OK\n"
        "running stage 2/2: cargo test --workspace --lib\n"
        "error[E0308]: mismatched types\n"
        " --> src/widget.rs:120:9\n"
        "test result: FAILED. 0 passed; 1 failed\n"
        "FAILED STAGES (stage order, first is likely root): cargo test --workspace --lib\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.failed_stages == ("cargo test --workspace --lib",)


def test_single_failed_stages_line_is_still_trusted() -> None:
    """The common case: exactly one `FAILED STAGES` line in the log is
    trusted on its own.
    """
    log = (
        "running stage 1/1: cargo test --workspace --lib\n"
        "test result: FAILED. 0 passed; 1 failed\n"
        "FAILED STAGES (stage order, first is likely root): cargo test --workspace --lib\n"
    )
    evidence = extract_failure_evidence(log)
    assert evidence.failed_stages == ("cargo test --workspace --lib",)


# ── Round-trip (dict) serialisation — this is what gets persisted ──────────


def test_to_dict_and_from_dict_round_trip() -> None:
    evidence = extract_failure_evidence(_read("cargo_multistage_middle_truncated.log"))
    restored = FailureEvidence.from_dict(evidence.to_dict())
    assert restored == evidence


def test_from_dict_of_none_is_an_empty_record() -> None:
    assert FailureEvidence.from_dict(None) == FailureEvidence()
    assert FailureEvidence.from_dict({}) == FailureEvidence()


# ── Integration: the agent-side plain-runner path persists evidence ───────


def test_run_plain_runner_command_carries_failure_evidence() -> None:
    from coord.agent import run_plain_runner_command

    log = _read("cargo_multistage_middle_truncated.log")

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args=["x"], returncode=1, stdout=log, stderr="")

    verdict = run_plain_runner_command("whatever", "/tmp", timeout=5.0, run=fake_run)
    assert verdict.failure_evidence is not None
    assert verdict.failure_evidence.failed_stages == ("cargo test --workspace --lib",)
    assert "panicked at" in verdict.log_tail


def test_run_plain_runner_command_pass_has_empty_evidence() -> None:
    from coord.agent import run_plain_runner_command

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=["x"], returncode=0, stdout=_read("clean_pass.log"), stderr="",
        )

    verdict = run_plain_runner_command("whatever", "/tmp", timeout=5.0, run=fake_run)
    assert verdict.failure_evidence is not None
    assert verdict.failure_evidence.is_empty


# ── #4166: failure fingerprinting (the per-base-SHA cache's key) ───────────


def test_the_same_defect_on_two_machines_fingerprints_identically() -> None:
    """Two runs of ONE defect differ in everything that isn't the defect:
    temp dirs, elapsed times, pids, surrounding line numbers. The cache key
    must not move because of any of it."""
    run_a = (
        "running stage 1/2: cargo test --workspace --lib\n"
        "thread 'tests::resize' panicked at /tmp/build-1234/src/widget.rs:120:9:\n"
        "assertion `left == right` failed\n"
        "test result: FAILED. 0 passed; 1 failed; finished in 12.84s\n"
        "FAILED STAGES (stage order, first is likely root): cargo test --workspace --lib\n"
    )
    run_b = (
        "running stage 1/2: cargo test --workspace --lib\n"
        "thread 'tests::resize' panicked at /var/folders/zz/build-98765/src/widget.rs:131:9:\n"
        "assertion `left == right` failed\n"
        "test result: FAILED. 0 passed; 1 failed; finished in 41.02s\n"
        "FAILED STAGES (stage order, first is likely root): cargo test --workspace --lib\n"
    )

    sig_a = failure_signature(extract_failure_evidence(run_a))
    sig_b = failure_signature(extract_failure_evidence(run_b))

    assert sig_a
    assert sig_a == sig_b


def test_two_different_defects_fingerprint_differently() -> None:
    compile_failure = extract_failure_evidence(
        "error[E0308]: mismatched types\n"
        " --> src/widget.rs:120:9\n"
        "error: could not compile `quadraui`\n"
    )
    test_failure = extract_failure_evidence(_read("pytest_failure.log"))

    assert failure_signature(compile_failure) != failure_signature(test_failure)


def test_an_empty_evidence_record_has_no_fingerprint() -> None:
    """Nothing may ever be keyed off "no evidence at all" — a clean pass and
    an unparseable log must not collide on one cache key."""
    assert failure_signature(FailureEvidence()) == ""
    assert failure_signature(extract_failure_evidence(_read("clean_pass.log"))) == ""


def test_a_fingerprint_is_short_and_stable_across_calls() -> None:
    evidence = extract_failure_evidence(_read("pytest_failure.log"))

    first = failure_signature(evidence)
    assert first == failure_signature(evidence)
    assert len(first) == 16


# ── #4473: daemon-side persistence (`render_persisted_test_output`) ───────


def test_render_persisted_test_output_splices_evidence_ahead_of_context() -> None:
    """The structured evidence the agent exposed on `/status` (#4092) is
    rendered first, even when the log-tail `context` re-parsed off the log a
    second time dropped it entirely — exactly the quadraui#3637 shape."""
    evidence_dict = extract_failure_evidence(
        "FAILED STAGES (stage order, first is likely root): "
        "9-backend-loc-ratchet\nratchet: 16165 lines against a 16003 baseline\n"
    ).to_dict()
    context = "exit=1"  # #4473: this is all a second re-truncation left behind

    persisted = render_persisted_test_output(evidence_dict, context)

    assert "9-backend-loc-ratchet" in persisted
    assert "ratchet" in persisted
    assert context in persisted


def test_render_persisted_test_output_is_a_passthrough_with_no_evidence() -> None:
    assert render_persisted_test_output(None, "exit=1") == "exit=1"
    assert render_persisted_test_output({}, "exit=1") == "exit=1"


def test_render_persisted_test_output_never_duplicates_an_already_present_block() -> None:
    """A short log needs no second-truncation rescue at all — `context`
    already carries the spliced evidence block (`coord.agent._tail_text`
    put it there itself), so this must not double it."""
    evidence = extract_failure_evidence("error: boom\nFAILED STAGES (stage order, first is likely root): x\n")
    block = format_evidence_block(evidence)
    context = f"some log\n{block}\nSMOKE: fail exit=1"

    persisted = render_persisted_test_output(evidence.to_dict(), context)

    assert persisted == context
    assert persisted.count("--- extracted failure evidence") == 1


# ── #4473 fan-out: pulling a rendered block back out verbatim ───────────────


def test_extract_rendered_evidence_block_finds_an_embedded_block() -> None:
    evidence = extract_failure_evidence(
        "FAILED STAGES (stage order, first is likely root): "
        "9-backend-loc-ratchet\n"
        "quadraui-binding-core/src 16165 16003 16003 OVER\n"
    )
    block = format_evidence_block(evidence)
    persisted = render_persisted_test_output(evidence.to_dict(), "exit=1")

    found = extract_rendered_evidence_block(persisted)

    assert found == block


def test_extract_rendered_evidence_block_is_none_without_one() -> None:
    assert extract_rendered_evidence_block("plain log text, no block here") is None
    assert extract_rendered_evidence_block("") is None


def test_rendered_block_re_extraction_loses_the_stage_name() -> None:
    """Guards the exact #4473 fan-out defect: re-running
    `extract_failure_evidence` over an ALREADY-RENDERED block — rather than
    pulling the block back out verbatim — loses the stage name, because
    `format_evidence_block`'s own lowercase "failed stages (order, first
    likely root): ..." summary line never matches
    `_FAILED_STAGES_LINE_RE`'s raw-log wording. (The LOC-ratchet row itself
    still turns up in `errors` on re-extraction, since it is both a
    collected error line AND carried verbatim into the rendered block's
    own body — but the STAGE name this issue is about does not survive.)
    """
    evidence = extract_failure_evidence(
        "FAILED STAGES (stage order, first is likely root): "
        "9-backend-loc-ratchet\n"
        "quadraui-binding-core/src 16165 16003 16003 OVER\n"
    )
    assert evidence.failed_stages == ("9-backend-loc-ratchet",)
    persisted = render_persisted_test_output(evidence.to_dict(), "exit=1")

    re_extracted = extract_failure_evidence(persisted)
    assert re_extracted.failed_stages == ()  # the defect this helper sidesteps

    verbatim = extract_rendered_evidence_block(persisted)
    assert verbatim is not None
    assert "9-backend-loc-ratchet" in verbatim


# ── #4473: recognizing a bare, uninformative reason ────────────────────────


def test_is_bare_test_output_recognizes_the_exact_exit_code_shape() -> None:
    assert is_bare_test_output("headless smoke: exit=1")
    assert is_bare_test_output("headless smoke: exit=-1")
    assert is_bare_test_output("headless smoke reported SMOKE: fail")
    assert is_bare_test_output("headless smoke reported SMOKE: pass")


def test_is_bare_test_output_recognizes_empty_text() -> None:
    assert is_bare_test_output(None)
    assert is_bare_test_output("")
    assert is_bare_test_output("   ")


def test_is_bare_test_output_is_false_for_a_short_but_real_reason() -> None:
    """A genuine one-liner failure reason — not the specific placeholder
    shape — must never be treated as uninformative just because it's
    brief."""
    assert not is_bare_test_output("assert 1 == 2")
    assert not is_bare_test_output("nope")


def test_is_bare_test_output_is_false_for_a_real_diagnosis() -> None:
    real_evidence = format_evidence_block(
        extract_failure_evidence(_read("pytest_failure.log"))
    )
    assert not is_bare_test_output(real_evidence)
    # A CI story/triage write-up that merely MENTIONS "headless smoke"
    # mid-text (not as the WHOLE string) must never be caught by this.
    assert not is_bare_test_output(
        "CI run #123 failed.\nheadless smoke worker reported fail earlier "
        "today, but this is the real CI log with the actual pytest output:\n"
        + _read("pytest_failure.log")
    )
