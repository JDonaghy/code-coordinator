"""GitHub Actions backend for :mod:`coord.ci_store`.

Fetches via :func:`coord.github_ops.get_pr_checks` (``gh pr checks <number>
--repo <slug> --json …`` — #1483: the single ``gh`` sink lives in
``github_ops``, not here) and maps the response to
:class:`coord.ci_store.CheckRun`.  Results are cached per-(repo, number) for
``cache_ttl`` seconds so the merge gate (which may iterate over many PRs)
doesn't hammer ``gh`` — the cost of a stale read in the gate path is at most
one wasted retry, and the user will re-run ``coord merge`` anyway.
"""

from __future__ import annotations

import dataclasses
import json
import re
import subprocess
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from coord import github_ops
from coord.ci_store import (
    CheckRun,
    CIFailureDetail,
    JobRun,
    JobStep,
    RerunOutcome,
    RunSummary,
    failed_checks,
    is_verdictless_job,
)
from coord.forge_availability import record_ci_check_fetch


def _parse_ts(raw: str | None) -> float | None:
    """Parse an ISO-8601 timestamp from gh (e.g. ``2026-05-24T12:34:56Z``).

    Returns ``None`` for empty / unparseable input — gh emits an empty string
    when the field is unknown rather than omitting the JSON key.
    """
    if not raw:
        return None
    try:
        # gh emits Zulu; datetime.fromisoformat accepts the +00:00 form.
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


# #1564: `gh pr checks --json` has no `conclusion` field, and its `state`
# field is a per-check *verdict* (SUCCESS/FAILURE/SKIPPED/...), not a
# lifecycle phase — feeding `state` through a QUEUED/IN_PROGRESS/COMPLETED
# normaliser made every check fall through to the "unknown → in_progress"
# branch forever, so `failed_checks()` (which only looks at `status ==
# "completed"` checks) never evaluated anything and the gate blocked every
# merge unconditionally. `bucket` is gh's own normalisation of `state` into
# pass / fail / pending / skipping / cancel and is exactly the lifecycle +
# verdict split CheckRun wants: `pending` is the only in-flight bucket,
# everything else is a completed verdict.
_BUCKET_CONCLUSIONS: dict[str, str] = {
    "pass": "success",
    "fail": "failure",
    "skipping": "skipped",
    "cancel": "cancelled",
}


# #1851: an Actions check `link` is either a *run* URL
# (".../actions/runs/{run_id}") or a *job* URL
# (".../actions/runs/{run_id}/job/{job_id}") depending on whether the check
# has a job breakdown yet. `gh run rerun` takes the *run* id specifically —
# taking the last path segment (the pre-#1851 behaviour of the `run_id` field
# below) silently grabs the job id off a job URL instead. Nothing before
# #1851 ever read `CheckRun.run_id` (see the Phase 1 header in
# `coord/ci_store.py`), so fixing the extraction here has no back-compat
# concern.
_RUN_ID_RE = re.compile(r"/runs/(\d+)")

# #4070: the job-URL shape the comment above already names
# (".../actions/runs/{run_id}/job/{job_id}") — distinct from `_RUN_ID_RE`,
# which matches the run id present in EITHER URL shape. Only a check whose
# link already points at a specific job (typically one that's in flight, or
# has a single job behind it) matches; a bare run URL leaves `CheckRun.
# job_id` at its `""` default, same as any other non-Actions check link.
_JOB_ID_RE = re.compile(r"/runs/\d+/job/(\d+)")


# #3114: bound on the log excerpt threaded into a ci-fix briefing — "last
# ~200 lines or ~8KB, whichever is smaller" per the issue's fix shape. A
# fetched job log can run to many MB; a briefing is a chat message, not a
# log viewer, and a worker that needs more than this can still read the
# full log itself (see `build_ci_failure_detail`'s `run_url`).
CI_FIX_LOG_MAX_LINES = 200
CI_FIX_LOG_MAX_BYTES = 8192


def _bound_log_excerpt(
    text: str, *, max_lines: int = CI_FIX_LOG_MAX_LINES, max_bytes: int = CI_FIX_LOG_MAX_BYTES,
) -> tuple[str, bool]:
    """Truncate *text* to the last *max_lines* lines AND *max_bytes* bytes,
    whichever is smaller (#3114).

    *max_lines*/*max_bytes* default to :data:`CI_FIX_LOG_MAX_LINES`/
    :data:`CI_FIX_LOG_MAX_BYTES` — every pre-#4566 call site that doesn't
    pass them keeps the exact same single-check budget. A smaller override
    lets :func:`build_ci_failure_details` divide that budget across
    however many checks are failing at once, instead of spending the full
    single-check budget once per check.

    Returns ``(excerpt, truncated)`` — *truncated* is ``True`` iff either
    bound actually cut something, so the caller can make the cut visible in
    the briefing text rather than silently handing over a partial log.

    Position-based (keeps the TAIL). Superseded as the primary extraction
    path by :func:`_extract_relevant_log_lines` (#3245) — for any job whose
    final step is a shell script, the tail is the runner echoing the
    script's own source and post-job cleanup, not the error. Kept as a
    small, independently-useful bounding primitive: :func:`_extract_relevant_
    log_lines` falls back to it for the pathological case of a single
    matched diagnostic line that alone exceeds the budget.
    """
    lines = text.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        truncated = True
    excerpt = "\n".join(lines)
    encoded = excerpt.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        encoded = encoded[-max_bytes:]
        excerpt = encoded.decode("utf-8", errors="replace")
        truncated = True
    return excerpt, truncated


# #3245: patterns behind `_extract_relevant_log_lines`'s priority tiers.
# `##[error]` is GitHub Actions' own annotation syntax — always this exact
# literal. The Rust diagnostic patterns are intentionally case-sensitive and
# require a preceding word boundary: `\berror(\[E\d+\])?:` matches rustc's
# `error:`/`error[E0433]:` but not the runner's OWN (capitalized) "Warning:
# Node.js 16 actions are deprecated" notices or a word merely ending in
# "...error:" (no boundary immediately before "error" in e.g. "TypeError:").
# Same reasoning for `\bwarning:` staying lowercase-only.
_ERROR_ANNOTATION_RE = re.compile(r"##\[error\]")
_RUST_ERROR_RE = re.compile(r"\berror(\[E\d+\])?:")
_RUST_LOCATION_RE = re.compile(r"-->")
_RUST_WARNING_RE = re.compile(r"\bwarning:")

# #3456: GitHub Actions appends this EXACT line to every failing step's log,
# regardless of what actually failed — it is the annotation `_ERROR_
# ANNOTATION_RE` would otherwise happily match as tier-1 signal, and on a
# job whose real failure produces no OTHER `##[error]` line (e.g. a `cargo
# test` failure — rustc's own test-harness panic output carries no `##[
# error]` prefix at all), this generic wrapper line was the ONLY thing
# selected: "exit code 1", not the failing test. Excluded from the
# `annotation` tier entirely so the more specific `rust_test_failure` tier
# below (or, failing that, `no_diagnostics_matched`) wins instead.
_EXIT_CODE_ANNOTATION_RE = re.compile(r"##\[error\]Process completed with exit code \d+\.?\s*$")

# #3456: a rust test-harness failure never carries a `##[error]` prefix, so
# none of it was reachable by any tier before this — the harness prints a
# per-test `---- <test path> stdout ----` header immediately followed by the
# `panicked at ...` message, then (once every test has run) a `failures:`
# roll-up naming every failing test, then a final `test result: FAILED. ...`
# summary line. All four are treated as one priority tier: whichever of
# them shows up is unambiguously more useful than the generic exit-code
# annotation above.
_RUST_TEST_STDOUT_HEADER_RE = re.compile(r"^-+\s.*\sstdout\s-+\s*$")
_RUST_PANICKED_RE = re.compile(r"panicked at")
_RUST_TEST_RESULT_RE = re.compile(r"\btest result: FAILED\b")
_RUST_FAILURES_HEADER_RE = re.compile(r"^failures:\s*$")

# How many lines past a matched rust-diagnostic line to look for its `-->`
# location before giving up — rustc always emits it on the very next
# non-blank line; a small window tolerates the odd blank line without
# accidentally stealing a `-->` that belongs to a LATER diagnostic.
_RUST_LOCATION_LOOKAHEAD = 4

# How many lines past a `---- <test> stdout ----` header to sweep into the
# same unit — enough to capture the `thread '...' panicked at ...:LINE:COL:`
# line plus a short assertion message, without running so far that a SECOND
# test's header (or unrelated harness noise) gets swept in too.
_RUST_TEST_FAILURE_LOOKAHEAD = 6


def _select_diagnostic_units(lines: list[str]) -> tuple[
    list[list[str]], list[list[str]], list[list[str]], list[list[str]]
]:
    """Classify *lines* into (annotation, rust_test_failure, rust_diagnostic,
    warning) unit lists, each unit a small list of original line strings
    kept atomic so budget truncation never splits an `error:`/`-->` pair —
    or a rust test panic header/message pair — apart (#3245, #3456).

    Each source line is claimed by at most one bucket, checked in priority
    order, so a line matching a higher-priority pattern is never
    double-counted by a lower one.
    """
    claimed: set[int] = set()

    annotation: list[list[str]] = []
    for i, line in enumerate(lines):
        # #3456: the generic "step failed" wrapper line is deliberately
        # never claimed here (see `_EXIT_CODE_ANNOTATION_RE`'s comment) —
        # left unclaimed (not even added to `claimed`) since nothing else
        # matches it anyway.
        if _EXIT_CODE_ANNOTATION_RE.search(line):
            continue
        if _ERROR_ANNOTATION_RE.search(line):
            annotation.append([line])
            claimed.add(i)

    # #3456: rust test-harness failures — a stdout header sweeps in the
    # panic message that follows it; a bare `panicked at`/`test result:
    # FAILED`/`failures:` line (no preceding header, e.g. a `cargo run`
    # panic outside the test harness) stands alone as its own unit.
    rust_test_failure: list[list[str]] = []
    for i, line in enumerate(lines):
        if i in claimed:
            continue
        if _RUST_TEST_STDOUT_HEADER_RE.match(line.strip()):
            claimed.add(i)
            unit = [line]
            end = min(i + 1 + _RUST_TEST_FAILURE_LOOKAHEAD, len(lines))
            for j in range(i + 1, end):
                if j in claimed:
                    break
                candidate = lines[j]
                if not candidate.strip() or _RUST_TEST_STDOUT_HEADER_RE.match(candidate.strip()):
                    # Blank line or the next test's header — stop before
                    # sweeping in unrelated content.
                    break
                unit.append(candidate)
                claimed.add(j)
            rust_test_failure.append(unit)
        elif (
            _RUST_PANICKED_RE.search(line)
            or _RUST_TEST_RESULT_RE.search(line)
            or _RUST_FAILURES_HEADER_RE.match(line.strip())
        ):
            claimed.add(i)
            rust_test_failure.append([line])

    rust_diag: list[list[str]] = []
    for i, line in enumerate(lines):
        if i in claimed or not _RUST_ERROR_RE.search(line):
            continue
        claimed.add(i)
        unit = [line]
        for j in range(i + 1, min(i + 1 + _RUST_LOCATION_LOOKAHEAD, len(lines))):
            if j in claimed:
                break
            candidate = lines[j]
            if _ERROR_ANNOTATION_RE.search(candidate) or _RUST_ERROR_RE.search(candidate):
                # Ran into the next diagnostic without finding a location —
                # don't steal ITS line as if it were this one's `-->`.
                break
            if _RUST_LOCATION_RE.search(candidate):
                unit.append(candidate)
                claimed.add(j)
                break
        rust_diag.append(unit)

    warning: list[list[str]] = []
    for i, line in enumerate(lines):
        if i in claimed or not _RUST_WARNING_RE.search(line):
            continue
        claimed.add(i)
        warning.append([line])

    return annotation, rust_test_failure, rust_diag, warning


def _extract_relevant_log_lines(
    text: str, *, max_lines: int = CI_FIX_LOG_MAX_LINES, max_bytes: int = CI_FIX_LOG_MAX_BYTES,
) -> tuple[str, bool, bool]:
    """Select the diagnostic-relevant lines out of *text* (a job's full CI
    log) instead of bounding by tail position (#3245).

    *max_lines*/*max_bytes* (#4566) default to the module-wide :data:`
    CI_FIX_LOG_MAX_LINES`/:data:`CI_FIX_LOG_MAX_BYTES` constants, so every
    pre-#4566 call renders byte-identical output; :func:`
    build_ci_failure_details` passes a smaller per-check share of that
    budget when several checks are failing at once.

    For any GitHub Actions job whose final step is a shell script, the tail
    is the runner echoing the script's own source plus post-job cleanup —
    not the error. The real `error[E...]:`/`##[error]` lines can sit
    hundreds of lines earlier and were being silently dropped by the old
    position-based :func:`_bound_log_excerpt` cut.

    Extraction is by relevance, in priority order, matching the issue's fix
    shape:

    1. ``##[error]`` GitHub Actions annotation lines — EXCEPT the generic
       ``Process completed with exit code N.`` wrapper GitHub Actions
       appends to every failing step regardless of cause (#3456): it
       carries zero diagnostic value, and on a job whose real failure
       never emits any OTHER ``##[error]`` line (a rust test panic, say),
       it used to be the ONLY thing this function ever surfaced.
    2. Rust test-harness failures (#3456) — a ``---- <test> stdout ----``
       header (with the ``panicked at ...`` message that follows it), a
       bare ``panicked at`` line, a ``failures:`` roll-up, or the final
       ``test result: FAILED`` summary line
    3. Rust compiler diagnostics — ``error[E....]:``/``error:`` paired with
       the ``-->`` file:line that follows
    4. ``warning:`` lines, only if budget remains after 1-3

    Everything else — including the runner's own echo of a script step's
    source and post-job cleanup, and the excluded exit-code wrapper line —
    is never a candidate, because it can only ever match one of these
    patterns by (extremely unlikely) coincidence.

    Returns ``(excerpt, truncated, matched)``:

    - *matched* is ``False`` when nothing in any tier matched anywhere in
      *text* — the caller renders an explicit "no diagnostics" note rather
      than a misleadingly-empty excerpt. Note this can now be ``False`` for
      a log whose ONLY `##[error]` line was the excluded exit-code wrapper —
      correctly so, since that line alone told the caller nothing a
      "no diagnostics matched" note doesn't already convey just as well.
    - *truncated* is ``True`` when the matched units together exceed
      :data:`CI_FIX_LOG_MAX_LINES`/:data:`CI_FIX_LOG_MAX_BYTES` and lower-
      priority units (warnings first, then any earlier-tier overflow) had
      to be dropped to fit — same "make the cut visible" contract as
      :func:`_bound_log_excerpt`.
    """
    lines = text.splitlines()
    annotation, rust_test_failure, rust_diag, warning = _select_diagnostic_units(lines)
    units = annotation + rust_test_failure + rust_diag + warning
    if not units:
        return "", False, False

    kept: list[str] = []
    truncated = False
    for unit in units:
        candidate = kept + unit
        joined = "\n".join(candidate)
        if (
            len(candidate) > max_lines
            or len(joined.encode("utf-8", errors="replace")) > max_bytes
        ):
            truncated = True
            break
        kept = candidate

    if not kept:
        # Even the single highest-priority unit alone exceeds the budget
        # (a pathologically long line) — show a bounded slice of it rather
        # than an empty excerpt next to `matched=True`.
        excerpt, _ = _bound_log_excerpt(
            "\n".join(units[0]), max_lines=max_lines, max_bytes=max_bytes,
        )
        return excerpt, True, True

    return "\n".join(kept), truncated, True


def _failing_step(job: JobRun) -> JobStep | None:
    """First step of *job* whose conclusion isn't affirmatively benign —
    mirrors :class:`coord.ci_store.CheckRun`'s own success/skipped/neutral
    allow-list (#1525's fail-closed posture), one level down.

    Deliberately includes ``"neutral"`` in the benign set, unlike
    :func:`coord.ci_store.is_verdictless_job`'s own allow-list
    (``None``/``"success"``/``"skipped"`` — no ``"neutral"``). The two ask
    different questions: ``is_verdictless_job`` decides whether a whole
    JOB'S failure counts as infra noise that shouldn't cost a retry-budget
    spend, whereas this decides which single STEP to point a human/worker
    at as THE failing one — and GitHub itself doesn't treat a "neutral"
    step conclusion as a failure, so it shouldn't be singled out as one
    here even on a job that ``is_verdictless_job`` would still count as
    verdicted. Kept separate on purpose; not a bug to reconcile.
    """
    return next(
        (s for s in job.steps if s.conclusion not in (None, "success", "skipped", "neutral")),
        None,
    )


def _job_and_step_for_check(
    ci_store: object, repo: str, check: "CheckRun",
) -> tuple[JobRun | None, JobStep | None]:
    """Resolve *check*'s matching job (by name, falling back to the sole job
    on the run when none matched by name) and that job's failing step.

    The one place :func:`build_ci_failure_detail` and :func:`
    build_ci_failure_details` both resolve a check to a job/step — kept as
    ONE function so the two can never drift on how that resolution works
    (#2096).
    """
    job: JobRun | None = None
    if check.run_id:
        jobs = ci_store.list_jobs_for_run(repo, check.run_id) or []
        job = next((j for j in jobs if j.name == check.name), None)
        if job is None and len(jobs) == 1:
            job = jobs[0]
    step = _failing_step(job) if job is not None else None
    return job, step


def _run_url_for_check(repo: str, check: "CheckRun") -> str:
    """*check*'s own link, or a synthesized run URL off ``check.run_id`` when
    it has none — shared by :func:`build_ci_failure_detail` and :func:`
    build_ci_failure_details` (#2096, see :func:`_job_and_step_for_check`)."""
    return check.url or (
        f"https://github.com/{repo}/actions/runs/{check.run_id}" if check.run_id else ""
    )


def build_ci_failure_detail(
    ci_store: object, repo: str, pr_number: int,
) -> CIFailureDetail | None:
    """Best-effort structured detail behind a CONFIRMED CI failure (#3114):
    the failing job name, failing step name, a bounded log excerpt, and the
    run URL — the detail a ci-fix briefing used to lack entirely (see the
    issue's evidence: a worker had to spend 82 turns rediscovering a
    one-line fix the coordinator already had ``list_jobs_for_run`` data for).

    Only ever called at CI-fix dispatch time (``coord.commands.merge.
    _dispatch_ci_fixes``) for an entry ``coord.ci_fix.dispatch_precheck``
    has already confirmed is otherwise dispatch-eligible, and only once per
    distinct ``branch_head_sha`` — never on the polling path, the same
    scoping ``coord.merge_queue._ci_infra_reason`` already established for
    :meth:`~coord.ci_store.CiStore.list_jobs_for_run`. A repeat ``coord
    merge`` tick against the SAME still-failing SHA (dispatch declined for
    a reason unrelated to CI — see ``dispatch_precheck``'s docstring) reuses
    the cached result instead of calling this again — see
    ``QueuedMerge.ci_fix_detail_sha``/``ci_fix_detail_json``. *ci_store* is
    duck-typed (not annotated as :class:`coord.ci_store.CiStore` to avoid an
    import cycle) — anything exposing ``list_checks_for_pr``/
    ``list_jobs_for_run`` works, matching how ``_ci_infra_reason`` treats it.

    Fails soft throughout, same false-negative bias as
    :func:`coord.merge_queue._ci_infra_reason`: returns ``None`` when there
    is no completed failing check, no job matched the failing check, or ANY
    read along the way raises (a throttled/rate-limited ``gh``, a malformed
    job id, a missing method on a duck-typed stub, ...). The caller falls
    back to the plain ``checks_summary`` text exactly as if this function
    didn't exist — this is enrichment, never a dispatch precondition.

    Best-effort in a second sense too: when more than one check is
    simultaneously failing, this describes only ONE of them (``next((c for
    c in failed if c.run_id), failed[0])`` below — the first with a
    readable run id, or else the first failing check period). The plain
    ``checks_summary``/``ev.message`` one-liner the caller always falls
    back to (``coord.merge_queue.process``'s ``", ".join(...)``) can name
    several failing checks at once; this function's "## CI failure detail"
    section may therefore describe a different job/step than the ones that
    summary line enumerates. Not incorrect — just incomplete when the
    failure isn't isolated to a single check.
    """
    try:
        checks = ci_store.list_checks_for_pr(repo, pr_number)
        failed = failed_checks(checks)
        if not failed:
            return None
        check = next((c for c in failed if c.run_id), failed[0])
        job, step = _job_and_step_for_check(ci_store, repo, check)
        log_excerpt = ""
        truncated = False
        no_diagnostics_matched = False
        if job is not None and job.job_id:
            raw_log = github_ops.get_job_log(repo, job.job_id)
            log_excerpt, truncated, matched = _extract_relevant_log_lines(raw_log)
            # A fetch that came back with SOME text but nothing that matched
            # any priority tier is the "tail hides the summary" case this
            # was built to avoid silently mishandling (#3245) — distinct
            # from a plain empty/failed fetch, which leaves log_excerpt ""
            # with nothing to say beyond that (the pre-existing behaviour).
            no_diagnostics_matched = bool(raw_log) and not matched
        run_url = _run_url_for_check(repo, check)
        # #4282: decide "did this job ever produce a verdict about the
        # code" from job/step METADATA (`is_verdictless_job`, #1892's own
        # two known never-assigned-a-runner/died-on-setup signatures),
        # never from whether `log_excerpt` happens to be empty — that
        # excerpt is already filtered down to rustc/`##[error]`/Rust-test-
        # harness shapes by `_extract_relevant_log_lines` above, so a real
        # failure in any other framework (pytest, jest, go test, mypy,
        # ruff, ...) comes back empty too and must not read as "no verdict".
        verdictless_job = is_verdictless_job(check, job)
        return CIFailureDetail(
            check_name=check.name,
            job_name=job.name if job is not None else "",
            step_name=step.name if step is not None else "",
            log_excerpt=log_excerpt,
            run_url=run_url,
            truncated=truncated,
            no_diagnostics_matched=no_diagnostics_matched,
            verdictless_job=verdictless_job,
        )
    except Exception:  # noqa: BLE001 — best-effort enrichment (#3114), same
        # posture as `_ci_infra_reason`'s classification-only catch: a
        # throttled/rate-limited/malformed read here must degrade to "no
        # detail available", never block or delay the actual dispatch.
        return None


# #4566: a GitHub Actions log line is timestamp-prefixed
# (`2026-05-24T12:34:56.1234567Z <content>`) — strip that prefix before
# matching any of the group/shell/env markers below, which are otherwise
# exact-text matches on `<content>` alone.
_LOG_TS_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z\s?")

# #4566: inside a `##[group]<step name>` / `##[endgroup]` block, GitHub
# Actions prints the step's `env:` mapping (when non-empty) as this exact
# two-space-indented `key: value` shape, one pair per line, immediately
# after a bare `env:` line.
_LOG_ENV_PAIR_RE = re.compile(r"^  (\S+):\s?(.*)$")


def _strip_log_ts(line: str) -> str:
    """Strip a GitHub Actions log line's leading ISO-8601 timestamp, if
    present (#4566) — see :data:`_LOG_TS_PREFIX_RE`."""
    return _LOG_TS_PREFIX_RE.sub("", line, count=1)


def _extract_step_command(raw_log: str, step_name: str) -> tuple[str, str]:
    """Best-effort extraction of the exact command GitHub Actions ran for
    the step named *step_name*, straight out of *raw_log*'s own
    ``##[group]<step name>`` / ``##[endgroup]`` block (#4566) — the same
    text GitHub's own log viewer renders as that step's collapsed "Run ..."
    section. Never reads the workflow YAML itself — this module has no
    fetch path for that file at all, only the job's already-fetched log
    text (:func:`coord.github_ops.get_job_log`).

    For a ``run:`` step, GitHub always echoes inside that block, in order:
    the command text itself (one or more lines), a ``shell: ...`` line,
    then — only when the step's ``env:`` mapping is non-empty — a bare
    ``env:`` line followed by indented ``  KEY: value`` pairs. A step with
    no ``shell:`` line at all (a composite/``uses:`` action) has no single
    command to show.

    Returns ``(command, unavailable_reason)`` — exactly one is non-empty.
    *command* is every env pair as a space-joined, sorted ``KEY=value``
    prefix (ready to paste into a shell) followed by the command text;
    *unavailable_reason* explains, in prose, why no command could be read
    — a missing/empty log, no matching group header, or a step that isn't
    a ``run:`` step — so a briefing can say so explicitly rather than
    rendering nothing and leaving the gap silent.
    """
    if not raw_log:
        return "", "no job log was fetched for this check"
    if not step_name:
        return "", "no failing step was identified for this check"
    lines = [_strip_log_ts(ln) for ln in raw_log.splitlines()]
    header = f"##[group]{step_name}"
    start = next((i for i, ln in enumerate(lines) if ln.strip() == header), None)
    if start is None:
        return "", (
            f"could not locate a log group for step {step_name!r} — no "
            "matching `##[group]` header in the fetched log"
        )
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip() == "##[endgroup]"),
        len(lines),
    )
    block = lines[start + 1 : end]

    command_lines: list[str] = []
    shell_idx: int | None = None
    for i, ln in enumerate(block):
        if ln.strip().startswith("shell:"):
            shell_idx = i
            break
        command_lines.append(ln)
    if shell_idx is None:
        return "", (
            f"step {step_name!r} is not a `run:` step (no `shell:` line in "
            "its log group) — no command to reproduce"
        )

    command_text = "\n".join(ln for ln in command_lines if ln.strip())
    if not command_text:
        return "", f"step {step_name!r}'s log group had no command text"

    env: dict[str, str] = {}
    i = shell_idx + 1
    if i < len(block) and block[i].strip() == "env:":
        i += 1
        while i < len(block):
            match = _LOG_ENV_PAIR_RE.match(block[i])
            if not match:
                break
            env[match.group(1)] = match.group(2)
            i += 1

    env_prefix = " ".join(f"{k}={v}" for k, v in sorted(env.items()))
    command = f"{env_prefix} {command_text}" if env_prefix else command_text
    return command, ""


# #4566: total log-excerpt budget across EVERY failing check's excerpt in
# :func:`build_ci_failure_details`, divided evenly by however many checks
# are failing — a PR with several red checks at once must not multiply the
# existing single-check :data:`CI_FIX_LOG_MAX_LINES`/:data:`
# CI_FIX_LOG_MAX_BYTES` budget by however many of them there are. Floored
# so the split never goes so low a single check's excerpt becomes useless.
CI_FIX_MULTI_CHECK_LOG_MIN_LINES = 20
CI_FIX_MULTI_CHECK_LOG_MIN_BYTES = 1024


@dataclass
class CIFailureCheckDetail:
    """One failing check's structured detail for the multi-check ci-fix
    briefing section (#4566) — everything :class:`coord.ci_store.
    CIFailureDetail` carries for a single check, plus the exact command
    GitHub Actions ran for the failing step.

    A SEPARATE dataclass from ``CIFailureDetail`` rather than an extension
    of it: ``CIFailureDetail`` is persisted byte-for-byte via ``coord.
    ci_store.ci_failure_detail_to_json``/``_from_json``, a schema every
    pre-#4566 caller of that pair already depends on (``coord.
    board_doctor_policy``'s escalation messages, among others) — adding a
    field there would silently change what those decode. This type's own
    (de)serialization (:func:`ci_failure_check_details_to_json`/
    :func:`ci_failure_check_details_from_json`) is new and additive,
    never sharing that column's pre-existing schema.

    ``command``/``command_unavailable_reason`` are mutually exclusive —
    see :func:`_extract_step_command`, which fills both fields.
    """

    check_name: str
    job_name: str = ""
    step_name: str = ""
    log_excerpt: str = ""
    run_url: str = ""
    truncated: bool = False
    no_diagnostics_matched: bool = False
    verdictless_job: bool = False
    command: str = ""
    command_unavailable_reason: str = ""


def _build_one_check_detail(
    ci_store: object, repo: str, check: "CheckRun", *, max_lines: int, max_bytes: int,
) -> CIFailureCheckDetail:
    """One failing check's enrichment for :func:`build_ci_failure_details`
    (#4566) — resolves *check*'s job/step (:func:`_job_and_step_for_check`,
    shared with :func:`build_ci_failure_detail`, #2096), fetches and
    excerpts its log (bounded to *max_lines*/*max_bytes* — this check's
    share of the briefing's total log budget), and extracts the failing
    step's exact command (:func:`_extract_step_command`).
    """
    job, step = _job_and_step_for_check(ci_store, repo, check)
    log_excerpt = ""
    truncated = False
    no_diagnostics_matched = False
    command = ""
    command_unavailable_reason = "no job on this run matched this check"
    if job is not None and job.job_id:
        raw_log = github_ops.get_job_log(repo, job.job_id)
        log_excerpt, truncated, matched = _extract_relevant_log_lines(
            raw_log, max_lines=max_lines, max_bytes=max_bytes,
        )
        no_diagnostics_matched = bool(raw_log) and not matched
        command, command_unavailable_reason = _extract_step_command(
            raw_log, step.name if step is not None else "",
        )
    elif job is not None:
        command_unavailable_reason = "this job has no log id — command unavailable"
    return CIFailureCheckDetail(
        check_name=check.name,
        job_name=job.name if job is not None else "",
        step_name=step.name if step is not None else "",
        log_excerpt=log_excerpt,
        run_url=_run_url_for_check(repo, check),
        truncated=truncated,
        no_diagnostics_matched=no_diagnostics_matched,
        verdictless_job=is_verdictless_job(check, job),
        command=command,
        command_unavailable_reason=command_unavailable_reason,
    )


def build_ci_failure_details(
    ci_store: object, repo: str, pr_number: int,
) -> list[CIFailureCheckDetail]:
    """Structured detail for EVERY currently-failing check on
    *repo*#*pr_number* (#4566) — the multi-check counterpart to
    :func:`build_ci_failure_detail`, which deliberately describes only one
    (see that function's own docstring). Built for the ci-fix briefing: a
    worker facing several red required checks at once (quadraui#4120 was
    exactly this shape — ``cargo package`` and ``readme_truth.rs`` both
    red) needs every one named, with the exact command each failing step
    ran, not just whichever check the single-check path happened to pick —
    or it spends its own turns re-deriving commands and flags the
    coordinator could already read off the fetched logs.

    Same best-effort posture as :func:`build_ci_failure_detail` throughout:
    returns ``[]`` when there is no completed failing check or the initial
    ``list_checks_for_pr`` read itself raises. A PER-CHECK enrichment
    failure (a throttled log fetch, malformed job data, ...) degrades that
    one check to whatever :func:`_build_one_check_detail` read before the
    failure — never drops it from the list and never takes down the rest,
    since the whole point of this function is naming every failing check,
    not just the ones that happened to enrich cleanly.

    The existing single-check log-excerpt budget (:data:`CI_FIX_LOG_MAX_
    LINES`/:data:`CI_FIX_LOG_MAX_BYTES`, #3114) is divided evenly across
    however many checks are failing (floored at :data:`CI_FIX_MULTI_CHECK_
    LOG_MIN_LINES`/:data:`CI_FIX_MULTI_CHECK_LOG_MIN_BYTES`) so a PR with
    many red checks doesn't multiply that budget by however many there are.
    """
    try:
        checks = ci_store.list_checks_for_pr(repo, pr_number)
        failed = failed_checks(checks)
    except Exception:  # noqa: BLE001 — best-effort, see docstring
        return []
    if not failed:
        return []
    max_lines = max(CI_FIX_MULTI_CHECK_LOG_MIN_LINES, CI_FIX_LOG_MAX_LINES // len(failed))
    max_bytes = max(CI_FIX_MULTI_CHECK_LOG_MIN_BYTES, CI_FIX_LOG_MAX_BYTES // len(failed))
    results: list[CIFailureCheckDetail] = []
    for check in failed:
        try:
            results.append(
                _build_one_check_detail(
                    ci_store, repo, check, max_lines=max_lines, max_bytes=max_bytes,
                )
            )
        except Exception:  # noqa: BLE001 — one check's enrichment failing
            # must never drop it from the roster (the whole point of this
            # function, #4566) or take down the rest.
            results.append(CIFailureCheckDetail(check_name=check.name))
    return results


def primary_check_detail(details: list[CIFailureCheckDetail]) -> CIFailureCheckDetail | None:
    """Pick the single most-useful entry out of :func:`build_ci_failure_
    details`' roster — the first entry that actually resolved a job (so it
    carries something beyond a bare check name), falling back to the first
    entry period, or ``None`` for an empty roster (#4566).

    Backs the triage/escalation call sites that still want ONE primary
    piece of evidence (mirroring :func:`build_ci_failure_detail`'s own
    "richest first" check selection) without a second network fetch —
    :func:`build_ci_failure_details` already enriched every candidate.
    """
    if not details:
        return None
    return next((d for d in details if d.job_name or d.log_excerpt), details[0])


def check_detail_to_failure_detail(detail: CIFailureCheckDetail) -> CIFailureDetail:
    """Narrow a :class:`CIFailureCheckDetail` down to the fields
    :class:`coord.ci_store.CIFailureDetail` has (#4566) — lets a caller
    that already has the richer multi-check roster (:func:`
    build_ci_failure_details`) feed the single-check APIs
    (:func:`coord.ci_fix.triage_ci_failure` and friends) without a second
    fetch, and without those APIs needing to know the multi-check type
    exists at all.
    """
    return CIFailureDetail(
        check_name=detail.check_name,
        job_name=detail.job_name,
        step_name=detail.step_name,
        log_excerpt=detail.log_excerpt,
        run_url=detail.run_url,
        truncated=detail.truncated,
        no_diagnostics_matched=detail.no_diagnostics_matched,
        verdictless_job=detail.verdictless_job,
    )


def ci_failure_check_details_to_json(details: list[CIFailureCheckDetail]) -> str:
    """Serialize *details* for ``QueuedMerge.ci_fix_detail_json`` (#4566) —
    the multi-check counterpart to ``coord.ci_store.
    ci_failure_detail_to_json``, sharing that SAME free-form text column
    (nothing at the DB layer is tied to either schema) rather than adding a
    new one — ``coord.commands.merge._dispatch_ci_fixes`` is the column's
    only reader/writer outside generic DB plumbing, so repointing it at
    this schema is safe. An empty list (never produced by a genuine fetch,
    see :func:`build_ci_failure_details`'s own `[]`-vs-`None` distinction
    in its caller) still round-trips correctly.
    """
    return json.dumps([dataclasses.asdict(d) for d in details])


def ci_failure_check_details_from_json(raw: str | None) -> list[CIFailureCheckDetail] | None:
    """Inverse of :func:`ci_failure_check_details_to_json`. Fails soft:
    missing/malformed/unexpected JSON (including a pre-#4566 cached
    single-``CIFailureDetail`` row, whose ``{...}`` shape is not a JSON
    list at all) decodes to ``None`` — "no cached roster" — rather than
    raising, the same best-effort posture :func:`coord.ci_store.
    ci_failure_detail_from_json` already takes for its own schema.
    """
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    try:
        return [CIFailureCheckDetail(**item) for item in data]
    except TypeError:
        return None


def failing_required_check_names(ci_store: object, repo: str, pr_number: int) -> list[str]:
    """Names of every check `list_checks_for_pr` currently reports as
    failing — narrowed to GitHub's REQUIRED contexts when that's
    determinable, the same scoping `list_checks_for_pr` itself applies
    (#4292).

    :func:`build_ci_failure_detail` deliberately describes only ONE
    failing check even when several are simultaneously red (see its own
    docstring) — this is the full-roster counterpart an escalation message
    needs so it names every still-failing job, not just whichever one that
    function happened to pick.

    *ci_store* is duck-typed like `build_ci_failure_detail`'s own
    parameter — only `list_checks_for_pr` is required. Best-effort: a
    missing method, an empty/failing fetch, or any other read failure all
    degrade to ``[]`` rather than raising; callers fall back to a generic
    "the failing check" wording when this comes back empty.
    """
    try:
        checks = ci_store.list_checks_for_pr(repo, pr_number)
    except Exception:  # noqa: BLE001 — best-effort; see docstring
        return []
    return [c.name for c in failed_checks(checks) if c.name]


def _run_id_from_link(link: str) -> str:
    """Extract the numeric Actions *run* id from a `gh pr checks` `link` URL.

    Returns ``""`` when *link* is empty or doesn't match the expected Actions
    URL shape (e.g. a third-party check with no GitHub Actions run behind
    it) — callers treat an empty run id as "not rerunnable".
    """
    match = _RUN_ID_RE.search(link or "")
    return match.group(1) if match else ""


def _job_id_from_link(link: str) -> str:
    """Extract the numeric Actions *job* id from a `gh pr checks` `link` URL
    (#4070), or ``""`` when *link* is a bare run URL (no job breakdown yet)
    or isn't an Actions link at all.

    Mirrors :func:`_run_id_from_link` one level down — see this module's
    ``_RUN_ID_RE`` comment for the two URL shapes `gh pr checks` emits.
    """
    match = _JOB_ID_RE.search(link or "")
    return match.group(1) if match else ""


def _normalize_bucket(bucket: str) -> str:
    """Lowercase/None-safe normalisation of gh's ``bucket`` field, shared by
    :func:`_status_from_bucket` and :func:`_conclusion_from_bucket` so the two
    don't each repeat the same ``(bucket or "").lower()`` guard."""
    return (bucket or "").lower()


def _status_from_bucket(bucket: str) -> str:
    """Map gh's ``bucket`` to the CheckRun lifecycle enum ("in_progress" or
    "completed" — gh's own `--json bucket` doc lists no other pending-like
    value, so anything other than "pending" is treated as decided)."""
    return "in_progress" if _normalize_bucket(bucket) == "pending" else "completed"


def _conclusion_from_bucket(bucket: str) -> str | None:
    """Map gh's ``bucket`` to a CheckRun conclusion.

    "pending" has no conclusion yet (status is in-flight, see
    :func:`_status_from_bucket`). Anything that isn't one of gh's
    documented buckets (pass/fail/pending/skipping/cancel — e.g. a future
    bucket value this code has never seen) maps to "unknown" rather than
    being silently treated as passing, mirroring #1525's fail-closed
    synthetic-unreadable-check conclusion.
    """
    b = _normalize_bucket(bucket)
    if b == "pending":
        return None
    return _BUCKET_CONCLUSIONS.get(b, "unknown")


def _fold_rerun_results(
    results: list[tuple[str, "github_ops.GhRerunResult"]],
) -> RerunOutcome:
    """Fold per-run ``gh run rerun`` results into one :class:`RerunOutcome`
    (#4165). *results* is never empty here — the "discovery found nothing
    to rerun" case is handled by each caller before this is reached, since
    that reason text differs per caller (`rerun_for_pr_detail` vs
    `rerun_failed_for_pr_detail`).

    ``ok`` is ``True`` only when every run id's ``gh run rerun`` exited
    clean. ``in_progress`` is ``True`` only when EVERY failing run's own
    refusal was specifically "still going" — a mix of "in progress" and
    some other refusal is reported under the other, more actionable reason
    instead, since that one isn't something ``--wait`` can fix by waiting.
    """
    per_run = tuple((run_id, r.ok, r.reason) for run_id, r in results)
    failing = [(run_id, r) for run_id, r in results if not r.ok]
    if not failing:
        return RerunOutcome(ok=True, per_run=per_run)
    all_in_progress = all(r.in_progress for _, r in failing)
    first_run_id, first = failing[0]
    if all_in_progress:
        reason = (
            f"run {first_run_id} is still in progress"
            if len(failing) == 1
            else f"{len(failing)} runs are still in progress"
        )
    elif len(failing) == 1:
        reason = f"gh refused: {first.reason}"
    else:
        reason = f"gh refused ({len(failing)}/{len(results)} runs): {first.reason}"
    return RerunOutcome(ok=False, reason=reason, in_progress=all_in_progress, per_run=per_run)


@dataclass
class GitHubCi:
    """Shell out to ``gh pr checks`` and cache results briefly."""

    cache_ttl: float = 10.0
    _cache: dict[tuple[str, int], tuple[float, list[CheckRun]]] = field(default_factory=dict)
    # #1904: repo -> (fetched_at, expects_checks). Keyed by repo alone (not
    # (repo, number) like `_cache` above) — whether a repo declares Actions
    # workflows doesn't vary per PR, so every PR in the same repo shares one
    # cached answer instead of paying a `gh api .../actions/workflows` round
    # trip each.
    _workflow_cache: dict[str, tuple[float, bool]] = field(default_factory=dict)
    # #1892: (repo, run_id) -> (fetched_at, jobs). Only ever populated by
    # `list_jobs_for_run`, which callers invoke exclusively on the CI-failure
    # classification path (see that method's docstring) — this cache exists
    # so a board build that re-evaluates the SAME still-failing PR every tick
    # (`plan()` -> `_entry_gate_status`, or a `process()` retry loop) doesn't
    # re-issue the extra `gh api .../jobs` call every time; it shares
    # `cache_ttl` with `_cache` above rather than a second knob.
    _jobs_cache: dict[tuple[str, str], tuple[float, list[JobRun]]] = field(
        default_factory=dict
    )
    # #2388: repo -> (fetched_at, required context names or None). Keyed by
    # repo alone, same reasoning as `_workflow_cache` — required contexts are
    # a branch-protection property of the repo's default branch, not of any
    # particular PR.
    _required_contexts_cache: dict[str, tuple[float, frozenset[str] | None]] = field(
        default_factory=dict
    )

    @property
    def is_available(self) -> bool:
        # gh is a hard dependency of the project (see CLAUDE.md). The
        # subprocess check is cheap but unnecessary; assume True when this
        # backend is constructed and let the actual ``gh pr checks`` call
        # surface the failure if gh is missing.
        return True

    def list_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
        """Checks the merge gate evaluates — narrowed to what GitHub's own
        branch protection actually REQUIRES, when that's determinable
        (#2388/#2446).

        A repo can report far more `gh pr checks` entries than GitHub's
        required-status-check list (this repo: 9 reported, 5 required), and
        every merge-gate predicate downstream of this method
        (`failed_checks`, `in_flight_checks`, `checks_are_stale`) otherwise
        waits on advisory jobs GitHub itself doesn't — a hung/flaky ADVISORY
        check (e.g. `Acceptance (web)`, or an unconditional Playwright/
        Chromium install with no timeout) then blocks `coord merge`
        indefinitely even though the PR is already `MERGEABLE`. Never
        filters (returns everything :meth:`list_all_checks_for_pr` does)
        when the required list can't be determined — #1525's bias: unknown
        reads as "wait on everything reported", not as a free pass to stop
        waiting on something that might matter.

        #2446: this is deliberately the ONLY narrowed view — see
        :meth:`list_all_checks_for_pr` for the full, unfiltered set that
        feeds `coord merge --plan`'s CI summary, so a regressed advisory
        check stays visible to an operator even though it can no longer gate
        a merge attempt.
        """
        checks = self._all_checks(repo, number)
        required = self._required_contexts(repo)
        if required:
            return [c for c in checks if c.name in required]
        return checks

    def list_all_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
        """Every check `gh pr checks` reports, required or advisory (#2446).

        Purely a visibility view — `coord merge --plan`/the TUI's CI badges
        read this so a regressed ADVISORY check (one GitHub's branch
        protection doesn't require, and :meth:`list_checks_for_pr` therefore
        no longer waits on) is still something an operator can see, per
        #2446's suggested fix: "still visible ... but should never gate a
        merge attempt." Shares :meth:`list_checks_for_pr`'s cached fetch —
        one `gh pr checks` subprocess call backs both views, never two.
        """
        return self._all_checks(repo, number)

    def _all_checks(self, repo: str, number: int) -> list[CheckRun]:
        key = (repo, number)
        now = time.time()
        cached = self._cache.get(key)
        if cached is not None and (now - cached[0]) < self.cache_ttl:
            return cached[1]
        checks = self._fetch(repo, number)
        self._cache[key] = (now, checks)
        return checks

    def expects_checks(self, repo: str, number: int) -> bool:
        """True when *repo* has at least one runnable GitHub Actions workflow (#1904, #4479).

        *number* is accepted only to satisfy :class:`coord.ci_store.CiStore`'s
        shape — workflow *definitions* are repo-wide, not per-PR, so the
        cache (see ``_workflow_cache`` above) is keyed on *repo* alone.

        False requires both that GitHub's workflow count excludes disabled
        entries (see :func:`coord.github_ops.get_repo_workflow_count`) and
        that Actions is enabled repo-wide — otherwise a fork with Actions
        off still reads as CI-expected just because it lists its upstream's
        workflow files.

        Fails closed (returns ``True``) on any read failure — an
        unreadable ``gh api`` call means "we don't know if this repo has
        CI", and #1525's rule is that unknown must read as "checks were
        expected", not as the free pass that let an empty ``checks`` list
        merge untested code in the first place.
        """
        now = time.time()
        cached = self._workflow_cache.get(repo)
        if cached is not None and (now - cached[0]) < self.cache_ttl:
            return cached[1]
        result = self._fetch_expects_checks(repo)
        self._workflow_cache[repo] = (now, result)
        return result

    def _fetch_expects_checks(self, repo: str) -> bool:
        try:
            count = github_ops.get_repo_workflow_count(repo)
            if count == 0:
                return False
            return github_ops.repo_actions_enabled(repo)
        except (FileNotFoundError, subprocess.TimeoutExpired, RuntimeError, ValueError):
            return True  # fail closed — see expects_checks' docstring

    def invalidate(self, repo: str | None = None, number: int | None = None) -> None:
        """Drop cached entries — pass nothing to clear everything."""
        if repo is None and number is None:
            self._cache.clear()
            return
        for key in list(self._cache):
            if repo is not None and key[0] != repo:
                continue
            if number is not None and key[1] != number:
                continue
            del self._cache[key]

    def rerun_for_pr(self, repo: str, number: int) -> bool:
        """Re-run every distinct Actions run behind *repo*#*number*'s current
        checks via ``gh run rerun`` (#1851).

        Returns ``True`` only when at least one run id was found *and* every
        rerun call it issued exited zero. A thin ``.ok``-projecting wrapper
        over :meth:`rerun_for_pr_detail` (#4165) — kept at this exact bool
        signature so every pre-#4165 caller (`coord.merge_queue`,
        `coord.ci_fix`) that treats the result as a plain bool is
        unaffected; see that method for *why* a ``False`` happened.
        """
        return self.rerun_for_pr_detail(repo, number).ok

    def rerun_for_pr_detail(self, repo: str, number: int) -> RerunOutcome:
        """Structured counterpart to :meth:`rerun_for_pr` (#4165) — returns
        *why*, not just whether.

        A PR's checks can span more than one workflow run — `test.yml` and
        `cargo-test.yml` in this repo, for instance — so this reruns every
        distinct ``run_id`` among the PR's checks, not just the first. Best
        effort throughout: a check with no readable run id (an empty ``link``,
        or a third-party check with no Actions run behind it at all) is
        skipped rather than failing the whole call, and any individual
        ``gh run rerun`` failure is folded into :class:`RerunOutcome` rather
        than raised — a rerun that only partially succeeds still helps, but
        the caller must not be told it fully worked.

        #2446: discovers run ids from :meth:`list_all_checks_for_pr` (every
        reported check), not the merge-gate-narrowed :meth:`list_checks_for_pr`
        (required contexts only) — a failing ADVISORY check (not yet added to
        branch protection) would otherwise be silently invisible to rerun
        discovery even though `gh pr checks` reports it and an explicit
        ``--run``/``--job`` rerun of it works fine. This is the root cause
        behind the #4165 incident (JDonaghy/vimcode#2199): `--failed`
        reported a bare, unexplained failure on a completed run with exactly
        one non-required failing job, because `list_checks_for_pr` had
        already filtered that job's check out of the set this method
        searched.

        #3266: ``gh run rerun`` replays the SAME run against the SAME event
        payload it originally fired against — including the SAME base SHA.
        That makes this the right remedy for "this run's verdict doesn't
        mean anything" questions (:func:`coord.merge_queue._ci_infra_reason`'s
        verdictless-failure case, or a suspected flake) where re-observing
        the identical run is the whole point, but the WRONG one for
        :func:`coord.ci_store.checks_are_stale`'s base-moved reading: a
        same-base replay can never produce a check against a base that has
        since moved, so calling this to "fix" staleness is a guaranteed
        no-op. See ``coord.merge_queue.MAX_CI_STALE_RERUNS``'s comment for
        the caller-side fix (park and ask for a rebase instead).

        Invalidates this PR's checks cache entry AND (#1892) any cached
        :meth:`list_jobs_for_run` entry for the run ids being rerun on any
        success, so neither the next :meth:`list_checks_for_pr` nor the next
        :meth:`list_jobs_for_run` can hand back a briefly-cached pre-rerun
        snapshot — `gh run rerun` reruns the SAME Actions run id, so a stale
        `_jobs_cache` hit within `cache_ttl` could otherwise launder a real
        failure into "infrastructure" by pairing a fresh check re-read with
        stale job/step detail from before the rerun.
        """
        checks = self.list_all_checks_for_pr(repo, number)
        run_ids = sorted({c.run_id for c in checks if c.run_id})
        if not run_ids:
            names = ", ".join(c.name for c in checks) or "none reported"
            return RerunOutcome(
                ok=False,
                reason=f"no checks with a readable run id found (checks: {names})",
            )
        # #1483: route through the single `gh` sink instead of shelling
        # out here directly.
        results = [(run_id, github_ops.rerun_workflow_run_detail(repo, run_id))
                   for run_id in run_ids]
        if any(r.ok for _, r in results):
            self.invalidate(repo, number)
            for run_id in run_ids:
                self._jobs_cache.pop((repo, str(run_id)), None)
        return _fold_rerun_results(results)

    def rerun_failed_for_pr(self, repo: str, number: int) -> bool:
        """Re-run only the FAILING job(s) behind *repo*#*number*'s current
        checks via ``gh run rerun <id> --failed`` (#2252).

        Same best-effort / return-value / cache-invalidation contract as
        `rerun_for_pr`: ``True`` only when at least one run id was found
        among the currently-failing checks *and* every ``gh run rerun
        --failed`` call issued exited zero. A thin ``.ok``-projecting
        wrapper over :meth:`rerun_failed_for_pr_detail` (#4165).
        """
        return self.rerun_failed_for_pr_detail(repo, number).ok

    def rerun_failed_for_pr_detail(self, repo: str, number: int) -> RerunOutcome:
        """Structured counterpart to :meth:`rerun_failed_for_pr` (#4165).

        Same shape as :meth:`rerun_for_pr_detail` above, narrowed to the run
        ids behind :func:`coord.ci_store.failed_checks` rather than every run
        id among the PR's checks — a passing check's run is left untouched,
        so the caller's #2252 flake re-check can't accidentally spend CI
        minutes re-proving a check that already reported green, and the
        green evidence itself (timestamps, logs) survives intact for the
        board to keep showing.

        Discovers from :meth:`list_all_checks_for_pr` rather than
        :meth:`list_checks_for_pr` for the same #4165/#2446 reason
        documented on :meth:`rerun_for_pr_detail` — an advisory failing
        check must be rerunnable via ``--failed`` same as a required one.
        """
        checks = self.list_all_checks_for_pr(repo, number)
        failed = failed_checks(checks)
        run_ids = sorted({c.run_id for c in failed if c.run_id})
        if not run_ids:
            if not failed:
                return RerunOutcome(ok=False, reason="no failing checks found")
            names = ", ".join(c.name for c in failed)
            return RerunOutcome(
                ok=False,
                reason=f"no failing checks with a readable run id found (failing: {names})",
            )
        results = [(run_id, github_ops.rerun_workflow_run_failed_detail(repo, run_id))
                   for run_id in run_ids]
        if any(r.ok for _, r in results):
            self.invalidate(repo, number)
            for run_id in run_ids:
                self._jobs_cache.pop((repo, str(run_id)), None)
        return _fold_rerun_results(results)

    def rerun_job(self, repo: str, run_id: str, job_id: str) -> bool:
        """Re-run a single job *job_id* within Actions run *run_id* on
        *repo* via ``gh run rerun <run_id> --job <job_id>``.

        The explicit-id counterpart to `rerun_for_pr`/`rerun_failed_for_pr`
        above: those two discover run ids by reading a PR's checks and
        rerun whole runs (or whole failed-job sets per run); this skips
        discovery entirely and reruns exactly the one job the caller
        already knows about — `coord ci rerun REPO PR --run ID --job ID`,
        or any other caller holding a job id from :meth:`list_jobs_for_run`.

        Thin wrapper over :func:`github_ops.rerun_workflow_run_job` — same
        best-effort contract: ``True`` only on a clean (exit 0) rerun,
        ``False`` on any failure rather than raising. A thin ``.ok``-
        projecting wrapper over :meth:`rerun_job_detail` (#4165).
        """
        return self.rerun_job_detail(repo, run_id, job_id).ok

    def rerun_job_detail(self, repo: str, run_id: str, job_id: str) -> RerunOutcome:
        """Structured counterpart to :meth:`rerun_job` (#4165).

        Invalidates this run's cached :meth:`list_jobs_for_run` entry on
        success, same reasoning as `rerun_for_pr_detail`'s own cache
        invalidation — a stale pre-rerun job/step snapshot read within
        ``cache_ttl`` right after a successful rerun would misreport the job
        as still in its old state. Does not touch the PR checks cache: this
        method is never told which PR (if any) the run belongs to.
        """
        result = github_ops.rerun_workflow_run_job_detail(repo, run_id, job_id)
        if result.ok:
            self._jobs_cache.pop((repo, str(run_id)), None)
        return _fold_rerun_results([(run_id, result)])

    def rerun_run(self, repo: str, run_id: str) -> bool:
        """Re-run the whole of Actions run *run_id* on *repo* via
        ``gh run rerun <run_id>``, bypassing PR-check discovery entirely.

        The explicit-id counterpart to :meth:`rerun_for_pr`: that method
        discovers run ids by reading a PR's checks and reruns every
        distinct one; this skips discovery and reruns exactly the one run
        id the caller already knows about — ``coord ci rerun REPO PR
        --run ID`` with no ``--job``, or any other caller holding a run id
        from :meth:`list_runs_for_branch`.

        Thin wrapper over :func:`github_ops.rerun_workflow_run` — same
        best-effort contract: ``True`` only on a clean (exit 0) rerun,
        ``False`` on any failure rather than raising. A thin ``.ok``-
        projecting wrapper over :meth:`rerun_run_detail` (#4165).
        """
        return self.rerun_run_detail(repo, run_id).ok

    def rerun_run_detail(self, repo: str, run_id: str) -> RerunOutcome:
        """Structured counterpart to :meth:`rerun_run` (#4165).

        Invalidates this run's cached :meth:`list_jobs_for_run` entry on
        success, same reasoning as :meth:`rerun_job_detail`'s own cache
        invalidation. Does not touch any PR's checks cache: this method is
        never told which PR (if any) the run belongs to.
        """
        result = github_ops.rerun_workflow_run_detail(repo, run_id)
        if result.ok:
            self._jobs_cache.pop((repo, str(run_id)), None)
        return _fold_rerun_results([(run_id, result)])

    def get_run_status(self, repo: str, run_id: str) -> str:
        """Lifecycle status of Actions run *run_id* on *repo* (#4165) — what
        ``coord ci rerun --wait`` polls. Thin wrapper over
        :func:`github_ops.get_run_status`; see that function's docstring
        for the best-effort/fail-to-``""`` contract.
        """
        return github_ops.get_run_status(repo, run_id)

    def list_jobs_for_run(self, repo: str, run_id: str) -> list["JobRun"]:
        """Job/step detail for Actions run *run_id* on *repo* via ``gh api``
        (#1892) — backs :func:`coord.ci_store.is_verdictless_job`.

        Deliberately best-effort in a way :meth:`list_checks_for_pr` is NOT
        (#1525's fail-closed posture applies to the merge *gate*; this is a
        narrower, purely-advisory retry-accounting read — see
        :class:`coord.ci_store.CiStore`'s own docstring for the same
        distinction drawn for ``list_jobs_for_run``). Any read failure —
        missing ``gh``, timeout, malformed JSON, an expired/nonexistent run
        id — returns ``[]`` rather than raising or synthesizing a failing
        placeholder; the caller's classifier already treats "no job data" as
        "not verdictless" (the safe false-negative direction), so there is
        nothing this method needs to signal beyond an empty result.
        """
        key = (repo, str(run_id))
        now = time.time()
        cached = self._jobs_cache.get(key)
        if cached is not None and (now - cached[0]) < self.cache_ttl:
            return cached[1]
        jobs = self._fetch_jobs(repo, run_id)
        self._jobs_cache[key] = (now, jobs)
        return jobs

    def _fetch_jobs(self, repo: str, run_id: str) -> list["JobRun"]:
        try:
            raw = github_ops.get_run_jobs(repo, run_id)
        except (RuntimeError, ValueError):
            # `github_ops.get_run_jobs` only ever raises `RuntimeError`
            # (`GhError`, itself a `RuntimeError` subclass, already wraps
            # gh-not-found/timeout/OSError inside `_gh`/`_gh_json`) or
            # `ValueError` — no need to duplicate the lower-level exception
            # types here.
            return []
        if not isinstance(raw, list):
            return []
        jobs: list[JobRun] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            steps = [
                JobStep(
                    name=str(step.get("name", "")),
                    conclusion=step.get("conclusion"),
                )
                for step in (entry.get("steps") or [])
                if isinstance(step, dict)
            ]
            jobs.append(
                JobRun(
                    name=str(entry.get("name", "")),
                    conclusion=entry.get("conclusion"),
                    runner_name=str(entry.get("runner_name") or ""),
                    steps=steps,
                    job_id=str(entry.get("id", "") or ""),
                    status=str(entry.get("status") or ""),
                )
            )
        return jobs

    def list_runs_for_branch(
        self, repo: str, branch: str, *, event: str | None = None, limit: int = 20,
    ) -> list["RunSummary"]:
        """The last *limit* Actions runs pushed to *branch* on *repo* (#3405)
        via ``gh run list``, newest first.

        Best-effort like :meth:`list_jobs_for_run` — never gates a merge, so
        any read failure (missing ``gh``, timeout, malformed JSON, an
        unknown repo/branch) degrades to ``[]`` rather than raising or
        synthesizing a failing placeholder (#1525's fail-closed posture is
        specific to the merge *gate*; this is a visibility read only).
        """
        try:
            raw = github_ops.get_runs_for_branch(repo, branch, event=event, limit=limit)
        except (FileNotFoundError, subprocess.TimeoutExpired, RuntimeError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        runs: list[RunSummary] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            runs.append(
                RunSummary(
                    run_id=str(entry.get("databaseId", "") or ""),
                    name=str(entry.get("workflowName") or entry.get("displayTitle") or ""),
                    status=str(entry.get("status") or ""),
                    conclusion=entry.get("conclusion") or None,
                    event=str(entry.get("event") or ""),
                    branch=str(entry.get("headBranch") or branch),
                    url=str(entry.get("url") or ""),
                    created_at=_parse_ts(entry.get("createdAt")),
                )
            )
        return runs

    # ── Internal ────────────────────────────────────────────────────────────

    def _fetch(self, repo: str, number: int) -> list[CheckRun]:
        # #1896 Phase 0: this is the "every CiStore.list_checks_for_pr
        # outcome" seam the forge-availability program asks for — reachable/
        # unreachable, plus the check-level conclusion distribution.
        # `github_ops.get_pr_checks` does NOT go through `_gh()` — it shells
        # out to `gh pr checks` directly (a non-zero exit there can still
        # carry usable JSON on stdout, which `_gh()`'s raise-on-nonzero
        # contract can't express, see `get_pr_checks`'s own docstring) — so
        # the `record_ci_check_fetch` call below is the only *CI-outcome*
        # observation this read produces: the distribution of pass/fail/
        # pending per check. (#3536 review follow-up: `get_pr_checks` itself
        # now also feeds the generic, caller-attributed `record_gh_call` seam
        # and the shared `github_throttle` pacing/backoff — same as every
        # `_gh()`-backed call — so this is no longer the *only*
        # forge-availability signal the read produces, just the only
        # CI-specific one.) Only fires on a real cache miss — a cached
        # `list_checks_for_pr` hit never reaches here, so this costs nothing
        # extra either.
        _t0 = time.monotonic()
        try:
            raw = github_ops.get_pr_checks(repo, number)
        except github_ops.GhTooOldForJsonChecks as e:
            # #1564 Addendum 2: caught *ahead of* the generic RuntimeError
            # branch below — a `gh` too old to support `pr checks --json` at
            # all is a known, fixable host misconfiguration (upgrade gh on
            # whichever host runs the merge gate), not an auth/network flake.
            # `str(e)` already carries the actionable host + version-floor
            # message built by `github_ops._gh_too_old_message`; surfacing it
            # through a distinctly-named synthetic check (rather than folding
            # it into `_unreadable_check`'s generic wording) means an operator
            # reading the merge refusal never has to guess which of the two
            # this was.
            record_ci_check_fetch(repo, number, outcome="unreachable",
                                   duration_s=time.monotonic() - _t0, detail="gh too old")
            return [_gh_too_old_check(repo, number, str(e))]
        except github_ops.NoChecksReportedError as e:
            # #4479: `gh` gave its own deterministic "zero checks exist"
            # answer, not a transport failure — caught *ahead of* the
            # generic RuntimeError branch below for the same reason
            # `GhTooOldForJsonChecks` is, so it never gets folded into that
            # branch's generic `_unreadable_check` reading. Consult
            # `expects_checks` (#1904's own answer to "should this repo
            # have checks at all", the same one `coord.merge_queue.
            # _ci_expects_checks` treats as canonical) to decide: a repo
            # with zero GitHub Actions workflows (the beekeeper-quadraui
            # fork) can NEVER produce a non-empty `gh pr checks` response,
            # so treating this as "unreadable" parked every row there
            # behind a `CI unreadable:` reading that could never clear —
            # see the issue. Return `[]` instead, same as an honest
            # empty-stdout read, so `list_checks_for_pr`'s caller falls
            # through to the ordinary #1904 "none" (no CI gate) decision.
            #
            # A repo that DOES declare CI keeps the #1525 fail-closed
            # `_unreadable_check` reading unchanged: this exact stderr can
            # also appear in the few-second window right after a fresh
            # `gh run rerun` before GitHub has registered the new run
            # (#1925) — that must still block, not silently read as "no CI
            # gate" just because the read happened to race.
            if not self.expects_checks(repo, number):
                record_ci_check_fetch(repo, number, outcome="ok",
                                       duration_s=time.monotonic() - _t0, conclusions={})
                return []
            record_ci_check_fetch(repo, number, outcome="unreachable",
                                   duration_s=time.monotonic() - _t0, detail=str(e))
            return [_unreadable_check(repo, number, str(e))]
        except (FileNotFoundError, subprocess.TimeoutExpired, RuntimeError, ValueError) as e:
            # #1525: a `gh pr checks` read that outright failed (gh missing,
            # timeout, non-zero exit with no stdout, unparseable JSON) used
            # to return `[]` here — indistinguishable from "this PR genuinely
            # has no checks configured", which the merge gate treats as
            # clear to merge. That silent fail-open is the mechanism that let
            # PR #1521 merge 11 minutes after `test (3.12)` recorded FAILURE:
            # a transient read failure at exactly the wrong moment read as
            # "no failing checks" instead of "unknown". Return a synthetic
            # failing check instead so the gate blocks and says why; a caller
            # that genuinely wants "unknown" treated as clear must pass
            # `force_merge=True` explicitly.
            record_ci_check_fetch(repo, number, outcome="unreachable",
                                   duration_s=time.monotonic() - _t0, detail=str(e))
            return [_unreadable_check(repo, number, str(e))]
        duration = time.monotonic() - _t0
        if not isinstance(raw, list):
            record_ci_check_fetch(repo, number, outcome="unreachable",
                                   duration_s=duration, detail="non-list JSON")
            return [_unreadable_check(repo, number, "gh pr checks returned non-list JSON")]
        # #2446: `_all_checks` (this method's only caller) is the single
        # unfiltered fetch shared by both `list_checks_for_pr` (narrowed to
        # required contexts) and `list_all_checks_for_pr` (everything) — the
        # required-contexts narrowing used to happen here, which meant an
        # advisory check's regression was invisible everywhere, not just to
        # the merge gate. See both methods' docstrings.
        checks = [
            CheckRun(
                name=str(entry.get("name", "")),
                status=_status_from_bucket(str(entry.get("bucket", ""))),
                conclusion=_conclusion_from_bucket(str(entry.get("bucket", ""))),
                url=str(entry.get("link", "")),
                run_id=_run_id_from_link(str(entry.get("link", ""))),
                started_at=_parse_ts(entry.get("startedAt")),
                completed_at=_parse_ts(entry.get("completedAt")),
                job_id=_job_id_from_link(str(entry.get("link", ""))),
            )
            for entry in raw
            if isinstance(entry, dict)
        ]
        conclusions = Counter(c.conclusion or "pending" for c in checks)
        record_ci_check_fetch(repo, number, outcome="ok", duration_s=duration,
                               conclusions=dict(conclusions))
        return checks

    def _required_contexts(self, repo: str) -> frozenset[str] | None:
        now = time.time()
        cached = self._required_contexts_cache.get(repo)
        if cached is not None and (now - cached[0]) < self.cache_ttl:
            return cached[1]
        contexts = github_ops.get_required_status_check_contexts(repo)
        result = frozenset(contexts) if contexts else None
        self._required_contexts_cache[repo] = (now, result)
        return result


def _unreadable_check(repo: str, number: int, detail: str) -> CheckRun:
    """Synthetic :class:`CheckRun` standing in for "could not read CI" (#1525).

    ``conclusion="unknown"`` is not in :data:`coord.ci_store._PASSING_CONCLUSIONS`,
    so ``failed_checks`` picks this up like any other hard failure — the
    merge gate blocks and the reason (surfaced via ``CheckRun.name``) tells
    the operator this was a read failure, not a real CI failure.
    """
    return CheckRun(
        name=f"coord: could not read CI status for {repo}#{number} ({detail})",
        status="completed",
        conclusion="unknown",
        url="",
        run_id="",
        started_at=None,
        completed_at=None,
    )


def _gh_too_old_check(repo: str, number: int, detail: str) -> CheckRun:
    """Synthetic :class:`CheckRun` for "gh is too old to support `pr checks
    --json` at all" (#1564 Addendum 2) — deliberately worded and named
    differently from :func:`_unreadable_check` so the merge gate's refusal
    is unambiguous about *which* of the two this is: a known, fixable host
    misconfiguration (wrong gh version on the host running the gate), not a
    generic/transient read failure (auth, network, rate-limit). ``detail``
    is :class:`coord.github_ops.GhTooOldForJsonChecks`'s message, which
    already names the offending host and the required gh version.

    Still ``conclusion="unknown"`` (not in
    :data:`coord.ci_store._PASSING_CONCLUSIONS`) so the gate still fails
    closed and blocks the merge — #1525's fail-closed rule is not weakened,
    only the diagnosis attached to the block is sharper.
    """
    return CheckRun(
        name=f"coord: gh is too old to read CI status for {repo}#{number} ({detail})",
        status="completed",
        conclusion="unknown",
        url="",
        run_id="",
        started_at=None,
        completed_at=None,
    )
