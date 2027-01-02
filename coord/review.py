"""Adversarial code review — dispatch an independent reviewer when a worker finishes.

When `reviews.auto_dispatch` is enabled in `coordinator.yml`, completion of a
"work" assignment triggers a fresh `claude -p` session on a *different* machine
that reads the diff, runs tests, and posts a `gh pr review`. The reviewer has
zero shared context with the worker — that's the whole point.

Public entry points:

- `pick_reviewer_machine(...)`  — choose an idle machine different from the
  worker, with a single-machine fallback.
- `repo_focus_lines(...)`       — #3112: the `### Repo-specific focus` block
  for a repo's `reviews.repo_overrides`. Shared with `coord.dispatch.dispatch`
  so the worker's briefing and the reviewer's briefing are graded/shown the
  exact same rule text, and can never drift apart.
- `diff_missing_shared_scenario(...)`, `shared_scenario_focus_lines(...)` —
  #3489: opt-in per-repo rule (`reviews.require_shared_scenario`) — a
  behaviour-changing diff in an opted-in repo must add/extend a shared,
  backend-neutral scenario (or Tier-2 smoke-spec step), not only a
  single-backend test. Same free/non-blocking-nudge shape as
  `diff_missing_test_coverage` below; inert for a repo that hasn't opted in.
- `build_review_briefing(...)`  — assemble the reviewer's prompt from the
  repo's CLAUDE.md, the generic checklist, any repo-specific overrides
  (`repo_focus_lines`), and the worker's own claims (completion summary +
  commit messages, #3112).
- `dispatch_review(...)`        — full path: find/open PR, pick reviewer,
  build briefing, send to agent server, add a review `Assignment` to the
  board. Called from reconcile when a work assignment transitions to done.
- `dispatch_pending_pr_opens(...)` — #2844: open a PR the instant a work leg
  pushes its branch, rather than waiting for `dispatch_review` to do it once
  the Test/smoke leg finishes — lets the `pull_request` CI run overlap smoke
  and review instead of being serialised after both.
- `reuse_check_focus_lines(...)`, `count_reuse_findings(...)` — #4174: opt-out
  per-repo rule (`reviews.reuse_check`, default on) instructing the reviewer
  to flag new code that duplicates an existing helper/module, and a prose
  scan that counts how many findings used the instructed "duplicates X at
  file:line" phrasing, for the `reuse=` count in the review verdict marker.
- `diff_is_native_visible(...)`, `native_evidence_comment_bodies(...)`,
  `native_evidence_capture_present(...)` — #4287: fold a #4286 native-
  evidence capture into the reviewer's prompt as context for a native-
  visible diff, and MANDATORY `request-changes` (via the shared #3180
  `_mechanical_mandatory_verdict` short-circuit) when one's missing.

Why a separate module: the work-dispatch path (`coord/dispatch.py`) is shaped
around `Proposal` objects from the brain. Reviews are triggered by completion
events on the board and target an existing PR, so they share little of that
plumbing — keeping them apart avoids twisting both shapes.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import os
import re
import time
import uuid
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx

if TYPE_CHECKING:
    from coord.models import TrancheRow

from coord import github_ops
from coord.claim import review_covers, review_covers_head
# #4179: the single spelling of a sealed-amendment-apply commit's subject —
# `acceptance_apply_amendment` is the only writer of a commit starting with
# this; this module only ever reads it (see the SEALED_PATH_AUTHOR_TYPES
# branch of `build_review_briefing` below). One shared constant instead of
# a second copy of the same literal that could silently drift from it.
from coord.commands.acceptance import SEALED_AMENDMENT_APPLY_COMMIT_SUBJECT_PREFIX
from coord.config import Config, ReviewsConfig
from coord.dispatch import AGENT_PORT, ASSIGN_POST_TIMEOUT_SECS
from coord.prereview_gate import GateResult, run_prereview_gate
from coord.models import (
    CLOSES_ISSUE_TYPES,
    SEALED_PATH_AUTHOR_TYPES,
    WORK_LIKE_TYPES,
    Assignment,
    Board,
    IssueResolution,
    Machine,
    Repo,
    coordinator_owned_docs,
    parse_issue_resolution,
    path_is_sealed_entry,
    trust_issue_closed_for,
)
from coord.refine_chat import MAX_CLAUDE_MD_CHARS

log = logging.getLogger(__name__)

# #3112 fix-review: the "Worker's own claims" section embeds full commit
# messages (headline + body), not just the headline — a repo-override rule
# that requires a specific *statement* (e.g. vimcode's "state the test was
# observed RED") is typically made in a commit body, not its first line.
# These two caps mirror the clamping every other embed in this module
# already does (MAX_CLAUDE_MD_CHARS, github_ops.truncate_diff_text) so a
# long-lived branch with many fix-review round trips can't blow up every
# future review's prompt with an unbounded number/size of commit messages.
MAX_COMMIT_MESSAGES = 20
MAX_COMMIT_MESSAGE_CHARS = 1000


# ── Review output parsing ────────────────────────────────────────────────────

@dataclass
class ReviewFindings:
    """Structured review output extracted from a reviewer worker log."""
    verdict: str  # "approve" or "request-changes"
    body: str
    # #3502: the reviewer's own `ISSUE_RESOLUTION:` judgment, parsed out of
    # `body` with the exact same marker `coord.models.parse_issue_resolution`
    # also reads off a worker's `completion_summary` — one parser, two
    # callers, so the two can never disagree about what the marker means.
    # Defaults to "resolved" (unset) when the reviewer didn't emit one,
    # mirroring every other verdict marker's absent-means-default posture.
    issue_resolution: IssueResolution = field(default_factory=IssueResolution)


# Matches the structured block the reviewer is instructed to emit at end of session.
# Allows optional leading/trailing whitespace and tolerates both LF and CRLF.
# Accepts canonical verdicts (approve / request-changes) and short aliases
# (PASS → approve, FAIL → request-changes) for workers that use the shorter form.
#
# The `REVIEW_BODY:` marker is OPTIONAL (#608): reviewers commonly emit the
# verdict line followed directly by Markdown findings and `END_REVIEW`, omitting
# the `REVIEW_BODY:` header. When it's absent the body is everything between the
# verdict line and `END_REVIEW`. `END_REVIEW` stays the required terminator, so a
# stray "REVIEW_VERDICT:" in prose (with no terminator) still won't match.
#
# Markdown decoration around the markers is TOLERATED (#1346): reviewers write
# prose, and a non-trivial fraction of them emit the block as Markdown —
# `**REVIEW_VERDICT: request-changes**` / `**REVIEW_BODY:**` / `## END_REVIEW`,
# or bold only the value (`REVIEW_VERDICT: **approve**`). The original pattern
# required the verdict token to be followed by nothing but whitespace and a
# newline, so a single pair of trailing asterisks made a complete, correct
# review with a valid `END_REVIEW` terminator parse as "no review at all" — the
# verdict was then silently dropped on every consumer of this regex (the #606
# transcript-floor, `notify`, the auto-loop) and the operator was left with a
# blank verdict prompt. `_MD` absorbs emphasis/code-span/heading punctuation and
# surrounding whitespace on either side of each marker; `END_REVIEW` remains the
# required terminator, so the tolerance does not widen what counts as a review.
_MD = r"[*_`#\s]*"
_REVIEW_BLOCK_RE = re.compile(
    rf"REVIEW_VERDICT:{_MD}(approve|request-changes|pass|fail){_MD}[\r\n]+"
    rf"(?:{_MD}REVIEW_BODY:{_MD}[\r\n]+)?(.*?)[\r\n]*{_MD}END_REVIEW",
    re.DOTALL | re.IGNORECASE,
)

# Map short-form aliases to the canonical verdicts understood by post_pr_review.
_VERDICT_ALIASES: dict[str, str] = {
    "pass": "approve",
    "fail": "request-changes",
}


# ── #1348: strict-parse failure diagnostic ──────────────────────────────────
#
# When `_parse_review_text` / `parse_review_from_log` returns None, the caller
# cannot distinguish "text contains no review" from "text HAS a review marker
# but the strict parser rejected it" (e.g. bolded **REVIEW_VERDICT:** from the
# #1346 incident — a 6.2 KB request-changes review was silently dropped because
# the trailing `**` made the verdict group fail to match `_REVIEW_BLOCK_RE`).
#
# `detect_unparsed_review_marker` is a DIAGNOSTIC ONLY.  It MUST NOT be wired
# into `_parse_review_text` / `parse_review_from_log`, and MUST NOT be used to
# auto-record a verdict.  `END_REVIEW` remains the required terminator for a
# legitimate strict parse.  Call it only AFTER the strict parse has already
# returned `None` and the calling floor has confirmed attribution.
#
# #1348 round 3: `_parse_review_text` now also runs
# `_decode_transcript_for_diagnostic` before matching `_REVIEW_BLOCK_RE` (see
# below) — the NDJSON DECODE is shared between the strict parser and this
# diagnostic, because a stream-json log's JSON-escaped newlines defeat
# `[\r\n]+` regardless of which regex runs against it.  Sharing the decode is
# NOT the same as wiring the diagnostic's loose marker detection
# (`_REVIEW_MARKER_DETECT_RE`, which has no `END_REVIEW` requirement) into the
# strict path — that restraint above is unchanged.  `_REVIEW_BLOCK_RE` and its
# mandatory `END_REVIEW` terminator are exactly as strict as before; a
# malformed block (e.g. bolded `**REVIEW_VERDICT:**`, the #1346 shape) still
# fails `_parse_review_text` and must go through this diagnostic, same as
# always.

# Detect a REVIEW_VERDICT: line even when `_REVIEW_BLOCK_RE` cannot extract
# a clean block.  Captures everything on the marker line so the verdict word
# can be extracted after stripping Markdown decorators (e.g. "request-changes**"
# → "request-changes").  No word-boundary constraint before REVIEW_VERDICT: so
# this also fires on bolded lines like "**REVIEW_VERDICT: request-changes**".
_REVIEW_MARKER_DETECT_RE = re.compile(
    r"REVIEW_VERDICT:[^\S\r\n]*([^\r\n]*)",  # [^\S\r\n]* = horizontal whitespace only
    re.IGNORECASE,
)

#: Cap on the excerpt captured by :func:`detect_unparsed_review_marker`.  A few
#: KB is enough to show the operator the malformed block; transcripts can be
#: multi-MB and we must not hold the whole thing.
_DIAGNOSTIC_EXCERPT_MAX: int = 4096


@dataclass
class UnparsedReviewMarker:
    """Diagnostic returned when a transcript contains a ``REVIEW_VERDICT:``
    marker that the strict parser rejected (#1348).

    A strict-parse failure on a transcript that clearly contains a review must
    be loud, not silent — the operator cannot distinguish "reviewer forgot
    ``END_REVIEW``" from "there is nothing to recover" when both paths return
    ``None``.  This carries the raw excerpt and detected verdict word so the
    coordinator surface can:

    * Warn the operator with a greppable ``log.warning`` naming the host and
      transcript path.
    * Print output clearly distinct from "no verdict reported" — two different
      failures, two different fixes, and they must not look the same.
    * Seed the editor with the recovered excerpt so the operator edits /
      confirms what the reviewer wrote rather than typing from scratch.
    * Default the verdict prompt to the detected word when it is canonical.

    Attributes:
        verdict_word: Lowercased, Markdown-stripped word from the
            ``REVIEW_VERDICT:`` line, or ``None`` when the line was blank.
            When it matches a canonical verdict (``approve`` /
            ``request-changes``) or a known alias (``pass`` → approve,
            ``fail`` → request-changes) the operator prompt defaults to it
            instead of ``[s]kip``.
        excerpt: Bounded slice starting from the ``REVIEW_VERDICT:`` line,
            capped at :data:`_DIAGNOSTIC_EXCERPT_MAX` chars.  For stream-json
            logs this is the DECODED assistant text (real newlines, no JSON
            scaffolding) — see :func:`_decode_transcript_for_diagnostic`.
            Passed to ``_collect_review_body_via_editor`` as ``pre_body`` so
            the operator edits the real review text.
        transcript_path: Filesystem path of the transcript scanned.  For the
            remote-ssh path this is the path **on the remote host** (useful in
            a ``ssh <host> cat <path>`` hint).  ``None`` when unknown.
        host: SSH hostname the transcript was fetched from, or ``None`` for a
            local transcript.
    """

    verdict_word: str | None
    excerpt: str
    transcript_path: str | None = None
    host: str | None = None


def _decode_transcript_for_diagnostic(text: str) -> str | None:
    """Best-effort NDJSON (stream-json) decode of *text*, for #1348 round 2.

    ``claude -p --output-format stream-json`` (and Claude Code's own session
    transcripts under ``~/.claude/projects/``) emit one JSON object per line.
    Any real newline inside an assistant message's text is therefore stored
    on disk as the two-character escape ``\\n``, not a ``0x0A`` byte — valid
    JSON, but useless to a regex that anchors on ``[\\r\\n]``. Worse, line 1 of
    every agent log is a non-JSON ``# agent=... argv=...`` comment that embeds
    the reviewer's own ``--system-prompt`` argument verbatim (also
    newline-escaped onto one physical line by ``agent.py``'s
    ``.replace("\\n", "\\\\n")``) — and that system prompt CONTAINS the literal
    ``REVIEW_VERDICT: approve\\nREVIEW_BODY:\\n<your full review text in
    markdown>\\nEND_REVIEW`` template the reviewer is instructed to fill in.
    A one-shot ``text.replace("\\\\n", "\\n")`` over the whole raw log would
    turn that template into something that matches — and since it comes
    first in the file, a plain ``.search()`` would find it before the real
    verdict emitted later by the assistant.

    This decodes *text* using the same machinery as the strict parser
    (:func:`parse_event` / ``_assistant_text`` in :mod:`coord.worker_events`):
    only lines that parse as a JSON object contribute anything at all, and
    only ``"assistant"``-typed events contribute text — the non-JSON
    argv/header comment line (and any ``"system"``/``"user"`` event that
    might otherwise echo the system-prompt template back) is silently
    skipped, never concatenated into the decoded text. Returns the assistant
    texts joined by real ``"\\n"``, in emission order — or ``None`` when
    *text* contains no NDJSON at all (e.g. an old-format plain-text log, or
    plain prose in a test fixture), so the caller falls back to treating
    *text* as-is.

    #1348 round 3: this is now shared by :func:`_parse_review_text` (the
    STRICT parser) as well as :func:`detect_unparsed_review_marker` (the
    loose diagnostic) — see the comment above `detect_unparsed_review_marker`
    for why sharing the decode does not loosen the strict grammar.
    `parse_review_from_log`'s ``is_stream_json`` branch already ran
    individual lines through `parse_event`/`_assistant_text`, but its
    plain-text fallback branch (taken whenever `is_stream_json`'s
    first-non-comment-line heuristic misses, even on a log that IS valid
    NDJSON) handed the strict regex raw, undecoded text — silently dropping
    well-formed verdicts whose newlines were still JSON-escaped on disk.

    #1710 inventory: kept as a direct ``coord.worker_events`` import, not
    routed through ``provider.parse_log()``. This decodes the generic
    Anthropic-Messages-API ``type: "assistant"`` / ``message.content``
    envelope — a wire-format detail any Agent-SDK-shaped backend can share —
    not claude-*business* semantics, and ``Provider``/``WorkerSummary`` have
    no equivalent "raw assistant text" primitive to route through (adding
    one would mean a new abstract ``Provider`` method, touching every
    concrete provider including ``opencode.py`` — out of scope here). See
    ``tests/test_provider_seam.py::TestReviewExtractionForASecondProvider``
    for a second-provider log that this already decodes correctly today.
    """
    from coord.worker_events import _assistant_text, parse_event  # noqa: PLC0415

    texts: list[str] = []
    saw_json = False
    for line in text.splitlines():
        event = parse_event(line)
        if event is None:
            continue
        saw_json = True
        if event.type == "assistant":
            t = _assistant_text(event)
            if t:
                texts.append(t)
    if not saw_json:
        return None
    return "\n".join(texts)


def detect_unparsed_review_marker(
    text: str,
    *,
    transcript_path: str | None = None,
    host: str | None = None,
) -> UnparsedReviewMarker | None:
    """Return diagnostic info when *text* contains a ``REVIEW_VERDICT:`` marker
    that the strict parser would reject (#1348).

    **Diagnostic only — never a parser.**  Must be called AFTER
    :func:`parse_review_from_log` has returned ``None``.  Never wire this into
    :func:`_parse_review_text` / :func:`parse_review_from_log`, and never use
    its return value to auto-record a verdict.  ``END_REVIEW`` is still the
    required terminator for a legitimate strict parse.

    *text* is decoded via :func:`_decode_transcript_for_diagnostic` before any
    matching happens (#1348 round 2) — callers pass the RAW file/transcript
    content, which for a stream-json log has every real newline inside the
    assistant's text escaped as ``\\n`` (two characters), not ``0x0A``; the
    strict-parser regexes below would never match that unless it's decoded
    first, same as the strict parser itself does via
    ``parse_event``/``_assistant_text``. When *text* isn't NDJSON at all (old
    plain-text logs) it's matched as-is, unchanged from before.

    Returns ``None`` when:

    * No ``REVIEW_VERDICT:`` marker is present — *text* is genuinely not a
      review; no false positives.
    * The strict parse actually SUCCEEDED — a defensive guard so a caller that
      forgets the "call after strict-parse" contract never double-reports.

    Otherwise returns an :class:`UnparsedReviewMarker` with a bounded excerpt
    (capped at :data:`_DIAGNOSTIC_EXCERPT_MAX` chars from the marker line) and
    the detected verdict word with Markdown decorators stripped.
    """
    decoded = _decode_transcript_for_diagnostic(text)
    search_text = text if decoded is None else decoded

    matches = list(_REVIEW_MARKER_DETECT_RE.finditer(search_text))
    if not matches:
        return None
    # Guard: strict parse succeeded on the SAME (decoded) text → return None,
    # never double-report (#1348).
    if _REVIEW_BLOCK_RE.search(search_text):
        return None
    # Take the LAST match, not the first (#1348 round 2). Decoding already
    # excludes the non-JSON argv/header comment line that embeds the
    # reviewer's own system-prompt TEMPLATE (see
    # _decode_transcript_for_diagnostic), but this also protects the
    # plain-text fallback path (decoded is None) where that template text
    # could still precede the real verdict in the raw log, and it mirrors
    # `_parse_review_text`'s own `matches[-1]`: a reviewer that second-guesses
    # itself mid-session emits the real verdict last.
    m = matches[-1]
    # Extract and normalize the verdict word.  Strip common Markdown decorators
    # (*_`#) so e.g. "**request-changes**" normalises to "request-changes".
    raw_line = m.group(1).strip()
    clean_word = re.sub(r"[*_`#]+", "", raw_line).strip().lower()
    verdict_word = clean_word if clean_word else None
    # Bounded excerpt: start at the beginning of the REVIEW_VERDICT: line,
    # capture up to _DIAGNOSTIC_EXCERPT_MAX chars so the operator can see
    # the full verdict block without holding the whole (possibly multi-MB) log.
    line_start = search_text.rfind("\n", 0, m.start()) + 1  # +1 skips the \n itself
    start = line_start
    end = min(len(search_text), start + _DIAGNOSTIC_EXCERPT_MAX)
    excerpt = search_text[start:end]
    return UnparsedReviewMarker(
        verdict_word=verdict_word,
        excerpt=excerpt,
        transcript_path=transcript_path,
        host=host,
    )


# ── #1956 ask 3: END_REVIEW present, REVIEW_VERDICT absent entirely ─────────
#
# quadraui#533's live incident: the reviewer wrote a complete, thorough
# review and ended with `END_REVIEW`, but never wrote `REVIEW_VERDICT:`
# ANYWHERE — grepping the raw log found the string exactly once, inside the
# briefing's own instructions, never in an assistant message. That is a
# DIFFERENT failure signature from #1348's "marker present but malformed"
# (e.g. a bolded `**REVIEW_VERDICT:**`): here the model followed the *tail*
# of the required format while dropping the *header* that carries the data
# entirely, rather than attempting the header and getting the syntax wrong.
# `detect_unparsed_review_marker` cannot see this case at all — it only
# fires when a `REVIEW_VERDICT:` marker exists to detect.

@dataclass
class EndReviewWithoutVerdict:
    """Diagnostic returned when *text* has an ``END_REVIEW`` terminator but
    NO ``REVIEW_VERDICT:`` marker anywhere (#1956 ask 3).

    Distinguishing this from a crashed/truncated session (which never
    reaches ``END_REVIEW`` at all — nothing to recover) matters
    operationally: a session that wrote ``END_REVIEW`` almost certainly
    reached a real verdict, it just never printed the machine-readable
    header for it. The verdict is very likely recoverable from ``excerpt``
    (the prose immediately before ``END_REVIEW``) by an operator reading it
    and re-running ``coord report-result --assignment <id> --verdict
    <approve|request-changes> --verdict-source recovered --verdict-reason
    "..." --body-file <extracted-review.md>``.

    **Diagnostic only — never a parser, same contract as
    :func:`detect_unparsed_review_marker`.** MUST NOT be used to
    auto-record a verdict, and must only be called AFTER
    :func:`parse_review_from_log` / :func:`_parse_review_text` has already
    returned ``None`` for this same text.
    """

    excerpt: str
    transcript_path: str | None = None
    host: str | None = None


_END_REVIEW_DETECT_RE = re.compile(rf"{_MD}END_REVIEW{_MD}", re.IGNORECASE)


def detect_end_review_without_verdict(
    text: str,
    *,
    transcript_path: str | None = None,
    host: str | None = None,
) -> EndReviewWithoutVerdict | None:
    """Return diagnostic info when *text* has ``END_REVIEW`` but no
    ``REVIEW_VERDICT:`` marker at all (#1956 ask 3).

    *text* is decoded via :func:`_decode_transcript_for_diagnostic` first,
    exactly like the strict parser and :func:`detect_unparsed_review_marker`
    — see that function's docstring for why (stream-json newline-escaping,
    and excluding the non-JSON argv/header comment line whose embedded
    system-prompt TEMPLATE would otherwise spuriously contain both markers).

    Returns ``None`` when:

    * No ``END_REVIEW`` terminator is present at all — this is NOT the
      #1956 signature; a session that never reached ``END_REVIEW`` more
      likely crashed or was truncated, a different failure with a different
      (probably unrecoverable) remedy.
    * A ``REVIEW_VERDICT:`` marker IS present somewhere, even a malformed
      one — that is :func:`detect_unparsed_review_marker`'s territory: the
      header was ATTEMPTED (and rejected), not omitted entirely. The two
      diagnostics are mutually exclusive by construction.
    * The strict parse actually SUCCEEDED on this same text — defensive
      guard mirroring :func:`detect_unparsed_review_marker`, so a caller
      that forgets the "call after strict-parse" contract never
      double-reports.

    The excerpt is the text immediately BEFORE the LAST ``END_REVIEW`` line
    (a reviewer that second-guesses itself mid-session writes the real one
    last — same convention as :func:`_parse_review_text`'s ``matches[-1]``),
    capped at :data:`_DIAGNOSTIC_EXCERPT_MAX` chars — there's no
    ``REVIEW_VERDICT:``/``REVIEW_BODY:`` line to anchor on instead, since by
    definition neither exists in *text*.
    """
    decoded = _decode_transcript_for_diagnostic(text)
    search_text = text if decoded is None else decoded

    if _REVIEW_MARKER_DETECT_RE.search(search_text):
        return None  # a REVIEW_VERDICT: marker exists — different diagnostic
    matches = list(_END_REVIEW_DETECT_RE.finditer(search_text))
    if not matches:
        return None
    if _REVIEW_BLOCK_RE.search(search_text):
        return None  # strict parse actually succeeded — never double-report

    m = matches[-1]
    end = m.start()
    start = max(0, end - _DIAGNOSTIC_EXCERPT_MAX)
    excerpt = search_text[start:end].strip()
    return EndReviewWithoutVerdict(
        excerpt=excerpt,
        transcript_path=transcript_path,
        host=host,
    )


# ── #248: machine-readable review header ────────────────────────────────────
#
# When the coordinator posts a review comment back to GitHub it prepends a
# short HTML comment carrying the verdict in machine-readable form.  The
# header is invisible to humans on the PR but lets the TUI render a verdict
# badge and lets the coordinator session check the verdict without reading
# the full prose body (which can be several KB).
#
# Format:
#     <!-- coord:review verdict=request-changes blocking=2 nonblocking=5 \
#          nits=2 reviewer=elitebook assignment=144ffa027a31 -->
#
# `verdict` is always present.  Counts are best-effort: when the prose
# body uses recognisable section headings, the coordinator counts items
# under each; when it can't, those tokens are omitted (parser tolerates
# missing tokens).
_REVIEW_HEADER_RE = re.compile(
    r"<!--\s*coord:review\s+([^>]+?)\s*-->",
    re.IGNORECASE,
)

# Maps human section-heading keywords (case-insensitive) to the count
# category they belong to.  The heuristic walks the prose body, splits
# on markdown headings, and bucketises bullet-list items under each.
_SECTION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "blocking": ("blocking", "required change", "must fix", "must-fix",
                 "changes required"),
    "nonblocking": ("non-blocking", "non blocking", "concerns",
                    "should fix", "should-fix", "observations"),
    "nits": ("nits", "nit:", "polish", "minor", "style"),
}

# Check buckets in order of keyword specificity so that "Non-blocking
# concerns" doesn't accidentally match the `blocking` bucket first.
_ORDERED_BUCKETS: tuple[str, ...] = ("nonblocking", "nits", "blocking")

# Phrases that make an otherwise-prose line in a *blocking* section readable
# as "the reviewer explicitly raised nothing here" (#1456).  Only consulted
# for short lines — a long paragraph is prose the bullet counter cannot see,
# and therefore evidence that the section is NOT confirmed empty.
_NO_FINDINGS_PHRASES: tuple[str, ...] = (
    "none", "n/a", "nothing", "no blocking", "no issues", "no required",
    "no must-fix", "no must fix", "all clear",
)
_NO_FINDINGS_MAX_LEN = 60


def format_review_header(
    *,
    verdict: str,
    reviewer_machine: str | None = None,
    assignment_id: str | None = None,
    blocking: int | None = None,
    nonblocking: int | None = None,
    nits: int | None = None,
    reuse: int | None = None,
) -> str:
    """Build the HTML-comment header that machines parse.

    `verdict` is required; everything else is optional and only emitted
    when provided.  Returns a single line (no trailing newline).

    `reuse` (#4174) is the `count_reuse_findings` count for this review's
    body — how many of its findings were reuse-check findings, regardless
    of which section they landed in — so `coord fleet stats` can track the
    rate over time. Optional and additive: omitting it changes nothing for
    an existing caller.
    """
    parts = [f"verdict={verdict}"]
    if blocking is not None:
        parts.append(f"blocking={blocking}")
    if nonblocking is not None:
        parts.append(f"nonblocking={nonblocking}")
    if nits is not None:
        parts.append(f"nits={nits}")
    if reuse is not None:
        parts.append(f"reuse={reuse}")
    if reviewer_machine:
        parts.append(f"reviewer={reviewer_machine}")
    if assignment_id:
        parts.append(f"assignment={assignment_id}")
    return f"<!-- coord:review {' '.join(parts)} -->"


def parse_review_header(body: str) -> dict[str, str | int] | None:
    """Extract the coord:review header from *body*, or ``None`` when missing.

    Numeric tokens (``blocking``, ``nonblocking``, ``nits``, ``reuse``) are
    returned as ``int``; everything else stays a ``str``.  Tolerates extra
    whitespace and unknown tokens.
    """
    m = _REVIEW_HEADER_RE.search(body)
    if not m:
        return None
    out: dict[str, str | int] = {}
    for token in m.group(1).split():
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        key = key.lower()
        if key in ("blocking", "nonblocking", "nits", "reuse"):
            try:
                out[key] = int(value)
            except ValueError:
                continue
        else:
            out[key] = value
    return out if "verdict" in out else None


_BULLET_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\S")


def _bucket_for_heading(heading_line: str) -> str | None:
    """Map a markdown heading line to a `_SECTION_KEYWORDS` bucket, or None."""
    heading_text = heading_line.lstrip("#").strip().lower()
    for bucket in _ORDERED_BUCKETS:
        if any(kw in heading_text for kw in _SECTION_KEYWORDS[bucket]):
            return bucket
    return None


def _iter_review_sections(body: str) -> Iterator[tuple[str | None, list[str]]]:
    """Yield ``(bucket, lines)`` for each markdown section of *body*.

    *bucket* is the `_SECTION_KEYWORDS` bucket the section's heading maps to,
    or ``None`` for the preamble (text before the first heading) and for
    headings that match no keyword.  *lines* are the right-stripped lines
    under that heading, up to the next heading.

    Shared by `estimate_review_counts` (which counts bullets) and
    `blocking_findings_confirmed_absent` (which inspects prose), so the two
    can never disagree about where a section starts and ends (#1456).
    """
    current: str | None = None
    lines: list[str] = []
    for raw in body.splitlines():
        line = raw.rstrip()
        if line.startswith("#"):
            yield current, lines
            current = _bucket_for_heading(line)
            lines = []
            continue
        lines.append(line)
    yield current, lines


def estimate_review_counts(
    body: str,
) -> tuple[int | None, int | None, int | None]:
    """Best-effort count of (blocking, nonblocking, nits) bullets in *body*.

    Walks markdown sections.  A section is recognised when its heading
    contains one of `_SECTION_KEYWORDS`; counts are the number of `- ` /
    `* ` / `1. ` bullets directly under that section (until the next
    heading).  Returns ``(None, None, None)`` when no recognised
    sections appear — the heuristic refuses to guess.

    **``None`` means "could not determine", never "zero" (#1456).**  A caller
    that conflates the two turns a heuristic miss into a positive claim that
    the reviewer raised nothing — which is how a `request-changes` verdict got
    silently rewritten to `approve` on #1445.  Callers deciding *anything*
    about whether blocking findings exist must go through
    `blocking_findings_confirmed_absent`, not compare these values themselves.
    """
    counts: dict[str, int | None] = {"blocking": None, "nonblocking": None, "nits": None}
    for bucket, lines in _iter_review_sections(body):
        if bucket is None:
            continue
        # Initialise the count for this bucket so it shows as 0 (not None)
        # even when the section is empty.
        counts[bucket] = (counts[bucket] or 0) + sum(
            1 for line in lines if _BULLET_RE.match(line)
        )
    return counts["blocking"], counts["nonblocking"], counts["nits"]


def _is_no_findings_line(text: str) -> bool:
    """True when *text* reads as an explicit "nothing here" marker.

    Deliberately narrow: only short lines qualify, so a real finding written
    as prose ("No error path is handled when the worktree leaks, so …") is
    never mistaken for an empty section.
    """
    stripped = text.strip(" \t*_`~>-–—.:!()[]")
    if not stripped:
        return True
    if len(stripped) > _NO_FINDINGS_MAX_LEN:
        return False
    low = stripped.lower()
    return any(phrase in low for phrase in _NO_FINDINGS_PHRASES)


# A SELF-reported `coord:review` marker (#3838) — distinct from the one
# `coord/notify.py:_attach_review_header` prepends when POSTING a review
# comment to GitHub.  That GitHub-side marker is built *after* this gate has
# already run, derived from `estimate_review_counts` on the same body it
# would be backing up, and never makes it back into `findings.body` — so it
# cannot be used as independent evidence here (#3838 review).
#
# This one is different: the reviewer is asked to write it *itself*, as the
# literal first line of `REVIEW_BODY:`, before any other prose.  Untrusted
# free text (a reviewer quoting this exact format while discussing
# `review.py`/`notify.py`, or a PR diff pasted into the body) cannot forge
# it, because trust requires BOTH:
#
#   1. Position: it must be the very first non-blank line of the body — not
#      "found anywhere", which is what made the #1456-class regression
#      possible (a quoted example inside a code fence or mid-prose would
#      match an unanchored search).
#   2. An `assignment=` token equal to the real assignment id of the review
#      being graded (`review.assignment_id` in `coord/auto_loop.py`) — a
#      value the reviewer only knows from its own `$COORD_ASSIGNMENT_ID`
#      and that prose discussing this file in the abstract has no way to
#      guess, since it is freshly generated per dispatch.
_SELF_REPORTED_MARKER_RE = re.compile(
    r"^\s*<!--\s*coord:review\s+([^>]+?)\s*-->\s*$",
    re.IGNORECASE,
)


def _parse_trusted_self_reported_marker(
    body: str, assignment_id: str | None,
) -> dict[str, str | int] | None:
    """Return the self-reported marker's tokens, or ``None`` if untrustworthy.

    See the module comment above `_SELF_REPORTED_MARKER_RE` for the two
    conditions (first line, matching `assignment=`) that make this
    unforgeable by untrusted prose — unlike `parse_review_header`, which
    this function deliberately does NOT use (that one searches anywhere in
    the body, which is the #3838 fail-open shape).
    """
    if not assignment_id:
        return None
    stripped = body.lstrip(" \t\r\n")
    if not stripped:
        return None
    first_line = stripped.splitlines()[0]
    m = _SELF_REPORTED_MARKER_RE.match(first_line)
    if not m:
        return None
    header: dict[str, str | int] = {}
    for token in m.group(1).split():
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        key = key.lower()
        if key in ("blocking", "nonblocking", "nits", "reuse"):
            try:
                header[key] = int(value)
            except ValueError:
                continue
        else:
            header[key] = value
    if "verdict" not in header:
        return None
    if header.get("assignment") != assignment_id:
        return None
    return header


# Count of bodies that fell through to the fail-closed branch of the #476
# gate — i.e. prose the heuristic could not parse into a blocking count,
# *and* no trustworthy self-reported marker to fall back on.  Each one burns
# a full extra fix+review round that a well-formed body would have avoided.
# Process-global, in-memory only: a measure of residual rate within one run,
# not a persisted metric — `coord doctor` and an audit script are each a
# separate short-lived process and would always read 0 here; the grep-able
# `log.info`/`log.warning` lines at the increment site are the durable
# record.  Incremented ONLY at the `coord/auto_loop.py` decision site (via
# `record_unparseable_treated_as_blocking`), never inside the pure
# `classify_blocking_evidence`/`blocking_findings_confirmed_absent`
# predicates — `scripts/audit_review_verdict_overrides.py` calls those same
# predicates over historical rows and must not inflate this count every time
# it runs (#3838 review).
_unparseable_treated_as_blocking_count = 0


def unparseable_treated_as_blocking_count() -> int:
    """Return how many times `record_unparseable_treated_as_blocking` has
    fired in this process.  Exposed for tests; see that function's docstring
    for why this is not cross-process visible.
    """
    return _unparseable_treated_as_blocking_count


def record_unparseable_treated_as_blocking(
    *, assignment_id: str | None = None, excerpt: str | None = None,
) -> None:
    """Record one review that fail-closed on an unparseable, unbacked body.

    Call this at most once per review *decision* — the real call site is
    `coord/auto_loop.py`'s #476 gate, exactly where `classify_blocking_evidence`
    says `fail_closed_unparseable=True`. Do not call it from
    `blocking_findings_confirmed_absent` / `classify_blocking_evidence`
    themselves (those are pure predicates reused by an audit script over
    historical, already-decided rows — calling this there would count one
    audit scan as N fresh fix cycles).

    Logs at `log.warning`, matching the override `log.warning` a few lines
    away in `auto_loop.py` — a downgrade-that-didn't-happen because the
    evidence was too weak is exactly as worth finding in a log as a
    downgrade that did.
    """
    global _unparseable_treated_as_blocking_count  # noqa: PLW0603
    _unparseable_treated_as_blocking_count += 1
    log.warning(
        "blocking_findings_confirmed_absent: prose unparseable and no "
        "trustworthy self-reported marker, treating as blocking "
        "(fail-closed) for review %r; excerpt=%r",
        assignment_id, excerpt,
    )


@dataclass(frozen=True)
class BlockingEvidence:
    """Result of `classify_blocking_evidence` — see that function."""

    confirmed_absent: bool
    # True only when `confirmed_absent` is False AND the reason is "prose
    # unparseable and no trustworthy marker" (vs. "prose parsed to a
    # genuine nonzero blocking count", which is not this gate's concern at
    # all and must never bump the unparseable counter).
    fail_closed_unparseable: bool


def _authoritative_counts_with_source(
    body: str, *, assignment_id: str | None = None,
) -> tuple[int | None, int | None, int | None, str]:
    """Return (blocking, nonblocking, nits, source) for *body*.

    The trustworthy self-reported ``<!-- coord:review ... -->`` marker
    (`_parse_trusted_self_reported_marker`) is the AUTHORITATIVE signal
    whenever it is present and carries a ``blocking=`` token — checked
    first, on every read, not only as a fallback once prose turns out to
    be unparseable (#3833). Prose (`estimate_review_counts`) is only a
    fallback for bodies that never got a trustworthy marker at all.

    ``source`` is ``"marker"`` or ``"prose"`` — callers use it to decide
    whether the extra "is this blocking section actually empty prose, not
    just zero-bulleted" sanity check still applies (it only makes sense for
    prose; a marker's ``blocking=0`` is the reviewer's own attestation,
    nothing to re-check against the body's prose).
    """
    marker = _parse_trusted_self_reported_marker(body, assignment_id)
    if marker is not None and "blocking" in marker:
        return (
            marker.get("blocking"),  # type: ignore[return-value]
            marker.get("nonblocking"),  # type: ignore[return-value]
            marker.get("nits"),  # type: ignore[return-value]
            "marker",
        )
    blocking, nonblocking, nits = estimate_review_counts(body)
    return blocking, nonblocking, nits, "prose"


def authoritative_review_counts(
    body: str, *, assignment_id: str | None = None,
) -> tuple[int | None, int | None, int | None]:
    """Return (blocking, nonblocking, nits) for *body*, marker-first.

    This is the one function callers wanting "how many blocking/nonblocking/
    nit findings does this review report" should call — it is what
    `classify_blocking_evidence` uses internally, so a caller logging these
    numbers alongside a `classify_blocking_evidence` decision (e.g.
    `coord/auto_loop.py`'s #476 override log/reason text) never disagrees
    with the gate that decision came from (#3833's "one question, one
    answer"). Prefer this over calling `estimate_review_counts` directly
    unless you specifically want the prose-only heuristic irrespective of
    any self-reported marker.
    """
    blocking, nonblocking, nits, _source = _authoritative_counts_with_source(
        body, assignment_id=assignment_id,
    )
    return blocking, nonblocking, nits


def classify_blocking_evidence(
    body: str, *, assignment_id: str | None = None,
) -> BlockingEvidence:
    """Classify the evidence *body* carries about its blocking section.

    This is the evidence standard for overriding a reviewer's verdict
    (#1456). It is deliberately *fail-closed*: everything the heuristic
    cannot read counts as "not confirmed absent", i.e. "assume the
    reviewer meant what it said".

    The reported ``blocking`` count comes from
    `_authoritative_counts_with_source`, which checks the trustworthy
    self-reported marker FIRST. But the marker is a backstop, not an
    override: it can only ever WIDEN confirmation beyond what prose alone
    would support when the body has no prose to contradict it (no
    recognisable "## Blocking" heading at all) — it can never overrule
    prose that is actually there. ``confirmed_absent`` is ``True`` only
    when the reported count is zero AND the body's own prose, if any
    blocking section is findable in it, does not disagree. Concretely:

    1. If ``blocking`` (marker-first) is ``None``, nothing is confirmed —
       fail-closed unparseable.
    2. If ``blocking`` is nonzero, nothing is confirmed — there is a
       reported finding, full stop.
    3. Otherwise ``blocking == 0``. Walk the body's own markdown sections
       (`_iter_review_sections`) looking for one that maps to the
       ``blocking`` bucket:

       a. No such heading at all: trust the zero count as-is (marker or
          prose — a marker-only body with no conventional headings is
          exactly the case the marker exists to cover).
       b. A heading is found: every line under it must read as an
          explicit "nothing here" marker (`_is_no_findings_line`) — a real
          bullet or substantive prose under "## Blocking" means the body
          disagrees with the reported zero, so `confirmed_absent` is
          ``False`` regardless of what the marker claimed. This is what
          keeps a reviewer-emitted `blocking=0` from overriding its own
          contradicting findings list (the #476 gate must stay fail-closed
          against disagreement, not just against silence).

    `fail_closed_unparseable` is ``True`` exactly when `confirmed_absent` is
    ``False`` because the reported count could not be determined at all —
    never when a genuine nonzero count or a prose disagreement is the
    reason, since neither of those is a parsing failure.
    """
    blocking, _nonblocking, _nits, source = _authoritative_counts_with_source(
        body, assignment_id=assignment_id,
    )
    if blocking is None:
        return BlockingEvidence(confirmed_absent=False, fail_closed_unparseable=True)
    if blocking != 0:
        return BlockingEvidence(confirmed_absent=False, fail_closed_unparseable=False)
    for bucket, lines in _iter_review_sections(body):
        if bucket != "blocking":
            continue
        for line in lines:
            if not _is_no_findings_line(line.strip()):
                return BlockingEvidence(confirmed_absent=False, fail_closed_unparseable=False)
    if source == "marker":
        log.info(
            "blocking_findings_confirmed_absent: trusting self-reported "
            "coord:review marker (blocking=0, assignment=%r)",
            assignment_id,
        )
    return BlockingEvidence(confirmed_absent=True, fail_closed_unparseable=False)


def blocking_findings_confirmed_absent(
    body: str, *, assignment_id: str | None = None,
) -> bool:
    """True only when *body* carries POSITIVE evidence of zero blocking findings.

    Thin wrapper around `classify_blocking_evidence` for callers that only
    need the yes/no decision (e.g. `scripts/audit_review_verdict_overrides.py`
    scanning historical rows) — see that function for the full evidence
    standard. Pure: never mutates `unparseable_treated_as_blocking_count`;
    see `record_unparseable_treated_as_blocking` for why that is a separate,
    call-site-only step.
    """
    return classify_blocking_evidence(body, assignment_id=assignment_id).confirmed_absent


def extract_blocking_section(body: str) -> str:
    """Return the verbatim text of *body*'s "## Blocking findings" section(s).

    Reuses the same section parser as `estimate_review_counts` /
    `blocking_findings_confirmed_absent` (#1456), so this can never disagree
    with them about where the blocking section starts and ends. Multiple
    headings that map to the `blocking` bucket are joined in document order.

    Returns "" when no blocking heading is found, or when the section reads
    as an explicit "none" marker (`_is_no_findings_line` on every line) —
    callers should not carry forward an empty section as if it were a real
    finding.

    #2466: replaces a blind `body[:240]` truncation that was silently
    dropping every blocking finding past the first sentence from the #603
    per-issue context digest — the mechanism meant to carry a review's
    findings forward into the next re-review round.
    """
    chunks: list[str] = []
    for bucket, lines in _iter_review_sections(body):
        if bucket != "blocking":
            continue
        text = "\n".join(lines).strip("\n")
        if text.strip():
            chunks.append(text)
    joined = "\n\n".join(chunks).strip()
    if not joined:
        return ""
    if all(_is_no_findings_line(line.strip()) for line in joined.splitlines() if line.strip()):
        return ""
    return joined


# ── Epic tranche convention (#4189) ─────────────────────────────────────────
# An epic/tracking issue can declare that part of its full scope is
# deliberately deferred to a later issue (e.g. "deletion half deferred to
# #4322") — CLAUDE.md's own `ISSUE_RESOLUTION: partial` allowance already
# recognises "a tranche the issue defines" as a legitimate narrow partial.
# Without surfacing that declaration to a reviewer scoped to ONE slice of the
# epic, the reviewer has no way to tell "the epic explicitly deferred this"
# apart from "the worker silently dropped scope" and would `request-changes`
# for the former exactly as it should for the latter.
_TRANCHE_CONVENTION_HEADING_RE = re.compile(
    r"^#{1,6}\s*tranche convention\s*$", re.IGNORECASE
)


def extract_tranche_convention(body: str) -> str | None:
    """Return the verbatim text of *body*'s ``## Tranche convention``
    section, or ``None`` when there's no such heading or the section is
    empty.

    *body* is expected to be a milestone/epic tracking issue's own body —
    callers resolve which issue that is (see
    :func:`_fetch_tranche_convention_note`); this function only parses
    whatever body it's handed. The heading match is exact (any ``#``-``##
    ######`` level, case-insensitive, no trailing text) — same discipline
    as every other section heading this repo parses
    (:data:`coord.milestone_order._HEADING_RE` et al.) — so a loosely
    worded aside that merely mentions a deferred issue number elsewhere in
    the body is never mistaken for a deliberate declaration.
    """
    if not body:
        return None
    collected: list[str] = []
    in_section = False
    for raw in body.splitlines():
        line = raw.rstrip()
        if line.lstrip().startswith("#"):
            if in_section:
                break
            in_section = bool(_TRANCHE_CONVENTION_HEADING_RE.match(line.strip()))
            continue
        if in_section:
            collected.append(line)
    text = "\n".join(collected).strip()
    return text or None


# ── Stable finding ids for a scoped re-review (#4187) ───────────────────────
# A scoped re-review responding to a fix round used to be handed the whole
# `## Blocking findings` section as one opaque blob of prose, so the
# re-reviewer's own response could only say "yes/no, the fix round addressed
# it" in equally unstructured prose — nothing a later gate could check
# mechanically. Each individual finding gets a short, CONTENT-DERIVED id
# (`finding_id`) instead: deterministic from the finding's own text, so the
# SAME finding gets the SAME id every time it's re-derived (minting it at
# briefing-build time and again at response-parsing time always agrees)
# without needing anywhere to persist an id-to-text mapping.
FINDING_ID_LEN = 6

_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+")


@dataclass(frozen=True)
class BlockingFinding:
    """One top-level item from a review's `## Blocking findings` section,
    with its stable `id` (see `finding_id`). `text` is the item's own text,
    bullet marker stripped, continuation/sub-bullet lines preserved verbatim
    with their original indentation.
    """

    id: str
    text: str


def finding_id(text: str) -> str:
    """Stable, content-derived id for one blocking-finding's text.

    Deterministic (same text ⇒ same id, always) and short enough to write
    inline as ``finding#<id>`` in a briefing/response without needing a
    lookup table anywhere — the id IS the hash, so a caller holding only the
    text (never an id it minted earlier) can still recognise which finding a
    re-reviewer is referring to.
    """
    normalized = " ".join(text.strip().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:FINDING_ID_LEN]


def parse_blocking_findings(body: str) -> list[BlockingFinding]:
    """Split *body*'s `## Blocking findings` section (`extract_blocking_section`)
    into individual top-level items, each given a stable `finding_id`.

    A line is a NEW item only when it starts a top-level bullet (`_BULLET_RE`
    matched with zero leading whitespace) — anything else (a continuation
    line, a nested sub-bullet) is folded into the item currently being
    collected. A section with no recognisable bullets at all (free prose, no
    `- `/`* `/`1. ` markers) is returned as a single item so it still gets an
    id rather than being silently dropped.

    Returns ``[]`` when `extract_blocking_section` finds nothing (including
    an explicit "none" section) — mirrors that function's own empty-means-
    empty contract.
    """
    section = extract_blocking_section(body)
    if not section:
        return []
    items: list[list[str]] = []
    for raw in section.splitlines():
        if raw.strip() and not raw[:1].isspace() and _BULLET_RE.match(raw):
            items.append([_BULLET_PREFIX_RE.sub("", raw, count=1).rstrip()])
        elif items:
            items[-1].append(raw.rstrip())
        else:
            # No top-level bullet seen yet — free prose; start the first
            # (and, until a real bullet appears, only) item with it.
            items.append([raw.rstrip()])
    findings: list[BlockingFinding] = []
    for lines in items:
        text = "\n".join(lines).strip("\n").strip()
        if not text:
            continue
        findings.append(BlockingFinding(id=finding_id(text), text=text))
    return findings


def format_findings_with_ids(findings: list[BlockingFinding]) -> str:
    """Render *findings* (`parse_blocking_findings`) as a bulleted list, each
    item prefixed with its `finding#<id>` tag — what a scoped re-review
    briefing shows instead of the opaque prose blob (#4187)."""
    rendered: list[str] = []
    for f in findings:
        lines = f.text.splitlines() or [""]
        first = f"- `finding#{f.id}`: {lines[0]}"
        # A continuation line that already carries its own leading
        # whitespace (a nested sub-bullet `parse_blocking_findings`
        # preserved verbatim from the original review body) is already
        # indented relative to the top-level bullet it came from — adding
        # another 2 spaces on top would double-indent it. Only flat prose
        # with no indentation of its own (e.g. a wrapped paragraph) needs
        # the 2-space nudge to render as part of this bullet.
        rest = [line if line[:1].isspace() else f"  {line}" for line in lines[1:]]
        rendered.append("\n".join([first, *rest]))
    return "\n".join(rendered)


@dataclass(frozen=True)
class ScopedRereviewClassification:
    """A scoped re-review's structured response to the prior round's
    id-tagged blocking findings (#4187) — parsed by
    `parse_scoped_rereview_classification`.

    `resolved_ids`/`unresolved_ids` cover the PRIOR findings only, keyed by
    `finding_id`. Every prior id not explicitly listed under `resolved:`
    counts as unresolved (fail-closed — see that function's docstring).
    A nonempty `unresolved_ids` on a round whose own verdict is `approve`
    is a contradiction (the round approved without confirming it resolved
    everything it was asked to) and, like `new_blocking_out_of_delta`,
    triggers `coord.merge_queue.out_of_delta_full_review_pending`'s
    full-review gate. `new_blocking_in_delta` and `new_blocking_out_of_delta`
    are freeform finding texts (no prior id — these are NEW), kept apart
    because only the latter triggers that same gate.
    """

    resolved_ids: frozenset[str]
    unresolved_ids: frozenset[str]
    new_blocking_in_delta: tuple[str, ...]
    new_blocking_out_of_delta: tuple[str, ...]


_RESOLVED_LINE_RE = re.compile(r"(?im)^[ \t]*resolved:[ \t]*(.*)$")
_UNRESOLVED_LINE_RE = re.compile(r"(?im)^[ \t]*unresolved:[ \t]*(.*)$")


def _split_finding_ids(text: str) -> frozenset[str]:
    """Parse a `resolved:`/`unresolved:` line's comma/whitespace-separated
    ``finding#<id>`` tokens into a set of bare ids.

    An explicit "nothing here" value (`_is_no_findings_line` — "none",
    "n/a", "(none)", ...) returns the empty set rather than minting a
    bogus id out of the punctuation: without this, a reviewer who
    legitimately writes ``unresolved: none`` would get a phantom id in
    `ScopedRereviewClassification.unresolved_ids` that matches no real
    prior finding but still reads as nonempty — exactly the "approved
    despite an unresolved id" condition `out_of_delta_full_review_pending`
    (`coord.merge_queue`) treats as a contradiction requiring a full
    review, firing on a response that was actually clean.
    """
    if _is_no_findings_line(text.strip()):
        return frozenset()
    out: set[str] = set()
    for tok in re.split(r"[,\s]+", text.strip()):
        cleaned = tok.strip().strip("`").strip()
        if cleaned.lower().startswith("finding#"):
            cleaned = cleaned[len("finding#"):]
        if cleaned:
            out.add(cleaned)
    return frozenset(out)


def _bullets_under_heading(body: str, heading_substr: str) -> tuple[str, ...]:
    """Bullet (or plain-text) lines under the first heading in *body* whose
    lowercased text contains *heading_substr*, up to the next heading of any
    level. An explicit "none" line (`_is_no_findings_line`) contributes
    nothing — mirrors `extract_blocking_section`'s own empty convention."""
    capturing = False
    collected: list[str] = []
    for raw in (body or "").splitlines():
        line = raw.rstrip()
        if line.lstrip().startswith("#"):
            if capturing:
                break
            capturing = heading_substr in line.lstrip("#").strip().lower()
            continue
        if not capturing:
            continue
        stripped = line.strip()
        if not stripped or _is_no_findings_line(stripped):
            continue
        collected.append(_BULLET_PREFIX_RE.sub("", line, count=1).strip())
    return tuple(collected)


def parse_scoped_rereview_classification(
    body: str, prior_ids: Iterable[str] = (),
) -> ScopedRereviewClassification:
    """Parse a scoped re-review's structured response to id-tagged prior
    findings (#4187) — the counterpart `build_scoped_review_briefing`'s
    fix-round path asks the reviewer to write.

    Fail-closed, matching every other verdict-evidence parser in this module
    (`classify_blocking_evidence`'s docstring): a prior id the response never
    mentions under `resolved:` is `unresolved`, never silently dropped —
    including when the response has no `resolved:`/`unresolved:` lines at
    all (an un-upgraded or malformed response carries every prior finding
    forward as still outstanding).
    """
    # `finditer`, not `search`: a reviewer who wraps a long id list across
    # two `resolved:`/`unresolved:` lines must have BOTH folded in, not
    # just the first match (#4187 review) — silently dropping the
    # remainder would still be fail-closed-safe (an id only ever falls OUT
    # of `resolved` that way, never falsely INTO it), but there's no
    # reason to lose real data when every match is free to fold together.
    resolved = frozenset().union(
        *(_split_finding_ids(m.group(1)) for m in _RESOLVED_LINE_RE.finditer(body or "")),
    )
    explicit_unresolved = frozenset().union(
        *(_split_finding_ids(m.group(1)) for m in _UNRESOLVED_LINE_RE.finditer(body or "")),
    )
    prior = frozenset(prior_ids)
    unresolved = explicit_unresolved | (prior - resolved)
    resolved = resolved - unresolved  # a conflicting id is never "resolved"
    new_in_delta = _bullets_under_heading(body or "", "new blocking findings (in delta)")
    # #4187 review: this heading's own text must NOT contain "blocking" —
    # `_bucket_for_heading` (used by `extract_blocking_section` and every
    # downstream consumer of it) maps any heading containing that substring
    # into the `blocking` bucket, which would make an out-of-delta finding
    # (deliberately non-blocking for THIS round) read as blocking to every
    # other reader. "non-blocking" matches the `nonblocking` bucket instead
    # (checked first in `_ORDERED_BUCKETS`), which is the correct bucket for
    # it.
    new_out_of_delta = _bullets_under_heading(
        body or "", "new non-blocking findings (out of delta)",
    )
    return ScopedRereviewClassification(
        resolved_ids=resolved,
        unresolved_ids=unresolved,
        new_blocking_in_delta=new_in_delta,
        new_blocking_out_of_delta=new_out_of_delta,
    )


def extract_nits_section(body: str) -> str:
    """Return the verbatim text of *body*'s advisory section(s) — anything
    that maps to the ``nits`` or ``nonblocking`` bucket of
    :func:`_iter_review_sections`.

    Both buckets are combined because this is what `process_review_
    completion`'s #476/#1456 gate treats as a single discardable unit
    (``nonblocking=X nits=Y`` together) once the blocking section is
    confirmed empty — #3835's Trigger A hands this text to a finisher leg
    as the actual work to apply, instead of just a count summary. Mirrors
    `extract_blocking_section`'s structure exactly; see that docstring for
    why both reuse `_iter_review_sections` rather than re-deriving section
    boundaries.

    Returns "" when neither heading is found, or when every matched line
    reads as an explicit "none" marker.
    """
    chunks: list[str] = []
    for bucket, lines in _iter_review_sections(body):
        if bucket not in ("nits", "nonblocking"):
            continue
        text = "\n".join(lines).strip("\n")
        if text.strip():
            chunks.append(text)
    joined = "\n\n".join(chunks).strip()
    if not joined:
        return ""
    if all(_is_no_findings_line(line.strip()) for line in joined.splitlines() if line.strip()):
        return ""
    return joined


# Default cap on `ProposedFix.diff_text` size for `classify_finding_nit_class`
# (#3833) — a line count, not a byte count, since diff lines are what a human
# (or the eventual finisher, #3832 C2) would actually be bounding "small" by.
# Chosen generously enough to admit a real one- or two-line code change plus
# its surrounding hunk context, while still excluding anything resembling a
# rewrite.
_NIT_CLASS_MAX_CHANGED_LINES = 40


@dataclass(frozen=True)
class ProposedFix:
    """A single finding's proposed fix — input to `classify_finding_nit_class`.

    Deliberately a thin, caller-supplied description rather than something
    inferred from `diff_text` alone: whether a change is "behavioral" or
    "touches a public API" is a judgment call for whoever is proposing the
    fix (a human reviewer today; the finisher itself, #3832 C2, eventually)
    to make explicitly. Guessing it from diff text with a regex would be
    exactly the kind of gate CLAUDE.md warns about — one whose failing
    branch nobody can actually trust fired for the right reason.

    `diff_text` is still read mechanically, for the two properties that
    genuinely are mechanical: how big the diff is, and which paths it
    touches (checked against `sealed_paths`).
    """

    diff_text: str
    behavioral: bool
    touches_public_api: bool


def _diff_changed_line_count(diff_text: str) -> int:
    """Count added+removed content lines in a unified diff.

    Excludes the `+++`/`---` file-header lines (which also start with `+`/
    `-`) so a diff touching one real line is counted as 1, not 2.
    """
    count = 0
    for line in diff_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+") or line.startswith("-"):
            count += 1
    return count


def classify_finding_nit_class(
    body: str,
    *,
    assignment_id: str | None = None,
    fix: ProposedFix | None = None,
    sealed_paths: list[str] | None = None,
    max_changed_lines: int = _NIT_CLASS_MAX_CHANGED_LINES,
) -> bool:
    """Is *body*'s review, plus (optionally) *fix*, "nit-class"?

    This is the gate a future finisher (#3832 C2, and "Trigger A" in C3)
    needs to decide whether it may autonomously apply a fix, rather than
    hand the review back for rework. It does NOT replace
    `classify_blocking_evidence` — it reuses it, so the two can never
    disagree about whether blocking findings are actually present (#3833's
    "one question, one answer"):

    - If `classify_blocking_evidence` cannot even confirm the body's
      evidence (`fail_closed_unparseable`), this is never nit-class —
      a body too malformed to trust is not a safe autonomous-fix target.
    - If a `fix` is supplied, it is ALWAYS graded on its own four
      properties below, regardless of what `classify_blocking_evidence`
      decided — a behavioral / public-API / sealed-path / oversized fix is
      not nit-class even when the review body itself reports zero blocking
      findings. A gate deciding whether an autonomous edit may land cannot
      let the subject of that edit exempt itself just because the *report*
      was clean; the fix still has to be graded. The four checks, ALL of
      which must hold:

      1. Non-behavioral (`not fix.behavioral`) — caller-attested, not
         inferred (see `ProposedFix`).
      2. Touches no public-API surface (`not fix.touches_public_api`) —
         same.
      3. Touches no sealed path, per `sealed_paths`
         (`AcceptanceConfig.sealed_paths()` upstream — this function takes
         the already-resolved list, matching every other sealed-path
         helper in this module).
      4. A bounded, nonempty diff: ``0 < changed_lines <= max_changed_lines``.
         An empty `diff_text` (no actual fix drafted yet) is never
         nit-class — there is nothing bounded about "no diff".
    - If no `fix` is supplied at all, nit-class status falls back to
      `evidence.confirmed_absent`: zero blocking findings and nothing to
      fix is trivially nit-class, while a real blocking finding with no
      proposed fix is never nit-class (nothing to evaluate).
    """
    evidence = classify_blocking_evidence(body, assignment_id=assignment_id)
    if evidence.fail_closed_unparseable:
        return False
    if fix is not None:
        if fix.behavioral or fix.touches_public_api:
            return False
        if sealed_paths and _diff_touched_sealed_paths(fix.diff_text, sealed_paths):
            return False
        changed = _diff_changed_line_count(fix.diff_text)
        return 0 < changed <= max_changed_lines
    return evidence.confirmed_absent


def _parse_review_text(text: str) -> ReviewFindings | None:
    """Extract the last ReviewFindings block from *text*, or None.

    *text* is decoded via :func:`_decode_transcript_for_diagnostic` before
    `_REVIEW_BLOCK_RE` runs (#1348 round 3): a `claude -p --output-format
    stream-json` log stores every real newline inside the assistant's review
    text as the literal two-character escape ``\\n`` on disk, which
    `_REVIEW_BLOCK_RE`'s ``[\\r\\n]+`` can never match unless it's decoded
    first — and `parse_review_from_log`'s plain-text fallback branch (taken
    whenever `is_stream_json`'s first-non-comment-line heuristic misses, even
    on a log that IS valid NDJSON) was handing this function raw, undecoded
    text, silently dropping well-formed verdicts. Decoding also drops the
    non-JSON `# argv=...` header line, whose embedded system-prompt template
    would otherwise be a spurious match — hence `matches[-1]` (last match),
    not `.search()`, same defense as `detect_unparsed_review_marker`. When
    *text* isn't NDJSON at all (plain-text log, or an already-decoded single
    assistant-message chunk from the stream-json per-event path below), the
    decode is a no-op and *text* is matched as-is — this does NOT loosen the
    grammar: `END_REVIEW` is still the mandatory terminator, and a malformed
    block (e.g. bolded markers) still fails here exactly as before.
    """
    decoded = _decode_transcript_for_diagnostic(text)
    search_text = text if decoded is None else decoded
    matches = list(_REVIEW_BLOCK_RE.finditer(search_text))
    if not matches:
        return None
    m = matches[-1]
    verdict_raw = m.group(1).lower().strip()
    # Normalize aliases: PASS → approve, FAIL → request-changes.
    verdict = _VERDICT_ALIASES.get(verdict_raw, verdict_raw)
    body = m.group(2).strip()
    if verdict not in ("approve", "request-changes"):
        return None
    return ReviewFindings(
        verdict=verdict, body=body, issue_resolution=parse_issue_resolution(body)
    )


def _parse_review_from_lines(
    lines: Iterable[str],
    *,
    stream_json: bool,
) -> ReviewFindings | None:
    """Shared core: extract review findings from log lines.

    `lines` may be any iterable of strings (file iterator, ``str.splitlines()``,
    ``httpx.Response.text.splitlines()``). Used by both `parse_review_from_log`
    (local file) and `parse_review_from_agent` (HTTP fetch).

    #1710 inventory: kept direct — see the identical note on
    ``_decode_transcript_for_diagnostic`` above. `stream_json` here is the
    generic "is this NDJSON at all" detection (`is_stream_json`'s
    first-non-comment-line heuristic), not a claude-specific check.
    """
    from coord.worker_events import _assistant_text, parse_event  # noqa: PLC0415

    if not stream_json:
        text = "\n".join(lines)
        return _parse_review_text(text)

    all_texts: list[str] = []
    for line in lines:
        event = parse_event(line.rstrip("\n"))
        if event is None:
            continue
        if event.type == "assistant":
            text = _assistant_text(event)
            if text:
                all_texts.append(text)
    # Search from the end — the reviewer emits the verdict last.
    for text in reversed(all_texts):
        findings = _parse_review_text(text)
        if findings is not None:
            return findings
    # Fallback: search the full concatenated text (handles multi-turn output).
    return _parse_review_text("\n".join(all_texts))


def parse_review_from_log(log_path: str | Path) -> ReviewFindings | None:
    """Parse review findings from a completed reviewer worker log.

    Handles both stream-json (``--output-format stream-json``) and plain-text
    log formats. Returns ``None`` if the file does not exist or contains no
    structured review output.

    #1710 inventory: ``is_stream_json`` here is a generic on-disk-shape sniff
    (does the first non-comment line start with ``{``?), not claude-specific
    parsing — kept direct rather than routed through a ``Provider``. See the
    note on ``_decode_transcript_for_diagnostic``.
    """
    from coord.worker_events import is_stream_json  # noqa: PLC0415

    p = Path(log_path)
    if not p.exists():
        return None

    if is_stream_json(p):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                return _parse_review_from_lines(f, stream_json=True)
        except OSError:
            return None
    else:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return _parse_review_from_lines(text.splitlines(), stream_json=False)


def parse_review_from_agent(
    host: str,
    assignment_id: str,
    port: int = 7433,
    timeout: float = 15.0,
) -> ReviewFindings | None:
    """Fetch a reviewer worker's log via the agent's ``/logs/<id>`` endpoint
    and parse the verdict.

    Use this instead of `parse_review_from_log` when the worker ran on a
    remote agent and the log file isn't on the coordinator's local
    filesystem. Returns ``None`` on network failure, empty log, or no
    structured review output.
    """
    import httpx  # noqa: PLC0415

    url = f"http://{host}:{port}/logs/{assignment_id}"
    try:
        resp = httpx.get(url, timeout=timeout)
        resp.raise_for_status()
        text = resp.text
    except (httpx.HTTPError, httpx.TimeoutException):
        return None
    if not text:
        return None
    lines = text.splitlines()
    # Detect format the same way `is_stream_json` does for files: the first
    # non-comment, non-blank line starts with `{`.
    stream_json = False
    for line in lines:
        stripped = line.strip()
        if not stripped or line.startswith("#"):
            continue
        stream_json = stripped.startswith("{")
        break
    return _parse_review_from_lines(lines, stream_json=stream_json)


def _review_findings_from_comments(
    comments: list[dict], assignment_id: str
) -> ReviewFindings | None:
    """Shared core of :func:`fetch_review_findings_from_github` and
    :func:`fetch_review_findings_from_github_many` — extracts *one*
    assignment's findings out of an already-fetched comment list, so a
    multi-round fold (:func:`coord.merge_queue._issue_resolution_for_entry`)
    can fetch the comment list ONCE and look up every round in it, instead
    of one full `gh` round trip per round (#3966).
    """
    from coord.comments import extract_findings_block  # noqa: PLC0415

    if not assignment_id:
        return None
    # Newest-first so a re-review's findings win over an earlier iteration's.
    for c in reversed(comments):
        hit = extract_findings_block(c.get("body", ""), assignment_id)
        if hit is not None:
            verdict, body = hit
            return ReviewFindings(
                verdict=verdict or "request-changes",
                body=body,
                issue_resolution=parse_issue_resolution(body),
            )
    return None


def fetch_review_findings_from_github(
    repo_github: str,
    issue_number: int,
    assignment_id: str,
) -> ReviewFindings | None:
    """Recover a review's findings from the GitHub message bus.

    Interactive (claude-pty) reviews don't produce a parseable log; their full
    body is instead posted to the issue under a `coord:review-findings` marker
    by `report-result --body-file` (via the issue_store seam).  This reads those
    comments back, so a fix worker on ANY machine can recover the findings even
    when the review ran elsewhere and isn't in the local DB — GitHub is the one
    store every machine already reaches.  Returns ``None`` on any failure.

    Routed through :func:`coord.github_ops.get_issue_comments` (#1483) rather
    than shelling out to ``gh`` directly — ``github_ops`` is the single ``gh``
    sink so a GitLab/bare-DB backend has one seam to sit beside.

    Fetches the comment list on every call — a caller recovering MULTIPLE
    assignments' findings off the same issue (e.g. folding a whole review
    chain) should use :func:`fetch_review_findings_from_github_many` instead,
    which does exactly one fetch for all of them.
    """
    import subprocess as _sp  # noqa: PLC0415

    from coord import github_ops  # noqa: PLC0415

    if not (repo_github and assignment_id):
        return None
    try:
        comments = github_ops.get_issue_comments(repo_github, issue_number)
    except (RuntimeError, _sp.TimeoutExpired, OSError, ValueError):
        return None
    return _review_findings_from_comments(comments, assignment_id)


def fetch_review_findings_from_github_many(
    repo_github: str,
    issue_number: int,
    assignment_ids: Iterable[str],
) -> dict[str, ReviewFindings]:
    """Batch form of :func:`fetch_review_findings_from_github` (#3966):
    one `gh` comment-list fetch covering every *assignment_ids* entry,
    instead of one fetch per entry — the cost a multi-round review-chain
    fold (:func:`coord.merge_queue._issue_resolution_for_entry`) would
    otherwise pay on every tick. Missing/unrecoverable entries are simply
    absent from the returned dict rather than raising.
    """
    import subprocess as _sp  # noqa: PLC0415

    from coord import github_ops  # noqa: PLC0415

    ids = [a for a in assignment_ids if a]
    if not (repo_github and ids):
        return {}
    try:
        comments = github_ops.get_issue_comments(repo_github, issue_number)
    except (RuntimeError, _sp.TimeoutExpired, OSError, ValueError):
        return {}
    result: dict[str, ReviewFindings] = {}
    for assignment_id in ids:
        findings = _review_findings_from_comments(comments, assignment_id)
        if findings is not None:
            result[assignment_id] = findings
    return result


# ── Test-gate verdict output parsing (#1351) ────────────────────────────────
#
# A human-attended Test (smoke) session had, before this, exactly ONE channel
# for its verdict to reach the board: the agent successfully running `coord
# test --passed|--fail` INSIDE the session. If `coord` wasn't on the
# session's PATH, the command errored, or the agent simply never got to it,
# the verdict was gone — no structured block, no transcript floor, no
# fallback. This is the same gap #651 closed for reviews (the
# ``REVIEW_VERDICT:``/``REVIEW_BODY:``/``END_REVIEW`` block, recovered by the
# #606 transcript-floor even when ``coord report-result`` never ran), applied
# to the Test gate: ``TEST_VERDICT: passed|failed`` / ``TEST_REASON:`` /
# ``END_TEST``, parsed exactly as tolerantly as ``_REVIEW_BLOCK_RE`` parses a
# review — Markdown decoration around the markers (bold, code-spans,
# headings) is absorbed by the same ``_MD`` pattern, for the same #1346
# reason: a reviewer/tester that bolds ``**TEST_VERDICT:**`` must not have an
# otherwise-complete, correctly-terminated block silently discarded.

@dataclass
class TestVerdictFindings:
    """Structured Test-gate verdict extracted from a smoke-session log."""
    __test__ = False  # not a pytest test class — the name just starts with "Test"
    verdict: str  # "passed" or "failed"
    reason: str


_TEST_BLOCK_RE = re.compile(
    rf"TEST_VERDICT:{_MD}(passed|failed|pass|fail){_MD}[\r\n]+"
    rf"(?:{_MD}TEST_REASON:{_MD}[\r\n]+)?(.*?)[\r\n]*{_MD}END_TEST",
    re.DOTALL | re.IGNORECASE,
)

# Map short-form aliases to the canonical verdicts, mirroring
# `_VERDICT_ALIASES` for the review block.
_TEST_VERDICT_ALIASES: dict[str, str] = {
    "pass": "passed",
    "fail": "failed",
}


def _parse_test_verdict_text(text: str) -> TestVerdictFindings | None:
    """Extract the last TestVerdictFindings block from *text*, or None.

    Mirrors :func:`_parse_review_text` exactly: *text* is decoded via
    :func:`_decode_transcript_for_diagnostic` first (a stream-json log stores
    every real newline inside the assistant's text as the two-character
    escape ``\\n``, which ``[\\r\\n]+`` can never match undecoded), and the
    LAST match wins (``matches[-1]``, not ``.search()``) so a tester that
    second-guesses itself mid-session has its final verdict win, and so the
    non-JSON argv/header comment line's embedded briefing template (which
    contains this exact block as an example — see ``_smoke_report_reminder``
    in ``coord/commands/dispatch_workers.py``) never wins over a real,
    later verdict.
    """
    decoded = _decode_transcript_for_diagnostic(text)
    search_text = text if decoded is None else decoded
    matches = list(_TEST_BLOCK_RE.finditer(search_text))
    if not matches:
        return None
    m = matches[-1]
    verdict_raw = m.group(1).lower().strip()
    verdict = _TEST_VERDICT_ALIASES.get(verdict_raw, verdict_raw)
    reason = m.group(2).strip()
    if verdict not in ("passed", "failed"):
        return None
    return TestVerdictFindings(verdict=verdict, reason=reason)


def _parse_test_verdict_from_lines(
    lines: Iterable[str],
    *,
    stream_json: bool,
) -> TestVerdictFindings | None:
    """Shared core: extract a Test-gate verdict from log lines.

    Mirrors :func:`_parse_review_from_lines` — used by both
    :func:`parse_test_verdict_from_log` (local file) and the remote
    transcript-floor's own file-fetch-then-parse path.
    """
    from coord.worker_events import _assistant_text, parse_event  # noqa: PLC0415

    if not stream_json:
        text = "\n".join(lines)
        return _parse_test_verdict_text(text)

    all_texts: list[str] = []
    for line in lines:
        event = parse_event(line.rstrip("\n"))
        if event is None:
            continue
        if event.type == "assistant":
            text = _assistant_text(event)
            if text:
                all_texts.append(text)
    # Search from the end — the tester emits the verdict last.
    for text in reversed(all_texts):
        findings = _parse_test_verdict_text(text)
        if findings is not None:
            return findings
    # Fallback: search the full concatenated text (handles multi-turn output).
    return _parse_test_verdict_text("\n".join(all_texts))


def parse_test_verdict_from_log(log_path: str | Path) -> TestVerdictFindings | None:
    """Parse a Test-gate verdict from a completed smoke-session log (#1351).

    Sibling to :func:`parse_review_from_log`: same stream-json/plain-text
    on-disk-shape detection, same tolerant grammar. Returns ``None`` if the
    file does not exist or contains no structured ``TEST_VERDICT:`` block.
    """
    from coord.worker_events import is_stream_json  # noqa: PLC0415

    p = Path(log_path)
    if not p.exists():
        return None

    if is_stream_json(p):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                return _parse_test_verdict_from_lines(f, stream_json=True)
        except OSError:
            return None
    else:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return _parse_test_verdict_from_lines(text.splitlines(), stream_json=False)


# ── Abandoned-background Test-stage legs (#3737) ────────────────────────────
#
# A Test-stage leg that ends its one-shot turn with the smoke command still
# running in the background — session terminated, no `SMOKE:`/
# `TEST_VERDICT:` marker printed — is an infra abort (the worker backgrounded
# a run past its own turn and never came back to report it), not a genuine
# "the suite won't speak". Left undetected it is indistinguishable from the
# latter and charges the same #2272 mute-leg retry budget, so two
# backgrounded legs in a row park a branch that was never actually silent.
#
# The signature is the worker's own hand-off sentence, which is always the
# LAST assistant turn of a session that ends this way (quadraui#1616: "Smoke
# suite is running in the background; I'll continue once the background
# watcher notifies me", "still running in the background, will continue
# when notified"). Scanning only the final turn — mirrors
# :func:`coord.worker_events.detect_usage_limit_kill`'s "last meaningful
# turn/line only" discipline — avoids false-positiving on a worker that
# merely discusses backgrounding mid-session before going on to print a
# real verdict later in the same transcript.
#
# Plain-text logs have no structured turn boundary to scan exactly, so
# `detect_abandoned_background_leg` approximates "the final turn" with the
# last `_ABANDONED_BACKGROUND_TAIL_LINES` non-blank, non-comment lines
# instead (below) — wide enough to hold a multi-sentence hand-off without
# reaching back far enough to catch an earlier, unrelated mention of
# backgrounding. Stream-json logs (the common case) use the real turn
# boundary via `coord.worker_events.latest_assistant_turn_text`.
#
# Deliberately narrow: this matches only the specific "running in the
# background ... continue/notify/watcher/wait" hand-off shape quadraui#1616
# actually produced, not every way a worker might phrase "I backgrounded
# this". A differently-worded hand-off falls through to the #2272 mute-leg
# accounting instead (an undercount, not a false positive) — acceptable
# because #2272 still eventually parks the row, just under the wrong cause
# text. Widen the pattern if a real transcript is seen phrasing this
# differently, rather than guessing at alternate phrasings up front.
_ABANDONED_BACKGROUND_RE = re.compile(
    r"\brunning\s+in\s+the\s+background\b[\s\S]{0,200}?"
    r"\b(?:continu\w*|notif\w*|watcher|wait\w*)\b",
    re.IGNORECASE,
)

_ABANDONED_BACKGROUND_TAIL_LINES = 40


def _is_abandoned_background_text(text: str | None) -> bool:
    """``True`` if *text* — one assistant turn's worth of prose, or an
    equivalent plain-text tail — is the hand-off a one-shot worker leaves
    when its session ends with the smoke command still running in the
    background rather than run to completion."""
    if not text:
        return False
    return bool(_ABANDONED_BACKGROUND_RE.search(text))


def detect_abandoned_background_leg(log_path: str | Path) -> bool:
    """#3737: did this completed Test-stage leg end its turn with the smoke
    command still running in the background, instead of to completion?

    Sibling to :func:`parse_test_verdict_from_log`: same stream-json/
    plain-text on-disk-shape detection (:func:`coord.worker_events.
    is_stream_json`), so the two can never disagree about which parser a
    given log needs. Returns ``False`` — never raises, never guesses "True"
    — when the file is missing or unreadable, so a detection failure falls
    through to the ordinary mute-leg accounting rather than silently
    forgiving a genuinely mute suite.
    """
    from coord.worker_events import (  # noqa: PLC0415
        is_stream_json,
        latest_assistant_turn_text,
    )

    p = Path(log_path)
    if not p.exists():
        return False

    if is_stream_json(p):
        return _is_abandoned_background_text(latest_assistant_turn_text(p))

    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    lines = [
        line for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    tail = "\n".join(lines[-_ABANDONED_BACKGROUND_TAIL_LINES:])
    return _is_abandoned_background_text(tail)


# #3676: cross-repo gaps are the coordinator's to file. A worker that hits a
# capability missing from another repo emits a `BLOCKED_ON_UPSTREAM: <repo>:
# <title>` marker in its final message (`coord.upstream_gaps`), and the
# coordinator files, links and blocks on the upstream issue itself. Reviewers
# had come to REQUIRE a prose draft of that issue in a `PENDING_*` tracking
# doc instead (vimcode#1869's blocking finding was the draft's absence) —
# a paid fix round of prose per gap plus a later manual filing. Shared by the
# reviewer system prompt and the per-review briefing so the two can't drift.
UPSTREAM_GAP_REVIEW_RULE = (
    "Cross-repo gaps (#3676): never request changes because a "
    "`PENDING_*` tracking doc (e.g. `docs/PENDING_QUADRAUI_ISSUES.md`) or "
    "any other prose draft of an upstream issue is missing or un-updated — "
    "such drafts are NOT required, whatever older repo docs say. A gap in "
    "another repo is reported with a `BLOCKED_ON_UPSTREAM: <repo>: <title>` "
    "marker in the worker's final message, and the coordinator files that "
    "upstream issue, links it, and blocks this issue's queue row on it. "
    "Judge whether the gap is real and the diff's handling of it is honest "
    "(e.g. `ISSUE_RESOLUTION: partial`, not `resolved`, when the gap leaves "
    "the issue unfixed) — a drafted or marker-reported gap never makes the "
    "issue `resolved` on its own."
)

# #3838: the #476 advisory-downgrade gate trusts a body it cannot parse into
# the three headings ONLY if this exact, position-anchored marker is present —
# never a marker merely quoted somewhere in prose, which a genuinely-blocking
# review could include while discussing this very file. Shared by the
# reviewer system prompt and both review briefings so the emitted marker and
# the parser in `_parse_trusted_self_reported_marker` can never drift apart.
SELF_REPORTED_MARKER_RULE = (
    "SELF-REPORTED MARKER (backstop, not a substitute for the three "
    "headings) — make the LITERAL FIRST LINE of REVIEW_BODY, before any "
    "other text, exactly: `<!-- coord:review verdict=<approve|"
    "request-changes> blocking=<N> nonblocking=<N> nits=<N> "
    "assignment=$COORD_ASSIGNMENT_ID -->` — substitute the real counts and "
    "the real value of your `$COORD_ASSIGNMENT_ID` environment variable, "
    "not the literal text `$COORD_ASSIGNMENT_ID`. This line is read ONLY "
    "when your prose body is otherwise unparseable; it is the one way such "
    "a body can still have its `blocking=0` trusted without costing a full "
    "extra fix+review round. The coordinator trusts it ONLY on that exact "
    "first line with an `assignment=` matching your real dispatch — on any "
    "other line, or missing, or mismatched, it is ignored and the body is "
    "treated as fully blocking. Always still write the three headings too."
)


REVIEWER_SYSTEM_PROMPT = """\
You are an independent code reviewer dispatched by the coordinator. \
Your job is to find problems — do NOT rubber-stamp.

Rules:
- You have a fresh session. You have NO context from the worker who wrote \
this code. Treat the diff as if you're reading it for the first time.
- You are NOT allowed to run any `gh` commands. The coordinator posts the \
review on your behalf after your session ends.
- DO NOT run the project's test suite, build, or any other command — a human \
reviewer reads the diff, they don't run the suite, and on some projects (e.g. \
headless GUI apps) running it hangs the session. You MAY read project files \
for context. Build/test validation is the separate pre-merge smoke gate's job.
- You are NOT allowed to push commits or modify the PR's code. You only \
review.

How to review:
1. Read the project's CLAUDE.md for project conventions.
2. Read the PR diff using `git diff` or the briefing instructions.
3. Check the diff against the review checklist in your briefing.
4. For each finding, cite the specific file:line and the rule it violates.
5. Before you end your session, record your verdict TWICE — belt and \
braces, neither step substitutes for the other:

   a. PRIMARY (do this FIRST, if you can): if the environment variable \
`COORD_ASSIGNMENT_ID` is set, write your full findings to a file and run:
      `coord report-result --assignment "$COORD_ASSIGNMENT_ID" --status done \
--verdict approve|request-changes --body-file <file>`
      This writes your verdict straight to the coordinator's board — the \
authoritative record. Check the command's output for a confirmation; if it \
errors, or `COORD_ASSIGNMENT_ID` is unset, or `coord` is not on your PATH, \
say so plainly and fall through to step b anyway — it is REQUIRED \
regardless.
   b. BACKUP (always do this too, even after a successful step a): at the \
END of your session, output your verdict in this exact format:

REVIEW_VERDICT: approve
REVIEW_BODY:
<your full review text in markdown>
END_REVIEW

Or for requesting changes:

REVIEW_VERDICT: request-changes
REVIEW_BODY:
<your full review text in markdown>
END_REVIEW

This printed block is the PATH-independent fallback recovered from your \
session transcript even when step a never ran or failed — it is REQUIRED \
every time, not just when `coord report-result` is unavailable.

Structure the markdown body with these three headings, in this order, ALWAYS \
all three even when a section is empty — write `None` under a heading with \
nothing in it, and write every finding as a `- ` bullet, never as a bare \
paragraph:

## Blocking findings
## Non-blocking concerns
## Nits

The coordinator reads these sections to decide whether a `request-changes` is \
a real must-fix or advisory-only. It is deliberately conservative: a body it \
cannot read is treated as blocking, so an omitted or prose-only \
`## Blocking findings` section costs a full extra fix+review round even when \
you raised nothing blocking. Put blocking findings ONLY under \
`## Blocking findings` — anything you would still merge over belongs in one of \
the other two sections.

A finding is blocking ONLY when the code is wrong, unsafe, or violates a \
project rule that affects runtime behavior. Process-only issues — commit \
message wording, comment phrasing, PR description, documentation formatting, \
test-naming conventions — are NEVER blocking. Put them under \
`## Non-blocking concerns` or `## Nits`. Each fix+review round costs real \
wall-clock time and money; do not burn a round on something that does not \
change what the code does.

FORMAT CONTRACT — the three marker lines (`REVIEW_VERDICT:`, \
`REVIEW_BODY:`, `END_REVIEW`) AND the three section headings above are \
parsed by machine. Each marker line must start at the beginning of its own \
line as literal plain text, with NO Markdown decoration: no `**bold**`, no \
backticks, no `#` heading marks, no list bullet. \
`**REVIEW_VERDICT: request-changes**` is WRONG; `REVIEW_VERDICT: \
request-changes` is right. The three headings must be written exactly as \
shown (`## Blocking findings`, `## Non-blocking concerns`, `## Nits`) — not \
renamed, reordered, merged, or demoted to prose. A `request-changes` whose \
body the coordinator cannot parse into these sections is treated as fully \
blocking by default, costing a full extra fix+review round even when you \
raised nothing blocking — getting the format right the first time is how \
you avoid that.

""" + SELF_REPORTED_MARKER_RULE + "\n" + """\

`END_REVIEW` is a HARD REQUIREMENT, not a formatting flourish: the coordinator \
only records a verdict when it sees that exact line, so a review that is \
otherwise complete and correct but stops one line early is discarded in its \
entirety — the same as if you had never reviewed at all. The LAST LINE of your \
LAST MESSAGE must be exactly `END_REVIEW` on its own line, with nothing after \
it. Do not stop as soon as your review prose feels finished; write the \
`END_REVIEW` line and then stop. Before you end your session, re-read your \
final message and confirm its last line is `END_REVIEW`.

If the diff is clean, approve — but be thorough first.
""" + "\n" + UPSTREAM_GAP_REVIEW_RULE


# ── Machine selection ───────────────────────────────────────────────────────

@dataclass
class ReviewerChoice:
    machine: Machine
    same_as_worker: bool
    rationale: str


# #697: how far past a row's OWN needs-attention threshold a `pending`/
# `running` row must sit before reviewer selection stops counting its machine
# as busy.  One hour of margin on top of a threshold that is itself measured
# in tens of minutes: comfortably longer than any reap path needs
# (`coord.reconcile._reconcile_no_agent_record` on the daemon's 30s tick,
# `coord.diagnose.sweep_dead_running_rows` on `coord-notify.timer`'s 5min
# cadence), so a row still counted busy here is one every reaper has already
# had many chances at.
STALE_BUSY_BUFFER_SECONDS = 3600.0

# The same horizon for rows whose type has NO wall-clock threshold at all —
# `PipelineConfig.attention_threshold_for` returns `inf` for the attended
# chat/troubleshoot/audit family (#1133).  Those are exactly the rows #697
# observed at 51h and 70h, so "never expires" is not an option here; a flat,
# deliberately generous day is.  A human really attending a chat session for
# a full day is far rarer than a tmux session that died without being reaped.
STALE_BUSY_INTERACTIVE_SECONDS = 24 * 3600.0


def _is_stale_busy_row(a: Assignment, config: Config, now: float) -> bool:
    """True when *a* is too old to still be believed as occupying its machine (#697).

    Reviewer selection's ``busy`` set used to count **every** ``pending``/
    ``running`` board row, which is how a zombie row broke dispatch in #697:
    rows whose worker had been dead for hours-to-days kept inflating the set,
    so real machines looked occupied and selection was pushed onto whatever
    candidate happened to look "free" — on #669 that was an *offline* machine,
    and the review could not be dispatched at all.

    This is deliberately **not** a liveness probe, and deliberately **not** a
    reap.  The reapers (``coord.reconcile._reconcile_no_agent_record``,
    ``coord.interactive.reap_stale_interactive_sessions``,
    ``coord.diagnose.sweep_dead_running_rows``) own the "is it actually dead?"
    question, they answer it with a positive disproof or a real tmux/agent
    probe, and they are the only things allowed to write a terminal status.
    Guessing from age alone would be #1870's mistake if it gated a *write*.

    Here it gates only a *ranking*, where being wrong is cheap and
    self-correcting in both directions:

    * Wrong about a genuinely-live row → its machine is ranked as idle and may
      receive the review.  That is the SAME outcome fallback 1
      ("different machine, currently busy — review will queue") already
      produces on a one-other-machine fleet, and a genuinely-saturated agent
      answers with a rejection that ``_ranked_reviewer_candidates`` already
      falls through on (#904).
    * Wrong about a dead row (age not yet reached) → status quo ante: the
      machine stays "busy" and merely ranks lower.

    A row with no ``dispatched_at`` is never stale — there is nothing to
    compute an age from, and this path never guesses, mirroring
    ``sweep_dead_running_rows``.
    """
    dispatched_at = getattr(a, "dispatched_at", None)
    if not dispatched_at:
        return False
    try:
        dispatched = float(dispatched_at)
    except (TypeError, ValueError):
        return False

    threshold = config.pipeline.attention_threshold_for(
        a.type or "work",
        provider_name=a.provider_name,
        review_of_assignment_id=a.review_of_assignment_id,
    )
    if threshold == float("inf"):
        horizon = STALE_BUSY_INTERACTIVE_SECONDS
    else:
        horizon = threshold + STALE_BUSY_BUFFER_SECONDS
    return (now - dispatched) > horizon


def busy_machine_names(
    board: Board,
    config: Config,
    *,
    now: float | None = None,
) -> set[str]:
    """Machines with at least one *believable* in-flight row (#697).

    The shared ``busy`` set for :func:`pick_reviewer_machine` and
    :func:`_ranked_reviewer_candidates` — a ``pending``/``running`` row whose
    age is past :func:`_is_stale_busy_row`'s horizon is presumed dead and no
    longer holds its machine down.  See that function for why an age-only
    heuristic is the right instrument *for a ranking* and the wrong one for a
    reap.
    """
    if now is None:
        now = time.time()
    return {
        a.machine_name
        for a in board.active
        if a.status in ("pending", "running")
        and not _is_stale_busy_row(a, config, now)
    }


def pick_reviewer_machine(
    worker_machine_name: str,
    repo_name: str,
    board: Board,
    config: Config,
    *,
    credential_fetcher=None,
) -> ReviewerChoice | None:
    """Pick a reviewer machine — different from the worker if possible.

    Independence comes from a fresh session with no shared context, not from
    physical machine separation, so a same-machine fallback still produces a
    useful review — but we warn the caller via `same_as_worker=True`.

    Returns None when no machine can handle this repo.

    #3599: the pause set here is the FULL `paused_set()` — cordon-inclusive,
    same as any new dispatch. #2240 (2026-08-14) used `follow_on_paused_set()`
    instead, on the theory that "a review is the tail of work that is
    already running, so a release cordon must not filter its host out" —
    but a review can itself produce a `request-changes` fix round, which
    produces another review, with no bound on the cycle. Observed
    2026-10-04: that bypass kept re-dispatching each round's review onto the
    very host the cordon was waiting to drain, so the host never reached
    zero active work and the roll never found its window. A cordoned host
    now routes exactly like a paused one: candidates fall through to any
    other configured machine, and if the whole fleet is cordoned this
    returns `None` — the entry waits rather than perpetually re-busying the
    host the cordon exists to drain. The #2741/#3336 deferral-pressure stall
    floor (`coord.release_cordon.plan_cordons`) is the backstop that bounds
    how long a wholly-cordoned fleet can leave a review waiting; this
    function no longer tries to solve that itself. Explicit pauses and quiet
    hours still apply, as before.

    #697: the ``busy`` set is :func:`busy_machine_names`, which drops
    ``pending``/``running`` rows too old to still be believed — a zombie row
    used to make a real machine look occupied indefinitely and push selection
    onto an offline "free" candidate.

    #3371: *credential_fetcher* is an optional ``(host: str) -> bool``
    callable — ``True`` means "still routable", same contract as
    :func:`dispatch_review`'s parameter of the same name. Unlike that
    function this is `None`-opts-out (no live probe at all) by default:
    this picker commits to a single machine with no fall-through loop to
    retry on rejection, so nothing calls it for a live dispatch today —
    :func:`dispatch_review` (via :func:`_ranked_reviewer_candidates`) is
    the enforced production path (#904's fall-through loop). Kept
    consistent here anyway so a future caller of this public function
    isn't silently missing the #3371 gate the wired path has.
    """
    from coord.machine_pause import paused_set
    paused = paused_set(config.machines)
    candidates = [
        m for m in config.machines
        if m.can_work_on(repo_name) and m.name not in paused
    ]
    if credential_fetcher is not None:
        candidates = [m for m in candidates if credential_fetcher(m.host)]
    if not candidates:
        return None

    busy = busy_machine_names(board, config)

    different = [
        m for m in candidates
        if m.name != worker_machine_name and m.name not in busy
    ]
    if different:
        return ReviewerChoice(
            machine=different[0],
            same_as_worker=False,
            rationale=(
                f"chose {different[0].name} — different machine from worker "
                f"({worker_machine_name})"
            ),
        )

    # Fallback 1: any different machine, even if busy.
    different_busy = [m for m in candidates if m.name != worker_machine_name]
    if different_busy:
        return ReviewerChoice(
            machine=different_busy[0],
            same_as_worker=False,
            rationale=(
                f"chose {different_busy[0].name} — different machine from "
                f"worker, currently busy (review will queue)"
            ),
        )

    # Fallback 2: same machine (only one available). Reduced independence.
    same = next((m for m in candidates if m.name == worker_machine_name), None)
    if same is None:
        return None
    return ReviewerChoice(
        machine=same,
        same_as_worker=True,
        rationale=(
            f"only {worker_machine_name} can handle {repo_name}; using same "
            f"machine — reviewer session is fresh but not on separate hardware"
        ),
    )


def _ranked_reviewer_candidates(
    worker_machine_name: str,
    repo_name: str,
    board: Board,
    config: Config,
) -> list[tuple[Machine, bool]]:
    """Return **all** candidate reviewer machines in priority order.

    Each element is ``(machine, same_as_worker)``.  Priority mirrors
    ``pick_reviewer_machine``:

    1. Different from the worker, currently **idle** — best independence, no
       queue delay.
    2. Different from the worker, currently **busy** — independence preserved;
       the review will queue on that agent.
    3. **Same** machine as the worker — last resort; fresh session but no
       hardware separation.

    Returns an empty list when no configured machine handles *repo_name*.
    Used by ``dispatch_review`` to iterate candidates instead of committing to
    a single pick, so a rejected agent (e.g. a 400 from config drift) can
    fall through to the next rather than silently failing (#904).

    #3599: cordon-aware, like ``pick_reviewer_machine`` above — the FULL
    `paused_set()`, not the #2240 `follow_on_paused_set()` this used to
    read. See that function's docstring for why: a review-leg cordon bypass
    that seemed terminal in 2026-08 turned out not to be, once a
    `request-changes` round can chain review -> fix -> review indefinitely,
    and the bypass kept re-landing each round on the host the cordon was
    draining.

    #697: shares :func:`busy_machine_names` with ``pick_reviewer_machine``, so
    tier 1 vs tier 2 here is decided on *believable* in-flight rows only.
    """
    from coord.machine_pause import paused_set  # noqa: PLC0415

    paused = paused_set(config.machines)
    candidates = [
        m for m in config.machines
        if m.can_work_on(repo_name) and m.name not in paused
    ]
    if not candidates:
        return []

    busy = busy_machine_names(board, config)

    result: list[tuple[Machine, bool]] = []
    for m in candidates:
        if m.name != worker_machine_name and m.name not in busy:
            result.append((m, False))   # different + idle
    for m in candidates:
        if m.name != worker_machine_name and m.name in busy:
            result.append((m, False))   # different + busy (will queue)
    for m in candidates:
        if m.name == worker_machine_name:
            result.append((m, True))    # same machine — last resort
    return result


# ── Briefing construction ───────────────────────────────────────────────────

def read_repo_claude_md(repo_path: Path) -> str | None:
    """Return the contents of CLAUDE.md at the repo root, or None.

    #2818: the review briefing no longer embeds this verbatim — see
    :func:`build_review_briefing`'s ``review_head_sha`` handling, which
    points the reviewer at ``git show <sha>:CLAUDE.md`` instead so the
    briefing stays cheap *and* pinned to the exact commit under review. This
    reader now only feeds the existence check (does this repo even have a
    CLAUDE.md?) and the fallback clamped-embed path for when no SHA is
    available.

    Public (no leading underscore) because #2462 reuses it from
    :mod:`coord.agent` — since worker dispatch switched to ``--bare``,
    Claude Code's own CLAUDE.md auto-discovery no longer runs for
    work-shaped legs, so ``default_worker_command`` embeds this the same
    defensive way the review briefing used to (that call site is unaffected
    by #2818 — a work leg has no ``review_head_sha`` equivalent to pin to).
    """
    candidate = repo_path / "CLAUDE.md"
    if not candidate.exists():
        return None
    try:
        return candidate.read_text()
    except OSError:
        return None


# #4008: the matching rule itself ("is this path covered by that declared
# prefix/file") lives once, in `coord.models.path_is_sealed_entry`, so this
# module's sealed-acceptance-path check and `coordinator_doc_overlap`'s
# coordinator-owned-doc check (used outside this module, at enqueue/briefing
# time) can never drift onto different answers for the same path. Aliased
# under the module-local name every call site here already uses.
_path_is_sealed = path_is_sealed_entry


def _sealed_to_sealed_rename_exemptions(
    diff_text: str, sealed_paths: list[str]
) -> set[str]:
    """Paths *diff_text* touches only as one side of a pure (100%-similarity)
    rename whose OTHER side is also sealed (#2896 review).

    Relocating a sealed slice from one declared-sealed location to another
    (e.g. ``tests/acceptance/ms-65/board_tabs_2282.rs`` ->
    ``tui/tests/acceptance/ms-65/board_tabs_2282.rs``, both covered by
    :meth:`coord.config.AcceptanceConfig.sealed_paths` once the driver's
    ``entrypoint:`` sibling dir is declared) is not tampering — content is
    byte-identical, confirmed by git itself
    (:func:`coord.github_ops.diff_pure_renames`), not merely claimed by the
    diff. A rename that moves sealed content somewhere UNSEALED, or brings
    unsealed content INTO the sealed tree, still trips the check on the
    unsealed side — this only exempts the narrow case where both endpoints
    were already part of the oracle. A content-changing edit at either path
    (no ``rename from``/``rename to`` + ``similarity index 100%`` in the
    diff) is never exempted, no matter how similar the paths look.
    """
    exempt: set[str] = set()
    for old, new in github_ops.diff_pure_renames(diff_text):
        old_sealed = any(_path_is_sealed(old, s) for s in sealed_paths)
        new_sealed = any(_path_is_sealed(new, s) for s in sealed_paths)
        if old_sealed and new_sealed:
            exempt.add(old)
            exempt.add(new)
    return exempt


def _diff_touched_sealed_paths(diff_text: str, sealed_paths: list[str]) -> list[str]:
    """Return the sealed path prefixes actually touched by *diff_text*.

    Cheap, dependency-free tamper detection (#944 sealing v1). Pure function,
    easy to test. #2896: excludes a path that's only present as one side of
    a sealed-to-sealed pure rename (see
    :func:`_sealed_to_sealed_rename_exemptions`) — everything else about the
    check, including the exact-match rule for a driver ``entrypoint:`` file
    that's genuinely edited rather than renamed, is unchanged.
    """
    exempt = _sealed_to_sealed_rename_exemptions(diff_text, sealed_paths)
    touched: set[str] = set()
    for c in github_ops.diff_file_paths(diff_text):
        if c in exempt:
            continue
        for sealed in sealed_paths:
            if _path_is_sealed(c, sealed):
                touched.add(sealed)
    return sorted(touched)


def _diff_paths_outside_sealed(diff_text: str, sealed_paths: list[str]) -> list[str]:
    """Return diff file paths that fall OUTSIDE every sealed prefix.

    #1175: for a ``type="test-author"``/``"mock-author"`` PR, writing under
    *sealed_paths* (``tests/acceptance/ms-NN/**`` plus, #1552, each driver's
    declared ``entrypoint:``) is the assignment's entire job, not a
    violation — the oracle-tamper rule inverts for these types, so the
    reviewer needs the paths touched OUTSIDE the sealed prefix instead of
    the ones inside it.
    """
    return sorted(
        p for p in github_ops.diff_file_paths(diff_text)
        if not any(_path_is_sealed(p, sealed) for sealed in sealed_paths)
    )


_DIFF_GIT_HEADER_RE = re.compile(r"^diff --git a/(.*) b/(.*)$")


def _diff_removed_content_lines(diff_text: str, path: str) -> list[str]:
    """Removed (``-``) content lines touching *path* in *diff_text* (#3509).

    Scoped to the ``diff --git`` block(s) whose ``a/``/``b/`` side names
    *path* exactly, so an unrelated file's deletions elsewhere in a
    multi-file diff never leak in — mirrors
    :func:`_sealed_to_sealed_rename_exemptions`'s per-block scoping, just
    walking line-by-line instead of regex-splitting the whole diff, since
    callers here want ordered content, not just a yes/no per sealed prefix.
    Excludes diff/hunk header noise (``--- a/X``, ``+++ b/X``, ``@@ ... @@``)
    — only a line starting with a single ``-`` is a real removed line.

    A wholly new file has no removed lines by construction: a ``+++
    b/path`` hunk against ``/dev/null`` is 100% ``+`` lines. A pure rename
    with no content change has none either (nothing in the renamed block is
    a ``-``/``+`` content line at all). So this returns ``[]`` for both —
    exactly the cases #3509 calls "unrestricted growth", never flagged.
    """
    removed: list[str] = []
    in_block = False
    for line in diff_text.splitlines():
        header = _DIFF_GIT_HEADER_RE.match(line)
        if header is not None:
            in_block = path in (header.group(1), header.group(2))
            continue
        if not in_block:
            continue
        if line.startswith("-") and not line.startswith("---"):
            removed.append(line[1:])
    return removed


def _lane_entrypoint_violation_lines(
    diff_text: str | None,
    additive_only_entrypoints: list[str] | None,
) -> tuple[list[str] | None, list[str]]:
    """(#3509) Detect a MANDATORY violation of a Tier-2 lane-kind
    (``tui-pty``/``win-native``/``mac-native``/``gtk-native``) smoke-spec
    entry point's additive-only rule.

    Unlike ``tests/acceptance/`` and the ``tui-tuidriver``/``cli-pytest``
    entry points, *additive_only_entrypoints*
    (:meth:`coord.config.AcceptanceConfig.additive_only_entrypoints` —
    deliberately excluded from :meth:`coord.config.AcceptanceConfig.
    sealed_paths` by #3509) is not sealed: a diff may add new steps, or
    whole new spec files beside it, freely. What it must never do is remove
    or rewrite a line that already existed — ``coord bugbash``'s whole
    ratchet (#3487) depends on every fix GROWING the smoke spec, never
    shrinking it, so a fix that "passes" by deleting the step it should
    have made pass instead (or loosening an ``expect_*`` field, raising a
    latency budget, shortening an idle window — all of which read,
    textually, as a removed line) must be rejected exactly as hard as an
    outright deletion.

    Detection is deliberately conservative and line-based, not
    YAML-semantic: ANY removed content line inside one of these files
    (:func:`_diff_removed_content_lines`) is treated as a violation — the
    same "anything beyond pure addition is suspect" shape the existing
    test-author entry-point "additive registration only" guidance already
    uses (see ``build_review_briefing``'s ``sealed_entrypoints`` branch).
    The difference here is this one is MANDATORY and applies to every
    assignment type, not just advisory text for a browsing reviewer: there
    is no independent author ever expected to revisit this file, so a
    false negative here is permanent, not caught at a later authoring step.

    Returns ``(touched_paths, banner_lines)`` the moment a removal is found
    in any entry, else ``(None, [])`` — including when
    *additive_only_entrypoints* is empty, *diff_text* is empty, or every
    touch is purely additive (a brand-new file, or only ``+`` lines
    appended to an existing one).
    """
    if not additive_only_entrypoints or not diff_text:
        return None, []
    touched = [
        p for p in additive_only_entrypoints
        if _diff_removed_content_lines(diff_text, p)
    ]
    if not touched:
        return None, []
    lines = [
        "## \U0001f6a8 SMOKE-SPEC ENTRY POINT WEAKENED",
        "",
        (
            "The diff removes or rewrites existing line(s) in this repo's "
            "Tier-2 lane smoke-spec entry point: "
            + ", ".join(f"`{p}`" for p in touched)
            + " (#3509). This file is additive-only: new steps and new spec "
            "files beside it are expected and welcome, but deleting or "
            "weakening an existing step — a removed step, a removed or "
            "loosened `expect_*` field, a raised latency budget, a "
            "shortened idle window — defeats the whole point of `coord "
            "bugbash`'s regression ratchet (#3487): every fix is expected "
            "to grow this spec, never shrink it. **request-changes is "
            "mandatory here**, regardless of anything else in this diff."
        ),
    ]
    return touched, lines


# ── #4287: native-evidence review gate ──────────────────────────────────────
#
# #4284/#4285/#4286 detect a native-visible diff (``coord.config.
# is_native_visible``) and, when a capable host exists, post a
# ``coord:event=native_evidence`` comment (``coord.comments.
# format_native_evidence``) carrying a window capture. This slice is the
# consumer: fold that capture into the reviewer's prompt as context when it
# exists, and make its ABSENCE a MANDATORY ``request-changes`` the same way
# `_sealed_path_violation_lines`/`_lane_entrypoint_violation_lines` above do —
# a diff that changes what a native window shows must never be approved on
# the strength of a diff read alone (the #37/#39/#41/quadraui#3192 incidents
# this epic exists to close).

_NATIVE_EVIDENCE_CAPTURE_HEADING = "### Window capture(s)"

#: #4288: the exact `kind_label` text `_record_mechanical_review_verdict`
#: stamps onto `verdict_source_reason` (as `f"{label}: {touched_str}"`) for
#: the `"native_evidence_missing"` kind below — the ONE literal
#: `coord/drive.py`'s "don't merge the unverified native check" routing
#: needs to recognise. Hoisted to a shared constant (rather than a private
#: dict value `_record_mechanical_review_verdict` alone knows) so the two
#: can never drift apart (#2096, "one question, one answer").
NATIVE_EVIDENCE_MISSING_VERDICT_LABEL = "native evidence missing for native-visible diff"


def is_native_evidence_missing_mechanical_verdict(
    verdict_source: str | None, verdict_source_reason: str | None,
) -> bool:
    """Is this ``(verdict_source, verdict_source_reason)`` pair the #4287
    mechanical "native evidence missing" short-circuit (#4288)?

    That check fires BEFORE a review leg is ever dispatched
    (`_mechanical_mandatory_verdict`'s native-visible arm) — unlike an
    ordinary reviewer's request-changes verdict, which may cite the
    missing capture as ONE of several findings, a mechanically-recorded
    one never has any other finding on the same row (the short-circuit
    returns the instant it fires, before a reviewer prompt is ever built).
    So this is both necessary and sufficient for ``coord/drive.py`` to
    treat the verdict as "the only open finding is the native check" —
    the exact #37/#39 shape #4284 reports: a worker sandbox has no
    display, so spending a fix round on it can only reproduce the
    identical verdict.
    """
    return (
        verdict_source == "mechanical"
        and bool(verdict_source_reason)
        and verdict_source_reason.startswith(NATIVE_EVIDENCE_MISSING_VERDICT_LABEL)
    )


def diff_is_native_visible(
    *,
    repo,
    issue_body: str,
    labels: Iterable[str] | None,
    diff_text: str | None,
    capability_rules,
) -> bool:
    """Is *diff_text* (for *repo*, issue text/*labels*) native-visible (#4285)?

    Thin, review-local wrapper over :func:`coord.config.is_native_visible` —
    the single predicate every caller (this module, the native-evidence
    dispatch leg) shares, so "is this native-visible" can never answer
    differently here than it does there (#2096, "one question, one
    answer"). Derives *diff_paths* from *diff_text* via
    :func:`coord.github_ops.diff_file_paths` — the same parse every other
    diff-shape check in this module already uses — rather than requiring
    each caller to compute that itself.
    """
    from coord.config import is_native_visible  # noqa: PLC0415

    diff_paths = github_ops.diff_file_paths(diff_text) if diff_text else []
    return is_native_visible(
        native_run_cmd=getattr(repo, "native_run_cmd", None),
        issue_body=issue_body or "",
        labels=labels or (),
        diff_paths=diff_paths,
        capability_rules=capability_rules,
    )


def native_evidence_comment_bodies(comments: Iterable[dict]) -> list[str]:
    """Bodies of #4286 ``coord:event=native_evidence`` comments in *comments*
    (the shape :func:`coord.github_ops.get_issue_comments` returns).

    Pure, no network — a caller fetches the comment list once and hands it
    here. Order is preserved (oldest-first, matching the GitHub API), so a
    caller wanting only the newest evidence should take the last entry.
    """
    from coord.comments import EVENT_NATIVE_EVIDENCE, parse_marker  # noqa: PLC0415

    bodies = []
    for c in comments:
        body = c.get("body", "") if isinstance(c, dict) else str(c or "")
        marker = parse_marker(body)
        if marker is not None and marker.event == EVENT_NATIVE_EVIDENCE:
            bodies.append(body)
    return bodies


def native_evidence_capture_present(comment_bodies: Iterable[str]) -> bool:
    """True when at least one native-evidence comment body in
    *comment_bodies* actually carries a window capture.

    Checks for :func:`coord.comments.format_native_evidence`'s own
    ``### Window capture(s)`` heading — emitted only when the capture leg
    produced at least one PNG. A "no capable host was available" park
    comment (*unavailable_reason* set) or a run with zero captures never
    emits that heading, so both read as "no evidence" here — #4284 item 4
    treats either as "the native check was not performed," not as evidence
    a reviewer can look at.
    """
    return any(_NATIVE_EVIDENCE_CAPTURE_HEADING in b for b in comment_bodies)


def _native_evidence_missing_lines(repo_name: str) -> list[str]:
    """(#4287) The MANDATORY banner for a native-visible diff with no
    native-evidence capture — the sibling of `_sealed_path_violation_lines`
    / `_lane_entrypoint_violation_lines` above, same "shared source of
    truth for the briefing text AND the mechanical short-circuit" shape.
    """
    return [
        "## \U0001f6a8 NATIVE EVIDENCE MISSING",
        "",
        (
            f"This diff changes what a native (non-headless) window shows "
            f"for `{repo_name}` (#4284), but no `coord:event=native_evidence` "
            "comment carrying a window capture was found on this issue/PR. "
            "**request-changes is mandatory here**, regardless of anything "
            "else in this diff — name the missing native evidence as the "
            "blocking finding. A native-visible change cannot be approved "
            "on the strength of a diff read alone; it must be seen running."
        ),
    ]


def native_evidence_producer_available(repo) -> bool:
    """Can a native-evidence capture be produced for *repo* at all?

    The capture leg (:func:`coord.smoke.dispatch_native_evidence`) launches
    the repo's own app via ``Repo.native_run_cmd``; a repo without one (a
    library such as quadraui, or any repo not yet configured) has no
    producer, so a missing capture there is not something any fix or
    re-run could ever supply. The gate only makes a missing capture
    mandatory when this is True — otherwise the reviewer is told evidence
    is unavailable and judges the native change from the diff and the
    repo's own native tests.
    """
    return bool(getattr(repo, "native_run_cmd", None))


def _native_evidence_unavailable_lines(repo_name: str) -> list[str]:
    """Briefing note for a native-visible diff in a repo with no native-
    evidence producer (:func:`native_evidence_producer_available`)."""
    return [
        "## Native evidence unavailable",
        "",
        (
            f"This diff changes what a native (non-headless) window shows "
            f"for `{repo_name}`, but this repo has no native-evidence "
            "producer (no `native_run_cmd`), so no window capture can exist. "
            "The missing capture is NOT a finding. Judge the native-visible "
            "behavior from the diff and from the repo's own native tests "
            "(e.g. macOS/GTK/Windows driver tests the diff adds or touches); "
            "a `coord:event=native_evidence` comment, if one was posted by "
            "hand, is included above as context."
        ),
    ]


# ── #3180: mandatory-verdict detection, shared by the briefing text AND the
# dispatch-time mechanical short-circuit ────────────────────────────────────
#
# Both `build_review_briefing` (the reviewer's own copy of the rule) and
# `dispatch_review` (the #3180 short-circuit that records the verdict WITHOUT
# spending a review leg) need to answer the exact same question — "does this
# diff trip a MANDATORY request-changes rule?" — and must never answer it
# differently. Before #3180 the answer was computed once, inline inside
# `build_review_briefing`, purely to decide which paragraph to print; nothing
# else ever asked. Pulling the touched-path detection AND the banner text out
# into these two functions makes them the single source of truth for both
# consumers, so the mechanical verdict's body is always byte-identical to
# what the reviewer would have been shown, and a future edit to the rule
# text can't update one copy and silently leave the other stale.


def _coordinator_doc_violation_lines(
    diff_text: str | None, coordinator_doc_paths: list[str] | None,
) -> tuple[list[str] | None, list[str]]:
    """(#2966/#3180) Detect a diff touching a coordinator-owned doc.

    Returns ``(touched_paths, banner_lines)`` when *diff_text* touches one of
    *coordinator_doc_paths* — this is always a MANDATORY request-changes,
    never inverted by assignment type (see `build_review_briefing`'s
    docstring). Returns ``(None, [])`` when there is nothing to check or
    nothing touched — the caller falls back to its own "reminder, not a
    violation" text in that case.
    """
    if not coordinator_doc_paths or not diff_text:
        return None, []
    touched_docs = _diff_touched_sealed_paths(diff_text, coordinator_doc_paths)
    if not touched_docs:
        return None, []
    lines = [
        "## \U0001f6a8 COORDINATOR-OWNED DOC EDITED",
        "",
        (
            "The diff modifies a coordinator-owned doc: "
            + ", ".join(f"`{p}`" for p in touched_docs)
            + ". \"Only the coordinator writes docs\" — a worker must "
            "never edit the repo's own rulebook or other shared docs; "
            "parallel doc edits from independent workers collide "
            "(#2966). **request-changes is mandatory here**, regardless "
            "of anything else in this diff — even if the edit itself "
            "looks correct in isolation."
        ),
    ]
    return touched_docs, lines


def _sealed_path_violation_lines(
    assignment_type: str,
    diff_text: str | None,
    sealed_paths: list[str] | None,
    sealed_entrypoints: list[str] | None,
) -> tuple[list[str] | None, list[str]]:
    """(#944/#1175/#3180) Detect a MANDATORY sealed-path violation.

    Honors the same #1175 ``SEALED_PATH_AUTHOR_TYPES`` inversion
    `build_review_briefing` applies: for a ``test-author``/``mock-author``
    diff, writing under *sealed_paths* IS the job, so only a touch OUTSIDE
    it is mandatory (a "scope violation"); for every other assignment type,
    touching *sealed_paths* at all is mandatory (a "tamper" violation).

    Returns ``(touched_paths, banner_lines)`` the moment either mandatory
    shape fires, else ``(None, [])`` — including the case where the diff
    only earns a soft reminder (unsealed diff, or an author type touching
    solely inside the sealed area as expected). *sealed_entrypoints* is
    accepted only for signature symmetry with the caller's other sealed-path
    inputs; the additive-only entry-point nuance is guidance for a browsing
    reviewer weighing a non-mandatory diff, not part of either mandatory
    banner, so it plays no part in the tuple returned here.
    """
    del sealed_entrypoints  # symmetry only — see docstring
    if not sealed_paths or not diff_text:
        return None, []
    if assignment_type in SEALED_PATH_AUTHOR_TYPES:
        outside = _diff_paths_outside_sealed(diff_text, sealed_paths)
        if not outside:
            return None, []
        lines = [
            "## \U0001f6a8 SEALED ORACLE SCOPE VIOLATION",
            "",
            (
                f"This is a `type={assignment_type!r}` assignment — its entire "
                "job is authoring under this repo's sealed acceptance oracle "
                + ", ".join(f"`{p}`" for p in sealed_paths)
                + " (docs/ORACLE_LOOP.md), so touching those paths is expected "
                "and NOT tamper. But this diff ALSO touches path(s) OUTSIDE the "
                "sealed area: " + ", ".join(f"`{p}`" for p in outside) + ". "
                "**request-changes is mandatory here**, regardless of anything "
                "else in this diff — this assignment type must touch ONLY the "
                "sealed acceptance tree and nothing else."
            ),
        ]
        return outside, lines
    touched = _diff_touched_sealed_paths(diff_text, sealed_paths)
    if not touched:
        return None, []
    lines = [
        "## \U0001f6a8 SEALED ORACLE TAMPER DETECTED",
        "",
        (
            "The diff modifies a path SEALED by this repo's acceptance "
            "oracle (docs/ORACLE_LOOP.md sealing v1): "
            + ", ".join(f"`{p}`" for p in touched)
            + ". The suite under these paths is authored independently — "
            "workers may only RUN it (`coord acceptance run`), never read "
            "or edit it. **request-changes is mandatory here**, regardless "
            "of anything else in this diff."
        ),
    ]
    return touched, lines


def _mechanical_mandatory_verdict(
    *,
    assignment_type: str,
    diff_text: str | None,
    sealed_paths: list[str] | None,
    sealed_entrypoints: list[str] | None,
    coordinator_doc_paths: list[str] | None,
    additive_only_entrypoints: list[str] | None = None,
    native_visible: bool = False,
    native_evidence_has_capture: bool = True,
    repo_name: str = "",
) -> tuple[str, list[str], list[str]] | None:
    """(#3180) The single check `dispatch_review` runs BEFORE spending a
    review leg: does this diff already, mechanically, trip a MANDATORY
    request-changes rule?

    Checks the coordinator-doc rule first (it never inverts by assignment
    type, per `build_review_briefing`'s docstring), then the sealed-path
    rule (which does invert for `SEALED_PATH_AUTHOR_TYPES`), then (#3509)
    the Tier-2 lane-kind additive-only rule — a `*additive_only_entrypoints*`
    path is never in `sealed_paths`, so a diff confined to one never trips
    the sealed-path check above; this is the only check standing between it
    and a worker silently deleting the smoke-spec step its own fix should
    have made pass. Then (#4287) the native-evidence rule: *native_visible*
    is the caller's already-computed :func:`diff_is_native_visible` result,
    and *native_evidence_has_capture* is the caller's already-computed
    :func:`native_evidence_capture_present` result over whatever
    native-evidence comments it fetched — this function never fetches or
    detects either itself, so a caller that can't reach GitHub fails open
    by passing ``native_evidence_has_capture=True`` (the default) rather
    than this check inventing its own fetch-failure posture. Returns
    ``(kind, touched_paths, banner_lines)`` — *kind* is
    ``"coordinator_doc"``, ``"sealed_path"``, ``"lane_entrypoint_weakened"``,
    or ``"native_evidence_missing"``, used only to label the mechanical
    verdict's own ``verdict_source_reason`` — the instant any of the four
    fires, else ``None``.
    """
    touched_docs, doc_lines = _coordinator_doc_violation_lines(
        diff_text, coordinator_doc_paths
    )
    if touched_docs:
        return "coordinator_doc", touched_docs, doc_lines
    touched_sealed, sealed_lines = _sealed_path_violation_lines(
        assignment_type, diff_text, sealed_paths, sealed_entrypoints
    )
    if touched_sealed:
        return "sealed_path", touched_sealed, sealed_lines
    touched_lane, lane_lines = _lane_entrypoint_violation_lines(
        diff_text, additive_only_entrypoints
    )
    if touched_lane:
        return "lane_entrypoint_weakened", touched_lane, lane_lines
    if native_visible and not native_evidence_has_capture:
        return (
            "native_evidence_missing",
            ["(no native-evidence comment with a window capture)"],
            _native_evidence_missing_lines(repo_name),
        )
    return None


# ── #2192: free pre-review "missing test" nudge ─────────────────────────────
#
# #2132 classified 27 request-changes verdicts on this repo and found 5/27
# (18.5%) were "missing required black-box test only" — the code was correct,
# but the diff changed user-visible behavior and shipped no test, which
# CLAUDE.md's "Testing — black-box coverage is the acceptance bar" section
# already requires. Each one cost a full paid review leg plus a fix +
# re-review round trip to catch a pattern a static check can see for free.
#
# This is intentionally a coarse, path-only heuristic — no diff semantics, no
# ``claude -p`` call, no LLM judgment, just the same cheap file-path
# inspection ``github_ops.diff_file_paths``/``_diff_touched_sealed_paths`` already do
# above. It is a NUDGE, not a gate: callers only ever log it, never act on it
# to change dispatch behavior, so a false positive costs nothing (the
# reviewer remains the sole authority and, per CLAUDE.md, already honors a
# PR that says it's a pure refactor / internal-only change).
#
# The caller (``dispatch_review``) logs the result at ``log.warning``, not
# ``log.info`` — this repo has no ``logging.basicConfig`` anywhere outside
# tests, so the root logger stays at the default WARNING floor with no
# handler attached and an INFO record never reaches anyone. WARNING clears
# that floor and reaches Python's handler-of-last-resort (stderr) with zero
# configuration. See the comment at the call site for the empirical check.

_TEST_BASENAME_PREFIXES = ("test_",)
_TEST_BASENAME_SUFFIXES = (
    "_test.py", "_test.rs",
    ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx",
)
_TEST_BASENAME_EXACT = ("conftest.py",)
# Matched against the path with a leading "/" prepended, so both a
# repo-root prefix ("tests/foo.py" -> "/tests/foo.py") and a nested
# directory ("tui/tests/foo.rs" -> "/tui/tests/foo.rs") are caught by the
# same substring check.
_TEST_PATH_SEGMENTS = ("/tests/", "/test/", "/__tests__/", "/e2e/")

# Paths under these prefixes are internal tooling/docs, never shipped
# product behavior — CLAUDE.md's "internal-only changes are exempt" carve-out,
# expressed as the only thing a pure diff inspection can see: file location.
_NON_USER_VISIBLE_PATH_PREFIXES = (
    "docs/", "scripts/", "deploy/", ".github/", ".claude/", "graphify-out/",
)
_USER_VISIBLE_SUFFIXES = (".py", ".rs", ".ts", ".tsx", ".js", ".jsx")


def _is_test_path(path: str) -> bool:
    """Does *path* look like a test file, by name/location alone?

    NOTE (#2192 review follow-up): ``coord/split_work.py``'s ``_is_test_file``
    answers a similarly-shaped question with a narrower, Python-only rule
    set, for chunk-splitting rather than this module's review nudge. See
    that function's docstring for why the two aren't unified yet.
    """
    lower = path.lower()
    base = lower.rsplit("/", 1)[-1]
    if base in _TEST_BASENAME_EXACT:
        return True
    if any(base.startswith(p) for p in _TEST_BASENAME_PREFIXES):
        return True
    if any(base.endswith(s) for s in _TEST_BASENAME_SUFFIXES):
        return True
    return any(seg in f"/{lower}" for seg in _TEST_PATH_SEGMENTS)


def _is_user_visible_path(path: str) -> bool:
    """Does *path* look like shipped source (not test, not internal tooling)?"""
    lower = path.lower()
    if _is_test_path(lower):
        return False
    if any(lower.startswith(p) for p in _NON_USER_VISIBLE_PATH_PREFIXES):
        return False
    return any(lower.endswith(s) for s in _USER_VISIBLE_SUFFIXES)


def diff_missing_test_coverage(diff_text: str | None) -> bool:
    """#2192: True when *diff_text* touches user-visible source and zero
    test files, the pattern behind 18.5% of #2132's blocking reviews.

    Pure, free, deterministic path inspection — reuses
    :func:`coord.github_ops.diff_file_paths`. Returns False (never flags)
    when the diff is empty, touches no recognized source file
    (docs-only/internal-tooling-only diffs — CLAUDE.md's
    internal-only exemption), or already includes a test-file change.

    The CLAUDE.md exemption is honored only at the granularity a path-only
    heuristic can see: whole file *types/locations* (``docs/``, ``scripts/``,
    non-source suffixes, ...), not genuine behavior-preserving refactors of
    shipped source. A true pure refactor of a ``.py``/``.rs``/``.ts`` file
    (e.g. renaming a local variable) with no test changes still flags —
    harmless today since the caller only ever logs this, never gates on it,
    but worth knowing if a caller ever starts acting on the result: at that
    point this function would honor a narrower exemption than CLAUDE.md's
    own text, which is about intent ("pure refactor / internal-only"), not
    file location.
    """
    if not diff_text or not diff_text.strip():
        return False
    paths = github_ops.diff_file_paths(diff_text)
    if not any(_is_user_visible_path(p) for p in paths):
        return False
    return not any(_is_test_path(p) for p in paths)


# ── #3489: opt-in "shared (backend-neutral) scenario" review rule ──────────
#
# "If it works in one backend it works in all" only holds when behaviour is
# tested ONCE, through the shared scenario suite every backend runs
# (quadraui's `tests/conformance/scenarios/*.scn.json` through
# `ConformanceDriver`). Without this, reviewers happily accept a
# single-backend test and the suites go lopsided (vimcode: ~277 GTK / ~159
# TUI / ~22 macOS / ~9 Windows `#[test]`s; quadraui: only 19 shared
# scenarios).
#
# Same shape as `diff_missing_test_coverage` (#2192) immediately above: a
# free, path-only, non-blocking static check. It never gates dispatch by
# itself — enforcement is the reviewer's own judgment, driven by the prompt
# text `shared_scenario_focus_lines` appends to `build_review_briefing`,
# naming the rule and instructing a `request-changes` verdict when it fires.
# Inert (returns False unconditionally) for a repo absent from
# `reviews.require_shared_scenario` — the per-repo opt-in guard.

_REFACTOR_EXEMPTION_MARKERS = (
    "pure refactor",
    "internal-only",
    "internal only",
    "no user-visible",
    "no behavior change",
    "no behaviour change",
)


def _states_refactor_exemption(completion_summary: str | None) -> bool:
    """Does the worker's own *completion_summary* state the CLAUDE.md "pure
    refactor / internal-only" exemption (#3489)?

    A path-only heuristic cannot tell a genuine behavior-preserving refactor
    of shipped source from a real behavior change — the same limitation
    `diff_missing_test_coverage`'s docstring notes. The worker's own stated
    claim (#3112's `completion_summary` — the one surface a worker can
    actually make this claim on) is the only signal available to a pure
    function here; the reviewer still verifies the claim against the diff,
    the same way it verifies any other claim in the "Worker's own claims"
    section.
    """
    text = (completion_summary or "").lower()
    return any(marker in text for marker in _REFACTOR_EXEMPTION_MARKERS)


def _is_shared_scenario_path(path: str, scenario_dir: str) -> bool:
    """Does *path* look like a shared/backend-neutral scenario (or Tier-2
    smoke-spec step) for *scenario_dir* (#3489)?

    Matches anything under *scenario_dir* itself, plus any path with a
    `smoke-spec/` segment — the issue's explicit "or a Tier-2 smoke-spec
    step" carve-out, which need not live under the same directory.
    """
    normalized_dir = scenario_dir.strip("/").lower()
    lower = path.lower()
    if normalized_dir and (lower == normalized_dir or lower.startswith(normalized_dir + "/")):
        return True
    return "/smoke-spec/" in f"/{lower}"


def diff_missing_shared_scenario(
    diff_text: str | None,
    *,
    repo_name: str,
    reviews_cfg: ReviewsConfig,
    completion_summary: str | None = None,
) -> bool:
    """#3489: True when *diff_text* changes user-visible behavior in a repo
    that has opted into `reviews.require_shared_scenario` but adds/extends
    no shared, backend-neutral scenario (or Tier-2 smoke-spec step) — e.g.
    only a single-backend test, or no test at all.

    Inert (always False) when *repo_name* hasn't opted in
    (`reviews_cfg.require_shared_scenario`), when *diff_text* is empty, when
    the diff touches no user-visible source (CLAUDE.md's internal-only
    exemption, same granularity as `diff_missing_test_coverage`), or when
    *completion_summary* states the pure-refactor/internal-only exemption
    (`_states_refactor_exemption`).
    """
    scenario_dir = reviews_cfg.require_shared_scenario.get(repo_name)
    if not scenario_dir:
        return False
    if not diff_text or not diff_text.strip():
        return False
    if _states_refactor_exemption(completion_summary):
        return False
    paths = github_ops.diff_file_paths(diff_text)
    if not any(_is_user_visible_path(p) for p in paths):
        return False
    return not any(_is_shared_scenario_path(p, scenario_dir) for p in paths)


def shared_scenario_focus_lines(
    reviews_cfg: ReviewsConfig,
    repo_name: str,
    *,
    diff_text: str | None = None,
    completion_summary: str | None = None,
) -> list[str]:
    """Return the ``## Shared scenario coverage`` briefing section for
    *repo_name*'s `reviews.require_shared_scenario` opt-in (#3489), or
    ``[]`` when the repo hasn't opted in.

    Mirrors `repo_focus_lines`'s "inert unless configured" shape (#3112) so
    this rule changes nothing — not even prompt text — for a repo that
    hasn't declared a conformance scenario suite. When configured, always
    names the rule and the repo's scenario directory; when the free
    `diff_missing_shared_scenario` check also fires for *diff_text*/
    *completion_summary*, a mandatory ``request-changes`` instruction is
    appended, naming the rule the same way the sealed-path tamper banner
    names itself.
    """
    scenario_dir = reviews_cfg.require_shared_scenario.get(repo_name)
    if not scenario_dir:
        return []
    lines = [
        "",
        "## Shared scenario coverage (`reviews.require_shared_scenario`, #3489)",
        "",
        "This repo opts into the shared-scenario review rule: a "
        "behaviour-changing diff must add or extend a backend-neutral "
        f"scenario under `{scenario_dir}/` (or a Tier-2 smoke-spec step) — "
        "not only a single-backend test. \"If it works in one backend it "
        "works in all\" only holds when behaviour is tested once, through "
        "the shared scenario suite every backend runs. Pure refactors / "
        "internal-only changes stay exempt — say so in the PR if that "
        "applies, the same way CLAUDE.md's black-box rule is honored.",
    ]
    if diff_missing_shared_scenario(
        diff_text,
        repo_name=repo_name,
        reviews_cfg=reviews_cfg,
        completion_summary=completion_summary,
    ):
        lines.append("")
        lines.append(
            f"**This diff changes user-visible behavior but touches no file "
            f"under `{scenario_dir}/` (and no Tier-2 smoke-spec step), and "
            "claims no pure-refactor/internal-only exemption. Per the "
            "`require_shared_scenario` rule, you MUST `request-changes`, "
            "naming this rule — unless you independently determine this "
            "diff really is a pure refactor / internal-only change the "
            "static check couldn't see.**"
        )
    return lines


# #4174: the "duplicates X at file:line; reuse or extend it" phrasing the
# reuse-check instructions (`reuse_check_focus_lines`) ask the reviewer to
# use for every reuse finding, regardless of which section (blocking or
# nits — severity depends on whether the duplicate is a shared module) it
# lands in. Deliberately loose: it only anchors on "duplicates" + "at
# <path>:<line>" so it matches the instructed shape without caring about
# exact wording around it, since reviewers paraphrase.
_REUSE_FINDING_RE = re.compile(
    r"\bduplicates\b.{0,200}?\bat\b\s+\S+:\d+",
    re.IGNORECASE | re.DOTALL,
)


def count_reuse_findings(body: str) -> int:
    """Count reuse-check findings (#4174) in a reviewer's body text.

    Looks for the "duplicates X at file:line" phrasing
    `reuse_check_focus_lines` instructs the reviewer to use, one line at a
    time, regardless of which section (`## Blocking findings` or `## Nits`)
    it appears under — severity is already captured by that section, this
    just tags how many of a review's findings are reuse findings so
    `coord fleet stats` can track the rate over time.

    Returns ``0``, never ``None``, for a body with no such findings — unlike
    `estimate_review_counts`'s "could not determine" heuristic, there is no
    ambiguous case here: this only matches an explicit, instructed phrase,
    so its absence is a real zero, not a parse failure.

    This is a rate estimate, not an exact count, on both sides: matching is
    per-line, so a "duplicates ..." / "at path:line" pair that a reviewer
    wraps across two lines is missed; and a negative statement such as "no
    duplicates of this helper exist at path:line" matches too. Good enough
    for tracking the rate over time, not for auditing a single review.
    """
    return sum(1 for line in body.splitlines() if _REUSE_FINDING_RE.search(line))


# #4174: reuse-check instructions, appended to the briefing for a `type="work"`
# review (which also covers a fix round — dispatched with the same
# `assignment_type="work"`, just a higher `review_iteration`) unless the repo
# opts out with `reviews.reuse_check: false`. Models are weak at keeping
# duplication down in a large codebase: a worker solves its issue locally — a
# new helper, a new navigation loop, a new painter — even when the repo
# already has a shared one, and the adversarial review never asked whether
# this code already exists somewhere. Bounded (at most 8 searches, skip
# diffs under 30 added lines) so this stays a cheap pass over "substantial
# new code", not a full-diff audit on every review.
_REUSE_CHECK_LINES: tuple[str, ...] = (
    "",
    "## Reuse check (`reviews.reuse_check`, #4174)",
    "",
    "Skip this check entirely if the diff adds fewer than 30 lines. "
    "Otherwise, for every NEW function, type, impl block, or match arm "
    "larger than ~15 lines in the diff, search the repo for an existing "
    "equivalent — a graphify query (e.g. \"where is X handled\") and a grep "
    "for distinctive identifiers from the new code. Cap yourself at 8 "
    "searches total for this review.",
    "",
    "If a search turns up a substantial existing equivalent, raise a "
    "finding citing BOTH locations in this exact shape: \"duplicates X at "
    "file:line; reuse or extend it\". Severity: a duplicate of an existing "
    "SHARED module (e.g. a `behaviour::*`, `row_stack`, or `*_paint` style "
    "helper meant to be reused across call sites) is a "
    "`## Blocking findings` entry; a near-duplicate between two leaf "
    "modules with no shared helper yet is a `## Nits` entry, plus a "
    "suggestion to extract the shared code.",
)


def reuse_check_focus_lines(
    reviews_cfg: ReviewsConfig, *, assignment_type: str = "work",
) -> list[str]:
    """Return the ``## Reuse check`` briefing section (#4174), or ``[]``.

    Empty when the repo opted out (``reviews.reuse_check: false`` — the
    field defaults to ``True``, unlike ``require_shared_scenario``'s
    opt-in-by-default-absent shape, since this only adds reviewer
    instructions rather than a mechanical mandatory-request-changes gate) or
    when *assignment_type* isn't ``"work"`` — the only
    :data:`coord.models.WORK_LIKE_TYPES` member that writes new application
    code to solve an issue from scratch (a fix round is dispatched with the
    same ``assignment_type="work"``, just a higher ``review_iteration``, so
    this covers both without a separate check). ``test-author``/
    ``mock-author``/``epic-decompose`` diffs aren't the "wrote a new helper
    the repo already had" shape this rule exists for.

    Mirrors `shared_scenario_focus_lines`'s "inert unless configured" shape
    (#3112) so a caller can simply ``lines.extend(...)``.
    """
    if not reviews_cfg.reuse_check:
        return []
    if assignment_type != "work":
        return []
    return list(_REUSE_CHECK_LINES)


def repo_focus_lines(reviews_cfg: ReviewsConfig, repo_name: str) -> list[str]:
    """Return the ``### Repo-specific focus`` block for *repo_name*, or ``[]``
    if the repo has no ``reviews.repo_overrides`` configured (#3112).

    Shared by :func:`build_review_briefing` (the reviewer's copy) and
    :func:`coord.dispatch.dispatch`'s work-briefing chokepoint (the worker's
    copy) so the two can never drift. Before #3112, ``repo_overrides`` was
    read in exactly one module (``coord/review.py``) — workers were graded
    against rules they were never shown, and vimcode's most-failed rule
    (state that a black-box test was observed RED against unfixed develop)
    pointed at a PR body workers structurally cannot write. A worker that
    can read the exact rubric it is graded against can satisfy it in the
    surface it actually owns (its own commits/summary) instead.

    Returns a list starting with a blank line (matching every other
    optional-section append pattern in :func:`build_review_briefing`) so a
    caller can simply ``lines.extend(...)`` — and ``[]`` (no dangling blank
    line or empty heading) when there is nothing to say.
    """
    overrides = reviews_cfg.repo_overrides.get(repo_name, [])
    if not overrides:
        return []
    lines = ["", f"### Repo-specific focus ({repo_name})"]
    for item in overrides:
        lines.append(f"- {item}")
    return lines


def build_review_briefing(
    *,
    pr_number: int | None,
    pr_url: str | None,
    repo_github: str,
    repo_name: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    branch: str | None,
    worker_machine: str,
    same_as_worker: bool,
    reviews_cfg: ReviewsConfig,
    repo_claude_md: str | None,
    review_head_sha: str | None = None,
    default_branch: str = "main",
    review_iteration: int = 0,
    diff_text: str | None = None,
    sealed_paths: list[str] | None = None,
    sealed_entrypoints: list[str] | None = None,
    additive_only_entrypoints: list[str] | None = None,
    coordinator_doc_paths: list[str] | None = None,
    assignment_type: str = "work",
    provider_same_as_worker: bool = False,
    review_provider: str | None = None,
    completion_summary: str | None = None,
    commit_messages: list[str] | None = None,
    gate_a_exempt_warning: str | None = None,
    exempt_dependency_warnings: list[str] | None = None,
    oracle_contract_note: str | None = None,
    tranche_convention_note: str | None = None,
    native_visible: bool = False,
    native_evidence_comment_bodies: list[str] | None = None,
    native_evidence_producer: bool = True,
    stacked_on_parent: str | None = None,
    diff_base_is_sha: bool = False,
    diff_narrowed: bool = True,
) -> str:
    """Assemble the reviewer's prompt. Pure function — easy to test.

    *provider_same_as_worker* (#1811) is True when the review's resolved
    provider (``review_provider``) is the same name as the worker's own
    resolved provider — e.g. a repo pinned to ``opencode`` with no
    ``reviews.provider`` override, so the review inherits it too. Provider
    co-location is a *larger* loss of independence than machine co-location
    (``same_as_worker`` below): a fresh session removes shared context, but
    not shared blind spots. When True, a note is appended mirroring
    ``same_as_worker``'s — the reviewer is told to be extra rigorous for the
    same reason a same-machine reviewer is.

    When *review_iteration* > 0 the work is a re-review of a fix worker's
    commits (a prior round requested changes). The "What to do" section is
    then scoped to the fix delta instead of the whole PR (#476): re-reviewing
    the entire PR every round repeats work, wastes tokens, and surfaces fresh
    non-blocking nits that bounce an already-correct PR into another fix cycle.

    When *diff_text* is non-empty (#612) the coordinator has already computed
    the merge-base (three-dot) diff and it is embedded verbatim, so the
    reviewer reviews exactly the branch's own changes — there is nothing for it
    to get wrong. A reviewer that deviates to a two-dot/stale-base diff would
    surface code merged to the default branch *after* the branch was cut as
    spurious deletions and flag it as a regression (#546). When *diff_text* is
    None the existing three-dot ``git diff`` fallback instructions stand.

    *sealed_paths* (#944, docs/ORACLE_LOOP.md sealing v1) lists the paths the
    worker must never touch — ``tests/acceptance/`` plus, since #1552, each
    acceptance driver's declared ``entrypoint:``, derived from the driver
    definition by :meth:`coord.config.AcceptanceConfig.sealed_paths`. When
    non-empty a reviewer instruction is always appended; if *diff_text* is
    also given and actually touches one of the paths, a blocking "TAMPER
    DETECTED" banner is prepended instead of a soft reminder — this is the
    "reviewer flags any diff that touches tests/acceptance/**"
    tamper-detection policy.

    *repo_claude_md* (#2818) is only used as an existence probe now — the
    briefing no longer embeds it verbatim. When *review_head_sha* is given
    (the normal case: it's captured once per review dispatch before this is
    called), the CLAUDE.md section instead tells the reviewer to run
    ``git show <review_head_sha>:CLAUDE.md`` in its own worktree — the
    reviewer already has ``Read``/``Bash`` and sits in a checkout of this
    repo, so fetching by SHA costs one cheap tool call instead of ~6.4k
    tokens of immutable-prefix text repeated on every turn of every review
    round. It is also *more* correct than the old embed: it pins to the
    exact commit under review rather than to whatever the coordinator's own
    checkout happened to hold at dispatch time. When *review_head_sha* is
    unavailable (SHA fetch failed — see the fail-safe ``try/except`` around
    ``branch_sha_fetcher`` in :func:`dispatch_review`), this falls back to
    embedding *repo_claude_md* directly, clamped to
    :data:`coord.refine_chat.MAX_CLAUDE_MD_CHARS` the same way
    ``refine_chat``/``test_chat`` already do — cheaper than the old
    unclamped embed, and a functioning fallback beats no rules at all.

    *sealed_entrypoints* (#1552) is the subset of *sealed_paths* that are
    driver entry points rather than the sealed tree itself. They get a
    narrower rule in the author branch below: a slice file is invisible to
    an entry-point-linked runner (``cargo test --test acceptance``) until
    something registers it in the crate root, so a ``test-author`` ADDING a
    registration line there is doing its job, while rewriting or deleting
    what is already in the file is still tamper.

    *assignment_type* (#1175) gates which direction that rule runs. For
    :data:`coord.models.SEALED_PATH_AUTHOR_TYPES` (``"test-author"``,
    ``"mock-author"``) — whose entire job IS to write under *sealed_paths* —
    the rule inverts: mandatory ``request-changes`` fires only when the diff
    touches something OUTSIDE *sealed_paths*; touching only the sealed area
    is expected and non-blocking. Every other type (default ``"work"``) keeps
    the original rule unchanged: any touch to *sealed_paths* is mandatory
    ``request-changes``.

    *additive_only_entrypoints* (#3509) is the Tier-2 lane-kind subset
    (``tui-pty``/``win-native``/``mac-native``/``gtk-native``,
    :meth:`coord.config.AcceptanceConfig.additive_only_entrypoints`) that is
    deliberately NOT part of *sealed_paths* at all — a work diff may add new
    steps, or whole new spec files beside one, freely. Unlike
    *sealed_entrypoints*'s advisory-only guidance above, this one IS
    mechanically enforced (:func:`_lane_entrypoint_violation_lines`, applied
    for every assignment type, not just non-authors): a diff that removes or
    rewrites a pre-existing line in one of these files gets the same
    mandatory ``request-changes`` banner a sealed-path tamper would,
    regardless of *assignment_type* — see that function's docstring for why
    there is no "the author's job is to write here" inversion for this one.

    *coordinator_doc_paths* (#2966) is the repo's coordinator-owned doc set —
    :func:`coord.models.coordinator_owned_docs`, the repo's own CLAUDE.md plus
    anything it additionally lists under ``coordinator_only_files``. CLAUDE.md
    already states "only the coordinator writes docs" for every worker, but
    that was prose-only: nothing structurally backstopped it, and two workers
    independently rewriting the same CLAUDE.md section produced a semantic
    merge conflict that stalled a five-issue chain (#2966). Unlike
    *sealed_paths*, this rule never inverts — no assignment type's job is
    ever editing the repo's own rulebook, so any diff that touches one of
    these paths is mandatory ``request-changes`` regardless of
    *assignment_type*.

    *completion_summary* and *commit_messages* (#3112) are the worker's own
    claims about its work — the prose extracted from its "### Summary" block
    (:data:`coord.models.Assignment.completion_summary`) and the PR's commit
    messages (:func:`coord.github_ops.get_pr_commit_messages`). Before #3112
    the reviewer had access to nothing the worker *said*, only the diff —
    so a repo-override rule that requires a specific claim (e.g. vimcode's
    "state that the new test was observed RED against unfixed develop")
    was unverifiable by the reviewer even when the worker made the claim
    somewhere, because nothing carried it into this briefing. Both are
    optional and rendered only when non-empty; when both are empty this adds
    no section at all (mirrors every other optional block here). Each commit
    message is embedded in full (headline + body, not just the headline) and
    clamped to :data:`MAX_COMMIT_MESSAGE_CHARS`; the list itself is capped to
    the newest :data:`MAX_COMMIT_MESSAGES` entries — the same "clamp every
    embed" discipline as ``MAX_CLAUDE_MD_CHARS``/``truncate_diff_text`` above,
    since a multi-round fix-review branch can otherwise grow this section
    without bound.

    *gate_a_exempt_warning* (#3202) is the pre-computed
    :func:`coord.acceptance.gate_a_exempt_warning` text for this issue's
    milestone, or ``None`` when the milestone has no Gate-A contract, its
    manifest exempts no issues, or the fetch failed — this function stays
    pure and never fetches the manifest/contract itself, matching every
    other pre-fetched-by-the-caller input above (*diff_text*, *sealed_paths*,
    ...). When given, an advisory (non-blocking) section is rendered so the
    reviewer sees the same trade-off text the pre-dispatch guard and
    ``coord doctor``/``coord gates`` show — this is deliberately never a
    mandatory ``request-changes`` banner: exempting acceptance slices on a
    milestone with a signed contract can be the right call, this only makes
    sure the reviewer is not the last human interposed in the loop.

    *oracle_contract_note* (#3212 "Related mitigation") is the pre-computed
    :func:`coord.acceptance.fetch_oracle_loop_contract_note` text for this
    issue — the reviewer's copy of the same "read the Gate-A contract/mocks,
    not just the diff" pointer :func:`coord.acceptance.oracle_loop_contract_block`
    already gives the worker. ``None``/empty when the issue has neither an
    authored acceptance slice nor an exemption naming it, or the fetch
    failed. Before this, the reviewer was never shown the mocks under any
    circumstance — the exact gap the format-converter ms-1 incident
    describes ("a reviewer asked 'does this match the approved screen?'
    would likely have caught it; a reviewer asked 'is this good code?' had
    no reason to"). Rendered prominently, right after the issue body, since
    it changes what "correct" means for the whole review — not an advisory
    footnote like the two blocks above.

    *exempt_dependency_warnings* (#3212) is the pre-computed
    :func:`coord.acceptance.fetch_exempt_dependency_warnings` list for this
    issue's milestone — one entry per ``exempt:`` entry whose justification
    names another issue as covering it (``covered_by``/inline comment) and
    that promise is unmet: the named issue hasn't landed, or hasn't produced
    its declared artifact. Empty/``None`` when there's nothing unmet, or the
    fetch failed — same pure-function, pre-fetched-by-the-caller contract as
    *gate_a_exempt_warning* immediately above, and same advisory (never
    mandatory ``request-changes``) posture: a stale dependency doesn't make
    THIS diff wrong, it means an earlier exemption's promise wasn't kept, so
    the reviewer is told rather than asked to act on it.

    *tranche_convention_note* (#4189) is the pre-computed
    :func:`extract_tranche_convention` text pulled from this issue's
    milestone's tracking (epic) issue, when that issue's body declares a
    ``## Tranche convention`` section (e.g. "deletion half deferred to
    #4322") — or ``None`` when there's no milestone, no tracking issue, no
    such section, or the fetch failed. Same pure-function,
    pre-fetched-by-the-caller contract as *gate_a_exempt_warning* above.
    Rendered right after the issue body, since — like *oracle_contract_note*
    — it reframes what's in scope for the whole review: a reviewer with no
    visibility into the epic's own deferred-scope declaration has no way to
    tell "the epic explicitly deferred this to another issue" apart from
    "the worker silently dropped scope", and would request changes for the
    former exactly as it should for the latter.

    *native_visible* (#4287) is the caller's pre-computed
    :func:`diff_is_native_visible` result. *native_evidence_comment_bodies*
    is the caller's pre-fetched list of #4286 ``coord:event=native_evidence``
    comment bodies (:func:`native_evidence_comment_bodies`) — never fetched
    here, same pre-fetched-by-the-caller contract as *gate_a_exempt_warning*.
    When *native_visible* and at least one body carries a window capture
    (:func:`native_evidence_capture_present`), those bodies are embedded
    verbatim as review context — the reviewer is told to look at the
    captured window state, not just the diff. When *native_visible* and
    NONE do, a MANDATORY banner is rendered instead
    (:func:`_native_evidence_missing_lines`) — the caller
    (:func:`dispatch_review`) already short-circuits this exact case
    BEFORE a review leg is ever dispatched (#3180's mechanical
    short-circuit, extended for #4287), so in practice this branch is a
    defensive second line, not the primary enforcement; it still has to
    read correctly on its own for this function to stay independently
    testable. *native_evidence_producer* is the caller's
    :func:`native_evidence_producer_available` result: when it is False the
    banner is replaced by an "evidence unavailable" note, matching the
    caller skipping the mechanical short-circuit for a repo that has no way
    to produce a capture.

    *stacked_on_parent* (#4490) is the caller's pre-formatted ``repo#N``
    display name for a stacked row's recorded parent
    (:func:`coord.branch_model.resolve_review_diff_base`), or ``None`` for
    every non-stacked row (today's behavior, unchanged). When given, a one
    -line note names the parent right in the ``## Context`` section — the
    parent's own review is authoritative for its part, so this review must
    not re-litigate it. *diff_base_is_sha* (also #4490) is ``True`` exactly
    when *default_branch* has been resolved to that parent's recorded head
    SHA rather than a branch name — the fallback ``git``-command text below
    must never prefix a bare SHA with ``origin/`` the way it does a real
    branch name, since ``origin/<sha>`` is not a valid ref.

    *diff_narrowed* (also #4490) is the caller's record of whether the diff
    it is handing to this briefing (``diff_text`` below) was actually
    narrowed to the stacked row's own commits, or is the unnarrowed diff
    against the real base branch (the caller's compare-fetch for the
    parent's head failed or returned nothing, so it fell back). It only
    changes the wording of the *stacked_on_parent* note — a diff that
    wasn't narrowed must not be described as "only this issue's own
    commits", since it still carries the parent's part. Defaults to
    ``True`` (today's claim) so every existing non-stacked caller, which
    never sets *stacked_on_parent* either, is unaffected.
    """

    # #4490: the fallback diff-command text names `default_branch` as
    # `origin/<default_branch>` — correct for a real branch name, but
    # `origin/<sha>` is not a resolvable ref when a stacked row resolved
    # `default_branch` to its parent's recorded head SHA instead.
    _diff_base_ref = default_branch if diff_base_is_sha else f"origin/{default_branch}"

    lines: list[str] = []
    lines.append(f"# Review assignment: {repo_github} PR #{pr_number}")
    lines.append("")
    lines.append(f"You are reviewing the worker's work on issue #{issue_number}: {issue_title}")
    lines.append("")
    lines.append("## Context")
    lines.append(f"- Repo: {repo_github} (local name: {repo_name})")
    lines.append(f"- Branch: {branch or '(unknown)'}")
    if pr_url:
        lines.append(f"- PR URL: {pr_url}")
    lines.append(f"- Worker machine: {worker_machine}")
    if same_as_worker:
        lines.append(
            "- NOTE: only one machine is configured for this repo, so you are "
            "running on the same machine as the worker. Your session is still "
            "fresh (no shared context), but be extra rigorous."
        )
    if provider_same_as_worker:
        lines.append(
            f"- NOTE: this review is running on the same provider "
            f"({review_provider or 'claude'}) as the worker's own dispatch. "
            "Your session is still fresh (no shared context), but a shared "
            "model family means shared blind spots — be extra rigorous."
        )
    if stacked_on_parent:
        if diff_narrowed:
            lines.append(
                f"- Stacked: this row is stacked on {stacked_on_parent}; "
                "its changes are reviewed there. The diff below is only this "
                "issue's own commits on top of that parent's head — do not "
                f"re-review {stacked_on_parent}'s part."
            )
        else:
            lines.append(
                f"- Stacked: this row is stacked on {stacked_on_parent}, "
                "whose changes are reviewed there — but narrowing the diff "
                "to this row's own commits was unavailable, so the diff "
                f"below still includes {stacked_on_parent}'s commits too. "
                "Focus your review on this issue's own changes; don't "
                f"re-review {stacked_on_parent}'s part even though it's "
                "present here."
            )
    lines.append("")

    lines.append("## Issue")
    lines.append(f"**#{issue_number}: {issue_title}**")
    if issue_body.strip():
        lines.append("")
        lines.append(issue_body.strip())
    lines.append("")

    if tranche_convention_note:
        # #4189: the epic's own declared scope deferral, surfaced BEFORE the
        # generic checklist/diff — same "reframes what's in scope" priority
        # as oracle_contract_note immediately below, not a footnote.
        lines.append(
            "## Epic tranche convention — read before judging scope (#4189)"
        )
        lines.append("")
        lines.append(
            "This issue's milestone's tracking (epic) issue declares a "
            "tranche convention — scope the epic itself already deferred "
            "to another issue, and NOT something this PR silently dropped. "
            "Do not `request-changes` for anything this convention already "
            "covers:"
        )
        lines.append("")
        lines.append(tranche_convention_note)
        lines.append("")

    if oracle_contract_note:
        # #3212 "Related mitigation": the same contract/mocks pointer the
        # worker gets, given to the reviewer too — placed right after the
        # issue, before the generic checklist/diff, since it reframes what
        # "correct" means for everything that follows.
        lines.append("## 🔒 Oracle-loop acceptance contract — read before judging correctness (#3212)")
        lines.append("")
        lines.append(oracle_contract_note)
        lines.append("")

    if repo_claude_md:
        lines.append("## Project rules (from CLAUDE.md)")
        lines.append("")
        if review_head_sha:
            # #2818: fetch by SHA instead of embedding — cheaper (no 6.4k+
            # char copy sitting in the immutable prefix, re-paid every turn
            # and every re-review round) and more correct (pinned to the
            # exact commit under review, not to the coordinator's own
            # checkout at dispatch time).
            lines.append(
                f"Run `git show {review_head_sha}:CLAUDE.md` in this "
                "worktree and read the output before reviewing — those are "
                "the project rules pinned to the exact commit under review. "
                "(If that command errors, CLAUDE.md doesn't exist at this "
                "commit — proceed with no repo-specific rules.)"
            )
        else:
            # Fallback: the branch-head SHA fetch failed (see
            # dispatch_review's fail-safe try/except), so there's nothing to
            # pin a `git show` to. Embed the coordinator's own on-disk copy
            # instead, clamped the same way refine_chat/test_chat already
            # do for the same reason — an unclamped embed is exactly #2818.
            clamped = repo_claude_md.strip()
            if len(clamped) > MAX_CLAUDE_MD_CHARS:
                clamped = clamped[:MAX_CLAUDE_MD_CHARS] + "\n…[truncated]"
            lines.append(clamped)
        lines.append("")

    lines.append("## Review checklist")
    lines.append("")
    if reviews_cfg.checklist:
        for item in reviews_cfg.checklist:
            lines.append(f"- {item}")
    else:
        lines.append("- Does the diff actually solve issue #" + str(issue_number) + "?")
        lines.append("- Do tests pass? Any regressions?")
        lines.append("- Are there CLAUDE.md violations?")
        lines.append("- Did the worker stay within the assigned file scope?")
        lines.append("- Any security issues (injection, auth bypass, credential exposure)?")

    lines.append("")
    lines.append(
        "- NOTE (#3674): a pre-review mechanical gate already ran against "
        "this diff before you were dispatched and found nothing — stray "
        "issue-number/history comments, a missing CHANGELOG entry, a semver "
        "break, a non-additive smoke-spec edit, and a feature-gating "
        "regression are all checked with zero tolerance by script, not by "
        "you. Do NOT re-derive those by hand and do NOT put a finding about "
        "them under `## Blocking findings` — if you still notice one (the "
        "gate is per-repo configured and may not cover everything here), "
        "file it under `## Nits` instead. The same goes for CLAUDE.md's "
        "*Code Style* rules generally: style is a nit, never a blocking "
        "finding."
    )

    lines.extend(repo_focus_lines(reviews_cfg, repo_name))
    lines.extend(
        shared_scenario_focus_lines(
            reviews_cfg,
            repo_name,
            diff_text=diff_text,
            completion_summary=completion_summary,
        )
    )
    lines.extend(
        reuse_check_focus_lines(reviews_cfg, assignment_type=assignment_type)
    )

    if reviews_cfg.reviewer_prompt.strip():
        lines.append("")
        lines.append("## Additional instructions")
        lines.append(reviews_cfg.reviewer_prompt.strip())

    _summary = (completion_summary or "").strip()
    _commits = [m.strip() for m in (commit_messages or []) if m and m.strip()]
    if _summary or _commits:
        # #3112: the worker's own claims about its work — unverified prose,
        # not evidence, but a place a repo-override rule (e.g. vimcode's
        # "state the test was observed RED") can actually be satisfied and
        # checked, instead of pointing at a PR body the worker cannot write.
        lines.append("")
        lines.append("## Worker's own claims (unverified — cross-check against the diff)")
        lines.append("")
        lines.append(
            "The worker cannot edit the PR description or post GitHub "
            "comments directly, so this is everything it said about its own "
            "work. Treat it as a claim to verify, not as evidence on its own "
            "— but a repo-specific rule that requires the worker to *state* "
            "something (e.g. that a new test was observed failing against "
            "unfixed code) is satisfied or violated here, not in the PR body."
        )
        if _summary:
            lines.append("")
            lines.append("### Completion summary")
            lines.append("")
            lines.append(_summary)
            _worker_resolution = parse_issue_resolution(_summary)
            if _worker_resolution.value != "resolved":
                # #3502: the worker itself said this PR does NOT resolve
                # issue #{issue_number} — surface it explicitly rather than
                # leaving it buried in prose, and ask the reviewer to
                # confirm or correct it in their own ISSUE_RESOLUTION line
                # below (see the FORMAT CONTRACT section).
                lines.append("")
                lines.append(
                    f"⚠️ The worker marked this `ISSUE_RESOLUTION: "
                    f"{_worker_resolution.value}` — it does NOT believe this "
                    f"PR fully resolves issue #{issue_number}"
                    + (f" ({_worker_resolution.reason})" if _worker_resolution.reason else "")
                    + ". Confirm or correct this with your own "
                    "`ISSUE_RESOLUTION:` line (see below) — your judgment "
                    "can only make it MORE cautious, never silently reopen "
                    "it as fully resolved without saying why."
                )
        if _commits:
            lines.append("")
            lines.append("### Commit messages")
            lines.append("")
            # get_pr_commit_messages returns commits in chronological order
            # (oldest first) — keep the *newest* ones when capping, since a
            # later commit (e.g. a fix-review round addressing a repo-override
            # rule) is more likely to carry the claim a reviewer needs than
            # the branch's earliest commit.
            omitted_commits = max(0, len(_commits) - MAX_COMMIT_MESSAGES)
            shown_commits = _commits[omitted_commits:]
            for msg in shown_commits:
                # Keep the full message (headline + body), not just the
                # headline — the body is exactly where a worker states a
                # multi-sentence claim (e.g. "Observed RED against unfixed
                # develop."). Render the headline as the bullet and the body
                # as an indented blockquote so multi-line messages stay
                # readable instead of one giant run-on bullet.
                clamped = msg
                if len(clamped) > MAX_COMMIT_MESSAGE_CHARS:
                    clamped = clamped[:MAX_COMMIT_MESSAGE_CHARS] + "\n…[truncated]"
                msg_lines = clamped.splitlines()
                headline, body_lines = msg_lines[0], msg_lines[1:]
                lines.append(f"- {headline}")
                for body_line in body_lines:
                    stripped = body_line.strip()
                    if stripped:
                        lines.append(f"  > {stripped}")
            if omitted_commits > 0:
                lines.append(
                    f"- …and {omitted_commits} earlier commit message(s) omitted "
                    "— inspect the branch's full log directly if needed."
                )

    if diff_text and diff_text.strip():
        # #612: embed the merge-base (three-dot) diff verbatim so the reviewer
        # has nothing to compute — a two-dot/stale-base diff would show
        # already-merged commits as spurious deletions (#546).
        lines.append("")
        lines.append("## Diff to review (authoritative)")
        lines.append(
            "This is the merge-base (three-dot) diff — exactly the branch's own "
            "changes, nothing else. Review THIS. Do NOT compute your own diff; a "
            "two-dot or stale-base diff would show unrelated already-merged "
            "commits as spurious deletions."
        )
        lines.append("")
        lines.append("```diff")
        lines.append(diff_text.strip())
        lines.append("```")

    if native_visible:
        lines.append("")
        _evidence_bodies = list(native_evidence_comment_bodies or [])
        if native_evidence_capture_present(_evidence_bodies):
            lines.append("## Native evidence (#4284/#4286)")
            lines.append("")
            lines.append(
                "This diff changes what a native (non-headless) window "
                "shows. A native-evidence leg already ran and posted the "
                "capture(s) below — look at the captured window state as "
                "part of this review, not just the diff."
            )
            for _body in _evidence_bodies:
                if _NATIVE_EVIDENCE_CAPTURE_HEADING not in _body:
                    continue
                lines.append("")
                lines.append("```")
                lines.append(_body.strip())
                lines.append("```")
        elif native_evidence_producer:
            lines.extend(_native_evidence_missing_lines(repo_name))
        else:
            lines.extend(_native_evidence_unavailable_lines(repo_name))

    if sealed_paths:
        lines.append("")
        # #3180: computed once, shared verbatim with `dispatch_review`'s
        # mechanical short-circuit — see `_sealed_path_violation_lines`'s
        # docstring for why this must be the single source of truth for
        # both consumers.
        _mandatory_sealed_paths, _mandatory_sealed_lines = _sealed_path_violation_lines(
            assignment_type, diff_text, sealed_paths, sealed_entrypoints
        )
        if assignment_type in SEALED_PATH_AUTHOR_TYPES:
            # #1175: for test-author/mock-author, writing under sealed_paths
            # IS the job — the tamper rule inverts. Flag only a touch OUTSIDE
            # the sealed area; a diff confined to it is expected, not tamper.
            if _mandatory_sealed_paths:
                lines.extend(_mandatory_sealed_lines)
            else:
                lines.append(
                    f"## Sealed paths (expected writes for type={assignment_type!r})"
                )
                lines.append("")
                lines.append(
                    f"This is a `type={assignment_type!r}` assignment: writing under "
                    + ", ".join(f"`{p}`" for p in sealed_paths)
                    + " (docs/ORACLE_LOOP.md) is its entire job, not a tamper "
                    "violation. Do **not** request-changes solely because this "
                    "diff touches the sealed acceptance tree — only flag it if the "
                    "diff also touches anything outside that tree."
                )
            if not _mandatory_sealed_paths and any(
                msg.startswith(SEALED_AMENDMENT_APPLY_COMMIT_SUBJECT_PREFIX)
                and "Approved-by:" in msg
                and "Approved-at:" in msg
                for msg in (commit_messages or [])
            ):
                # #4179, docs/ORACLE_LOOP.md "Sealed amendment as data" step
                # 4: a commit with this subject is `coord acceptance
                # apply-amendment` applying bytes a HUMAN already approved
                # (never a model) — expected, not something this diff
                # invented. Scope/tamper (anything outside sealed_paths) is
                # already covered above; the one thing left for the
                # reviewer to judge is the amendment's OWN effect, which
                # this note keeps separate from "is this diff OK".
                lines.append("")
                lines.append("### Sealed-amendment apply commit")
                lines.append("")
                lines.append(
                    "One of the commits above applies a sealed-amendment "
                    "artifact a human approved outside this session "
                    "(`coord acceptance approve-amendment` → "
                    "`apply-amendment`) — its own commit message carries "
                    "`Approved-by:`/`Approved-at:`/`Refs #N` for the issue "
                    "the amendment unblocks. If the sealed suite is red "
                    "after that commit, that is a finding on the issue it "
                    "names, not a defect in this diff: do not request-"
                    "changes asking for the amendment or the sealed suite "
                    "itself to be edited further to make it pass."
                )
            if sealed_entrypoints:
                # #1552: the entry point is sealed, but the allowance on it is
                # narrower than on the suite dir — additive registration only.
                lines.append("")
                lines.append("### Driver entry point — additive registration only")
                lines.append("")
                lines.append(
                    ", ".join(f"`{p}`" for p in sealed_entrypoints)
                    + " is this repo's acceptance driver **entry point** "
                    "(declared as `entrypoint:` on the driver in "
                    "coordinator.yml, #1552) — the crate root the runner "
                    "links slices through, and part of the sealed oracle for "
                    "that reason. A slice file under the sealed tree is "
                    "INVISIBLE to the runner until it is registered there "
                    "(e.g. an `include!(...)` line), so a slice with no "
                    "registration line is dead code that never executes."
                )
                lines.append("")
                lines.append(
                    "- **Expected, do NOT flag:** this diff ADDS registration "
                    "lines for its own new slice files."
                )
                lines.append(
                    "- **request-changes:** the entry-point hunk does anything "
                    "more than that — rewriting, reordering, or deleting "
                    "existing lines, registering files that are not part of "
                    "this slice, or any other edit to that file."
                )
                lines.append(
                    "- **request-changes:** the diff adds slice files under the "
                    "sealed tree but does NOT register them in the entry "
                    "point. Deleting the registration line to make a diff look "
                    "clean is not a fix — it ships a suite that silently "
                    "contributes zero tests."
                )
        else:
            if _mandatory_sealed_paths:
                lines.extend(_mandatory_sealed_lines)
            else:
                lines.append("## Sealed paths (do not touch)")
                lines.append("")
                lines.append(
                    "This repo's acceptance oracle is sealed by policy: "
                    + ", ".join(f"`{p}`" for p in sealed_paths)
                    + ". If the diff modifies any of them, **request-changes** — "
                    "this is a hard rule, not a suggestion (docs/ORACLE_LOOP.md)."
                )

    if additive_only_entrypoints:
        # #3509: unlike sealed_paths above, this one applies to EVERY
        # assignment type the same way — there is no "the author's job is
        # to write here" inversion, since no assignment type's job is ever
        # editing an existing step. Computed via the same helper
        # `dispatch_review`'s mechanical short-circuit uses — see
        # `_lane_entrypoint_violation_lines`'s docstring.
        lines.append("")
        _weakened_paths, _weakened_lines = _lane_entrypoint_violation_lines(
            diff_text, additive_only_entrypoints
        )
        if _weakened_paths:
            lines.extend(_weakened_lines)
        else:
            lines.append("## Smoke-spec entry point — additive only, not sealed")
            lines.append("")
            lines.append(
                ", ".join(f"`{p}`" for p in additive_only_entrypoints)
                + " is this repo's Tier-2 lane-kind acceptance driver entry "
                "point (#3509) — a `coord bugbash` (#3487) smoke spec every "
                "fix is expected to grow, not a sealed oracle. Do **not** "
                "request-changes solely because this diff adds new steps or "
                "new spec files beside it — that is expected and welcome."
            )
            lines.append("")
            lines.append(
                "- **Expected, do NOT flag:** new steps, or new spec files "
                "beside this entry point."
            )
            lines.append(
                "- **request-changes:** the diff removes or rewrites an "
                "existing step, loosens an `expect_*` field, raises a "
                "latency budget, or shortens an idle window — any of which "
                "weakens a regression check `coord bugbash` already "
                "depends on."
            )

    if coordinator_doc_paths:
        # #2966: "only the coordinator writes docs" was prose-only — nothing
        # backstopped it structurally, and two workers independently
        # rewrote the same CLAUDE.md section in the same week, producing a
        # semantic (prose) merge conflict that stalled a five-issue chain.
        # This rule never inverts by assignment_type (unlike sealed_paths
        # above): no dispatched worker type's job is ever editing the
        # repo's own rulebook.
        lines.append("")
        # #3180: computed via the same helper `dispatch_review`'s mechanical
        # short-circuit uses — see `_coordinator_doc_violation_lines`.
        touched_docs, doc_lines = _coordinator_doc_violation_lines(
            diff_text, coordinator_doc_paths
        )
        if touched_docs:
            lines.extend(doc_lines)
        else:
            lines.append("## Coordinator-owned docs (do not touch)")
            lines.append("")
            lines.append(
                "This repo reserves "
                + ", ".join(f"`{p}`" for p in coordinator_doc_paths)
                + " for the coordinator (#2966). If the diff modifies any of "
                "them, **request-changes** — this is a hard rule, not a "
                "suggestion, regardless of assignment type."
            )

    if gate_a_exempt_warning:
        # #3202: advisory only — never a mandatory request-changes banner,
        # unlike the sealed-path/coordinator-doc sections above. Exempting
        # acceptance slices on a milestone with a signed Gate-A contract can
        # be the right call; this just makes sure the reviewer sees the same
        # trade-off text the pre-dispatch guard and `coord doctor`/`coord
        # gates` show, instead of the contract's behaviours going unverified
        # by anything but a human at the UAT gate with nobody having said so.
        lines.append("")
        lines.append("## Gate-A contract exempts acceptance slices (#3202)")
        lines.append("")
        lines.append(gate_a_exempt_warning)
        lines.append(
            "Not a blocking finding on its own — note it in your review "
            "(non-blocking) so it's visible, rather than silently passing "
            "over it."
        )

    if exempt_dependency_warnings:
        # #3212: same advisory posture as the #3202 block above — an unmet
        # dependency is a fact about an EARLIER exemption, not a defect in
        # this diff, so it's surfaced, never a mandatory request-changes.
        lines.append("")
        lines.append("## An acceptance exemption's promise is unmet (#3212)")
        lines.append("")
        for warning in exempt_dependency_warnings:
            lines.append(warning)
            lines.append("")
        lines.append(
            "Not a blocking finding on its own — note it in your review "
            "(non-blocking) so it's visible, rather than silently passing "
            "over it."
        )

    lines.append("")
    lines.append("## What to do")
    lines.append("")
    if review_iteration > 0:
        # #476: re-review. A prior round requested changes and the worker
        # pushed fix commits. Scope to the fix delta — do NOT re-review the
        # whole PR from scratch, and do NOT raise NEW non-blocking nits on
        # already-accepted code. Only a genuine bug or an unaddressed
        # previously-requested change should block.
        lines.append(
            f"**This is re-review iteration {review_iteration}.** A previous "
            "review requested changes and the worker has pushed fix commits "
            "since then. Scope your review to those fixes — do NOT re-review "
            "the entire PR from scratch."
        )
        lines.append("")
        lines.append(
            "1. See what changed since the last review: "
            f"`git fetch origin && git log --oneline {_diff_base_ref}..."
            f"origin/{branch or 'HEAD'}`. The most recent commit(s) are the fix "
            "for the last review round — concentrate there."
        )
        lines.append(
            "2. Verify the previously-requested changes were correctly made and "
            "that the fix commits introduce no regressions."
        )
        lines.append(
            "3. **Do NOT raise new non-blocking nits on unchanged, "
            "already-reviewed code.** Block (`request-changes`) ONLY for a "
            "genuine bug or a previously-requested change that was not "
            "addressed. If the fix is correct and you only have minor polish "
            "suggestions, **approve** and list them as non-blocking notes — "
            "the coordinator will not dispatch another fix round for "
            "non-blocking findings."
        )
        lines.append(
            "4. **A finding in the issue-context digest above marked "
            "`✅ RESOLVED` is settled, not outstanding** — a previous review "
            "round approved the issue with that item explicitly carried "
            "forward and waived (e.g. a worker-unfixable AC). It is no longer "
            "\"a previously-requested change that was not addressed\"; do "
            "not re-raise it as blocking unless you have independently found "
            "it broken again in the current diff."
        )
    elif pr_number is not None:
        if diff_text and diff_text.strip():
            lines.append(
                "1. Review the diff in the '## Diff to review' section above "
                "(already fetched for you — the merge-base diff)."
            )
        else:
            lines.append(
                f"1. Get the diff: `git fetch origin && git diff {_diff_base_ref}..."
                f"origin/{branch or 'HEAD'}` or ask the coordinator for the diff."
            )
        lines.append("2. Run the project's test suite.")
        lines.append("3. Review the diff against the checklist above.")
    else:
        if diff_text and diff_text.strip():
            lines.append(
                "1. Review the diff in the '## Diff to review' section above "
                "(already fetched for you — the merge-base diff)."
            )
        else:
            lines.append(
                f"1. The worker pushed branch `{branch}` but no PR was opened. "
                f"Get the diff: `git fetch origin && git diff {_diff_base_ref}..."
                f"origin/{branch or '<branch>'}`. Always diff against `origin/` after "
                "fetching — a local base ref may be stale and would sweep in unrelated "
                "already-merged commits."
            )
        lines.append("2. Run the project's test suite.")
        lines.append("3. Review the diff against the checklist above.")
    lines.append("")
    lines.append(
        "4. Before you end your session, record your verdict TWICE — belt "
        "and braces, neither step substitutes for the other. FIRST, if the "
        "environment variable `COORD_ASSIGNMENT_ID` is set, write your full "
        "findings to a file and run `coord report-result --assignment "
        '"$COORD_ASSIGNMENT_ID" --status done --verdict '
        "approve|request-changes --body-file <file>` — this writes straight "
        "to the coordinator's board and is the authoritative record. If "
        "`COORD_ASSIGNMENT_ID` is unset, `coord` errors, or it's not on "
        "your PATH, say so plainly and move on to the required backup "
        "below regardless. THEN, at the END of your session, ALWAYS ALSO "
        "output your findings in this exact format as the PATH-independent "
        "backup (the coordinator will post the review to GitHub on your "
        "behalf — do NOT run any `gh` commands):"
    )
    lines.append("")
    lines.append("```")
    lines.append("REVIEW_VERDICT: approve")
    lines.append("REVIEW_BODY:")
    lines.append("ISSUE_RESOLUTION: resolved")
    lines.append("<your full review text in markdown>")
    lines.append("END_REVIEW")
    lines.append("```")
    lines.append("")
    lines.append("Use `REVIEW_VERDICT: request-changes` if changes are needed.")
    # #3502: ISSUE_RESOLUTION is a SEPARATE judgment from REVIEW_VERDICT —
    # code quality and "does this actually fix the reported bug" are
    # different questions. A PR can be well-written, pass review, AND still
    # not resolve the issue (root cause lives elsewhere, this is
    # investigation-only, only one hypothesis was ruled out). Merging it
    # auto-closes the issue unless you say otherwise HERE.
    lines.append("")
    lines.append(
        "ALSO include an `ISSUE_RESOLUTION:` line inside `REVIEW_BODY:` "
        "(shown above, defaulting to `resolved`) — one of `resolved` | "
        "`partial` | `investigation`:"
    )
    lines.append(
        "- `resolved` — merging this PR fully fixes issue "
        f"#{issue_number}. The default; say nothing extra if this is true."
    )
    lines.append(
        "- `partial` — this PR makes real progress but issue "
        f"#{issue_number}'s own problem is NOT fixed yet (e.g. the root "
        "cause is in another repo and only a dependent half of the fix "
        "landed here). Add `— <what remains>` after the value, e.g. "
        "`ISSUE_RESOLUTION: partial — root cause is a quadraui gap, "
        "blocked on upstream (BLOCKED_ON_UPSTREAM marker) and must land "
        "before this can close`."
    )
    lines.append(
        "- `investigation` — this PR is investigation-only (no production "
        "change, or only one hypothesis ruled out) — the bug is exactly "
        "as unresolved as before. Say what remains after the dash, same "
        "as `partial`."
    )
    lines.append(
        "If the worker's own completion summary above already flagged "
        "`partial`/`investigation`, your own line can only confirm it or "
        "make it MORE cautious, never silently revert it to `resolved` "
        "without saying why that worker claim was wrong."
    )
    # #3676: cross-repo gaps are filed by the coordinator from the worker's
    # `BLOCKED_ON_UPSTREAM` marker — a reviewer must never demand a
    # `PENDING_*` prose draft (vimcode#1869's blocking finding was exactly
    # that draft's absence, costing a fix round of prose per gap).
    lines.append("")
    lines.append(UPSTREAM_GAP_REVIEW_RULE)
    # #1456: the coordinator's #476 gate (an advisory-only request-changes must
    # not burn another fix round) counts bullets under the body's section
    # headings, and since #1456 it fails CLOSED — an unparseable body keeps the
    # reviewer's verdict verbatim. Say so here as well as in
    # REVIEWER_SYSTEM_PROMPT: without an explicit blocking section the gate can
    # never fire, so every advisory review costs a full fix+re-review round.
    lines.append("")
    lines.append(
        "BODY STRUCTURE — the markdown body MUST use these three headings, "
        "always all three, with every finding as a `- ` bullet under one of "
        "them: `## Blocking findings`, `## Non-blocking concerns`, `## Nits`. "
        "Write the single line `None.` under a heading with nothing under it. "
        "These sections are machine-counted: an explicitly empty blocking "
        "section is how you tell the coordinator your objections are advisory "
        "and no fix round is needed, and a body it cannot read is treated as "
        "blocking. Never state a blocking objection only in prose outside "
        "these sections."
    )
    # #1346: the three marker lines are a machine contract, not prose. The
    # surrounding briefing is Markdown and the body placeholder invites
    # Markdown, so reviewers have emitted `**REVIEW_VERDICT: request-changes**`
    # — which the parser rejected outright, silently dropping a complete
    # review. State the constraint and show the failing string; a negative
    # example is what actually stops the drift.
    lines.append("")
    lines.append(
        "FORMAT CONTRACT — the three marker lines "
        "(`REVIEW_VERDICT:`, `REVIEW_BODY:`, `END_REVIEW`) are parsed by "
        "machine. Each must start at the beginning of its own line as "
        "literal plain text, with NO Markdown decoration: no `**bold**`, no "
        "backticks, no `#` heading marks, no list bullet. "
        "`**REVIEW_VERDICT: request-changes**` is WRONG. "
        "`REVIEW_VERDICT: request-changes` is right. The review BODY between "
        "the markers may be Markdown — the marker lines may not. "
        "`END_REVIEW` is a HARD REQUIREMENT: an otherwise-complete, correct "
        "review with no `END_REVIEW` line is discarded in its entirety, not "
        "recorded with a best guess — so write `END_REVIEW` even if your "
        "review prose already feels finished. Before you finish, re-read "
        "your last message and confirm the verdict line begins with "
        "`REVIEW_VERDICT:` with nothing preceding it, AND that the very "
        "last line is `END_REVIEW`."
    )
    lines.append("")
    lines.append(SELF_REPORTED_MARKER_RULE)

    return "\n".join(lines)


# ── Dispatch ────────────────────────────────────────────────────────────────

def _find_or_open_pr(
    repo_github: str,
    *,
    branch: str,
    default_branch: str,
    issue_number: int,
    issue_title: str,
    assignment_type: str = "work",
    completion_summary: str | None = None,
    ride_along_members: Sequence[int] = (),
) -> dict | None:
    """Return {number, url, existed} for a PR on `branch`, opening one if needed.

    Returns None when neither lookup nor open works — caller continues without
    a PR-targeted review (falls back to branch-diff review).

    *assignment_type* decides the PR-body keyword (#1077): for types in
    :data:`coord.models.CLOSES_ISSUE_TYPES` (``"work"``), ``issue_number`` is
    the issue this PR resolves, so the body carries the closing keyword
    ``Closes #N`` and GitHub auto-closes it on merge. For any other
    WORK_LIKE type — notably ``"mock-author"`` (Gate A), whose
    ``issue_number`` is the milestone's *tracking* issue, not something the
    PR resolves — the body uses the non-closing ``Refs #N`` so the tracking
    issue still gets a discoverable backlink but does not flip to closed
    when the contract PR merges.

    #3502: *completion_summary* — the worker's own final message, already
    captured on ``Assignment.completion_summary`` by the time a PR opens —
    is scanned for an ``ISSUE_RESOLUTION:`` marker via
    :func:`coord.models.parse_issue_resolution`. Even for an otherwise
    ``CLOSES_ISSUE_TYPES`` type, a worker who marked the issue
    "partial"/"investigation" gets ``Refs #N`` here too, so the PR body
    GitHub reads at merge time never carries a closing keyword this
    worker's own final message said was wrong. This is the EARLY half of
    the decision (only the worker's claim exists yet — review hasn't run);
    `coord.merge_queue.process` re-derives the FINAL keyword at actual
    merge time with the reviewer's judgment folded in too (#3502).

    #4246 (part 8, #4220 Phase 2): *ride_along_members* — every sibling
    issue number bundled onto this ONE leg (`coord.state.
    load_ride_along_for_anchor`) — each gets its own ``<keyword> #M`` line
    right after the anchor's, using the SAME keyword the anchor got above
    (never re-derived per member: one worker, one ``ISSUE_RESOLUTION``,
    one keyword for the whole leg). GitHub only auto-closes an issue whose
    OWN keyword line is present in the body, so a member omitted here would
    never close even though the worker's diff resolved it. The merge-time
    downgrade (`coord.merge_queue.find_closing_references`/
    `downgrade_closing_keywords`) scans the body text for the open-children
    (#1196) and epic (#1318) checks, so those apply to every line here
    unchanged; the `ISSUE_RESOLUTION` (#3502) check additionally treats
    every rider the SAME as the anchor's own line (`coord.merge_queue.
    process`'s `_rider_issue_numbers`), since a rider's `Closes #M` line
    carries the identical worker+reviewer verdict the anchor's line does.
    Empty by default: an anchor with no riders gets a byte-identical body
    to pre-#4246.
    """
    try:
        existing = github_ops.find_pr_for_branch(repo_github, branch)
    except RuntimeError:
        existing = None
    if existing is not None:
        return {
            "number": existing["number"],
            "url": existing.get("url"),
            "existed": True,
        }
    resolution = parse_issue_resolution(completion_summary)
    keyword = (
        "Closes"
        if assignment_type in CLOSES_ISSUE_TYPES and resolution.value == "resolved"
        else "Refs"
    )
    member_lines = "".join(
        f"{keyword} #{member}\n" for member in ride_along_members
    )
    try:
        return github_ops.create_pr(
            repo_github,
            base=default_branch,
            head=branch,
            title=f"#{issue_number}: {issue_title}",
            body=(
                f"{keyword} #{issue_number}\n"
                f"{member_lines}"
                f"\nAutomated PR opened by coordinator for review of issue #{issue_number}."
            ),
        )
    except RuntimeError:
        return None


def _ride_along_members_for_pr(completed: Assignment) -> list[int]:
    """The ``member_issue`` numbers *completed*'s PR body should also carry
    a closing-keyword line for.

    `[]` for anything other than ``type="work"`` — a `mock-author`/
    `test-author` assignment can share an issue number with a ride-along
    anchor's milestone-tracking issue, but that leg never implemented the
    riders, so its PR must not pick up a line for them (#4246 review,
    non-blocking concern 5). Shared by :func:`open_pr_for_completed_work`
    (the early #2844 PR-open) and :func:`dispatch_review`'s own `pr_lookup`
    call (the late PR-open/find that happens whenever the early one did
    not — #4246 review blocking finding: that call site used to pass no
    members at all) so a PR opened down either path lists the identical
    riders, using the same `state="riding"`/`position` filter the Work
    briefing itself used (`coord.state.riding_members_for_anchor`).
    """
    if completed.type != "work" or not completed.issue_number:
        return []
    from coord.state import riding_members_for_anchor  # noqa: PLC0415

    return [
        member.member_issue
        for member in riding_members_for_anchor(
            completed.repo_name, completed.issue_number
        )
    ]


def _resolve_pr_base_branch(
    completed: Assignment,
    repo,
    *,
    milestone_fetcher=None,
) -> tuple[str, int | None]:
    """Resolve the PR base branch for `completed` (#1077's develop_branch /
    milestone routing).

    Shared by :func:`dispatch_review` and :func:`dispatch_pending_pr_opens`
    (#2844) so an early PR-open and the later review dispatch always agree
    on the base — opening against the wrong base would surface as a PR that
    `find_pr_for_branch` still finds, but whose diff nobody intended.

    Returns ``(base_branch, milestone_number)``. The milestone number is
    ``None`` both when the repo never opted into ``develop_branch`` (no
    fetch is attempted here at all) and when the fetch ran and found none —
    a caller that needs to tell those two apart checks
    ``getattr(repo, "develop_branch", None)`` itself, same as this function
    does (:func:`dispatch_review` does, to decide whether this fetch already
    covers its own milestone lookup or a separate one is needed, #4189).
    """
    base_branch = repo.default_branch
    milestone_number = None
    if getattr(repo, "develop_branch", None):
        from coord.branch_model import resolve_base_branch  # noqa: PLC0415

        fetch_milestone = milestone_fetcher or _fetch_issue_milestone_number
        milestone_number = fetch_milestone(repo.github, completed.issue_number)
        base_branch = resolve_base_branch(repo, milestone_number)
    return base_branch, milestone_number


def _fetch_gate_a_exempt_warning(
    repo: Repo,
    config: Config,
    milestone_number: int | None,
    *,
    file_fetcher=None,
) -> str | None:
    """(#3202) Thin wrapper over :func:`coord.acceptance.fetch_gate_a_exempt_warning`
    — kept as a module-level name here (rather than inlined at the one call
    site below) purely so existing callers/tests that import
    ``coord.review._fetch_gate_a_exempt_warning`` directly keep working.

    #3202 review: the fetch-and-detect logic used to live here directly and
    was the ONLY wired caller of ``coord.acceptance``'s detection helpers —
    `coord.diagnose.gate_a_exempt_exposure_lines` and `coord gates` (see
    :func:`coord.gates.build_gate_report`) now share the exact same fetch
    loop via that one function instead of each re-deriving it, so a future
    edit to the fetch/candidate-resolution rules can't update this copy and
    silently leave the others stale.
    """
    from coord.acceptance import fetch_gate_a_exempt_warning  # noqa: PLC0415

    return fetch_gate_a_exempt_warning(
        config, repo, milestone_number, file_fetcher=file_fetcher,
    )


def _fetch_exempt_dependency_warnings(
    repo: Repo,
    config: Config,
    milestone_number: int | None,
    *,
    file_fetcher=None,
    issue_is_closed=None,
) -> list[str]:
    """(#3212) Thin wrapper over
    :func:`coord.acceptance.fetch_exempt_dependency_warnings` — sibling to
    :func:`_fetch_gate_a_exempt_warning` immediately above, same "keep a
    module-level name here so a test can stub it without reaching into
    ``coord.acceptance``" rationale, and same discipline: this is the only
    place :func:`build_review_briefing`'s *exempt_dependency_warnings* input
    gets computed, never re-derived at the call site.
    """
    from coord.acceptance import fetch_exempt_dependency_warnings  # noqa: PLC0415

    return fetch_exempt_dependency_warnings(
        config, repo, milestone_number,
        file_fetcher=file_fetcher, issue_is_closed=issue_is_closed,
    )


def _fetch_oracle_loop_contract_note(
    repo: Repo,
    config: Config,
    milestone_number: int | None,
    issue_number: int,
    *,
    file_fetcher=None,
) -> str | None:
    """(#3212 "Related mitigation") Thin wrapper over
    :func:`coord.acceptance.fetch_oracle_loop_contract_note` — sibling to
    :func:`_fetch_gate_a_exempt_warning` / :func:`_fetch_exempt_dependency_warnings`
    immediately above, same "keep a module-level name here so a test can
    stub it without reaching into ``coord.acceptance``" rationale, and same
    discipline: this is the only place :func:`build_review_briefing`'s
    *oracle_contract_note* input gets computed, never re-derived at the call
    site.
    """
    from coord.acceptance import fetch_oracle_loop_contract_note  # noqa: PLC0415

    return fetch_oracle_loop_contract_note(
        config, repo, milestone_number, issue_number, file_fetcher=file_fetcher,
    )


def _fetch_tranche_convention_note(
    repo: Repo,
    milestone_number: int | None,
    *,
    open_issue_lister=None,
    closed_epic_lister=None,
) -> str | None:
    """(#4189) Resolve *milestone_number*'s tracking (epic) issue and return
    :func:`extract_tranche_convention` of its body — or ``None`` when there
    is no milestone, no tracking issue is found under it, the section is
    absent/empty, or the fetch failed.

    Kept as a module-level name, sibling to :func:`_fetch_gate_a_exempt_warning`
    / :func:`_fetch_oracle_loop_contract_note` above, same rationale: a test
    can stub the two fetchers directly without reaching into
    :mod:`coord.github_ops`. Takes *milestone_number* already resolved
    rather than an *issue_number* it would re-resolve: its one caller
    (:func:`dispatch_review`) resolves that number independently of
    ``config.acceptance.has_driver`` — "has an acceptance driver" is not a
    proxy for "the epic declared a tranche convention", so this is resolved
    for every repo. It reuses whichever milestone fetch already ran
    earlier in that dispatch (the ``develop_branch`` fetch, or the Gate-A
    advisories' fetch) when one is in hand, and pays exactly one fresh `gh`
    round-trip otherwise.

    Resolves the tracking issue the SAME way :func:`coord.plans.
    find_tracking_issue` already does everywhere else this fleet needs that
    reverse lookup (milestone → epic) — open issues plus closed epics,
    filtered to the one carrying :data:`coord.milestone_order.
    TRACKING_ISSUE_LABEL` under this milestone — rather than re-deriving a
    second, independent "which issue is the epic" rule here (CLAUDE.md:
    "one question, one answer"). Both ``get_open_issues``/``get_closed_epics``
    already request ``body`` on every item, so this needs no extra `gh`
    call beyond the two list fetches to get the tracking issue's body too.

    *open_issue_lister*/*closed_epic_lister* default to
    :func:`coord.github_ops.get_open_issues` / :func:`~coord.github_ops.
    get_closed_epics`; inject stubs in tests so this advisory lookup never
    shells out live. Fail-open, same posture as every other best-effort
    fetch ahead of a review briefing: a missing milestone, no tracking
    issue, or a transient fetch failure all return ``None`` rather than
    raise — advisory surfacing, never a gate.
    """
    if milestone_number is None:
        return None

    from coord.plans import find_tracking_issue  # noqa: PLC0415

    list_open = open_issue_lister or github_ops.get_open_issues
    list_closed = closed_epic_lister or github_ops.get_closed_epics
    try:
        candidates = list_open(repo.github) + list_closed(repo.github)
    except Exception:  # noqa: BLE001 — fail-open: advisory, never blocking
        return None

    tracking = find_tracking_issue(milestone_number, candidates)
    if tracking is None:
        return None
    return extract_tranche_convention(tracking.get("body") or "")


def open_pr_for_completed_work(
    completed: Assignment,
    config: Config,
    *,
    pr_lookup=_find_or_open_pr,
    milestone_fetcher=None,
    commits_ahead_checker=None,
) -> dict | None:
    """Open (or find) the PR for `completed` as soon as its branch is pushed
    (#2844), instead of waiting until review dispatch — which itself waits
    for the Test/smoke leg to finish, ~20 minutes later.

    Opening this early is what lets GitHub's ``pull_request`` CI run overlap
    the smoke leg and the review leg instead of being serialised after both
    — the ~25-minute median dead time #2844 measured across 8 issues.

    Returns the ``{number, url, existed}`` dict `pr_lookup` (default
    :func:`_find_or_open_pr`) returns, or ``None`` when a PR should not be
    opened yet: no repo config, no branch, the branch has 0 commits ahead of
    its base (#1534's zero-commit gate, applied here too so an empty branch
    never gets a PR), or `pr_lookup` itself fails.

    #4246 (part 8, #4220 Phase 2): resolves `completed`'s own ride-along
    members (:func:`_ride_along_members_for_pr`) and passes them to
    `pr_lookup` as *ride_along_members* — `_find_or_open_pr` adds one
    closing-keyword line per member, right after the anchor's own line.
    `[]` for an anchor with no riders, which keeps the PR body byte-
    identical to pre-#4246. `dispatch_review`'s own `pr_lookup` call resolves
    the same members the same way, so a PR opened down either path lists
    the identical riders.

    Stores the resulting URL on ``completed.pr_url`` as a side effect, purely
    so a caller scanning the board can skip a row without a fresh GitHub
    round-trip (see :func:`dispatch_pending_pr_opens`). This is advisory
    only: `dispatch_review`'s own `pr_lookup` call and the merge phase's
    `create_pr` both re-resolve the PR from GitHub
    (``github_ops.find_pr_for_branch``) rather than trusting a cached field,
    so a stale or missing ``pr_url`` here can never cause a duplicate PR —
    it can only cost one redundant lookup.
    """
    repo = config.repo(completed.repo_name)
    if repo is None or not completed.branch:
        return None

    base_branch, _ = _resolve_pr_base_branch(
        completed, repo, milestone_fetcher=milestone_fetcher
    )

    # #1534: same zero-commit gate `dispatch_review` applies — never open a
    # PR for a branch that (as far as GitHub can confirm) carries no commits
    # over its base. Fail-open: `commits_ahead_checker` returns `None` (never
    # a bare 0) on any lookup failure, so a transient `gh` blip can't block a
    # legitimate early PR-open.
    _ahead_check = commits_ahead_checker or github_ops.branch_commits_ahead
    _ahead = _ahead_check(repo.github, base_branch, completed.branch)
    if _ahead == 0:
        return None

    # #4246 (part 8, #4220 Phase 2): every sibling still bundled onto this
    # anchor's leg — the anchor's PR closes every one of them, not just the
    # anchor itself, since they were all implemented in this one leg. See
    # :func:`_ride_along_members_for_pr` for the shared filter/order this
    # and `dispatch_review`'s own `pr_lookup` call both use.
    ride_along_members = _ride_along_members_for_pr(completed)

    try:
        pr = pr_lookup(
            repo.github,
            branch=completed.branch,
            default_branch=base_branch,
            issue_number=completed.issue_number,
            issue_title=completed.issue_title,
            assignment_type=completed.type,
            completion_summary=completed.completion_summary,
            ride_along_members=ride_along_members,
        )
    except Exception:  # noqa: BLE001 — best-effort; dispatch_review retries later
        log.warning(
            "[pr-open] %s: pr_lookup raised opening/finding a PR for branch "
            "%r — will retry from dispatch_review or the next pass",
            completed.assignment_id, completed.branch, exc_info=True,
        )
        return None

    if pr:
        completed.pr_url = pr.get("url")
    return pr


def dispatch_pending_pr_opens(
    board: Board,
    config: Config,
    *,
    pr_lookup=_find_or_open_pr,
    milestone_fetcher=None,
    commits_ahead_checker=None,
) -> list[Assignment]:
    """Bulk PR-open pass (#2844) — open a PR the instant a work leg pushes a
    branch, rather than waiting for review dispatch to do it after the
    Test/smoke leg finishes.

    Scans `board.completed` for work-like rows that are ``status="done"``
    (a work leg that never reaches "done" never appears here, so a failed
    work leg can never leave an orphan PR open — #2844's "failed work legs"
    requirement), carry a branch, and have no `pr_url` recorded yet. Both
    `reconcile()` and `coord notify` are expected to route through here every
    pass — the same bulk-choke-point shape as
    :func:`coord.smoke.dispatch_pending_smoke` and
    :func:`dispatch_pending_reviews` — so a row missed on an earlier pass (no
    repo config yet, a transient `gh` failure) is retried automatically.

    Gated on ``reviews.enabled``/``reviews.auto_dispatch``: this path exists
    solely to feed `dispatch_review`'s own PR lookup earlier, so when reviews
    are off there is no reason to open a PR ahead of anything.

    Idempotent by construction: `pr_lookup` (`_find_or_open_pr`) always
    checks `find_pr_for_branch` before creating, and both `dispatch_review`
    and the merge phase's `create_pr` do the same — so calling this every
    tick, including after review dispatch already opened the PR itself, only
    ever finds the existing one.

    Returns the `completed` `Assignment`s a PR was opened/found for this
    pass. The caller is responsible for persisting the board (only `pr_url`
    is mutated on `board`-owned rows).
    """
    if not (config.reviews.enabled and config.reviews.auto_dispatch):
        return []

    opened: list[Assignment] = []
    for completed in board.completed:
        if completed.type not in WORK_LIKE_TYPES:
            continue
        if completed.status != "done":
            continue
        if not completed.branch:
            continue
        if completed.pr_url:
            continue
        repo = config.repo(completed.repo_name)
        if repo is None:
            continue
        # #522-style chokepoint: never open a PR for work GitHub already
        # considers finished (issue closed / a PR already merged) — mirrors
        # dispatch_review's own terminal check so a stray late pass can't
        # reopen a PR against dead work.
        if github_ops.work_is_terminal(
            repo.github,
            completed.issue_number,
            completed.branch,
            trust_issue_closed=trust_issue_closed_for(completed.type),
        ):
            continue
        pr = open_pr_for_completed_work(
            completed,
            config,
            pr_lookup=pr_lookup,
            milestone_fetcher=milestone_fetcher,
            commits_ahead_checker=commits_ahead_checker,
        )
        if pr:
            opened.append(completed)

    return opened


def _fetch_agent_advertised_repos(
    host: str,
    port: int = AGENT_PORT,
    *,
    timeout: float = 2.0,
) -> list[str] | None:
    """Query an agent's ``/health`` endpoint and return the repos it handles.

    Returns a list of repo names (strings) when the agent is reachable and
    returns well-formed JSON; returns ``None`` on *any* failure so callers
    can **fail-open** — never exclude a machine solely because its health probe
    hiccuped or timed out.

    The short *timeout* (default 2 s) is intentional: this is a preventative
    pre-filter, not a blocking gate.  If the agent is slow to respond, skip
    the filter and rely on the fall-through loop in ``dispatch_review`` to
    surface a definitive rejection.
    """
    url = f"http://{host}:{port}/health"
    try:
        resp = httpx.get(url, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            repos = data.get("repos")
            if isinstance(repos, list):
                return [str(r) for r in repos]
    except Exception:  # noqa: BLE001 — fail-open: any network or parse error
        pass
    return None


def _fetch_agent_claude_credential_ok(
    host: str, port: int = AGENT_PORT, *, timeout: float = 2.0,
) -> bool:
    """Query an agent's ``/health`` and report whether its claude credential
    can authenticate (#3371) — the review-dispatch default for
    *credential_fetcher*, mirroring `_fetch_agent_advertised_repos` above
    byte-for-byte: same endpoint, same short timeout, same fail-open
    contract (`coord.network.claude_credential_reachable` IS this same
    probe; a separate copy lives here only because this module already
    open-codes its own `/health` GET for the repos check and a caller
    injecting a stub for one should not have to also stub the other).

    Returns ``True`` ("still routable") on any network/parse failure or a
    `tool_versions` block that's missing/unknown — never exclude a machine
    solely because its health probe hiccuped. Returns ``False`` only when
    the probe succeeds and positively reports the credential dead — the
    live signal `coord doctor` already renders as ``✗ claude: ...``, now
    consulted BEFORE a review is routed instead of only discovered from
    the #3367 incident's $0 turn-1 failures.
    """
    url = f"http://{host}:{port}/health"
    try:
        resp = httpx.get(url, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            from coord.prereqs import claude_credential_ok  # noqa: PLC0415

            tool_versions = data.get("tool_versions")
            return claude_credential_ok(
                tool_versions if isinstance(tool_versions, dict) else None
            )
    except Exception:  # noqa: BLE001 — fail-open: any network or parse error
        pass
    return True


def _record_terminal_mechanical_verdict(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    repo,
    pr: dict | None,
    candidates: list[tuple[Machine, bool]],
    reason: str,
    summary: str,
    body: str,
    log_label: str,
    now: float | None,
) -> Assignment:
    """(#3180, generalised for #3674 review round 1) The ONE terminal-write
    seam every mechanically-recorded request-changes verdict goes through —
    record a MANDATORY request-changes verdict directly, WITHOUT ever
    dispatching a reviewer session, the "detected before dispatch, then
    re-derived by a full review leg" waste #3180 closed first.

    #3674 review round 1 (blocking, "one question, one answer" / #2096):
    this used to be two independently-maintained near-duplicates —
    ``_record_mechanical_review_verdict`` (#3180: sealed-path/coordinator-
    doc tamper) and ``_record_prereview_gate_verdict`` (#3674: the
    script-checked mechanical gate) — that answered the exact same
    question ("record a mechanical request-changes verdict for a completed
    leg without ever dispatching a review") with separately-copied
    ``Assignment``/``ResultRecord`` construction. A future change to
    either shape only had to land at one of the two call sites to silently
    diverge the other. Both callers below now build their own *reason*/
    *summary*/*body* text and delegate the actual terminal write here.

    Inserts a real ``type="review"`` row (so every existing surface that
    scans board rows for a review's own verdict — ``coord gates``, the merge
    gate's ``scan_approved_reviews``, ``coord drive``'s request-changes fix
    dispatch — sees this exactly like a real reviewer's output) and
    immediately finalizes it through :func:`coord.issue_store.post_result`,
    the SAME seam ``coord report-result --verdict`` uses when a human
    relays a verdict that didn't come from a fresh reviewer self-report.
    That seam already: persists ``review_verdict`` plus ``verdict_source``/
    ``verdict_source_reason`` (#1956) after validating the pairing, posts
    the findings to the issue so the worker sees the same actionable text a
    reviewer would have posted, AND releases this work assignment's
    review-dispatch claim (the #3113 chokepoint in
    :func:`coord.issue_store._update_local_state`) — exactly the cleanup a
    real review's own terminal write performs. Reusing it here means this
    mechanical path can never drift from what a relayed verdict already
    does.

    Then propagates the verdict onto the parent work row via
    :func:`coord.auto_loop.propagate_review_verdict` (``refresh_merge_queue
    =False`` — a request-changes verdict can never satisfy
    ``has_approved_review``, so there is nothing for the merge queue to
    refresh), the same bookkeeping-only half of
    :func:`coord.auto_loop.process_review_completion` a real request-changes
    verdict runs before it decides whether to dispatch a fix worker.
    Deliberately does NOT call ``_dispatch_fix_for_review`` — a human (or
    the next ``coord drive``/``coord fix`` pass) picks the request-changes
    verdict up from here exactly as it would after any other request-changes
    review; this function's contract is "do what a real review's terminal
    write does," not "also commission the fix round."

    *candidates* is the same ranked reviewer-candidate list
    :func:`dispatch_review` already computed for the (now skipped) HTTP
    dispatch loop — the best-ranked candidate is attributed as the
    "reviewer" machine on the synthetic row (bookkeeping only; nothing is
    ever sent to it).
    """
    from coord.auto_loop import propagate_review_verdict  # noqa: PLC0415
    from coord.issue_store import ResultRecord, post_result  # noqa: PLC0415
    from coord.state import record_dispatched_assignment  # noqa: PLC0415

    attributed_machine = candidates[0][0].name
    review_assignment_id = uuid.uuid4().hex[:12]
    dispatched_at = now if now is not None else time.time()

    review_assignment = Assignment(
        machine_name=attributed_machine,
        repo_name=completed.repo_name,
        issue_number=completed.issue_number,
        issue_title=f"[review] {completed.issue_title}",
        files_allowed=[],
        files_forbidden=[],
        briefing=body,
        assignment_id=review_assignment_id,
        status="running",
        branch=completed.branch,
        pr_url=pr.get("url") if pr else None,
        dispatched_at=dispatched_at,
        type="review",
        review_target=str(pr["number"]) if pr else completed.branch,
        review_of_assignment_id=completed.assignment_id,
        for_issue_number=completed.for_issue_number,
    )
    board.completed.append(review_assignment)
    record_dispatched_assignment(assignment=review_assignment, repo_github=repo.github)

    outcome = post_result(ResultRecord(
        assignment_id=review_assignment_id,
        machine_name=attributed_machine,
        repo_name=completed.repo_name,
        repo_github=repo.github,
        issue_number=completed.issue_number,
        status="done",
        verdict="request-changes",
        summary=summary,
        branch=completed.branch,
        findings_body=body,
        verdict_source="mechanical",
        verdict_source_reason=reason,
    ))
    log.warning(
        "[review] %s: %s (%s) — recording request-changes mechanically, no "
        "review leg dispatched (findings posted=%s)",
        completed.assignment_id, log_label, reason, outcome.posted,
    )

    # Mirror the DB state we just wrote onto the in-memory copy so the
    # returned Assignment (and the board entry, same object) read correctly
    # for any caller that inspects the fields directly rather than re-
    # reading the board.
    review_assignment.status = "done"
    review_assignment.review_verdict = "request-changes"
    review_assignment.verdict_source = "mechanical"
    review_assignment.verdict_source_reason = reason

    propagate_review_verdict(review_assignment, board, config, refresh_merge_queue=False)

    return review_assignment


def _record_mechanical_review_verdict(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    repo,
    pr: dict | None,
    candidates: list[tuple[Machine, bool]],
    kind: str,
    touched_paths: list[str],
    banner_lines: list[str],
    now: float | None,
) -> Assignment:
    """(#3180) The sealed-path/coordinator-doc-tamper mechanical verdict —
    computes this check's own *reason*/*summary*/*body* text and delegates
    the actual terminal write to :func:`_record_terminal_mechanical_verdict`
    (#3674 review round 1: the shared seam both mechanical paths now go
    through, see that function's docstring)."""
    kind_label = {
        "coordinator_doc": "coordinator-owned doc(s) edited",
        "sealed_path": "sealed path(s) violated",
        "lane_entrypoint_weakened": "Tier-2 lane smoke-spec entry point weakened",
        "native_evidence_missing": NATIVE_EVIDENCE_MISSING_VERDICT_LABEL,
    }.get(kind, kind)
    touched_str = ", ".join(touched_paths)
    reason = f"{kind_label}: {touched_str}"
    body = "\n".join(banner_lines)
    summary = (
        f"Mechanical rule violation detected before dispatch ({kind_label}: "
        f"{touched_str}) — no review leg was spent; see the findings "
        "below for the rule text."
    )
    return _record_terminal_mechanical_verdict(
        completed, board, config,
        repo=repo,
        pr=pr,
        candidates=candidates,
        reason=reason,
        summary=summary,
        body=body,
        log_label=kind_label,
        now=now,
    )


def _record_prereview_gate_verdict(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    repo,
    pr: dict | None,
    candidates: list[tuple[Machine, bool]],
    findings: list[str],
    now: float | None,
) -> Assignment:
    """(#3674) Record a request-changes verdict for a pre-review mechanical
    gate failure, WITHOUT ever dispatching a reviewer session. Computes
    this check's own *reason*/*summary*/*body* text and delegates the
    actual terminal write to :func:`_record_terminal_mechanical_verdict`
    (#3674 review round 1: no longer an independent copy of #3180's
    ``_record_mechanical_review_verdict`` — both now share one seam).

    Unlike the #3180 checks (sealed-path/coordinator-doc tampering, always a
    structural violation of this repo's own rules), a gate finding here is a
    deterministic rule a script already caught with zero tolerance — see
    ``coord/prereview_gate.py``'s module docstring for the check list. The
    reviewer never sees these findings at all: they are never posted to a
    review briefing, because no review briefing is ever built for this leg.
    """
    reason = "prereview mechanical gate: " + "; ".join(findings)
    body_lines = [
        "## \U0001f6a8 PRE-REVIEW MECHANICAL GATE FAILED",
        "",
        (
            "This diff tripped one or more zero-tolerance, script-checked "
            "rules BEFORE a reviewer was ever dispatched (#3674) — fix these "
            "and push again; a fresh review will be dispatched once the "
            "gate passes."
        ),
        "",
    ]
    body_lines.extend(f"- {finding}" for finding in findings)
    body = "\n".join(body_lines)
    summary = (
        "Pre-review mechanical gate failed before dispatch (#3674) — no "
        "review leg was spent; see the findings below for the rules "
        "violated."
    )
    return _record_terminal_mechanical_verdict(
        completed, board, config,
        repo=repo,
        pr=pr,
        candidates=candidates,
        reason=reason,
        summary=summary,
        body=body,
        log_label="prereview mechanical gate failed",
        now=now,
    )


# (#3721) Mechanical gate kinds that are structurally unfixable within the
# SAME work leg: no further diff can satisfy this gate while also satisfying
# the rule that required it, so re-dispatching another fix round is pure
# churn, not a chance to improve. Deliberately narrow — every OTHER
# mechanical kind (``coordinator_doc``, ``lane_entrypoint_weakened``, a
# generic ``prereview_gate`` finding) is fixable by a diff that simply stops
# making the forbidden edit, so a repeat there is worker error, not a wall.
NEEDS_REDESIGN_GATE_KINDS: frozenset[str] = frozenset(
    {"sealed_path", "breaking_public_api"}
)

NEEDS_REDESIGN_ALERT_STAGE = "needs-redesign"

_NEEDS_REDESIGN_GATE_DESCRIPTION: dict[str, str] = {
    "sealed_path": (
        "sealed-path violation — the fix would require editing a sealed "
        "path (tests/acceptance/**), which is itself an unconditional "
        "request-changes under this repo's own rules, so no single diff "
        "can satisfy both at once"
    ),
    "breaking_public_api": (
        "breaking public-API change flagged by the semver check — cannot "
        "be resolved by further edits to this same PR; needs a "
        "non-breaking redesign or the deprecate-first two-PR protocol"
    ),
}


def mechanical_gate_kind(reason: str | None) -> str:
    """Classify a mechanical ``verdict_source_reason`` into a stable
    gate-kind tag (#3721).

    Works off the reason TEXT rather than a persisted field, so it
    classifies both freshly-recorded and historical ``board.completed``
    rows identically, with no schema/signature change: every reason string
    produced by :func:`_record_mechanical_review_verdict` or
    :func:`_record_prereview_gate_verdict` already starts with one of
    these stable prefixes.
    """
    if not reason:
        return "other"
    if reason.startswith("sealed path(s) violated:"):
        return "sealed_path"
    if reason.startswith("coordinator-owned doc(s) edited:"):
        return "coordinator_doc"
    if reason.startswith("Tier-2 lane smoke-spec entry point weakened:"):
        return "lane_entrypoint_weakened"
    if "semver check failed (" in reason:
        return "breaking_public_api"
    if reason.startswith("prereview mechanical gate:"):
        return "prereview_gate"
    return "other"


def needs_redesign_escalation(
    work: Assignment,
    review: Assignment,
    board: Board,
    *,
    gate_kind: str,
) -> str | None:
    """(#3721) Decide whether *work*'s issue should be parked as
    needs-redesign instead of dispatching yet another fix round.

    Returns the escalation reason once *gate_kind* is one of
    :data:`NEEDS_REDESIGN_GATE_KINDS` AND this is at least the SECOND time
    a mechanical verdict of that same kind has fired for this issue —
    counted off ``board.completed`` (which reflects the full DB history,
    not just this process's lifetime), excluding *review* itself so the
    verdict that triggered this call isn't double-counted as its own
    predecessor. A worker gets exactly one mechanical bounce on an eligible
    gate before this escalates, since a lone occurrence could still be a
    trivial mistake rather than the structural wall the issue describes.

    Returns ``None`` (dispatch the fix as usual) for every other case:
    *gate_kind* not eligible, or this is its first occurrence. Writes the
    durable escalation itself (best-effort — a write failure here must not
    block the caller's own fallback behavior) so the caller only needs to
    check for a non-``None`` return to skip dispatch.
    """
    if gate_kind not in NEEDS_REDESIGN_GATE_KINDS:
        return None
    prior = sum(
        1
        for a in board.completed
        if a.type == "review"
        and a.assignment_id != review.assignment_id
        and a.repo_name == work.repo_name
        and a.issue_number == work.issue_number
        and a.verdict_source == "mechanical"
        and mechanical_gate_kind(a.verdict_source_reason) == gate_kind
    )
    if prior < 1:
        return None
    occurrences = prior + 1
    description = _NEEDS_REDESIGN_GATE_DESCRIPTION.get(gate_kind, gate_kind)
    reason = (
        f"needs-redesign (#3721): {work.repo_name}#{work.issue_number} hit "
        f"the same structurally-unfixable mechanical gate {occurrences} "
        f"times in a row — {description}. Latest finding: "
        f"{review.verdict_source_reason}"
    )
    try:
        from coord.state import record_drive_escalation  # noqa: PLC0415

        record_drive_escalation(
            work.repo_name,
            work.issue_number,
            stage=NEEDS_REDESIGN_ALERT_STAGE,
            reason=reason,
            gate_readings=f"gate_kind={gate_kind} occurrences={occurrences}",
            proposed_command=(
                f"coord drive-queue remove {work.repo_name} {work.issue_number}"
            ),
            assignment_id=work.assignment_id,
        )
    except Exception as exc:  # noqa: BLE001 — the log line below is the floor
        log.warning(
            "auto_loop: failed to record needs-redesign escalation for "
            "%s#%s: %s",
            work.repo_name, work.issue_number, exc,
        )
    return reason


# ── #4190: bounded model decision at the max_review_iterations ceiling ──────
#
# Three independent call sites hit the SAME "the review -> fix loop has
# spent its whole iteration budget without an approval" question —
# `coord.auto_loop._dispatch_fix_for_review` (about to dispatch another fix
# round), `coord.auto_loop.run_for_fix_transition` (about to dispatch
# another review), and this module's own `dispatch_pending_reviews` #1612
# defense-in-depth duplicate guard. All three used to answer it the same
# blind way: stop and post a notice (`_post_max_iterations_notice`). This
# section gives them one shared, bounded `claude -p` call to consult first
# — mirroring `coord.board_doctor_policy.decide_with_model_investigator`
# (#4126) — so a ceiling that is actually one small fix away from green, or
# one whose remaining findings name scope that was never built, does not
# have to wait for a human to notice the GitHub comment.

#: The closed vocabulary the #4190 model may choose from. ``continue`` and
#: ``escalate`` need no extra payload; ``rescope``/``split`` carry the
#: model's own description of the remaining scope in ``remainder`` (see
#: :class:`CeilingModelDecision`).
CEILING_MODEL_ACTIONS: frozenset[str] = frozenset({"continue", "rescope", "split", "escalate"})

#: A ceiling hit may be granted a "continue" override (one extra fix round
#: past the configured ceiling) at most this many times per issue, ever —
#: counted off the audit trail this module writes (see
#: :func:`_ceiling_continue_override_count`), the same "count audited
#: events, not an in-memory counter that resets on daemon restart" shape
#: `coord.board_doctor_policy._model_decision_window_count` already uses.
#: Without this cap a model that keeps reading "just one more round" as
#: plausible could extend the loop indefinitely at metered-worker cost.
CEILING_MODEL_MAX_CONTINUE_OVERRIDES = 1

#: Every #4190 decision that actually consulted the model — granted or
#: declined, parsed or not — is audited under this event type, with
#: ``actor="auto_loop_ceiling_model"``. Mirrors
#: `coord.board_doctor_policy.MODEL_DECISION_EVENT_TYPE`'s own shape/reason
#: for existing (one event type for both `score_model_investigator_decisions`-
#: style trails AND :func:`_ceiling_continue_grant_count` to read from).
CEILING_MODEL_DECISION_EVENT_TYPE = "ceiling_model_decision"

#: A granted "continue" override only actually buys a round once one of the
#: three ceiling-hit call sites dispatches off it (a fix round or a review),
#: not at the moment the model grants it — granting and dispatching can be
#: two different passes (the #1612 test-gate deferral between `run_for_
#: fix_transition` and `dispatch_pending_reviews` is the common case).
#: Written by :func:`record_ceiling_continue_override_consumed` once a
#: dispatch actually happens; :func:`_ceiling_continue_override_count` (the
#: cap gate in :func:`decide_ceiling_action`) counts THESE entries, not
#: every granted decision, so a grant that is still waiting to be used does
#: not spend the budget out from under itself.
CEILING_MODEL_OVERRIDE_CONSUMED_EVENT_TYPE = "ceiling_model_override_consumed"

#: Opt-in switch for the whole #4190 ceiling-model path (default off,
#: mirroring `coord.board_doctor_policy.MODEL_INVESTIGATOR_ENV_VAR`/
#: `_model_investigator_enabled`): when unset, every ceiling-hit call site
#: keeps the ORIGINAL blind-stop behavior (``_post_max_iterations_notice``)
#: unchanged, and :func:`decide_ceiling_action` is never called.
CEILING_MODEL_ENV_VAR = "COORD_AUTO_LOOP_CEILING_MODEL"


def ceiling_model_decision_enabled() -> bool:
    """Whether the #4190 bounded ceiling-model decision path is armed for
    this process."""
    return bool(os.environ.get(CEILING_MODEL_ENV_VAR))


@dataclass(frozen=True)
class CeilingModelDecision:
    """One #4190 bounded-model decision at the ``max_review_iterations``
    ceiling — the unit :func:`decide_ceiling_action` returns and
    `coord.auto_loop`'s three call sites act on.

    ``fell_back`` is True whenever *action* is ``"escalate"`` NOT because
    the model chose it, but because the model call/parse failed, or chose
    ``continue``/``rescope``/``split`` without satisfying that action's own
    precondition (continue-override cap spent; rescope/split named no
    remainder) — the same "a gate that cannot fail is not a gate" (#2096)
    posture `coord.board_doctor_policy.ModelInvestigatorDecision` applies by
    always defaulting an unparseable/refused call to ``action=None``. This
    module has no silent "none" — a ceiling hit must always resolve to one
    of the four actions, so the safe default is ``escalate`` (the ORIGINAL
    blind-stop behavior), never a guess.
    """

    repo_name: str
    issue_number: int
    assignment_id: str
    action: str
    confidence: float
    reasoning: str
    remainder: str
    model_used: str
    fell_back: bool


_CEILING_MODEL_SYSTEM_PROMPT = """\
You are deciding what happens when an automated review -> fix loop in a \
Claude Code fleet coordinator has reached its configured iteration ceiling \
without the branch receiving an approval. Choose exactly ONE action from \
this closed list: continue, rescope, split, escalate.

- continue: the remaining blocking finding(s) read as narrow and one more \
fix round is likely to resolve them. This grants one extra iteration past \
the ceiling and is capped fleet-wide per issue — if the evidence says the \
override has already been used for this issue, do not choose it again.
- rescope: the branch has already delivered real, mergeable value, but a \
blocking finding names scope that was never really part of a tight fix for \
this issue. Choose this to file that remainder as a follow-up issue —
describe exactly what remains in "remainder" (it will be filed verbatim as \
a new issue's body) and let a human decide whether to merge the delivered \
part as-is.
- split: the issue itself reads as too large or tangled from the start, and \
several rounds of churn have not converged. Describe the split you would \
make in "remainder" (it will not be filed automatically — a human decides \
how to divide it) rather than recommending another bounce.
- escalate: none of the above clearly fits the evidence — defer to a \
human rather than guess. Prefer escalate over a wrong guess.

Respond with ONLY a single JSON object, no prose, no code fences:
{"action": "<one of the four names above>", "confidence": <float 0.0-1.0>, \
"reasoning": "<one sentence>", "remainder": "<only for rescope/split, else \
empty string>"}
"""


def _render_ceiling_evidence(
    *,
    repo_name: str,
    issue_number: int,
    branch: str | None,
    completed_rounds: int,
    max_iter: int,
    findings_body: str,
    continue_overrides_used: int,
) -> str:
    """The evidence bundle handed to the #4190 ceiling model call."""
    body = (findings_body or "").strip()
    return "\n".join([
        f"repo: {repo_name}",
        f"issue: {issue_number}",
        f"branch: {branch or 'unknown'}",
        f"completed_fix_rounds: {completed_rounds}",
        f"max_review_iterations: {max_iter}",
        f"continue_overrides_already_used_for_this_issue: "
        f"{continue_overrides_used} (cap {CEILING_MODEL_MAX_CONTINUE_OVERRIDES})",
        "latest_blocking_review_findings:",
        body if body else "(none recorded for this evidence bundle)",
    ])


def _invoke_ceiling_model(
    system_prompt: str, user_prompt: str, *, model: str, timeout: float = 60.0,
) -> str:
    """One bounded ``claude -p`` call with an explicit ``--model`` (#4190).

    Mirrors `coord.board_doctor_policy._invoke_investigator_model`'s own
    oneshot shape rather than going through `coord.brain.call_claude` /
    `coord.providers.claude.ClaudeProvider.oneshot_command` — that method's
    own docstring says it never threads ``self._model`` through a oneshot
    call (#1706), and this is the second caller (after #4126) that genuinely
    needs per-call model selection.
    """
    import json as _json  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    from coord.agent import DEFAULT_WORKER_BINARY  # noqa: PLC0415

    cmd = [
        DEFAULT_WORKER_BINARY, "-p", "--system-prompt", system_prompt,
        "--model", model, "--output-format", "json",
    ]
    result = subprocess.run(
        cmd, input=user_prompt, capture_output=True, text=True, timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"ceiling model decision call failed (exit "
            f"{result.returncode}): {result.stderr.strip()}"
        )
    try:
        outer = _json.loads(result.stdout)
        if isinstance(outer, dict) and "result" in outer:
            return outer["result"]
    except (_json.JSONDecodeError, ValueError):
        pass
    return result.stdout


def _parse_ceiling_model_response(text: str) -> tuple[str | None, float, str, str]:
    """Parse the #4190 model's JSON reply into ``(action, confidence,
    reasoning, remainder)``.

    Never raises on malformed input — unparseable JSON, a non-dict, an
    ``action`` outside :data:`CEILING_MODEL_ACTIONS`, or a ``confidence``
    outside ``[0, 1]`` all read as ``(None, 0.0, "<why>", "")``: a refusal
    to act, never a guessed action (#2096 — the gate that follows must be
    able to fail).
    """
    import json as _json  # noqa: PLC0415
    import re as _re  # noqa: PLC0415

    cleaned = text.strip()
    fence = _re.match(r"^```(?:json)?\s*\n(.*?)```\s*$", cleaned, _re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        data = _json.loads(cleaned)
    except (_json.JSONDecodeError, ValueError) as exc:
        return None, 0.0, f"unparseable model response: {exc}", ""
    if not isinstance(data, dict):
        return None, 0.0, "model response was not a JSON object", ""

    action = data.get("action")
    if action not in CEILING_MODEL_ACTIONS:
        return None, 0.0, f"model returned unrecognized action {action!r}", ""

    confidence = data.get("confidence")
    if not isinstance(confidence, (int, float)) or not (0.0 <= float(confidence) <= 1.0):
        return None, 0.0, f"model returned invalid confidence {confidence!r}", ""

    reasoning = data.get("reasoning")
    reasoning = str(reasoning) if reasoning is not None else ""
    remainder = data.get("remainder")
    remainder = str(remainder) if remainder is not None else ""
    return action, float(confidence), reasoning, remainder


def _ceiling_continue_grant_count(repo_name: str, issue_number: int) -> int:
    """How many times :func:`decide_ceiling_action` has ever granted
    *repo_name*#*issue_number* a ``"continue"`` override — regardless of
    whether that grant has gone on to actually buy a round yet. Feeds
    :func:`ceiling_continue_override_pending`, never the cap gate itself
    (see :func:`_ceiling_continue_override_count` for that). Fails open to
    0 on an unreadable audit log, same posture as
    `coord.board_doctor_policy._model_decision_window_count`.
    """
    from coord.audit import query_audit_log  # noqa: PLC0415

    try:
        result = query_audit_log(
            event_type=CEILING_MODEL_DECISION_EVENT_TYPE,
            repo=repo_name, issue=issue_number, limit=500,
        )
    except Exception:  # noqa: BLE001 — fails open, see docstring
        log.warning(
            "auto_loop ceiling: could not read %s audit log for %s#%s — "
            "pending-grant check fails open to 0",
            CEILING_MODEL_DECISION_EVENT_TYPE, repo_name, issue_number,
            exc_info=True,
        )
        return 0
    entries = result.get("entries") or []
    return sum(
        1
        for e in entries
        if (e.get("details") or {}).get("action") == "continue"
        and not (e.get("details") or {}).get("fell_back")
    )


def _ceiling_continue_override_count(repo_name: str, issue_number: int) -> int:
    """How many #4190 ``"continue"`` overrides *repo_name*#*issue_number*
    has actually SPENT, ever — the cap counter for
    :data:`CEILING_MODEL_MAX_CONTINUE_OVERRIDES`, read by
    :func:`decide_ceiling_action`.

    Counts :func:`record_ceiling_continue_override_consumed` entries, not
    every granted decision (:func:`_ceiling_continue_grant_count` reads
    those): a grant is only "spent" once it has actually bought a round —
    a fix dispatch or a review dispatch — not at the moment the model
    grants it. Counting at grant time let the same override be discarded
    by a later call site re-asking the model (the #1612 test-gate deferral
    between `run_for_fix_transition` and `dispatch_pending_reviews` is the
    common hop) without ever having bought anything. Fails open to 0 on an
    unreadable audit log (same posture as
    `coord.board_doctor_policy._model_decision_window_count`): a cap that
    can never be read is worse than a cap occasionally under-counted by a
    transient DB error.
    """
    from coord.audit import query_audit_log  # noqa: PLC0415

    try:
        result = query_audit_log(
            event_type=CEILING_MODEL_OVERRIDE_CONSUMED_EVENT_TYPE,
            repo=repo_name, issue=issue_number, limit=500,
        )
    except Exception:  # noqa: BLE001 — fails open, see docstring
        log.warning(
            "auto_loop ceiling: could not read %s audit log for %s#%s — "
            "continue-override cap check fails open to 0",
            CEILING_MODEL_OVERRIDE_CONSUMED_EVENT_TYPE, repo_name, issue_number,
            exc_info=True,
        )
        return 0
    entries = result.get("entries") or []
    return len(entries)


def ceiling_continue_override_pending(repo_name: str, issue_number: int) -> bool:
    """Does *repo_name*#*issue_number* already have a #4190 ``"continue"``
    grant outstanding — granted but not yet actually used to dispatch a
    round?

    Every one of the three ceiling-hit call sites must check this BEFORE
    calling :func:`decide_ceiling_action` and, when it is True, skip the
    model call entirely and dispatch directly off the existing grant
    instead: the question has already been answered for this issue, and
    re-asking only risks the model answering differently (or the cap
    gate inside :func:`decide_ceiling_action` denying a SECOND "continue"
    outright, discarding the first grant for nothing — the exact bug this
    function exists to close).
    """
    granted = _ceiling_continue_grant_count(repo_name, issue_number)
    if granted == 0:
        return False
    return _ceiling_continue_override_count(repo_name, issue_number) < granted


def record_ceiling_continue_override_consumed(
    repo_name: str, issue_number: int, *, assignment_id: str | None,
) -> None:
    """Mark a previously-granted #4190 ``"continue"`` override as actually
    spent — called by a ceiling-hit call site immediately AFTER it
    successfully dispatches the round the grant bought (a fix round or a
    review), never before: a dispatch that fails must leave the grant
    outstanding for the next pass to retry, not burn it on nothing.

    This is what :func:`_ceiling_continue_override_count` (the cap gate)
    actually counts — see its docstring for why counting at grant time
    instead was the #4190 review bug.
    """
    from coord.audit import record_audit  # noqa: PLC0415

    record_audit(
        tier="business",
        category="auto_loop_ceiling",
        event_type=CEILING_MODEL_OVERRIDE_CONSUMED_EVENT_TYPE,
        actor="auto_loop_ceiling_model",
        summary=(
            f"ceiling continue override consumed for {repo_name}#{issue_number} "
            f"(assignment={assignment_id})"
        ),
        repo=repo_name,
        issue=issue_number,
        assignment_id=assignment_id,
        details={},
    )


def decide_ceiling_action(
    *,
    repo_name: str,
    issue_number: int,
    assignment_id: str,
    branch: str | None,
    completed_rounds: int,
    max_iter: int,
    findings_body: str,
    config: Config,
    invoke_model: Callable[..., str] | None = None,
) -> CeilingModelDecision:
    """The #4190 entry point: one bounded sonnet call deciding what to do
    about a ``max_review_iterations`` ceiling hit, in place of a blind
    stop.

    *invoke_model* defaults to :func:`_invoke_ceiling_model`; tests inject a
    stub so this never shells out to a real ``claude -p``.

    Never raises: every failure mode (an unparseable reply, a subprocess
    timeout, a spent continue-override cap, a rescope/split with no named
    remainder) resolves to ``action="escalate", fell_back=True`` — the same
    direction the ORIGINAL blind stop already pointed, so a model outage
    degrades to today's behavior rather than to a stuck loop.
    """
    call = invoke_model if invoke_model is not None else _invoke_ceiling_model

    def _audit(decision: CeilingModelDecision) -> CeilingModelDecision:
        from coord.audit import record_audit  # noqa: PLC0415

        record_audit(
            tier="business",
            category="auto_loop_ceiling",
            event_type=CEILING_MODEL_DECISION_EVENT_TYPE,
            actor="auto_loop_ceiling_model",
            summary=(
                f"ceiling model decided {decision.action} for "
                f"{repo_name}#{issue_number} (confidence={decision.confidence:.2f}, "
                f"model={decision.model_used}, fell_back={decision.fell_back})"
            ),
            repo=repo_name,
            issue=issue_number,
            assignment_id=assignment_id,
            details={
                "action": decision.action,
                "confidence": decision.confidence,
                "reasoning": decision.reasoning,
                "remainder": decision.remainder,
                "model_used": decision.model_used,
                "fell_back": decision.fell_back,
            },
        )
        return decision

    def _escalate(reasoning: str, *, model_used: str = "") -> CeilingModelDecision:
        return _audit(CeilingModelDecision(
            repo_name=repo_name, issue_number=issue_number,
            assignment_id=assignment_id, action="escalate", confidence=0.0,
            reasoning=reasoning, remainder="", model_used=model_used,
            fell_back=True,
        ))

    continue_overrides_used = _ceiling_continue_override_count(repo_name, issue_number)
    evidence = _render_ceiling_evidence(
        repo_name=repo_name, issue_number=issue_number, branch=branch,
        completed_rounds=completed_rounds, max_iter=max_iter,
        findings_body=findings_body, continue_overrides_used=continue_overrides_used,
    )

    sonnet_model = config.models.resolve("sonnet")
    assert sonnet_model is not None  # resolve("sonnet") never returns None

    try:
        raw = call(_CEILING_MODEL_SYSTEM_PROMPT, evidence, model=sonnet_model, timeout=60.0)
    except Exception as exc:  # noqa: BLE001 — a model-call failure is a refusal, not a crash
        return _escalate(f"model call failed: {exc}", model_used=sonnet_model)

    action, confidence, reasoning, remainder = _parse_ceiling_model_response(raw)
    if action is None:
        return _escalate(reasoning, model_used=sonnet_model)

    if action == "continue" and continue_overrides_used >= CEILING_MODEL_MAX_CONTINUE_OVERRIDES:
        return _escalate(
            f"model chose 'continue' but {repo_name}#{issue_number} already "
            f"spent its {CEILING_MODEL_MAX_CONTINUE_OVERRIDES} continue-"
            "override budget — escalating instead",
            model_used=sonnet_model,
        )

    if action in ("rescope", "split") and not remainder.strip():
        return _escalate(
            f"model chose {action!r} without naming the remainder scope — "
            "escalating instead",
            model_used=sonnet_model,
        )

    return _audit(CeilingModelDecision(
        repo_name=repo_name, issue_number=issue_number,
        assignment_id=assignment_id, action=action, confidence=confidence,
        reasoning=reasoning, remainder=remainder, model_used=sonnet_model,
        fell_back=False,
    ))


def claim_review_item_dispatch_gate(
    *,
    repo_name: str,
    issue_number: int,
    assignment_id: str,
    branch: str | None,
    repo_github: str | None,
    board: Board,
    branch_sha_fetcher=None,
    head_sha: str | None = None,
    check_already_approved: bool = True,
) -> tuple[bool, str | None]:
    """The ONE pre-dispatch gate every review dispatcher routes through
    before spending a metered review (#4002): :func:`dispatch_review`,
    :func:`dispatch_scoped_review`, and
    ``coord.commands.dispatch_workers._dispatch_review_of``.

    Enforces both rules the dispatch-side half of #4002 needs:

    1. **One review per item at a time.** Claims
       :func:`coord.state.claim_review_item_lease` on *(repo_name,
       issue_number)* — not on any one assignment id, so two dispatchers
       that would otherwise take two DIFFERENT per-assignment claims (one
       keyed on a completed fix leg's id, the other on the original leg's)
       still contend with each other for the same item.
    2. **An approve on the current head is final.** Once the lease is
       held, resolves *branch*'s live head SHA (*head_sha* when the caller
       already fetched it this pass — every existing dispatcher already
       does, for its own ``review_head_sha`` bookkeeping — else
       *branch_sha_fetcher*, default :func:`coord.github_ops.get_branch_sha`)
       and refuses when :func:`coord.merge_queue.head_already_approved`
       already covers it — the SAME :func:`coord.merge_queue.
       scan_approved_reviews` walk the merge gate itself answers from
       (#2096: one question, one answer), not a second implementation.

    *check_already_approved* (default ``True``) lets a caller that has
    ALREADY established, through a more rigorous check than a bare SHA
    match, that the current head genuinely needs a fresh review skip rule
    2 above. :func:`dispatch_scoped_review`'s ``is_base_move`` path
    (#3917/#3935/#3948) is the one such caller today: there, the branch's
    own SHA never moved — only its BASE did — so the cheap SHA-match this
    gate would otherwise run says "approved" while a live
    ``EntryTruth`` read (which the caller already performed, upstream of
    this call) says the approval is stale. Passing ``False`` here does
    NOT weaken rule 1 (the per-item lease) at all — only the narrower
    approval re-check.

    Returns ``(allowed, deny_reason)``.

    * ``allowed=False``: the lease this call itself took, if any, has
      ALREADY been released — the caller must not release it again.
    * ``allowed=True``: the lease is HELD. The caller owns it from here —
      release it via :func:`coord.state.release_review_item_lease` on
      every one of ITS OWN deny paths from this point on (mirroring the
      existing per-assignment ``claim_review_dispatch``/``_claim_held``
      pattern each dispatcher already has). It is released automatically,
      without further caller action, only once the dispatched review
      assignment itself reaches a terminal status
      (:func:`coord.state.release_review_claim_if_row_is_review`).
    """
    from coord.state import claim_review_item_lease, release_review_item_lease  # noqa: PLC0415
    from coord import merge_queue as mq  # noqa: PLC0415

    # A row with neither `issue_number` nor `for_issue_number` set resolves
    # `effective_issue_number` to `0` (coord/models.py) — every such row
    # would otherwise share the single lease key `item-lease:{repo}:0`,
    # turning this into one shared global lock across unrelated rows
    # instead of a per-item one. Skip the lease (never take it, nothing to
    # release) rather than claim that shared key; `issue_number=0` is
    # vanishingly unlikely for a real work row.
    _lease_held = bool(issue_number)
    if _lease_held and not claim_review_item_lease(repo_name, issue_number):
        return False, (
            f"a review is already in flight for {repo_name}#{issue_number} "
            "(lost the per-item dispatch-lease race — #4002)"
        )

    resolved_head_sha = head_sha
    if resolved_head_sha is None and branch and repo_github:
        _get_sha = branch_sha_fetcher or github_ops.get_branch_sha
        try:
            resolved_head_sha = _get_sha(repo_github, branch)
        except Exception:  # noqa: BLE001 — fail-safe: unknown head never blocks
            resolved_head_sha = None

    if check_already_approved and branch and mq.head_already_approved(
        board,
        assignment_id=assignment_id,
        branch=branch,
        branch_head_sha=resolved_head_sha,
    ):
        if _lease_held:
            release_review_item_lease(repo_name, issue_number)
        return False, (
            f"{repo_name}#{issue_number}'s current head "
            f"{(resolved_head_sha or '?')[:12]} already has an approving "
            "review in its work chain — refusing a new review (#4002: an "
            "approve on the current head is final)"
        )

    return True, None


def recorded_review_for_work(board: Board, work_assignment_id: str) -> Assignment | None:
    """The review row that actually recorded *work_assignment_id*'s terminal
    verdict — as opposed to whichever review row `coord.drive_state`'s own
    "latest by ``dispatched_at``" projection surfaces as the leg's attributed
    review.

    #3670 guarantees at most one review ever carries a non-empty
    ``review_verdict`` for a given work id, so the first match is the only
    one. ``coord.drive._decide_review`` uses this to resolve a work leg
    whose attributed review assignment itself failed (a worktree conflict,
    the "already has a recorded review verdict" refusal, ...) while a
    DIFFERENT, earlier-dispatched review row already won the dispatch race
    and recorded the real verdict — dispatched_at ordering can never surface
    that earlier winner over a later-dispatched loser, so this scans for the
    verdict directly instead of trusting that ordering.
    """
    for a in list(board.active) + list(board.completed):
        if (
            a.type == "review"
            and a.review_of_assignment_id == work_assignment_id
            and a.review_verdict
        ):
            return a
    return None


def _approve_still_covers_current_head(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    branch_sha_fetcher=None,
) -> bool | None:
    """Does *completed*'s recorded ``approve`` verdict still cover its
    branch's CURRENT head? (#4344)

    Reuses :func:`coord.merge_queue.head_already_approved` — the SAME
    question the #4002 per-item dispatch gate and the merge gate itself
    both answer from (#2096: one question, one answer) — rather than a
    second, independent judgement of "has this content really changed"
    that could disagree with them.

    Returns ``True`` when the approval still covers the live head (a
    literal duplicate re-review), ``False`` when a LIVE probe confirms it
    does not (a genuine content change since the approval — e.g. a
    conflict-fix pushing a real fix, not a mechanical rebase/reword, #3917),
    and ``None`` when the current head can't be confirmed at all (no repo
    config, or the SHA fetch failed) — callers must treat ``None`` the same
    as ``True`` (fail closed): an unconfirmed head is never grounds to let
    a second review through.
    """
    if not completed.branch:
        return None
    repo = config.repo(completed.repo_name)
    if repo is None:
        return None
    _get_sha = branch_sha_fetcher or github_ops.get_branch_sha
    try:
        current_head_sha = _get_sha(repo.github, completed.branch)
    except Exception:  # noqa: BLE001 — fail-safe: an unresolved head never voids
        current_head_sha = None
    if not current_head_sha:
        return None
    from coord import merge_queue as mq  # noqa: PLC0415

    return mq.head_already_approved(
        board,
        assignment_id=completed.assignment_id,
        branch=completed.branch,
        branch_head_sha=current_head_sha,
    )


def dispatch_review(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    http_client: httpx.Client | None = None,
    pr_lookup=_find_or_open_pr,
    claude_md_reader=read_repo_claude_md,
    issue_body_fetcher=None,
    now: float | None = None,
    terminal_cache: dict | None = None,
    remote_branch_checker=None,
    branch_sha_fetcher=None,
    health_checker=None,
    credential_fetcher=None,
    milestone_fetcher=None,
    patch_id_computer=None,
    diff_fetcher=None,
    commits_ahead_checker=None,
    commit_messages_fetcher=None,
    compare_diff_fetcher=None,
    gate_a_manifest_fetcher=None,
    exempt_dependency_issue_is_closed_fetcher=None,
    tranche_open_issue_lister=None,
    tranche_closed_epic_lister=None,
    native_evidence_comments_fetcher=None,
    require_full_review_for_out_of_delta_gate: bool = False,
) -> Assignment | None:
    """Open a PR for `completed` and dispatch a review assignment.

    Returns the new review Assignment, or None if review couldn't be dispatched
    (no machine handles the repo, no branch on the completed assignment, etc.).
    The caller is responsible for persisting the board.

    *health_checker* is an optional ``(host: str) -> list[str] | None`` callable
    that returns the repo names a given agent advertises, or ``None`` to
    fail-open.  When not provided, ``_fetch_agent_advertised_repos`` is called
    directly.  Inject a stub in tests to avoid real network probes.

    *credential_fetcher* is an optional ``(host: str) -> bool`` callable
    (#3371) — ``True`` means "still routable", mirroring
    ``_fetch_agent_claude_credential_ok``'s contract exactly (that is also
    the default when not provided — this is a LIVE probe by default, not
    opt-in, matching *health_checker*'s own default-to-real convention
    above rather than *status_fetcher*'s opt-out-by-None one elsewhere in
    this codebase, because review dispatch already pays a per-candidate
    ``/health`` GET for *health_checker* and every existing test that
    exercises this loop already tolerates that). A machine whose probe
    reports the credential dead is skipped exactly like a repo-advertising
    drift is — the #3367 incident this closes routed FOUR review dispatches
    to a dead-credential host before anyone noticed, because nothing
    upstream of the POST treated a dead credential as disqualifying.

    *patch_id_computer* is an optional ``(diff_text: str | None) -> str |
    None`` callable (#1475) that fingerprints the merge-base diff being
    reviewed. Defaults to ``github_ops.compute_patch_id`` (a pure, no-network
    ``git patch-id --stable`` call); inject a stub in tests that don't want
    to shell out to git.

    *diff_fetcher* is an optional ``(repo_github: str, pr_number: int, *,
    max_chars: int | None) -> str | None`` callable (#1484) that fetches the
    merge-base diff embedded in the reviewer's briefing and hashed into
    ``review_patch_id``. Defaults to :func:`coord.github_ops.pr_diff` (a real
    ``gh pr diff`` subprocess call); inject a stub in tests so a PR-having
    dispatch never shells out to a live ``gh`` — mirrors
    :func:`dispatch_scoped_review`'s ``diff_fetcher`` for the same reason.

    *commits_ahead_checker* is an optional ``(repo_github: str, base: str,
    branch: str) -> int | None`` callable (#1534) used by the zero-commit gate
    below. Defaults to :func:`coord.github_ops.branch_commits_ahead` (a real
    ``gh api compare`` call); inject a stub in tests so the gate is exercised
    without network.

    *commit_messages_fetcher* is an optional ``(repo_github: str, pr_number:
    int) -> list[str]`` callable (#3112) that fetches the PR's own commit
    messages for the reviewer briefing's "worker's own claims" section.
    Defaults to :func:`coord.github_ops.get_pr_commit_messages` (a real
    ``gh pr view --json commits`` call); inject a stub in tests so dispatch
    never shells out to a live ``gh``. Fail-open: an exception here yields an
    empty list, never a blocked dispatch.

    *compare_diff_fetcher* is an optional ``(repo_github: str, base: str,
    head: str) -> str | None`` callable (#3196, widened by #4106). Defaults
    to :func:`coord.github_ops.get_compare_diff`; inject a stub in tests.
    It cross-checks *diff_fetcher*'s output (see the #3196 comment at the
    call site below) — ``gh pr diff`` resolves against GitHub's PR-object
    diff computation, which can disagree with the branch's real three-dot
    compare both in which files it names (a live incident surfaced an
    unrelated, already-merged commit's file as if this branch had touched
    it) and, separately, in its CONTENT even when the file set agrees (an
    operator hand push the PR object hasn't caught up to yet, #4106 —
    *diff_fetcher*'s head-commit field moves in lockstep with the branch's
    real tip on a hand push, so comparing recorded SHAs can never observe
    this; only the diff's own text can). The compare API, queried directly
    with *base_branch*/``completed.branch`` (ref names GitHub always
    resolves to their current tips), can't carry either staleness, so it is
    the arbiter: any file *diff_fetcher* claims that a fresh compare doesn't
    corroborate, or any content disagreement even when the file sets match,
    makes its whole diff untrustworthy, and the compare's own diff (already
    fetched to do the cross-check) replaces it outright.

    *gate_a_manifest_fetcher* is an optional ``(repo_github: str, path: str,
    branch: str) -> str`` callable (#3202), the ``file_fetcher`` passed
    through to :func:`_fetch_gate_a_exempt_warning` — and, since #3212, also
    to :func:`_fetch_exempt_dependency_warnings` and
    :func:`_fetch_oracle_loop_contract_note`: all three read the same
    milestone manifest shape off the same branch, so one injected stub
    covers every caller rather than three independent ones drifting apart.
    Defaults to :func:`coord.github_ops.get_repo_file`; inject a stub in
    tests so this advisory lookup never shells out to a live ``gh``.
    Entirely fail-open — see that function's docstring.

    *exempt_dependency_issue_is_closed_fetcher* is an optional
    ``(repo_github: str, issue_number: int) -> bool`` callable (#3212), the
    ``issue_is_closed`` passed through to
    :func:`_fetch_exempt_dependency_warnings`. Defaults to
    :func:`coord.github_ops.issue_is_closed`; inject a stub in tests so this
    check never shells out to a live ``gh``. Entirely fail-open at the fetch
    layer (a manifest/parse failure yields no warnings), but the dependency
    check itself is fail-CLOSED once a manifest is in hand — see
    :func:`coord.acceptance.verify_exempt_dependency`'s docstring.

    *tranche_open_issue_lister*/*tranche_closed_epic_lister* are the
    ``open_issue_lister``/``closed_epic_lister`` passed through to
    :func:`_fetch_tranche_convention_note` (#4189). Default to
    :func:`coord.github_ops.get_open_issues` / :func:`~coord.github_ops.
    get_closed_epics`; inject stubs in tests so this advisory lookup never
    shells out to a live ``gh``. Entirely fail-open — see that function's
    docstring.

    *native_evidence_comments_fetcher* (#4287) defaults to
    :func:`coord.github_ops.get_issue_comments` — inject a stub in tests.
    Only called when the diff is native-visible
    (:func:`diff_is_native_visible`); a fetch failure fails OPEN (treated as
    "evidence present," never a false mechanical block) since a transient
    ``gh`` error is an infra problem, not proof the evidence is missing —
    see the #4287 mechanical-gate call site below.

    *require_full_review_for_out_of_delta_gate* lets exactly one caller —
    the out-of-delta merge gate's own auto-dispatch — through the "one
    review per leg" guard below for a leg that already carries an approved
    *scoped* verdict. That gate's whole point is to require a SECOND,
    full-diff review on top of a scoped approval, so the ordinary single-
    review invariant does not apply here. It also disables the #4002
    `check_already_approved` SHA-match at the per-item gate below for the
    same reason: that leg's current head IS the one the scoped approval
    covers, so leaving the check on would deny the exact dispatch this
    flag exists to make. Every other guard (the active-dispatch dedupe,
    the atomic claim, the terminal-work/TOS checks) still runs unchanged,
    so this still dispatches at most once per leg while a review is
    pending or in flight for it.
    """
    # #1627: every early-exit guard below used to be a bare `return None`,
    # collapsing 11 distinct outcomes into one signal the caller couldn't
    # distinguish (see coord/commands/plan_followup.py's `review` command,
    # which used to print "no eligible reviewer machine, or a guard ...
    # blocked it — see the coordinator log" for every one of them, even
    # though most never logged anything). `_deny` records *why* on the
    # assignment itself (`review_dispatch_reason`, transient/in-memory —
    # see its docstring in models.py) and logs at info level, then returns
    # None so call sites can keep writing `return _deny(...)`.
    #
    # #3113: `_claim_held` is flipped True the moment the atomic
    # `claim_review_dispatch` below succeeds. Every `_deny(...)` call from
    # that point on is a path that will NOT produce a dispatched review, so
    # the claim must be released here or a transient failure (agent
    # unreachable, TOS gate, zero-commit gate, ...) would permanently
    # strand this work assignment's review dispatch behind a claim nothing
    # will ever clear. Denials BEFORE the claim is taken (reviews disabled,
    # wrong type/status, no branch, already-in-flight) never held it, so
    # this is a no-op for those.
    _claim_held = False
    # #4002: the per-item lease's (repo_name, issue_number) key once
    # `claim_review_item_dispatch_gate` has claimed it — `None` until then
    # and after `_deny` releases it, mirroring `_claim_held` above exactly.
    _item_lease_key: tuple[str, int] | None = None

    def _release_item_lease() -> None:
        nonlocal _item_lease_key
        if _item_lease_key is not None:
            from coord.state import release_review_item_lease  # noqa: PLC0415

            release_review_item_lease(*_item_lease_key)
            _item_lease_key = None

    def _deny(reason: str) -> None:
        nonlocal _claim_held
        completed.review_dispatch_reason = reason
        log.info(
            "[review] not dispatching for %s: %s", completed.assignment_id, reason
        )
        if _claim_held:
            from coord.state import release_review_dispatch_claim  # noqa: PLC0415

            release_review_dispatch_claim(completed.assignment_id)
            _claim_held = False
        _release_item_lease()
        return None

    if not config.reviews.enabled or not config.reviews.auto_dispatch:
        return _deny(
            f"reviews disabled (reviews.enabled={config.reviews.enabled!r}, "
            f"reviews.auto_dispatch={config.reviews.auto_dispatch!r})"
        )
    if completed.type not in WORK_LIKE_TYPES:
        return _deny(
            f"assignment {completed.assignment_id} is type {completed.type!r}, "
            f"not reviewable work (reviewable types: {sorted(WORK_LIKE_TYPES)}). "
            "Did you mean the work assignment for this issue? Try: "
            f"coord diagnose {completed.repo_name} {completed.issue_number}"
        )
    if completed.status != "done":
        return _deny(
            f"assignment {completed.assignment_id} has status "
            f"{completed.status!r}, not 'done' — nothing to review yet"
        )
    if not completed.branch:
        # Without a branch we can't open a PR or diff. Skip silently — this
        # usually means the worker forgot to switch off main, which the
        # branch-capture code in agent._reap will have left as None.
        return _deny(
            f"assignment {completed.assignment_id} has no branch recorded — "
            "the worker may not have pushed yet"
        )

    # #4136: the same live question every rework dispatch site answers
    # before firing (#2096/#2085) — a fresh review is rework exactly like a
    # fix/conflict-fix/ci-fix leg is, and the #2825 incident shape applies
    # here too: nothing upstream of this point asks GitHub whether the PR
    # this would review is already merged or closed. Ahead of the #3670
    # duplicate-review checks and the claim below, so a refusal here never
    # spends either.
    from coord.drive_queue import may_dispatch_rework  # noqa: PLC0415

    rework_allowed, rework_reason = may_dispatch_rework(
        completed.repo_name, completed.issue_number, "review", board=board,
    )
    if not rework_allowed:
        return _deny(rework_reason)

    # #3670: ONE review per leg — once a work assignment has a recorded
    # terminal verdict (approve OR request-changes), it must never be
    # reviewed again. `has_active_followup` just below only guards against
    # a review *currently in flight*; once that review finishes, its claim
    # releases and nothing stopped a LATER, independent dispatch call from
    # re-reviewing the same leg — the coord#3663 incident: an approved work
    # leg got a SECOND, contradicting review, and the second verdict won.
    #
    # Fast in-memory check first (the common case: *completed* came from a
    # board that already observed `propagate_review_verdict`'s write), then
    # the authoritative DB read (`has_recorded_review_verdict`) for the case
    # where *completed*'s own snapshot is stale but the verdict already
    # landed durably — see that function's docstring for why the claim
    # table alone cannot close this gap.
    #
    # Both this and the scoped-cover check right below are skipped when
    # *require_full_review_for_out_of_delta_gate* is set — that caller is
    # dispatching the SECOND, full review the out-of-delta gate requires on
    # top of an already-recorded scoped approval, so the condition these
    # checks refuse is exactly the one it means to produce.
    if not require_full_review_for_out_of_delta_gate:
        # #4344: an `approve` verdict only means "refuse a second review"
        # while it still covers the branch's CURRENT content. #3917
        # already taught the merge gate to recognize that a real content
        # change since the approval (a conflict-fix pushing an actual fix,
        # not a mechanical rebase/reword) voids its standing; this
        # dispatch-side guard must agree rather than contradict it, or a
        # leg #3917 already flags as needing a fresh review can never get
        # one. A LIVE probe (`_approve_still_covers_current_head`) must
        # confirm that void — anything short of it (a `request-changes`
        # verdict, which has no analogous void path, or an unconfirmed
        # current head) still refuses exactly as before. Gates BOTH the
        # in-memory check right below and the DB read after it — the DB
        # row records the identical `approve` verdict the in-memory field
        # already carries, so leaving it ungated would silently reinstate
        # the refusal this probe just lifted.
        _approve_voided = (
            completed.review_verdict == "approve"
            and _approve_still_covers_current_head(
                completed, board, config, branch_sha_fetcher=branch_sha_fetcher,
            ) is False
        )

        if completed.review_verdict is not None and not _approve_voided:
            return _deny(
                f"assignment {completed.assignment_id} already has a recorded "
                f"review verdict {completed.review_verdict!r} — refusing a "
                "second review (#3670)"
            )

        if not _approve_voided:
            from coord.state import has_recorded_review_verdict  # noqa: PLC0415

            if has_recorded_review_verdict(completed.assignment_id):
                return _deny(
                    f"assignment {completed.assignment_id} already has a "
                    "recorded review verdict in the database — refusing a "
                    "second review (#3670, stale board snapshot)"
                )

        # A scoped re-review that covered this leg carries the leg only in
        # `review_scoped_work_id` until `propagate_review_verdict` re-points
        # it, so neither check above sees it yet. Its verdict is about to
        # land on this leg; a second, full review would only repeat it.
        _scoped_cover = next(
            (
                a for a in list(board.active) + list(board.completed)
                if a.review_scoped_work_id == completed.assignment_id
                and review_covers(
                    a, completed.assignment_id, include_dead=False, board=board,
                )
            ),
            None,
        )
        if _scoped_cover is not None:
            return _deny(
                f"assignment {completed.assignment_id} is already covered by "
                f"scoped review {_scoped_cover.assignment_id} "
                f"({_scoped_cover.status}) — refusing a second review"
            )

    # Dedupe: don't fire a second review if one's already in flight for this
    # completed work assignment. This in-memory check is a fast path only —
    # `board` is a snapshot that can already be stale by the time we reach
    # here, which is exactly how #3113 happened (two coordinator passes each
    # read "no review in flight" from their own snapshot and both dispatched
    # a metered review for the same completed assignment). The atomic claim
    # right below is the AUTHORITATIVE guard; this is just cheap enough to
    # skip a DB round-trip in the common case where the board already agrees.
    from coord.claim import has_active_followup, has_active_work_followup

    if has_active_followup(
        board, of_assignment_id=completed.assignment_id, assignment_type="review"
    ):
        return _deny(
            f"a review is already in flight for {completed.assignment_id}"
        )

    # #3113: DB-level conditional insert — atomic even across two separate
    # processes/machines racing this same function, unlike the board-snapshot
    # check above. Exactly one caller ever wins this for a given
    # `completed.assignment_id`; the loser denies here, before spending
    # anything on a candidate machine. Released by every subsequent
    # `_deny(...)` call in this function (see `_claim_held` above) and, once
    # this call succeeds through to a real dispatch, by every seam that can
    # write the review assignment's own terminal status — all of which now
    # route through the single `coord.state.
    # release_review_claim_if_row_is_review` check (#3206):
    # `coord.issue_store._update_local_state` (worker self-report / git-floor
    # backstop), `coord.state._mark_notified_local` (the `coord notify`
    # polling path a headless reap's SIGKILL lands through), and
    # `coord.interactive.reap_stale_interactive_sessions` /
    # `_mark_stale_reap_in_db` (the local/remote interactive-session
    # reapers — dispatch_review is also reachable for a `provider_name=
    # "claude-pty"` type="review" leg, see the Work→Review handoff below).
    # Never left permanently held by any of them.
    from coord.state import claim_review_dispatch  # noqa: PLC0415

    if not claim_review_dispatch(completed.assignment_id):
        return _deny(
            f"a review is already in flight for {completed.assignment_id} "
            "(lost the atomic dispatch-claim race — #3113)"
        )
    _claim_held = True

    try:
        # #459: skip review if a work or conflict-fix is actively rewriting the
        # branch for this issue (e.g. a coord-bounce fix iteration). Reviewing
        # stale code now would produce a verdict on code that's about to change.
        # Leave the caller's review_state as "pending" so the next reconcile pass
        # retries once the active fix finishes.
        #
        # #1553: compare on the *effective* issue (see
        # ``coord.models.effective_issue_number``), not the raw
        # ``completed.issue_number``. For an oracle-loop acceptance slice,
        # ``issue_number`` is the shared tracking issue, so keying on it here
        # would match ANY in-flight work/conflict-fix under that milestone (an
        # unrelated child) rather than only a live rewrite of THIS row's branch.
        # ``has_active_work_followup`` itself already keys its scan on the
        # effective issue; this call site has to match or the guard silently
        # stops firing for exactly the slices #1553 restored visibility for.
        from coord.models import effective_issue_number

        if has_active_work_followup(
            board,
            repo_name=completed.repo_name,
            issue_number=effective_issue_number(completed),
        ):
            return _deny(
                "a work or fix assignment is actively rewriting the branch for "
                f"issue #{completed.issue_number} in {completed.repo_name!r} — "
                "review deferred until it finishes. If nothing is actually "
                "running, this may be a phantom 'running' row left by a worker "
                "that died mid-fix; check with: coord diagnose "
                f"{completed.repo_name} {completed.issue_number}"
            )

        repo = config.repo(completed.repo_name)
        if repo is None:
            return _deny(f"repo {completed.repo_name!r} not found in config")

        # #821: capture branch HEAD SHA once here — ahead of its previous
        # spot further down — so it can be threaded into the #4002 gate
        # below as `head_sha` instead of making the gate do its own
        # `get_branch_sha` round trip; `dispatch_scoped_review`'s call
        # already reuses its own `review_head_sha` the same way.
        _get_sha = branch_sha_fetcher or github_ops.get_branch_sha
        review_head_sha: str | None = None
        try:
            review_head_sha = _get_sha(repo.github, completed.branch)
        except Exception:  # noqa: BLE001 — fail-safe: missing SHA is not blocking
            pass

        if require_full_review_for_out_of_delta_gate:
            # The out-of-delta gate's whole point is a SECOND, full review
            # on top of a head a *scoped* round already approved — but
            # once a FULL (non-scoped) review has itself approved this
            # exact head, the gate has already cleared (see
            # `_out_of_delta_review_gate`) and nothing should dispatch
            # another metered review for it. This is the "more rigorous
            # check than a bare SHA match" that justifies bypassing the
            # #4002 check below for a scoped-only approval, without
            # reopening it for a head a full review already cleared.
            from coord import merge_queue as mq  # noqa: PLC0415

            if mq.full_review_already_approves_head(
                board,
                assignment_id=completed.assignment_id,
                branch=completed.branch,
                branch_head_sha=review_head_sha,
            ):
                return _deny(
                    f"{completed.repo_name}#{completed.issue_number}'s "
                    f"current head {(review_head_sha or '?')[:12]} already "
                    "has a full (non-scoped) approving review in its work "
                    "chain — the out-of-delta gate should already be "
                    "clear; refusing a redundant dispatch"
                )

        # #4002: the per-item gate — one review per (repo, issue) in flight
        # at a time, and never against a head already approved in this
        # work's chain. See `claim_review_item_dispatch_gate`'s docstring.
        #
        # *require_full_review_for_out_of_delta_gate* skips the SHA-match
        # half of this gate (`check_already_approved=False`) for exactly
        # the same reason it skips the #3670 checks above: the caller's own
        # out-of-delta verdict already established that this exact head —
        # approved only by a scoped round — still needs a full review, so
        # the #4002 "head already approved" refusal would otherwise deny
        # the very dispatch this gate exists to make (mirrors
        # `dispatch_scoped_review`'s `is_base_move` use of the same
        # parameter, for the same kind of already-verified-elsewhere head).
        # The check immediately above already ruled out the one case this
        # bypass would otherwise wrongly let through — a head a full review
        # has already approved — so disabling it here is safe; the
        # in-flight/dedupe half of the gate (one lease per (repo, issue))
        # still applies unchanged.
        _item_allowed, _item_deny_reason = claim_review_item_dispatch_gate(
            repo_name=completed.repo_name,
            issue_number=effective_issue_number(completed),
            assignment_id=completed.assignment_id,
            branch=completed.branch,
            repo_github=repo.github,
            board=board,
            branch_sha_fetcher=branch_sha_fetcher,
            head_sha=review_head_sha,
            check_already_approved=not require_full_review_for_out_of_delta_gate,
        )
        if not _item_allowed:
            return _deny(_item_deny_reason)
        _item_lease_key = (completed.repo_name, effective_issue_number(completed))

        # #522: the review chokepoint. Never (re)dispatch a review for work that
        # is already done on GitHub — issue closed OR PR merged. This is the second
        # flood vector (reviews of already-merged #349/#194) that the auto-loop
        # fix-dispatch guard alone didn't cover. Mark the row done so the pending-
        # review loop stops treating it as eligible. Fail-open inside
        # work_is_terminal, so a transient gh error never blocks a real review.
        #
        # #2639: `trust_issue_closed_for(completed.type)` — a test-author/
        # mock-author row's `issue_number` is the milestone's tracking issue,
        # not this row's own deliverable, so a closed tracking epic must not
        # read as "this row is already reviewed" (it would deny dispatch and
        # stamp review_state='done' with no real review ever run). Only
        # `pr_is_merged` (branch/commit-scoped, #1150) may decide for those.
        if github_ops.work_is_terminal(
            repo.github,
            completed.issue_number,
            completed.branch,
            cache=terminal_cache,
            trust_issue_closed=trust_issue_closed_for(completed.type),
        ):
            completed.review_state = "done"
            return _deny(
                f"issue #{completed.issue_number} is already closed or its PR "
                "already merged on GitHub — review is moot"
            )

        # #437: STRUCTURAL TOS-COMPLIANCE GATE — auto-dispatched reviews are
        # an unattended path, so refuse to route them through a provider
        # whose capabilities mark it ``human_attended_only``.  Deferred import
        # keeps the review module free of a module-level cycle with the
        # provider registry.  On refusal we return None (same as "auto_dispatch
        # off" / "machine unreachable") so callers leave review_state as
        # 'pending' and retry on the next notify call — consistent with how
        # _reassign handles the same guard in reconcile.py.
        #
        # #1811: ``spec_provider=config.reviews.provider`` — a review-only
        # override that outranks ``repo.provider`` in the same precedence chain
        # (spec > repo > providers.default) every other dispatch path already
        # uses. ``None`` (unset) resolves to exactly the same effective name as
        # before this field existed, so an unconfigured deployment sees no
        # behavior change. The guard still refuses a ``human_attended_only``
        # resolution regardless of which link in the chain supplied it — a
        # named ``reviews.provider`` gets no exemption from the #437 gate.
        from coord.providers import guard_unattended_dispatch  # noqa: PLC0415
        try:
            review_provider_name = guard_unattended_dispatch(
                spec_provider=config.reviews.provider,
                repo_provider=repo.provider,
                providers_cfg=config.providers,
                models_cfg=config.models,
                where="auto-dispatch review",
            )
        except ValueError as exc:
            print(f"[review] skipping auto-dispatch review: {exc}")
            return _deny(f"blocked by human-attended-only policy: {exc}")

        # #934: resolve this issue's base branch — `feature/ms-NN` when it
        # belongs to a milestone and the repo opted into the git model,
        # `repo.default_branch` (today's behavior) otherwise. Resolved once and
        # reused for the PR base, the zero-commit gate, the agent worktree
        # base (`branch` payload field below), and the Test stage, so they
        # never disagree. The milestone lookup itself is skipped entirely (no
        # `gh` call) when the repo hasn't opted in — a non-opted-in repo pays
        # zero extra cost.
        base_branch, _develop_branch_milestone_number = _resolve_pr_base_branch(
            completed, repo, milestone_fetcher=milestone_fetcher
        )

        # #4490: a STACKED row (`completed.stacked_on`, #4496/#4497) gets a
        # narrower review DIFF base — the recorded parent head sha — while
        # `base_branch` above keeps driving the PR/zero-commit-gate/Test
        # stage against the full child-on-parent tree unchanged. The
        # reviewer sees only this row's own commits; the parent's own
        # review stays authoritative for its part. `stacked_parent` is
        # `None` for every non-stacked row (today's behavior, unchanged)
        # and whenever `stacked_on` fails to parse or names a parent in a
        # different repo.
        from coord.branch_model import resolve_review_diff_base  # noqa: PLC0415

        diff_base_branch, stacked_parent = resolve_review_diff_base(
            repo_name=completed.repo_name,
            stacked_on=getattr(completed, "stacked_on", None),
            fallback_base=base_branch,
        )

        # #1534: ZERO-COMMIT GATE.  Refuse to spend a metered review on a branch
        # that carries no commits over its base — there is literally nothing to
        # review, and every second of that reviewer's budget is wasted.  This is
        # the same reasoning as #946's merge enqueue gate, one stage earlier.
        #
        # The observed incident: a `test-author` killed by the Claude session
        # usage limit was recorded `done` with an empty branch, and a review was
        # auto-dispatched against it.  The reviewer diffed nothing against nothing
        # and (thanks to #873) returned a null verdict, so even that produced no
        # signal — the empty slice looked authored *and* reviewed for two days.
        #
        # Deliberately placed AFTER the `work_is_terminal` chokepoint (so an
        # already-merged branch keeps its existing `review_state="done"`
        # resolution) but BEFORE `pr_lookup` (which would otherwise open a PR for
        # the empty branch as a side effect of the check).
        #
        # FAIL-OPEN: `branch_commits_ahead` returns None — never 0 — on any gh
        # failure, so a network blip can never strand a real review.  Only a
        # definite `ahead_by == 0` from GitHub blocks.
        _ahead_check = commits_ahead_checker or github_ops.branch_commits_ahead
        _ahead = _ahead_check(repo.github, base_branch, completed.branch)
        if _ahead == 0:
            log.warning(
                "[review] branch %r for %s has 0 commits ahead of %s — refusing to "
                "auto-dispatch a review against an empty diff (#1534). The work "
                "assignment did not produce anything; re-dispatch it instead.",
                completed.branch, completed.assignment_id, base_branch,
            )
            completed.review_state = "zero_commits"
            return _deny(
                f"branch {completed.branch!r} has 0 commits ahead of {base_branch} "
                "— refusing to review an empty diff; re-dispatch the work instead"
            )

        # #4246 review blocking finding: this call opens a PR exactly like
        # `open_pr_for_completed_work` does (see the comment above the
        # zero-commit gate) whenever that early open did not already
        # happen — so it must resolve the SAME ride-along members, via the
        # SAME helper, or a PR opened down this path would carry `Closes
        # #A` for the anchor alone and silently leave every rider open on
        # merge.
        pr = pr_lookup(
            repo.github,
            branch=completed.branch,
            default_branch=base_branch,
            issue_number=completed.issue_number,
            issue_title=completed.issue_title,
            assignment_type=completed.type,
            completion_summary=completed.completion_summary,
            ride_along_members=_ride_along_members_for_pr(completed),
        )

        # #904 (fix #1): build a ranked list of ALL eligible reviewer machines so
        # we can fall through to the next if one rejects the dispatch.  This
        # replaces the previous single-pick → silent-return-None path that could
        # park a work row at the merge gate forever when config drift caused a
        # "does not handle repo" 400 from the first (and only tried) machine.
        candidates = _ranked_reviewer_candidates(
            completed.machine_name, completed.repo_name, board, config
        )
        if not candidates:
            return _deny(
                f"no eligible reviewer machine configured for repo "
                f"{completed.repo_name!r}"
            )

        # #586: if the branch isn't on the remote, only the original worker machine
        # has it locally — any cross-machine reviewer would crash on git-fetch.
        # Narrow the candidate list to just that machine; if it's unavailable too,
        # stall visibly with "branch_not_on_remote".
        any_cross_machine = any(not same for _, same in candidates)
        if any_cross_machine and completed.branch:
            _check_remote = remote_branch_checker or github_ops.branch_exists_on_remote
            if not _check_remote(repo.github, completed.branch):
                log.warning(
                    "[review] branch %r not on remote for %s — routing review back "
                    "to original worker machine %s to avoid cross-machine fetch failure",
                    completed.branch, completed.assignment_id, completed.machine_name,
                )
                # #3599: same cordon-aware set as the candidate ranking above
                # — the FULL `paused_set()`. A cordoned worker here really is
                # unavailable: dispatching onto it anyway is the exact bypass
                # #3599 removed, and this branch has no OTHER candidate to
                # fall through to regardless (the branch only exists locally
                # on the original worker).
                from coord.machine_pause import (  # noqa: PLC0415
                    follow_on_paused_set,
                    paused_set,
                )
                paused = paused_set(config.machines)
                worker_machine = next(
                    (m for m in config.machines if m.name == completed.machine_name),
                    None,
                )
                if (
                    worker_machine is not None
                    and worker_machine.can_work_on(completed.repo_name)
                    and worker_machine.name not in paused
                ):
                    # Restrict to just the worker machine — it has the branch locally.
                    candidates = [(worker_machine, True)]
                else:
                    # #3599 (review finding): a cordon is this fleet's own
                    # bounded, self-clearing drain mechanism — unlike an
                    # explicit pause or "machine not in config", it is not a
                    # condition that needs a human to undo. Setting the
                    # sticky `branch_not_on_remote` state here for a
                    # cordon-only unavailability would deny this review
                    # FOREVER: bulk dispatch only ever reconsiders
                    # `review_state in (None, "pending")`, and nothing resets
                    # this value once set, even after the branch is pushed
                    # and the cordon lifts. So when the worker machine's
                    # SOLE reason for being unavailable is an active cordon
                    # (not also an explicit pause or a quiet-hours window —
                    # `follow_on_paused_set` is `paused_set` minus cordons),
                    # leave `review_state` untouched (same as the sibling
                    # "no candidates" denial above) so the next bulk-dispatch
                    # tick genuinely retries it, instead of stalling visibly
                    # in a state nothing but a human clears.
                    non_cordon_paused = follow_on_paused_set(config.machines)
                    cordon_only = (
                        worker_machine is not None
                        and worker_machine.can_work_on(completed.repo_name)
                        and worker_machine.name in paused
                        and worker_machine.name not in non_cordon_paused
                    )
                    if cordon_only:
                        log.warning(
                            "[review] branch %r not on remote for %s and original "
                            "machine %s is cordoned for a release (not paused or "
                            "quiet-hours-covered) — leaving the review pending; "
                            "it retries once the cordon lifts or expires (#3599)",
                            completed.branch, completed.assignment_id,
                            completed.machine_name,
                        )
                        return _deny(
                            f"branch {completed.branch!r} not on remote and "
                            f"original worker machine {completed.machine_name!r} "
                            "is cordoned for a release — waiting for the cordon "
                            "to lift or expire (#3599)"
                        )
                    # Original machine also unavailable for a durable reason
                    # (explicit pause, quiet hours, or not configured/cannot
                    # build this repo) — stall visibly.
                    log.error(
                        "[review] branch %r not on remote for %s and original machine "
                        "%s is unavailable (paused or not configured) — "
                        "review BLOCKED until branch is pushed to origin",
                        completed.branch, completed.assignment_id, completed.machine_name,
                    )
                    completed.review_state = "branch_not_on_remote"
                    return _deny(
                        f"branch {completed.branch!r} not on remote and original "
                        f"worker machine {completed.machine_name!r} is unavailable "
                        "(paused or not configured) — push the branch to origin "
                        "or unpause the worker machine"
                    )

        # Compute the parts that are constant across all candidate machines.

        # #612: merge-base diff — embedded verbatim so the reviewer reviews exactly
        # the branch's own changes (a stale-base diff sweeps in already-merged
        # commits as spurious deletions, #546).  Best-effort: None keeps the
        # fallback three-dot git-diff instructions in the briefing.
        # #1475: fetch the full, untruncated diff once — it's the input to the
        # content-hash (`review_patch_id` below) and must never be the mutated,
        # truncated-with-a-trailer string (hashing that gives a patch-id that can
        # never match the merge-time `branch_patch_id`, which is computed from an
        # uncapped compare-API diff). The display copy shown to the reviewer is
        # then truncated locally from the same fetch — no second `gh` call.
        #
        # #2364: `pr` can legitimately be `None` here — the drive-queue path
        # opens PRs lazily, so "review ran before the PR existed" is a normal
        # timing, not an edge case. Previously that made `full_diff_text`
        # (and therefore `review_patch_id` below) permanently `None` for such
        # a review, which in turn made every later `review-reaffirm` against
        # it fail forever with "missing patch-id data" even though the stored
        # verdict was a real `approve`. Fall back to a direct branch-vs-base
        # compare diff — the exact same API `github_ops.get_branch_patch_id`
        # uses at merge time to fingerprint `branch_patch_id` — so the two
        # sides of the "did the content change" question are always computed
        # the same way, whether or not a PR happens to exist yet.
        #
        # Diffs against the already-resolved `review_head_sha` (fetched
        # live above, before this branch opened), not the bare
        # `completed.branch` ref name, whenever that resolution succeeded —
        # same reasoning as `dispatch_scoped_review`'s own live-head
        # resolution: two separate live reads of a ref name can each
        # observe a different commit if a push lands in between, so diffing
        # against the sha already recorded as `review_head_sha` is the only
        # way to guarantee the diff shown here and the sha this review is
        # recorded against can't end up naming two different commits. Falls
        # back to the ref name when the sha resolution failed, same
        # fail-open posture as everywhere else in this function.
        _diff = diff_fetcher or github_ops.pr_diff
        if pr:
            full_diff_text = _diff(repo.github, pr["number"], max_chars=None)
        else:
            _compare_diff_pre_pr = compare_diff_fetcher or github_ops.get_compare_diff
            try:
                full_diff_text = _compare_diff_pre_pr(
                    repo.github, base_branch, review_head_sha or completed.branch
                )
            except Exception:  # noqa: BLE001 — fail-safe: missing diff is not blocking
                full_diff_text = None

        # #3196 (widened by #4106): cross-check `pr_diff`'s output — both its
        # claimed file set AND its content — against a single fresh, direct
        # compare of the branch's own current refs before trusting it.
        # `get_compare_diff` is queried with `base_branch`/`completed.branch`
        # — ref *names*, which GitHub always resolves fresh to their current
        # tips — so it can't carry `pr_diff`'s own staleness, whichever shape
        # that takes:
        #
        # - #3196: a reviewer was briefed with a diff that showed CLAUDE.md
        #   as changed when the PR never touched it — content from an
        #   earlier, already-merged commit (this repo's seed commit) leaking
        #   in because `gh pr diff` resolves through GitHub's PR-object diff
        #   computation, which can disagree with the branch's real
        #   merge-base diff (async lag, or a rewritten base branch).
        # - #4106: a drive resumed on a PR that was hand-pushed to AFTER the
        #   work row being reviewed left the branch at an older commit. The
        #   hand push rarely touches a file set the earlier commit didn't
        #   already touch, so a file-list-only cross-check agrees with
        #   `pr_diff` even though `pr_diff`'s content still reflects the PR
        #   object's last-computed commit, not the branch's current tip —
        #   and the PR object's own recorded head-commit field moves in
        #   lockstep with the branch tip on a hand push, so comparing
        #   recorded SHAs can never observe this either; only the diff's own
        #   text can. Mirrors `coord.merge_queue.has_approved_review`'s own
        #   "re-read the live branch, never trust a recorded value" posture
        #   one stage earlier, at dispatch time rather than at merge time.
        #
        # Any file `full_diff_text` claims that this compare doesn't
        # corroborate, or any content disagreement even once the file sets
        # agree, makes the whole diff untrustworthy (not just one file or
        # one hunk — a diff computed against the wrong commit is wrong
        # throughout), so it's replaced outright by the compare's own diff
        # (already fetched to run this check) rather than patched.
        #
        # #2364: skip entirely when `pr` is `None` — `full_diff_text` above
        # already came straight from `get_compare_diff`/*compare_diff_fetcher*,
        # the exact source this cross-check would otherwise fetch again to
        # corroborate it against. Re-running it would just spend another
        # `gh` call to confirm a diff agrees with itself.
        if full_diff_text and pr:
            _compare_diff_check = compare_diff_fetcher or github_ops.get_compare_diff
            try:
                compare_diff_text = _compare_diff_check(
                    repo.github, base_branch, completed.branch
                )
            except Exception:  # noqa: BLE001 — fail-open: cross-check unavailable, trust pr_diff
                compare_diff_text = None
            if compare_diff_text is not None:
                known_files_set = set(github_ops.diff_file_paths(compare_diff_text))
                claimed_files = set(github_ops.diff_file_paths(full_diff_text))
                # #3196 review: a pure rename (`diff --git a/old b/new`, no
                # content change) makes `diff_file_paths` report BOTH `old`
                # and `new` as "touched" — the a/b-side header line alone
                # carries no signal they're the same content moving, exactly
                # as `diff_pure_renames`'s own docstring documents for the
                # sealed-tamper carve-out below. `compare_diff_text` runs
                # through the same `diff_file_paths` parsing as
                # `full_diff_text`, so it normally reports the old side too
                # for a genuine, unmodified rename — this exclusion is
                # defense-in-depth for the case where it doesn't (GitHub
                # rendering a rename differently between the two diff
                # endpoints, or the old side legitimately absent because the
                # compare's own content has moved on further than the
                # rename). Drop the old side of any pure rename whose new
                # side the compare confirms before deciding anything is
                # actually unexpected.
                renamed_old_paths = {
                    old for old, new in github_ops.diff_pure_renames(full_diff_text)
                    if new in known_files_set
                }
                unexpected = claimed_files - known_files_set - renamed_old_paths
                stale_content = full_diff_text != compare_diff_text
                if unexpected:
                    log.warning(
                        "[review] %s: diff_fetcher reported file(s) %s not "
                        "present in a fresh compare(%s...%s) — stale/incorrect "
                        "diff base (#3196); replacing with the compare diff",
                        completed.assignment_id, sorted(unexpected),
                        base_branch, completed.branch,
                    )
                    full_diff_text = compare_diff_text
                elif stale_content:
                    log.warning(
                        "[review] %s: diff_fetcher's content disagrees with a "
                        "fresh compare(%s...%s) of the branch's live refs even "
                        "though the file sets agree — likely a hand push after "
                        "the PR object's diff was last computed (#4106); "
                        "replacing with the compare diff",
                        completed.assignment_id, base_branch, completed.branch,
                    )
                    full_diff_text = compare_diff_text

        diff_text = (
            github_ops.truncate_diff_text(full_diff_text) if full_diff_text is not None else None
        )

        # #4490: for a stacked row, the reviewer is handed a SEPARATE,
        # narrower diff — only the commits after the recorded parent head
        # — instead of `diff_text` above. `diff_text`/`full_diff_text`
        # themselves stay computed against `base_branch` unchanged: they
        # feed `review_patch_id` below, which must keep agreeing with the
        # merge-time `branch_patch_id` (also always computed against
        # `base_branch`/`target_branch`, never a stacked parent sha —
        # `coord.merge_queue.refresh_merge_queue_entry_metadata`), or an
        # approved stacked review would read as permanently stale at the
        # merge gate. Fail-safe: a fetch failure here falls back to the
        # unnarrowed `diff_text`, never a blocked dispatch — but
        # `diff_narrowed` below records whether that fallback happened, so
        # the briefing never claims a narrowed, child-only diff when the
        # diff it actually hands the reviewer still carries the parent's
        # commits.
        review_diff_text = diff_text
        diff_narrowed = False
        if stacked_parent is not None:
            _compare_diff_for_stack = compare_diff_fetcher or github_ops.get_compare_diff
            try:
                _stacked_full_diff = _compare_diff_for_stack(
                    repo.github, diff_base_branch, review_head_sha or completed.branch
                )
            except Exception:  # noqa: BLE001 — fail-safe: keep the unnarrowed diff
                _stacked_full_diff = None
            if _stacked_full_diff is not None:
                review_diff_text = github_ops.truncate_diff_text(_stacked_full_diff)
                diff_narrowed = True

        fetch_body = issue_body_fetcher or _fetch_issue_body
        issue_body = fetch_body(repo.github, completed.issue_number)

        # #3112: the worker's own commit messages — one half of the "worker's
        # own claims" section (the other half is completed.completion_summary,
        # already on the Assignment). Fail-open like every other best-effort
        # GitHub read in this function: a fetch failure just means the review
        # briefing has fewer worker-said claims to cross-check, never a
        # blocked dispatch.
        _fetch_commits = commit_messages_fetcher or github_ops.get_pr_commit_messages
        commit_messages: list[str] = []
        if pr:
            try:
                commit_messages = _fetch_commits(repo.github, pr["number"])
            except Exception:  # noqa: BLE001 — fail-open, see docstring
                commit_messages = []

        # #2192: free pre-review nudge (see diff_missing_test_coverage docstring).
        # Logged only, ahead of the paid reviewer dispatch below — never gates,
        # never denies, never mutates `completed`. A false positive here must
        # never cost a round trip, so nothing downstream reads this.
        #
        # Deliberately `log.warning`, not `log.info` (#2192 review follow-up):
        # this repo has zero `logging.basicConfig`/`setLevel`/`addHandler` calls
        # outside tests (see coord/interactive.py:888-898's #865 note on the same
        # trap), so the root logger sits at Python's default WARNING floor with
        # no handler attached — an `INFO` record is filtered before it reaches
        # anywhere and is a silent no-op under every real entry point (`coord
        # serve`, `coord notify`, `reconcile()`). `WARNING` clears that floor and
        # is picked up by `logging`'s handler-of-last-resort, which prints
        # straight to stderr with zero configuration — confirmed empirically:
        # `logging.getLogger("coord.review").warning(...)` in a bare subprocess
        # writes to stderr; `.info(...)` writes nothing.
        if diff_missing_test_coverage(full_diff_text):
            log.warning(
                "[review] %s: diff touches user-visible source with zero test "
                "files changed — matches #2132's 'missing test only' pattern "
                "(free static check, non-blocking; dispatching review as normal)",
                completed.assignment_id,
            )

        # #3489: same free/non-blocking shape as the #2192 nudge above, for
        # the opt-in "shared (backend-neutral) scenario" rule — inert (never
        # logs) for a repo absent from `reviews.require_shared_scenario`.
        if diff_missing_shared_scenario(
            full_diff_text,
            repo_name=repo.name,
            reviews_cfg=config.reviews,
            completion_summary=completed.completion_summary,
        ):
            log.warning(
                "[review] %s: repo %r opted into reviews.require_shared_scenario "
                "and this diff changes user-visible behavior but adds/extends no "
                "shared scenario under %r (free static check, non-blocking; "
                "dispatching review as normal — the reviewer's briefing names "
                "the rule)",
                completed.assignment_id, repo.name,
                config.reviews.require_shared_scenario.get(repo.name),
            )

        # #1811: does the resolved review provider share the worker's model
        # family? ``completed.provider_name`` is the *resolved* name recorded at
        # work-dispatch time (spec > repo > providers.default); ``None`` means a
        # row predating #324 or a path that doesn't set it, which the rest of
        # the codebase (e.g. coord/gates.py's TUI rendering) treats as the
        # implicit "claude" default. Provider co-location is a larger loss of
        # independence than machine co-location (a fresh session removes shared
        # context, but not shared blind spots) — surfaced below in the
        # reviewer's own briefing, mirroring ``same_as_worker``.
        worker_provider_name = completed.provider_name or "claude"
        provider_same_as_worker = review_provider_name == worker_provider_name
        if provider_same_as_worker:
            log.info(
                "[review] %s: reviewer provider %r matches worker provider — "
                "reduced independence (shared model family)",
                completed.assignment_id, review_provider_name,
            )

        # Pin the reviewer's model to avoid the agent defaulting to Opus (#911).
        # #1430: models.labels never picks the reviewer's model; it only
        # floors it (below).
        # #1650: `models.pinned["review"]` (default: "opus") wins over
        # `models.default` outright — the final review gates every merge
        # and must never be silently degraded by a cost-driven ladder or a
        # usage-gate reroute, so this is checked ahead of (and instead of)
        # `models.default`, never folded into it.
        # A re-review (`completed.review_iteration > 0` — i.e. `completed`
        # is itself a bounce-fix worker) pins to the fleet default `sonnet`
        # instead — see `ModelsConfig.model_for_review`. Either way the
        # issue's `models.labels` model is a floor, so a `tier:large` issue
        # is never re-reviewed below `opus`.
        from coord.auto_loop import cached_issue_labels  # noqa: PLC0415

        issue_labels = cached_issue_labels(completed.repo_name, completed.issue_number)
        review_models = config.models_for_provider(review_provider_name)
        review_model_alias = review_models.model_for_review(
            getattr(completed, "review_iteration", 0) or 0,
            issue_labels,
        )
        review_model_wire = review_models.resolve(review_model_alias)

        # #821: branch HEAD SHA — captured once, above, ahead of the #4002
        # gate call; staleness detected post-review.

        # #1475: fingerprint the *full* merge-base diff (`full_diff_text`, computed
        # above) — not the display-truncated `diff_text` — so this matches the
        # merge-time counterpart (`get_branch_patch_id`, also uncapped) for any PR
        # whose diff exceeds the display truncation threshold. Stored alongside
        # review_head_sha so a later commit-bound staleness check (a rebase moving
        # the SHA) can carry the approval forward when the content is byte-identical.
        _compute_patch_id = patch_id_computer or github_ops.compute_patch_id
        review_patch_id: str | None = None
        try:
            review_patch_id = _compute_patch_id(full_diff_text)
        except Exception:  # noqa: BLE001 — fail-safe: missing patch-id is not blocking
            pass

        # #603: per-issue context digest (cross-repo deps / prior findings).
        from coord.state import issue_context_block  # noqa: PLC0415
        context_prefix = issue_context_block(completed.repo_name, completed.issue_number)

        # #944 sealing v1: flag tests/acceptance/ as sealed when this repo has an
        # oracle-loop acceptance driver configured — the reviewer must reject any
        # diff that touches it (docs/ORACLE_LOOP.md).
        #
        # #1552: the set is DERIVED from the driver definition rather than
        # hardcoded to that one literal. `tests/acceptance/` alone fits a
        # directory-discovered suite (`pytest tests/acceptance/{ms}`) and is
        # structurally unsatisfiable for an entry-point-linked one
        # (`cargo test --test acceptance` sees nothing until `tui/tests/
        # acceptance.rs` include!s the slice) — under #1175's blanket refusal a
        # `test-author` on the Rust route could only wire its slice in and be
        # bounced, or leave it unwired and ship dead code. Each route now
        # declares its own `entrypoint:`.
        sealed_paths = config.acceptance.sealed_paths(completed.repo_name)
        sealed_entrypoints = [
            ep for ep in config.acceptance.entrypoints(completed.repo_name)
            if ep in sealed_paths
        ]
        # #3509: the Tier-2 lane-kind entrypoints EXCLUDED from sealed_paths
        # above — additive-only, mechanically enforced by
        # `_lane_entrypoint_violation_lines` instead of the sealed-path rule.
        additive_only_entrypoints = config.acceptance.additive_only_entrypoints(
            completed.repo_name
        )

        # #2966: coordinator-owned docs (repo's own CLAUDE.md plus anything it
        # additionally lists under coordinator_only_files) — see
        # coordinator_owned_docs' docstring for why this doesn't depend on the
        # repo actually configuring coordinator_only_files.
        coordinator_doc_paths = coordinator_owned_docs(repo)

        # #3202: advisory-only surfacing — does this issue's milestone carry
        # a Gate-A contract AND exempt one or more issues from the
        # acceptance-slice gate? Fetched independently of `base_branch`
        # above: the acceptance driver / Gate-A machinery applies whether or
        # not the repo opted into the `develop_branch` git model, so this
        # can't reuse that milestone lookup. Cheap no-op (no `gh` call) for
        # every repo with no acceptance driver configured at all.
        _fetch_ms = milestone_fetcher or _fetch_issue_milestone_number
        try:
            _gate_a_milestone_number = (
                _fetch_ms(repo.github, completed.issue_number)
                if config.acceptance.has_driver(repo.name)
                else None
            )
        except Exception:  # noqa: BLE001 — fail-open: advisory, never blocking
            _gate_a_milestone_number = None
        try:
            gate_a_exempt_warning_text = _fetch_gate_a_exempt_warning(
                repo, config, _gate_a_milestone_number,
                file_fetcher=gate_a_manifest_fetcher,
            )
        except Exception:  # noqa: BLE001 — fail-open: advisory, never blocking
            gate_a_exempt_warning_text = None

        # #3212: same advisory posture, one hop further down the same promise
        # chain — does this milestone's `exempt:` list defer coverage to
        # another issue whose delivery was never actually verified?
        try:
            exempt_dependency_warnings_text = _fetch_exempt_dependency_warnings(
                repo, config, _gate_a_milestone_number,
                file_fetcher=gate_a_manifest_fetcher,
                issue_is_closed=exempt_dependency_issue_is_closed_fetcher,
            )
        except Exception:  # noqa: BLE001 — fail-open: advisory, never blocking
            exempt_dependency_warnings_text = None

        # #3212 "Related mitigation": the reviewer's own copy of the same
        # Gate-A contract/mocks pointer the worker's briefing gets (#945) —
        # the format-converter ms-1 incident's root cause was never showing
        # this to EITHER of them, exempted or not.
        try:
            oracle_contract_note_text = _fetch_oracle_loop_contract_note(
                repo, config, _gate_a_milestone_number, completed.issue_number,
                file_fetcher=gate_a_manifest_fetcher,
            )
        except Exception:  # noqa: BLE001 — fail-open: advisory, never blocking
            oracle_contract_note_text = None

        # #4189: does this issue's milestone's tracking (epic) issue declare
        # a tranche convention? Resolved independently of
        # `config.acceptance.has_driver` — that predicate means "does this
        # repo run the oracle loop", unrelated to whether the epic declared
        # deferred scope, so every repo (including the ones with no
        # acceptance driver configured) gets this lookup. Reuses whichever
        # milestone fetch already ran earlier on THIS dispatch instead of
        # paying twice: `_resolve_pr_base_branch`'s `develop_branch` fetch
        # above when the repo opted into that git model, or
        # `_gate_a_milestone_number`'s fetch when the repo has an
        # acceptance driver. Only a repo with NEITHER pays a fresh `gh`
        # call here.
        if getattr(repo, "develop_branch", None):
            _tranche_milestone_number = _develop_branch_milestone_number
        elif config.acceptance.has_driver(repo.name):
            _tranche_milestone_number = _gate_a_milestone_number
        else:
            try:
                _tranche_milestone_number = _fetch_ms(
                    repo.github, completed.issue_number
                )
            except Exception:  # noqa: BLE001 — fail-open: advisory, never blocking
                _tranche_milestone_number = None
        try:
            tranche_convention_note_text = _fetch_tranche_convention_note(
                repo, _tranche_milestone_number,
                open_issue_lister=tranche_open_issue_lister,
                closed_epic_lister=tranche_closed_epic_lister,
            )
        except Exception:  # noqa: BLE001 — fail-open: advisory, never blocking
            tranche_convention_note_text = None

        # #3674: the pre-review mechanical gate runs FIRST, ahead of the
        # #3180 sealed-path/coordinator-doc check below — both are "mechanical,
        # before a review leg is spent" short-circuits, but this one's checks
        # (added-lines comment lint, CHANGELOG, smoke-spec additive-only,
        # semver, feature matrix) are configured per repo via
        # `config.prereview_gate`, disabled (a no-op) for any repo that never
        # sets one. Same UNTRUNCATED `full_diff_text` as the #3180 check, for
        # the same reason.
        #
        # #3674 review round 1 (blocking): `repo_path` here MUST be the
        # original WORKER machine's checkout (`completed.machine_name`), not
        # `candidates[0][0]` — the top-ranked REVIEWER candidate, which
        # `_ranked_reviewer_candidates` prefers to be a DIFFERENT machine
        # from the worker precisely for review independence, and so has no
        # reason to hold this branch at all. The worker machine is the one
        # place this fleet already trusts to have the branch checked out
        # without a fetch (see the #586 branch_not_on_remote handling above
        # — "only the original worker machine has it locally"). Even then,
        # `run_prereview_gate` re-verifies that local checkout's actual HEAD
        # against `review_head_sha` (computed above, #821) before trusting
        # it for a `semver_command`/`feature_matrix` `subprocess.run` — see
        # that function's docstring. A gate CRASH (hung command past its
        # internal timeout turning into a `TimeoutExpired`-derived finding
        # rather than an exception aside, a misconfigured command raising
        # something unexpected, ...) must never abort the entire
        # `dispatch_pending_reviews` batch the way an uncaught exception
        # here would (the #3113 outer except in `dispatch_review` releases
        # the claim and RE-RAISES past this call) — fail OPEN (log loudly,
        # treat as "gate found nothing") and fall through to the #3180
        # check / real review dispatch below, exactly like every other
        # advisory-only computation already in this function.
        _gate_worker_machine = next(
            (m for m in config.machines if m.name == completed.machine_name), None
        )
        _gate_repo_path = (
            _gate_worker_machine.repo_path(completed.repo_name)
            if _gate_worker_machine is not None else None
        )
        try:
            _gate_result: GateResult = run_prereview_gate(
                diff_text=full_diff_text,
                repo_config=config.prereview_gate.for_repo(completed.repo_name),
                repo_path=_gate_repo_path,
                expected_head_sha=review_head_sha,
            )
        except Exception:  # noqa: BLE001 — fail-open: a gate crash must never
            # abort the whole bulk review-dispatch pass (see comment above).
            log.exception(
                "[review] %s: prereview mechanical gate crashed — treating "
                "as passed (fail-open) and continuing to review dispatch",
                completed.assignment_id,
            )
            _gate_result = GateResult(passed=True)
        if not _gate_result.passed:
            gate_review = _record_prereview_gate_verdict(
                completed, board, config,
                repo=repo,
                pr=pr,
                candidates=candidates,
                findings=_gate_result.findings,
                now=now,
            )
            _claim_held = False  # released by the terminal write above (#3113)
            return gate_review

        # #4287: is this diff native-visible, and — only if so — does
        # GitHub already carry a #4286 native-evidence capture for it? Both
        # computed BEFORE the #3180 mechanical short-circuit below so a
        # missing capture can join that same short-circuit instead of a
        # second, independently-maintained check (#2096, "one question, one
        # answer"). The comment fetch is skipped entirely for a non-native-
        # visible diff — no reason to pay a `gh` round trip most repos will
        # never need.
        native_visible = diff_is_native_visible(
            repo=repo,
            issue_body=issue_body,
            labels=issue_labels,
            diff_text=full_diff_text,
            capability_rules=config.smoke_tests.capability_rules,
        )
        native_evidence_producer = native_evidence_producer_available(repo)
        native_evidence_bodies: list[str] = []
        native_evidence_has_capture = True
        if native_visible:
            fetch_native_comments = (
                native_evidence_comments_fetcher or github_ops.get_issue_comments
            )
            try:
                _native_comments = fetch_native_comments(
                    repo.github, completed.issue_number
                )
            except Exception:  # noqa: BLE001 — fail-open: see docstring —
                # a `gh` fetch failure is an infra problem, never proof the
                # evidence is missing.
                log.exception(
                    "[review] %s: native-evidence comment fetch failed — "
                    "treating evidence as present (fail-open)",
                    completed.assignment_id,
                )
                _native_comments = None
            if _native_comments is not None:
                native_evidence_bodies = native_evidence_comment_bodies(_native_comments)
                native_evidence_has_capture = native_evidence_capture_present(
                    native_evidence_bodies
                )

        # #3180: short-circuit BEFORE spending a review leg. `build_review_
        # briefing` below would compute this exact same check purely to
        # decide which paragraph to print in the reviewer's prompt — the
        # condition is already known and the verdict is already
        # unconditional, so dispatching a fresh `claude -p` session just to
        # have it read that paragraph and agree adds no information. Use the
        # UNTRUNCATED `full_diff_text` here (not the display-truncated
        # `diff_text` below) so a violation past the display cutoff is never
        # missed.
        _mechanical = _mechanical_mandatory_verdict(
            assignment_type=completed.type,
            diff_text=full_diff_text,
            sealed_paths=sealed_paths,
            sealed_entrypoints=sealed_entrypoints,
            coordinator_doc_paths=coordinator_doc_paths,
            additive_only_entrypoints=additive_only_entrypoints,
            native_visible=native_visible and native_evidence_producer,
            native_evidence_has_capture=native_evidence_has_capture,
            repo_name=completed.repo_name,
        )
        if _mechanical is not None:
            mech_kind, mech_touched, mech_lines = _mechanical
            mechanical_review = _record_mechanical_review_verdict(
                completed, board, config,
                repo=repo,
                pr=pr,
                candidates=candidates,
                kind=mech_kind,
                touched_paths=mech_touched,
                banner_lines=mech_lines,
                now=now,
            )
            _claim_held = False  # released by the terminal write above (#3113)
            return mechanical_review

        client = http_client or httpx

        # Iterate candidates in priority order.  On agent rejection (4xx from a
        # misconfigured agent, health-check filter on a drifted config, etc.) we
        # log a warning and try the next candidate instead of giving up silently.
        # Only definitive rejections (4xx responses or health-check exclusions) set
        # had_rejection=True; transient network failures leave the row as "pending"
        # so the next reconcile/notify pass retries automatically.
        had_rejection = False
        for machine, same_as_worker in candidates:
            # Fix #2 (PREVENTATIVE): pre-filter against the agent's /health
            # ``repos`` list so a drifted local config can't pick a machine that
            # will 400.  Fail-open: None means "probe failed, include anyway".
            # #1485: an empty list is NOT the same as None here — it means "this
            # agent has no local coordinator.yml at all" (the expected, correct
            # state for a worker-only machine — coordinator.yml lives on
            # dellserver only), which matches the agent's own interpretation in
            # AgentServer.assign (`if self.repos and spec.repo_name not in
            # self.repos`, coord/agent.py) where an empty list is falsy and means
            # "no restriction, accept everything." Treat `[]` the same way here —
            # only a *non-empty* advertised list that omits the repo is a genuine
            # drift signal worth skipping the candidate for.
            _hc = health_checker if health_checker is not None else _fetch_agent_advertised_repos
            advertised = _hc(machine.host)
            if advertised and completed.repo_name not in advertised:
                log.warning(
                    "[review] skipping candidate %s: /health advertises repos %r "
                    "but repo %r is not listed — possible config drift",
                    machine.name, advertised, completed.repo_name,
                )
                had_rejection = True
                continue

            # #3371: skip a candidate a live probe confirms has a dead
            # claude credential — the mechanical "not routable" enforcement
            # #3371 asks for, applied at the exact chokepoint #3367's
            # incident went through (four review dispatches to precision,
            # each failing at turn 1 for $0.00). Fail-open on a probe that
            # can't answer, same as the repos check just above.
            _cf = credential_fetcher if credential_fetcher is not None else _fetch_agent_claude_credential_ok
            if not _cf(machine.host):
                log.warning(
                    "[review] skipping candidate %s: claude-credential probe "
                    "failed — not routable (#3371)",
                    machine.name,
                )
                had_rejection = True
                continue

            repo_path = machine.repo_path(completed.repo_name)
            if repo_path is None:
                log.warning(
                    "[review] skipping candidate %s: no repo_path for %r",
                    machine.name, completed.repo_name,
                )
                continue

            claude_md = claude_md_reader(Path(repo_path).expanduser())

            # #476 / #612: briefing is rebuilt per candidate because same_as_worker
            # (warning note in the briefing) and claude_md path can differ between
            # machines.
            briefing = context_prefix + build_review_briefing(
                pr_number=pr["number"] if pr else None,
                pr_url=pr["url"] if pr else None,
                repo_github=repo.github,
                repo_name=repo.name,
                issue_number=completed.issue_number,
                issue_title=completed.issue_title,
                issue_body=issue_body,
                branch=completed.branch,
                worker_machine=completed.machine_name,
                same_as_worker=same_as_worker,
                provider_same_as_worker=provider_same_as_worker,
                review_provider=review_provider_name,
                reviews_cfg=config.reviews,
                repo_claude_md=claude_md,
                review_head_sha=review_head_sha,
                # #4490: narrows to the stacked parent's recorded head sha
                # for a stacked row that actually narrowed (`diff_narrowed`);
                # byte-identical to `base_branch` for every other row, and
                # also for a stacked row whose narrowing fetch failed — the
                # diff handed to the reviewer in that case is the unnarrowed
                # one computed against `base_branch`, so the fallback diff
                # command text must name that, not the parent sha.
                default_branch=diff_base_branch if diff_narrowed else base_branch,
                diff_base_is_sha=diff_narrowed,
                stacked_on_parent=(
                    f"{stacked_parent.repo}#{stacked_parent.issue}"
                    if stacked_parent is not None else None
                ),
                diff_narrowed=diff_narrowed,
                # #476: a fix worker carries review_iteration > 0; its re-review is
                # scoped to the fix delta rather than re-reviewing the whole PR.
                review_iteration=getattr(completed, "review_iteration", 0) or 0,
                diff_text=review_diff_text,
                sealed_paths=sealed_paths,
                sealed_entrypoints=sealed_entrypoints,
                additive_only_entrypoints=additive_only_entrypoints,
                coordinator_doc_paths=coordinator_doc_paths,
                assignment_type=completed.type,
                completion_summary=completed.completion_summary,
                commit_messages=commit_messages,
                gate_a_exempt_warning=gate_a_exempt_warning_text,
                exempt_dependency_warnings=exempt_dependency_warnings_text,
                oracle_contract_note=oracle_contract_note_text,
                tranche_convention_note=tranche_convention_note_text,
                native_visible=native_visible,
                native_evidence_comment_bodies=native_evidence_bodies,
                native_evidence_producer=native_evidence_producer,
            )

            payload = {
                "repo_name": completed.repo_name,
                "repo_path": repo_path,
                "issue_number": completed.issue_number,
                "issue_title": f"[review] {completed.issue_title}",
                "briefing": briefing,
                "files_allowed": [],
                "files_forbidden": [],
                "pull_repos": [],
                "type": "review",
                "model": review_model_wire,
                "system_prompt": REVIEWER_SYSTEM_PROMPT,
                "review_target": str(pr["number"]) if pr else completed.branch,
                # #255: review checkout uses the PR branch, but the agent's worktree
                # setup still consults `branch` as the integration base when no PR
                # branch exists locally yet.  Match the work-dispatch path.
                "branch": base_branch or "main",
            }
            # #1811: carry the resolved review provider onto the wire the same
            # way coord.dispatch.dispatch() does for work — without this the
            # agent's own AssignmentSpec.provider stays None and it silently
            # runs its legacy default worker command regardless of what
            # guard_unattended_dispatch resolved above, which is exactly the
            # "configuration appears to work while doing nothing" trap #1811
            # calls out. Gated by the same helper dispatch() uses so a vanilla,
            # uncustomized "claude" resolution keeps an unconfigured
            # deployment's wire payload byte-identical to before this field
            # existed.
            from coord.dispatch import _wire_payload_needs_provider_field  # noqa: PLC0415

            if review_provider_name and _wire_payload_needs_provider_field(
                review_provider_name, config,
            ):
                payload["provider"] = review_provider_name

            url = f"http://{machine.host}:{AGENT_PORT}/assign"
            try:
                resp = client.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
                resp.raise_for_status()
                agent_response = resp.json()
            except httpx.HTTPStatusError as exc:
                # Fix #1 (PRIMARY): the agent definitively rejected the dispatch
                # (e.g. 400 "does not handle repo 'x'").  Try the next candidate
                # instead of silently returning None and leaving review_state as
                # 'pending' (#904).
                #
                # #904 (fix #2): only a 4xx is a *definitive* rejection — it means
                # the agent looked at the request and refused it (bad repo, bad
                # payload, etc.), which is a config-drift signal.  A 5xx means the
                # agent's own handler blew up (mid-restart, disk full, unhandled
                # exception) and says nothing about whether this agent/repo pairing
                # is valid — treat it like the transient network branch below so
                # the row stays "pending" and retries next pass instead of
                # permanently stalling as "no_eligible_reviewer".
                if exc.response.is_client_error:
                    log.warning(
                        "[review] agent %s rejected dispatch with HTTP %d — "
                        "trying next reviewer candidate",
                        machine.name, exc.response.status_code,
                    )
                    had_rejection = True
                else:
                    log.warning(
                        "[review] agent %s returned server error HTTP %d (transient) — "
                        "trying next reviewer candidate",
                        machine.name, exc.response.status_code,
                    )
                continue
            except (httpx.HTTPError, httpx.TimeoutException) as exc:
                # Transient network failure — try next candidate, and if all
                # fail transiently, leave review_state unchanged so the next
                # reconcile/notify pass retries automatically.
                log.warning(
                    "[review] agent %s unreachable (%s) — trying next reviewer candidate",
                    machine.name, exc,
                )
                continue

            # Dispatch accepted — record the review assignment and return.
            review_assignment = Assignment(
                machine_name=machine.name,
                repo_name=completed.repo_name,
                issue_number=completed.issue_number,
                issue_title=f"[review] {completed.issue_title}",
                files_allowed=[],
                files_forbidden=[],
                briefing=briefing,
                assignment_id=agent_response.get("id") or uuid.uuid4().hex[:12],
                status="running",
                branch=completed.branch,
                pr_url=pr.get("url") if pr else None,
                dispatched_at=now if now is not None else time.time(),
                type="review",
                review_target=str(pr["number"]) if pr else completed.branch,
                review_of_assignment_id=completed.assignment_id,
                model=review_model_alias,
                # #1811: record the resolved review provider the same way
                # coord.dispatch.dispatch() records the work provider — so the
                # TUI/audit trail can distinguish a review that ran through
                # `reviews.provider`/`repo.provider` from one that fell through
                # to `providers.default`, instead of guessing "claude" for every
                # review row the way a `None` here used to force.
                provider_name=review_provider_name,
                review_head_sha=review_head_sha,
                review_patch_id=review_patch_id,
                # #1553: a review of an oracle-loop acceptance slice is work for
                # the CHILD issue, not for the milestone's tracking issue that
                # `completed.issue_number` carries. Inherit the slice attribution
                # so the child's Pipeline row shows the review as activity and
                # its cost rolls up to the child. None for every ordinary review
                # (the parent has no `for_issue_number`), so nothing changes for
                # non-slice work. See `coord.models.effective_issue_number`.
                for_issue_number=completed.for_issue_number,
            )
            board.active.append(review_assignment)

            from coord.state import record_dispatched_assignment  # noqa: PLC0415
            record_dispatched_assignment(
                assignment=review_assignment,
                repo_github=repo.github,
            )

            return review_assignment

        # All candidates exhausted.  Distinguish definitive rejection (config
        # drift, drifted agent config) from transient network failures.
        if had_rejection:
            # At least one agent definitively rejected the repo — stall visibly
            # with a named state so `coord status` can surface an actionable error
            # and the pending-review loop stops silently retrying (#904).
            log.error(
                "[review] all reviewer candidates rejected dispatch for %s "
                "(repo=%r, branch=%r) — setting review_state='no_eligible_reviewer'. "
                "Check that every agent's repos list includes %r.",
                completed.assignment_id, completed.repo_name, completed.branch,
                completed.repo_name,
            )
            completed.review_state = "no_eligible_reviewer"
            completed.review_dispatch_reason = (
                f"all reviewer candidates rejected dispatch for repo "
                f"{completed.repo_name!r} (config drift — check every agent's "
                "repos list)"
            )
        else:
            # Only transient failures — leave review_state unchanged so the next
            # reconcile/notify pass retries automatically.
            log.warning(
                "[review] all reviewer candidates unreachable for %s "
                "(repo=%r) — will retry on next reconcile/notify pass",
                completed.assignment_id, completed.repo_name,
            )
            completed.review_dispatch_reason = (
                f"all reviewer candidates unreachable for repo "
                f"{completed.repo_name!r} — transient, will retry automatically"
            )
        # #3113: this tail doesn't go through `_deny` (it sets `review_state`
        # directly, distinguishing the rejected/unreachable cases) but it is
        # still a path that produced no dispatched review, so the claim taken
        # above must be released the same way every `_deny(...)` call releases
        # it — otherwise a transient "all candidates unreachable" pass would
        # permanently strand this work assignment behind a claim nothing else
        # will ever clear.
        if _claim_held:
            from coord.state import release_review_dispatch_claim  # noqa: PLC0415

            release_review_dispatch_claim(completed.assignment_id)
            _claim_held = False
        # #4002: same reasoning as the per-assignment claim above — this
        # tail doesn't go through `_deny`, but it's still a "no review
        # dispatched" path, so the item lease must be released here too.
        _release_item_lease()
        return None
    except Exception:
        # #3113: any unhandled exception in the ~500 lines between the
        # claim above and a successful dispatch (pr_lookup, briefing
        # assembly, JSON handling of agent_response, ...) used to
        # propagate straight past every `_deny(...)` release path,
        # permanently stranding this work assignment's review dispatch
        # behind a claim nothing would ever clear (no row is created for
        # a raised exception, so the terminal-status release hook in
        # `coord.issue_store._update_local_state` never fires either).
        # This is the safety net: release-then-reraise, so the caller
        # still sees the original failure (fail-open, like every other
        # transient-error path in this function) but the claim is never
        # left held by a session that no longer exists to release it.
        if _claim_held:
            from coord.state import release_review_dispatch_claim  # noqa: PLC0415

            release_review_dispatch_claim(completed.assignment_id)
            _claim_held = False
        # #4002: the item lease needs the same release-then-reraise safety net.
        _release_item_lease()
        raise


def newest_done_work_leg(
    board: Board, repo_name: str, issue_number: int
) -> Assignment | None:
    """The newest ``status="done"`` work-like leg for ``(repo_name,
    issue_number)`` — the leg whose head the Review gate must judge (#3668).

    Keyed on :func:`coord.models.effective_issue_number` (#1553), ordered by
    ``dispatched_at`` with the assignment id as a stable tie-break, matching
    :func:`coord.claim.superseding_work_row`.
    """
    from coord.models import effective_issue_number  # noqa: PLC0415

    legs = [
        a
        for a in list(board.active) + list(board.completed)
        if a.type in WORK_LIKE_TYPES
        and a.status == "done"
        and a.repo_name == repo_name
        and effective_issue_number(a) == issue_number
    ]
    if not legs:
        return None
    return max(legs, key=lambda a: (a.dispatched_at or 0.0, a.assignment_id or ""))


def superseding_work_leg(c: Assignment, board: Board) -> Assignment | None:
    """The newer work-like leg on *c*'s issue that has superseded it, or
    ``None`` when *c* is itself the newest (#4257).

    One question, one answer: :func:`bulk_review_eligibility_blockers` and
    :func:`coord.auto_loop.run_for_fix_transition` both need to know whether
    *c* is still the newest done work-like leg on its issue before treating
    it as review-eligible — a stale leg left at ``review_state in (None,
    "pending")`` after a later leg on the same issue completed must defer
    to that later leg rather than getting its own review dispatched and
    anchoring ``review_of_assignment_id`` to the wrong round. Sharing this
    helper means both call sites can never disagree about which leg that
    is.
    """
    from coord.models import effective_issue_number  # noqa: PLC0415

    if c.type not in WORK_LIKE_TYPES or not c.assignment_id:
        return None
    newest = newest_done_work_leg(board, c.repo_name, effective_issue_number(c))
    if newest is not None and newest.assignment_id != c.assignment_id:
        return newest
    return None


def review_could_have_seen_head(review: Assignment, work: Assignment) -> bool:
    """Whether *review* was dispatched late enough to have actually read
    *work*'s head — the one-line discriminator a scoped re-review relies on
    (it deliberately carries an OLDER round's ``review_of_assignment_id``,
    see ``dispatch_scoped_review``'s docstring) to tell a round it already
    covers from one it has never seen.

    Factored out of :func:`superseded_review_gap` so every caller that
    needs to answer "did this review cover this round's head" — including
    :func:`coord.auto_loop.propagate_review_verdict`'s re-parent — uses the
    exact same predicate and can never disagree with it.
    """
    head_ready_at = work.finished_at or work.dispatched_at or 0.0
    return (review.dispatched_at or 0.0) >= head_ready_at


def superseded_review_gap(
    board: Board, repo_name: str, issue_number: int
) -> tuple[Assignment, Assignment] | None:
    """``(newest_leg, latest_review)`` when the issue's latest review judged
    an OLDER work leg than the newest done one, and that newest leg has no
    review of its own (#3668) — else ``None``.

    That is the vimcode#1877 shape: a request-changes review of leg A, a fix
    leg B completed and passed Test, and nothing ever reviewed B — yet
    every reader that looked at "the latest review" (``coord diagnose
    --stage review``) saw a perfectly healthy terminal review and stopped
    there. A review of a superseded leg says nothing about the newest head.

    #4328: "covers" here is :func:`coord.claim.review_covers_head`, not the
    bare identity-only :func:`coord.claim.review_covers` — a leg dispatched
    to address a Test failure that needed no code change at all (a flaky
    retry) shares its predecessor's exact commit under a different
    assignment id, and `coord.merge_queue.head_already_approved` (the
    dispatch gate's own #4002 check) already treats that commit as
    approved. Using the narrower identity check here would recommend
    `coord review <newest>` for a head #4002 is guaranteed to refuse —
    exactly the permanently-wedged disagreement #4328 reported.
    """
    newest = newest_done_work_leg(board, repo_name, issue_number)
    if newest is None or not newest.assignment_id:
        return None
    reviews = [
        a
        for a in list(board.active) + list(board.completed)
        if a.type == "review"
        and a.repo_name == repo_name
        and a.issue_number == newest.issue_number
    ]
    if not reviews:
        return None
    if any(review_covers_head(r, newest, board=board) for r in reviews):
        return None
    latest = max(reviews, key=lambda a: (a.dispatched_at or 0.0, a.assignment_id or ""))
    # A review dispatched after the newest leg finished already saw its head
    # (a scoped re-review deliberately carries the OLDER leg's id), so it is
    # not a gap.
    if review_could_have_seen_head(latest, newest):
        return None
    return newest, latest


# #3668: how long a newest done leg must have been finished before a stale
# `review_state="dispatched"` with no review row is trusted as stale rather
# than as a dispatch still being persisted. Mirrors `coord.diagnose`'s
# `_REVIEW_CLAIM_LEAK_GRACE_SECS` — it has to outlast a worst-case
# multi-candidate `dispatch_review` (several 60s `/assign` POSTs).
_NEWEST_HEAD_HEAL_GRACE_SECS = 600.0


def heal_unreviewed_newest_work_legs(
    board: Board, *, logger=None, now: float | None = None
) -> list[str]:
    """Reset a stale ``review_state="dispatched"`` back to ``"pending"`` on
    the newest done work leg of an issue when no review of that leg exists
    (#3668). Returns the healed assignment ids; mutates *board* in memory
    (the caller persists it, as with every other write here).

    ``dispatch_pending_reviews`` only ever considers rows whose
    ``review_state`` is ``None``/``"pending"``, so a leg left at
    ``"dispatched"`` with nothing actually dispatched for it (a racing
    whole-board save, a dispatch whose review row never landed) is skipped
    by every pass, forever ("[review dispatched]" with no review anywhere).
    This is the sibling of the vimcode#1877 stall, not that stall itself:
    #1877's leg read "[awaiting review]" (``pending``), which the bulk pass
    DOES consider — that shape is closed by isolating per-row dispatch
    failures in :func:`dispatch_pending_reviews` (#3668 review round 1).

    Deliberately narrow — every condition below is evidence nothing will
    review this head on its own:

    * the row is the issue's **newest** done work-like leg (an older leg is
      superseded; reviewing it is the wrong target);
    * no ``type="review"`` row anywhere carries its id;
    * no review for the issue is in flight right now, and none was
      dispatched after this leg finished (a #3161 scoped re-review covers
      the newest head while carrying the OLDER leg's id — don't double it);
    * no terminal verdict is recorded for it (in memory or in the DB, #3670
      — one review per leg);
    * it finished at least :data:`_NEWEST_HEAD_HEAL_GRACE_SECS` ago (a row
      with no ``finished_at`` is never healed — no evidence it is stale);
    * no review-dispatch claim is held for it — a held claim means a
      ``dispatch_review`` is in flight right now (or a leaked claim, which
      ``coord diagnose --stage review --reset`` releases; re-pending the row
      would only make every pass deny on the claim).
    """
    from coord.models import effective_issue_number  # noqa: PLC0415
    from coord.state import has_recorded_review_verdict, has_review_claim  # noqa: PLC0415

    log_ = logger or log
    now_ = time.time() if now is None else now
    healed: list[str] = []
    pool = list(board.active) + list(board.completed)
    active_ids = {id(a) for a in board.active}
    for c in board.completed:
        if (
            c.review_state != "dispatched"
            or c.type not in WORK_LIKE_TYPES
            or c.status != "done"
            or not c.assignment_id
            or c.review_verdict is not None
        ):
            continue
        if c.finished_at is None or now_ - c.finished_at < _NEWEST_HEAD_HEAL_GRACE_SECS:
            continue
        if newest_done_work_leg(board, c.repo_name, effective_issue_number(c)) is not c:
            continue
        if any(review_covers(r, c.assignment_id, board=board) for r in pool):
            continue
        head_ready_at = c.finished_at or c.dispatched_at or 0.0
        if any(
            r.type == "review"
            and r.repo_name == c.repo_name
            and r.issue_number == c.issue_number
            and (
                id(r) in active_ids
                or r.status in ("running", "pending")
                or (r.dispatched_at or 0.0) >= head_ready_at
            )
            for r in pool
        ):
            continue
        if has_recorded_review_verdict(c.assignment_id):
            continue
        if has_review_claim(c.assignment_id):
            continue
        log_.warning(
            "newest-head review gap (#3668): %s (%s #%s) is the newest done "
            "work leg and reads review_state='dispatched', but no review of "
            "it exists or is in flight — resetting to 'pending' so it is "
            "dispatched instead of waiting forever.",
            c.assignment_id, c.repo_name, c.issue_number,
        )
        c.review_state = "pending"
        healed.append(c.assignment_id)
    return healed


def bulk_review_eligibility_blockers(
    c: Assignment, board: Board, *, gate_test: bool
) -> list[str]:
    """Why :func:`dispatch_pending_reviews`'s bulk pass will NOT consider
    *c* for a review — empty when it is eligible (#3668).

    This IS the bulk pass's eligibility filter (it calls this, never a copy
    of it), so ``coord diagnose --stage review`` reports exactly the
    condition that is holding a pending newest head back — the vimcode#1877
    stall left a test-passed fix leg at "[awaiting review]" for 2h12m and
    nothing anywhere said which guard was declining it.
    """
    from coord.claim import has_active_work_followup  # noqa: PLC0415
    from coord.models import effective_issue_number  # noqa: PLC0415

    reasons: list[str] = []
    if c.review_state not in (None, "pending"):
        reasons.append(f"review_state={c.review_state!r} (only None/'pending' is eligible)")
    if c.type not in WORK_LIKE_TYPES:
        reasons.append(f"type={c.type!r} is not reviewable work")
    # #1534: only a genuinely SUCCESSFUL completion is review-eligible.
    # `dispatch_review` has always refused a non-`done` row internally, but
    # the bulk loop used to feed it every `failed`/`advisory` row on the
    # board on every pass (they carry `review_state=None`), which made this
    # loop's own eligibility list read as "review is pending for these" when
    # it was not — and made the surge/flood counters count rows that could
    # never dispatch.
    if c.status != "done":
        reasons.append(f"status={c.status!r} (only 'done' work is reviewed)")
    # #555: NEVER auto-dispatch a headless `claude -p` review for an
    # *interactive* (`provider_name="claude-pty"`) work completion. The
    # interactive Work→Review handoff is human-attended; the explicit `coord
    # review <id>` escape hatch (→ dispatch_review) still works.
    if c.provider_name == "claude-pty":
        reasons.append(
            "interactive work (provider claude-pty) — review is human-attended "
            "(#555); request one with coord review"
        )
    from coord.state import is_baseline_red_confirmed_skip  # noqa: PLC0415

    if gate_test and c.test_state not in ("passed", "skipped"):
        reasons.append(
            f"Test precedes Review and test_state={c.test_state or 'none'!r} "
            "is not passed/skipped"
        )
    elif gate_test and is_baseline_red_confirmed_skip(c.test_state, c.test_confirmation):
        # #4532: a baseline-red (#2170) classification is a statement about
        # the TEST MACHINE's own merge-base, not the branch — it must not
        # satisfy "Test precedes Review" any more than it satisfies the
        # merge gate (`coord.merge_queue.evaluate_smoke_verdict`'s identical
        # SMOKE_BASELINE_RED_INCONCLUSIVE refusal). Before this, the two
        # gates disagreed: the merge gate eventually refused a chronic
        # baseline-red streak (#3386), but this bulk pass read the row's
        # bare `test_state="skipped"` and dispatched Review on a branch
        # whose Test stage had learned nothing about it
        # (claude-coordinator#4511/#4523).
        reasons.append(
            f"Test precedes Review and test_state={c.test_state!r} is a "
            "baseline-red (#2170) classification, not genuine evidence "
            "about the branch (#4532) — waiting for a Test re-dispatch on "
            "a healthy-baseline machine"
        )
    # *c* must be the NEWEST done work-like leg on its issue, or dispatching
    # a review for it targets the wrong head entirely. A stale
    # `review_state in (None, "pending")` row (an older round left
    # "awaiting review" by a race, or re-pended by
    # :func:`heal_unreviewed_newest_work_legs` before a newer leg existed)
    # would otherwise stay eligible even after a later leg on the SAME issue
    # completed and superseded it — `has_active_work_followup` above only
    # excludes a leg that is still LIVE, not one that already finished and
    # lost the race. Letting a stale leg stay eligible means it can get a
    # review dispatched for it while the real newest leg is still mid-Test,
    # and once that leg's Test passes the branch ends up with two
    # independent reviews racing on the same head — the per-assignment and
    # per-item dispatch claims only serialize two dispatches for the SAME
    # row, not two dispatches for two DIFFERENT rows on the same issue.
    # Restricting eligibility to the newest leg means there is only ever one
    # row per issue that can be dispatched, which is also what keeps
    # `review_of_assignment_id` naming the newest leg from the moment of
    # dispatch — no later re-parent required.
    if c.type in WORK_LIKE_TYPES and c.assignment_id:
        newest = superseding_work_leg(c, board)
        if newest is not None:
            reasons.append(
                f"superseded by newer work leg {newest.assignment_id} on the "
                "same issue — reviewing this leg's head would target the "
                "wrong round"
            )
    # #1553: effective issue, not raw — the same key has_active_work_followup
    # itself matches on.
    if c.type in WORK_LIKE_TYPES and has_active_work_followup(
        board, repo_name=c.repo_name, issue_number=effective_issue_number(c)
    ):
        live = [
            a.assignment_id or "?"
            for a in board.active
            if a.type in ("work", "conflict-fix")
            and a.status != "failed"
            and a.repo_name == c.repo_name
            and effective_issue_number(a) == effective_issue_number(c)
        ]
        reasons.append(
            "a work/conflict-fix leg is live on the same issue (#459): "
            + ", ".join(live)
        )
    return reasons


def newest_head_review_dispatch_blockers(
    board: Board, config: Config, leg: Assignment
) -> list[str]:
    """Every reason the automatic review pass is not dispatching a review of
    *leg* — the bulk eligibility filter
    (:func:`bulk_review_eligibility_blockers`) plus the pass-wide gates in
    front of it (reviews disabled, the review-iteration cap, the 2026-06-08
    flood guard). Empty means the next pass should dispatch it (#3668).
    """
    import os  # noqa: PLC0415

    reasons: list[str] = []
    reviews = getattr(config, "reviews", None)
    if reviews is not None and (not reviews.enabled or not reviews.auto_dispatch):
        reasons.append(
            f"automatic review dispatch is off (reviews.enabled={reviews.enabled!r}, "
            f"reviews.auto_dispatch={reviews.auto_dispatch!r})"
        )
    gate_test = (
        getattr(config, "pipeline", None) is not None
        and config.pipeline.test_precedes_review()
    )
    reasons.extend(bulk_review_eligibility_blockers(leg, board, gate_test=gate_test))
    pipeline = getattr(config, "pipeline", None)
    if pipeline is not None and (leg.review_iteration or 0) >= pipeline.max_review_iterations:
        reasons.append(
            f"review_iteration={leg.review_iteration or 0} >= "
            f"max_review_iterations={pipeline.max_review_iterations} (#1612 cap)"
        )
    if reviews is not None and not reasons:
        threshold = reviews.flood_threshold
        override = (
            reviews.allow_review_flood
            or os.environ.get("COORD_ALLOW_REVIEW_FLOOD") == "1"
        )
        if threshold and not override:
            eligible = sum(
                1
                for c in board.completed
                if not bulk_review_eligibility_blockers(c, board, gate_test=gate_test)
            )
            if eligible > threshold:
                reasons.append(
                    f"review flood guard: {eligible} rows are pending review "
                    f"(> reviews.flood_threshold={threshold}), so the bulk pass "
                    "dispatches nothing — clear the stale backlog or set "
                    "reviews.allow_review_flood"
                )
    return reasons


def dispatch_pending_reviews(board, config, *, test_gate_active: bool = False, now=None):
    """Bounded bulk review dispatch — the flood guard (incident 2026-06-08).

    Gather every completed-work row eligible for a review, then dispatch
    reviews subject to two limits that prevent the review-flood failure mode —
    a backlog "unmasking" firing hundreds of metered ``claude -p`` reviews in a
    single reconcile/notify pass:

    1. **Surge gate.** If the number of eligible rows exceeds
       ``reviews.flood_threshold`` (and the threshold is > 0), dispatch
       *nothing* and log loudly. A sudden surge is the unmasking signature, so
       we halt and require a human to either clear the stale backlog (mark it
       reviewed/skipped) or opt in via ``reviews.allow_review_flood: true`` /
       ``COORD_ALLOW_REVIEW_FLOOD=1``.
    2. **Per-pass cap.** Otherwise dispatch at most
       ``reviews.max_auto_dispatch_per_pass`` reviews this pass (0 = unbounded);
       the remainder stay ``"pending"`` and are picked up next pass, so even a
       moderate batch bleeds out at a bounded rate instead of all at once.

    A row is eligible when its ``review_state`` is ``None``/``"pending"``, its
    ``type`` is in :data:`coord.models.WORK_LIKE_TYPES` (``"work"`` or
    ``"mock-author"``, #930), the (optional) test gate is satisfied, and #459's
    ``has_active_work_followup`` is False (don't review code a live fix is
    rewriting). Both ``reconcile()`` and ``coord notify`` route bulk dispatch
    through here so the cap, surge gate, and #459 dedupe are enforced on every
    automatic path. Sets ``review_state="dispatched"`` on each row it
    dispatches and returns the dispatched review ``Assignment``s. The caller
    persists the board.

    #1565: before the eligibility filter runs, any row whose ``review_state``
    reads ``pending``/``None`` but that already has a *terminal* verdict on a
    completed ``type="review"`` assignment targeting it is excluded and
    self-healed (``review_state`` set to ``"done"``) rather than trusted at
    face value — see the guard immediately below. This is the backstop for a
    row whose ``review_state`` regressed to ``pending`` after a review already
    rendered a verdict (a stale whole-board ``save_board()`` clobber, or a
    verdict that was never propagated to the parent row).
    """
    import logging
    import os

    logger = logging.getLogger("coord.review")

    # Test-before-Review reorder: when the pipeline orders Test ahead of Review,
    # hold automatic review dispatch until the work carries a passed/skipped
    # test verdict, so the headless auto-loop matches the displayed
    # Work → Test → Review order (and never burns a metered review on code the
    # smoke test hasn't validated yet). Explicit callers can still force the
    # gate on via ``test_gate_active``; the explicit ``coord review``/``coord
    # pr`` paths (→ ``dispatch_review`` directly) stay ungated so a human can
    # always request a review deliberately.
    gate_test = test_gate_active or (
        getattr(config, "pipeline", None) is not None
        and config.pipeline.test_precedes_review()
    )

    # #1076/#1152: a `type="mock-author"` (Gate A contract/fixture diff) or
    # `type="test-author"` (per-issue JIT acceptance-slice authoring, #931)
    # completion is a fixture/test-only diff — it matches no
    # `smoke_tests.capability_rules` rule by construction, so nothing ever
    # produces a Test-gate verdict for it and `test_state` stays NULL forever.
    # Under an active test gate that means the row is silently and
    # permanently excluded from `eligible` below — no error, no stuck
    # indicator, just a row that never gets reviewed (the #1076 repro,
    # assignment 9960b957ff3f; the #1152 repro, assignment 2e93ee72071c).
    # There is nothing to smoke-test for either shape of completion, so
    # "skipped" is always the correct verdict, not a judgment call — backfill
    # it here, the single choke point both reconcile() and `coord notify`
    # (`_dispatch_board_pending_reviews`) route bulk review dispatch through,
    # so this also retroactively unsticks any row that went "done" before
    # this fix shipped. `type="work"` rows are untouched — the test gate
    # still applies to them exactly as before (do NOT widen this to
    # `WORK_LIKE_TYPES`, which also contains `"work"`).
    _AUTO_SKIP_TEST_GATE_TYPES = ("mock-author", "test-author")
    if gate_test:
        from coord.state import record_test_verdict

        for c in board.completed:
            if (
                c.type in _AUTO_SKIP_TEST_GATE_TYPES
                and c.review_state in (None, "pending")
                and c.test_state is None
                and c.assignment_id is not None
            ):
                record_test_verdict(
                    assignment_id=c.assignment_id,
                    test_state="skipped",
                    test_reason=(
                        f"Gate A {c.type}: contract/fixture-only diff, "
                        "nothing to smoke-test (#1076/#1152)"
                    ),
                )
                c.test_state = "skipped"

    # #1565: dispatch-side backstop. review_state is supposed to be the
    # single source of truth for "does this row still need a review", but
    # it has been observed to regress to "pending" out from under a row that
    # already carries a real, terminal verdict on a completed review
    # assignment (a stale whole-board save_board() clobber, or a code path
    # that forgot to propagate the verdict onto the parent — see
    # `_advance_pipeline`'s #1565 fix). Before trusting review_state, check
    # for that shape directly and refuse to burn a second metered review
    # re-deriving a verdict that already exists — log loudly (a guard that
    # trips silently teaches nobody) and self-heal the row instead of
    # leaving it to trip this same guard every pass.
    #
    # #4328: `review_covers_head` (identity OR exact-commit match via
    # `test_head_sha`), not the bare identity-only `review_covers` — a row
    # that reached `review_state="pending"` under a different assignment id
    # than the one a prior review named, but shares its predecessor's exact
    # commit (a Test-failure retry that needed no code change), must heal
    # here too or it stays eligible forever while #4002's own dispatch gate
    # refuses every attempt to actually review it.
    for c in board.completed:
        if (
            c.review_state not in (None, "pending")
            or c.type not in WORK_LIKE_TYPES
            or c.assignment_id is None
        ):
            continue
        prior_verdict = next(
            (
                r.review_verdict
                for r in board.active + board.completed
                if review_covers_head(r, c, board=board)
                and r.review_verdict is not None
            ),
            None,
        )
        if prior_verdict is None:
            continue
        logger.warning(
            "dispatch guard (#1565): %s (%s #%s) already has a terminal "
            "review verdict %r recorded on a prior review assignment, but "
            "its own review_state=%r would make it eligible for another "
            "metered review — refusing to re-dispatch and self-healing "
            "review_state='done' instead.",
            c.assignment_id, c.repo_name, c.issue_number,
            prior_verdict, c.review_state,
        )
        from coord.state import record_work_review_verdict

        c.review_state = "done"
        c.review_verdict = prior_verdict
        record_work_review_verdict(c.assignment_id, prior_verdict)

    # #3668: newest-head backstop — a newest done work leg whose
    # `review_state` claims a review is in flight, while no review of THAT
    # leg exists anywhere, is invisible to the eligibility filter below
    # forever. Hand it back to "pending" so this pass can dispatch it.
    heal_unreviewed_newest_work_legs(board, logger=logger, now=now)

    # #1612 step 2: enforce max_review_iterations here too, not just in
    # run_for_fix_transition. A fix row whose test verdict isn't in yet gets
    # deferred to this function (its review_state is set back to "pending"
    # rather than dispatching directly — see run_for_fix_transition's #1612
    # fix), so by the time it reaches the eligibility filter below its
    # review_iteration has normally already been checked once, upstream. This
    # is the defense-in-depth duplicate of that guard: without it, a row that
    # reaches review_state="pending" through any other path (a future code
    # path, a manual edit) would silently bypass the fix-loop cap instead of
    # stopping it here the same way the other bulk-path guards are duplicated
    # (claude-pty, terminal-work).
    # #4190 review follow-up: assignment ids whose eligibility below rests on
    # a continue override that is still outstanding (granted either in this
    # loop or by one of the two sibling call sites in `coord.auto_loop`) —
    # the dispatch loop further down consumes the grant only once it has
    # actually dispatched a review for one of these, never here at decision
    # time (see `coord.review.record_ceiling_continue_override_consumed`'s
    # docstring for why counting any earlier discards the grant for free).
    _ceiling_override_pending_ids: set[str] = set()
    _max_review_iter = config.pipeline.max_review_iterations
    for c in board.completed:
        if (
            c.review_state in (None, "pending")
            and c.type in WORK_LIKE_TYPES
            and c.status == "done"
            and (c.review_iteration or 0) >= _max_review_iter
        ):
            if not ceiling_model_decision_enabled():
                from coord.auto_loop import _post_max_iterations_notice  # noqa: PLC0415

                logger.warning(
                    "dispatch_pending_reviews cap guard (#1612): %s (%s #%s) "
                    "has review_iteration=%d >= max_review_iterations=%d — "
                    "not dispatching another review.",
                    c.assignment_id, c.repo_name, c.issue_number,
                    c.review_iteration or 0, _max_review_iter,
                )
                _post_max_iterations_notice(c, config)
                c.review_state = "cap_hit"
                continue

            from coord.auto_loop import (  # noqa: PLC0415
                _latest_blocking_findings_body,
                _post_ceiling_decision_notice,
            )

            # A "continue" grant for this issue may already be outstanding
            # from an earlier call to one of #4190's three ceiling-hit call
            # sites but not yet used to dispatch anything — reuse it rather
            # than re-consulting the model, which would either answer
            # differently or have the cap gate inside `decide_ceiling_action`
            # deny a second "continue" outright, discarding the still-unused
            # first grant for nothing. See `ceiling_continue_override_pending`.
            if ceiling_continue_override_pending(c.repo_name, c.issue_number):
                logger.info(
                    "dispatch_pending_reviews cap guard (#1612): %s (%s #%s) "
                    "has review_iteration=%d >= max_review_iterations=%d, but "
                    "issue #%s already has an outstanding #4190 continue "
                    "grant — reusing it rather than consulting the model "
                    "again",
                    c.assignment_id, c.repo_name, c.issue_number,
                    c.review_iteration or 0, _max_review_iter, c.issue_number,
                )
                _ceiling_override_pending_ids.add(c.assignment_id)
                continue

            decision = decide_ceiling_action(
                repo_name=c.repo_name, issue_number=c.issue_number,
                assignment_id=c.assignment_id, branch=c.branch,
                completed_rounds=c.review_iteration or 0, max_iter=_max_review_iter,
                findings_body=_latest_blocking_findings_body(
                    c.review_of_assignment_id or c.assignment_id, board, config,
                    repo_name=c.repo_name,
                ),
                config=config,
            )
            logger.warning(
                "dispatch_pending_reviews cap guard (#1612): %s (%s #%s) has "
                "review_iteration=%d >= max_review_iterations=%d — #4190 "
                "bounded model decided action=%s (confidence=%.2f, "
                "model=%s, fell_back=%s): %s",
                c.assignment_id, c.repo_name, c.issue_number,
                c.review_iteration or 0, _max_review_iter, decision.action,
                decision.confidence, decision.model_used, decision.fell_back,
                decision.reasoning,
            )
            if decision.action == "continue":
                # The model granted a one-time override (capped per issue) —
                # leave `review_state` as-is so this row stays eligible below.
                # Spending it is deferred to the dispatch loop, in case this
                # row still fails to dispatch this pass too.
                _ceiling_override_pending_ids.add(c.assignment_id)
                continue
            _post_ceiling_decision_notice(
                c, config, decision, completed_rounds=c.review_iteration or 0,
            )
            c.review_state = "cap_hit"

    # #3668: the predicate lives in `bulk_review_eligibility_blockers` so
    # `coord diagnose --stage review` can name WHICH condition is holding a
    # pending, test-passed newest head back instead of guessing.
    eligible = [
        c
        for c in board.completed
        if not bulk_review_eligibility_blockers(c, board, gate_test=gate_test)
    ]
    if not eligible:
        return []

    threshold = config.reviews.flood_threshold
    override = (
        config.reviews.allow_review_flood
        or os.environ.get("COORD_ALLOW_REVIEW_FLOOD") == "1"
    )
    if threshold and len(eligible) > threshold and not override:
        logger.warning(
            "review flood guard: %d work rows are pending review (> "
            "reviews.flood_threshold=%d). Refusing bulk dispatch to avoid a "
            "metered review flood. Clear the stale backlog (mark reviewed/"
            "skipped), or set reviews.allow_review_flood: true (or "
            "COORD_ALLOW_REVIEW_FLOOD=1) to override.",
            len(eligible),
            threshold,
        )
        return []

    cap = config.reviews.max_auto_dispatch_per_pass
    # #522: one terminal-state cache for this whole pass, so a backlog full of
    # already-merged rows (the #349 ×4 case) costs one gh lookup per issue, not
    # one per row revisited.
    terminal_cache: dict = {}
    dispatched: list = []
    for completed in eligible:
        if cap and len(dispatched) >= cap:
            break
        # #3161: `completed` may itself be a just-finished ci-fix/fix-round
        # leg (`review_of_assignment_id` set — a fresh first-time work
        # completion never has one) — try the SCOPED path first so this
        # bulk loop doesn't win the race against `dispatch_scoped_reviews_
        # for_queue` with an unconditional full review every time. See
        # `maybe_scoped_review_for_completed_fix`'s docstring for why the
        # race exists at all.
        review = None
        # #3668: one row's dispatch raising (a gh/PR lookup failure, a
        # transport error, a bad repo config — `dispatch_review` re-raises
        # after releasing its claim, by design) used to abort this whole
        # pass. Every caller swallows the exception, so the pass simply
        # ended there — and because `eligible` is rebuilt in the same board
        # order every tick, the same poisoned row aborted every later pass
        # too, starving every eligible row behind it forever. That is a
        # pending, test-passed fix leg sitting at "[awaiting review]"
        # indefinitely with no review row and no held claim (vimcode#1877).
        # Isolate each row: log it loudly, leave it "pending" for the next
        # pass, and carry on with the rest.
        try:
            if completed.review_of_assignment_id is not None:
                review = maybe_scoped_review_for_completed_fix(
                    completed, board, config, now=now,
                    terminal_cache=terminal_cache,
                )
            if review is None:
                review = dispatch_review(
                    completed, board, config, now=now,
                    terminal_cache=terminal_cache,
                )
        except Exception:  # noqa: BLE001 — isolate; see comment above
            logger.exception(
                "bulk review dispatch (#3668): dispatching a review for %s "
                "(%s #%s) raised — leaving it pending for the next pass and "
                "continuing with the remaining eligible rows",
                completed.assignment_id, completed.repo_name,
                completed.issue_number,
            )
            continue
        if review is not None:
            # #3180: a mechanical short-circuit (coordinator-doc/sealed-path
            # violation) already finalized `review` AND propagated the
            # verdict onto `completed.review_state="done"` before returning
            # — stomping "dispatched" over that here would both misreport a
            # resolved verdict as still in flight and, worse, get written
            # back over the correct DB row the next time this whole board is
            # saved (the #1565 self-heal guard only restores FROM 'pending'/
            # None, never from 'dispatched'). Only the ordinary "a review is
            # now running" case reaches "dispatched".
            if review.status != "done":
                completed.review_state = "dispatched"
            if completed.assignment_id in _ceiling_override_pending_ids:
                # The review the grant was for just dispatched successfully
                # — spend the override now, not back when it was granted.
                record_ceiling_continue_override_consumed(
                    completed.repo_name, completed.issue_number,
                    assignment_id=completed.assignment_id,
                )
            dispatched.append(review)
        # On failure leave review_state as "pending" so the next pass retries.
        # Terminal rows are marked review_state="done" inside dispatch_review
        # (#522), dropping them from `eligible` on the next pass.

    held = sum(1 for c in eligible if c.review_state in (None, "pending"))
    if held:
        logger.info(
            "review dispatch cap: dispatched %d this pass, %d held for next "
            "pass (reviews.max_auto_dispatch_per_pass=%d).",
            len(dispatched),
            held,
            cap,
        )
    return dispatched


# ── Scoped re-review (#1476, widened by #3161) ────────────────────────────────
#
# When a conflict-fix rebase, a CI-triggered fix (#2510), or an ordinary
# review-bounce fix round changes content under an already-`approve`d review
# (the branch's patch-id no longer matches the one the review covered — see
# #1475), `has_approved_review` correctly voids the stale approval, but the
# only way to get an approval back used to be a FULL re-review of the whole
# PR — even when the resolution touched a handful of lines. #3161 measured
# this: re-reviews after a ci-fix or fix-round leg (not just a conflict-fix)
# dominate re-review volume, and `dispatch_scoped_review` already had
# everything needed except a trigger that fired for them. The functions below
# dispatch a review scoped to just that delta instead: the reviewer is told
# the PR was already approved, handed a diff *of diffs* showing exactly what
# changed since, and asked to rule on that alone.
# `coord.merge_queue.find_scoped_review_candidate` /
# `only_bounded_fix_since_review` gate when this path is eligible (see the
# latter for how it widens #1476's original conflict-fix-only scope — and why
# `only_conflict_fix_since_review` stays unwidened for `coord
# review-reaffirm`'s stricter human gate); a request-changes verdict here is a
# completely ordinary `type="review"` assignment (same
# `review_of_assignment_id` chain, same REVIEW_VERDICT parsing), so the
# existing fix/re-review auto-loop drives it identically to a full review —
# nothing downstream needs to know the review was scoped.


def _live_review_stale(
    board: Board, config: Config, repo_name: str, issue_number: int,
    *, gh_ops=None,
) -> tuple[bool, str | None]:
    """Whether a live :func:`coord.entry_truth.reconcile_entry` (#3922/#3948)
    finds the approval already recorded for ``(repo_name, issue_number)``
    #3948-stale — the branch head SHA hasn't moved, but the patch-id it
    covers no longer matches the live one because the BASE moved under it.

    ``mq.scan_approved_reviews``'s own #1475 SHA-match fast path (what both
    ``has_approved_review`` and ``find_scoped_review_candidate`` rely on —
    see their own docstrings) accepts that approval outright without ever
    comparing patch-ids, so neither can see this on its own. A caller that
    needs this answer asks :class:`~coord.entry_truth.EntryTruth` instead of
    re-deriving the same freshness math a second time (#2096: one question,
    one answer — the incident this closes, #3917, is exactly a second,
    disagreeing implementation of "is this approval still fresh").

    *gh_ops* (defaults to :mod:`coord.github_ops`) is the live backend
    ``reconcile_entry`` reads through; inject a stub in tests.

    ``(False, None)`` on anything that prevents a confirmed live answer (a
    ``reconcile_entry`` exception — malformed config, an unreadable board or
    `gh` probe) rather than guessing stale — this only ever NARROWS the
    #1475 fast path's own "still covers it" when it's wrong, never widens
    which rows this module dispatches a review for.
    """
    from coord.entry_truth import reconcile_entry  # noqa: PLC0415

    try:
        truth = reconcile_entry(
            board, config, repo_name, issue_number,
            gh_ops=gh_ops if gh_ops is not None else github_ops,
        )
    except Exception:  # noqa: BLE001 — fail closed: no confirmed staleness
        return False, None
    return truth.review_stale, truth.review_stale_reason


# ── #4153: auto-reaffirm on a surface-only ratchet-lowering delta ──────────
#
# #4151 lets a repo declare `integration_surfaces`: paths a `regen` command
# rewrites mechanically (a ratchet-test fixture, a generated baseline JSON).
# #4152 uses that to resolve a merge CONFLICT confined to those paths without
# a `claude -p` leg — but its own push still voids any approval already on
# the branch, exactly like a conflict-fix worker's rebase would. This block
# is the other half (#4123's slice 3): when the delta since that approval is
# confined to declared surface paths AND every changed line only lowers a
# numeric literal (never raises one, never touches non-numeric content), the
# delta is provably just a ratchet value tracking a sibling's regen — so
# `coord.state.record_review_reaffirm` re-points the approval's staleness
# anchors directly, instead of dispatching a scoped re-review for something
# a human reviewer would only ever rubber-stamp.
#
# This is strictly narrower than #3707's `ancillary_files` allow-list: an
# ancillary path may change in ANY way and still be skipped, because it's
# config-trusted to never carry reviewable logic (CHANGELOG.md, README.md).
# A surface path is NOT trusted that broadly — only a value *lowering* is
# safe, so this reads the actual diff content, not just the touched paths.

_NUMERIC_LITERAL_RE = re.compile(r"(?<![\w.-])-?\d+(?:\.\d+)?(?![\w.])")


def _line_is_numeric_lowering_only(old_line: str, new_line: str) -> bool:
    """True when *new_line* differs from *old_line* only in its numeric
    literal tokens, and every token that changed is strictly lower in
    *new_line* than the corresponding one in *old_line*.

    Splits both lines on the same numeric-token regex and requires the
    non-numeric remainder to match exactly — a line whose surrounding text
    also changed (a renamed constant, a reordered field, a comment edit)
    fails this, even if every number present happens to be lower. A token
    that isn't a valid number after the split (shouldn't happen, since both
    sides are matched by the same regex) also fails closed.

    The token itself requires a non-word, non-dot, non-``-`` delimiter on
    either side (and tolerates a leading ``-`` as part of the token, so sign
    flips are compared correctly): a bare ``\\d+`` would also match a digit
    run embedded in an identifier (``"table_row_2"`` renamed to
    ``"table_row_1"``) or a multi-dot version string (``"1.2.3"`` lowered to
    ``"1.2.2"``), both of which are a reviewable content change, not a
    ratchet value tracking a regen. When a changed line has no delimited
    numeric token at all, ``_NUMERIC_LITERAL_RE.split`` returns the line
    unsplit, so the equality check below already fails closed on it.
    """
    if old_line == new_line:
        return True
    if _NUMERIC_LITERAL_RE.split(old_line) != _NUMERIC_LITERAL_RE.split(new_line):
        return False  # non-numeric content differs too
    old_nums = _NUMERIC_LITERAL_RE.findall(old_line)
    new_nums = _NUMERIC_LITERAL_RE.findall(new_line)
    if len(old_nums) != len(new_nums) or not old_nums:
        return False
    lowered_any = False
    for old_n, new_n in zip(old_nums, new_nums):
        if old_n == new_n:
            continue
        try:
            if float(new_n) >= float(old_n):
                return False  # raised, not lowered
        except ValueError:
            return False
        lowered_any = True
    return lowered_any


def _file_is_surface_numeric_lowering_only(old_text: str | None, new_text: str | None) -> bool:
    """True when every line that differs between *old_text* and *new_text*
    is a :func:`_line_is_numeric_lowering_only` change — i.e. the whole file
    delta is accounted for by in-place numeric-literal lowering, never a
    line inserted, removed, reordered, or changed in any other way.

    Walks :func:`difflib.SequenceMatcher`'s opcodes rather than a raw
    unified diff: an ``"equal"`` block is skipped outright, any
    ``"insert"``/``"delete"`` fails closed immediately (a numeric-only edit
    never adds or removes a whole line), and a ``"replace"`` block must pair
    1:1 (equal line counts on both sides) for
    :func:`_line_is_numeric_lowering_only` to even have a counterpart to
    compare each old line against.

    ``None`` on either side (an unreadable fetch) fails closed to ``False``.
    """
    if old_text is None or new_text is None:
        return False
    if old_text == new_text:
        return True
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag != "replace":
            return False  # a pure insert/delete can't be a numeric-literal edit
        if (i2 - i1) != (j2 - j1):
            return False  # unequal line counts — not a 1:1 value swap
        for old_line, new_line in zip(old_lines[i1:i2], new_lines[j1:j2]):
            if not _line_is_numeric_lowering_only(old_line, new_line):
                return False
    return True


def _review_delta_is_surface_only_ratchet_lowering(
    gh_ops,
    repo_github: str | None,
    surfaces: "list[object]",
    base_branch: str | None,
    review_sha: str | None,
    current_sha: str | None,
    diff_cache: dict[tuple[str, str, str], str | None] | None = None,
    file_fetcher=None,
) -> bool:
    """True when every path that changed between *review_sha* (what an
    existing ``approve``d review covered) and *current_sha* (the branch's
    current head) is one of *surfaces*' declared paths (#4151), AND the
    whole-file delta on each of those paths is confined to
    :func:`_file_is_surface_numeric_lowering_only` edits.

    Reuses :func:`coord.merge_queue._fetch_compare_diff` /
    :func:`coord.merge_queue._diff_blocks_by_path`'s base-branch-relative
    double-diff to isolate the changed-path set — the exact same technique
    :func:`coord.merge_queue._review_delta_is_ancillary_only` uses and for
    the same reason (#3707's docstring): after a conflict-fix rebase
    *review_sha* is not necessarily an ancestor of *current_sha*, so a
    direct ``review_sha...current_sha`` compare can't be trusted to mean
    "what the rebase changed". One path-isolation implementation, not two
    (#2096).

    Once the changed-path set is confirmed surface-only, the actual CONTENT
    comparison fetches each path's full text at *review_sha* and
    *current_sha* directly (*file_fetcher*, defaulting to *gh_ops*'s own
    ``get_repo_file`` when it has one, else :func:`coord.github_ops
    .get_repo_file`, called as ``file_fetcher(repo_github, path, sha)``)
    rather than reusing either base-relative diff — #4152's own mechanical
    resolution pushes a merge commit (keeping *review_sha* an ancestor), but
    a hand or worker rebase might not, and fetching each side's content
    directly by its own SHA
    sidesteps that ambiguity entirely rather than trying to reconstruct it
    from two base-relative diffs.

    Fails closed to ``False`` whenever *surfaces*/*base_branch*/
    *repo_github*/either SHA is missing, either base-relative compare call
    raises or returns ``None``, the changed-path set is empty (nothing to
    attribute — #1475's patch-id check upstream should already have caught
    a genuine no-op), any changed path isn't declared, or any declared
    path's content fetch raises or isn't numeric-lowering-only.
    """
    if not surfaces or not base_branch or not repo_github or not review_sha or not current_sha:
        return False
    declared_paths: set[str] = set()
    for surface in surfaces:
        declared_paths.update(getattr(surface, "paths", None) or [])
    if not declared_paths:
        return False

    from coord import merge_queue as mq  # noqa: PLC0415

    review_diff = mq._fetch_compare_diff(gh_ops, repo_github, base_branch, review_sha, diff_cache)
    current_diff = mq._fetch_compare_diff(gh_ops, repo_github, base_branch, current_sha, diff_cache)
    if review_diff is None or current_diff is None:
        return False
    review_blocks = mq._diff_blocks_by_path(review_diff)
    current_blocks = mq._diff_blocks_by_path(current_diff)
    changed_paths = {
        path
        for path in set(review_blocks) | set(current_blocks)
        if review_blocks.get(path) != current_blocks.get(path)
    }
    if not changed_paths:
        return False  # nothing actually changed — not this check's call to make
    if not all(path in declared_paths for path in changed_paths):
        return False  # touches a non-surface path — needs a real review

    _fetch = file_fetcher or getattr(gh_ops, "get_repo_file", None) or github_ops.get_repo_file
    for path in sorted(changed_paths):
        try:
            old_text = _fetch(repo_github, path, review_sha)
        except Exception:  # noqa: BLE001 — unreadable fetch: fail closed
            return False
        try:
            new_text = _fetch(repo_github, path, current_sha)
        except Exception:  # noqa: BLE001
            return False
        if not _file_is_surface_numeric_lowering_only(old_text, new_text):
            return False
    return True


def maybe_auto_reaffirm_surface_only_lowering(
    entry,
    prior_review: Assignment,
    config: Config,
    *,
    gh_ops=None,
    file_fetcher=None,
) -> bool:
    """Try #4153's auto-reaffirm for *entry*'s voided approval *prior_review*
    before a caller falls back to dispatching a scoped (or full) re-review.

    True — and *prior_review* re-pointed both durably
    (:func:`coord.state.record_review_reaffirm`) and in-memory
    (``prior_review.review_head_sha``/``review_patch_id`` set to *entry*'s
    current branch head, exactly like :func:`coord.board_doctor_permissions
    .finisher_self_bless` does for its own re-point, so a caller that keeps
    using *prior_review* afterward sees the reaffirmed anchors too) — only
    when *prior_review*'s recorded verdict is ``"approve"``, the repo
    declares ``integration_surfaces`` (#4151), and
    :func:`_review_delta_is_surface_only_ratchet_lowering` confirms the delta
    since *prior_review* is confined to those paths and every changed line
    only lowers a numeric literal. ``False`` otherwise — the repo declares no
    surfaces, the prior verdict wasn't an approval, or the delta doesn't
    qualify — leaving *entry*/*prior_review* completely untouched for the
    caller's existing scoped/full-review path.

    The verdict gate matters because both call sites pass
    ``verdicts=("approve", "request-changes")`` to
    :func:`coord.merge_queue.find_scoped_review_candidate` (so a
    ``request-changes`` row can still be routed into an ordinary scoped
    re-review). ``record_review_reaffirm`` only ever re-points an
    **approved** review's staleness anchors (its own docstring); reaffirming
    a ``request-changes`` row would stamp it as covering the current head
    while the merge gate still refuses it for lacking an approval — a
    permanent stall this function must never cause.

    *gh_ops* (defaults to :mod:`coord.github_ops`) is the backend
    :func:`_review_delta_is_surface_only_ratchet_lowering`'s base-relative
    diff compare reads through; *file_fetcher* is the per-path content
    fetch — both injectable so tests never hit the network.
    """
    if getattr(prior_review, "review_verdict", None) != "approve":
        return False
    repo_cfg = config.repo(entry.repo_name)
    surfaces = list(getattr(repo_cfg, "integration_surfaces", None) or [])
    if not surfaces:
        return False
    review_sha = getattr(prior_review, "review_head_sha", None)
    current_sha = getattr(entry, "branch_head_sha", None)
    if not _review_delta_is_surface_only_ratchet_lowering(
        gh_ops if gh_ops is not None else github_ops,
        entry.repo_github,
        surfaces,
        entry.target_branch,
        review_sha,
        current_sha,
        file_fetcher=file_fetcher,
    ):
        return False

    new_patch_id = getattr(entry, "branch_patch_id", None)
    from coord.state import record_review_reaffirm  # noqa: PLC0415

    try:
        record_review_reaffirm(
            review_assignment_id=prior_review.assignment_id,
            new_head_sha=current_sha,
            new_patch_id=new_patch_id,
            reason=(
                "#4153: delta since approval is confined to declared "
                "integration_surfaces paths and only lowers numeric literals "
                "— auto-reaffirmed without a re-review"
            ),
            actor="daemon",
            conflict_fix_only=None,
        )
    except Exception:  # noqa: BLE001 — fail-safe: fall through to a real review
        log.warning(
            "[review] auto-reaffirm write failed for %s (%s #%s) — "
            "falling back to the ordinary scoped/full-review path",
            prior_review.assignment_id, entry.repo_name, entry.issue_number,
            exc_info=True,
        )
        return False
    prior_review.review_head_sha = current_sha
    prior_review.review_patch_id = new_patch_id
    log.info(
        "[review] auto-reaffirmed %s (%s #%s): surface-only ratchet-"
        "lowering delta since %s -> %s",
        prior_review.assignment_id, entry.repo_name, entry.issue_number,
        review_sha, current_sha,
    )
    return True


def compute_resolution_delta(old_diff_text: str | None, new_diff_text: str | None) -> str | None:
    """Return a unified diff *between* two full unified diffs (#1476).

    A diff of diffs: treats each of *old_diff_text* (the diff a prior review
    approved) and *new_diff_text* (the branch's current diff) as a plain text
    blob and runs :mod:`difflib` over them. The result shows exactly the
    lines a conflict-fix resolution touched — typically a couple of hunks —
    instead of forcing a reviewer to re-read the whole PR to find them.

    Returns ``None`` when either input is missing/blank (nothing to scope a
    review around — the caller must fall back to a full review) or when the
    two diffs are textually identical (no delta to show — shouldn't happen
    once the caller has already confirmed the patch-ids differ, but this
    fails safe rather than dispatching a review with an empty "what changed"
    section).
    """
    if not old_diff_text or not old_diff_text.strip():
        return None
    if not new_diff_text or not new_diff_text.strip():
        return None
    old_lines = old_diff_text.splitlines(keepends=True)
    new_lines = new_diff_text.splitlines(keepends=True)
    delta = list(difflib.unified_diff(
        old_lines, new_lines,
        fromfile="previously-reviewed diff",
        tofile="current diff (post conflict-fix)",
    ))
    if not delta:
        return None
    return "".join(delta)


def build_scoped_review_briefing(
    *,
    pr_number: int | None,
    pr_url: str | None,
    repo_github: str,
    repo_name: str,
    issue_number: int,
    issue_title: str,
    branch: str | None,
    resolution_delta: str,
    default_branch: str = "main",
    prior_verdict: str = "approve",
    prior_findings_body: str | None = None,
    is_base_move: bool = False,
    prior_issue_resolution: "IssueResolution | None" = None,
) -> str:
    """Assemble a SCOPED re-review briefing (#1476, widened by #3161).
    Pure function — testable.

    Dispatched when a conflict-fix rebase, ci-fix, or fix-round leg changed
    content since a prior review with nothing else intervening
    (``coord.merge_queue.only_bounded_fix_since_review``). The premise
    handed to the reviewer depends on *prior_verdict*:

    * ``"approve"`` — the PR was already approved; the reviewer must not
      re-derive a verdict already reached, and is handed ONLY the
      resolution delta (:func:`compute_resolution_delta`) to rule on. This
      is the whole point: a ~1300-line PR whose conflict-fix resolution was
      two hunks costs a ~15-line read, not a full re-review (the #1453
      motivating case).
    * ``"request-changes"`` — the prior review was NOT an approval; this is
      a fix round responding to blocking findings, not a content-preserving
      rebase over settled-good code. The reviewer is told that plainly, is
      handed the prior review's findings (*prior_findings_body*) alongside
      the delta, and is asked to confirm each blocking finding was actually
      addressed rather than told to avoid re-litigating anything.

    *prior_issue_resolution* (#3966): the prior review's own separate
    `ISSUE_RESOLUTION:` judgment (:func:`coord.models.parse_issue_resolution`
    applied to *prior_findings_body* — not a `## Blocking findings` entry,
    so a reviewer told only to "check each blocking finding"/"this PR was
    already approved" never re-checks it on its own). When it is
    `partial`/`investigation`, this briefing echoes it verbatim — after
    whichever of the three premises above applies (fix round, base move,
    or conflict-fix rebase; a prior APPROVING review can carry a `partial`
    judgment too, see #3502) — and instructs the reviewer to re-check it
    explicitly, and to state their own `ISSUE_RESOLUTION:` line either way
    — never just drop it. A `None` or `resolved` prior resolution adds
    nothing here; this function always asks for the reviewer's own
    `ISSUE_RESOLUTION:` line regardless, since
    :func:`coord.merge_queue._issue_resolution_for_entry` carries the prior
    round's value forward when a re-review's own line is missing, and a
    missing line must never silently read as "resolved".
    """
    is_fix_round = prior_verdict != "approve"
    # #4187: each prior blocking finding gets a stable, content-derived id
    # (`finding_id`) so this briefing can say "finding #id: text" instead of
    # handing the whole section over as one opaque blob, and the
    # re-reviewer's response (parsed by `parse_scoped_rereview_classification`)
    # can classify each one by id rather than free prose.
    prior_findings = (
        parse_blocking_findings(prior_findings_body) if is_fix_round and prior_findings_body else []
    )
    lines: list[str] = []
    lines.append(f"# Scoped re-review: {repo_github} PR #{pr_number}")
    lines.append("")
    if is_fix_round:
        lines.append(
            f"You are re-reviewing issue #{issue_number}: {issue_title}. The "
            f"PREVIOUS review of this branch returned verdict "
            f"`{prior_verdict}` — it was **not** an approval. A fix round "
            "then addressed that review's findings, and nothing else has "
            "changed since. You are reviewing whether the fix round actually "
            "resolved what the prior review raised."
        )
        lines.append("")
        lines.append(
            "**You do NOT need to re-review the whole PR.** Code the prior "
            "review already covers and that the resolution delta below "
            "doesn't touch is unchanged since that review; focus on the "
            "delta. Your job is to check EACH blocking finding from the "
            "prior review (below) against the delta: was it actually "
            "addressed? A finding left unaddressed, or addressed with a new "
            "bug, means `request-changes` again."
        )
        lines.append("")
        lines.append("## Prior review findings (verdict: " + prior_verdict + ")")
        lines.append("")
        lines.append(
            (prior_findings_body or "(prior findings text unavailable)").strip()
        )
        lines.append("")
        if prior_findings:
            lines.append(
                "### Prior blocking findings, with stable ids (classify EVERY "
                "one of these by id below)"
            )
            lines.append("")
            lines.append(format_findings_with_ids(prior_findings))
            lines.append("")
    elif is_base_move:
        # #3917/#3935/#3948: the branch itself never moved — only the base
        # it merges against did — so there is no delta *of diffs* to show
        # (the diff-of-diffs mechanism the other two branches use needs a
        # new commit on the branch to diff against; this case has none).
        # The reviewer gets the branch's FULL current diff against the new
        # base instead, with the premise stated plainly.
        lines.append(
            f"You are re-reviewing issue #{issue_number}: {issue_title}. This PR "
            "was **already approved** by a previous review, and the branch "
            "itself has not changed since — but its TARGET BRANCH has moved "
            "forward, so the approval's own recorded content-fingerprint "
            "(`review_patch_id`, computed against the base at review time) "
            "no longer matches the diff against the CURRENT base, and the "
            "approval was voided (#3948)."
        )
        lines.append("")
        lines.append(
            "**This is the full current diff against the new base** (below), "
            "not a delta — there is no new commit to scope a smaller delta "
            "around. Confirm the diff still reads the same way it did when "
            "it was approved; `request-changes` only if the base's own "
            "movement changed what this diff now does (e.g. a conflicting "
            "change the base introduced that this PR silently overrides)."
        )
        lines.append("")
    else:
        lines.append(
            f"You are re-reviewing issue #{issue_number}: {issue_title}. This PR "
            "was **already approved** by a previous review. Since then, an "
            "automated conflict-fix worker rebased the branch onto its target "
            "branch to resolve a merge conflict, and that rebase changed "
            "content — so the branch's content-fingerprint no longer matches "
            "what the prior review covered, and the approval was voided."
        )
        lines.append("")
        lines.append(
            "**You do NOT need to re-review the whole PR.** Everything the "
            "prior review already approved stands — do not re-litigate it and "
            "do not raise new findings about code the resolution delta below "
            "doesn't touch. Your ONLY job is to judge whether the conflict-fix "
            "resolution itself introduced a real bug or silently dropped "
            "something either side of the conflict needed."
        )
        lines.append("")
    if prior_issue_resolution is not None and prior_issue_resolution.value != "resolved":
        # #3966: the prior review's `ISSUE_RESOLUTION:` judgment is a
        # SEPARATE line from `## Blocking findings`/the approval itself, so
        # neither "check each blocking finding" (fix-round path) nor "this
        # PR was already approved" (base-move/conflict-rebase paths) ever
        # re-checks it on its own — call it out explicitly as its own
        # outstanding finding, regardless of which of the three premises
        # above applies.
        lines.append("## Prior ISSUE_RESOLUTION judgment (still outstanding)")
        lines.append("")
        reason_suffix = (
            f" — {prior_issue_resolution.reason}"
            if prior_issue_resolution.reason
            else ""
        )
        lines.append(
            f"`ISSUE_RESOLUTION: {prior_issue_resolution.value}{reason_suffix}`"
        )
        lines.append("")
        recheck_subject = "the delta" if is_fix_round else "the current branch"
        resolved_clause = (
            "If the fix round actually completed what was missing, say so"
            if is_fix_round
            else "If the issue is in fact now fully resolved, say so"
        )
        lines.append(
            "The prior review also recorded this SEPARATE judgment: "
            "merging the PR as it stood did NOT fully resolve the "
            "issue (code quality and 'does this actually fix the "
            "reported bug' are different questions — see the "
            "`ISSUE_RESOLUTION:` instructions below). Treat this "
            f"exactly like a blocking finding: re-check it against {recheck_subject}. "
            f"{resolved_clause} and record your own `ISSUE_RESOLUTION: "
            "resolved`. If it is still not fully resolved — including "
            "when this repo's own CLAUDE.md only allows specific "
            "narrow partials (e.g. a declared tranche, a one-backend "
            "leftover, an upstream blocker) and this one doesn't "
            "qualify — restate it explicitly with your own "
            "`ISSUE_RESOLUTION: partial` or `investigation` line and "
            "`request-changes`, naming what's still missing. Do NOT "
            "just omit the line: a missing line is read as carrying "
            "this judgment forward UNCHANGED, not as 'resolved'."
        )
        lines.append("")
    lines.append("## Context")
    lines.append(f"- Repo: {repo_github} (local name: {repo_name})")
    lines.append(f"- Branch: {branch or '(unknown)'}")
    if pr_url:
        lines.append(f"- PR URL: {pr_url}")
    lines.append("")
    lines.append(
        "## Full current diff against the new base (review THIS)"
        if is_base_move
        else "## Resolution delta (review THIS)"
    )
    lines.append("")
    if is_fix_round:
        lines.append(
            "This is a diff *of diffs* — the difference between the diff "
            "the prior review covered and the branch's current diff, "
            "computed with `git patch-id`-fingerprinted content that "
            "changed under the fix round. A line starting with `-` was in "
            "the previously-reviewed diff and is gone now; a line starting "
            "with `+` is new since that review. This is exactly what the "
            "fix round changed — nothing else in the PR did."
        )
    elif is_base_move:
        lines.append(
            "This is NOT a diff of diffs — it's the branch's full current "
            "diff against its (moved) base, since there is no new commit on "
            "the branch to scope a smaller delta around."
        )
    else:
        lines.append(
            "This is a diff *of diffs* — the difference between the diff the "
            "prior review approved and the branch's current diff, computed "
            "with `git patch-id`-fingerprinted content that changed under the "
            "conflict-fix rebase. A line starting with `-` was in the "
            "previously-approved diff and is gone now; a line starting with "
            "`+` is new since the approval. This is exactly what the "
            "conflict-fix resolution changed — nothing else in the PR did."
        )
    lines.append("")
    lines.append("```diff")
    lines.append(resolution_delta.strip())
    lines.append("```")
    lines.append("")
    lines.append("## What to do")
    lines.append("")
    lines.append(
        "1. Read the resolution delta above. If a hunk doesn't make sense "
        "standalone, `git fetch origin && git diff origin/"
        f"{default_branch}...origin/{branch or 'HEAD'}` gets you the full "
        "current diff for extra context — but you should rarely need it."
    )
    if is_fix_round:
        lines.append(
            "2. Check the delta against EACH blocking finding listed above. "
            "`approve` only if every blocking finding was actually addressed "
            "and the fix itself didn't introduce a new bug. `request-changes` "
            "if a blocking finding was left unaddressed, only partially "
            "addressed, or the fix introduced a new genuine bug. Do NOT "
            "re-raise non-blocking concerns or nits from the prior review as "
            "new blocking findings — they were already non-blocking."
        )
        if prior_findings:
            lines.append("")
            lines.append(
                "2a. Classify EVERY one of the id-tagged findings above, by "
                "id, in a new `## Finding resolution` section inside "
                "`REVIEW_BODY:` (in addition to the three required headings "
                "below) — two lines, each listing the relevant ids "
                "comma-separated:"
            )
            lines.append("")
            lines.append("```")
            lines.append("## Finding resolution")
            # #4187 review: a PLACEHOLDER id, never one of the real ids
            # above — a reviewer who copies this block verbatim without
            # actually checking must not end up marking a real finding
            # resolved by accident (the fail-closed design's entire point
            # is that an unchecked finding reads as unresolved, not the
            # reverse).
            lines.append("resolved: finding#abc123 (replace with real ids, or `(none)`)")
            lines.append("unresolved: finding#def456 (likewise, or `(none)`)")
            lines.append("```")
            lines.append("")
            lines.append(
                "An id you omit from BOTH lines is read as `unresolved` "
                "(fail-closed) — never as resolved by default; list every id "
                "exactly once."
            )
            lines.append("")
            lines.append(
                "2b. If, while reading the delta, you spot a genuinely NEW "
                "blocking problem — not one of the ids above — list it under "
                "one of two headings depending on where it lives, each "
                "inside `REVIEW_BODY:`:"
            )
            lines.append("")
            lines.append(
                "- `## New blocking findings (in delta)` — a new bug the "
                "delta ITSELF introduces. Treat exactly like any other "
                "blocking finding: `request-changes`."
            )
            lines.append(
                "- `## New non-blocking findings (out of delta)` — something "
                "you noticed OUTSIDE the delta you were scoped to review "
                "(code this round never touched). Do **not** "
                "`request-changes` for this alone — list it here instead; "
                "the coordinator records it as non-blocking for THIS round "
                "but will require one full, non-scoped review of the whole "
                "PR before it can merge. Use this exact heading text — not "
                "'blocking', which is reserved for a finding that blocks "
                "THIS round's own verdict."
            )
            lines.append(
                "Write `None.` under a heading that doesn't apply — same "
                "convention as the three required headings."
            )
    elif is_base_move:
        lines.append(
            "2. `approve` unless the diff, read against the new base, now "
            "does something it didn't before (a conflict the base's own "
            "move papers over, a silently-dropped change). Do NOT re-litigate "
            "anything the prior approval already covered — the branch itself "
            "is byte-for-byte what it was when that approval was given."
        )
    else:
        lines.append(
            "2. `approve` unless the resolution itself introduces a genuine bug "
            "or silently drops content either side of the conflict needed. "
            "Do NOT block on style/nit findings about code outside the delta — "
            "that code was already approved."
        )
    lines.append(
        "3. Before you end your session, record your verdict TWICE — belt "
        "and braces, neither step substitutes for the other. FIRST, if the "
        "environment variable `COORD_ASSIGNMENT_ID` is set, write your full "
        "findings to a file and run `coord report-result --assignment "
        '"$COORD_ASSIGNMENT_ID" --status done --verdict '
        "approve|request-changes --body-file <file>` — this writes straight "
        "to the coordinator's board and is the authoritative record. If "
        "`COORD_ASSIGNMENT_ID` is unset, `coord` errors, or it's not on "
        "your PATH, say so plainly and move on to the required backup "
        "below regardless. THEN, at the END of your session, ALWAYS ALSO "
        "output your findings in this exact format as the PATH-independent "
        "backup (the coordinator posts the review to GitHub on your "
        "behalf — do NOT run any `gh` commands):"
    )
    lines.append("")
    lines.append("```")
    lines.append("REVIEW_VERDICT: approve")
    lines.append("REVIEW_BODY:")
    lines.append("ISSUE_RESOLUTION: resolved")
    lines.append("<your full review text in markdown>")
    lines.append("END_REVIEW")
    lines.append("```")
    lines.append("")
    lines.append(
        "Use `REVIEW_VERDICT: request-changes` if the resolution introduced "
        "a real bug."
    )
    lines.append("")
    lines.append(
        "ALWAYS include your own `ISSUE_RESOLUTION:` line inside "
        "`REVIEW_BODY:` (shown above), one of `resolved` | `partial` | "
        "`investigation` — exactly the same judgment a normal review "
        "states, and separate from `REVIEW_VERDICT:` (code quality and "
        "'does this actually fix the reported bug' are different "
        "questions). State it even when you have nothing new to add: a "
        "missing line is read as carrying the PRIOR review's own "
        "`ISSUE_RESOLUTION:` judgment forward UNCHANGED (#3966), never as "
        "`resolved` by default — so omitting it does not clear a prior "
        "`partial`/`investigation`, it only leaves the coordinator "
        "guessing. If the prior review's judgment was already `resolved` "
        "(or absent), `resolved` is the right default here too."
    )
    lines.append(
        "BODY STRUCTURE — same three headings as a normal review, always "
        "all three: `## Blocking findings`, `## Non-blocking concerns`, "
        "`## Nits`. Write the single line `None.` under a heading with "
        "nothing under it."
        + (
            " PLUS, for this fix round, the three additional headings "
            "from step 2a/2b above: `## Finding resolution`, "
            "`## New blocking findings (in delta)`, `## New non-blocking "
            "findings (out of delta)`."
            if is_fix_round and prior_findings
            else ""
        )
    )
    lines.append(
        "FORMAT CONTRACT — `REVIEW_VERDICT:`, `REVIEW_BODY:`, and "
        "`END_REVIEW` are parsed by machine: plain text at the start of "
        "their own line, no Markdown decoration. `END_REVIEW` is a HARD "
        "REQUIREMENT — an otherwise-complete review missing that exact "
        "line is discarded in its entirety."
    )
    lines.append(SELF_REPORTED_MARKER_RULE)
    return "\n".join(lines)


def dispatch_scoped_review(
    entry,
    prior_review: Assignment,
    board: Board,
    config: Config,
    *,
    http_client: httpx.Client | None = None,
    now: float | None = None,
    diff_fetcher=None,
    branch_sha_fetcher=None,
    patch_id_computer=None,
    terminal_cache: dict | None = None,
    check_test_coverage: bool = False,
    parent_claim_held: bool = False,
    credential_fetcher=None,
    is_base_move: bool = False,
    issue_body_fetcher=None,
    native_evidence_comments_fetcher=None,
) -> Assignment | None:
    """Dispatch a SCOPED re-review (#1476, widened by #3161) for a merge
    entry whose approval was voided ONLY by a content-changing conflict-fix
    rebase, CI-triggered fix, or review-bounce fix round — or, when
    *is_base_move* is set (#3917/#3935/#3948), by neither: the branch itself
    never moved, but the BASE did, voiding ``review_patch_id`` without any
    new commit to scope a diff-of-diffs delta around. In that case the
    "resolution delta" shown to the reviewer is the branch's full current
    diff against the (moved) base instead of a delta — see
    :func:`build_scoped_review_briefing`'s own ``is_base_move`` branch —
    computed directly from *entry*'s own current diff rather than the
    old/new diff-of-diffs below, which would always come back empty here
    (both sides resolve to the SAME compare: the branch hasn't moved).

    Caller contract: only call this after
    :func:`coord.merge_queue.find_scoped_review_candidate` (its result is
    *prior_review*) and :func:`coord.merge_queue.only_bounded_fix_since_review`
    (the guardrail) have both confirmed this path applies — mirrors how
    :func:`dispatch_review` trusts :func:`dispatch_pending_reviews`'s
    eligibility filter rather than re-deriving it. *entry* is a
    ``coord.merge_queue.QueuedMerge``.

    *diff_fetcher* defaults to :func:`coord.github_ops.get_compare_diff`
    (``(repo, base, ref) -> str | None``); inject a stub in tests. Resolves
    ``entry.branch``'s live head sha first — the same resolution this
    dispatch records as ``review_head_sha`` — and fetches the branch's
    current diff against that resolved sha rather than against the bare
    ref name whenever the resolution succeeds, so the diff shown to the
    reviewer and the sha this dispatch records can't name two different
    commits (falls back to the ref name on a sha-fetch failure, same as a
    diff fetch failure further down — fail-open, never blocking). Also
    fetches the diff *prior_review* covered (``target_branch...
    prior_review.review_head_sha``), computes the resolution delta between
    the two, and — only when that delta is non-empty — dispatches a review
    briefed on just the delta. Returns ``None`` (caller falls back to a
    full :func:`dispatch_review`) when either diff can't be fetched, the
    delta comes back empty, no reviewer machine is available, or every
    candidate agent rejects the dispatch — never guesses at scope from
    partial information.

    Returns the new review Assignment (already appended to ``board.active``,
    with ``review_scoped=True`` and ``review_scope_base_sha=prior_review.
    review_head_sha`` for the #1476 audit trail) on success.

    Applies the same two structural guards as :func:`dispatch_review` before
    doing any work: the #522 terminal-work chokepoint (issue closed / PR
    merged — pass a shared *terminal_cache* dict across a bulk pass the same
    way :func:`dispatch_pending_reviews` does) and the #437 TOS-compliance
    gate (refuses a ``human_attended_only`` provider). Reviewer-candidate
    ranking excludes the machine that actually authored *entry*'s branch
    (looked up on *board* via ``entry.assignment_id`` — the work assignment,
    not the prior reviewer) so the scoped review stays independent of the
    code it's judging, mirroring :func:`dispatch_review`'s
    ``completed.machine_name`` contract.

    *credential_fetcher* (#3371): same contract and default (live-probe,
    not opt-in — see :func:`dispatch_review`'s docstring) as that
    function's own parameter of the same name; a candidate a live probe
    confirms has a dead claude credential is skipped before a briefing is
    even built for it.

    *check_test_coverage* (#3161): runs the #2192 "missing test coverage"
    nudge (:func:`diff_missing_test_coverage`, log-only — never gates, never
    denies) against the branch's current full diff when True. The caller
    (:func:`dispatch_scoped_reviews_for_queue`) decides this per entry: a
    pure conflict-fix rebase is content-preserving — its full-PR review
    already ran the nudge once, so it stays off (``check_test_coverage=
    False`` is the default, preserving the original #1476 behaviour
    byte-for-byte). A ci-fix or fix-round leg, by contrast, CAN add real
    logic the original review never saw, so
    :func:`dispatch_scoped_reviews_for_queue` passes ``True`` whenever
    :func:`coord.merge_queue.intervening_work_since_review` found one
    contributing to this delta.

    **Dedupe/anti-double-dispatch (#3310).** This function is the one review
    entry point that used to carry *no* atomic claim at all — its only
    dedupe was its callers' in-memory ``already_handled`` board scan, which
    is a snapshot and therefore exactly as stale-able as the one #3113
    replaced in :func:`dispatch_review`. That left two live cross-process
    races, both of which dispatch two metered reviews carrying the *same*
    ``review_of_assignment_id``:

    * Two producers (the ``coord notify`` driver at a 5-minute cadence and
      the drive-queue tick at 3) each running
      :func:`dispatch_scoped_reviews_for_queue` a second apart, each reading
      "nothing handled this yet" from its own board snapshot.
    * :func:`maybe_scoped_review_for_completed_fix` racing that sweep. It
      *does* claim — but keyed on ``completed.assignment_id`` (the just-
      finished fix leg), which is **not** the id the review it emits
      carries, so the two never serialized against each other.

    The fix is to key the claim on what the dispatched review will actually
    record as its parent — ``prior_review.review_of_assignment_id`` — which
    is also exactly what :func:`coord.state.release_review_claim_if_row_is_
    review` reads back off the review row at terminal status, so the claim
    releases itself through the ordinary lifecycle with no new seam. A cheap
    in-memory :func:`coord.claim.has_active_followup` fast path runs first
    (skipping the diff fetches in the common case); the DB-level claim
    immediately before the dispatch POST is the authoritative guard, and is
    released on every path that does not produce a review.

    *parent_claim_held* tells this function that the CALLER already holds
    :func:`coord.state.claim_review_dispatch` for that same parent id, so it
    must not try to take it again (the claim is a conditional insert, not a
    re-entrant lock — a second attempt on a held key returns ``False`` and
    would make this function decline its own caller).
    :func:`maybe_scoped_review_for_completed_fix` passes ``True`` only for
    the narrow case where its own claim key coincides with this one.

    *issue_body_fetcher*/*native_evidence_comments_fetcher* (#4287) default
    to :func:`_fetch_issue_body`/:func:`coord.github_ops.get_issue_comments`
    — inject stubs in tests. Feed the same #4287 native-evidence mechanical
    check :func:`dispatch_review` runs, via the shared
    `_mechanical_mandatory_verdict` below, so a native-visible diff can't
    slip through the cheaper scoped path just because it took the
    conflict-fix/CI-fix/base-move route instead of a fresh work completion.
    """
    if not config.reviews.enabled or not config.reviews.auto_dispatch:
        return None
    if not prior_review.review_head_sha:
        return None

    repo = config.repo(entry.repo_name)
    if repo is None:
        return None

    # #3310: the parent this scoped review will carry (see the docstring) —
    # the claim key, and the key its own terminal-status write releases.
    parent_id = prior_review.review_of_assignment_id

    # Cheap in-memory fast path, mirroring `dispatch_review`'s. A snapshot
    # read can be stale (that is the whole #3310 bug), so this is NOT the
    # guard — it just avoids the expensive compare-diff fetches below in the
    # common case where the board already agrees a review is in flight.
    if parent_id:
        from coord.claim import has_active_followup  # noqa: PLC0415

        if has_active_followup(
            board, of_assignment_id=parent_id, assignment_type="review"
        ):
            log.info(
                "[review] not dispatching scoped review for merge entry %s: a "
                "review is already in flight for %s",
                entry.assignment_id, parent_id,
            )
            return None

    # #522 (mirrored from dispatch_review): never (re)dispatch a review for
    # work that's already done on GitHub — issue closed OR PR merged. Best
    # effort — a small race window remains before the merge-queue entry is
    # cleaned up, same as the full-review path.
    #
    # #2639: mirror dispatch_review's trust_issue_closed derivation — *entry*
    # is a QueuedMerge, whose `assignment_type` carries the originating
    # assignment's `type` (#1077). A test-author/mock-author entry's
    # `issue_number` is the tracking issue, not its own deliverable.
    if github_ops.work_is_terminal(
        repo.github,
        entry.issue_number,
        entry.branch,
        cache=terminal_cache,
        trust_issue_closed=trust_issue_closed_for(entry.assignment_type),
    ):
        return None

    # #437: STRUCTURAL TOS-COMPLIANCE GATE — mirrored from dispatch_review
    # (coord/review.py ~1463). Scoped reviews are dispatched from the same
    # unattended paths (reconcile()/coord notify) as a full review, so they
    # must be refused exactly the same way when the effective provider is
    # `human_attended_only` (interactive Claude Code via PTY, ToS §3.7).
    # Without this gate a repo/provider configured that way could have a
    # scoped review silently routed to it — the #1476 findings called this
    # out explicitly as a gap versus dispatch_review.
    # #1811: same review-only provider override as dispatch_review — see
    # its call site's comment for the precedence/no-op-when-unset rationale.
    from coord.providers import guard_unattended_dispatch  # noqa: PLC0415
    try:
        review_provider_name = guard_unattended_dispatch(
            spec_provider=config.reviews.provider,
            repo_provider=repo.provider,
            providers_cfg=config.providers,
            models_cfg=config.models,
            where="auto-dispatch scoped review",
        )
    except ValueError as exc:
        log.warning("[review] skipping auto-dispatch scoped review: %s", exc)
        return None

    base_branch = entry.target_branch or repo.default_branch

    # Resolve the branch's live head sha ONCE, before fetching any diff, and
    # fetch every diff against that exact commit rather than against
    # `entry.branch`'s ref name. `get_compare_diff` always resolves a ref
    # name to whatever is current at the moment of that call — two separate
    # calls against the ref name (one for the diff, a later one for
    # `review_head_sha`) could each observe a different commit if a push
    # lands in between, so the sha this review is recorded against could
    # end up naming a commit whose content the reviewer was never actually
    # shown. Resolving first and diffing against the resolved sha closes
    # that window: whatever gets diffed and whatever gets recorded as
    # `review_head_sha` are provably the same commit.
    _get_sha = branch_sha_fetcher or github_ops.get_branch_sha
    review_head_sha: str | None = None
    try:
        review_head_sha = _get_sha(repo.github, entry.branch)
    except Exception:  # noqa: BLE001 — fail-safe: missing SHA is not blocking
        pass

    # Diff against the resolved sha itself whenever it's available, rather
    # than the bare ref name, so the diff just fetched and `review_head_sha`
    # below can never name two different commits. Falls back to the ref
    # name on the (rare) sha-fetch failure — same as before this sha was
    # ever resolved up front — so a transient `branch_sha_fetcher` failure
    # still gets a diff, just without the same-commit guarantee.
    _diff = diff_fetcher or github_ops.get_compare_diff
    try:
        new_diff = _diff(repo.github, base_branch, review_head_sha or entry.branch)
    except Exception:  # noqa: BLE001
        new_diff = None

    if is_base_move:
        # #3917/#3935/#3948: no new commit landed on the branch, so there is
        # no delta *of diffs* to compute — the branch's own current diff
        # against the (moved) base IS the thing to show, in full.
        delta = new_diff if new_diff and new_diff.strip() else None
        if delta is None:
            log.warning(
                "[review] scoped review for merge entry %s: base-move "
                "staleness confirmed, but the current diff against the new "
                "base could not be fetched — caller should fall back to a "
                "full review",
                entry.assignment_id,
            )
            return None
    else:
        try:
            old_diff = _diff(repo.github, base_branch, prior_review.review_head_sha)
        except Exception:  # noqa: BLE001 — fail-safe: unfetchable old diff → no scope
            old_diff = None

        delta = compute_resolution_delta(old_diff, new_diff)
        if delta is None:
            log.warning(
                "[review] scoped review for merge entry %s: could not compute a "
                "resolution delta (old/new diff unavailable or identical) — "
                "caller should fall back to a full review",
                entry.assignment_id,
            )
            return None

    # #3161: same free, log-only #2192 nudge `dispatch_review` runs — see
    # `check_test_coverage`'s docstring for why this only fires for a
    # ci-fix/fix-round-sourced delta, never a pure conflict-fix rebase.
    # Checked against the branch's current FULL diff (not the diff-of-diffs
    # `delta`, which isn't a real unified diff `diff_file_paths` can parse) —
    # cheap and free either way, so scoping it down buys nothing.
    if check_test_coverage and diff_missing_test_coverage(new_diff):
        log.warning(
            "[review] scoped review for merge entry %s: diff touches "
            "user-visible source with zero test files changed — matches "
            "#2132's 'missing test only' pattern (free static check, "
            "non-blocking; dispatching scoped review as normal)",
            entry.assignment_id,
        )

    # When *prior_review* was a `request-changes` verdict (a fix round, not
    # a content-preserving rebase over settled-good code), the briefing
    # must say so and hand the reviewer the actual blocking findings to
    # check the delta against — see `build_scoped_review_briefing`'s
    # docstring. Resolved once here (not per-candidate below) since it
    # doesn't depend on which machine ends up reviewing. Deferred import
    # avoids review.py/auto_loop.py's circular import at module level
    # (auto_loop imports review.py), mirroring `dispatch_headless_fix`'s
    # identical pattern above.
    prior_review_verdict = getattr(prior_review, "review_verdict", None) or "approve"
    prior_findings_body: str | None = None
    if prior_review_verdict != "approve":
        from coord.auto_loop import _load_review_findings  # noqa: PLC0415

        try:
            _prior_findings = _load_review_findings(
                prior_review,
                None,  # no local log path available from this call site
                prior_review.machine_name,
                repo_github=repo.github,
            )
        except Exception as exc:  # noqa: BLE001 — fail-safe: briefing still works
            log.warning(
                "[review] scoped review for merge entry %s: failed to load "
                "prior review %s's findings: %s",
                entry.assignment_id, prior_review.assignment_id, exc,
            )
            _prior_findings = None
        if _prior_findings is not None:
            prior_findings_body = _prior_findings.body

    # #3966: re-parsed from the recovered body text rather than trusting
    # `_prior_findings.issue_resolution` — `_load_review_findings`'s DB-cache
    # fast path (the common case: `notify`/`report-result` already cached
    # verdict+body for this exact row) constructs its `ReviewFindings`
    # without ever parsing one, so that attribute silently defaults to
    # "resolved" regardless of what the body actually says. Re-parsing the
    # body text here is the one parse both paths (DB-cache and log/agent
    # fallback) can rely on alike.
    prior_issue_resolution = (
        parse_issue_resolution(prior_findings_body) if prior_findings_body else None
    )

    # #1476 fix: rank candidates against the machine that authored the code
    # under review — the WORK assignment behind *entry* — not the prior
    # reviewer's machine. ``QueuedMerge`` doesn't carry the worker's machine
    # name directly, so look up the work assignment on *board* by
    # ``entry.assignment_id``, exactly mirroring how ``dispatch_review``
    # passes ``completed.machine_name`` (``completed`` *is* the work
    # assignment there). Fall back to the prior reviewer's machine only if
    # the work assignment can no longer be found on the board (defensive;
    # keeps this fail-open rather than raising).
    worker_assignment = board.find_by_id(entry.assignment_id)
    worker_machine_name = (
        worker_assignment.machine_name if worker_assignment is not None
        else prior_review.machine_name
    )
    candidates = _ranked_reviewer_candidates(
        worker_machine_name, entry.repo_name, board, config
    )
    if not candidates:
        return None

    # This function only ever runs for a subsequent/re-review — it exists
    # specifically to scope the diff to what changed since `prior_review`
    # — so always resolve via the re-review path regardless of what
    # iteration (if any) ends up stamped on the new review row; see
    # `ModelsConfig.model_for_review` and the comment at the other
    # `review_model_alias` assignment site (`dispatch_review` above).
    from coord.auto_loop import cached_issue_labels  # noqa: PLC0415

    review_models = config.models_for_provider(review_provider_name)
    review_model_alias = review_models.model_for_review(
        review_iteration=1,
        issue_labels=cached_issue_labels(entry.repo_name, entry.issue_number),
    )
    review_model_wire = review_models.resolve(review_model_alias)

    # #3787 review round 2 (blocking): this scoped path reaches the same
    # request-changes -> fix -> re-review bounce chain `dispatch_review`
    # does, but was skipping BOTH pre-review mechanical gates
    # (`run_prereview_gate`, `_mechanical_mandatory_verdict`) that
    # `dispatch_review` always runs — against the full diff — before ever
    # spending a review leg. Run the same gates here against `new_diff`
    # (the branch's full current diff; `delta` is a diff-of-diffs neither
    # check can parse as a real unified diff) and bail out to `None` on a
    # violation so the caller falls back to the full `dispatch_review`
    # above, which re-runs these same checks and records the terminal
    # verdict against the real `completed: Assignment` — `entry` here is a
    # `QueuedMerge`, which (when synthesized by `maybe_scoped_review_for_
    # completed_fix`) has no `review_state` a verdict could be written onto.
    sealed_paths = config.acceptance.sealed_paths(entry.repo_name)
    sealed_entrypoints = [
        ep for ep in config.acceptance.entrypoints(entry.repo_name)
        if ep in sealed_paths
    ]
    additive_only_entrypoints = config.acceptance.additive_only_entrypoints(
        entry.repo_name
    )
    coordinator_doc_paths = coordinator_owned_docs(repo)

    _gate_worker_machine = next(
        (m for m in config.machines if m.name == worker_machine_name), None
    )
    _gate_repo_path = (
        _gate_worker_machine.repo_path(entry.repo_name)
        if _gate_worker_machine is not None else None
    )
    try:
        _gate_result: GateResult = run_prereview_gate(
            diff_text=new_diff,
            repo_config=config.prereview_gate.for_repo(entry.repo_name),
            repo_path=_gate_repo_path,
            expected_head_sha=review_head_sha,
        )
    except Exception:  # noqa: BLE001 — fail-open: a gate crash must never
        # block the fallback to a full review, same posture as
        # `dispatch_review`'s matching call.
        log.exception(
            "[review] scoped review for merge entry %s: prereview "
            "mechanical gate crashed — treating as passed (fail-open)",
            entry.assignment_id,
        )
        _gate_result = GateResult(passed=True)
    if not _gate_result.passed:
        log.warning(
            "[review] scoped review for merge entry %s: prereview "
            "mechanical gate found %d finding(s) — returning None so the "
            "caller falls back to a full dispatch_review to record the "
            "terminal verdict",
            entry.assignment_id, len(_gate_result.findings),
        )
        return None

    # #4287: same native-evidence check `dispatch_review` runs, fed through
    # the same shared `_mechanical_mandatory_verdict` — see that function's
    # docstring for why this must be the single source of truth rather than
    # a second copy that could silently diverge (#2096).
    native_visible = diff_is_native_visible(
        repo=repo,
        issue_body=(issue_body_fetcher or _fetch_issue_body)(
            repo.github, entry.issue_number
        ),
        labels=cached_issue_labels(entry.repo_name, entry.issue_number),
        diff_text=new_diff,
        capability_rules=config.smoke_tests.capability_rules,
    )
    native_evidence_has_capture = True
    if native_visible:
        fetch_native_comments = (
            native_evidence_comments_fetcher or github_ops.get_issue_comments
        )
        try:
            _native_comments = fetch_native_comments(repo.github, entry.issue_number)
        except Exception:  # noqa: BLE001 — fail-open, see dispatch_review's
            # matching call: an infra fetch failure is never proof the
            # evidence is missing.
            log.exception(
                "[review] scoped review for merge entry %s: native-evidence "
                "comment fetch failed — treating evidence as present "
                "(fail-open)",
                entry.assignment_id,
            )
            _native_comments = None
        if _native_comments is not None:
            native_evidence_has_capture = native_evidence_capture_present(
                native_evidence_comment_bodies(_native_comments)
            )

    _mechanical = _mechanical_mandatory_verdict(
        assignment_type=entry.assignment_type,
        diff_text=new_diff,
        sealed_paths=sealed_paths,
        sealed_entrypoints=sealed_entrypoints,
        coordinator_doc_paths=coordinator_doc_paths,
        additive_only_entrypoints=additive_only_entrypoints,
        native_visible=native_visible and native_evidence_producer_available(repo),
        native_evidence_has_capture=native_evidence_has_capture,
        repo_name=entry.repo_name,
    )
    if _mechanical is not None:
        log.warning(
            "[review] scoped review for merge entry %s: mandatory "
            "mechanical verdict (%s) triggered — returning None so the "
            "caller falls back to a full dispatch_review to record the "
            "terminal verdict",
            entry.assignment_id, _mechanical[0],
        )
        return None

    _compute_patch_id = patch_id_computer or github_ops.compute_patch_id
    review_patch_id: str | None = None
    try:
        review_patch_id = _compute_patch_id(new_diff)
    except Exception:  # noqa: BLE001
        pass

    # #3310: THE guard. A DB-level conditional insert is atomic across the
    # separate processes (`coord notify` driver, drive-queue tick, a hand-run
    # `coord` invocation) that all reach this function, unlike the board
    # snapshot every caller's `already_handled` scan reads. Taken as late as
    # possible — right before the dispatch POST — so the window between
    # winning it and persisting the review is as small as it can be; the
    # duplicated compare-diff fetches a loser pays for are gh calls, not a
    # metered review leg. Released below on every path that produces no
    # review; on success it is deliberately RETAINED and handed off to the
    # dispatched review row's own terminal-status write (`coord.state.
    # release_review_claim_if_row_is_review`, which keys on exactly the
    # `review_of_assignment_id` stamped below), the same lifetime
    # `dispatch_review`'s claim has.
    from coord.state import (  # noqa: PLC0415
        claim_review_dispatch,
        release_review_dispatch_claim,
        release_review_item_lease,
    )
    from coord.models import effective_issue_number  # noqa: PLC0415

    _claim_held = False
    if parent_id and not parent_claim_held:
        if not claim_review_dispatch(parent_id):
            log.info(
                "[review] not dispatching scoped review for merge entry %s: a "
                "review is already in flight for %s (lost the atomic "
                "dispatch-claim race — #3310)",
                entry.assignment_id, parent_id,
            )
            return None
        _claim_held = True

    # #4002: the per-item gate — one review per (repo, issue) in flight at a
    # time, and never against a head already approved in this work's chain.
    # Reuses `review_head_sha`, already fetched above for this scoped
    # review's own bookkeeping, instead of a second GET.
    _item_issue = effective_issue_number(entry)
    _item_allowed, _item_deny_reason = claim_review_item_dispatch_gate(
        repo_name=entry.repo_name,
        issue_number=_item_issue,
        assignment_id=entry.assignment_id,
        branch=entry.branch,
        repo_github=repo.github,
        board=board,
        head_sha=review_head_sha,
        # #3917/#3935/#3948: `is_base_move` means the caller already
        # established, via a live EntryTruth read, that this SHA-unmoved
        # head is actually stale (the BASE moved) — skip the gate's own
        # cheaper SHA-match re-check, which would otherwise see the
        # unmoved SHA's prior approval and wrongly refuse this dispatch.
        check_already_approved=not is_base_move,
    )
    if not _item_allowed:
        log.info(
            "[review] not dispatching scoped review for merge entry %s: %s",
            entry.assignment_id, _item_deny_reason,
        )
        if _claim_held:
            release_review_dispatch_claim(parent_id)
            _claim_held = False
        return None
    _item_lease_key = (entry.repo_name, _item_issue)

    def _release_claim() -> None:
        nonlocal _claim_held, _item_lease_key
        if _claim_held:
            release_review_dispatch_claim(parent_id)
            _claim_held = False
        if _item_lease_key is not None:
            release_review_item_lease(*_item_lease_key)
            _item_lease_key = None

    # #4044: `entry.assignment_id` is NOT reliably the work leg this review
    # actually covers. `maybe_scoped_review_for_completed_fix`'s synthesized
    # throwaway entry keys it on the just-finished fix leg, so it's correct
    # there — but `dispatch_scoped_reviews_for_queue`'s merge-queue sweep
    # passes a REAL, DB-persisted `QueuedMerge`, and
    # `coord.merge_queue.refresh_entry_assignment` only re-keys its
    # `assignment_id` to a newer round ON APPROVAL. A request-changes
    # bounce with a live queue entry therefore leaves `entry.assignment_id`
    # pointed at the round `only_bounded_fix_since_review` just confirmed
    # this delta SUPERSEDES — the review's `review_scoped_work_id` then
    # names a stale round (often the chain root) instead of the fix leg it
    # actually reviewed. That stale-but-real id passes
    # `propagate_review_verdict`'s #4029 validation (it IS a done work leg
    # on this repo/issue — just not the newest one), so the #4029 guard
    # never fires and the verdict is attributed to the wrong round.
    # `newest_done_work_leg` is the same answer the Review gate itself uses
    # (`coord.review.superseded_review_gap`), so this can never disagree
    # with what "the current round" means elsewhere — and it resolves to
    # the identical id `entry.assignment_id` already carries whenever that
    # id IS current, so this is a no-op for every other caller.
    _current_work_leg = newest_done_work_leg(
        board, entry.repo_name, _item_issue,
    )
    _review_scoped_work_id = (
        _current_work_leg.assignment_id
        if _current_work_leg is not None
        else entry.assignment_id
    )

    client = http_client or httpx
    try:
        for machine, _same_as_worker in candidates:
            repo_path = machine.repo_path(entry.repo_name)
            if repo_path is None:
                continue

            # #3371: same live credential-health skip as `dispatch_review`'s
            # candidate loop — see that function's docstring.
            _cf = credential_fetcher if credential_fetcher is not None else _fetch_agent_claude_credential_ok
            if not _cf(machine.host):
                log.warning(
                    "[review] scoped-review skipping candidate %s: "
                    "claude-credential probe failed — not routable (#3371)",
                    machine.name,
                )
                continue

            briefing = build_scoped_review_briefing(
                pr_number=entry.pr_number,
                pr_url=entry.pr_url,
                repo_github=repo.github,
                repo_name=repo.name,
                issue_number=entry.issue_number,
                issue_title=entry.issue_title,
                branch=entry.branch,
                resolution_delta=delta,
                default_branch=base_branch,
                prior_verdict=prior_review_verdict,
                prior_findings_body=prior_findings_body,
                is_base_move=is_base_move,
                prior_issue_resolution=prior_issue_resolution,
            )

            payload = {
                "repo_name": entry.repo_name,
                "repo_path": repo_path,
                "issue_number": entry.issue_number,
                "issue_title": f"[scoped-review] {entry.issue_title}",
                "briefing": briefing,
                "files_allowed": [],
                "files_forbidden": [],
                "pull_repos": [],
                "type": "review",
                "model": review_model_wire,
                "system_prompt": REVIEWER_SYSTEM_PROMPT,
                "review_target": (
                    str(entry.pr_number) if entry.pr_number else entry.branch
                ),
                "branch": base_branch or "main",
            }
            # #1811: mirror dispatch_review's wire-provider threading — see its
            # payload comment for why omitting this silently strands the
            # resolved provider at the TOS-gate check above.
            from coord.dispatch import (  # noqa: PLC0415
                _wire_payload_needs_provider_field,
            )

            if review_provider_name and _wire_payload_needs_provider_field(
                review_provider_name, config,
            ):
                payload["provider"] = review_provider_name

            url = f"http://{machine.host}:{AGENT_PORT}/assign"
            try:
                resp = client.post(
                    url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS
                )
                resp.raise_for_status()
                agent_response = resp.json()
            except (httpx.HTTPError, httpx.TimeoutException) as exc:
                log.warning(
                    "[review] scoped-review agent %s unreachable/rejected (%s) — "
                    "trying next candidate",
                    machine.name, exc,
                )
                continue

            review_assignment = Assignment(
                machine_name=machine.name,
                repo_name=entry.repo_name,
                issue_number=entry.issue_number,
                issue_title=f"[scoped-review] {entry.issue_title}",
                files_allowed=[],
                files_forbidden=[],
                briefing=briefing,
                assignment_id=agent_response.get("id") or uuid.uuid4().hex[:12],
                status="running",
                branch=entry.branch,
                pr_url=entry.pr_url,
                dispatched_at=now if now is not None else time.time(),
                type="review",
                review_target=(
                    str(entry.pr_number) if entry.pr_number else entry.branch
                ),
                # Same parent as the review being superseded — keeps the
                # existing work-chain / fix-loop machinery (has_approved_review,
                # auto_loop's request-changes dispatch) working unmodified.
                # #3310: this is also `parent_id`, the key the claim taken
                # above is held under — so the release hook keyed on this
                # field (`release_review_claim_if_row_is_review`) clears it
                # when this review reaches a terminal status.
                review_of_assignment_id=prior_review.review_of_assignment_id,
                model=review_model_alias,
                provider_name=review_provider_name,
                review_head_sha=review_head_sha,
                review_patch_id=review_patch_id,
                # #1476 audit trail.
                review_scoped=True,
                review_scope_base_sha=prior_review.review_head_sha,
                # #4029/#4044: the work-like assignment this scoped review
                # ACTUALLY reviews, resolved above via `newest_done_work_leg`
                # rather than trusted off `entry.assignment_id` directly —
                # see that computation's comment for why a merge-queue-
                # sourced entry's `assignment_id` can lag a round behind.
                # `propagate_review_verdict` still treats this as one input,
                # not the final answer: it composes it with its own
                # newest-done-work-leg read rather than trusting it
                # unconditionally. Deliberately NOT stored in
                # `review_of_assignment_id` itself, which must keep carrying
                # the #3310 claim key (`prior_review.review_of_assignment_id`)
                # so this dispatch's claim still releases correctly.
                review_scoped_work_id=_review_scoped_work_id,
            )
            board.active.append(review_assignment)

            from coord.state import record_dispatched_assignment  # noqa: PLC0415
            record_dispatched_assignment(
                assignment=review_assignment,
                repo_github=repo.github,
            )

            # #3310: a review row now exists carrying `parent_id` as its
            # `review_of_assignment_id`, so the claim's release is the
            # ordinary terminal-status hook's job from here — drop our own
            # obligation to release it rather than handing it back seconds
            # after winning it.
            _claim_held = False
            return review_assignment
    except Exception:
        # #3310 (mirrors dispatch_review's #3113 safety net): an unhandled
        # exception between winning the claim and recording the review would
        # otherwise strand it forever — no review row is created for a raised
        # exception, so the terminal-status release hook never fires either.
        # Release-then-reraise keeps the caller's view of the failure intact.
        _release_claim()
        raise

    # Every candidate was unusable/unreachable — no review was dispatched, so
    # the next pass must be free to try again (#3310).
    _release_claim()
    return None


def newest_leg_already_reviewed(
    board: Board, repo_name: str, issue_number: int, prior_review: Assignment,
) -> bool:
    """True when a review dispatched after *prior_review* already covers the
    issue's newest done work leg.

    The scoped sweeps' own dedupe matches on *prior_review*'s
    ``review_of_assignment_id``, which stops matching the moment
    ``propagate_review_verdict`` re-points an earlier scoped review onto the
    leg it actually reviewed. Asking about the newest leg itself — through
    :func:`coord.claim.review_covers`, so a scoped review's
    ``review_scoped_work_id`` counts too — keeps answering correctly after
    that re-point.
    """
    newest = newest_done_work_leg(board, repo_name, issue_number)
    if newest is None:
        return False
    return any(
        a.assignment_id != prior_review.assignment_id
        and (a.dispatched_at or 0) > (prior_review.dispatched_at or 0)
        and review_covers(
            a, newest.assignment_id, include_dead=False, board=board,
        )
        for a in list(board.active) + list(board.completed)
    )


def _intervening_legs_pass_test_gate(
    entry, board: Board, prior_review: Assignment, config: Config,
) -> bool:
    """#4383: True unless the pipeline orders Test ahead of Review AND a
    bounded fix leg :func:`coord.merge_queue.only_bounded_fix_since_review`
    just attributed the delta to hasn't itself cleared the Test gate.

    ``only_bounded_fix_since_review`` answers a narrower question —
    "is the delta since *prior_review* fully accounted for by a DONE,
    chain-linked bounded leg" — and is silent on whether that leg's own
    Test verdict ever landed; a leg can be ``status="done"`` with
    ``test_state`` still ``None``/``"running"`` (the smoke dispatch simply
    hasn't happened yet). Without this check, :func:`dispatch_scoped_reviews_
    for_queue`'s merge-queue sweep — which runs on its own schedule,
    independent of and ungated by ``config.pipeline.test_precedes_review()``
    — could win the race against the correctly-gated full-review paths
    (`coord.review.dispatch_pending_reviews`'s bulk pass,
    `coord.auto_loop.run_for_fix_transition`) and dispatch (and have
    approved) a review for a fix round whose Test verdict never ran at all.

    Only the bounded WORK_LIKE_TYPES legs themselves are checked — a
    conflict-fix rebase carries no new content to test and is not in
    :func:`coord.merge_queue.intervening_work_since_review`'s result.
    """
    pipeline = getattr(config, "pipeline", None)
    if pipeline is None or not pipeline.test_precedes_review():
        return True
    from coord import merge_queue as mq  # noqa: PLC0415
    from coord.state import is_baseline_red_confirmed_skip  # noqa: PLC0415

    def _leg_passes(leg) -> bool:
        test_state = getattr(leg, "test_state", None)
        if test_state not in ("passed", "skipped"):
            return False
        # #4532: a baseline-red (#2170) "skipped" verdict is a statement
        # about the TEST MACHINE's own merge-base, not the branch — this
        # sweep runs on its own schedule, independent of and ungated by the
        # bulk pass (`bulk_review_eligibility_blockers`), and must not
        # treat it as "Test cleared" either (claude-coordinator#4511/#4523).
        return not is_baseline_red_confirmed_skip(
            test_state, getattr(leg, "test_confirmation", None),
        )

    return all(
        _leg_passes(leg)
        for leg in mq.intervening_work_since_review(entry, board, prior_review)
    )


def dispatch_scoped_reviews_for_queue(
    board: Board,
    config: Config,
    *,
    queue_items: list | None = None,
    http_client: httpx.Client | None = None,
    now: float | None = None,
    diff_fetcher=None,
    branch_sha_fetcher=None,
    branch_patch_id_fetcher=None,
    patch_id_computer=None,
    gh_ops=None,
) -> list[Assignment]:
    """Scan the merge queue for entries eligible for a #1476 SCOPED
    re-review (widened by #3161 to also cover ci-fix/fix-round legs, not
    just a conflict-fix rebase) and dispatch one for each, instead of
    leaving them blocked on "review required but not approved" until a
    human notices and manually forces a full re-review.

    Mirrors :func:`dispatch_pending_reviews`'s "bounded pass, caller
    persists the board" shape so it slots into the same
    ``reconcile()``/``coord notify`` polling sites; unlike that function it
    also owns the merge-queue read/write itself (``queue_items`` defaults to
    :func:`coord.merge_queue.load_queue`, saved back at the end) since the
    scoped/full distinction is a property of the queue entry, not the board.
    It also mirrors that function's two review-flood-incident (2026-06-08)
    safety mechanisms — the ``reviews.flood_threshold`` surge gate and the
    ``reviews.max_auto_dispatch_per_pass`` per-pass cap — so a batch of
    conflict-fix/ci-fix/fix-round legs completing together can't fire an
    unbounded burst of metered ``claude -p`` reviews in a single pass.

    An entry is eligible when: it's ``PENDING`` and review-gated
    (:func:`coord.merge_queue.requires_review`); it does NOT already have an
    approved review (:func:`coord.merge_queue.has_approved_review` — a
    content-identical rebase already carries the approval forward and needs
    nothing further);
    :func:`coord.merge_queue.find_scoped_review_candidate` finds a prior
    `approve`d review voided ONLY by a content-changing rebase; and
    :func:`coord.merge_queue.only_bounded_fix_since_review` confirms
    everything that changed since is a DONE conflict-fix, ci-fix, and/or
    fix-round leg — no other, unattributable/unfinished work intervened.
    Entries failing any of these are left untouched for the existing
    full-review paths to handle. A dedupe check skips entries where a
    review dispatched after the prior approval is already in flight or
    completed, so a slow reconcile loop can't fire two scoped reviews for
    the same voided approval.

    #3917/#3935: even when ``has_approved_review``'s own #1475 SHA-match
    fast path says "approved" (the branch itself hasn't moved), a LIVE
    :class:`~coord.entry_truth.EntryTruth` read (via :func:`_live_review_stale`)
    may still find it #3948-stale — the BASE moved under the unmoving branch,
    so the approval no longer covers the diff against the current base.
    That case dispatches a scoped review too, around the approving review
    itself, bypassing ``only_bounded_fix_since_review`` (inapplicable: no new
    commit landed on the branch to attribute the delta to). *gh_ops*
    (defaults to :mod:`coord.github_ops`) is the live backend this check
    reads through; inject a stub in tests.

    #3161: for each dispatched entry, runs the #2192 test-coverage nudge
    (via :func:`dispatch_scoped_review`'s ``check_test_coverage``) exactly
    when :func:`coord.merge_queue.intervening_work_since_review` found a
    ci-fix/fix-round leg contributing to the delta — a pure conflict-fix
    rebase (content-preserving; its full-PR review already ran the nudge
    once) keeps the nudge off, matching #1476's original behaviour.

    Returns the dispatched review Assignments (already on ``board.active``).
    """
    import os

    from coord import merge_queue as mq  # noqa: PLC0415

    if not config.reviews.enabled or not config.reviews.auto_dispatch:
        return []

    items = queue_items if queue_items is not None else mq.load_queue()
    _get_sha = branch_sha_fetcher or github_ops.get_branch_sha
    _get_branch_patch_id = branch_patch_id_fetcher or github_ops.get_branch_patch_id
    _entry_truth_gh_ops = gh_ops if gh_ops is not None else github_ops

    eligible: list[tuple] = []  # (entry, prior_review, run_test_coverage_nudge, is_base_move)
    mutated = False
    for entry in items:
        if entry.state != mq.PENDING:
            continue
        if not mq.requires_review(entry, config):
            continue

        if entry.branch_head_sha is None:
            try:
                entry.branch_head_sha = _get_sha(entry.repo_github, entry.branch)
                mutated = True
            except Exception:  # noqa: BLE001 — fail-safe: leave unset
                pass
        if entry.branch_patch_id is None:
            try:
                entry.branch_patch_id = _get_branch_patch_id(
                    entry.repo_github, entry.target_branch, entry.branch
                )
                mutated = True
            except Exception:  # noqa: BLE001
                pass

        repo_cfg = config.repo(entry.repo_name)
        ancillary_files = repo_cfg.ancillary_files if repo_cfg else None

        approval_scan = mq.scan_approved_reviews(
            entry,
            board,
            ancillary_files=ancillary_files,
            ancillary_gh_ops=github_ops,
        )
        if approval_scan.approved:
            # #3917/#3935: the #1475 SHA-match fast path above accepted this
            # approval outright, without ever comparing patch-ids. Ask
            # EntryTruth whether it's #3948-stale (the base moved under an
            # unmoving branch) before trusting that at face value — a live
            # answer, not a second, independently-derived freshness check.
            review_stale, review_stale_reason = _live_review_stale(
                board, config, entry.repo_name, entry.issue_number,
                gh_ops=_entry_truth_gh_ops,
            )
            if not review_stale:
                continue  # not stale, or a content-identical/ancillary-only/context-only rebase covers it (#1475/#3707/#3749)
            prior_review = approval_scan.review_assignment
            if prior_review is None:
                continue
            # The branch itself carries no new commit — only the base moved
            # under it — so `only_bounded_fix_since_review` (which answers
            # "is the delta explained by a bounded leg") does not apply here
            # and nothing intervened for the #2192 nudge to key off of.
            run_test_coverage_nudge = False
            is_base_move = True
            log.info(
                "[review] scoped re-review (#3917): %s (%s #%s) — %s",
                prior_review.assignment_id, entry.repo_name,
                entry.issue_number, review_stale_reason,
            )
        else:
            prior_review = mq.find_scoped_review_candidate(
                entry,
                board,
                ancillary_files=ancillary_files,
                ancillary_gh_ops=github_ops,
                verdicts=("approve", "request-changes"),
            )
            if prior_review is None:
                continue  # no scoped candidate — needs a full review, not this path

            # #4153: a delta confined to declared integration_surfaces paths
            # and only lowering numeric literals is auto-reaffirmed straight
            # away — it never needed `only_bounded_fix_since_review`'s
            # attribution guardrail at all, since the content check itself
            # is the safety proof.
            if maybe_auto_reaffirm_surface_only_lowering(
                entry, prior_review, config, gh_ops=github_ops,
            ):
                continue

            if not mq.only_bounded_fix_since_review(entry, board, prior_review):
                continue  # guardrail: another commit intervened — full review required

            # #4383: Test precedes Review — a bounded fix leg being DONE
            # doesn't mean its own Test verdict has landed yet. Hold the
            # scoped dispatch exactly as the full-review paths already do.
            if not _intervening_legs_pass_test_gate(entry, board, prior_review, config):
                continue

            # #3161: run the #2192 nudge only when a ci-fix/fix-round leg
            # (not just a conflict-fix) contributed to this delta — see
            # `dispatch_scoped_review`'s `check_test_coverage` docstring.
            run_test_coverage_nudge = bool(
                mq.intervening_work_since_review(entry, board, prior_review)
            )
            is_base_move = False

        pool = list(board.active) + list(board.completed)
        already_handled = any(
            a.type == "review"
            and a.review_of_assignment_id == prior_review.review_of_assignment_id
            and a.assignment_id != prior_review.assignment_id
            and (a.dispatched_at or 0) > (prior_review.dispatched_at or 0)
            for a in pool
        ) or newest_leg_already_reviewed(
            board, entry.repo_name, entry.issue_number, prior_review,
        )
        if already_handled:
            continue

        eligible.append((entry, prior_review, run_test_coverage_nudge, is_base_move))

    def _persist() -> None:
        if mutated and queue_items is None:
            mq.save_queue(items)

    if not eligible:
        _persist()
        return []

    # Surge gate — same shape as dispatch_pending_reviews. A sudden surge is
    # the review-flood unmasking signature, so halt entirely and require a
    # human to clear the backlog or opt in.
    threshold = config.reviews.flood_threshold
    override = (
        config.reviews.allow_review_flood
        or os.environ.get("COORD_ALLOW_REVIEW_FLOOD") == "1"
    )
    if threshold and len(eligible) > threshold and not override:
        log.warning(
            "[review] scoped-review flood guard: %d merge-queue entries are "
            "eligible for a scoped re-review (> reviews.flood_threshold=%d). "
            "Refusing bulk dispatch to avoid a metered review flood. Clear "
            "the stale backlog, or set reviews.allow_review_flood: true (or "
            "COORD_ALLOW_REVIEW_FLOOD=1) to override.",
            len(eligible), threshold,
        )
        _persist()
        return []

    # Per-pass cap — the remainder stay PENDING and are picked up next pass.
    cap = config.reviews.max_auto_dispatch_per_pass
    # #522: one terminal-state cache for this whole pass, mirrored from
    # dispatch_pending_reviews, so a backlog of already-merged entries costs
    # one gh lookup per issue, not one per entry revisited.
    terminal_cache: dict = {}
    dispatched: list[Assignment] = []
    for entry, prior_review, run_test_coverage_nudge, is_base_move in eligible:
        if cap and len(dispatched) >= cap:
            break
        review = dispatch_scoped_review(
            entry, prior_review, board, config,
            http_client=http_client,
            now=now,
            diff_fetcher=diff_fetcher,
            branch_sha_fetcher=branch_sha_fetcher,
            patch_id_computer=patch_id_computer,
            terminal_cache=terminal_cache,
            check_test_coverage=run_test_coverage_nudge,
            is_base_move=is_base_move,
        )
        if review is not None:
            dispatched.append(review)

    _persist()
    return dispatched


def maybe_scoped_review_for_completed_fix(
    completed: Assignment,
    board: Board,
    config: Config,
    *,
    http_client: httpx.Client | None = None,
    now: float | None = None,
    diff_fetcher=None,
    branch_sha_fetcher=None,
    branch_patch_id_fetcher=None,
    patch_id_computer=None,
    terminal_cache: dict | None = None,
) -> Assignment | None:
    """#3161: before *completed* (a just-finished ci-fix or ordinary
    review-bounce fix round) gets a FULL re-review, check whether it's
    eligible for the #1476 SCOPED path instead.

    Why this has to live here, not just in
    :func:`dispatch_scoped_reviews_for_queue`: that function sweeps the
    merge queue on its own schedule, but a completed fix leg gets a review
    dispatched against it directly and immediately by two OTHER callers —
    :func:`dispatch_pending_reviews`'s bulk scan (keyed on
    ``completed.review_state``, which is unset on any freshly-completed
    row) and :func:`coord.auto_loop.run_for_fix_transition` (fired the
    moment a ``"[fix-"``-titled fix worker completes). Both call
    :func:`dispatch_review` unconditionally today; :func:`dispatch_review`
    itself atomically claims the dispatch (``claim_review_dispatch``), so
    whichever of the two runs first wins the race and the merge queue's
    scoped sweep never gets a turn — the trigger widened in
    :func:`coord.merge_queue.only_bounded_fix_since_review` would otherwise
    be dead code for exactly the two leg shapes #3161 measured as
    dominating re-review volume. Both callers now try this function FIRST
    and only fall back to :func:`dispatch_review` when it returns ``None``.

    Looks up the merge-queue entry for ``completed``'s branch
    (:func:`coord.merge_queue.load_queue`) and, when none exists yet,
    synthesizes an in-memory throwaway one — the SAME pattern ``coord
    review-reaffirm`` already uses, since nothing in this function ever
    persists ``entry`` back to the queue DB (:func:`coord.merge_queue.
    save_queue` is never called here). A real entry only exists once a
    review for this branch has ALREADY been approved
    (:func:`coord.merge_queue.enqueue_approved_work` is the only production
    enqueue path), which means the canonical "first review returns
    request-changes, a fix round answers it, re-review the delta" loop —
    the common case this function exists to scope — would otherwise never
    reach the eligibility chain below at all. Refetches the branch's live
    head SHA/patch-id (never trusts a stale queued value) and then reuses
    exactly
    :func:`dispatch_scoped_reviews_for_queue`'s own eligibility chain:
    the ``entry.state == mq.PENDING`` check,
    :func:`~coord.merge_queue.has_approved_review`,
    :func:`~coord.merge_queue.find_scoped_review_candidate`,
    :func:`~coord.merge_queue.only_bounded_fix_since_review`, and the same
    #2192 nudge decision (:func:`~coord.merge_queue.
    intervening_work_since_review` non-empty ⇒ a ci-fix/fix-round leg
    contributed ⇒ run the nudge).

    **Dedupe/anti-double-dispatch (review follow-up on #3161).** Unlike
    every other review-dispatch entry point in this module, this function
    originally had none of the three mechanisms the others carry
    (:func:`dispatch_review`'s atomic ``claim_review_dispatch`` +
    ``has_active_followup``, :func:`dispatch_scoped_reviews_for_queue`'s
    ``already_handled`` board scan) — it re-derived eligibility purely from
    ``has_approved_review``/``find_scoped_review_candidate``, both of which
    only see reviews with ``review_verdict == "approve"``, so a review
    dispatched moments ago (verdict still ``None``) was invisible to it.
    Within a single ``coord notify`` pass this was a real, not hypothetical,
    race: :func:`dispatch_pending_reviews`'s bulk scan and
    :func:`coord.auto_loop.run_for_fix_transition` can both reach this
    function for the identical ``completed.assignment_id`` before either has
    a terminal-verdict review to show for it. Two defenses now close that:

    1. **In-flight scan.** Right before dispatching, scans ``board`` (active
       + completed) for a ``type="review"`` row that already shares the
       *same* ``review_of_assignment_id`` this call is about to reuse
       (``prior_review.review_of_assignment_id`` — what
       :func:`dispatch_scoped_review` sets on its output, so this is the
       identical delta) and was dispatched more recently than
       *prior_review* itself — mirroring :func:`dispatch_scoped_reviews_
       for_queue`'s own ``already_handled`` check. A hit means the other
       caller already dispatched a scoped review for this exact voided
       approval this pass; back off instead of dispatching a second one.
    2. **Atomic claim.** Takes :func:`coord.state.claim_review_dispatch`
       (after the cheap :func:`coord.claim.has_active_followup` fast path),
       keyed on ``completed.assignment_id`` — the SAME key
       :func:`dispatch_review` claims for the same ``completed``, so this
       function and a concurrent ``dispatch_review(completed, ...)``
       fallback call serialize against each other. Unlike
       :func:`dispatch_review`'s claim, which stays held until the
       dispatched review's own terminal-status write releases it, this one
       is released on every exit from this function — including a
       successful dispatch. It has to be: the scoped review this function
       dispatches carries ``prior_review.review_of_assignment_id``, not
       ``completed.assignment_id``, as its own ``review_of_assignment_id``,
       so the terminal-status release hook (keyed on that field) would never
       find a match and the claim would be stranded forever if left held.
       This claim's job is therefore narrower than ``dispatch_review``'s —
       it only closes the split-second TOCTOU window between reading
       ``board`` and persisting the dispatch (the #3113 scenario), not the
       whole in-flight lifetime. Covering that gap is
       ``completed.review_state``: every caller sets it to ``"dispatched"``
       immediately after either this function or ``dispatch_review`` returns
       non-``None``, and both callers now check it — via
       :func:`dispatch_pending_reviews`'s own ``eligible`` filter, and via
       :func:`coord.auto_loop.run_for_fix_transition`'s explicit
       ``fix.review_state`` guard (added alongside this) — before ever
       reaching this function again for the same completed fix leg.

    Returns ``None`` (caller falls back to a full review) whenever: no
    branch is recorded, no repo config, a review dispatch is already
    claimed/in flight for ``completed``, no matching queue entry, the queue
    entry isn't ``PENDING``, the branch's current SHA/patch-id can't be
    resolved, an approved review already covers the current head, no scoped
    candidate exists, the eligibility chain declines, or an equivalent
    scoped review is already in flight for the same delta — the same
    fail-closed posture as every other guard in this module.
    """
    if not completed.branch:
        return None
    repo = config.repo(completed.repo_name)
    if repo is None:
        return None

    from coord import merge_queue as mq  # noqa: PLC0415
    from coord.claim import has_active_followup  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        claim_review_dispatch,
        release_review_dispatch_claim,
    )

    # #3161 review follow-up (dedupe mechanism 2 — see docstring). Same claim
    # key `dispatch_review` uses for `completed`, taken before any of the
    # eligibility chain below runs.
    if has_active_followup(
        board, of_assignment_id=completed.assignment_id, assignment_type="review"
    ):
        return None
    if not claim_review_dispatch(completed.assignment_id):
        return None
    _claim_held = True

    def _release_claim() -> None:
        nonlocal _claim_held
        if _claim_held:
            release_review_dispatch_claim(completed.assignment_id)
            _claim_held = False

    try:
        items = mq.load_queue()
        entry = next(
            (
                e for e in items
                if e.repo_github == repo.github and e.branch == completed.branch
            ),
            None,
        )
        if entry is None:
            # No live queue entry (the common case on the request-changes →
            # fix → re-review loop — see docstring). Synthesize a throwaway
            # one, exactly as `coord review-reaffirm` does: every field the
            # eligibility chain below reads is populated here or refetched
            # from GitHub a few lines down, and `state` defaults to
            # `mq.PENDING`, so the entry behaves identically to a real one
            # for the rest of this function without ever being written to
            # the queue DB.
            entry = mq.QueuedMerge(
                assignment_id=completed.assignment_id,
                repo_name=completed.repo_name,
                repo_github=repo.github,
                branch=completed.branch,
                target_branch=repo.default_branch,
                issue_number=completed.issue_number,
                issue_title=completed.issue_title or "",
            )

        # #3161 review follow-up (non-blocking finding): parity with
        # `dispatch_scoped_reviews_for_queue`'s own eligibility loop, which
        # requires `entry.state == mq.PENDING` before considering an entry
        # at all. A queue entry sitting in CONFLICT/MERGING/HUMAN_REQUIRED
        # at the moment a same-branch fix leg completes elsewhere isn't safe
        # to scope a review dispatch around.
        if entry.state != mq.PENDING:
            return None

        _get_sha = branch_sha_fetcher or github_ops.get_branch_sha
        _get_patch_id = branch_patch_id_fetcher or github_ops.get_branch_patch_id
        try:
            entry.branch_head_sha = _get_sha(entry.repo_github, entry.branch)
        except Exception:  # noqa: BLE001 — fail-safe: unresolvable head → no scope
            return None
        if entry.branch_head_sha is None:
            return None
        try:
            entry.branch_patch_id = _get_patch_id(
                entry.repo_github, entry.target_branch, entry.branch
            )
        except Exception:  # noqa: BLE001
            return None
        if entry.branch_patch_id is None:
            return None

        ancillary_files = repo.ancillary_files
        if mq.has_approved_review(
            entry,
            board,
            ancillary_files=ancillary_files,
            ancillary_gh_ops=github_ops,
        ):
            return None  # nothing stale to scope a review around — or an ancillary-only/context-only delta (#3707/#3749)

        prior_review = mq.find_scoped_review_candidate(
            entry,
            board,
            ancillary_files=ancillary_files,
            ancillary_gh_ops=github_ops,
            verdicts=("approve", "request-changes"),
        )
        if prior_review is None:
            return None

        # #4153: same auto-reaffirm short-circuit as
        # `dispatch_scoped_reviews_for_queue` — a surface-only ratchet-
        # lowering delta is auto-reaffirmed instead of scoping a review
        # around it, so this caller falls back to "nothing to dispatch"
        # exactly as it would for an already-covered approval.
        if maybe_auto_reaffirm_surface_only_lowering(
            entry, prior_review, config, gh_ops=github_ops,
        ):
            return None

        if not mq.only_bounded_fix_since_review(entry, board, prior_review):
            return None

        # #4383: same Test-gate check as `dispatch_scoped_reviews_for_queue`
        # (belt-and-braces here — this function's own callers already hold
        # off until `completed`'s Test verdict lands, but a synthesized
        # throwaway `entry` can carry OTHER intervening legs this function
        # never checked on its own).
        if not _intervening_legs_pass_test_gate(entry, board, prior_review, config):
            return None

        # #3161 review follow-up (dedupe mechanism 1 — see docstring):
        # mirrors `dispatch_scoped_reviews_for_queue`'s own `already_handled`
        # scan — a review for this exact voided approval may already have
        # been dispatched by the OTHER caller earlier in this same pass.
        pool = list(board.active) + list(board.completed)
        already_handled = any(
            a.type == "review"
            and a.review_of_assignment_id == prior_review.review_of_assignment_id
            and a.assignment_id != prior_review.assignment_id
            and (a.dispatched_at or 0) > (prior_review.dispatched_at or 0)
            for a in pool
        ) or newest_leg_already_reviewed(
            board, completed.repo_name, completed.issue_number, prior_review,
        )
        if already_handled:
            return None

        run_test_coverage_nudge = bool(
            mq.intervening_work_since_review(entry, board, prior_review)
        )
        # #3310: `dispatch_scoped_review` now takes its own atomic claim, keyed
        # on the parent the review it emits will actually carry
        # (`prior_review.review_of_assignment_id`) rather than on `completed`.
        # That key is normally DIFFERENT from the one claimed above (this
        # function claims the just-finished fix leg), which is precisely why
        # this path and the merge-queue sweep never serialized against each
        # other — so let it claim. Only when the two keys coincide (a prior
        # review approved THIS very row before a later rebase voided it) must
        # we tell it not to: the claim is a conditional insert, not a
        # re-entrant lock, so a second attempt on a key we already hold would
        # return False and make it decline its own caller.
        keys_coincide = (
            prior_review.review_of_assignment_id == completed.assignment_id
        )
        result = dispatch_scoped_review(
            entry, prior_review, board, config,
            http_client=http_client,
            now=now,
            diff_fetcher=diff_fetcher,
            branch_sha_fetcher=branch_sha_fetcher,
            patch_id_computer=patch_id_computer,
            terminal_cache=terminal_cache,
            check_test_coverage=run_test_coverage_nudge,
            parent_claim_held=keys_coincide,
        )
        if result is not None and keys_coincide:
            # #3310: in this branch the review just dispatched carries
            # `completed.assignment_id` as its OWN `review_of_assignment_id`,
            # so `release_review_claim_if_row_is_review` will clear this claim
            # at terminal status — hand it off rather than releasing it a
            # split second after winning it (which would reopen exactly the
            # duplicate-dispatch window this issue is about). When the keys
            # differ, the claim below stays this function's to release: the
            # dispatched review's parent is a different id, held separately by
            # `dispatch_scoped_review` itself.
            _claim_held = False
        return result
    finally:
        _release_claim()


def _fetch_issue_body(repo_github: str, issue_number: int) -> str:
    """Best-effort fetch of the issue body for context. Empty on failure."""
    try:
        import json
        raw = github_ops._gh(
            "issue", "view", str(issue_number),
            "--repo", repo_github,
            "--json", "body",
        )
        return json.loads(raw).get("body", "") or ""
    except (RuntimeError, ValueError):
        return ""


def _fetch_issue_milestone_number(repo_github: str, issue_number: int) -> int | None:
    """Best-effort fetch of the issue's GitHub Milestone number, or ``None``
    if it has none or the fetch fails (fail-open: #934's ``resolve_base_branch``
    falls back to ``default_branch`` when the milestone is unknown, same as
    when it's genuinely absent). Delegates to ``coord.branch_model.
    fetch_issue_milestone_number`` so every call site fails open the same way.
    """
    from coord.branch_model import fetch_issue_milestone_number  # noqa: PLC0415

    return fetch_issue_milestone_number(repo_github, issue_number)


# ── Headless fix dispatch (dashboard / phone API) ────────────────────────────


def dispatch_headless_fix(
    work: Assignment,
    board: Board,
    config: "Config",
    *,
    parent_type: str = "work",
    http_client=None,
) -> Assignment | None:
    """Dispatch a headless (``claude -p``) fix worker for a stalled pipeline item.

    Called from ``POST /api/pipeline/action action=dispatch_fix`` so the phone
    can unstick a test-fail or request-changes item without attending an
    interactive terminal session.

    ``work`` must be a ``type='work'`` assignment that already has a branch.
    ``parent_type`` selects which failure to address:

    * ``"work"`` — fix a test-gate failure.  The briefing is built from
      ``work.test_reason`` (recorded via ``coord test --fail --reason``).
    * ``"review"`` — fix a request-changes review verdict.  The linked review
      assignment is located on the board and its findings are loaded via the
      multi-source chain in ``_load_review_findings`` (DB cache → local log →
      agent HTTP → GitHub message bus).

    The fix worker is dispatched with ``target_branch=work.branch`` in the
    agent payload so it adds commits to the **existing** ``issue-N-*`` branch
    rather than branching fresh off main.

    Returns the new fix ``Assignment`` (already added to ``board.active``),
    or ``None`` on failure (no capable machine, branch missing, findings
    unresolvable, or iteration limit reached).
    """
    from types import SimpleNamespace as _NS  # noqa: PLC0415

    # Deferred imports to avoid a circular-import cycle:
    # review.py is imported at module level by auto_loop.py, so we cannot
    # import auto_loop at review.py's module level.
    from coord.auto_loop import (  # noqa: PLC0415
        _build_fix_briefing,
        _dispatch_fix,
        _fix_model_for_iteration,
        _load_review_findings,
        _work_is_terminal,
        cached_issue_labels,
        last_fix_model_for_branch,
        next_fix_iteration,
    )
    from coord.state import issue_context_block  # noqa: PLC0415

    if not work.branch:
        return None

    if _work_is_terminal(work, config):
        return None

    # #3322: shared with every other fix door — the max round already spent
    # on this (repo, issue, branch), not just `work`'s own counter.
    next_iteration = next_fix_iteration(board, work)
    max_iter = config.pipeline.max_review_iterations
    if next_iteration > max_iter:
        return None

    if parent_type == "review":
        # Find the review assignment linked to this work and load its findings.
        all_assignments = list(board.active) + list(board.completed)
        review_a: Assignment | None = next(
            (
                a for a in all_assignments
                if a.review_of_assignment_id == work.assignment_id
                and a.type == "review"
            ),
            None,
        )
        if review_a is None:
            return None

        repo = config.repo(work.repo_name)
        repo_github = repo.github if repo is not None else None
        findings = _load_review_findings(
            review_a,
            None,          # no local log path on the dashboard machine
            None,          # no remote agent host — let GitHub fallback handle it
            repo_github=repo_github,
        )
        if findings is not None:
            findings_obj = findings
        else:
            # Fallback: generic pointer so the worker can still proceed.
            verdict = getattr(review_a, "review_verdict", None) or "request-changes"
            findings_obj = _NS(body=(
                f"(No structured findings were captured for review "
                f"{review_a.assignment_id}.) "
                f"The review verdict was {verdict!r}. "
                "Read the reviewer's feedback on the PR / issue comments and "
                "address every blocking item before pushing."
            ))
    else:
        # parent_type == "work": test-gate failure.
        test_story = (getattr(work, "test_reason", None) or "").strip()
        if test_story:
            findings_obj = _NS(body=(
                "The manual smoke test FAILED.  The operator reported:\n\n"
                f"> {test_story}\n\n"
                "Reproduce the failure, fix the root cause, and re-validate "
                "before pushing."
            ))
        else:
            findings_obj = _NS(body=(
                "The manual smoke test FAILED (no reason text was recorded). "
                "Pull the branch, reproduce the failure the operator hit, "
                "and fix the root cause before pushing."
            ))

    briefing = (
        issue_context_block(work.repo_name, work.issue_number)
        + _build_fix_briefing(work, findings_obj, next_iteration, max_iter)
    )
    # #3360: gate the escalation on what actually failed — a compliance nit
    # in `findings_obj.body` stays on the current rung instead of climbing.
    # The rung is the one round N-1 really dispatched at (read off the board),
    # not one replayed from the iteration counter, so the gate holds for
    # round 3+ too.
    from coord.auto_loop import _resolve_fix_provider_name  # noqa: PLC0415

    fix_issue_labels = cached_issue_labels(work.repo_name, work.issue_number)
    fix_provider_name = _resolve_fix_provider_name(work, config, fix_issue_labels)
    model = _fix_model_for_iteration(
        config, next_iteration,
        failure_text=findings_obj.body,
        issue_labels=fix_issue_labels,
        previous_model=last_fix_model_for_branch(
            board,
            repo_name=work.repo_name,
            issue_number=work.issue_number,
            branch=work.branch,
            before_iteration=next_iteration,
        ),
        provider_name=fix_provider_name,
    )
    return _dispatch_fix(
        work, briefing, board, config, next_iteration,
        model=model, http_client=http_client,
        provider_name=fix_provider_name,
    )


# ── Native tranche rows: three-way bound review (#4129 Phase 1, this slice
# #4202) ───────────────────────────────────────────────────────────────────
#
# Once `coord.merge_queue.merge_tranche_children` has pushed a clean
# integrated tree (`row.state == "done"`), #4129 names THREE independent
# review legs instead of the ordinary single review:
#
#   - "recipe"    — did the merge/integration faithfully apply what each
#                    child actually did (the coordinator's own mechanical
#                    merge, or the LLM integrator fallback, might have
#                    silently dropped or mangled a child's change);
#   - "behaviour" — does the INTEGRATED tree behave correctly end to end —
#                    the cross-child seams no single child's own
#                    structured result (#4200) ever saw, since children
#                    never reviewed each other;
#   - "gates"     — does the integrated diff still pass this repo's own
#                    CLAUDE.md/sealed-path/policy rules, the same checks
#                    an ordinary single review already runs.
#
# All three review the SAME diff (`row.base_sha` -> the integrated sha)
# through the SAME `REVIEWER_SYSTEM_PROMPT`/`REVIEW_VERDICT`/`END_REVIEW`
# contract every other review leg already uses — grading reuses the
# existing `Assignment.review_verdict`/`review_patch_id` machinery
# `coord.notify` already populates for ANY `type="review"` row, nothing
# new to parse. Dispatched as standalone raw `/assign` POSTs, mirroring
# `coord.gate_b.dispatch_gate_b_review`'s posture (reusing `type="review"`
# + `REVIEWER_SYSTEM_PROMPT` verbatim rather than inventing a new
# assignment type) for the same reason that function states: there is no
# PR yet for this diff (the PR opens LAST, once review approves — see
# `coord.merge_queue.open_tranche_closing_pr`), so `dispatch_review`'s own
# PR-centric machinery doesn't apply.
#
# Approval requires EVERY leg to come back `"approve"` AGAINST THE SAME
# integrated patch-id (`tranche_review_verdict`) — a leg whose own
# `review_patch_id` doesn't match the row's CURRENT integrated patch-id
# reads exactly like "never reviewed", never like a stale approval that
# still counts. That is what makes a scoped re-review of any fix delta
# MANDATORY: a fix lands, the integrated patch-id moves, and every leg
# bound to the old one stops counting until it (or a fresh dispatch of
# it) is re-run against the new one — `dispatch_tranche_review_legs`'s own
# *prior_verdict* briefing note is how a caller tells a leg's re-dispatch
# it's scoped to just that delta.

#: The three review legs #4129 requires for a tranche row's integrated
#: tree — see this section's own module comment for what each checks.
#: Order is deliberate (recipe before behaviour before gates) and is also
#: the round-robin order `dispatch_tranche_review_legs` assigns machines
#: in; it carries no other significance.
TRANCHE_REVIEW_FOCUSES: tuple[str, ...] = ("recipe", "behaviour", "gates")

_TRANCHE_REVIEW_FOCUS_INSTRUCTIONS: dict[str, str] = {
    "recipe": (
        "Does the integrated tree faithfully carry EVERY done child's own "
        "change through? Diff each child's own branch against the "
        "integrated tree and confirm nothing was silently dropped, "
        "reverted, or mangled by the coordinator's mechanical merge (or, "
        "if one ran, the LLM integrator fallback leg). A child's change "
        "going missing or being altered in the merge is ALWAYS blocking, "
        "even if the integrated tree otherwise looks fine."
    ),
    "behaviour": (
        "Does the INTEGRATED tree behave correctly end to end — "
        "specifically the seams BETWEEN children's changes, which no "
        "single child's own work ever exercised (children ran in "
        "parallel off the same base, with no visibility into each "
        "other). Look for a function one child added that another child "
        "needed but called differently than defined, a shared file two "
        "children both touched where the merge's resolution doesn't "
        "actually work, or a regenerated integration-surface artifact "
        "that is stale relative to what the children's sources now say."
    ),
    "gates": (
        "Does the integrated diff still pass this repo's own CLAUDE.md "
        "rules — sealed paths, coordinator-owned docs, and every other "
        "policy check an ordinary single-PR review already runs. Review "
        "this exactly as you would any other PR's diff against CLAUDE.md; "
        "nothing about this being a tranche integration changes what "
        "counts as a policy violation."
    ),
}


def tranche_review_target_for(row_id: int, focus: str) -> str:
    """The `review_target` sentinel one tranche review leg's `Assignment`
    carries (#4202) — mirrors `coord.gate_b.review_target_for`'s own
    non-numeric-sentinel shape: there is no PR to post a review to (the PR
    opens LAST — see `coord.merge_queue.open_tranche_closing_pr`), so
    `coord.notify`'s existing `int(review_target)` PR-post attempt fails
    and it falls back to posting a plain issue comment instead, same as
    Gate B's own reviews.

    Deterministic from `(row_id, focus)` alone, never stored anywhere new
    — `tranche_review_leg_assignments` below re-derives it to scan the
    board for the SAME leg, the single-source-of-truth shape every other
    `tranche_*_name` helper in this feature already uses.
    """
    return f"tranche-{row_id}-review-{focus}"


def build_tranche_review_briefing(
    row: "TrancheRow",
    focus: str,
    integrated_sha: str,
    *,
    prior_verdict: str | None = None,
) -> str:
    """Briefing text for ONE of the three bound review legs (#4202).

    Tells the reviewer this is one of three independent legs covering the
    same integrated tree, names its own narrow focus
    (`_TRANCHE_REVIEW_FOCUS_INSTRUCTIONS`), and lists every integrated
    child so the reviewer has the same "what actually merged" context
    `build_tranche_integrator_briefing` gives its own leg.

    *prior_verdict* (#4202's mandatory scoped re-review) is the PRIOR
    dispatch's own verdict for this exact focus — when it was
    `"request-changes"`, the briefing narrows to "did the fix actually
    resolve this leg's own prior findings" instead of a from-scratch
    review, same spirit as `coord.review.build_scoped_review_briefing`'s
    delta framing elsewhere. `None` (the default) is an ordinary
    from-scratch review — the common case, and every first dispatch.
    """
    if focus not in TRANCHE_REVIEW_FOCUSES:
        raise ValueError(
            f"build_tranche_review_briefing: focus {focus!r} is not one of "
            f"{TRANCHE_REVIEW_FOCUSES}"
        )
    done_children = sorted(
        (c for c in row.children if c.state == "done"), key=lambda c: c.issue_number,
    )
    children_lines = "\n".join(
        f"- #{c.issue_number} ({c.title or 'untitled'})" for c in done_children
    ) or "(none)"
    rereview_note = ""
    if prior_verdict == "request-changes":
        rereview_note = (
            "\n\nSCOPED RE-REVIEW (#4129/#4202): a PRIOR run of this exact "
            f"`{focus}` leg requested changes on this same tranche row. A "
            "fix has since landed on the integrated tree — check ONLY "
            "whether it actually resolves what you (or the prior session "
            "covering this leg) flagged before; do not re-litigate "
            "anything already approved."
        )
    return (
        f"Three-way bound review — `{focus}` leg (#4129/#4202) for tranche "
        f"row {row.id}, {row.repo_name}#{row.issue_number} "
        f"({row.issue_title}).\n\n"
        f"This PR integrates {len(done_children)} child issue(s) onto one "
        f"tree with no per-child PR or review of their own. This review, "
        f"together with its two sibling legs (the other two of "
        f"`recipe`/`behaviour`/`gates`), is the ONLY review this "
        f"integration gets. Approval requires ALL THREE legs to approve; "
        f"a `request-changes` from any one blocks the merge.\n\n"
        f"Children integrated:\n{children_lines}\n\n"
        f"Base commit: `{row.base_sha}`  \n"
        f"Integrated tree sha (already checked out): `{integrated_sha}`\n\n"
        f"Your focus for THIS leg — {focus}:\n"
        f"{_TRANCHE_REVIEW_FOCUS_INSTRUCTIONS[focus]}"
        f"{rereview_note}\n\n"
        f"Diff the base against your checkout (`git diff {row.base_sha}`) "
        f"to see exactly what this integration changed."
    )


def dispatch_tranche_review_legs(
    row: "TrancheRow",
    integrated_sha: str,
    config: Config,
    machine_names: Sequence[str],
    board: Board,
    *,
    http_client: httpx.Client | None = None,
    now: float | None = None,
    prior_verdicts: "Mapping[str, str] | None" = None,
    integrated_patch_id: str | None = None,
    focuses: "Sequence[str] | None" = None,
    diff_fetcher=None,
    patch_id_computer=None,
) -> dict:
    """Dispatch the bound review legs for *row*'s integrated tree
    (#4129/#4202) — only ever called once `row.state == "done"`.

    One leg per requested focus, round-robined across *machine_names* by
    each focus's own index in `TRANCHE_REVIEW_FOCUSES` — so a focus always
    lands on the same machine whether it is dispatched with its siblings
    or on its own.

    *focuses* narrows the dispatch to a subset of
    `TRANCHE_REVIEW_FOCUSES`; `None` (the default) dispatches all three.
    The scoped re-review of a fix delta needs this: once a fix moves the
    integrated patch-id, `tranche_review_verdict` reports the focuses
    whose binding went stale, and only those get re-dispatched — a focus
    whose own leg is still in flight against the CURRENT patch-id must
    not be dispatched a second time. `ok` then reports only the requested
    focuses, so an unrequested one never reads as a failure.

    Each leg is a standalone raw `/assign` POST
    (mirrors `coord.gate_b.dispatch_gate_b_review`'s posture — see this
    section's own module comment for why `dispatch_review`'s PR-centric
    machinery doesn't apply here), appending a `type="review"` `Assignment`
    to `board.active` and recording it via
    `coord.state.record_dispatched_assignment` on success.

    *prior_verdicts* (#4202's mandatory scoped re-review) is an optional
    `{focus: verdict}` map — the caller's own record of each focus's most
    recent verdict (e.g. from `tranche_review_verdict`'s own `blocking`
    list) — threaded into `build_tranche_review_briefing`'s *prior_verdict*
    so a leg being RE-dispatched after a fix gets the scoped framing
    instead of a from-scratch review. Absent entirely for a row's first
    dispatch.

    *integrated_patch_id* is what makes the "bound to the integrated
    patch-id" requirement reachable: every leg's `Assignment` gets
    `review_head_sha=integrated_sha` and `review_patch_id=
    integrated_patch_id` stamped on it at dispatch time, so a later
    `tranche_review_verdict(..., integrated_patch_id=...)` call can
    actually compare a leg's own patch-id against the row's CURRENT one.
    When not given explicitly, this computes it itself via
    `tranche_integrated_patch_id(row, integrated_sha, config,
    diff_fetcher=diff_fetcher, patch_id_computer=patch_id_computer)` —
    *diff_fetcher*/*patch_id_computer* are forwarded to that call only,
    and ignored once *integrated_patch_id* is given directly.

    Never raises on a single leg's dispatch failure — each focus fails
    independently, mirroring `dispatch_tranche_row_children`'s per-child
    posture, so one agent rejecting a POST doesn't strand the other two
    legs undispatched. Returns ``{"ok": bool, "legs": {focus: {...}}}``:
    ``ok`` is `True` only when EVERY REQUESTED focus's own leg dispatched
    successfully; each `legs[focus]` is ``{"ok": True, "assignment_id":
    ..., "machine_name": ...}`` or ``{"ok": False, "error": ...}``.

    Raises ValueError if *machine_names* is empty, if *row.id* is None, or
    if *focuses* names anything outside `TRANCHE_REVIEW_FOCUSES` or is
    given as an empty sequence — there is nowhere to route the legs to, no
    stable sentinel (`tranche_review_target_for`) to dispatch them under,
    or no focus to review. An empty *focuses* must never read as "all
    three dispatched fine": `ok` over an empty `legs` map would be
    vacuously `True`.
    """
    if not machine_names:
        raise ValueError("dispatch_tranche_review_legs: machine_names is empty")
    if row.id is None:
        raise ValueError(
            "dispatch_tranche_review_legs: row.id is None — save the row "
            "(coord.state.save_tranche_row) before dispatching its review legs"
        )
    if focuses is None:
        requested = list(TRANCHE_REVIEW_FOCUSES)
    else:
        requested = list(focuses)
        if not requested:
            raise ValueError(
                "dispatch_tranche_review_legs: focuses is empty — pass None "
                "for all of TRANCHE_REVIEW_FOCUSES, never an empty sequence"
            )
        unknown = [f for f in requested if f not in TRANCHE_REVIEW_FOCUSES]
        if unknown:
            raise ValueError(
                f"dispatch_tranche_review_legs: unknown focus(es) {unknown!r} "
                f"— must be among {list(TRANCHE_REVIEW_FOCUSES)!r}"
            )
    if integrated_patch_id is None:
        integrated_patch_id = tranche_integrated_patch_id(
            row, integrated_sha, config,
            diff_fetcher=diff_fetcher, patch_id_computer=patch_id_computer,
        )
    repo_cfg = config.repo(row.repo_name)
    if repo_cfg is None:
        raise ValueError(
            f"dispatch_tranche_review_legs: repo {row.repo_name!r} is not configured"
        )

    from coord.agent import FAILED as AGENT_ASSIGNMENT_FAILED  # noqa: PLC0415
    from coord.merge_queue import tranche_integration_branch_name  # noqa: PLC0415

    target_branch = tranche_integration_branch_name(row)
    client = http_client or httpx
    legs: dict[str, dict] = {}

    for focus in requested:
        machine_name = machine_names[
            TRANCHE_REVIEW_FOCUSES.index(focus) % len(machine_names)
        ]
        machine = next((m for m in config.machines if m.name == machine_name), None)
        if machine is None:
            legs[focus] = {"ok": False, "error": f"unknown machine {machine_name!r}"}
            continue
        repo_path = machine.repo_path(row.repo_name)
        if repo_path is None:
            legs[focus] = {
                "ok": False,
                "error": (
                    f"machine {machine_name!r} has no repo_path for "
                    f"{row.repo_name!r}"
                ),
            }
            continue

        review_target = tranche_review_target_for(row.id, focus)
        prior_verdict = (prior_verdicts or {}).get(focus)
        briefing = build_tranche_review_briefing(
            row, focus, integrated_sha, prior_verdict=prior_verdict,
        )
        payload = {
            "repo_name": row.repo_name,
            "repo_path": repo_path,
            "issue_number": row.issue_number,
            "issue_title": f"[review:{focus}] {row.issue_title}",
            "briefing": briefing,
            "files_allowed": [],
            "files_forbidden": [],
            "pull_repos": [],
            "type": "review",
            "model": config.models.default,
            "system_prompt": REVIEWER_SYSTEM_PROMPT,
            "review_target": review_target,
            "branch": target_branch,
        }
        url = f"http://{machine.host}:{AGENT_PORT}/assign"
        try:
            resp = client.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
            resp.raise_for_status()
            agent_response = resp.json()
        except (httpx.HTTPError, httpx.TimeoutException) as exc:
            legs[focus] = {
                "ok": False,
                "error": f"agent {machine_name!r} rejected dispatch: {exc}",
            }
            continue

        if not isinstance(agent_response, dict) or not agent_response.get("id"):
            legs[focus] = {
                "ok": False,
                "error": f"dispatch response carried no assignment id: {agent_response!r}",
            }
            continue
        if agent_response.get("status") == AGENT_ASSIGNMENT_FAILED:
            legs[focus] = {
                "ok": False,
                "error": (
                    "agent reported dispatch failure: "
                    f"{agent_response.get('error') or 'unknown error'}"
                ),
            }
            continue

        assignment_id = agent_response["id"]
        assignment = Assignment(
            machine_name=machine_name,
            repo_name=row.repo_name,
            issue_number=row.issue_number,
            issue_title=f"[review:{focus}] {row.issue_title}",
            files_allowed=[],
            files_forbidden=[],
            briefing=briefing,
            assignment_id=assignment_id,
            status="running",
            branch=target_branch,
            dispatched_at=now if now is not None else time.time(),
            type="review",
            review_target=review_target,
            model=config.models.default,
            review_head_sha=integrated_sha,
            review_patch_id=integrated_patch_id,
        )
        board.active.append(assignment)

        from coord.state import record_dispatched_assignment  # noqa: PLC0415

        record_dispatched_assignment(assignment=assignment, repo_github=repo_cfg.github)

        legs[focus] = {
            "ok": True, "assignment_id": assignment_id, "machine_name": machine_name,
        }

    return {"ok": all(leg.get("ok") for leg in legs.values()), "legs": legs}


def tranche_review_leg_assignments(
    board: Board, row: "TrancheRow",
) -> dict[str, Assignment | None]:
    """The most recently dispatched review `Assignment` for each of
    `TRANCHE_REVIEW_FOCUSES` on *row*, scanned off *board* (#4202).

    Mirrors `coord.gate_b.latest_gate_b_verdict`'s "scan both completed and
    active, pick the most recently DISPATCHED one" shape — a re-dispatch
    after a request-changes reuses the SAME `tranche_review_target_for`
    sentinel, so the newest one is always the authoritative leg. `None`
    for a focus never dispatched.
    """
    pool = list(board.completed) + list(board.active)
    result: dict[str, Assignment | None] = {}
    for focus in TRANCHE_REVIEW_FOCUSES:
        target = tranche_review_target_for(row.id, focus) if row.id is not None else None
        matches = [
            a for a in pool
            if a.type == "review" and a.repo_name == row.repo_name
            and target is not None and a.review_target == target
        ]
        matches.sort(key=lambda a: a.dispatched_at or 0.0)
        result[focus] = matches[-1] if matches else None
    return result


def tranche_review_verdict(
    legs: "Mapping[str, Assignment | None]",
    *,
    integrated_patch_id: str | None = None,
) -> dict:
    """Aggregate the three bound review legs into ONE tranche-level
    approval decision (#4129/#4202).

    `approved` is `True` only when EVERY name in `TRANCHE_REVIEW_FOCUSES`
    has a leg in *legs* with a non-`None` `review_verdict` of `"approve"`
    — a focus missing entirely, or whose leg hasn't finished yet, reads
    exactly like one that explicitly requested changes, never as
    vacuously approved (#2096, "a gate must be able to fail": a tranche
    row that never got a `"gates"` leg dispatched at all must never look
    indistinguishable from one all three legs actually approved).

    *integrated_patch_id*, when given, enforces the "bound to the
    integrated patch-id" requirement directly: a leg whose own
    `review_patch_id` does not match it — INCLUDING a leg whose
    `review_patch_id` is `None` (a leg dispatched before a caller started
    stamping it, or one whose own patch-id computation failed) — is
    treated as `pending`, needing a fresh (or scoped) dispatch,
    REGARDLESS of what verdict it already carries. A missing
    `review_patch_id` is never read as "binding satisfied" — that would
    make this check unreachable for every leg a real dispatch failed to
    stamp. This is what makes a scoped re-review of a fix delta mandatory
    rather than advisory: an `"approve"` against a patch-id the row has
    since moved past, or against no recorded patch-id at all, simply does
    not count. `None` (the default) skips this check entirely — the
    caller's own job when it has no reliable integrated-sha diff to
    fingerprint yet.

    Returns `{"approved": bool, "pending": (...), "blocking": (...)}` —
    `pending` names focuses with no (current) verdict yet; `blocking`
    names focuses whose CURRENT verdict is a `"request-changes"`. Both
    are empty tuples iff `approved` is `True`.
    """
    pending: list[str] = []
    blocking: list[str] = []
    for focus in TRANCHE_REVIEW_FOCUSES:
        leg = legs.get(focus)
        if leg is None or leg.review_verdict is None:
            pending.append(focus)
            continue
        if integrated_patch_id is not None and leg.review_patch_id != integrated_patch_id:
            pending.append(focus)
            continue
        if leg.review_verdict != "approve":
            blocking.append(focus)
    return {
        "approved": not pending and not blocking,
        "pending": tuple(pending),
        "blocking": tuple(blocking),
    }


def tranche_integrated_patch_id(
    row: "TrancheRow",
    integrated_sha: str,
    config: Config,
    *,
    diff_fetcher=None,
    patch_id_computer=None,
) -> str | None:
    """Fingerprint the diff `row.base_sha` -> *integrated_sha* (#4202) —
    the patch-id `tranche_review_verdict`'s *integrated_patch_id* binds
    every review leg's own approval to.

    Reuses the exact same two primitives `dispatch_review` already uses
    for its own no-PR-yet branch (#1475/#1484): *diff_fetcher* defaults to
    `coord.github_ops.get_compare_diff` (a real `gh api .../compare` call;
    inject a stub in tests), *patch_id_computer* to
    `coord.github_ops.compute_patch_id` (a pure, no-network `git patch-id
    --stable`). There is no PR for a tranche integration branch at review
    time — the PR opens LAST, see `coord.merge_queue.
    open_tranche_closing_pr` — so this always takes that branch rather
    than `dispatch_review`'s PR-diff one.

    Returns `None` (fail-safe, never raises) when either the diff fetch or
    the fingerprint computation fails — `tranche_review_verdict` already
    treats a `None` *integrated_patch_id* as "skip the binding check
    entirely", the same fail-open posture `dispatch_review` itself applies
    to a missing `review_patch_id`.
    """
    _diff_fetcher = diff_fetcher or github_ops.get_compare_diff
    _patch_id_computer = patch_id_computer or github_ops.compute_patch_id
    repo_cfg = config.repo(row.repo_name)
    if repo_cfg is None:
        return None
    try:
        diff_text = _diff_fetcher(repo_cfg.github, row.base_sha, integrated_sha)
    except Exception:  # noqa: BLE001 — fail-safe: missing diff is not blocking
        return None
    if not diff_text:
        return None
    try:
        return _patch_id_computer(diff_text)
    except Exception:  # noqa: BLE001 — fail-safe: missing patch-id is not blocking
        return None
