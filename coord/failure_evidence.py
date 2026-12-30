"""Failure-evidence extractor (#4092).

The Test stage's smoke runner can chain several cargo (or pytest) stages in
one command. `coord.agent._tail_text` keeps only the first ~N and last ~M
characters of that combined log for display — generous enough for a short
run, but a multi-stage log that actually fails somewhere in the MIDDLE loses
exactly the lines that explain why.

This module runs over the FULL log, before any truncation, and returns a
small, structured :class:`FailureEvidence` record: which stage(s) failed,
the error lines that explain it (bounded to a few KB), and a handful of
boolean signals a downstream consumer can branch on without re-parsing text.
It is pure text analysis — no subprocess, no board/DB access — so it can run
in-process right where the full log is still in memory (`coord.agent.
run_plain_runner_command`) and be persisted as a plain dict on the smoke
assignment row for later readers (the fix briefing, `coord log`'s summary,
and the sibling triage pass) to read back without ever re-opening the log.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Mapping

#: Total budget (characters) for `FailureEvidence.errors` — generous enough
#: to carry a real rustc/pytest failure block (or several short ones), small
#: enough that persisting it alongside the assignment row never approaches
#: the sizes #715/#452 already cap `AgentAssignment` state at.
MAX_ERROR_BYTES = 8192

# ── Stage identification ─────────────────────────────────────────────────

#: The runner's own summary line, printed once at the end of a multi-stage
#: command when one or more stages failed — authoritative when present,
#: since the runner knows its own stage boundaries better than any regex
#: over its output can reconstruct after the fact.
_FAILED_STAGES_LINE_RE = re.compile(
    r"^FAILED STAGES \(stage order, first is likely root\):\s*(?P<stages>.+)$",
    re.MULTILINE,
)

#: Cargo's own per-stage failure markers — used when the runner printed no
#: `FAILED STAGES` summary (e.g. a bare `cargo test` with no wrapping
#: script). Matched in document order, which IS stage order: cargo stages
#: run sequentially, so whichever marker appears first in the log is the
#: root failure.
_CARGO_COULD_NOT_COMPILE_RE = re.compile(r"^error: could not compile `([^`]+)`.*$", re.MULTILINE)
_CARGO_TEST_FAILED_RE = re.compile(r"^error: test failed, to rerun pass `([^`]+)`.*$", re.MULTILINE)

#: pytest prints no per-stage marker at all — a bare `FAILED <nodeid>` short
#: summary line, or its closing tally ("1 failed, 41 passed in 1.23s"), is
#: the only reliable signal that *some* pytest run actually failed, so there
#: is exactly one "stage" to name: the pytest run itself. Deliberately NOT
#: matched on the "short test summary info" banner alone: with `-ra` (this
#: repo's own `addopts`) pytest prints that banner for every non-passed
#: outcome, including a plain SKIPPED — so a banner-only check would name
#: "pytest" as a failed stage on an all-green run that merely skipped tests.
_PYTEST_FAILED_LINE_RE = re.compile(r"^FAILED\s+(?!STAGES\b)\S", re.MULTILINE)
_PYTEST_FAILED_TALLY_RE = re.compile(r"\b[1-9]\d* failed\b")


def _parse_failed_stages(log: str) -> list[str]:
    # A multi-stage runner's own `test_command` is routinely echoed into the
    # log BEFORE it ever executes (a header line, a verbose `set -x`, a
    # `--help`/usage banner embedded in the script) — and that echoed
    # source text can itself contain the literal phrase "FAILED STAGES
    # (stage order, first is likely root): ..." as sample/template output,
    # with no real failure behind it. `.search()` (first match) would trust
    # that echo over the runner's REAL closing summary, which is always
    # printed last, after every stage has actually run. Collecting every
    # candidate and keeping the latest one handles both: a single real
    # summary (today's only exercised shape) is unaffected, and an echoed
    # header followed later by the real summary resolves to the real one.
    candidates: list[tuple[int, list[str]]] = []
    for mm in _FAILED_STAGES_LINE_RE.finditer(log):
        stages = [s.strip() for s in mm.group("stages").split(",") if s.strip()]
        if stages:
            candidates.append((mm.start(), stages))
    if candidates:
        return candidates[-1][1]

    matches = list(_CARGO_COULD_NOT_COMPILE_RE.finditer(log)) + list(
        _CARGO_TEST_FAILED_RE.finditer(log)
    )
    matches.sort(key=lambda mm: mm.start())
    stages: list[str] = []
    for mm in matches:
        name = mm.group(1)
        if name not in stages:
            stages.append(name)
    if stages:
        return stages

    if _PYTEST_FAILED_LINE_RE.search(log) or _PYTEST_FAILED_TALLY_RE.search(log):
        return ["pytest"]

    return []


# ── Error-line extraction ────────────────────────────────────────────────

#: A real per-site rustc diagnostic — excludes the two cargo top-level
#: summary lines above (those name the STAGE, not a specific error site;
#: they get their own one-line block below so they still show up as an
#: anchor without being double-matched here).
_RUSTC_ERROR_RE = re.compile(
    r"^error(\[E\d+\])?:(?!.*(?:could not compile|test failed, to rerun pass)).*$",
    re.MULTILINE,
)
_PANIC_RE = re.compile(r"^thread '.*' panicked at .*$", re.MULTILINE)
_TEST_RESULT_FAILED_RE = re.compile(r"^test result: FAILED\b.*$", re.MULTILINE)
_PYTEST_FAILED_RE = re.compile(r"^FAILED\s+(?!STAGES\b)\S.*$", re.MULTILINE)
_PYTEST_E_LINE_RE = re.compile(r"^E\s.*$", re.MULTILINE)
_CARGO_STAGE_MARKER_RE = re.compile(
    r"^error: (?:could not compile|test failed, to rerun pass) .*$", re.MULTILINE
)


def _line_offsets(lines: list[str]) -> list[int]:
    offsets = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    return offsets


def _collect_error_blocks(log: str) -> list[tuple[int, str]]:
    """Return `(offset, block_text)` pairs, one per matched error site, in
    document order — which is stage order, since stages run sequentially.
    """
    lines = log.splitlines()
    offsets = _line_offsets(lines)
    n = len(lines)
    blocks: list[tuple[int, str]] = []
    i = 0
    while i < n:
        line = lines[i]
        if _RUSTC_ERROR_RE.match(line):
            # rustc block: the error line, then up to 5 more lines — always
            # including the `-->` location line the issue calls out by
            # name — stopping at the first blank line once `-->` has been
            # seen (or after the fixed lookahead window, whichever first).
            block_lines = [line]
            j = i + 1
            seen_arrow = False
            limit = min(n, i + 6)
            while j < limit:
                nxt = lines[j]
                if nxt.strip() == "" and seen_arrow:
                    break
                block_lines.append(nxt)
                if nxt.lstrip().startswith("-->"):
                    seen_arrow = True
                j += 1
            blocks.append((offsets[i], "\n".join(block_lines)))
            i = j
        elif _PANIC_RE.match(line):
            # panic block: the `panicked at` line plus the assertion
            # message that follows it, stopping at the first blank line or
            # the `note: run with RUST_BACKTRACE=1...` boilerplate.
            block_lines = [line]
            j = i + 1
            limit = min(n, i + 5)
            while j < limit:
                nxt = lines[j]
                if nxt.strip() == "" or nxt.lstrip().startswith("note:"):
                    break
                block_lines.append(nxt)
                j += 1
            blocks.append((offsets[i], "\n".join(block_lines)))
            i = max(j, i + 1)
        elif (
            _TEST_RESULT_FAILED_RE.match(line)
            or _PYTEST_FAILED_RE.match(line)
            or _PYTEST_E_LINE_RE.match(line)
            or _CARGO_STAGE_MARKER_RE.match(line)
            # #4473 (review non-blocking): a pure ratchet failure has no
            # rustc/pytest error block of its own — without this, `errors`
            # stays empty and a fix briefing names the stage but quotes no
            # line explaining the bound it crossed.
            or _LOC_RATCHET_ROW_RE.match(line)
            or _RATCHET_RE.search(line)
        ):
            blocks.append((offsets[i], line))
            i += 1
        else:
            i += 1
    return blocks


def _apply_budget(blocks: list[tuple[int, str]], budget: int) -> str:
    """Concatenate *blocks* in document order (= stage order) until *budget*
    characters, so a budget cut always keeps the EARLIEST — i.e. first
    failing stage's — errors, never a later stage's.
    """
    ordered = sorted(blocks, key=lambda b: b[0])
    pieces: list[str] = []
    used = 0
    for _, text in ordered:
        sep = "" if not pieces else "\n\n"
        addition = sep + text
        if used + len(addition) > budget:
            remaining = budget - used - len(sep)
            if remaining > 20:
                pieces.append(sep + text[:remaining])
            break
        pieces.append(addition)
        used += len(addition)
    return "".join(pieces)


# ── Signals ───────────────────────────────────────────────────────────────

_RATCHET_RE = re.compile(r"may only shrink|grew from \d+ to \d+")

#: `scripts/backend_loc_ratchet.py`'s own tabular failure row — `<path>
#: <loc> <min> <max> OVER|UNDER` (quadraui#2452's own log: `quadraui-
#: binding-core/src 15537 15496 15536 OVER`). Never matched by
#: :data:`_RATCHET_RE`'s "may only shrink|grew from N to N" wording, since
#: that script reports its own OVER/UNDER verdict in a fixed-width table,
#: not that phrasing — a distinct ratchet shape, same underlying meaning
#: ("a tracked count drifted past its allowed bound").
_LOC_RATCHET_ROW_RE = re.compile(r"^\S+\s+\d+\s+\d+\s+\d+\s+(?:OVER|UNDER)\s*$", re.MULTILINE)

#: `tests/readme_truth.rs`'s own assertion wording (quadraui#2452:
#: `doesn't contain "60 primitive"`) — a generated-count-vs-README drift,
#: the same "a tracked count/baseline fell out of sync with source" shape
#: as the ratchet row above, just phrased as a quoted-string assertion
#: rather than a tabular row. Anchored to a nearby "readme"/"readme_truth"
#: mention (the panic's own `tests/readme_truth.rs:LINE:COL:` location, or
#: the assertion message itself naming "README") within a bounded,
#: newline-spanning window — a plain `assert!(out.contains("x"), "output
#: doesn't contain {:?}", "x")` in an unrelated behavioural test shares
#: this exact wording but never that context, and must not register as a
#: ratchet.
_README_TRUTH_RE = re.compile(
    r"readme(?:_truth)?.{0,200}?doesn't contain\s+\"[^\"]*\"", re.IGNORECASE | re.DOTALL,
)

# Deliberately narrow: a stage merely NAMED "cargo fmt --check"/"rustfmt" in
# a runner's own stage header is not evidence of a lint failure (every
# fixture's clean-pass stage list says "cargo fmt" whether or not it found
# anything) — only an actual clippy lint id or a real rustfmt diff does.
_LINT_RE = re.compile(r"clippy::|^Diff in ", re.MULTILINE)

#: Wire-types / generated-file staleness (quadraui#3200's CI check: "Wire
#: types (generated .pyi / .d.ts) staleness + type-check", fixed by one
#: `python3 scripts/gen_wire_types.py` run). Matches the check's own name,
#: the well-known regeneration script, or the generic "a generated
#: artifact is out of date" wording a `--check`-style regen script prints
#: — whichever the log actually carries. Anchored to "generated"/"wire
#: types"/a known extension rather than a bare "stale"/"out of date" alone,
#: which would false-positive on an unrelated cache/dependency message.
_GENERATED_STALE_RE = re.compile(
    r"wire types\s*\(generated"
    r"|gen_wire_types\.py"
    r"|generated[^\n]{0,80}\b(?:out[- ]of[- ]date|stale)\b"
    r"|\b(?:\.pyi|\.d\.ts)\b[^\n]{0,80}\b(?:out[- ]of[- ]date|stale)\b",
    re.IGNORECASE,
)
#: Per-target "ran zero tests" counterparts — every cargo workspace prints
#: one of these per target (a `src/main.rs` bin, a doc-test pass with no
#: examples, an empty integration binary routinely says `running 0 tests`
#: even on an all-green build), so a bare presence check would flag
#: `no_tests_ran` on the overwhelming majority of healthy multi-target runs.
_RUNNING_N_TESTS_RE = re.compile(r"running (\d+) tests?", re.IGNORECASE)
_COLLECTED_N_ITEMS_RE = re.compile(r"collected (\d+) items?", re.IGNORECASE)
_NO_TESTS_RAN_PHRASE_RE = re.compile(r"no tests ran", re.IGNORECASE)


# ── CI job-log infra signatures (#4282) ──────────────────────────────────

#: Known GitHub-Actions-runner/transport phrases proving the JOB's own
#: infrastructure failed before it ever produced a verdict about the
#: code — a lost/cancelled runner, no runner ever acquired, a network or
#: container setup failure. The ONE place this phrase list lives (#2096,
#: #4282 review): both `coord.failure_triage.ci_log_infra_verdict` (a CI
#: job's raw log) and `coord.ci_fix.triage_ci_failure` (which calls that
#: same function rather than keeping its own copy) check the SAME
#: known-phrase question through here, never two independently
#: maintained copies drifting apart the next time a new runner-failure
#: phrasing turns up. A false positive here means a real regression gets
#: rerun instead of fixed, so this stays a short, literal allow-list,
#: never a catch-all.
_INFRA_LOG_SIGNATURE_RE = re.compile(
    r"the\s+operation\s+was\s+canceled"
    r"|runner\s+has\s+received\s+a\s+shutdown\s+signal"
    r"|lost\s+communication\s+with\s+the\s+(?:server|runner)"
    r"|no\s+hosted\s+runner\s+(?:was\s+)?(?:ever\s+)?(?:acquired|available)"
    r"|could\s+not\s+resolve\s+host"
    r"|failed\s+to\s+start\s+the\s+container",
    re.IGNORECASE,
)


def infra_log_signature(log: str | None) -> str | None:
    """The matched :data:`_INFRA_LOG_SIGNATURE_RE` phrase in *log*, or
    ``None`` when it carries none (#4282)."""
    if not log:
        return None
    match = _INFRA_LOG_SIGNATURE_RE.search(log)
    return match.group(0) if match else None


@dataclass(frozen=True)
class FailureSignals:
    """Boolean signals a caller can branch on without re-parsing text."""

    compile_error: bool = False
    test_assertion: bool = False
    ratchet: bool = False
    lint: bool = False
    no_tests_ran: bool = False
    #: A generated-file/wire-types staleness check failed (#4262) — distinct
    #: from `ratchet` (a drifted COUNT) even though both are the same
    #: "mechanical, re-run the regen script" shape: this one names a stale
    #: ARTIFACT, never a number to re-baseline.
    generated_stale: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "compile_error": self.compile_error,
            "test_assertion": self.test_assertion,
            "ratchet": self.ratchet,
            "lint": self.lint,
            "no_tests_ran": self.no_tests_ran,
            "generated_stale": self.generated_stale,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object] | None) -> "FailureSignals":
        d = d or {}
        return cls(
            compile_error=bool(d.get("compile_error", False)),
            test_assertion=bool(d.get("test_assertion", False)),
            ratchet=bool(d.get("ratchet", False)),
            lint=bool(d.get("lint", False)),
            no_tests_ran=bool(d.get("no_tests_ran", False)),
            generated_stale=bool(d.get("generated_stale", False)),
        )


def _no_tests_ran(log: str) -> bool:
    """True only when NOTHING in the log actually ran a test — i.e. every
    `running N tests` / `collected N items` counterpart found is `N == 0`,
    or the log says so explicitly (`no tests ran`). A single zero-test
    target alongside another target that ran real tests is normal cargo
    workspace output, not a failure signal.
    """
    counts = [int(n) for n in _RUNNING_N_TESTS_RE.findall(log)] + [
        int(n) for n in _COLLECTED_N_ITEMS_RE.findall(log)
    ]
    if counts:
        return all(c == 0 for c in counts)
    return bool(_NO_TESTS_RAN_PHRASE_RE.search(log))


def _compute_signals(log: str) -> FailureSignals:
    compile_error = bool(_RUSTC_ERROR_RE.search(log)) or bool(
        _CARGO_COULD_NOT_COMPILE_RE.search(log)
    )
    test_assertion = bool(
        _PANIC_RE.search(log)
        or _TEST_RESULT_FAILED_RE.search(log)
        or _PYTEST_FAILED_RE.search(log)
        or "AssertionError" in log
    )
    ratchet = bool(
        _RATCHET_RE.search(log)
        or _LOC_RATCHET_ROW_RE.search(log)
        or _README_TRUTH_RE.search(log)
    )
    return FailureSignals(
        compile_error=compile_error,
        test_assertion=test_assertion,
        ratchet=ratchet,
        lint=bool(_LINT_RE.search(log)),
        no_tests_ran=_no_tests_ran(log),
        generated_stale=bool(_GENERATED_STALE_RE.search(log)),
    )


# ── The record ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FailureEvidence:
    """Structured record extracted from a full (pre-truncation) smoke log.

    Empty (`is_empty` True) for a clean pass — `extract_failure_evidence`
    always returns a record, never `None`, so a caller never has to
    special-case "no evidence was even attempted" vs. "evidence was
    attempted and found nothing".
    """

    failed_stages: tuple[str, ...] = ()
    errors: str = ""
    signals: FailureSignals = field(default_factory=FailureSignals)

    @property
    def is_empty(self) -> bool:
        return (
            not self.failed_stages
            and not self.errors.strip()
            and not any(self.signals.to_dict().values())
        )

    def to_dict(self) -> dict:
        return {
            "failed_stages": list(self.failed_stages),
            "errors": self.errors,
            "signals": self.signals.to_dict(),
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, object] | None) -> "FailureEvidence":
        if not d:
            return cls()
        raw_stages = d.get("failed_stages") or ()
        return cls(
            failed_stages=tuple(raw_stages),  # type: ignore[arg-type]
            errors=str(d.get("errors") or ""),
            signals=FailureSignals.from_dict(d.get("signals")),  # type: ignore[arg-type]
        )


def extract_failure_evidence(
    log: str | None, *, max_error_bytes: int = MAX_ERROR_BYTES
) -> FailureEvidence:
    """Extract a :class:`FailureEvidence` record from the FULL *log* text —
    call this BEFORE any truncation (e.g. `coord.agent._tail_text`) so the
    evidence always reflects content that may otherwise be discarded.
    """
    text = log or ""
    failed_stages = _parse_failed_stages(text)
    blocks = _collect_error_blocks(text)
    errors = _apply_budget(blocks, max_error_bytes)
    signals = _compute_signals(text)
    return FailureEvidence(failed_stages=tuple(failed_stages), errors=errors, signals=signals)


def format_evidence_block(evidence: FailureEvidence) -> str:
    """Render *evidence* as a self-delimited text block suitable for
    splicing into a truncated log display (between the kept head and tail)
    — returns `""` for an empty record so a caller can splice
    unconditionally without an extra `if evidence.is_empty` check at the
    call site.
    """
    if evidence.is_empty:
        return ""
    stages = ", ".join(evidence.failed_stages) if evidence.failed_stages else "(stage not identified)"
    active_signals = [name for name, val in evidence.signals.to_dict().items() if val]
    signal_text = ", ".join(active_signals) if active_signals else "none"
    lines = [
        "--- extracted failure evidence (full log, before truncation) ---",
        f"failed stages (order, first likely root): {stages}",
        f"signals: {signal_text}",
        "",
        evidence.errors.rstrip("\n"),
        "--- end extracted failure evidence ---",
    ]
    return "\n".join(lines)


def render_persisted_test_output(
    raw_evidence: Mapping[str, object] | None, context: str
) -> str:
    """#4473: the text to persist to a leg's ``test_output`` store —
    structured evidence first (when the daemon has it), the raw log tail
    that preceded the ``SMOKE:`` marker second.

    *raw_evidence* is a plain-runner leg's own ``FailureEvidence.to_dict()``
    (`coord.agent.PlainRunnerVerdict.failure_evidence`, exposed on the
    agent's ``/status`` wire and reachable here as
    ``entry.get("failure_evidence")`` in `coord.notify`), extracted from the
    FULL pre-truncation log on the WORKER machine. *context* is whatever
    :func:`coord.progress._extract_smoke_verdict_from_text` captured as the
    text preceding the marker — itself truncated a SECOND time
    (`coord.revalidate._tail`, 4000 chars) independently of
    `coord.agent._tail_text`'s own 8000-char splice, which can drop the
    evidence block entirely when the kept tail is long (#4473: this is
    exactly how a tripped ratchet buried in the omitted middle of a
    multi-stage log reached a fix briefing as nothing but
    ``"headless smoke: exit=1"``).

    Rendering *raw_evidence* here, on the daemon side, at verdict-recording
    time — rather than trusting it survived two independent re-truncations
    of the log text — means the diagnosis reaches `test_output` even when
    *context* itself did not carry it. Returns *context* unchanged when
    *raw_evidence* is empty/absent, or when its rendered block is already
    present in *context* verbatim (the common case: a short log needs no
    splicing at all, so duplicating it here would just double the text a
    fix worker has to read).
    """
    evidence = FailureEvidence.from_dict(raw_evidence) if raw_evidence else FailureEvidence()
    block = format_evidence_block(evidence)
    if not block or block in context:
        return context
    separator = "\n\n" if context.strip() else ""
    return f"{block}{separator}{context}"


#: The delimiters `format_evidence_block` wraps its output in — matched
#: here, verbatim, rather than re-deriving the block from scratch.
_RENDERED_EVIDENCE_BLOCK_RE = re.compile(
    r"--- extracted failure evidence \(full log, before truncation\) ---\n"
    r".*?\n"
    r"--- end extracted failure evidence ---",
    re.DOTALL,
)


def extract_rendered_evidence_block(text: str) -> str | None:
    """The already-rendered :func:`format_evidence_block` output embedded
    verbatim in *text*, when present — `None` otherwise.

    `extract_failure_evidence` is written to scan a RAW log for failure
    markers (`FAILED STAGES (stage order, first is likely root):`, a ratchet
    line, a rustc/pytest error block, …). Running it again over text that is
    already a RENDERED block (`format_evidence_block`'s own
    "failed stages (order, first likely root): …" / "signals: …" summary
    lines) mis-parses it: the rendered wording never matches the raw-log
    regexes, so re-extraction silently returns an empty record (#4473 fan-
    out composition). Pulling the block back out verbatim instead of
    re-deriving it sidesteps that mismatch — a caller composing evidence
    from text that may itself already be a rendered block (e.g.
    `coord.smoke._write_fanout_failure_evidence` reading a leg's persisted
    `test_output`) should prefer this over calling `extract_failure_evidence`
    on it directly.
    """
    match = _RENDERED_EVIDENCE_BLOCK_RE.search(text)
    return match.group(0) if match else None


#: #4473: text short/uninformative enough that handing it to a fix worker
#: as "test output" is actively misleading — a bare exit-code reason, not a
#: diagnosis. Matched against the WHOLE (stripped) string, so a real
#: evidence block or CI story that happens to mention "headless smoke"
#: somewhere mid-text is never caught by this.
_BARE_SMOKE_REASON_RE = re.compile(
    r"^headless smoke"
    r"(?:\s*:\s*exit=-?\d+)?"
    r"(?:\s+reported\s+SMOKE:\s*(?:fail(?:ed|ure)?|pass(?:ed)?))?"
    r"\.?$",
    re.IGNORECASE,
)


def is_bare_test_output(text: str | None) -> bool:
    """#4473: True when *text* is empty, whitespace-only, or matches the
    bare ``"headless smoke[: exit=N]"`` exit-code shape — i.e. a caller
    about to hand *text* to a fix worker as "test output" would actually
    be handing over a placeholder.

    Deliberately does NOT also flag "merely short" text: a genuine Test-
    stage failure reason can be a one-liner too (a plain assertion message,
    a one-sentence CI/acceptance/UAT write-up) and must never be treated as
    uninformative just because it is brief — only the SPECIFIC placeholder
    shape coordinator code itself emits is ever caught here.
    """
    stripped = (text or "").strip()
    if not stripped:
        return True
    return bool(_BARE_SMOKE_REASON_RE.match(stripped))


# ── Failure fingerprinting ───────────────────────────────────────────────

#: How many extracted error lines feed the fingerprint. Enough to separate
#: two genuinely different failures in the same stage, few enough that a
#: long cascade of follow-on errors (whose tail varies run to run) does not
#: make the same root failure fingerprint differently each time.
SIGNATURE_ERROR_LINES = 6

#: Volatile fragments that say nothing about WHICH failure this is — line/
#: column numbers, elapsed times, per-run temp dirs, hashes, pids.
_SIG_TMP_PATH_RE = re.compile(r"(?:/private)?/(?:tmp|var/folders)/\S+")
_SIG_HEX_RE = re.compile(r"\b[0-9a-f]{7,}\b")
_SIG_DIGITS_RE = re.compile(r"\d+")


def _normalize_signature_line(line: str) -> str:
    text = _SIG_TMP_PATH_RE.sub("<tmp>", line.strip())
    text = _SIG_HEX_RE.sub("<hex>", text)
    text = _SIG_DIGITS_RE.sub("N", text)
    return " ".join(text.split())


def failure_signature(evidence: FailureEvidence) -> str:
    """A stable, bounded fingerprint of *which* failure this is.

    Two runs of the same underlying defect — on different machines, at
    different clock times, in different temp dirs, with different line
    numbers in the surrounding noise — fingerprint identically; two
    different defects do not. Returns ``""`` for an empty record, so a
    caller can never key anything off "no evidence at all".

    Deliberately derived from the already-extracted
    :class:`FailureEvidence` rather than the raw log: the extractor has
    already thrown away the parts of a log that vary per run (timestamps,
    progress bars, machine names), which is exactly what a fingerprint must
    not depend on.
    """
    if evidence.is_empty:
        return ""
    parts = ["stages:" + "|".join(evidence.failed_stages)]
    lines = [
        norm
        for norm in (
            _normalize_signature_line(raw)
            for raw in evidence.errors.splitlines()
        )
        if norm
    ]
    parts.extend(lines[:SIGNATURE_ERROR_LINES])
    digest = hashlib.sha256("\n".join(parts).encode("utf-8", "replace")).hexdigest()
    return digest[:16]
