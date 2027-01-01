"""Environmental-vs-work failure classification, resume scheduling, and the
pre-relaunch liveness gate (#1590).

WHY THIS EXISTS.  A terminal failure has two very different causes that today
look identical to every consumer:

* **work** — the tests failed, the review rejected the branch, no commits were
  produced, the worker errored out.  Retrying unchanged is pointless; the
  right end state is BLOCKED, in front of a human.
* **environmental** — the Claude API returned 529/overloaded, the account hit
  its usage limit mid-session, the network dropped.  The work is untouched and
  probably fine; the right end state is "wait for the weather, then resume",
  and it must never consume the work-attempt budget.

Three environmental hits currently BLOCK a node whose code is perfectly fine,
and record *"drive died 3x without closing the issue"* — which sends the next
person looking at the work instead of the weather.

WHAT THIS MODULE IS.  Three primitives, in dependency order:

1. :func:`classify_failure` (plus the log/result-event conveniences) — the
   load-bearing decision.  Everything else consumes it.
2. :func:`plan_usage_limit_resume` — turn the ``reset_at_raw`` that
   :class:`coord.worker_events.UsageLimitKill` already parses (and currently
   throws away) into an absolute *resume at* instant.
3. :func:`probe_environment_liveness` / :func:`gate_relaunch` — don't spend a
   retry into a service that is still down; back off with a ceiling in the
   tens of minutes, not 60s.

THE TAXONOMY IS DELIBERATELY LOPSIDED.  Misclassifying a genuine work failure
as ``environmental`` means it retries forever instead of surfacing — strictly
worse than the bug this fixes.  So:

* ``environmental`` requires a **positive, specific** signal from an explicit
  allow-list (usage limit / 5xx-or-429 API status / overloaded / a named
  transport error).  There is no catch-all branch.
* Everything else — including "we have no idea" — is ``work``.
* The text-scanning patterns are anchored on wire-format tokens
  (``api_error_status``, ``overloaded_error``, ``ECONNRESET``) that cannot
  plausibly appear in a coordinator-authored work-failure summary.  A bare
  ``529`` or the word "overloaded" is **not** a signal.

FEED IT TERMINAL SUMMARIES, NOT TRANSCRIPTS.  ``failure_reason`` /
``terminal_reason`` are short strings the coordinator wrote; they are scanned
unconditionally.  ``result_text`` is worker-authored prose and is scanned
**only** when ``is_error`` is truthy — otherwise a worker that merely
*discusses* an outage (this issue's own transcript, for instance) would
classify as environmental.  Never pass a whole log tail as ``result_text``;
use :func:`classify_log`, which pulls the last ``result`` event for you.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#1710 inventory — these four stay as direct ``coord.worker_events`` imports
# rather than routed through a ``Provider``:
# * ``is_usage_limit_reason``/``USAGE_LIMIT_REASON_PREFIX`` are a trivial
#   string-prefix predicate over an already-derived ``failure_reason`` value,
#   not a log-format parse (mirrors the identical note in ``coord.notify``).
# * ``detect_usage_limit_kill``/``detect_usage_limit_kill_in_log`` scan for
#   the literal ``claude`` CLI's own subscription "You've hit your session
#   limit" wording — inherently claude-specific business text with no
#   generic equivalent; ``Capabilities``/``WorkerSummary`` don't model a
#   generic "usage limit kill" concept, and inventing one is out of scope
#   (non-goal: rewriting ``coord.worker_events``).
# ``classify_log`` (below) is the one function here that DOES read a
# provider's own log shape, and it routes through ``provider.parse_log()``.
from coord.worker_events import (
    detect_usage_limit_kill,
    detect_usage_limit_kill_in_log,
    is_usage_limit_reason,
    USAGE_LIMIT_REASON_PREFIX,
)

if TYPE_CHECKING:
    from coord.config import Config
    from coord.providers.base import Provider

# ── the two classes ─────────────────────────────────────────────────────────

ENVIRONMENTAL = "environmental"
WORK = "work"

# Environmental sub-kinds. Stable strings — downstream (the sequencer's
# `environment-degraded` bookkeeping) may key off them.
KIND_USAGE_LIMIT = "usage_limit"
KIND_API_ERROR = "api_error"
KIND_NETWORK = "network"
#: #3670: the test-runner/worktree infrastructure itself failed (a
#: worktree deleted out from under a live run, a runner killed before it
#: could report, no exit status ever produced) — the coordinator's own
#: diagnosis of a lost Test-stage leg, never a verdict about the code
#: under test.
KIND_INFRA = "infra"
#: #3705: a Test-stage worker died with literally no `failure_reason` to
#: classify — not "classified as work because the text didn't match any
#: environmental pattern" (that case has real diagnostic text and stays
#: `KIND_WORK`), but zero evidence at all. See :func:`silent_test_death`.
KIND_SILENT = "silent"
#: #4018: the agent's own pre-spawn setup failed — a worktree checkout
#: (`AgentServer._setup_worktree`) or a `pull_repos` pull (`AgentServer.
#: _pull_then_spawn`) — before a worker process ever started. This is the
#: coordinator/agent's own infrastructure failing to prepare a workspace,
#: never a verdict about code the worker wrote (no worker ever ran), so it
#: is classified the same way as the Test-stage #3670 infra outage: wait
#: and retry, don't spend the work-attempt budget on it.
KIND_SETUP = "setup"
#: #4402: the host itself ran out of disk — a worktree/venv/build step dies
#: with the OS's own `ENOSPC`/"No space left on device" errno text, not
#: because the work is broken. Same bucket as `KIND_INFRA`/`KIND_SETUP`: the
#: coordinator's/agent's own environment failed to prepare, never a verdict
#: about code a worker wrote (the 2026-12-12 incident: a worker crashed with
#: zero captured output, and a separate `coord agent update` failed with
#: `venv creation failed` — both were the SAME disk-full host, surfaced
#: nowhere as that root cause until now).
KIND_DISK = "disk"
#: #4536: `AgentServer.assign`'s worktree setup was refused because a
#: SIBLING assignment still holds the branch's worktree (the #3670/#3912
#: collision refusal) — distinct from `KIND_SETUP` because this one is
#: known-temporary: it clears on its own the instant the holder assignment
#: reaches a terminal state, whereas a genuine setup failure (a bad branch
#: name, a corrupt repo) does not. Carries the still-live holder's
#: assignment id as `FailureClassification.holder` so a caller (the Test
#: stage's environmental-retry classifier, the drive's fix/retry path) can
#: name it without re-parsing the reason text itself.
KIND_WORKTREE_COLLISION = "worktree_collision"
KIND_WORK = "work"

#: HTTP statuses from the Claude API that mean "the provider, not the work".
#: An explicit allow-list, never a range test on "not 2xx": 4xx other than 429
#: (400 bad request, 401/403 auth, 404) are *our* bug or *our* config and must
#: surface, not retry forever.
ENVIRONMENTAL_API_STATUSES = frozenset({429, *range(500, 600)})

#: ``coord.network`` classified states that mean the transport, not the work.
#: ``HTTP_ERROR`` and ``UNKNOWN`` are deliberately absent — an HTTP 400 from an
#: agent server is a coordinator bug and must surface.
ENVIRONMENTAL_NETWORK_STATES = frozenset(
    {"timeout", "dns_error", "offline", "rate_limited"}
)


# ── backoff / park tuning ───────────────────────────────────────────────────

#: First environmental backoff step. Matches ``concurrency.backoff_base`` so
#: the two knobs read the same, but see the ceiling below for why this alone is
#: not enough.
DEFAULT_BACKOFF_BASE_SECS = 60.0

#: Ceiling on the environmental backoff. The issue is explicit: three retries
#: at a 60s base covers a blip, not a provider incident. 20 minutes of
#: degradation is well within normal, so the ceiling belongs in the *tens of
#: minutes*. The probe that gates each attempt costs ~700ms and zero tokens,
#: so a 30-minute wait between probes is nearly free to hold.
DEFAULT_BACKOFF_CEILING_SECS = 1800.0

#: How long to park a usage-limit kill whose reset time we could not parse.
#: The 5-hour window's worst case is 5h, but a blind re-probe after an hour is
#: cheap and self-correcting (the relaunch is gated on a live probe anyway), so
#: this errs toward re-checking too early rather than sleeping through the
#: reset.
DEFAULT_USAGE_LIMIT_PARK_SECS = 3600.0

#: How many CONSECUTIVE environmental deaths in a row (a Claude API 429/5xx,
#: a dropped connection — this module's own `is_environmental` verdict, never
#: a genuine code defect) are tolerated before parking the row instead of
#: clearing it for yet another automatic retry.
#:
#: Shared by every stage that bounds this same kind of retry against this
#: same kind of failure: the WORK stage (`coord.drive._ENVIRONMENTAL_WORK_
#: RETRY_BUDGET`, #2360) and the Test stage (`coord.smoke.ENVIRONMENTAL_
#: SMOKE_RETRY_BUDGET`, `coord.reconcile.propagate_smoke_terminal_failure`,
#: #3315). Living here — the leaf module both `coord.drive` and `coord.smoke`
#: already depend on for `classify_failure` — means the two never drift into
#: independently-tuned knobs that happen to agree today and silently diverge
#: the next time either is retuned (#3315 review): one number, one place,
#: reused rather than duplicated.
ENVIRONMENTAL_RETRY_BUDGET = 5


# ── classification ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FailureClassification:
    """Why a terminal failure happened, in the only two flavours that change
    what the coordinator should do next.

    ``failure_class`` is the load-bearing field (:data:`ENVIRONMENTAL` or
    :data:`WORK`); ``kind`` narrows an environmental hit to the sub-kind that
    decides *how* to wait. ``reason`` is the human-facing text — it always
    names the class in words, so a blocked/paused row read at 3am points at
    the right thing.
    """

    failure_class: str
    kind: str
    reason: str
    signal: str | None = None
    api_status: int | None = None
    reset_at_raw: str | None = None
    #: #4536: the still-live holder's assignment id, set only when
    #: ``kind == KIND_WORKTREE_COLLISION``. ``None`` for every other kind.
    holder: str | None = None

    @property
    def is_environmental(self) -> bool:
        return self.failure_class == ENVIRONMENTAL

    @property
    def is_work(self) -> bool:
        return self.failure_class == WORK

    @property
    def is_usage_limit(self) -> bool:
        return self.kind == KIND_USAGE_LIMIT

    @property
    def is_worktree_collision(self) -> bool:
        return self.kind == KIND_WORKTREE_COLLISION

    def to_dict(self) -> dict:
        return {
            "failure_class": self.failure_class,
            "kind": self.kind,
            "reason": self.reason,
            "signal": self.signal,
            "api_status": self.api_status,
            "reset_at_raw": self.reset_at_raw,
            "holder": self.holder,
        }


def counts_against_work_budget(classification: FailureClassification) -> bool:
    """Should this failure increment the node's *work*-attempt counter?

    The one-liner the sequencer consumes (#1590 part 2, wired outside this
    repo): only a work failure spends the budget that leads to BLOCKED, so a
    node that has never had a work failure can never reach it.
    """
    return classification.is_work


# ── worktree collision ──────────────────────────────────────────────────────

# `coord.agent`'s `_git_worktree_add` raises (and `_free_branch_in_worktrees`
# separately logs) this shape whenever a dispatch collides with a worktree
# another assignment still holds — e.g. "cannot create a worktree for branch
# '<branch>': the conflicting worktree '<path>' belongs to assignment
# '<aid>', which is still live (RUNNING/PENDING or an active tmux session).
# Refusing to remove it (#3912) — re-dispatch once that assignment
# finishes." This is the ONE pattern for that question ("is this refusal a
# worktree collision, and who holds it?") — `coord.drive`'s retry/fix-budget
# accounting and `coord gates`'s rendered reason both read a row's failure
# text and must agree on the answer, so both import this rather than keep
# their own copy (#2096, #4538 review: two independently-tuned regexes had
# drifted apart and could disagree on the same row).
#
# The `(#3670|#3912)` tag is OPTIONAL: it is present on every real refusal
# text today, but matching without it keeps this a superset of the narrower
# pattern `coord.drive` used before this was unified, rather than a strict
# ANDing of the two that could silently stop matching a real refusal whose
# tag wording drifts later.
WORKTREE_COLLISION_RE = re.compile(
    r"assignment ['\"](?P<holder>[^'\"]+)['\"][^.]*?\bstill live\b"
    r"(?:.*?\((#3670|#3912)\))?",
    re.IGNORECASE | re.DOTALL,
)


def worktree_collision_holder(reason: str | None) -> str | None:
    """The still-live holder assignment id named in *reason*'s
    worktree-collision refusal text, or ``None`` when *reason* does not
    carry that signature — including an ordinary test/code failure, a
    machine fault, a silent-death classification, or any other failure
    text that names no holder at all."""
    if not reason:
        return None
    match = WORKTREE_COLLISION_RE.search(reason)
    return match.group("holder") if match else None


#: The seven mutually-exclusive columns `AgentServer._reap` stamps onto a
#: `/status` entry once a worker process actually started and exited — a
#: usage-limit kill, a terminal API-error classification, an auth-shaped
#: push failure, a per-leg spend ceiling, an output-token truncation, a
#: wall-clock runtime ceiling, or a host-sleep kill.
_REAP_STAMPED_REASON_KEYS = (
    "usage_limit_reason",
    "api_error_reason",
    "push_failure_reason",
    "spend_ceiling_reason",
    "truncation_reason",
    "runtime_ceiling_reason",
    "host_sleep_reason",
)


def reap_stamped_failure_reason(entry: dict) -> str | None:
    """The first populated `_reap`-stamped reason column on *entry*, if any.

    ``None`` when none of the seven fired — the shape of a failure that
    happened before any worker process ever spawned (a worktree setup
    failure, a `pull_repos` pull, a bare process-spawn `OSError`, or #4536's
    worktree-collision refusal).
    """
    for key in _REAP_STAMPED_REASON_KEYS:
        value = entry.get(key)
        if value:
            return value
    return None


def resolve_terminal_failure_reason(entry: dict) -> str | None:
    """The one `failure_reason` string a terminal `/status` entry carries,
    for any consumer deciding whether a leg's death was a provider outage,
    a worktree collision, or a genuine work failure.

    Tries :func:`reap_stamped_failure_reason` first, then falls back to
    ``AgentAssignment.error`` — the ONLY column set for a pre-spawn failure,
    since none of the seven reap-stamped reasons can ever be set on such an
    entry. #4536's worktree-collision refusal is exactly this shape:
    `AgentServer.assign`'s except-clause sets `error` to the same collision
    text it sets `worktree_collision_reason` to, so this fallback is what
    lets :func:`classify_failure` see it at all — without it, a consumer
    that only ever reads the seven reap-stamped columns sees a `None`
    *failure_reason* and misreads the refusal as a silent #1605 death
    (claude-coordinator#4537 incident 1).

    #4537 review: shared by `coord.reconcile.reconcile_completed_assignments`
    and `coord.notify.post_transition` so both surfaces answer "what failed,
    and why" identically instead of drifting — one question, one answer.
    """
    return reap_stamped_failure_reason(entry) or entry.get("error")


# Wire-format tokens for a Claude API server error. Anchored on the literal
# field/type names the CLI and the SDK emit, so a work-failure summary that
# happens to contain a three-digit number never matches.
#
# Deliberately NOT here: a generic `status: 5xx` / `"status":529` match. A
# worker fixing an HTTP handler legitimately reports "expected status: 200, got
# status: 503" as a *test* failure, and parking that node forever is worse than
# the bug this module fixes. The anthropic error body that would carry a bare
# status also carries `overloaded_error`/`api_error`, which `_API_TOKEN_RE`
# catches, so nothing real is lost.
_API_STATUS_RES = (
    re.compile(r"api_error_status[\"'\s]*[:=]\s*[\"']?(\d{3})", re.IGNORECASE),
    re.compile(r"\bAPI\s+Error:?\s*(\d{3})\b", re.IGNORECASE),
)

_API_TOKEN_RE = re.compile(
    r"\b(overloaded_error|rate_limit_error|api_error|internal_server_error)\b",
    re.IGNORECASE,
)

# Named transport failures. Every one of these is a token an OS, libc, undici
# or httpx emits verbatim — none is a phrase a coordinator would write about a
# failing test suite.
_NETWORK_RE = re.compile(
    r"\b("
    r"ECONNRESET|ECONNREFUSED|ECONNABORTED|ETIMEDOUT|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH"
    r"|Connection\s+reset\s+by\s+peer"
    r"|Temporary\s+failure\s+in\s+name\s+resolution"
    r"|Name\s+or\s+service\s+not\s+known"
    r"|[Nn]etwork\s+is\s+unreachable"
    r"|Connection\s+error"
    r"|fetch\s+failed"
    r"|socket\s+hang\s+up"
    r")\b"
)

# Coordinator-authored infra-outage signatures (#3670): the Test-stage
# worktree/runner disappearing out from under a live run is something the
# COORDINATOR notices and writes up (it is the one observing that no exit
# status ever arrived, or that the worktree it dispatched into is simply
# gone) — never a worker's test-output prose, so — like the API/network
# tokens above — safe to scan unconditionally in `failure_reason`/
# `terminal_reason`. Anchored on the specific infra shapes coord#3670 named
# (a deleted worktree, a runner killed mid-run, no exit status produced,
# the explicit "not a test result" self-diagnosis) rather than loose single
# words like "worktree" or "killed" alone, which a genuine failing test's
# own summary could legitimately contain (e.g. a test asserting a worktree
# cleanup path).
#
# #3670 review: the ONE phrasing a production writer actually emits today is
# the canned verdict `coord.smoke.SMOKE_SYSTEM_PROMPT`/`build_smoke_briefing`
# (search "never returned an exit status") instructs a Test-stage worker to
# print verbatim when it genuinely cannot obtain an exit status before
# running out of room: `` SMOKE: fail <the smoke command never returned an
# exit status within this session> ``. `coord.notify._record_smoke_verdict`'s
# `fail`-verdict branch ("headless smoke: {verdict.reason}") carries that
# text straight into `failure_reason`/`test_reason` verbatim — so
# `never\s+returned\s+an\s+exit\s+status` is the pattern that actually fires
# in the field; the other phrasings below are kept for a human operator
# typing a `coord test --fail`/`coord diagnose` reason in the same register,
# but none of them is (yet) machine-emitted.
#
# #3912: two more machine-emitted shapes, both cargo/rustc toolchain-
# invocation failures rather than a test result — a #3182 fan-out leg racing
# a sibling for the same shared build dir deletes a ``.d`` file mid-compile,
# or a concurrent worktree collision removes the toolchain binary's own
# directory out from under the invoking process:
#   * ``error: could not parse/generate dep info at: <path> ... No such
#     file or directory`` — cargo's own dependency-info file vanished
#     between it being listed and read.
#   * ``could not execute process `.../rustc ...`: No such file or
#     directory (os error 2)`` — the OS could not even start the rustc
#     binary. Anchored on the ``(os error 2)`` suffix together with the
#     "could not execute process" phrase so a genuine test asserting
#     subprocess-spawn behaviour (which could print either phrase alone)
#     is not misread as a toolchain outage.
#
# #3949: a Test-stage run that fails preparing its OWN environment — before
# a single test executes — is this same shape one rung earlier: no suite
# ever ran, so no verdict about the branch may be inferred from it either.
# ``scripts/coord-test-runner.sh``'s ``run_python`` prints ``FAIL(python):
# could not install .[dev] into <venv> ...`` when the branch's own venv
# bootstrap (`pip install -e .[dev]`) fails — previously left as a plain,
# branch-attributable FAIL specifically because that one step CAN fail on
# the branch's own packaging. The claude-coordinator#3917 incident (#3920)
# showed the cost of treating it that way regardless: a run that died in
# setup at 40s recorded `test_state="failed"` and blocked a second run's
# genuine, later PASS from ever landing (`coord.notify._record_smoke_
# verdict`'s own "a terminal verdict already on the row" precedence, #2217).
# Matching it here instead means it rides the SAME bounded
# clear-and-retry-then-park path every other infra-flavoured Test-stage
# death already uses (`coord.state._reclassify_infra_test_failure`'s
# `ENVIRONMENTAL_SMOKE_RETRY_BUDGET`): a genuinely broken branch packaging
# still surfaces, as `TEST_STATE_BLOCKED` once that budget is exhausted,
# never silently merged — it just never spends a real "failed" verdict (or
# the #3714 one-shot retry / a `coord fix` round) on code no suite ever
# actually ran against. Anchored on the runner's own literal prefix
# (``could not install .[dev] into``) rather than the bare word "install",
# which a genuine test asserting packaging/install behaviour could contain
# on its own.
_INFRA_RE = re.compile(
    r"("
    r"worktree\s+\S+\s+was\s+deleted\s+out\s+from\s+under"
    r"|deleted\s+out\s+from\s+under\s+the\s+running\s+\S+\s*(?:suite|run)?"
    r"|no\s+exit\s+status\s+(?:was\s+)?produced"
    r"|never\s+returned\s+an\s+exit\s+status"
    r"|runner\s+(?:was\s+)?killed\s+before\s+it\s+could\s+report"
    r"|infra\s+issue,?\s+not\s+a\s+test\s+result"
    r"|could\s+not\s+(?:parse|generate)(?:/\w+)?\s+dep\s+info\b"
    r"|could\s+not\s+execute\s+process\b[^\n]*\(os\s+error\s+2\)"
    r"|could\s+not\s+install\s+\S*\[dev\]\S*\s+into\b"
    r")",
    re.IGNORECASE,
)

# #4018: the literal strings `AgentServer.assign`/`_pull_then_spawn` write
# to `AgentAssignment.error` (and from there into `failure_reason`, via
# `coord.reconcile`'s fallback) when the agent fails BEFORE a worker ever
# spawns. Agent-authored, never worker prose — the worker in question never
# ran — so, like the infra tokens above, safe to scan unconditionally.
# Anchored on the exact prefixes `assign()`/`_pull_then_spawn()` emit
# (`"worktree setup failed:"`, `"pull failed for <dep>:"`, `"no repo_path
# configured for dependency"`) rather than loose words like "worktree" or
# "pull" alone, which a genuine test asserting worktree/pull behaviour could
# legitimately contain in its own failure text.
_SETUP_RE = re.compile(
    r"("
    r"worktree\s+setup\s+failed\s*:"
    r"|pull\s+failed\s+for\s+\S+\s*:"
    r"|no\s+repo_path\s+configured\s+for\s+dependency\b"
    r")",
    re.IGNORECASE,
)

# #4536: the literal prefix `AgentServer.assign`'s except-clause writes to
# `AgentAssignment.worktree_collision_reason`/`.error` when `_setup_worktree`
# failed specifically because a SIBLING assignment still holds the branch's
# worktree (the #3670/#3912 collision refusal) — "worktree collision:
# blocked by still-live assignment '<holder>', ...". Agent-authored, never
# worker prose, so — like `_SETUP_RE` above — safe to scan unconditionally.
# Checked BEFORE `_SETUP_RE` in `classify_failure` (below) so this more
# specific, temporary refusal is never folded into the generic permanent
# "setup failed" bucket, even though both can appear in the same string
# (this prefix is itself a wrapper around the same underlying `_GitError`
# text `_SETUP_RE`'s own `"worktree setup failed:"` prefix used to wrap
# unconditionally, pre-#4536).
_WORKTREE_COLLISION_RE = re.compile(
    r"worktree\s+collision\s*:\s*blocked\s+by\s+still-live\s+assignment\s+"
    r"['\"](?P<holder>[^'\"]+)['\"]",
    re.IGNORECASE,
)

# #4402: the OS's own disk-exhaustion errno text — `ENOSPC` is the symbolic
# name libc/Python raise it under, "No space left on device" is `strerror(28)`
# verbatim (what `OSError.__str__` renders, and what a shell command's own
# stderr prints). Anchored on these exact, OS-authored strings rather than a
# loose word like "disk" or "space" alone, which a genuine test asserting
# disk-space handling could print on its own without the host actually being
# full.
_DISK_RE = re.compile(
    r"(no\s+space\s+left\s+on\s+device|\bENOSPC\b)",
    re.IGNORECASE,
)

# How much worker-authored terminal prose to consider. An error `result` is a
# one-liner plus a JSON blob; anything past this is a transcript that should
# not have been passed here in the first place.
_RESULT_TEXT_LIMIT = 4000


def _environmental_infra(text: str) -> str | None:
    """The matched infra-outage signature, if *text* carries one."""
    m = _INFRA_RE.search(text)
    return m.group(1) if m else None


def _environmental_setup(text: str) -> str | None:
    """The matched pre-spawn setup-failure signature, if *text* carries one."""
    m = _SETUP_RE.search(text)
    return m.group(1) if m else None


def _worktree_collision_holder(text: str) -> str | None:
    """The still-live holder assignment id, if *text* carries the #4536
    worktree-collision refusal signature — else ``None``."""
    m = _WORKTREE_COLLISION_RE.search(text)
    return m.group("holder") if m else None


def _environmental_disk(text: str) -> str | None:
    """The matched disk-exhaustion signature, if *text* carries one (#4402)."""
    m = _DISK_RE.search(text)
    return m.group(1) if m else None


def _scan_api_status(text: str) -> int | None:
    """First allow-listed API status found in *text*, else ``None``.

    A status that parses but is *not* in :data:`ENVIRONMENTAL_API_STATUSES`
    (e.g. 400, 403) is not a match — it must surface as a work/config failure,
    not retry into eternity.
    """
    for pattern in _API_STATUS_RES:
        for m in pattern.finditer(text):
            try:
                status = int(m.group(1))
            except (TypeError, ValueError):  # pragma: no cover - regex is \d{3}
                continue
            if status in ENVIRONMENTAL_API_STATUSES:
                return status
    return None


def _environmental_api(text: str) -> tuple[int | None, str] | None:
    """``(status, signal)`` if *text* carries an API-server-error signal."""
    status = _scan_api_status(text)
    if status is not None:
        return status, f"api_error_status={status}"
    m = _API_TOKEN_RE.search(text)
    if m:
        return None, m.group(1).lower()
    return None


def _environmental_network(text: str) -> str | None:
    """The matched transport-error token, if *text* carries one."""
    m = _NETWORK_RE.search(text)
    return m.group(1) if m else None


def _work(detail: str | None = None) -> FailureClassification:
    suffix = f": {detail.strip()}" if detail and detail.strip() else (
        ": no environmental signal in the terminal state"
    )
    return FailureClassification(
        failure_class=WORK,
        kind=KIND_WORK,
        reason=f"work failure{suffix}",
        signal=None,
    )


def _usage_limit(reset_at_raw: str | None, signal: str) -> FailureClassification:
    where = f", resets {reset_at_raw}" if reset_at_raw else ""
    return FailureClassification(
        failure_class=ENVIRONMENTAL,
        kind=KIND_USAGE_LIMIT,
        reason=(
            "environmental (usage limit): the account's session budget was "
            f"exhausted mid-run{where} — the provider's budget, not the work"
        ),
        signal=signal,
        reset_at_raw=reset_at_raw,
    )


def silent_test_death() -> FailureClassification:
    """#3705: classification for a Test-stage worker that died reporting
    literally nothing — no usage-limit/API/network/infra signal and no
    ``failure_reason`` text at all for :func:`classify_failure` to have
    scanned in the first place (a dead agent, a killed process group, a
    terminal API error with the summary itself lost — the #1605 class).

    Deliberately **not** a branch inside :func:`classify_failure`: that
    function's "everything else is WORK, including no evidence" rule is
    correct for a failure that has *some* terminal text which simply didn't
    match an environmental pattern (that IS a real, if unrecognized, work
    failure with diagnostic content worth handing a fix worker). This is
    the narrower case of *zero* content — nothing to classify, let alone
    hand to a fix worker — which only
    :func:`coord.reconcile.propagate_smoke_terminal_failure` can tell apart
    from the ordinary case (it alone sees whether ``failure_reason`` itself
    was ever populated). Classified ``ENVIRONMENTAL`` so it gets the same
    bounded clear-and-retry-then-park treatment as a usage limit or network
    drop — a silent death is no more evidence of a code defect than either
    of those, and parking (never a blind ``coord fix``) is the correct
    escalation once the shared retry budget is exhausted.
    """
    return FailureClassification(
        failure_class=ENVIRONMENTAL,
        kind=KIND_SILENT,
        reason=(
            "environmental (silent #1605 death): the Test-stage worker "
            "died without recording any reason — no usage-limit, API, "
            "network, or infra signal, and no terminal output at all"
        ),
        signal=None,
    )


def _reset_at_from_reason(reason: str | None) -> str | None:
    """Pull the raw reset string back out of a stamped ``failure_reason``."""
    if not is_usage_limit_reason(reason):
        return None
    assert reason is not None  # is_usage_limit_reason implies truthy
    raw = reason[len(USAGE_LIMIT_REASON_PREFIX):].strip()
    return raw or None


def classify_failure(
    *,
    failure_reason: str | None = None,
    terminal_reason: str | None = None,
    usage_limit_reason: str | None = None,
    api_error_status: int | None = None,
    network_error_state: str | None = None,
    is_error: bool | None = None,
    result_text: str | None = None,
) -> FailureClassification:
    """Classify a terminal failure as :data:`ENVIRONMENTAL` or :data:`WORK`.

    Every parameter is an independent *evidence channel*; pass whichever ones
    the call site has. Precedence runs most-specific-first, because the
    remediation differs: a usage limit must wait for a reset time, an API 5xx
    must wait for a liveness probe.

    1. ``usage_limit_reason`` / ``failure_reason`` carrying the
       :data:`coord.worker_events.USAGE_LIMIT_REASON_PREFIX` — exact prefix
       match, no heuristics.
    2. ``api_error_status`` in :data:`ENVIRONMENTAL_API_STATUSES`.
    3. ``network_error_state`` in :data:`ENVIRONMENTAL_NETWORK_STATES` (the
       states :func:`coord.network.classify_error` returns).
    4. An anchored wire-token match in ``failure_reason`` / ``terminal_reason``
       (always scanned — coordinator-authored summaries) or in ``result_text``
       (scanned **only** when ``is_error`` is truthy — see the module
       docstring).
    5. An anchored worktree-collision refusal signature (#4536: a SIBLING
       assignment still holds the branch's worktree, per the #3670/#3912
       refusal — known-temporary, unlike a genuine setup failure, since it
       clears on its own once the holder finishes) in ``failure_reason`` /
       ``terminal_reason`` — same "coordinator-authored, always scanned"
       treatment as the wire tokens above, via
       :func:`_worktree_collision_holder`. Checked BEFORE 6 so this more
       specific refusal is never folded into the generic setup bucket.
    6. An anchored infra-outage signature (#3670: a Test-stage worktree
       deleted mid-run, a runner killed before it could report, no exit
       status produced; #3949: the Test-stage command's own setup phase —
       e.g. ``pip install -e .[dev]`` — failing before a single test ran)
       in ``failure_reason`` / ``terminal_reason`` — same
       "coordinator-authored, always scanned" treatment as the wire tokens
       above, via :func:`_environmental_infra`.
    7. An anchored pre-spawn setup-failure signature (#4018: ``AgentServer
       .assign``'s worktree setup, or ``_pull_then_spawn``'s dependency
       pull, failing before any worker started) in ``failure_reason`` /
       ``terminal_reason`` — same treatment as 6, via
       :func:`_environmental_setup`.
    8. An anchored disk-exhaustion signature (#4402: the OS's own
       ``ENOSPC``/"No space left on device" errno text — a worker's
       worktree/venv/build step dying because the HOST ran out of disk, not
       because the work is broken) in ``failure_reason`` / ``terminal_reason``
       — same treatment as 6 and 7, via :func:`_environmental_disk`.

    Anything that matches none of those is :data:`WORK`, including the case
    where no evidence was supplied at all. ``is_error=True`` on its own is not
    an environmental signal — it is exactly as consistent with a failing test
    suite.
    """
    # 1. usage limit — exact, and takes precedence over everything: the reset
    #    time is the only remediation that matters, and re-dispatching onto a
    #    different machine burns the same account-wide budget.
    for candidate in (usage_limit_reason, failure_reason, terminal_reason):
        if is_usage_limit_reason(candidate):
            return _usage_limit(_reset_at_from_reason(candidate), "usage_limit_reason")

    # 2. an explicitly-reported API status.
    if api_error_status is not None:
        try:
            status = int(api_error_status)
        except (TypeError, ValueError):
            status = None
        if status is not None and status in ENVIRONMENTAL_API_STATUSES:
            return FailureClassification(
                failure_class=ENVIRONMENTAL,
                kind=KIND_API_ERROR,
                reason=(
                    f"environmental (Claude API {status}): the provider "
                    "returned a server error — not a defect in the work"
                ),
                signal=f"api_error_status={status}",
                api_status=status,
            )

    # 3. an explicitly-classified transport failure.
    if network_error_state and str(network_error_state).lower() in ENVIRONMENTAL_NETWORK_STATES:
        state = str(network_error_state).lower()
        return FailureClassification(
            failure_class=ENVIRONMENTAL,
            kind=KIND_NETWORK,
            reason=(
                f"environmental (network {state}): the transport failed — "
                "not a defect in the work"
            ),
            signal=f"network_error_state={state}",
        )

    # 4. anchored token scan. Coordinator-authored summaries always; the
    #    worker's own terminal prose only when the result really was an error.
    haystacks: list[str] = [t for t in (failure_reason, terminal_reason) if t]
    if is_error and result_text:
        haystacks.append(result_text[:_RESULT_TEXT_LIMIT])

    for text in haystacks:
        # Usage-limit kill message embedded in prose (the CLI's own wording,
        # not our stamped prefix) — same remediation as branch 1.
        kill = detect_usage_limit_kill(text)
        if kill is not None:
            return _usage_limit(kill.reset_at_raw, "usage limit kill message")

        api = _environmental_api(text)
        if api is not None:
            status, signal = api
            label = f"Claude API {status}" if status is not None else f"Claude API {signal}"
            return FailureClassification(
                failure_class=ENVIRONMENTAL,
                kind=KIND_API_ERROR,
                reason=(
                    f"environmental ({label}): the provider returned a server "
                    "error — not a defect in the work"
                ),
                signal=signal,
                api_status=status,
            )

        token = _environmental_network(text)
        if token is not None:
            return FailureClassification(
                failure_class=ENVIRONMENTAL,
                kind=KIND_NETWORK,
                reason=(
                    f"environmental (network {token}): the transport failed — "
                    "not a defect in the work"
                ),
                signal=token,
            )

        collision_holder = _worktree_collision_holder(text)
        if collision_holder is not None:
            return FailureClassification(
                failure_class=ENVIRONMENTAL,
                kind=KIND_WORKTREE_COLLISION,
                reason=(
                    "environmental (worktree collision): blocked by "
                    f"still-live assignment {collision_holder!r}, which "
                    "holds this branch's worktree — not a defect in the "
                    "work; wait for it to finish, then retry (#3670/#3912)"
                ),
                signal=f"worktree_collision_holder={collision_holder}",
                holder=collision_holder,
            )

        infra = _environmental_infra(text)
        if infra is not None:
            return FailureClassification(
                failure_class=ENVIRONMENTAL,
                kind=KIND_INFRA,
                reason=(
                    "environmental (infra): the test-runner/worktree "
                    "infrastructure failed before producing a verdict — "
                    "not a defect in the work (#3670)"
                ),
                signal=infra,
            )

        setup = _environmental_setup(text)
        if setup is not None:
            return FailureClassification(
                failure_class=ENVIRONMENTAL,
                kind=KIND_SETUP,
                reason=(
                    "environmental (setup): the agent failed preparing the "
                    "workspace (worktree checkout / dependency pull) before "
                    "a worker ever started — not a defect in the work "
                    "(#4018)"
                ),
                signal=setup,
            )

        disk = _environmental_disk(text)
        if disk is not None:
            return FailureClassification(
                failure_class=ENVIRONMENTAL,
                kind=KIND_DISK,
                reason=(
                    "environmental (disk): the host ran out of disk space — "
                    "not a defect in the work (#4402)"
                ),
                signal=disk,
            )

    detail = next((t for t in (failure_reason, terminal_reason) if t), None)
    return _work(detail)


def classify_result_event(raw: dict | None) -> FailureClassification:
    """Classify a stream-json terminal ``result`` event's raw payload.

    Reads ``is_error``, ``subtype``, and the prose ``result`` / ``error``
    fields. A ``result`` event with ``is_error`` falsy classifies :data:`WORK`
    — a *successful* run is not this function's problem, and callers should not
    be asking; returning WORK keeps the "default to work" invariant intact.
    """
    if not isinstance(raw, dict):
        return _work("no result event in the transcript")
    is_error = bool(raw.get("is_error"))
    subtype = raw.get("subtype")
    text_parts = [
        raw.get("result"),
        raw.get("error"),
        subtype if isinstance(subtype, str) else None,
    ]
    result_text = "\n".join(p for p in text_parts if isinstance(p, str))
    status = raw.get("api_error_status")
    return classify_failure(
        api_error_status=status if isinstance(status, int) else None,
        is_error=is_error,
        result_text=result_text or None,
        terminal_reason=None,
    )


def classify_log(
    log_path: str | Path,
    *,
    failure_reason: str | None = None,
    tail_bytes: int = 65536,
    provider_name: str | None = None,
    provider: "Provider | None" = None,
    cfg: "Config | None" = None,
) -> FailureClassification:
    """Classify a worker's terminal state from its log.

    Checks the usage-limit kill message (via
    :func:`coord.worker_events.detect_usage_limit_kill_in_log`, which is
    bounded to the transcript's literal last line — this is the literal
    ``claude`` CLI subscription-limit message, so it stays a direct
    ``coord.worker_events`` call regardless of provider; see the #1710
    inventory) and the terminal state of the log, parsed via the
    assignment's resolved :class:`~coord.providers.base.Provider`
    (``provider.parse_log()`` — #1710) rather than assuming every log is
    claude's stream-json shape. A missing/unreadable log with no
    ``failure_reason`` classifies :data:`WORK` — an unreadable log is not
    evidence of an outage.

    *provider_name* (typically ``Assignment.provider_name`` /
    ``IssueState.work_provider``) resolves via
    :func:`coord.providers.get_provider`; ``None`` defaults to
    :class:`~coord.providers.claude.ClaudeProvider`, matching pre-#1710
    behaviour for every existing caller that doesn't pass it. *provider* is
    an escape hatch for tests to pass an already-constructed provider
    directly, bypassing name resolution.

    *cfg* (#2305): the coordinator's :class:`~coord.config.Config`, passed
    straight through to :func:`coord.providers.get_provider` so a
    tier-named ``providers.definitions`` entry (e.g. ``oc-mid``) resolves to
    its real backend instead of silently degrading to
    :class:`~coord.providers.claude.ClaudeProvider` — *provider_name* alone
    only ever matches the built-in type names. ``None`` (the default)
    preserves pre-#2305 behaviour.

    #1710 NOTE — a documented, narrow behaviour difference from the
    pre-#1710 implementation: that version additionally scanned the raw
    ``result`` event's ``error`` and bare ``subtype`` fields (via
    :func:`classify_result_event`) for an environmental token/phrase when
    ``result`` itself carried none.
    :class:`~coord.providers.base.WorkerSummary` (the ``parse_log()`` seam's
    return shape) only carries ``result_text`` (``raw.get("result")``), not
    ``error``/``subtype`` — so a claude result event whose *only*
    environmental signal lives in ``error`` or a bare ``subtype`` phrase
    (no matching ``api_error_status``, no ``result`` text) would classify
    differently here than before. No test in ``tests/test_failure_class.py``
    exercises that narrow combination, and ``classify_log`` itself has no
    production caller today — but this is exactly the "say so and stop for a
    decision" case #1710 asks for if a fix proves ``WorkerSummary``'s shape
    claude-specific. Flagged rather than silently accepted.
    """
    if is_usage_limit_reason(failure_reason):
        return _usage_limit(_reset_at_from_reason(failure_reason), "usage_limit_reason")

    kill = detect_usage_limit_kill_in_log(log_path)
    if kill is not None:
        return _usage_limit(kill.reset_at_raw, "usage limit kill message")

    if provider is None:
        from coord.providers import get_provider  # noqa: PLC0415
        provider = get_provider(provider_name, cfg=cfg)
    summary = provider.parse_log(log_path, tail_bytes=tail_bytes)

    classification = classify_failure(
        api_error_status=summary.api_error_status,
        is_error=summary.is_error,
        result_text=summary.result_text,
        terminal_reason=None,
    )
    if classification.is_environmental:
        return classification

    return classify_failure(failure_reason=failure_reason)


# ── resume from the captured reset time (#1590 part 3) ──────────────────────


@dataclass(frozen=True)
class ResumePlan:
    """When an environmentally-parked node may be relaunched.

    ``resume_at`` is always set (timezone-aware): if the reset string could not
    be parsed we fall back to ``failed_at + DEFAULT_USAGE_LIMIT_PARK_SECS``
    rather than leaving the node parked forever — a park with no exit is the
    bug this is fixing, one level down.
    """

    resume_at: datetime
    parsed_from: str | None
    reason: str

    @property
    def from_reset_time(self) -> bool:
        """True when ``resume_at`` came from the worker's own reset string."""
        return self.parsed_from is not None

    def seconds_remaining(self, *, now: datetime | None = None) -> float:
        now = now or datetime.now(timezone.utc)
        return max(0.0, (self.resume_at - now).total_seconds())

    def due(self, *, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        return now >= self.resume_at


_TZ_RE = re.compile(r"\(([A-Za-z][A-Za-z_+\-]*(?:/[A-Za-z_+\-0-9]+)+|UTC|GMT)\)")
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DATE_RE = re.compile(r"\b([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})\b")
_TIME_12_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", re.IGNORECASE)
_TIME_24_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")


def _resolve_zone(raw: str) -> tuple[object, str]:
    """``(tzinfo, remainder)`` — pull a ``(America/Chicago)`` suffix off *raw*.

    Falls back to the host's local timezone when absent or unknown: the CLI
    prints the reset in *some* wall-clock, and guessing UTC would silently
    shift the resume by hours.
    """
    local = datetime.now().astimezone().tzinfo or timezone.utc
    m = _TZ_RE.search(raw)
    if not m:
        return local, raw
    name = m.group(1)
    remainder = (raw[: m.start()] + " " + raw[m.end():]).strip()
    if name.upper() in ("UTC", "GMT"):
        return timezone.utc, remainder
    try:
        return ZoneInfo(name), remainder
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return local, remainder


def parse_reset_at(raw: str | None, *, now: datetime | None = None) -> datetime | None:
    """Parse a ``reset_at_raw`` string into an absolute, aware ``datetime``.

    Handles the shapes the CLI actually prints — ``"8:30pm (America/Chicago)"``,
    ``"Jul 27, 1:30am (America/Chicago)"``, ``"12pm"``, ``"20:30 (UTC)"``.

    With no date component the reset is taken as the next occurrence of that
    wall-clock time in its own timezone (so a "resets 8:30pm" seen at 9pm
    means tomorrow, not twelve hours ago). With a month/day but no year, a
    date that would land in the past rolls to next year.

    Never raises: an unrecognisable string returns ``None``.
    """
    if not raw or not isinstance(raw, str):
        return None
    now = now or datetime.now(timezone.utc)
    tz, rest = _resolve_zone(raw)
    local_now = now.astimezone(tz)

    hour: int | None = None
    minute = 0
    m12 = _TIME_12_RE.search(rest)
    if m12:
        hour = int(m12.group(1))
        minute = int(m12.group(2) or 0)
        if hour == 12:
            hour = 0
        if m12.group(3).lower() == "p":
            hour += 12
        # Consume the time so the date scan can't re-read "1:30" as "Jan 30".
        rest_wo_time = rest[: m12.start()] + " " + rest[m12.end():]
    else:
        m24 = _TIME_24_RE.search(rest)
        if not m24:
            return None
        hour = int(m24.group(1))
        minute = int(m24.group(2))
        rest_wo_time = rest[: m24.start()] + " " + rest[m24.end():]

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None

    month: int | None = None
    day: int | None = None
    mdate = _DATE_RE.search(rest_wo_time)
    if mdate:
        month = _MONTHS.get(mdate.group(1).lower())
        if month is not None:
            day = int(mdate.group(2))
            if not (1 <= day <= 31):
                month = None

    try:
        if month is not None and day is not None:
            candidate = local_now.replace(
                month=month, day=day, hour=hour, minute=minute,
                second=0, microsecond=0,
            )
            if candidate < local_now - timedelta(days=1):
                candidate = candidate.replace(year=candidate.year + 1)
        else:
            candidate = local_now.replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
            if candidate <= local_now:
                candidate += timedelta(days=1)
    except ValueError:
        # e.g. Feb 30 — a garbled string, not something to guess at.
        return None
    return candidate


def plan_usage_limit_resume(
    *,
    failure_reason: str | None = None,
    reset_at_raw: str | None = None,
    failed_at: datetime | None = None,
    now: datetime | None = None,
    fallback_secs: float = DEFAULT_USAGE_LIMIT_PARK_SECS,
) -> ResumePlan:
    """Turn a usage-limit kill into an absolute resume instant.

    ``reset_at_raw`` wins if given; otherwise it is recovered from a
    ``failure_reason`` stamped by
    :func:`coord.worker_events.format_usage_limit_reason`. When neither parses,
    the node parks for *fallback_secs* from ``failed_at`` (default: now).

    ``failed_at`` is load-bearing for a bare wall-clock reset like
    ``"8:30pm"``: the reset is the next 8:30pm **after the kill**, not after
    *now*. Anchoring on *now* would push an already-elapsed reset a full day
    into the future every time the plan is recomputed, so callers that know
    when the row failed must pass it. Without it we anchor on *now*, which errs
    toward parking too long rather than relaunching into a live limit.
    """
    now = now or datetime.now(timezone.utc)
    raw = reset_at_raw or _reset_at_from_reason(failure_reason)
    parsed = parse_reset_at(raw, now=failed_at or now)
    if parsed is not None:
        return ResumePlan(
            resume_at=parsed,
            parsed_from=raw,
            reason=f"usage limit — resuming at the captured reset time ({raw})",
        )
    base = failed_at or now
    detail = f" (unparseable reset time {raw!r})" if raw else " (no reset time captured)"
    return ResumePlan(
        resume_at=base + timedelta(seconds=fallback_secs),
        parsed_from=None,
        reason=(
            f"usage limit — no usable reset time{detail}; re-checking in "
            f"{int(fallback_secs // 60)}m"
        ),
    )


# ── liveness probe + relaunch gate (#1590 part 4) ───────────────────────────


def environmental_backoff_secs(
    attempt: int,
    *,
    base: float = DEFAULT_BACKOFF_BASE_SECS,
    ceiling: float = DEFAULT_BACKOFF_CEILING_SECS,
) -> float:
    """Exponential backoff for environmental retries, capped at *ceiling*.

    *attempt* is 1-based (the first retry is attempt 1 and waits *base*).
    Unlike ``concurrency.backoff_base``'s three-strikes-at-60s ladder, this is
    designed to be held indefinitely: the cap is in the tens of minutes and
    each wake-up costs one ~700ms, zero-token probe.
    """
    if attempt < 1:
        return 0.0
    # Cap the exponent before the shift so a large attempt count can't build a
    # multi-thousand-bit int on the way to being clamped.
    exponent = min(attempt - 1, 32)
    return min(ceiling, base * float(2 ** exponent))


@dataclass(frozen=True)
class LivenessResult:
    """Outcome of the pre-relaunch liveness probe.

    ``probed`` distinguishes "we asked and the service answered" from "we
    could not ask" (no ``claude`` binary, API-key/Bedrock auth where ``/usage``
    means nothing, unrecognised output). A probe we cannot trust must never
    hold a relaunch, so an unprobeable environment reports
    ``alive=True, probed=False`` — fail-open, exactly like
    :func:`coord.usage_limits.evaluate_usage_gate`.
    """

    alive: bool
    detail: str
    probed: bool = True

    def to_dict(self) -> dict:
        return {"alive": self.alive, "detail": self.detail, "probed": self.probed}


def _looks_like_outage(text: str | None) -> str | None:
    """The environmental signal in a probe's error/raw text, if any."""
    if not text:
        return None
    api = _environmental_api(text)
    if api is not None:
        status, signal = api
        return f"api {status}" if status is not None else signal
    return _environmental_network(text)


def probe_environment_liveness(
    *,
    timeout: float = 15.0,
    probe: Callable[[], object] | None = None,
) -> LivenessResult:
    """Is the Claude service answering right now?

    Reuses the ``claude -p /usage`` probe the sequencer already runs
    (:func:`coord.usage_limits.probe_plan_limits`): ~700ms, ``$0``, zero turns.
    A parseable set of plan bars is proof of life. Anything else is triaged:

    * the failure text carries an outage signal (5xx, overloaded, a named
      transport error, or a hard timeout) → ``alive=False``;
    * the failure is "this environment can't answer that question" (missing
      binary, non-OAuth auth, unrecognised prose) → ``alive=True,
      probed=False``, so the relaunch is not held hostage to a probe that will
      never work here.

    *probe* is an injection seam for tests; it must return a
    :class:`coord.usage_limits.PlanLimits`-shaped object.
    """
    if probe is None:
        from coord.usage_limits import probe_plan_limits  # noqa: PLC0415

        def probe() -> object:
            return probe_plan_limits(timeout=timeout)

    try:
        limits = probe()
    except Exception as exc:  # noqa: BLE001 — a probe must never raise upward
        return LivenessResult(
            alive=True, detail=f"probe raised {type(exc).__name__}: {exc}", probed=False
        )

    if getattr(limits, "ok", False):
        return LivenessResult(alive=True, detail="claude -p /usage answered with plan bars")

    error = getattr(limits, "error", None) or ""
    raw = getattr(limits, "raw", None) or ""
    signal = _looks_like_outage(error) or _looks_like_outage(raw)
    if signal:
        return LivenessResult(alive=False, detail=f"claude -p /usage reports {signal}")
    if "TimeoutExpired" in error:
        return LivenessResult(alive=False, detail=f"claude -p /usage timed out: {error}")
    return LivenessResult(
        alive=True,
        detail=f"probe inconclusive, not holding the relaunch: {error or 'no detail'}",
        probed=False,
    )


@dataclass(frozen=True)
class RelaunchGate:
    """Whether to relaunch now, and if not, how long to wait and why."""

    allow: bool
    wait_secs: float
    reason: str
    classification: FailureClassification | None = None
    liveness: LivenessResult | None = None

    def to_dict(self) -> dict:
        return {
            "allow": self.allow,
            "wait_secs": self.wait_secs,
            "reason": self.reason,
            "classification": (
                self.classification.to_dict() if self.classification else None
            ),
            "liveness": self.liveness.to_dict() if self.liveness else None,
        }


def gate_relaunch(
    classification: FailureClassification,
    *,
    attempt: int = 1,
    failed_at: datetime | None = None,
    now: datetime | None = None,
    probe: Callable[[], object] | None = None,
    backoff_base: float = DEFAULT_BACKOFF_BASE_SECS,
    backoff_ceiling: float = DEFAULT_BACKOFF_CEILING_SECS,
) -> RelaunchGate:
    """Decide whether an environmentally-failed node may be relaunched now.

    * A :data:`WORK` failure is never gated here — it goes down the normal
      bounded-retry / BLOCKED path, and this function says so without spending
      a probe.
    * A usage-limit kill waits for :func:`plan_usage_limit_resume`'s instant
      first, then still has to pass the liveness probe. Pass ``failed_at`` —
      it anchors the bare wall-clock reset string (see that function).
    * An API/network failure waits out
      :func:`environmental_backoff_secs` from ``failed_at``, then has to pass
      the probe.

    Runs at most one probe, and only when the clock already allows a relaunch —
    a node parked until 8:30pm should not be probing every tick.
    """
    now = now or datetime.now(timezone.utc)

    if not classification.is_environmental:
        return RelaunchGate(
            allow=True,
            wait_secs=0.0,
            reason=(
                "work failure — not gated on the environment; "
                f"{classification.reason}"
            ),
            classification=classification,
        )

    if classification.is_usage_limit:
        plan = plan_usage_limit_resume(
            reset_at_raw=classification.reset_at_raw,
            failed_at=failed_at,
            now=now,
        )
        if not plan.due(now=now):
            remaining = plan.seconds_remaining(now=now)
            return RelaunchGate(
                allow=False,
                wait_secs=remaining,
                reason=(
                    f"{classification.reason}; parked for another "
                    f"{int(remaining // 60)}m — {plan.reason}"
                ),
                classification=classification,
            )
    else:
        wait = environmental_backoff_secs(
            attempt, base=backoff_base, ceiling=backoff_ceiling
        )
        elapsed = (now - failed_at).total_seconds() if failed_at else wait
        if elapsed < wait:
            remaining = wait - elapsed
            return RelaunchGate(
                allow=False,
                wait_secs=remaining,
                reason=(
                    f"{classification.reason}; backing off "
                    f"{int(wait)}s from attempt {attempt} "
                    f"({int(remaining)}s remaining)"
                ),
                classification=classification,
            )

    liveness = probe_environment_liveness(probe=probe)
    if liveness.alive:
        return RelaunchGate(
            allow=True,
            wait_secs=0.0,
            reason=(
                f"{classification.reason}; liveness probe passed "
                f"({liveness.detail}) — safe to relaunch"
            ),
            classification=classification,
            liveness=liveness,
        )

    wait = environmental_backoff_secs(
        attempt, base=backoff_base, ceiling=backoff_ceiling
    )
    return RelaunchGate(
        allow=False,
        wait_secs=wait,
        reason=(
            f"{classification.reason}; the service is still down "
            f"({liveness.detail}) — waiting {int(wait)}s before probing again"
        ),
        classification=classification,
        liveness=liveness,
    )
