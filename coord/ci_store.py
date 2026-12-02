"""CiStore abstraction over CI check status.

Phase 1 (#240) of the CiStore abstraction: a thin Protocol over ``gh pr checks``
so the merge gate can hard-block on failed checks and the TUI can surface what
broke. Rerun, polling, and non-GitHub backends are deferred to later phases.

Phase 2 (#1851) adds the rerun half: :meth:`CiStore.rerun_for_pr` and the
:func:`checks_are_stale` predicate. A **green** check can itself be stale —
GitHub re-runs ``pull_request`` workflows on head ``synchronize``, never on
base movement, so a passing check proves the composite passed against the
base *as of the last head push*, not as of now. Polling and non-GitHub
backends remain deferred.

Phase 3 (#1892) adds a **RED** check's own analogue of the same question:
did this failure say anything about the code at all? :meth:`CiStore.
list_jobs_for_run` and :func:`is_verdictless_job` distinguish "never assigned
a runner" / "died before checkout" (a statement about the CI *platform*) from
a genuine test failure (a statement about the *code*) — used exclusively by
:mod:`coord.merge_queue`'s drive-retry accounting, never by the merge gate
itself (:func:`failed_checks` and ``_PASSING_CONCLUSIONS`` are unchanged: a
verdictless check still blocks the merge, it just doesn't cost a retry).

Phase 4 (#4070) adds a PENDING check's own analogue of Phase 3's question:
is this check's own in-flight reading even true? :func:`is_checks_jobs_desync`
recognizes a check still reporting ``in_progress``/``queued`` well past a
threshold while its own job already reports ``completed`` in the jobs API —
GitHub's checks surface wedged, not an honest "still running". Surfaced only
by :mod:`coord.merge_queue`'s live merge path (never the board-render path,
for the same extra-I/O reason Phase 3's classification isn't either) as a
NAME-level refinement of the existing ``CI_PENDING_PREFIX`` wording, never a
change to which checks the merge gate blocks on.

The split between :class:`CiStore` (Protocol) and the concrete backends
(:class:`coord.ci_github.GitHubCi`, :class:`NoOpCi`) means tests can pass a
stub through ``ci_store=`` without touching subprocess at all.
"""

from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass
class CiCheckSummary:
    """Structured rollup of a PR's CI checks — the board-wire analogue of the
    TUI's Rust ``CiCheckSummary`` (``tui/src/app/types.rs``).

    Populated server-side by :func:`summarize_counts` and attached to
    :class:`coord.merge_queue.PlannedMerge` so the TUI can render its "2✓ 1✗"
    badges straight from the ``/board`` payload instead of shelling out to
    ``gh pr checks`` itself (#1344).
    """

    passed: int
    failed: int
    running: int
    failed_names: list[str]
    first_failed_url: str | None


@dataclass
class JobStep:
    """One step of a GitHub Actions job (#1892).

    ``conclusion`` mirrors :class:`CheckRun`'s field: ``None`` while the step
    hasn't finished, otherwise success/failure/cancelled/skipped/... — the
    same vocabulary GitHub uses for check-run conclusions, one level down.
    """

    name: str
    conclusion: str | None


@dataclass
class JobRun:
    """One job of a GitHub Actions run — the step-level detail a
    :class:`CheckRun` doesn't carry (#1892).

    Populated only on the CI-failure classification path (see
    :func:`is_verdictless_job`): a :class:`CheckRun` names a *check*
    (workflow name, e.g. ``test (3.12)``), and this is the matching *job*
    (same name, fetched via ``gh api repos/{repo}/actions/runs/{id}/jobs``)
    with its steps. ``runner_name`` is empty when GitHub never assigned this
    job a runner at all — the "cancelled at the queue timeout" signature.

    ``job_id`` (#3114) is the numeric Actions job id — distinct from both
    the check's own id and the run id it belongs to — needed to fetch this
    job's own log text (``gh api repos/{repo}/actions/jobs/{id}/logs``, see
    :func:`coord.github_ops.get_job_log`). Defaults to ``""`` so every
    pre-#3114 ``JobRun(...)`` construction (all keyword-based; see
    :meth:`coord.ci_github.GitHubCi._fetch_jobs`) keeps working unchanged.

    ``status`` (#4070) is the jobs API's own lifecycle phase (queued /
    in_progress / completed) — distinct from ``conclusion``, which GitHub
    only ever populates once ``status == "completed"``. Needed because
    :func:`is_checks_jobs_desync` asks "has the job itself finished",
    which ``conclusion is not None`` would answer too, but less directly
    (and not at all for a completed job with no recognized conclusion).
    Defaults to ``""`` so every pre-#4070 ``JobRun(...)`` construction
    keeps working unchanged; a backend that never populates this reads as
    "unknown", which :func:`is_checks_jobs_desync` treats as "not
    completed" — the same false-negative bias :func:`is_verdictless_job`
    already takes toward missing job data.
    """

    name: str
    conclusion: str | None
    runner_name: str
    steps: list[JobStep] = field(default_factory=list)
    job_id: str = ""
    status: str = ""


@dataclass
class RunSummary:
    """One CI run (a GitHub Actions run / GitLab pipeline) scoped to a
    *branch*, not a PR (#3405).

    ``CheckRun``/``JobRun`` are both PR-scoped (``list_checks_for_pr``/
    ``list_jobs_for_run(repo, run_id)`` where ``run_id`` itself is only ever
    discovered via a PR's checks) — there was no way to express "what
    happened on the last N pushes to `main`", because a push-to-main run
    belongs to no PR at all. That blind spot is what let a real `windows`
    job failure on `main` get misattributed to the (advisory,
    ``continue-on-error``) `postgres` job for weeks (#3378 item 1, #3380,
    #3385): diagnosing "is trunk healthy, and why not" required raw
    ``gh run list``/``gh run view``, with no `coord` seam to go through.

    ``conclusion`` follows the same vocabulary as :class:`CheckRun`'s own
    field (success/failure/cancelled/skipped/... while ``status ==
    "completed"``, ``None`` while still in flight) — this is a read-only
    surfacing view, so unlike ``CheckRun`` there is no allow-list/fail-closed
    posture to preserve here; nothing in :mod:`coord.merge_queue`'s gate
    reads a ``RunSummary``.
    """

    run_id: str
    name: str
    status: str
    conclusion: str | None
    event: str
    branch: str
    url: str
    created_at: float | None


@dataclass(frozen=True)
class RerunOutcome:
    """Structured result of one ``coord ci rerun`` attempt (#4165).

    Before this, every rerun method on :class:`CiStore` returned a bare
    ``bool`` — a ``gh`` refusal because the run was still in progress, a
    stale/invalid id, and a real infra outage were all indistinguishable
    ``False``, which is exactly what made the 2026-11-26 incident
    (JDonaghy/vimcode#2199) undiagnosable from the CLI alone: two
    `--failed` attempts mid-run printed nothing but "rerun failed", with no
    way to tell that from a genuine bug.

    Bool-compatible (``__bool__`` mirrors ``ok``) so every pre-#4165 caller
    that treated a rerun result as a plain bool (``if ci.rerun_for_pr(...):``,
    ``bool(rerun_for_pr(...))``) keeps working unmodified — only
    ``coord/commands/ci.py``, which is why this exists, reads ``.reason``/
    ``.in_progress``/``.per_run``.

    ``ok`` is ``True`` only when at least one run id was found *and* every
    rerun call issued for it exited clean. ``reason`` is ``None`` on
    success, else a specific one: "no checks with a readable run id
    found...", "no failing checks found", "gh refused: <stderr first
    line>", or "run <id> is still in progress" — never a bare unexplained
    failure. ``in_progress`` is ``True`` specifically when every run this
    attempt touched failed for that one reason — the case
    ``coord ci rerun --wait`` polls and retries. ``per_run`` is
    ``[(run_id, ok, reason), ...]`` for every run id this attempt actually
    issued a ``gh run rerun`` against — empty when discovery itself found
    nothing to rerun.
    """

    ok: bool
    reason: str | None = None
    in_progress: bool = False
    per_run: tuple[tuple[str, bool, str | None], ...] = ()

    def __bool__(self) -> bool:
        return self.ok


@dataclass
class CIFailureDetail:
    """Structured detail behind a CONFIRMED CI failure (#3114) — the failing
    job/step/log-excerpt a ci-fix briefing can use in place of a bare
    ``checks_summary`` one-liner.

    Built by :func:`coord.ci_github.build_ci_failure_detail`, which is
    best-effort throughout: any field below can come back empty when the
    underlying data wasn't available (no job matched the check, the log
    fetch failed/was throttled, ...) — a caller must treat an all-empty
    instance the same as "no detail", not as evidence of anything.

    ``log_excerpt`` (#3245) is extracted BY RELEVANCE, not position — see
    :func:`coord.ci_github._extract_relevant_log_lines`. ``truncated``
    means the same thing it always has ("the cut is visible, don't treat
    this as the full log"), just computed over relevance-ranked lines
    instead of the raw tail now. ``no_diagnostics_matched`` (new field,
    default ``False`` so every pre-#3245 stored ``ci_fix_detail_json`` row
    — and any hand-built ``CIFailureDetail(...)`` missing this kwarg —
    keeps decoding/constructing unchanged) is ``True`` iff a log was
    fetched (non-empty) but nothing in any priority tier matched it —
    distinct from ``log_excerpt == ""`` meaning "no log was fetched at
    all", which says nothing either way.

    ``verdictless_job`` (#4282) is :func:`is_verdictless_job` applied to the
    SAME check/job pair this detail was built from — "the job never
    produced a verdict about the code" (never assigned a runner, or died
    on the very first "Set up job" step), decided from job/step METADATA,
    never from ``log_excerpt``'s content or emptiness. That distinction
    matters because ``log_excerpt`` is already filtered down to rustc/
    ``##[error]``/Rust-test-harness shapes by
    :func:`coord.ci_github._extract_relevant_log_lines` — a non-Rust
    framework's real failure (a pytest ``FAILED``/``AssertionError``, a
    jest/go-test failure, a mypy/ruff finding) matches none of those and
    comes back empty too, so "the excerpt is empty" is not proof the job
    never ran a build or test step. Default ``False`` so every pre-#4282
    stored ``ci_fix_detail_json`` row — and any hand-built
    ``CIFailureDetail(...)`` missing this kwarg — decodes/constructs
    unchanged and reads as "carries a verdict" (#1892's own false-negative
    bias).
    """

    check_name: str
    job_name: str = ""
    step_name: str = ""
    log_excerpt: str = ""
    run_url: str = ""
    truncated: bool = False
    no_diagnostics_matched: bool = False
    verdictless_job: bool = False


def ci_failure_detail_to_json(detail: "CIFailureDetail | None") -> str:
    """Serialize *detail* for :class:`coord.merge_queue.QueuedMerge`'s
    ``ci_fix_detail_json`` cache column (#3114 review fix).

    ``None`` (a fetch was attempted and genuinely found nothing — not to be
    confused with "never attempted", which the column represents as SQL
    NULL / Python ``None`` at the ``QueuedMerge`` level) encodes to the JSON
    literal ``"null"`` so :func:`ci_failure_detail_from_json` can tell the
    two apart: a stored ``"null"`` string means "fetched, no detail",
    whereas the column itself being unset means "never fetched for this
    SHA".
    """
    if detail is None:
        return "null"
    return json.dumps(dataclasses.asdict(detail))


def ci_failure_detail_from_json(raw: str | None) -> "CIFailureDetail | None":
    """Inverse of :func:`ci_failure_detail_to_json`. Fails soft: malformed or
    unexpected JSON (a hand-edited DB row, a future/older schema) decodes to
    ``None`` — "no cached detail" — rather than raising, matching
    :func:`coord.ci_github.build_ci_failure_detail`'s own best-effort
    posture.
    """
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if data is None:
        return None
    if not isinstance(data, dict):
        return None
    try:
        return CIFailureDetail(**data)
    except TypeError:
        return None


@dataclass
class CheckRun:
    """A single CI check run on a PR.

    ``status`` is the lifecycle phase: queued / in_progress / completed.
    ``conclusion`` is only meaningful when ``status == "completed"`` and is
    normally one of success / failure / cancelled / skipped / neutral /
    timed_out / action_required / stale — but GitHub can and does add new
    conclusions over time, and :class:`coord.ci_github.GitHubCi` synthesizes
    the conclusion ``"unknown"`` when it couldn't read a PR's checks at all
    (#1525). ``failed_checks`` below is an **allow-list**: a completed check
    passes only when its conclusion is affirmatively known-benign
    (``success`` / ``skipped`` / ``neutral``); anything else — including a
    conclusion this module has never seen — blocks the merge gate. ``status
    != "completed"`` is in-flight, handled separately by
    :func:`in_flight_checks`.

    ``job_id`` (#4070) is the numeric Actions job id parsed from ``url``
    when the check's own details link already points at a specific job
    (``.../actions/runs/{run_id}/job/{job_id}``, the shape GitHub gives an
    in-flight check once it has a job to point at) — ``""`` when the link is
    still a bare run URL or isn't an Actions link at all. Lets a caller
    match a *pending* check straight to its job by id (see
    :func:`is_checks_jobs_desync`) rather than by name, the way
    :func:`is_verdictless_job`'s callers already do for a *completed*
    check's own link (which has collapsed back to the bare run URL by the
    time a check finishes).
    """

    name: str
    status: str
    conclusion: str | None
    url: str
    run_id: str
    started_at: float | None
    completed_at: float | None
    job_id: str = ""


@runtime_checkable
class CiStore(Protocol):
    """View of CI checks for a PR, plus (#1851) the one write operation this
    abstraction supports: re-running them.

    ``rerun_for_pr`` is deliberately the *only* mutating method — everything
    else stays read-only exactly as Phase 1 (#240) left it, so every existing
    stub-based test (a plain object/dataclass implementing
    ``list_checks_for_pr``/``is_available`` with no ``rerun_for_pr`` at all)
    keeps passing unmodified: nothing here reads ``rerun_for_pr`` off a
    ``CiStore`` except the #1851 revalidate path, which only ever runs behind
    the ``coord merge --revalidate`` flag.
    """

    def list_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]: ...

    def list_all_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
        """Every check reported for *repo*/*number*, required or advisory
        (#2446) — the unfiltered counterpart to :meth:`list_checks_for_pr`,
        which narrows to what branch protection actually requires so the
        merge gate never blocks on a merely-advisory check (see that
        method's docstring on :class:`coord.ci_github.GitHubCi`).

        Purely a visibility view: `coord merge --plan`'s CI summary reads
        this so a regressed advisory check is still visible to an operator
        even though it can no longer gate a merge attempt — matching what
        GitHub's own merge button already allows.

        Optional/duck-typed like :meth:`rerun_failed_for_pr` — call sites
        use ``getattr(ci_store, "list_all_checks_for_pr", None)`` and fall
        back to :meth:`list_checks_for_pr` for a stand-in (a test stub, or
        :class:`coord.gate_snapshot.GateSnapshot` when its own snapshot
        wasn't refreshed with the unfiltered view) that predates this
        capability — read as "no separate advisory view available", not an
        error.
        """
        ...

    @property
    def is_available(self) -> bool: ...

    def expects_checks(self, repo: str, number: int) -> bool:
        """True when *repo*/*number* should have reported at least one check.

        #1904: ``checks == []`` is genuinely ambiguous — "no CI is
        configured for this repo" (merging is correct) and "CI exists but
        was never triggered" (a throttled webhook, a wedged run, a
        path-filtered-out workflow — merging is wrong) both produce it, and
        every gate predicate (:func:`failed_checks`, :func:`in_flight_checks`,
        :func:`checks_are_stale`) is a filter that reads an empty list as
        "nothing wrong". This is the one method that answers "which of the
        two is this" *without* looking at any particular PR's checks — it
        asks whether the backend believes CI exists for this repo at all.
        Callers (``coord.merge_queue``'s ``checks_absent`` gate) only
        consult this when ``list_checks_for_pr`` has already come back
        empty; a non-empty check list settles the question on its own.

        :class:`NoOpCi` answers ``False`` unconditionally — it is the
        supported "this repo has no CI" opt-out (``ci_store: {type:
        none}``), so nothing it reports should ever read as "checks
        absent". A backend that can't determine this at all should default
        to ``True`` (fail closed, mirroring #1525's "unknown reads as
        blocking" posture) rather than silently reopening the hole this
        method exists to close.
        """
        ...

    def rerun_for_pr(self, repo: str, number: int) -> bool:
        """Re-run *repo*#*number*'s CI workflows. Returns whether it worked.

        Cheap remedy for a CI result staled by base movement (#1851): a CI
        re-run on GitHub-hosted runners costs minutes, not a routed Test-stage
        agent dispatch. Never called unattended — see
        :mod:`coord.revalidate`'s module docstring and
        ``docs/DRIVE_QUEUE.md`` for why ``--revalidate`` is opt-in and
        auto-drain must never trigger work on its own schedule.

        #1892: this same method is ALSO the auto-rerun remedy for a
        verdictless CI failure — see :mod:`coord.merge_queue`'s
        ``_ci_infra_reason``/``MAX_CI_INFRA_RERUNS``. That call site runs
        unattended (unlike ``--revalidate``), which is safe specifically
        *because* the trigger is narrow (every failing check carries no
        verdict about the code) and bounded (capped, then parked for a
        human) — it is not a general license for auto-drain to rerun CI.
        """
        ...

    def list_jobs_for_run(self, repo: str, run_id: str) -> list[JobRun]:
        """Job/step detail for Actions run *run_id* on *repo* (#1892).

        The one piece of data :class:`CheckRun` doesn't carry and the CI
        gate (``failed_checks``/``_PASSING_CONCLUSIONS``) never needed: which
        step (if any) actually ran before a check failed. Exists solely to
        back :func:`is_verdictless_job` — the drive's retry-accounting
        question "did this failure say anything about the code?", never the
        merge gate itself.

        Callers MUST only invoke this after a check has already been found
        failing (:func:`failed_checks` non-empty) — never on the passing or
        pending path, and never from a request-time board read (see
        ``coord.gate_snapshot``'s Invariant 1: the read path performs no
        third-party I/O). Best-effort: a backend that can't answer this
        returns ``[]``, which :func:`is_verdictless_job` always reads as "no
        job data, therefore not verdictless" — the same false-negative bias
        as an unmatched job (see that function's docstring).
        """
        ...

    def rerun_failed_for_pr(self, repo: str, number: int) -> bool:
        """Re-run ONLY the currently-failing job(s) behind *repo*#*number*'s
        checks (#2252). Returns whether it worked.

        Narrower than :meth:`rerun_for_pr`, which reruns every distinct
        Actions run id behind ALL of a PR's checks — passing ones included.
        Re-running the whole run would also re-trigger jobs that already
        reported green, discarding that first-pass evidence for nothing:
        #2252 asks "is the RED one flaky?", not "run the suite again", and
        wants the answer without paying for (or risking a second read of)
        checks that already settled.

        This is the mechanism behind :mod:`coord.merge_queue`'s one-shot
        flake re-check (``MAX_CI_FLAKY_RERUNS`` — deliberately ONE re-run,
        not a retry loop: two independent observations is the whole ask).
        Call sites duck-type via ``getattr(ci, "rerun_failed_for_pr",
        None)`` so a `CiStore` stand-in that predates this capability (most
        duck-typed test stubs, :class:`coord.gate_snapshot.GateSnapshot`)
        simply doesn't offer it — read as "could not trigger a re-run",
        the same fail-safe fallback an actual `gh` failure produces (#2252:
        "if the re-run cannot be triggered, fall back to today's
        behaviour").
        """
        ...

    def rerun_job(self, repo: str, run_id: str, job_id: str) -> bool:
        """Re-run ONLY job *job_id* within run *run_id* on *repo*.
        Returns whether it worked.

        The explicit-id counterpart to `rerun_for_pr`/`rerun_failed_for_pr`:
        those two discover run ids by reading a PR's checks; this skips
        discovery and reruns exactly the one job the caller already
        identified — the single-job primitive behind ``coord ci rerun
        --run ID --job ID``, and the seam a scripted caller (e.g. an
        unattended CI-babysitting agent) should reach for instead of
        shelling out to ``gh run rerun --job`` directly.

        Optional/duck-typed like `rerun_failed_for_pr`: call sites use
        ``getattr(ci, "rerun_job", None)`` so a `CiStore` stand-in that
        predates this capability simply doesn't offer it.
        """
        ...

    def rerun_run(self, repo: str, run_id: str) -> bool:
        """Re-run explicit run *run_id* on *repo*, bypassing PR-check
        discovery entirely. Returns whether it worked.

        The explicit-id counterpart to :meth:`rerun_for_pr` the way
        :meth:`rerun_job` is to it at the job level: ``rerun_for_pr``
        discovers run ids by reading a PR's checks and reruns every one of
        them; this skips discovery and reruns exactly the one run id the
        caller already has — ``coord ci rerun REPO PR --run ID`` with no
        ``--job``, or any other caller holding a run id from
        :meth:`list_runs_for_branch`.

        Optional/duck-typed like `rerun_job`: call sites use
        ``getattr(ci, "rerun_run", None)`` so a `CiStore` backend that
        does not implement an explicit-run-id rerun (no GitHub Actions
        run model behind it, or CI gating opted out entirely) declines
        rather than silently falling back to a different backend.
        """
        ...

    def list_runs_for_branch(
        self, repo: str, branch: str, *, event: str | None = None, limit: int = 20,
    ) -> list[RunSummary]:
        """The last *limit* CI runs pushed to *branch* on *repo* (#3405),
        newest first — the branch/event-scoped read every method above this
        one lacks (see :class:`RunSummary`'s docstring for why that gap
        mattered).

        *event* narrows to one GitHub Actions/GitLab pipeline trigger event
        (``"push"``, ``"pull_request"``, ...) when given; ``None`` returns
        every event. Purely a visibility read, same posture as
        :meth:`list_jobs_for_run` — best-effort, returns ``[]`` on any read
        failure rather than raising or synthesizing a failing placeholder,
        since nothing here gates a merge.
        """
        ...

    # ── #4165: structured-outcome counterparts ─────────────────────────
    #
    # `rerun_for_pr`/`rerun_failed_for_pr`/`rerun_job`/`rerun_run` above
    # are the pre-#4165 bool contract, kept exactly as-is so every existing
    # caller (`coord.merge_queue`, `coord.ci_fix`, `coord/commands/pr.py`)
    # that treats a rerun result as a plain bool never has to change.
    # `coord ci rerun` is the one caller that needs the REASON a refusal
    # happened — "no checks found" vs "gh refused: ..." vs "still in
    # progress" were all the same unexplained `False` before — and these
    # four are its seam. Optional/duck-typed exactly like `rerun_job`/
    # `rerun_run` above: a `CiStore` backend that predates this capability
    # (a GitLab backend, most test stubs) simply doesn't offer it, and
    # `coord/commands/ci.py` falls back to wrapping the plain bool method's
    # result in a reason-less `RerunOutcome`.

    def rerun_for_pr_detail(self, repo: str, number: int) -> RerunOutcome:
        """Structured counterpart to :meth:`rerun_for_pr` (#4165)."""
        ...

    def rerun_failed_for_pr_detail(self, repo: str, number: int) -> RerunOutcome:
        """Structured counterpart to :meth:`rerun_failed_for_pr` (#4165)."""
        ...

    def rerun_job_detail(self, repo: str, run_id: str, job_id: str) -> RerunOutcome:
        """Structured counterpart to :meth:`rerun_job` (#4165)."""
        ...

    def rerun_run_detail(self, repo: str, run_id: str) -> RerunOutcome:
        """Structured counterpart to :meth:`rerun_run` (#4165)."""
        ...

    def get_run_status(self, repo: str, run_id: str) -> str:
        """Lifecycle status (``queued``/``in_progress``/``completed``/...)
        of run *run_id* on *repo* (#4165) — what ``coord ci rerun --wait``
        polls to learn a still-in-progress run has finished, so it can
        retry the rerun that refusal blocked. Optional/duck-typed like the
        ``*_detail`` methods above; a backend without it means ``--wait``
        has nothing to poll and simply returns the original refusal.
        """
        ...


class NoOpCi:
    """Always-available fallback that returns no checks and reruns nothing.

    Used when the user opts out of CI gating with ``ci_store: { type: none }``
    or when no backend is configured.  ``is_available`` is ``False`` so callers
    can distinguish "no CI configured" from "CI says all clear".
    """

    def list_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
        return []

    def list_all_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
        """No-op: CI gating is disabled entirely, so there is nothing to
        show either the gate or an operator (#2446)."""
        return []

    @property
    def is_available(self) -> bool:
        return False

    def expects_checks(self, repo: str, number: int) -> bool:
        """Always ``False`` — CI gating is opted out entirely (#1904), so an
        empty check list is never "checks absent", it's "no CI here"."""
        return False

    def rerun_for_pr(self, repo: str, number: int) -> bool:
        """No-op: CI gating is disabled entirely, so there is nothing to
        re-run and nothing to report as stale (#1851)."""
        return False

    def list_jobs_for_run(self, repo: str, run_id: str) -> list[JobRun]:
        """No-op: CI gating is disabled entirely, so there is no job/step
        detail to fetch (#1892)."""
        return []

    def rerun_failed_for_pr(self, repo: str, number: int) -> bool:
        """No-op: CI gating is disabled entirely, so there is nothing to
        re-run (#2252)."""
        return False

    def rerun_job(self, repo: str, run_id: str, job_id: str) -> bool:
        """No-op: CI gating is disabled entirely, so there is nothing to
        re-run."""
        return False

    def rerun_run(self, repo: str, run_id: str) -> bool:
        """No-op: CI gating is disabled entirely, so there is nothing to
        re-run."""
        return False

    def list_runs_for_branch(
        self, repo: str, branch: str, *, event: str | None = None, limit: int = 20,
    ) -> list[RunSummary]:
        """No-op: CI gating is disabled entirely, so there is no run
        history to report (#3405)."""
        return []

    _NO_CI_REASON = "CI gating is disabled (ci_store: type: none) — nothing to rerun"

    def rerun_for_pr_detail(self, repo: str, number: int) -> RerunOutcome:
        """No-op counterpart to :meth:`rerun_for_pr` (#4165)."""
        return RerunOutcome(ok=False, reason=self._NO_CI_REASON)

    def rerun_failed_for_pr_detail(self, repo: str, number: int) -> RerunOutcome:
        """No-op counterpart to :meth:`rerun_failed_for_pr` (#4165)."""
        return RerunOutcome(ok=False, reason=self._NO_CI_REASON)

    def rerun_job_detail(self, repo: str, run_id: str, job_id: str) -> RerunOutcome:
        """No-op counterpart to :meth:`rerun_job` (#4165)."""
        return RerunOutcome(ok=False, reason=self._NO_CI_REASON)

    def rerun_run_detail(self, repo: str, run_id: str) -> RerunOutcome:
        """No-op counterpart to :meth:`rerun_run` (#4165)."""
        return RerunOutcome(ok=False, reason=self._NO_CI_REASON)

    def get_run_status(self, repo: str, run_id: str) -> str:
        """No-op: CI gating is disabled entirely, so there is no run to
        poll the status of (#4165)."""
        return ""


# ── Classification helpers ──────────────────────────────────────────────────

# #1525: allow-list of conclusions known to be benign, not a deny-list of
# conclusions known to be bad. Before this, `_FAILED_CONCLUSIONS` enumerated
# {"failure", "cancelled", "timed_out", "action_required"} and anything NOT
# in that set — a `"stale"` conclusion, a future GitHub conclusion this code
# had never seen, or the synthetic `"unknown"` conclusion GitHubCi emits when
# a `gh pr checks` read fails — silently read as "not failing", i.e. passing.
# That is exactly the fail-open shape that let PR #1521 merge over a red
# `test (3.12)` run: an unrecognised or unreadable conclusion must default to
# BLOCKING, never to passing.
_PASSING_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})


def _is_failing_conclusion(conclusion: str | None) -> bool:
    return conclusion not in _PASSING_CONCLUSIONS


def failed_checks(checks: list[CheckRun]) -> list[CheckRun]:
    """Return completed checks whose conclusion is not affirmatively passing.

    Only evaluates ``status == "completed"`` checks — an in-flight check has
    ``conclusion is None`` and is handled by :func:`in_flight_checks`
    instead, not counted as failed here.
    """
    return [
        c for c in checks
        if c.status == "completed" and _is_failing_conclusion(c.conclusion)
    ]


def in_flight_checks(checks: list[CheckRun]) -> list[CheckRun]:
    """Return checks that are queued or running (not yet completed)."""
    return [c for c in checks if c.status != "completed"]


# ── Check-set shrinkage guard (#3263) ────────────────────────────────────────
#
# coord-tui#83 merged 1.3s into a PARTIAL re-run ("Re-run failed jobs") of a
# failing required check: the re-run invalidates only that ONE check-run's
# record on GitHub's side, which can briefly (~seconds) disappear from
# `list_checks_for_pr`'s result entirely while it re-registers — the
# untouched, already-green siblings stay right where they were. That leaves
# the read non-empty and entirely completed+success, which satisfies
# `failed_checks`/`in_flight_checks`/`checks_are_stale` vacuously, same as
# #1904's empty-list hole but on the NON-empty side: nothing in the read
# itself says "incomplete", because the check that would say so is exactly
# the one missing.
#
# A FULL re-run (or the #1925 freshly-triggered-rerun window `wait_for_ci_
# settle` guards) empties the WHOLE list, which #1904's `checks_absent`
# handling already fails closed on. This is that case's non-empty sibling:
# `checks != []` but still not the complete picture.
#
# The fix has nothing to do with WHY a check vanished — a partial re-run, a
# transient API omission, GitHub's own eventual consistency — only that it
# WAS observed for this exact commit and is no longer there. `shrunk_check_
# names` is the pure comparison; the caller (`coord.merge_queue`) is
# responsible for persisting the "previously observed" set per (PR, head
# SHA) across reads — see `QueuedMerge.ci_seen_checks_sha`/`ci_seen_check_
# names_json` and `_ci_record_seen_check_names`/`_ci_shrunk_check_names`.
def shrunk_check_names(
    seen_names: "Iterable[str]", checks: list[CheckRun]
) -> frozenset[str]:
    """Names in *seen_names* that are no longer present in *checks* (#3263).

    Pure set difference — no notion of "previously observed" lives here;
    that is the caller's persisted state (see this section's header
    comment). An empty *checks* is deliberately not special-cased: a caller
    that has already special-cased "no checks at all" (#1904's own
    ambiguity, or a legitimate fall-through like #1877's conflicted-PR
    routing) should not call this at all for that read, since "everything
    vanished" and "nothing was ever expected" are exactly the distinction
    #1904 exists to make and this function has no way to tell them apart.

    Returns an empty ``frozenset`` (nothing missing) when *seen_names* is
    empty — the "first observation of this commit, nothing to compare
    against yet" case; see the caller's reset-on-new-SHA behaviour.
    """
    current = {c.name for c in checks}
    return frozenset(name for name in seen_names if name not in current)


# ── Shifting-subset flake detection (#3809) ──────────────────────────────────
#
# #2252 grants a required-check failure exactly one rerun, then — on the
# second read — treats "still red" as "confirmed real" unconditionally. That
# is right for a genuine regression (the same test fails every run) but
# wrong for an environment-flaky suite whose failing subset *shifts* between
# runs: nothing in the diff is broken, yet #2252's own fall-through emits
# ``checks_failed``, which #2510's ci-fix dispatch takes at face value and
# sends a worker to go "fix" a test that was never actually broken — the
# refund-loop pathology #3745 and #3760 describe.
#
# ``shifted_failed_check_names`` is the pure comparison the caller (#2252's
# rerun seam in :mod:`coord.merge_queue`) needs to tell the two apart: same
# failing name(s) on both reads is a regression (empty return, unchanged
# #2252 behaviour); any name added or dropped between reads is evidence of
# flakiness, not a code defect (non-empty return). As with ``shrunk_check_
# names``, persisting the earlier read across calls is the caller's job
# (``QueuedMerge.ci_flaky_pending``), not this function's.
def shifted_failed_check_names(
    prev_failed_names: "Iterable[str]", checks: list[CheckRun]
) -> frozenset[str]:
    """Names that differ between *prev_failed_names* and this read's failing
    checks (#3809).

    Pure symmetric-difference comparison: empty when the exact same check
    name(s) are failing on both reads (a deterministic, real failure — the
    caller should treat this the same as before this function existed and
    fall through to its ``checks_failed`` path). Non-empty when a name was
    added or dropped between reads (the failing subset shifted — evidence
    of environment flakiness, not a code defect; the caller should rerun
    again rather than dispatch a fix).
    """
    current = {c.name for c in failed_checks(checks)}
    return frozenset(current ^ set(prev_failed_names))


# ── Post-rerun settle wait (#1925) ──────────────────────────────────────────
#
# `coord merge --revalidate`'s CI arm (`_apply_ci_revalidation` in
# `coord/commands/merge.py`) triggers `rerun_for_pr` for an entry whose CI
# checks are green but stale (predate the current base), then used to hand
# the entry straight to `merge_queue.process()`'s gate a moment later.
# `rerun_for_pr` invalidates the check cache, so that very next
# `list_checks_for_pr` read can land in the few-second window before GitHub
# has created ANY check-run record for the new workflow run: `gh pr checks`
# itself errors ("no checks reported on the ... branch"), which
# `coord.ci_github.GitHubCi._fetch` (correctly, per #1525) turns into a
# synthetic `conclusion="unknown"` check — and the fail-closed allow-list
# blocks on that exactly as it should for a GENUINE unreadable status. The
# bug was evaluating the gate a heartbeat after triggering the very re-run
# that caused this transient, self-inflicted reading — reliably, every time,
# since a freshly-triggered run cannot possibly have registered yet.
#
# `wait_for_ci_settle` closes that window: after triggering, poll (bounded)
# until the new run has both registered on GitHub AND finished, so the gate
# evaluates a real result — a genuine pass or a genuine failure — instead of
# the registration gap. This is what lets a healthy branch merge in the same
# `--revalidate` invocation instead of needing a human to come back once CI
# settles.
CI_RERUN_POLL_INTERVAL_SECONDS = 10.0

# ~3 minutes was the observed real-world settle time for the two 2026-08-07
# reproductions (#1925). This gives roughly a 2x margin without making a
# healthy `--revalidate` run hang needlessly long once CI is genuinely done.
CI_RERUN_MAX_WAIT_SECONDS = 360.0


def is_unreadable_check_name(name: str) -> bool:
    """The name-only half of :func:`is_unreadable_check` (#3438).

    Split out so a caller holding only a bare check *name* — not a full
    ``CheckRun`` with a ``.conclusion`` — can still recognize the #1525
    synthetic stand-in. This is exactly the shape of
    ``QueuedMerge.ci_seen_check_names_json`` (:mod:`coord.merge_queue`'s
    #3263 shrinkage guard persists names, not whole ``CheckRun`` objects),
    so a row poisoned before #3438's write-side fix — one whose stored JSON
    already contains a synthetic name — can be filtered on *read* too,
    recovering in place rather than needing manual DB repair.

    One question, one answer: :func:`is_unreadable_check` delegates here for
    its own name check rather than re-deriving the same prefix/substring
    test, so the two can never drift apart.

    Also true for a name still carrying an unexpanded GitHub Actions
    expression (``${{ ... }}``) — the placeholder a matrix job's check
    carries while queued, before GitHub expands its ``matrix.*`` context into
    the real name (#4277). That placeholder is observed once, during the
    queued window, and then permanently replaced by the expanded name(s); a
    literal string match on it can never "reappear", so #3263's shrinkage
    guard (`_ci_seen_check_names`/`_ci_record_seen_check_names` in
    :mod:`coord.merge_queue`) would otherwise wait forever for a name GitHub
    will never report again. Filtering it here — rather than in the guard
    itself — keeps it out of ``ci_seen_check_names_json`` in the first place
    and repairs any row already poisoned before this fix, the same as the
    #1525 stand-in above.
    """
    return (name.startswith("coord: ") and "read CI status" in name) or "${{" in name


def is_unreadable_check(check) -> bool:
    """True for the #1525 synthetic "could not read CI status" / "gh too
    old" stand-ins (``coord.ci_github._unreadable_check`` /
    ``_gh_too_old_check``) — the read itself failed, so this says nothing
    about the code yet. Duck-typed on ``.conclusion``/``.name`` rather than
    importing ``coord.ci_github`` — this module must stay backend-agnostic,
    and every stub/fake ``CheckRun``-alike in the test suite already has
    both attributes.

    Public (#2347) — :mod:`coord.merge_queue` reuses this directly to
    classify a ``checks_failed`` block whose failures are ALL this stand-in
    as a bare check-list *fetch* failure (``CI_UNREADABLE_PREFIX``), distinct
    from both a real "still running" and a real "ran and failed" verdict; see
    that module's docstring for the classification this feeds.

    Deliberately narrower than "any ``coord: ``-named synthetic check with
    ``conclusion == "unknown"``": :class:`coord.gate_snapshot.GateSnapshot`
    (the board *read* path's ``CiStore`` — :mod:`coord.merge_queue`'s
    ``_entry_gate_status`` can be, and in production is, called with one —
    see ``coord.serve_app``'s ``/board`` handler) emits its OWN such
    stand-in, ``_stale_check`` (``"coord: gate snapshot stale (...)"``), for
    a completely different local condition — the daemon's own refresh loop
    fell behind, not a GitHub read failure — and #2347's classification must
    not relabel that as "GitHub unreachable". Both `coord.ci_github` stand-ins
    share the phrase "read CI status" in their name; `_stale_check` does not,
    so requiring it is what keeps the two apart without this module having
    to import `coord.gate_snapshot` (which itself imports `coord.ci_store` —
    the reverse import would cycle) or duck-type on anything less stable
    than the prose these three call sites already commit to.
    """
    name = str(getattr(check, "name", ""))
    return getattr(check, "conclusion", None) == "unknown" and is_unreadable_check_name(name)


@dataclass
class CiSettleResult:
    """Outcome of :func:`wait_for_ci_settle` (#1925).

    ``settled`` is the only thing callers need to branch on: ``True`` means
    *checks* is a genuine, resolved result (real pass or real fail) safe to
    hand to the merge gate. ``False`` means the wait budget ran out first —
    ``registering`` then distinguishes *why*: ``True`` is the self-inflicted
    "the re-run we just triggered still hasn't registered/resolved" case
    (never a real CI verdict), ``False`` means real checks are in flight and
    have simply not finished yet (an honest, already-correctly-classified
    ``checks_pending``).
    """

    settled: bool
    checks: list[CheckRun]
    waited_seconds: float
    registering: bool = False


def wait_for_ci_settle(
    ci_store: "CiStore",
    repo: str,
    number: int,
    *,
    timeout: float = CI_RERUN_MAX_WAIT_SECONDS,
    poll_interval: float = CI_RERUN_POLL_INTERVAL_SECONDS,
    echo=None,
    echo_label: str = "--revalidate",
    sleep=None,
    clock=None,
) -> CiSettleResult:
    """Bounded poll for a just-triggered CI re-run to register and finish.

    *echo_label* names the caller in the progress message (defaults to the
    original ``coord merge --revalidate`` caller); pass the actual command
    name for a different caller rather than leaving a mismatched label in
    its output.

    Only ever called right after a successful :meth:`CiStore.rerun_for_pr`
    (#1925) — see this section's header comment for the exact bug this
    closes. Every poll invalidates the backend's cache first (best-effort;
    only :class:`coord.ci_github.GitHubCi` implements ``invalidate``, so a
    stub without it is left alone) so each read is a fresh one, not a cached
    pre-rerun snapshot.

    A "registering" read — no checks at all yet, or every check present is
    one of the #1525 synthetic unreadable stand-ins (see
    :func:`is_unreadable_check`) — never counts as settled, however many
    times it's observed; only real, resolved checks do. Genuinely in-flight
    real checks (a run that registered and is now actually executing) also
    keep polling — that's the ordinary "wait for CI to finish" case this
    function exists to cover, not just the registration gap.

    Returns as soon as *checks* is non-empty, none of it is the synthetic
    unreadable stand-in, and none of it is still in-flight — i.e. a genuine
    resolved result, pass or fail alike; the caller (and ultimately
    ``merge_queue.process()``) decides what that result means. Gives up once
    *timeout* elapses, returning whatever was last observed with
    ``settled=False``.
    """
    echo = echo or (lambda msg: None)
    sleep = sleep if sleep is not None else time.sleep
    clock = clock if clock is not None else time.monotonic

    start = clock()
    checks: list[CheckRun] = []
    announced = False
    while True:
        invalidate = getattr(ci_store, "invalidate", None)
        if callable(invalidate):
            try:
                invalidate(repo, number)
            except Exception:  # noqa: BLE001 — best-effort cache-bust only
                pass
        checks = ci_store.list_checks_for_pr(repo, number)
        registering = not checks or all(is_unreadable_check(c) for c in checks)
        if not registering and not in_flight_checks(checks):
            return CiSettleResult(
                settled=True, checks=checks, waited_seconds=clock() - start,
            )
        elapsed = clock() - start
        if elapsed >= timeout:
            return CiSettleResult(
                settled=False, checks=checks, waited_seconds=elapsed,
                registering=registering,
            )
        if not announced:
            echo(
                f"  {echo_label}: waiting for the CI re-run on {repo}#{number} "
                "to register and settle before evaluating the gate..."
            )
            announced = True
        sleep(poll_interval)


# #1892: two real signatures — recorded from JDonaghy/claude-coordinator run
# 31117792472 and JDonaghy/vimcode run 31119463000, both 2026-08-06 — for a
# CI failure that says nothing about the code:
#
# 1. Never assigned a runner: cancelled at the queue timeout, `runner_name`
#    empty, `steps` empty. GitHub does create a job record for this (unlike
#    a run that never even reaches job-scheduling), but with zero steps.
# 2. Got a runner, died before checkout: exactly one step, named literally
#    "Set up job", with a non-passing conclusion — nothing past it ran, so
#    no repo code executed either.
#
# Deliberately narrow — see this module's `_PASSING_CONCLUSIONS` comment for
# the identical lesson learned the hard way (#1525) about allow-lists vs.
# catch-alls, and the issue's own hazard note: a classifier that is too eager
# becomes a way to launder real failures into "infrastructure". Prefer false
# negatives — a platform failure misread as real costs one manual unblock; a
# real failure misread as platform noise costs a bad merge. So both
# `check is None`/`job is None` (no job data — including a fetch failure;
# see `CiStore.list_jobs_for_run`'s docstring) and any shape that isn't
# EXACTLY one of the two above read as "carries a verdict", never as
# verdictless.
_SET_UP_JOB_STEP_NAME = "Set up job"


def is_verdictless_job(check: CheckRun, job: JobRun | None) -> bool:
    """True when *check* failed for a reason that says nothing about the
    code — see the two signatures documented above (#1892).

    Only meaningful for a check :func:`failed_checks` already selected
    (``status == "completed"`` and a non-passing conclusion); a check that
    is still in flight, or one this function is asked about with no
    matching *job* record, always reads ``False`` — "carries a verdict",
    the safe default per the false-negative bias above.

    This is a **narrower** question than the merge gate's own — it does not
    change whether the check counts as failed (:func:`failed_checks` is
    untouched), only whether the failure is evidence about the *code*. Used
    exclusively by the drive's retry accounting (:mod:`coord.merge_queue`'s
    ``_ci_infra_reason``), never by the gate itself.
    """
    if check.status != "completed" or job is None:
        return False
    if check.conclusion == "cancelled":
        return len(job.steps) == 0
    failed_steps = [
        s for s in job.steps if s.conclusion not in (None, "success", "skipped")
    ]
    return len(failed_steps) == 1 and failed_steps[0].name == _SET_UP_JOB_STEP_NAME


# ── Check/job desync — "CI stuck" (#4070) ───────────────────────────────────
#
# A check's own lifecycle (queued/in_progress/completed, read via `gh pr
# checks`) and its job's lifecycle (read separately via the jobs API) are two
# independent GitHub reads that are *supposed* to agree — but GitHub's checks
# surface has been observed to wedge: a check keeps reporting in_progress (or
# queued) indefinitely while the Actions job it names has already finished,
# with a real conclusion, in the jobs API. That isn't "still running" (the
# ordinary, honest `in_flight_checks` case `CI_PENDING_PREFIX` already
# covers) — it's the checks surface itself failing to reflect ground truth,
# and no amount of further waiting resolves it; only a rerun (or GitHub's own
# eventual reconciliation) does.
#
# `CI_STUCK_THRESHOLD_SECONDS` is a deliberately long floor: a check briefly
# ahead of its job's completion (the job finished a few seconds before the
# checks API caught up) is normal eventual-consistency lag, not a desync —
# only a gap this wide across BOTH reads is confident evidence of the stuck
# state rather than ordinary polling skew.
CI_STUCK_THRESHOLD_SECONDS = 1800.0  # 30 minutes


def is_checks_jobs_desync(
    check: CheckRun,
    job: JobRun | None,
    *,
    now: float,
    threshold_seconds: float = CI_STUCK_THRESHOLD_SECONDS,
) -> bool:
    """True when *check* has been in_progress/queued for longer than
    *threshold_seconds* while its own *job* already reports ``completed`` in
    the jobs API (#4070) — a checks/jobs desync, not an honest "still
    running".

    A completed check is never asked about here (``in_flight_checks``'s own
    filter already excludes it from the caller's *pending* set; this
    function doesn't re-check `check.status == "completed"` explicitly
    against that case, but reads it as `False` the same way #1892's sibling
    does for a mismatched expectation — see below). ``check.started_at``
    missing, or *now* not yet past the threshold, both read as "not stuck
    yet" — this predicate has no stale-leaning bias of its own the way
    :func:`checks_are_stale` does, because getting this wrong the other way
    (calling a genuinely-running check "stuck") invites a pointless rerun of
    a check that was always going to finish on its own.

    A missing *job* (no match for this check's `job_id` in the run's job
    list — see :meth:`CiStore.list_jobs_for_run`) reads as "not stuck" —
    the same false-negative bias :func:`is_verdictless_job` takes toward
    absent job data: a confirmed desync needs positive evidence from BOTH
    reads, not the absence of one.
    """
    if check.status == "completed":
        return False
    if check.started_at is None:
        return False
    if (now - check.started_at) < threshold_seconds:
        return False
    if job is None:
        return False
    return job.status == "completed"


def checks_are_stale(checks: list[CheckRun], base_commit_time: float | None) -> bool:
    """True when *checks* predate *base_commit_time* (#1851).

    GitHub attaches ``pull_request`` check runs to the PR's *head* SHA and
    re-runs them on head ``synchronize`` — never on base movement — so a
    check that started before the base's newest commit landed never saw that
    commit. ``started_at`` (not ``completed_at``) is the comparison point:
    what matters is what the base looked like when the run *began*, not when
    it finished.

    Originally written for the caller's all-**passing** remainder — apply
    :func:`failed_checks`/:func:`in_flight_checks` first and pass what's
    left, so this never contradicts "CI failed"/"CI running" with a third,
    competing reading of the same checks. #1986 also calls this with the
    FAILED remainder instead (``coord.merge_queue``'s ``checks_failed``
    path): the comparison itself never inspects ``conclusion``, only
    ``started_at``, so "did this run predate the base?" is the identical
    question either way — there is no second notion of CI staleness for the
    red case, only a second caller asking the same one (#2096: one question,
    one answer). Which verdict a stale run carries decides what the caller's
    message says; it never decides whether the merge blocks. An empty
    *checks* list (nothing to compare) reads as not-stale; the caller's own
    "no checks" handling covers that case — see :meth:`CiStore.expects_checks`
    and ``coord.merge_queue``'s ``checks_absent`` gate (#1904), which now
    implements exactly that handling at all three call sites.

    Fails closed toward **stale** — mirroring
    :func:`coord.merge_queue._base_move_is_inert`'s documented bias ("a false
    'fresh' merges untested code; a false 'stale' only costs a re-run") —
    whenever the comparison can't be made with confidence: *base_commit_time*
    unreadable/``None``, or any check missing ``started_at``. Clock and
    ordering skew between GitHub's check timestamps and its branch-commit
    timestamps are real; this predicate is not exact, and errs toward the
    cheap re-run rather than the silent stale-green pass.
    """
    if not checks:
        return False
    if base_commit_time is None:
        return True
    return any(c.started_at is None or c.started_at < base_commit_time for c in checks)


def build_ci_store(
    ci_store_type: str, *, host: str | None = None, token_env: str | None = None
) -> CiStore:
    """Construct the CiStore backend named by ``ci_store_type``.

    Centralised here so callers (merge gate, TUI fetcher, tests) don't need to
    branch on the config value themselves. Unknown types fall back to NoOpCi
    so a typo in coordinator.yml doesn't crash the merge command.

    ``host``/``token_env`` (#1897) are only consumed by the ``gitlab``
    backend — every other backend ignores them, so existing callers that
    only ever pass ``ci_store_type`` keep working unmodified. Falsy values
    (``None`` or ``""``) are treated as "use the backend's own default"
    rather than forwarded as an explicit override.
    """
    if ci_store_type == "github":
        from coord.ci_github import GitHubCi  # noqa: PLC0415
        return GitHubCi()
    if ci_store_type == "gitlab":
        from coord.ci_gitlab import GitLabCi  # noqa: PLC0415
        kwargs: dict[str, str] = {}
        if host:
            kwargs["host"] = host
        if token_env:
            kwargs["token_env"] = token_env
        return GitLabCi(**kwargs)
    return NoOpCi()


def summarize(checks: list[CheckRun]) -> str:
    """One-line summary: ``2✓ 1✗`` or ``no checks``.

    Used by the TUI under the Merge stage row and by the CLI when reporting
    why a merge was refused.
    """
    if not checks:
        return "no checks"
    passed = sum(1 for c in checks if c.conclusion == "success")
    failed = len(failed_checks(checks))
    running = len(in_flight_checks(checks))
    parts: list[str] = []
    if passed:
        parts.append(f"{passed}✓")
    if failed:
        parts.append(f"{failed}✗")
    if running:
        parts.append(f"{running}⋯")
    return " ".join(parts) if parts else "no checks"


def summarize_counts(checks: list[CheckRun]) -> CiCheckSummary:
    """Structured rollup of *checks*, mirroring the classification the TUI's
    (now-deleted) ``fetch_ci_check_summary`` used to compute client-side:

    - not yet ``completed`` → running
    - completed + conclusion NOT in ``_PASSING_CONCLUSIONS`` → failed (name +
      first URL captured); this is an allow-list (#1525), so an unrecognised
      or synthetic ``"unknown"`` conclusion counts as failed
    - completed + conclusion in ``_PASSING_CONCLUSIONS`` (success / skipped /
      neutral) → passed

    Used to populate :class:`coord.merge_queue.PlannedMerge.ci_summary` so the
    `/board` payload carries everything the TUI renders as CI badges (#1344).
    """
    # `checks` items are `CheckRun` in production but tests commonly pass
    # lighter duck-typed fakes (see `failed_checks`/`in_flight_checks` above,
    # which only ever touch `.status`/`.conclusion`) — `getattr` with a
    # default keeps this function tolerant of fakes that omit `.url`.
    passed = failed = running = 0
    failed_names: list[str] = []
    first_failed_url: str | None = None
    for c in checks:
        if c.status != "completed":
            running += 1
            continue
        if _is_failing_conclusion(c.conclusion):
            failed += 1
            failed_names.append(c.name)
            url = getattr(c, "url", "") or ""
            if first_failed_url is None and url:
                first_failed_url = url
        else:
            passed += 1
    return CiCheckSummary(
        passed=passed,
        failed=failed,
        running=running,
        failed_names=failed_names,
        first_failed_url=first_failed_url,
    )
