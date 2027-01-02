"""Parse stream-json worker logs into typed events and summaries.

The worker (claude -p) is invoked with `--output-format stream-json --verbose`,
which emits one JSON object per line to stdout. The agent writes that stream
verbatim to ``~/.coord/logs/<assignment_id>.log``.

This module knows how to:

* Detect whether a log is stream-json (vs. plain text from older workers).
* Parse a single line into a :class:`WorkerEvent`.
* Walk the log and build a rolling :class:`WorkerSummary` (turns, cost,
  tools used, files edited, bash commands, rate-limit state, etc.).
* Spot anomaly patterns (repeated bash, rate-limit hits, permission denials).
* Render events as a concise one-line-per-event human-readable form.

The implementation is intentionally permissive — the stream-json shape has
changed over time and varies between claude versions. We accept a handful of
plausible field paths for each thing we care about, and ignore anything we
don't recognise.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from coord.upstream_gaps import UPSTREAM_GAP_MARKER


# ── Data classes ────────────────────────────────────────────────────────────


@dataclass
class WorkerEvent:
    """One JSON object from the stream-json log."""

    type: str
    subtype: str | None = None
    raw: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"type": self.type, "subtype": self.subtype, "raw": self.raw}


# #2212/#2236: recognise a `graphify` CLI call inside a Bash command string.
# Separators recognized before the command token: `;`, `&`, `|` (covers `&&`
# and `||` too, since `\s*` after the class soaks up the second char) and a
# bare newline — Claude Code's Bash tool very commonly emits multi-line
# command strings (e.g. `cd repo\ngraphify query "foo"`) that aren't joined
# with `;`/`&&`, so newline must count as a separator or those legs
# undercount to 0 (#2212 review).  Anchoring on a separator is what keeps a
# path mention (`cat graphify-out/graph.json`) from counting as a query.
# Canonical home is here rather than in coord/agent.py (#2236) because the
# summary parser now needs it too — agent.py imports this symbol.
GRAPHIFY_INVOCATION_RE = re.compile(r"(?:^|[\n;&|]\s*)graphify(?:\s|$)")

# Longest command text kept per query.  The point is to tell one query apart
# from another when reading logs, not to replay it — a multi-KB heredoc in the
# same Bash call would otherwise bloat every reap line.
_GRAPHIFY_CMD_MAX = 200

# graphify query prints a `… | 81 nodes found` traversal header; when the
# header is absent (other subcommands, older builds) we fall back to counting
# result rows, which are line-prefixed with the record kind.
_GRAPHIFY_COUNT_RE = re.compile(r"(\d+)\s+(?:nodes?|results?|matches?)\s+found", re.I)
_GRAPHIFY_ROW_RE = re.compile(r"^(?:NODE|EDGE|PATH|COMMUNITY)\b", re.M)

# graphify's real zero-match phrasing: `graphify query` prints the literal
# "No matching nodes found." (graphify/serve.py:435, vs. the "{N} nodes
# found" header on a hit, graphify/serve.py:445) and `graphify affected`
# prints "No affected nodes found." (graphify/affected.py:132). Neither has a
# leading digit, so `_GRAPHIFY_COUNT_RE` never matches it, and neither is
# NODE/EDGE/PATH/COMMUNITY-prefixed, so `_GRAPHIFY_ROW_RE` doesn't either —
# without this, a real "ran the query, graph doesn't cover that" result fell
# through to `None` ("unknown") instead of `0` ("empty"), which is precisely
# the "tried and got nothing must not look like never tried" case #2236
# exists to fix.
_GRAPHIFY_EMPTY_RE = re.compile(r"No (?:matching|affected) \w+ found\.?", re.I)


def is_graphify_command(cmd: str | None) -> bool:
    """True iff *cmd* invokes the ``graphify`` CLI as a command token."""
    return bool(cmd) and bool(GRAPHIFY_INVOCATION_RE.search(cmd or ""))


def graphify_result_count(output: str | None) -> int | None:
    """Best-effort "how many results did this graphify call return".

    Reads the ``N nodes found`` traversal header graphify prints first; falls
    back to counting ``NODE``/``EDGE``/``PATH``/``COMMUNITY`` result rows,
    then to graphify's literal "No matching/affected ... found." zero-match
    phrasing, and then to "0 for empty output". Returns ``None`` when the
    output has content but no recognisable result shape (e.g. ``graphify
    update .``, whose output is a build log) — ``None`` means "not
    countable", which is deliberately distinct from ``0`` ("ran, returned
    nothing"), because the whole point of #2236 is to tell *tried and got
    nothing* apart from *didn't try*.
    """
    if output is None:
        return None
    if not output.strip():
        return 0
    m = _GRAPHIFY_COUNT_RE.search(output)
    if m:
        try:
            return int(m.group(1))
        except ValueError:  # pragma: no cover - regex guarantees digits
            return None
    rows = len(_GRAPHIFY_ROW_RE.findall(output))
    if rows:
        return rows
    if _GRAPHIFY_EMPTY_RE.search(output):
        return 0
    return None


@dataclass
class GraphifyQuery:
    """One ``graphify`` invocation by a worker, and what it returned (#2236).

    ``graphify_invocations=N`` (#2212) counts attempts, which cannot separate
    "queried and got a useful answer" from "queried, got nothing, fell back to
    grep" — and those two imply opposite fixes (habit vs. graph coverage). So
    each call is recorded with its command text and the outcome of its tool
    result.

    ``outcome`` is one of:

    * ``"hit"`` — returned at least one countable result.
    * ``"empty"`` — ran fine and returned nothing (graph coverage problem).
    * ``"error"`` — the tool result was flagged as an error (e.g. no graph
      built here, graphify not installed).
    * ``"unknown"`` — no result was correlated (log truncated to a tail, or
      output shape not countable, e.g. ``graphify update .``).
    """

    command: str
    outcome: str = "unknown"
    results: int | None = None

    def to_dict(self) -> dict:
        return {
            "command": self.command,
            "outcome": self.outcome,
            "results": self.results,
        }


@dataclass
class WorkerSummary:
    """Rolling summary built from a stream of WorkerEvents."""

    session_id: str | None = None
    model_used: str | None = None
    num_turns: int = 0
    total_cost_usd: float = 0.0
    stop_reason: str | None = None
    permission_denials: list[str] = field(default_factory=list)
    rate_limited: bool = False
    rate_limit_resets_at: float | None = None
    tools_used: list[str] = field(default_factory=list)
    last_tool: str | None = None
    files_edited: list[str] = field(default_factory=list)
    bash_commands: list[str] = field(default_factory=list)
    # #2236: one entry per `graphify` invocation, with the outcome of its tool
    # result folded in when the log carries one.  See :class:`GraphifyQuery`.
    graphify_queries: list[GraphifyQuery] = field(default_factory=list)
    # tool_use_id -> index into `graphify_queries`, so a later `tool_result`
    # can be attributed back to the call that produced it.  Internal bookkeeping
    # for `update_summary`'s fold; deliberately excluded from `to_dict`.
    pending_graphify: dict[str, int] = field(default_factory=dict, repr=False)
    duration_ms: int | None = None
    # Token counts. Authoritative source is the terminal `result` event's
    # cumulative `usage` (set by the `result` branch below, which always
    # OVERWRITES rather than accumulates). #3156: a log with NO `result`
    # event at all — a leg SIGKILLed by the reap ceiling before the CLI ever
    # emitted one — used to leave these at zero forever, which every cost
    # report then read as "genuinely $0" rather than "unmeasured". The
    # `assistant` branch below now accumulates each turn's own `message.
    # usage` as a fallback (deduped by `message.id` — see
    # `_seen_usage_message_ids`), so a full parse (`tail_bytes=0`) of a
    # truncated log still yields real, non-inflated totals; a `result` event,
    # when present, still wins outright since its overwrite runs later in
    # event order.
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    # #3156: `message.id`s already folded into the token totals above.
    # `claude -p --output-format stream-json` emits one `assistant` *event*
    # per content block of a single API turn (a `thinking` block and a
    # `tool_use` block from the same response land as two lines), and every
    # one of them repeats the SAME `message.usage` — measured in
    # `coord.spend_ceiling.LiveCostMeter` (which this dedup mirrors) at ~45%
    # inflation without it. Internal bookkeeping only, excluded from
    # `to_dict()` like `pending_graphify` above.
    _seen_usage_message_ids: set[str] = field(default_factory=set, repr=False)
    # #1584: `is_error` off the LAST `result` event seen (update_summary
    # overwrites these on every `result` line it processes, in log order —
    # never OR'd together), so a worker that hit a transient API error,
    # retried internally, and finished cleanly ends with `is_error=False`
    # here, exactly like any other successful run. `terminal_reason` and
    # `api_error_status` are the same event's diagnostic fields (e.g.
    # `"api_error"` / `529`); `result_text` is its raw `result` string, kept
    # so :func:`format_api_error_reason` can pull a human phrase (e.g.
    # "Overloaded") out of it. All four are blank/False for a log with no
    # `result` event at all, or whose last one wasn't an error.
    is_error: bool = False
    terminal_reason: str | None = None
    api_error_status: int | None = None
    result_text: str | None = None

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "model_used": self.model_used,
            "num_turns": self.num_turns,
            "total_cost_usd": self.total_cost_usd,
            "stop_reason": self.stop_reason,
            "permission_denials": list(self.permission_denials),
            "rate_limited": self.rate_limited,
            "rate_limit_resets_at": self.rate_limit_resets_at,
            "tools_used": list(self.tools_used),
            "last_tool": self.last_tool,
            "files_edited": list(self.files_edited),
            "bash_commands": list(self.bash_commands),
            "graphify_queries": [q.to_dict() for q in self.graphify_queries],
            "duration_ms": self.duration_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "is_error": self.is_error,
            "terminal_reason": self.terminal_reason,
            "api_error_status": self.api_error_status,
            "result_text": self.result_text,
        }


# ── Line-level parsing ──────────────────────────────────────────────────────


def parse_event(line: str) -> WorkerEvent | None:
    """Parse a single NDJSON line into a :class:`WorkerEvent`.

    Returns ``None`` for blank lines, lines that aren't valid JSON, or lines
    that don't decode to a JSON object (e.g. arrays, scalars). The log file
    legitimately contains a leading ``# argv=…`` comment line written by the
    agent itself; we just skip past those.
    """
    if not line or not line.strip():
        return None
    try:
        data = json.loads(line)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return WorkerEvent(
        type=data.get("type") or data.get("event") or "unknown",
        subtype=data.get("subtype"),
        raw=data,
    )


def is_stream_json(log_path: str | Path) -> bool:
    """Heuristic: is *log_path* a stream-json log?

    The agent prepends a ``# agent=… argv=…`` comment line before spawning the
    worker, so we skip past comment lines and check whether the first
    non-comment line starts with ``{``. Returns ``False`` for missing or
    empty files.
    """
    p = Path(log_path)
    if not p.exists():
        return False
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(50):  # Bound the scan.
                line = f.readline()
                if not line:
                    return False
                stripped = line.lstrip()
                if not stripped:
                    continue
                if stripped.startswith("#"):
                    continue
                return stripped.startswith("{")
    except OSError:
        return False
    return False


# ── Usage-limit kill detection (#1461) ──────────────────────────────────────
#
# A worker (claude -p) that hits the account's Max/Pro *session* usage limit
# mid-flight prints a terminal line like:
#
#   "You've hit your session limit · resets 8:30pm (America/Chicago)"
#
# and exits — with no structured event marking what happened, so the reap
# path records a bare FAILED (or, if the CLI ends the turn gracefully before
# any commit, ADVISORY) indistinguishable from a real defect. This is a
# different signal from the *API* `rate_limit_event` handled above: that one
# is a structured stream-json event describing 429 throttling; this is a
# plain-text kill message from the CLI's own subscription-limit handling, and
# it never arrives as a `rate_limit_event`.


@dataclass
class UsageLimitKill:
    """Diagnostic: the transcript shows the worker was killed by hitting the
    account's session usage limit — not an API rate limit, and not a genuine
    defect. A worker in this state is safe to re-dispatch unchanged once the
    limit resets; it must never be diagnosed as a bug or escalated (e.g. via
    `coord fix`'s model bump).
    """

    reset_at_raw: str
    excerpt: str


# A stable, greppable prefix stamped onto `Assignment.failure_reason` (and
# recognised by `coord/drive.py`'s state machine) whenever a kill is detected
# — see `format_usage_limit_reason`/`is_usage_limit_reason` below.
USAGE_LIMIT_REASON_PREFIX = "usage limit — resets "

# Matches the CLI's own message regardless of whether the apostrophe/middle
# dot appear as literal unicode glyphs (a plain trailing line) or as \uXXXX
# escapes (embedded in a JSON string field) — only the stable ASCII words
# around them are required, so this matches either encoding without first
# decoding the line as JSON. Tolerant of "usage limit" phrasing too, in case
# the CLI's wording changes.
_USAGE_LIMIT_RE = re.compile(
    r"(?:session|usage) limit[^\r\n]{0,40}?resets?\s+([^\r\n\"\\]+)",
    re.IGNORECASE,
)

# How many of the transcript's final non-blank, non-comment lines to search.
# Bounded to exactly the literal last one — the issue's own evidence was
# "the literal last line of the raw transcript", and a bare substring/regex
# search over the whole log would false-positive on a worker that merely
# *discusses* usage limits mid-conversation (this very issue's own worker
# transcript, for instance). Blank lines and coordinator-appended
# `# reap: ...` comments (written to the SAME log file after the worker
# exits, e.g. by the push-attempt bookkeeping in `_reap`) are skipped so this
# still reaches the worker's own real last line despite them.
_USAGE_LIMIT_TAIL_LINES = 1


def format_usage_limit_reason(kill: UsageLimitKill) -> str:
    """Render *kill* as the one-liner stamped onto ``failure_reason``."""
    return f"{USAGE_LIMIT_REASON_PREFIX}{kill.reset_at_raw}"


def is_usage_limit_reason(reason: str | None) -> bool:
    """True iff *reason* is a `failure_reason` stamped by this detector."""
    return bool(reason) and reason.startswith(USAGE_LIMIT_REASON_PREFIX)


def detect_usage_limit_kill(text: str) -> UsageLimitKill | None:
    """Scan *text* (a transcript, or any tail slice of one) for the "hit your
    session limit" kill message.

    Only the last few meaningful (non-blank, non ``#``-comment) lines are
    considered — see ``_USAGE_LIMIT_TAIL_LINES`` — so an incidental mention
    of "session limit" earlier in a normal, successfully-completed
    conversation is never mistaken for a kill. Returns ``None`` when no match
    is found.
    """
    lines = [
        ln for ln in text.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    for line in reversed(lines[-_USAGE_LIMIT_TAIL_LINES:]):
        m = _USAGE_LIMIT_RE.search(line)
        if not m:
            continue
        reset = m.group(1).strip().strip("\"'.,;: \t")
        if reset:
            return UsageLimitKill(reset_at_raw=reset, excerpt=line[:500])
    return None


def detect_usage_limit_kill_in_log(
    log_path: str | Path, tail_bytes: int = 65536
) -> UsageLimitKill | None:
    """:func:`detect_usage_limit_kill` over the tail of *log_path*.

    Reads at most *tail_bytes* from the end of the file — a kill message is
    always the transcript's last line, so there is never a need to read the
    whole (potentially multi-MB) log. Returns ``None`` for a missing file or
    any read error (best-effort, mirrors ``is_stream_json``).
    """
    p = Path(log_path)
    try:
        size = p.stat().st_size
        with open(p, "rb") as f:
            if size > tail_bytes:
                f.seek(-tail_bytes, 2)
            data = f.read()
    except OSError:
        return None
    return detect_usage_limit_kill(data.decode("utf-8", errors="replace"))


# ── Terminal API-error classification (#1584) ───────────────────────────────
#
# `is_error: true` on a worker's TERMINAL `result` event (`WorkerSummary
# .is_error`, populated above) means the session ended on a real failure —
# most often a transient upstream problem (529 Overloaded, 500, a network
# drop) that killed the worker before it did anything:
#
#   {"is_error": true, "num_turns": 1, "stop_reason": "stop_sequence",
#    "terminal_reason": "api_error", "api_error_status": 529,
#    "result": "API Error: 529 Overloaded. This is a server-side issue,
#    usually temporary...", "total_cost_usd": 0.026247}
#
# Before this, nothing mapped `is_error` to assignment status (it was read
# only for `coord watch`'s display string — see `format_important_event`
# below) so this recorded a clean `done`, indistinguishable from a real
# success. `format_api_error_reason` renders the three diagnostic fields
# into the one-line reason `AgentServer._reap` stamps onto
# `AgentAssignment.api_error_reason` when it flips the assignment to FAILED.

# Pulls the short phrase (e.g. "Overloaded") out of the raw `result` text
# that follows an "API Error: <status>" prefix, when present.
_API_ERROR_PHRASE_RE = re.compile(r"API Error:\s*\d+\s+([^.\r\n]+)")


def format_api_error_reason(
    *,
    terminal_reason: str | None,
    api_error_status: int | None,
    result_text: str | None = None,
) -> str:
    """Render a terminal API-error `result` event as a one-line failure reason.

    Prefers ``"<status> <phrase>"`` (e.g. ``"529 Overloaded"``) when both the
    structured *api_error_status* and a matching phrase in *result_text* are
    available — the shape from #1584's own worked example. Falls back to
    whatever subset of the three fields is present, so a future
    ``terminal_reason``/status combination this doesn't specifically
    recognise still renders something greppable rather than raising or
    going silent.
    """
    phrase: str | None = None
    if result_text:
        m = _API_ERROR_PHRASE_RE.search(result_text)
        if m:
            phrase = m.group(1).strip().rstrip(".") or None
    if api_error_status is not None and phrase:
        return f"{api_error_status} {phrase}"
    if api_error_status is not None:
        # Only append the parenthetical when `terminal_reason` says something
        # `"api_error"` alone doesn't already — the common case (this exact
        # field is almost always the literal string `"api_error"`) would
        # otherwise render the redundant `"api_error 500 (api_error)"`.
        if terminal_reason and terminal_reason != "api_error":
            return f"api_error {api_error_status} ({terminal_reason})"
        return f"api_error {api_error_status}"
    if terminal_reason:
        return f"api_error: {terminal_reason}"
    return "api_error"


# ── Zero-commit refusal classification (#2234 / #3164) ──────────────────────
#
# A worker that exits cleanly (exit_code==0) having pushed no commits is
# either genuinely stuck (the #448 ADVISORY default) or correctly declining
# to do the dispatched work at all. Two distinct shapes of "correctly
# declining" exist, and confusing them hands the operator a remediation aimed
# at the wrong problem (#3164, the issue this module section was added for):
#
# * POLICY (#2234) — the DELIVERABLE itself is something CLAUDE.md forbids a
#   worker from ever doing (docs-only work, a sealed path, coordinator-owned
#   files). The rule is a standing, permanent property of who may do the
#   work — nothing about the issue's CONTENT is wrong.
# * PREMISE (#3164) — the worker investigated and found the issue's stated
#   premise false, or its stated prerequisite unmet. No prohibition is
#   involved; there is simply nothing correct to build yet. #3923 folds in
#   the sibling shape where the premise refuted is the issue's own IMPLICIT
#   one ("this needs building") — the worker greps and finds the requested
#   behaviour already shipped, so there is nothing left TO build, not merely
#   nothing CORRECT to build. Both read the same way downstream: parked
#   without spending a fix-round attempt (#2972's budget is for driving the
#   issue to a state change, not for re-confirming an unchanged finding),
#   needing an operator's `coord drive-queue clear-refusal` before another
#   leg re-investigates.
#
# Both kinds of message routinely cite CLAUDE.md or a numbered repo rule — a
# PREMISE report often quotes the exact rule it is showing does NOT apply, or
# runs a conformance test to prove a claimed violation doesn't hold — so a
# marker list keyed only on "mentions a rule" cannot tell them apart. That is
# exactly the quadraui#812 case #3164 exists to fix: the worker's own final
# message cited "rule 7" while explaining why the issue's rule-7 claim was
# wrong on both count and scope, and the old POLICY-only marker list matched
# it anyway. `classify_zero_commit_refusal` below checks PREMISE markers
# FIRST and lets them win on overlap: describing why a rule does or doesn't
# apply — with a count, a re-run test, a "the issue's own stated X was Y"
# comparison — is a strictly more specific signal than merely naming the
# rule while declining on it.
#
# This is a best-effort prose heuristic, not a guarantee — see
# `_looks_like_policy_refusal`'s own precedent for the same tradeoff. A
# worker final message that reads as neither shape is left exactly as
# ADVISORY as it always was; see `classify_zero_commit_refusal`'s docstring.
_POLICY_REFUSAL_MARKERS = (
    "claude.md",
    "files_forbidden",
    "repo rule",
    "repo's rule",
    "coordinator work",
    "only the coordinator",
    "coordinator-only",
    "should never have been dispatched",
)

_PREMISE_REFUSAL_MARKERS = (
    "premise is false",
    "premise is wrong",
    "premise is inaccurate",
    "premise is unmet",
    "premise is not",
    "false premise",
    "unmet premise",
    "issue's premise",
    "issue's own stated",
    "issue's own claim",
    "the issue's stated dependency",
    "already superseded by",
    "nothing correct to build",
    "no correct work to dispatch",
    "prerequisite does not exist",
    "prerequisite is unmet",
    "wrong on count",
    "wrong on scope",
    # #3923: "the deliverable already exists, there is nothing to build" is
    # the SAME premise-false shape as the markers above, not a weaker
    # cousin of it — a worker that greps for the requested symbol/behaviour
    # and finds it already shipped has refuted the issue's implicit premise
    # ("this needs building") exactly as the quadraui#812 worker refuted an
    # explicit one. Each marker here requires "merged"/"shipped"/"landed"
    # alongside "already" so this never fires on the standing worker
    # instructions template itself (CLAUDE.md's own "verify ... isn't
    # already implemented" / "if it already exists, report back" — neither
    # contains any of those words), only on a worker's own affirmative
    # finding that the work is done.
    "already fully implemented and merged",
    "already implemented and merged",
    "fully implemented and already merged",
    "already merged into",
    "already shipped in",
    "already landed on",
)


def looks_like_policy_refusal(text: str | None) -> bool:
    """#2234: does *text* — a worker's own final message on a clean, 0-commit
    exit — read as a refusal grounded in a STANDING repo-rule prohibition,
    rather than a stuck/incomplete session?

    Canonical home for the marker list `coord.agent._looks_like_policy_
    refusal` delegates to (mirrors this module's `GRAPHIFY_INVOCATION_RE`
    precedent) — `coord/agent.py` imports this rather than keeping its own
    copy, so the two can never disagree about what counts as a policy
    refusal (epic #2096: one question, one answer).
    """
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _POLICY_REFUSAL_MARKERS)


def looks_like_premise_refusal(text: str | None) -> bool:
    """#3164: does *text* read as a worker reporting an investigated,
    refuted issue premise (a false or unmet prerequisite), rather than a
    standing-rule refusal or a stuck session? #3923: also true for the
    "already implemented" shape — the worker's own finding that the
    requested behaviour already exists (and is already merged/shipped),
    so there is nothing left to build.
    """
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _PREMISE_REFUSAL_MARKERS)


def classify_zero_commit_refusal(text: str | None) -> str | None:
    """Classify a worker's own final message on a clean, 0-commit exit.

    Returns ``"premise"``, ``"policy"``, or ``None`` — neither shape matched,
    so the #448 ADVISORY default applies. PREMISE is checked first: see the
    module comment above for why an overlap (both marker sets present, e.g.
    a premise report that also quotes the rule it's disproving a violation
    of) must resolve toward PREMISE rather than POLICY.
    """
    if looks_like_premise_refusal(text):
        return "premise"
    if looks_like_policy_refusal(text):
        return "policy"
    return None


# ── Bare crash traceback detection (#4396) ───────────────────────────────────
#
# A worker's own setup — git/worktree provisioning, a `coord` CLI call that
# itself talks to the board over HTTP, ... — can throw an uncaught exception
# before the model ever gets a turn to investigate anything. The dispatch's
# "final message" is then the raw traceback itself, not a considered
# conclusion. Left unguarded, that traceback can read as an investigated
# premise/policy refusal (or trip the `ISSUE_RESOLUTION: investigation`
# needs-decomposition fallback below) purely on incidental word overlap —
# routing a transient, environmental failure into the heavier REFUSED_
# PREMISE/NEEDS_DECOMPOSITION park, which needs an operator's `clear-refusal`
# to recover, instead of an ordinary retry. `classify_zero_commit_outcome`
# checks this BEFORE any of those heuristics.
_TRACEBACK_HEADER_RE = re.compile(r"Traceback \(most recent call last\):")
_TRACEBACK_FRAME_RE = re.compile(
    r'^[ \t]*File "[^"\n]*", line \d+, in [^\n]*$', re.MULTILINE
)
_TRACEBACK_EXC_LINE_RE = re.compile(
    r"^[ \t]*[\w.]+(?:Error|Exception|Timeout)\b.*$", re.MULTILINE
)

# How much of *text* may remain once the traceback header, its stack frames,
# and its final exception line are stripped out, before this still counts as
# "bare" — a few leading/trailing words of context (e.g. "Error running
# setup:") are tolerated; a paragraph of investigation prose is not.
_BARE_CRASH_RESIDUAL_CHARS = 80


def looks_like_bare_crash_traceback(text: str | None) -> bool:
    """#4396: does *text* read as an uncaught exception traceback with no
    accompanying investigation, rather than a worker's own considered
    conclusion?

    Requires the literal Python ``Traceback (most recent call last):``
    header — a specific, low-false-positive signal, mirroring this module's
    other "positive, specific signal, never a blanket catch" heuristics —
    AND at least one ``File "...", line N, in ...`` stack frame.

    The traceback BODY (the header, every stack frame, and every arbitrary
    source-code line between them, up to the last recognisable frame/
    exception-class line) is never itself required to be short — a real
    traceback can run to dozens of lines. What must be short is whatever
    surrounds it: the text before the header plus the text after the last
    matched frame/exception line. A traceback accompanied by a genuine
    paragraph of investigation (e.g. a worker that quotes an error as
    evidence while explaining an actual finding, with that explanation
    BEFORE or AFTER the quote) is NOT bare, and stays free to classify on
    that prose.
    """
    if not text:
        return False
    header_match = _TRACEBACK_HEADER_RE.search(text)
    if header_match is None:
        return False
    frames = list(_TRACEBACK_FRAME_RE.finditer(text, header_match.end()))
    if not frames:
        return False
    exc_lines = list(_TRACEBACK_EXC_LINE_RE.finditer(text, header_match.end()))
    block_end = max(
        [m.end() for m in frames] + [m.end() for m in exc_lines]
        + [header_match.end()]
    )
    preamble = text[: header_match.start()]
    postamble = text[block_end:]
    return len((preamble + postamble).strip()) <= _BARE_CRASH_RESIDUAL_CHARS


# ── Structured zero-commit outcome marker (#3931) ───────────────────────────
#
# #3926 (the predecessor to this section) only ever recognised "already
# implemented" through the `_PREMISE_REFUSAL_MARKERS` prose list above — six
# exact phrases, each requiring "already" alongside "merged"/"shipped"/
# "landed". A worker reporting the same finding in different words (e.g.
# "already exists in the codebase", "this is already done — nothing to
# build") matches none of them and falls through to the bare #448 ADVISORY
# default, spending a full fix-round attempt re-confirming a finding that
# cannot change. #3922's sibling incident is the same gap for a SECOND
# zero-commit shape: a worker concluding the issue needs epic decomposition
# has no marker at all, prose or otherwise, so three independent legs each
# separately proposed the same split and burned the entire #2972 fix-round
# budget before the row blocked.
#
# `WORK_OUTCOME:` is the fix for both: a line-anchored, machine-readable
# marker (mirrors `coord.models._ISSUE_RESOLUTION_RE`'s own shape — anchored
# to the start of a line, tolerant of markdown decoration, last occurrence
# wins) that the worker prompt documents directly, rather than asking the
# classifier to keep inferring intent from prose. It is AUTHORITATIVE: once
# present, it wins outright over every prose heuristic above, even one that
# would otherwise match a DIFFERENT outcome in the same message (e.g. a
# worker that writes "already implemented" prose in passing while also
# emitting `WORK_OUTCOME: needs-decomposition` must classify as the latter,
# not the former) — see `classify_zero_commit_outcome`, which checks the
# marker FIRST and only falls back to the #2234/#3164/#3923 prose heuristics
# when no marker is present. The old prose heuristics remain exactly as they
# were, as the fallback for every worker log that predates this marker or
# whose final message simply never used it.
WORK_OUTCOME_ALREADY_DONE = "already-done"
WORK_OUTCOME_NEEDS_DECOMPOSITION = "needs-decomposition"


@dataclass(frozen=True)
class WorkOutcome:
    """One self-reported ``WORK_OUTCOME:`` marker (#3931).

    ``value`` is one of :data:`WORK_OUTCOME_ALREADY_DONE`/
    :data:`WORK_OUTCOME_NEEDS_DECOMPOSITION`, or ``None`` when no marker was
    present (or it carried an unrecognised value — the regex simply never
    matches, same "absent and malformed read alike" contract as
    `coord.models.parse_issue_resolution`). ``reason`` is the free-text
    remainder after the value on the same line, empty when none was given.
    """

    value: str | None = None
    reason: str = ""


# Mirrors `coord.models._ISSUE_RESOLUTION_RE` exactly: anchored to the start
# of a line (`re.MULTILINE`'s `^`), tolerant of leading whitespace and
# markdown emphasis/blockquote/backtick decoration before the marker and
# between the colon and the value, so a mid-sentence mention ("...the
# WORK_OUTCOME: already-done marker lets a worker...") never counts as a
# real claim — only a marker that actually starts its own line does.
_WORK_OUTCOME_RE = re.compile(
    r"^[ \t>*_`]*WORK_OUTCOME:[ \t*_`]*(already-done|needs-decomposition)\b[ \t]*(.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_WORK_OUTCOME_REASON_SEP_RE = re.compile(r"^[\s*_`:—–-]+")
_WORK_OUTCOME_REASON_EMPTY_RE = re.compile(r"^[\s*_`.,:;!?—–-]*$")


def parse_work_outcome(text: str | None) -> WorkOutcome:
    """Extract the LAST ``WORK_OUTCOME:`` marker from *text* (#3931).

    Picks the last occurrence, same precedent as `coord.models.
    parse_issue_resolution` and `coord.progress`'s `### Summary` block — a
    worker that restates its final outcome after further investigation
    should have that restatement win over an earlier guess.
    """
    if not text:
        return WorkOutcome()
    matches = list(_WORK_OUTCOME_RE.finditer(text))
    if not matches:
        return WorkOutcome()
    value = matches[-1].group(1).lower()
    reason = _WORK_OUTCOME_REASON_SEP_RE.sub(
        "", matches[-1].group(2).strip()
    ).strip()
    if not reason or _WORK_OUTCOME_REASON_EMPTY_RE.match(reason):
        reason = ""
    return WorkOutcome(value=value, reason=reason)


def classify_zero_commit_outcome(
    text: str | None, *, issue_resolution: str | None = None
) -> str | None:
    """Classify a worker's own final message on a clean, 0-commit exit (#3931).

    Returns one of ``"already_done"``, ``"needs_decomposition"``,
    ``"premise"``, ``"policy"``, ``"crash"``, or ``None`` (the #448 ADVISORY
    default).

    Resolution order:

    1. An explicit ``WORK_OUTCOME:`` marker (:func:`parse_work_outcome`) is
       AUTHORITATIVE — it wins outright, even over prose in the SAME message
       that would otherwise match a different outcome via the heuristics
       below.
    2. Absent a marker, a bare, uncaught exception traceback with no
       accompanying investigation (:func:`looks_like_bare_crash_traceback`,
       #4396) classifies as ``"crash"`` — checked BEFORE the premise/policy
       prose heuristics and the `issue_resolution` fallback below, since a
       crash report can overlap one of those marker lists purely
       incidentally and must never be mistaken for an investigated
       conclusion. `coord.agent._reap` maps this to FAILED (an ordinary,
       retry-eligible outcome), not one of the "no attempt spent" parks.
    3. Otherwise falls back to :func:`classify_zero_commit_refusal`'s
       existing premise/policy prose heuristics unchanged — every log that
       predates this marker, or simply never used it, classifies exactly as
       it always has.
    4. *issue_resolution* — the caller's already-parsed `ISSUE_RESOLUTION:`
       value (`coord.models.parse_issue_resolution(text).value`; parsed by
       the caller rather than here, since that marker's home is
       `coord.models`, not this module) — ``"investigation"`` with none of
       the above also counts as ``"needs_decomposition"`` (#3931 item 3's
       "unless another marker says otherwise": steps 1-3 above already took
       priority, so this is only ever consulted once all three came back
       empty) — UNLESS *text* also carries a `BLOCKED_ON_UPSTREAM:` marker
       (`coord.upstream_gaps.UPSTREAM_GAP_MARKER`): a leg that found the
       root cause in another repo and reported it that way is a distinct,
       common fleet shape (the dependency gap is already named and
       actionable — file the upstream issue, `coord.notify.
       file_pending_upstream_gaps` already does this) and must not read as
       "needs epic decomposition", which would hand the operator the wrong
       remedy for it.
    """
    outcome = parse_work_outcome(text)
    if outcome.value == WORK_OUTCOME_ALREADY_DONE:
        return "already_done"
    if outcome.value == WORK_OUTCOME_NEEDS_DECOMPOSITION:
        return "needs_decomposition"
    if looks_like_bare_crash_traceback(text):
        return "crash"
    prose = classify_zero_commit_refusal(text)
    if prose is not None:
        return prose
    if (
        issue_resolution == "investigation"
        and not (text and UPSTREAM_GAP_MARKER in text)
    ):
        return "needs_decomposition"
    return None


# ── Duplicate-citing premise refusal (#4482) ────────────────────────────────
#
# A #3164 premise refusal can refute the issue's premise by pointing at a
# SPECIFIC other issue or commit that already shipped the same work ("this
# is a duplicate of #3647, already merged as `8413a672c`") rather than
# either shape `classify_zero_commit_outcome` already recognises (an unmet
# prerequisite, or a bare "already implemented" finding with no checkable
# receipt). That citation is exactly what lets a sweep MECHANICALLY confirm
# the finding — ask git/GitHub whether the named SHA is actually reachable
# from the base branch, or whether the named issue is actually closed by a
# merged PR — rather than trusting the worker's prose the way the #3931
# already-done markers above do.
#
# A review finding on this very fix (#4482) found the first cut too loose:
# matching "duplicate of"/"already merged"/... ANYWHERE in the note and then
# grabbing the FIRST SHA/`#N` ANYWHERE else let an ordinary missing-
# prerequisite refusal slip through whenever it happened to also mention a
# merged dependency ("the issue's stated dependency #3600 is already
# merged, but the `fooBar` API it promised does not exist") — #3600 really
# is merged, so the unrelated citation verified and the wrong issue closed.
# Every pattern below instead BINDS the SHA/issue directly to one of the
# specific phrasings #4482's own field reports used — "duplicate of #N",
# "duplicate of `sha`", "already merged/landed/shipped/fixed/on ... `sha`"
# within a short same-clause gap, and the GitHub closing-keyword forms
# ("fixes"/"closes"/"resolves"/"fixed by"/"closed by #N") — so a citation
# that merely sits somewhere else in the same note never counts. Each match
# is also rejected if negated ("this is **not** a duplicate of #3647") within
# a short preceding window. Detected independently of
# `_PREMISE_REFUSAL_MARKERS`/`WORK_OUTCOME:`: a citation is recognised
# whether or not the worker's wording also happens to match one of those,
# since the citation is the strictly stronger, checkable signal — this
# module stays the prose-reading half of #4482's fix, and never itself calls
# `git`/`gh`; `coord.board_doctor` owns the actual mechanical verification
# against the SHA/issue handed back here.
#: Backtick-quoted SHA fragment shared by every pattern below. Requires
#: backticks rather than a bare hex run: an undelimited 7+ character
#: lowercase-hex word turns up in ordinary English prose far too often
#: (e.g. "a decade ago, deadline") to trust without one.
_SHA_GROUP = r"`([0-9a-f]{7,40})`"

#: "duplicate of #3647" / "duplicate of `8413a672c`" — the issue/SHA sits
#: immediately after the phrase, not merely somewhere in the same note.
_DUPLICATE_OF_ISSUE_RE = re.compile(r"duplicate\s+of\s+#(\d+)", re.IGNORECASE)
_DUPLICATE_OF_SHA_RE = re.compile(rf"duplicate\s+of\s+{_SHA_GROUP}", re.IGNORECASE)

#: "already merged/landed/shipped/fixed/on ... `sha`" — a bounded, same-
#: clause gap (no period/backtick/newline crossed) between the keyword and
#: the quoted SHA, covering both #4482 field-report shapes: "already merged
#: as `8413a672c`" and "already on develop in `fbb54cee8`".
_ALREADY_SHA_RE = re.compile(
    rf"already\s+(?:merged|landed|shipped|fixed|on)\b[^`\n.]{{0,40}}{_SHA_GROUP}",
    re.IGNORECASE,
)

#: GitHub's own closing-keyword convention ("Fixes #3887", "closed by
#: #3887") — a strong, specific issue citation in its own right, unlike a
#: bare `#N` floating anywhere in the note.
_CLOSING_KEYWORD_ISSUE_RE = re.compile(
    r"\b(?:fixes|closes|resolves|fixed\s+by|closed\s+by)\s+#(\d+)",
    re.IGNORECASE,
)

#: How far back from a candidate match to look for negation wording
#: ("not", "isn't", "no longer", ...) before trusting it — a window, not the
#: whole note, so an unrelated negation elsewhere never vetoes a genuine
#: citation.
_NEGATION_WINDOW_CHARS = 24
_NEGATION_RE = re.compile(
    r"\b(?:not|isn['’]?t|aren['’]?t|wasn['’]?t|weren['’]?t|"
    r"no\s+longer|never)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DuplicateCitation:
    """A worker's own premise-refusal note citing a verifiable receipt
    (#4482) for its "this is already done elsewhere" finding — a commit SHA
    and/or a GitHub issue number. At least one of `sha`/`issue_number` is
    always set; see :func:`extract_duplicate_citation`."""

    sha: str = ""
    issue_number: int | None = None


def _negated_at(text: str, match: re.Match) -> bool:
    """True iff a negation word appears in the
    :data:`_NEGATION_WINDOW_CHARS` immediately before *match* in *text* —
    e.g. "this is **not** a duplicate of #3647" (#4482)."""
    window_start = max(0, match.start() - _NEGATION_WINDOW_CHARS)
    return _NEGATION_RE.search(text[window_start:match.start()]) is not None


def extract_duplicate_citation(
    text: str | None, *, own_issue_number: int | None = None,
) -> DuplicateCitation | None:
    """A verifiable commit-SHA and/or issue-number citation inside a
    worker's premise-refusal note (#4482), bound directly to one of the
    specific duplicate-citing phrasings above, or ``None`` when *text*
    names nothing a sweep could actually go check this way.

    *own_issue_number*, when given, excludes a cited issue number equal to
    the issue the note is ABOUT — citing yourself proves nothing about a
    duplicate elsewhere.
    """
    if not text:
        return None

    sha = ""
    for pattern in (_DUPLICATE_OF_SHA_RE, _ALREADY_SHA_RE):
        for match in pattern.finditer(text):
            if not _negated_at(text, match):
                sha = match.group(1)
                break
        if sha:
            break

    issue_number: int | None = None
    for pattern in (_DUPLICATE_OF_ISSUE_RE, _CLOSING_KEYWORD_ISSUE_RE):
        for match in pattern.finditer(text):
            if _negated_at(text, match):
                continue
            candidate = int(match.group(1))
            if own_issue_number is not None and candidate == own_issue_number:
                continue
            issue_number = candidate
            break
        if issue_number is not None:
            break

    if not sha and issue_number is None:
        return None
    return DuplicateCitation(sha=sha, issue_number=issue_number)


# ── Field extraction helpers ────────────────────────────────────────────────


def _is_bash_tool_use(event: WorkerEvent) -> bool:
    """True iff this event represents a Bash tool invocation."""
    if event.type not in ("tool_use", "assistant"):
        return False
    tool_name = _tool_name_from_event(event)
    return tool_name == "Bash"


def _tool_name_from_event(event: WorkerEvent) -> str | None:
    """Try a few plausible field paths for the tool name."""
    raw = event.raw
    if event.type == "tool_use":
        name = raw.get("name") or raw.get("tool") or raw.get("tool_name")
        if name:
            return name
        # #2315: opencode's `tool_use` events carry the name one level down,
        # at `part.tool` — {"type":"tool_use","part":{"tool":"bash",...}} —
        # not at any of the top-level keys above, which is why every opencode
        # tool call used to render `[tool] ?`.
        tool, _ = _opencode_tool_input(raw)
        return tool
    # Assistant events may embed a tool_use block in `message.content[*]`.
    if event.type == "assistant":
        message = raw.get("message") or {}
        for block in _iter_content_blocks(message):
            if block.get("type") == "tool_use":
                return block.get("name")
    return None


def _opencode_tool_input(raw: dict) -> tuple[str | None, dict | None]:
    """Pull ``(tool_name, input_dict)`` out of an opencode ``tool_use``
    event's nested ``part`` (#2315).

    opencode's wire shape is ``{"type":"tool_use","part":{"tool":"bash",
    "state":{"input":{"command":"..."},...}}}`` — see
    :meth:`coord.providers.opencode.OpenCodeProvider.parse_log`'s docstring,
    which this mirrors (the provider's own parser already reads this
    correctly; this is the same lookup for the render side). Returns
    ``(None, None)`` for anything else — missing/malformed ``part``, or a
    ``state.input`` that isn't a dict.
    """
    part = raw.get("part")
    if not isinstance(part, dict):
        return None, None
    tool = part.get("tool")
    tool = tool if isinstance(tool, str) and tool else None
    state = part.get("state")
    input_obj = state.get("input") if isinstance(state, dict) else None
    input_obj = input_obj if isinstance(input_obj, dict) else None
    return tool, input_obj


def _iter_content_blocks(message: dict) -> Iterable[dict]:
    """Yield content blocks from an Anthropic-style message payload."""
    content = message.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                yield block
    elif isinstance(content, dict):
        yield content


def _bash_command_from_event(event: WorkerEvent) -> str | None:
    raw = event.raw
    # Direct tool_use form: {"type":"tool_use","name":"Bash","input":{"command":"..."}}
    if event.type == "tool_use" and raw.get("name") == "Bash":
        return _command_from_input(raw.get("input"))
    if event.type == "assistant":
        message = raw.get("message") or {}
        for block in _iter_content_blocks(message):
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                return _command_from_input(block.get("input"))
    if event.type == "tool_use":
        # #2315: opencode's bash call — command lives at `part.state.input.
        # command`, tool name (lowercase) at `part.tool`.
        tool, input_obj = _opencode_tool_input(raw)
        if tool == "bash":
            return _command_from_input(input_obj)
    return None


def _command_from_input(input_obj: object) -> str | None:
    if not isinstance(input_obj, dict):
        return None
    cmd = input_obj.get("command")
    if isinstance(cmd, str):
        return cmd
    return None


def _file_path_from_event(event: WorkerEvent) -> str | None:
    """Pull file_path out of an Edit/Write tool_use, if present.

    Name matching is case-insensitive so this covers both claude's
    ``Edit``/``Write``/``NotebookEdit`` and opencode's lowercase ``edit``/
    ``write`` (#2315).
    """
    raw = event.raw
    name = _tool_name_from_event(event)
    if not name or name.lower() not in ("edit", "write", "notebookedit"):
        return None
    if event.type == "tool_use":
        input_obj = raw.get("input")
        if input_obj is not None:
            return _file_from_input(input_obj)
        # #2315: opencode carries the input nested under `part.state.input`
        # rather than a top-level `input` key.
        _, opencode_input = _opencode_tool_input(raw)
        return _file_from_input(opencode_input)
    if event.type == "assistant":
        message = raw.get("message") or {}
        for block in _iter_content_blocks(message):
            if block.get("type") == "tool_use" and block.get("name") in (
                "Edit",
                "Write",
                "NotebookEdit",
            ):
                return _file_from_input(block.get("input"))
    return None


def _file_from_input(input_obj: object) -> str | None:
    if not isinstance(input_obj, dict):
        return None
    # `filePath` is opencode's key (#2315); the rest are claude's.
    for key in ("file_path", "path", "notebook_path", "filePath"):
        v = input_obj.get(key)
        if isinstance(v, str):
            return v
    return None


# ── rate_limit_event wire shape (#1466) ─────────────────────────────────────
#
# Claude Code v2.1.220 emits a `rate_limit_event` on essentially every run —
# it is the *healthy* case, not a throttle signal:
#
#   {"type": "rate_limit_event",
#    "rate_limit_info": {"status": "allowed", "resetsAt": 1785133800,
#      "rateLimitType": "five_hour", "overageStatus": "rejected",
#      "overageDisabledReason": "org_level_disabled", "isUsingOverage": false},
#    "uuid": "...", "session_id": "..."}
#
# Everything lives nested under `rate_limit_info`, camelCase. There is no
# top-level `resets_at`/`reset_at` — that shape was invented (pre-#1466) and
# the real CLI never emits it, which is why `rate_limit_resets_at` was always
# ``None`` and `render_event` always printed `resets_at=?`. Only
# `allowed_warning` and `rejected` mean the account is actually throttled;
# `allowed` is the normal, common case and must never set `rate_limited`.
#
# `format_important_event` already read this shape correctly (nested,
# camelCase, status-gated) — this helper is the single place both it and
# `update_summary`/`render_event` now go through, so the two paths can't
# disagree about the wire format again.
_RATE_LIMIT_THROTTLED_STATUSES = frozenset({"allowed_warning", "rejected"})


def _rate_limit_info(raw: dict) -> tuple[str | None, float | None]:
    """Pull ``(status, resets_at)`` out of a ``rate_limit_event``'s payload.

    Returns ``(None, None)`` when ``rate_limit_info`` is missing or not a
    dict — a shape we don't recognise, not something to guess at.
    """
    info = raw.get("rate_limit_info")
    if not isinstance(info, dict):
        return None, None
    status = info.get("status")
    if not isinstance(status, str):
        status = None
    resets = info.get("resetsAt")
    if not isinstance(resets, (int, float)):
        resets = None
    else:
        resets = float(resets)
    return status, resets


def _is_rate_limit_throttled(status: str | None) -> bool:
    """True iff *status* means the account is actually being throttled.

    ``allowed`` (no status, or any other value) is the healthy/normal case.
    """
    return status in _RATE_LIMIT_THROTTLED_STATUSES


def _assistant_text(event: WorkerEvent) -> str:
    """First text block from an assistant message, truncated for display."""
    raw = event.raw
    message = raw.get("message") or {}
    for block in _iter_content_blocks(message):
        if block.get("type") == "text":
            txt = block.get("text") or ""
            if isinstance(txt, str):
                return txt.strip()
    # Some shapes carry top-level text on the event itself.
    direct = raw.get("text")
    if isinstance(direct, str):
        return direct.strip()
    # Antigravity stream-json step_update and result envelopes.
    if raw.get("event") == "step_update":
        su = raw.get("step_update")
        if isinstance(su, dict) and isinstance(su.get("text_delta"), str):
            return su["text_delta"].strip()
    if raw.get("event") == "result":
        res = raw.get("result")
        if isinstance(res, dict) and isinstance(res.get("response"), str):
            return res["response"].strip()
    return ""


# ── Streaming summary update ───────────────────────────────────────────────


def record_graphify_call(
    summary: WorkerSummary,
    cmd: str | None,
    *,
    tool_use_id: object = None,
    output: str | None = None,
    is_error: bool = False,
) -> None:
    """Record a graphify shell call on *summary*, if *cmd* is one (#2236).

    Providers whose log carries the call and its output in one event (e.g.
    opencode) pass ``output``/``is_error`` and the outcome is settled
    immediately. Claude's stream-json splits the two across a ``tool_use``
    block and a later ``tool_result``, so it passes ``tool_use_id`` instead
    and the outcome is filled in by :func:`_resolve_graphify_result`. A call
    with neither stays ``outcome="unknown"``, which is the honest reading: we
    saw the attempt and never saw what came back.
    """
    if not is_graphify_command(cmd):
        return
    entry = GraphifyQuery(command=_truncate(cmd or "", _GRAPHIFY_CMD_MAX))
    summary.graphify_queries.append(entry)
    if output is not None or is_error:
        _apply_graphify_outcome(entry, output, is_error)
        return
    if isinstance(tool_use_id, str) and tool_use_id:
        summary.pending_graphify[tool_use_id] = len(summary.graphify_queries) - 1


def _apply_graphify_outcome(
    entry: GraphifyQuery, output: str | None, is_error: bool
) -> None:
    if is_error:
        entry.outcome = "error"
        return
    count = graphify_result_count(output)
    entry.results = count
    entry.outcome = "unknown" if count is None else ("hit" if count > 0 else "empty")


def _resolve_graphify_result(
    summary: WorkerSummary, tool_use_id: object, output: str | None, is_error: bool
) -> None:
    """Attribute a tool result back to the graphify call that issued it."""
    if not isinstance(tool_use_id, str):
        return
    idx = summary.pending_graphify.pop(tool_use_id, None)
    if idx is None or idx >= len(summary.graphify_queries):
        return
    _apply_graphify_outcome(summary.graphify_queries[idx], output, is_error)


def _tool_result_output(block: dict, raw: dict) -> str | None:
    """Text of a tool_result block, across the shapes claude emits.

    ``content`` is either a plain string or a list of ``{"type": "text",
    "text": ...}`` blocks; the sibling ``tool_use_result.stdout`` on the
    envelope is used as a fallback for Bash calls whose content came through
    empty.
    """
    content = block.get("content")
    text: str | None = None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = [
            c.get("text")
            for c in content
            if isinstance(c, dict) and isinstance(c.get("text"), str)
        ]
        text = "\n".join(parts) if parts else None
    if text:
        return text
    tur = raw.get("tool_use_result")
    if isinstance(tur, dict):
        stdout = tur.get("stdout")
        if isinstance(stdout, str):
            return stdout
    return text


def _extract_usage_tokens(usage_obj: dict, raw: dict) -> tuple[int, int, int, int]:
    """``(input, output, cache_creation, cache_read)`` from one usage block.

    Shared by the `assistant`-event fallback accumulation and the terminal
    `result` event's authoritative overwrite (#3156) so both read the exact
    same key variants — claude reports them under a nested ``usage`` object
    or at the top level (of *raw*), and cache fields go by either the API's
    own ``*_input_tokens`` names or the shorter aliases some providers use.
    """

    def _tok(key: str, *alt_keys: str) -> int:
        for k in (key, *alt_keys):
            v = usage_obj.get(k) or raw.get(k)
            if isinstance(v, int) and v > 0:
                return v
        return 0

    return (
        _tok("input_tokens"),
        _tok("output_tokens"),
        _tok("cache_creation_input_tokens", "cache_creation_tokens"),
        _tok("cache_read_input_tokens", "cache_read_tokens"),
    )


def update_summary(summary: WorkerSummary, event: WorkerEvent) -> None:
    """Fold *event* into *summary* in-place."""
    raw = event.raw

    if event.type == "system" and event.subtype == "init":
        sid = raw.get("session_id") or raw.get("id")
        if isinstance(sid, str):
            summary.session_id = sid
        model = raw.get("model") or (raw.get("config") or {}).get("model")
        if isinstance(model, str) and not summary.model_used:
            summary.model_used = model
        return

    if event.type == "assistant":
        summary.num_turns += 1
        message = raw.get("message") or {}
        model = message.get("model") or raw.get("model")
        if isinstance(model, str):
            summary.model_used = model
        # #3156: fold this turn's own `message.usage` into the running
        # totals — the only usage data available for a log killed before any
        # `result` event. Deduped by `message.id` (see the field docstring
        # above) since the same message can appear across several
        # `assistant` events, each repeating identical usage. A `result`
        # event later in the same log unconditionally overwrites these
        # (see below), so a normal, non-truncated run is unaffected.
        usage_obj = message.get("usage")
        if isinstance(usage_obj, dict):
            message_id = message.get("id")
            already_counted = (
                isinstance(message_id, str)
                and message_id
                and message_id in summary._seen_usage_message_ids
            )
            if isinstance(message_id, str) and message_id:
                summary._seen_usage_message_ids.add(message_id)
            if not already_counted:
                inp, out, cache_creation, cache_read = _extract_usage_tokens(usage_obj, {})
                summary.input_tokens += inp
                summary.output_tokens += out
                summary.cache_creation_tokens += cache_creation
                summary.cache_read_tokens += cache_read
        # Tool uses can be nested in the assistant message content.
        for block in _iter_content_blocks(message):
            if block.get("type") == "tool_use":
                name = block.get("name")
                if isinstance(name, str):
                    summary.tools_used.append(name)
                    summary.last_tool = name
                if name == "Bash":
                    cmd = _command_from_input(block.get("input"))
                    if cmd:
                        summary.bash_commands.append(cmd)
                        record_graphify_call(summary, cmd, tool_use_id=block.get("id"))
                elif name in ("Edit", "Write", "NotebookEdit"):
                    fp = _file_from_input(block.get("input"))
                    if fp:
                        summary.files_edited.append(fp)
        return

    if event.type == "tool_use":
        name = _tool_name_from_event(event)
        if name:
            summary.tools_used.append(name)
            summary.last_tool = name
        if name == "Bash":
            cmd = _bash_command_from_event(event)
            if cmd:
                summary.bash_commands.append(cmd)
                record_graphify_call(
                    summary, cmd, tool_use_id=raw.get("id") or raw.get("tool_use_id")
                )
        elif name in ("Edit", "Write", "NotebookEdit"):
            fp = _file_path_from_event(event)
            if fp:
                summary.files_edited.append(fp)
        return

    # #2236: tool results arrive either as `user` messages carrying
    # `tool_result` content blocks (claude's stream-json shape) or as
    # standalone `tool_result` events (older/other providers). Both are
    # folded here purely to attribute an outcome to a pending graphify call —
    # nothing else in the summary depends on results, so an unrecognised
    # shape just leaves the entry `"unknown"`.
    if event.type == "user":
        message = raw.get("message") or {}
        for block in _iter_content_blocks(message):
            if block.get("type") != "tool_result":
                continue
            _resolve_graphify_result(
                summary,
                block.get("tool_use_id"),
                _tool_result_output(block, raw),
                bool(block.get("is_error")),
            )
        return

    if event.type == "tool_result":
        _resolve_graphify_result(
            summary,
            raw.get("tool_use_id"),
            _tool_result_output(raw, raw),
            bool(raw.get("is_error")),
        )
        return

    if event.type == "rate_limit_event":
        status, resets = _rate_limit_info(raw)
        if _is_rate_limit_throttled(status):
            summary.rate_limited = True
            if resets is not None:
                summary.rate_limit_resets_at = resets
        return

    if event.type == "result":
        # #1584: overwrite (never OR/append) on every `result` event so the
        # final state after a full parse reflects only the LAST one — a
        # worker that hit a transient API error, retried internally, and
        # finished cleanly has an earlier `result` line with `is_error: true`
        # followed by a final one without it, and only the latter must
        # survive.
        summary.is_error = bool(raw.get("is_error"))
        tr = raw.get("terminal_reason")
        summary.terminal_reason = tr if isinstance(tr, str) else None
        aes = raw.get("api_error_status")
        summary.api_error_status = aes if isinstance(aes, int) else None
        rtext = raw.get("result")
        summary.result_text = rtext if isinstance(rtext, str) else None
        cost = raw.get("total_cost_usd") or raw.get("cost_usd")
        if isinstance(cost, (int, float)):
            summary.total_cost_usd = float(cost)
        stop = raw.get("stop_reason") or raw.get("subtype")
        if isinstance(stop, str):
            summary.stop_reason = stop
        turns = raw.get("num_turns")
        if isinstance(turns, int) and turns >= summary.num_turns:
            # Prefer the explicit count from claude when available.
            summary.num_turns = turns
        dur = raw.get("duration_ms") or raw.get("duration")
        if isinstance(dur, (int, float)):
            summary.duration_ms = int(dur)
        denials = raw.get("permission_denials") or []
        if isinstance(denials, list):
            for d in denials:
                if isinstance(d, str):
                    summary.permission_denials.append(d)
                elif isinstance(d, dict):
                    label = (
                        d.get("tool_name")
                        or d.get("tool")
                        or d.get("name")
                        or json.dumps(d, sort_keys=True)
                    )
                    summary.permission_denials.append(str(label))
        # Extract token counts. Claude may report them under a nested
        # ``usage`` object or at the top level — try both forms. This is the
        # AUTHORITATIVE cumulative total for the whole session — it always
        # overwrites whatever the `assistant` branch above accumulated as a
        # fallback, since a `result` event only ever appears once, at the
        # very end of a normal (non-truncated) log.
        usage_obj = raw.get("usage") or {}
        if not isinstance(usage_obj, dict):
            usage_obj = {}

        (
            summary.input_tokens,
            summary.output_tokens,
            summary.cache_creation_tokens,
            summary.cache_read_tokens,
        ) = _extract_usage_tokens(usage_obj, raw)
        return


# ── File-level helpers ──────────────────────────────────────────────────────


def _read_tail(path: Path, tail_bytes: int) -> str:
    size = path.stat().st_size
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        if tail_bytes and size > tail_bytes:
            f.seek(size - tail_bytes)
            f.readline()  # discard partial line
        return f.read()


def iter_events_from_text(text: str) -> Iterable[WorkerEvent]:
    """Yield :class:`WorkerEvent` for each parseable line in an in-memory
    string. Shared by :func:`iter_events` (file-backed) and callers that
    already have the log text in hand (e.g. fetched over HTTP from a
    remote agent) and want to avoid a redundant write-then-read."""
    for line in text.splitlines():
        ev = parse_event(line)
        if ev is not None:
            yield ev


def iter_events(log_path: str | Path, *, tail_bytes: int = 0) -> Iterable[WorkerEvent]:
    """Yield :class:`WorkerEvent` for each parseable line in *log_path*.

    With ``tail_bytes`` > 0, only the last *tail_bytes* of the file is read
    (after skipping a partial leading line). Use this for cheap polling of
    live, long-running assignments.
    """
    p = Path(log_path)
    if not p.exists():
        return
    try:
        text = _read_tail(p, tail_bytes)
    except OSError:
        return
    yield from iter_events_from_text(text)


# ── Single-latest-turn extraction (#2048) ───────────────────────────────────
#
# The liveness auditor (coord/liveness_auditor.py) must see ONLY the single
# most recent assistant turn — never the transcript. These helpers pick that
# one turn's text (or, for a tool-only turn with no text block, a compact
# summary of which tools it called) out of a stream-json log.


def _turn_text_or_tool_summary(event: WorkerEvent) -> str:
    text = _assistant_text(event)
    if text:
        return text
    message = event.raw.get("message") or {}
    tool_names = [
        block.get("name")
        for block in _iter_content_blocks(message)
        if block.get("type") == "tool_use"
    ]
    tool_names = [t for t in tool_names if t]
    return f"[tool_use: {', '.join(tool_names)}]" if tool_names else ""


def latest_assistant_turn_text_from_text(text: str) -> str | None:
    """Return the most recent assistant turn's text (or tool-use summary)
    found in *text*, or ``None`` if the text contains no assistant turn at
    all. An empty string is a real, meaningful result (the last turn
    produced neither text nor a recognised tool call) and is distinct from
    ``None`` (no turn found to look at)."""
    found = False
    last_text = ""
    for event in iter_events_from_text(text):
        if event.type != "assistant":
            continue
        found = True
        last_text = _turn_text_or_tool_summary(event)
    return last_text if found else None


def latest_assistant_turn_text(
    log_path: str | Path, *, tail_bytes: int = 65536
) -> str | None:
    """File-backed counterpart to
    :func:`latest_assistant_turn_text_from_text` — reads only the tail of
    *log_path* (a full stream-json transcript can be multi-MB; the auditor
    only ever needs the last turn) and returns ``None`` for a missing file,
    read error, or a tail slice with no assistant turn in it."""
    p = Path(log_path)
    if not p.exists():
        return None
    try:
        text = _read_tail(p, tail_bytes)
    except OSError:
        return None
    return latest_assistant_turn_text_from_text(text)


def parse_log(log_path: str | Path, tail_bytes: int = 65536) -> WorkerSummary:
    """Parse a stream-json log file into a :class:`WorkerSummary`.

    For active assignments we only read the tail to stay cheap. The fields
    that come from the ``init`` event (session_id, model) and per-turn
    accumulations (cost, turns) are still useful even from a tail read,
    though session_id may be missing if the head of the log has rolled off.
    Callers that need a fully reliable summary should pass ``tail_bytes=0``.
    """
    summary = WorkerSummary()
    for event in iter_events(log_path, tail_bytes=tail_bytes):
        update_summary(summary, event)
    return summary


# ── Human-readable rendering ────────────────────────────────────────────────


def _truncate(text: str, n: int | None = 80) -> str:
    """Collapse *text* to one line, cutting it to *n* chars — or, with
    ``n=None``, keeping it in full (#2743: the closing turn of a session
    deserves the whole thing, not the 100-char mid-run clip)."""
    text = text.replace("\n", " ").strip()
    if n is None or len(text) <= n:
        return text
    return text[: n - 1] + "…"


def _format_duration(ms: int | None) -> str:
    if ms is None:
        return "?"
    seconds = ms / 1000.0
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {secs}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def render_event(
    event: WorkerEvent,
    *,
    turn_counter: list[int] | None = None,
    final: bool = False,
) -> str | None:
    """Render an event as a single human-readable line. Returns None to skip.

    *final* marks this assistant turn as the run's terminating one (#2743) —
    the 100-char mid-run truncation is right for progress lines but wrong
    for a session's closing summary, which is often the single most
    important thing it produced (e.g. a decomposition-chat's final report of
    what it filed/queued/linked, or a flag that it needs a customer
    round-trip). Callers that know the whole log (``render_log`` below, or a
    one-shot non-follow ``coord log`` read) can identify that turn and pass
    this through; callers only ever seeing an incremental slice (``coord log
    --follow``) leave it False rather than guess.
    """
    raw = event.raw

    if event.type == "system" and event.subtype == "init":
        model = raw.get("model") or (raw.get("config") or {}).get("model") or "?"
        sid = raw.get("session_id") or raw.get("id") or "?"
        return f"[init] model={model} session={sid}"

    if event.type == "init" and isinstance(raw.get("init"), dict):
        init_obj = raw["init"]
        model = init_obj.get("model") or "?"
        sid = raw.get("conversation_id") or "?"
        return f"[init] model={model} session={sid}"

    if event.type == "step_update" and isinstance(raw.get("step_update"), dict):
        su = raw["step_update"]
        step_type = su.get("step_type")
        state = su.get("state")
        if step_type == "tool" and state in ("DONE", "ERROR"):
            tool_info = su.get("tool_info")
            tool_info = tool_info if isinstance(tool_info, dict) else {}
            name = su.get("tool_name") or tool_info.get("name") or "?"
            params = tool_info.get("parameters")
            params = params if isinstance(params, dict) else {}
            tag = " error" if state == "ERROR" else ""
            if name == "run_command":
                cmd = params.get("CommandLine") or params.get("command") or ""
                return f"[tool{tag}] {name}: {_truncate(str(cmd), 100)}"
            if name in ("edit_file", "write_file", "multi_replace_file_content", "sed_file"):
                fp = params.get("Path") or params.get("TargetFile") or "?"
                return f"[tool{tag}] {name}: {fp}"
            return f"[tool{tag}] {name}"
        if step_type == "agent_response" and state == "DONE":
            if turn_counter is not None:
                turn_counter[0] += 1
                n = turn_counter[0]
            else:
                n = 0
            text = su.get("text_delta")
            if isinstance(text, str) and text.strip():
                shown = _truncate(text.strip(), None if final else 100)
                return f"[assistant] Turn {n}: {shown!r}"
            return f"[assistant] Turn {n}"
        return None

    if event.type == "assistant":
        if turn_counter is not None:
            turn_counter[0] += 1
            n = turn_counter[0]
        else:
            n = 0
        text = _assistant_text(event)
        # If this assistant turn is purely a tool call, the text block may
        # be empty — render a placeholder so the timeline still ticks.
        if text:
            shown = _truncate(text, None if final else 100)
            return f"[assistant] Turn {n}: {shown!r}"
        # Try to summarise the tool calls.
        message = raw.get("message") or {}
        tool_names = [
            block.get("name")
            for block in _iter_content_blocks(message)
            if block.get("type") == "tool_use"
        ]
        tool_names = [t for t in tool_names if t]
        if tool_names:
            return f"[assistant] Turn {n}: tool_use={','.join(tool_names)}"
        return f"[assistant] Turn {n}"

    if event.type == "tool_use":
        name = _tool_name_from_event(event) or "?"
        # Case-insensitive: claude's tool names are `Bash`/`Edit`/`Write`/
        # `NotebookEdit`; opencode's equivalents are lowercase (#2315). The
        # original casing from *name* is kept in the rendered line either
        # way — only the branch dispatch is case-insensitive.
        name_lower = name.lower()
        if name_lower == "bash":
            cmd = _bash_command_from_event(event) or ""
            return f"[tool] {name}: {_truncate(cmd, 100)}"
        if name_lower in ("edit", "write", "notebookedit"):
            fp = _file_path_from_event(event)
            return f"[tool] {name}: {fp or '?'}"
        return f"[tool] {name}"

    if event.type == "tool_result":
        # Tool results are usually noisy — keep a compact form.
        tool_use_id = raw.get("tool_use_id") or "?"
        is_error = raw.get("is_error")
        tag = " error" if is_error else ""
        return f"[tool_result{tag}] {tool_use_id}"

    if event.type == "step_finish":
        # opencode's per-turn completion event (#2315) — claude has no
        # equivalent. `part.reason` is `"tool-calls"` for every turn but the
        # last one (which is always followed by another `step_start`);
        # anything else — `"stop"` (normal completion), `"length"` (ran out
        # of output budget mid-turn), `"error"`, or any other value — means
        # the run ended on THIS step, because opencode never emits a
        # terminal event of its own the way claude's `result` event above
        # does (see OpenCodeProvider.parse_log's docstring). So a
        # non-"tool-calls" reason also gets an appended `[result]` line —
        # the only place `coord log` ever prints a stop reason for an
        # opencode run. Cost/tokens here are this step's own figures (there
        # is no cumulative-total field anywhere in opencode's stream, so a
        # single event can't report a running total — see the same
        # docstring), which is still the diagnostic fact that matters: e.g.
        # `reason=length out=32000 $0.145` says outright that the model
        # spent its whole output budget on one turn and got cut off.
        part = raw.get("part")
        part = part if isinstance(part, dict) else {}
        # `reason_raw` (as opposed to `reason`, the display value with the
        # `?` placeholder substituted in) drives the terminality check below
        # — a genuinely absent/malformed reason must NOT be treated as
        # terminal just because the placeholder string happens to differ
        # from `"tool-calls"`.
        reason_raw = part.get("reason")
        reason_raw = reason_raw if isinstance(reason_raw, str) and reason_raw else None
        reason = reason_raw or "?"
        tokens = part.get("tokens")
        tokens = tokens if isinstance(tokens, dict) else {}
        out_tok = tokens.get("output")
        out_str = str(out_tok) if isinstance(out_tok, int) else "?"
        cost = part.get("cost")
        cost_str = f"${float(cost):.3f}" if isinstance(cost, (int, float)) else "$?"
        line = f"[step_finish] reason={reason} out={out_str} {cost_str}"
        if reason_raw is not None and reason_raw != "tool-calls":
            line += f"\n[result] stop={reason_raw}, {cost_str}"
        return line

    if event.type == "rate_limit_event":
        status, resets = _rate_limit_info(raw)
        return f"[rate_limit] status={status or '?'} resets_at={resets if resets is not None else '?'}"

    if event.type == "result":
        if isinstance(raw.get("result"), dict):
            res = raw["result"]
            dur_s = res.get("duration_seconds")
            dur = _format_duration(
                int(round(float(dur_s) * 1000))
                if isinstance(dur_s, (int, float))
                else None
            )
            turns = res.get("num_turns") if res.get("num_turns") is not None else "?"
            stop = (
                res.get("finished_reason")
                or (str(res.get("status")).lower() if res.get("status") else "?")
            )
            return f"[result] completed in {dur}, {turns} turns, $0.00, stop={stop}"
        cost = raw.get("total_cost_usd") or raw.get("cost_usd") or 0.0
        stop = raw.get("stop_reason") or raw.get("subtype") or "?"
        turns = raw.get("num_turns") or "?"
        dur = _format_duration(raw.get("duration_ms"))
        return (
            f"[result] completed in {dur}, {turns} turns, "
            f"${float(cost):.2f}, stop={stop}"
        )

    # Anything else: render type/subtype only — keep one line.
    if event.subtype:
        return f"[{event.type}] {event.subtype}"
    return f"[{event.type}]"


def render_log(log_path: str | Path) -> Iterable[str]:
    """Yield rendered lines for every event in *log_path*.

    Unlike per-line streaming callers, this walks the whole file up front,
    so it knows which assistant turn (if any) is the last one — that turn is
    rendered in full rather than truncated to 100 chars (#2743).
    """
    events = list(iter_events(log_path))
    last_assistant_idx = None
    for idx, event in enumerate(events):
        if event.type == "assistant":
            last_assistant_idx = idx

    turn_counter = [0]
    for idx, event in enumerate(events):
        line = render_event(
            event, turn_counter=turn_counter, final=(idx == last_assistant_idx)
        )
        if line is not None:
            yield line


def format_important_event(event: WorkerEvent) -> str | None:
    """Format an event for ``coord watch`` output.

    Returns a human-readable string if the event is *important* (i.e. worth
    showing in filtered live output), or ``None`` to skip it.
    """
    raw = event.raw

    if event.type == "system" and event.subtype == "init":
        model = raw.get("model") or (raw.get("config") or {}).get("model") or "unknown"
        session = str(raw.get("session_id") or raw.get("id") or "?")[:8]
        return f"[init] {model} session {session}"

    if event.type == "init" and isinstance(raw.get("init"), dict):
        model = raw["init"].get("model") or "unknown"
        session = str(raw.get("conversation_id") or "?")[:8]
        return f"[init] {model} session {session}"

    if event.type == "rate_limit_event":
        status, resets = _rate_limit_info(raw)
        # Only surface throttled events — `allowed` is the healthy, common
        # case (fires on essentially every run) and must stay silent.
        if _is_rate_limit_throttled(status):
            return f"[rate_limit] {status}, resets at {resets if resets is not None else '?'}"
        return None

    if event.type == "result":
        if isinstance(raw.get("result"), dict):
            res = raw["result"]
            dur = float(res.get("duration_seconds") or 0)
            turns = res.get("num_turns") or 0
            status = str(res.get("status") or "")
            is_err = status.upper() in ("ERROR", "CANCELED")
            stop = res.get("finished_reason") or (status.lower() if status else "?")
            mins, secs = divmod(int(dur), 60)
            result_status = "failed" if is_err else "completed"
            base = (
                f"[result] {result_status} in {mins}m {secs}s, {turns} turns, "
                f"$0.00, stop={stop}"
            )
            denials = res.get("denied_actions") or []
            denial_lines: list[str] = []
            if isinstance(denials, list):
                for d in denials:
                    if isinstance(d, dict):
                        label = d.get("display_name") or d.get("action") or str(d)
                        denial_lines.append(f"[denied] {label}")
                    elif isinstance(d, str):
                        denial_lines.append(f"[denied] {d}")
            if denial_lines:
                return base + "\n" + "\n".join(denial_lines)
            return base
        dur = (raw.get("duration_ms") or 0) / 1000
        turns = raw.get("num_turns") or 0
        cost = raw.get("total_cost_usd") or raw.get("cost_usd") or 0
        stop = raw.get("stop_reason") or raw.get("subtype") or "?"
        is_err = raw.get("is_error", False)
        mins, secs = divmod(int(dur), 60)
        result_status = "failed" if is_err else "completed"
        base = f"[result] {result_status} in {mins}m {secs}s, {turns} turns, ${float(cost):.2f}, stop={stop}"
        # Surface permission denials attached to the result event
        denials = raw.get("permission_denials") or []
        denial_lines: list[str] = []
        if isinstance(denials, list):
            for d in denials:
                if isinstance(d, str):
                    denial_lines.append(f"[denied] {d}")
                elif isinstance(d, dict):
                    label = (
                        d.get("tool_name")
                        or d.get("tool")
                        or d.get("name")
                        or d.get("reason")
                        or str(d)
                    )
                    reason = d.get("reason") or d.get("message") or ""
                    if reason:
                        denial_lines.append(f"[denied] {label}: {reason}")
                    else:
                        denial_lines.append(f"[denied] {label}")
        if denial_lines:
            return base + "\n" + "\n".join(denial_lines)
        return base

    if event.type == "assistant":
        # Scan text blocks for STUCK: signal
        message = raw.get("message") or {}
        content = message.get("content") or []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text") or ""
                    if "STUCK:" in text:
                        stuck_line = next(
                            (ln for ln in text.split("\n") if "STUCK:" in ln),
                            text[:200],
                        )
                        return f"[stuck] {stuck_line.strip()}"
        return None

    return None


# ── Anomaly detection ──────────────────────────────────────────────────────


def detect_anomalies(log_path: str | Path, *, tail_bytes: int = 65536) -> list[str]:
    """Scan a stream-json log for anomaly patterns. Returns warning strings."""
    warnings: list[str] = []
    summary = WorkerSummary()
    bash_cmds: list[str] = []
    saw_commit = False

    for event in iter_events(log_path, tail_bytes=tail_bytes):
        update_summary(summary, event)
        cmd = _bash_command_from_event(event)
        if cmd:
            bash_cmds.append(cmd)
            # A `git commit` command (with or without flags) breaks the
            # "many turns, no commit" pattern.
            if cmd.lstrip().startswith("git commit"):
                saw_commit = True

    # Repeated identical bash invocations.
    if bash_cmds:
        counts = Counter(bash_cmds)
        for cmd, n in counts.items():
            if n >= 3:
                warnings.append(
                    f"bash command repeated {n}x: {_truncate(cmd, 60)}"
                )

    # Rate-limit hit anywhere in the log.
    if summary.rate_limited:
        resets = summary.rate_limit_resets_at
        warnings.append(
            f"rate limited (resets at {resets})" if resets else "rate limited"
        )

    # Permission denials in the final result.
    if summary.permission_denials:
        joined = ", ".join(summary.permission_denials[:5])
        warnings.append(f"permission denials: {joined}")

    # Many turns without a commit — possible runaway / lost worker.
    if summary.num_turns >= 15 and not saw_commit:
        warnings.append(
            f"{summary.num_turns} turns without a git commit"
        )

    return warnings
