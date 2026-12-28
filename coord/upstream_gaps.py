"""Cross-repo gaps auto-filed from a ``BLOCKED_ON_UPSTREAM`` marker (#3676).

When a worker in one repo (say vimcode) hits a capability missing from a repo
it consumes (say quadraui), the old convention was to draft the upstream
issue as prose in a tracking doc (vimcode's ``docs/PENDING_QUADRAUI_ISSUES.md``
grew to 3,200 lines / 45 entries) and have a human file it later — and
reviewers came to REQUIRE that draft, so every gap cost a fix round of prose
plus a manual filing.

Now the worker emits a structured marker in its final message instead::

    BLOCKED_ON_UPSTREAM: quadraui: Expose per-pane scroll offsets
    vimcode's minimap needs the f32 scroll offset of a pane; today only the
    integer line index is public.

and the coordinator (:func:`process_upstream_gaps`, called from
:func:`coord.notify.post_transition` when a work-like leg finishes):

1. files the upstream issue through the issue-tracker seam
   (:func:`coord.state.create_issue` — daemon-routed, never a ``gh``
   shell-out of its own),
2. links the two: a pinned ``issue_context`` entry on the downstream issue
   (so every later worker/reviewer on it reads "blocked on quadraui#N" first)
   plus a comment on the downstream issue, and
3. blocks the downstream drive-queue row on it by adding an ``after=`` edge
   (the existing drive-queue ``after=`` mechanism, cross-repo keys and all —
   an open, unqueued upstream issue defers the dependent with "waiting on
   quadraui#N (open, not queued)", and its landing satisfies the edge).
   The row is usually ``running`` at this point (the work leg just ended
   mid-drive), and the tick reads ``after=`` only for ``waiting`` rows, so an
   in-flight row is taken out of flight first — its drive stopped and the
   row returned to ``waiting`` with the edge (see :func:`_block_queue_row`).

Parsing is tolerant (:func:`parse_upstream_markers`): several markers per
message, markdown decoration around the marker (bold, backticks, list
bullets, block quotes, code fences). Filing is idempotent: each gap gets a
deterministic key from (upstream repo, normalised title), stored in the
pinned context entry, and a gap whose key is already recorded on the
downstream issue is never filed again — re-reading the same final message
(a replayed transition, a manual re-run) files nothing new.

Before filing, :func:`_verify_gap` checks the worker's claim against the
upstream repo itself (#3930): the quadraui#2256 incident filed and chained a
dependency for primitives (``RowAlign``, ``FormSpacing::padding``) that
already existed on quadraui's ``develop`` — three work legs were then spent
confirming the gap wasn't real before anyone looked upstream. The check is
cheap and mechanical, never a judgement call: every inline-code symbol
(`` `Foo::bar` ``) named in the marker's title/body is ``git grep``'d against
the upstream repo's own fetched ``default_branch`` (see :func:`_verify_symbols`
— no local checkout step beyond the fetch; ``git grep <ref>`` reads the tree
object directly). If every named symbol is already there, nothing is filed,
no ``after=`` edge is added, and a comment naming the symbols and where they
were found goes on the downstream issue instead. A marker naming no checkable
symbols, or one the check itself couldn't run (no local checkout, a dead
fetch), still files as before — a tool failure must never silently swallow a
real gap — but the filed issue carries a note that it was not verified, and
(#3977) it is filed WITHOUT being auto-queued as a drive-queue root: a
worker is never spent on a gap taken on the reporting worker's word alone,
until a coordinator confirms it and queues it by hand.

#3977 widens and hardens the above three ways, after a single vimcode#2114
assignment chained THREE duplicate quadraui issues (#2325/#2326/#2328), all
for work already on quadraui's ``develop``, unreleased:

1. Found-on-``default_branch`` is "unreleased", not "missing" —
   :func:`_verify_gap`'s detail says so explicitly, and :func:`_file_one`
   parks the downstream row (:func:`_park_queue_row`) rather than leaving it
   to loop: there is no release-qualified ``after=`` edge yet (that's
   coord#3927), so a human notices the release and resumes it by hand.
2. Symbol extraction (:func:`_strip_symbol_decor`) strips a leading file
   path (``a/b.rs::X`` -> ``X``) and a non-empty trailing call/tuple arg
   list (``X(Y)`` -> ``X``) before matching — the exact spans #2325/#2326
   actually wrote.
3. Dedup is per DOWNSTREAM issue, not per :func:`gap_key`:
   :func:`_latest_filed_gap_for_downstream` finds any earlier gap this
   downstream issue already carries for the same upstream repo (whatever
   its title) and blocks on it if still open, or parks for a coordinator if
   it closed within :data:`_DEDUP_RECENT_CLOSE_DAYS`.

#4346 covers the mirror case, AFTER filing: the auto-filed upstream issue
itself gets worked and closes (its PR merged) without a release ever
shipping — quadraui closes an issue the moment its PR merges to ``develop``,
long before the next tagged release. The queue's own ``facts.landed``
auto-resume (#2362) reads that close alone as "the dependency is satisfied"
for ANY ``after=`` edge, which is exactly as wrong here as a pre-filing
"already on default_branch" reading would be. :func:`is_upstream_gap_prereq`
(below) tells :func:`coord.drive_queue.is_release_gated_upstream_gap` that
this particular edge is a package dependency, not an ordinary same-fleet
one, so ``_resolve_prereqs`` blocks instead of resuming the dependent the
moment *dep* would otherwise read as landed. An edge added any other way
(chained by hand, or by an epic) is gated through the downstream repo's
configured ``release_dependencies`` instead. Same coord#3927 gap as item 1
above — there is still no automatic "did a release actually ship" check —
so a human confirms the release and clears the block by hand, same as any
other terminal ``after=`` cause: ``coord drive-queue remove`` + ``add``
without the stale edge.

An unverified filing (no checkable symbols, or the check couldn't run) is
filed and still blocks the downstream row (the dependency is real either
way, confirmed or not) but is never auto-queued as a drive-queue root — the
filed issue carries :data:`coord.board_doctor.STRANDED_PREREQ_OPT_OUT_LABEL`
so that sweep won't queue it either, and its own ledger entry carries
:data:`_UNVERIFIED_FILED_MARK`. A worker is never spent on a gap taken on
the reporting worker's word alone until a coordinator confirms it and
queues it by hand — across a replay or a cross-title dedup match too:
:func:`_reassert_block_and_queue` re-reads whether the matched filing was
unverified from that same ledger entry before deciding whether to re-queue
it, rather than re-deriving (and getting wrong) a fact only the original
filing ever determined.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import subprocess
import tempfile
import textwrap
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

if TYPE_CHECKING:  # pragma: no cover
    from coord.config import Config
    from coord.models import Repo

log = logging.getLogger(__name__)

__all__ = [
    "UPSTREAM_GAP_MARKER",
    "UPSTREAM_GAP_SOURCE",
    "PendingGapVerification",
    "UpstreamGap",
    "UpstreamGapOutcome",
    "confirm_pending_gap",
    "final_message_from_log_text",
    "gap_key",
    "is_upstream_gap_prereq",
    "parse_upstream_markers",
    "pending_gap_verification_candidates",
    "process_upstream_gaps",
    "queue_prereq",
    "refute_pending_gap",
    "run_pending_gap_verify_sweep",
    "verify_pending_gap",
]

UPSTREAM_GAP_MARKER = "BLOCKED_ON_UPSTREAM"
# `issue_context.source` of the pinned "blocked on upstream" entry — also the
# idempotency ledger (see `_already_filed`).
UPSTREAM_GAP_SOURCE = "upstream-gap"

MAX_GAP_BODY_LINES = 30
MAX_GAP_BODY_CHARS = 4000
MAX_TITLE_CHARS = 200

_DECOR = "*_~ \t"  # backticks: see `_strip_decor`
# Leading list bullet / numbered item / block-quote marks before a marker.
_LINE_PREFIX_RE = re.compile(r"^\s*(?:>\s*)*(?:(?:[-*+]|\d+[.)])\s+)?")
_MARKER_RE = re.compile(
    r"^[*_`~\s]*" + UPSTREAM_GAP_MARKER + r"[*_`~\s]*:(?P<rest>.*)$"
)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s")
# Other machine-read markers a worker's final message carries — each one ends
# a gap body rather than being swallowed into the upstream issue.
_STOP_PREFIXES = (
    "END_" + UPSTREAM_GAP_MARKER,
    "SMOKE_TESTS",
    "END_SMOKE_TESTS",
    "ISSUE_RESOLUTION:",
    "CONTINUATION:",
    "STATUS:",
    "STUCK:",
    "REVIEW_VERDICT:",
)


@dataclass(frozen=True)
class UpstreamGap:
    """One parsed ``BLOCKED_ON_UPSTREAM`` marker."""

    repo: str  # as written by the worker: a coord repo name or owner/name slug
    title: str
    body: str = ""

    @property
    def key(self) -> str:
        return gap_key(self.repo, self.title)


@dataclass
class UpstreamGapOutcome:
    """What :func:`process_upstream_gaps` did with one gap."""

    gap: UpstreamGap
    # "filed" | "already-filed" | "deduped" | "not-a-gap" | "unknown-repo" | "error"
    # "not-a-gap" (#3930): every symbol the marker named was confirmed, by a
    # cheap mechanical check against the upstream repo's own fetched default
    # branch, to already exist there (unreleased, #3977) — nothing filed, no
    # `after=` edge added, a comment naming the symbols posted on the
    # downstream issue instead, and the downstream row parked (see `parked`).
    # "deduped" (#3977): a DIFFERENT gap_key/title on the same downstream
    # issue already matched an earlier filed gap for the same upstream repo
    # — not filed again, either blocked on the still-open earlier one or
    # (if it closed recently) parked for a coordinator to confirm.
    status: str
    upstream_repo: str | None = None
    number: int | None = None
    url: str | None = None
    queued_after: bool = False
    # True when THIS call enqueued the upstream issue as a fresh drive-queue
    # root (so it actually gets worked). False if it was already queued, or
    # the enqueue failed (see notes), or (#3977) the gap was filed but left
    # unverified — an unverified filing is never auto-queued, so a worker is
    # never spent on a gap taken on the reporting worker's word alone.
    # Distinct from ``queued_after``, which is about holding the DOWNSTREAM
    # row.
    upstream_queued: bool = False
    # True when THIS call parked the DOWNSTREAM row directly (#3977): no
    # upstream issue to add an `after=` edge for (the "not-a-gap, unreleased"
    # and "deduped, recently closed" paths), so the row is held by a literal
    # state change instead of a queue edge.
    parked: bool = False
    detail: str = ""
    notes: list[str] = field(default_factory=list)


# ── parsing ──────────────────────────────────────────────────────────────────


def _strip_decor(text: str) -> str:
    """Strip markdown emphasis wrapped around *text*.

    ``*``/``_``/``~`` runs are stripped from both ends. A backtick is only
    stripped from an end while the string's backticks are unbalanced, so a
    title ending in an inline code span (``Expose `foo()` ``) keeps its
    closing backtick while a marker wrapped whole in one code span loses
    both of its own.
    """
    text = (text or "").strip()
    while True:
        before = text
        text = text.strip(_DECOR)
        if text.count("`") % 2 == 1:
            if text.startswith("`"):
                text = text[1:]
            elif text.endswith("`"):
                text = text[:-1]
        if text == before:
            return text


def _normalize_title(title: str) -> str:
    text = re.sub(r"[*_`~]", "", _strip_decor(title).lower())
    return re.sub(r"\s+", " ", text).strip().rstrip(" .;:")


def gap_key(repo: str, title: str) -> str:
    """Deterministic idempotency key for a gap: repo + normalised title.

    *repo* is reduced to its last path component and lower-cased so
    ``quadraui`` and ``JDonaghy/quadraui`` name the same gap.
    """
    repo_part = _strip_decor(repo).rsplit("/", 1)[-1].lower()
    digest = hashlib.sha1(
        f"{repo_part}\n{_normalize_title(title)}".encode("utf-8")
    ).hexdigest()
    return digest[:12]


def _match_marker(line: str) -> tuple[str, str] | None:
    """``(repo, title)`` when *line* is a well-formed marker, else ``None``."""
    stripped = _LINE_PREFIX_RE.sub("", line, count=1)
    m = _MARKER_RE.match(stripped)
    if m is None:
        return None
    rest = _strip_decor(m.group("rest"))
    repo_raw, sep, title_raw = rest.partition(":")
    if not sep:
        return None
    repo = _strip_decor(repo_raw)
    title = _strip_decor(title_raw)
    if not repo or not title or not _REPO_RE.match(repo):
        return None
    # A template placeholder (`<repo>`, `<one-line title>`) — e.g. this
    # contract echoed back from a briefing — is never a real gap.
    if title.startswith("<") and title.endswith(">"):
        return None
    if len(title) > MAX_TITLE_CHARS:
        title = title[:MAX_TITLE_CHARS].rstrip() + "…"
    return repo, title


def _is_body_stop(line: str) -> bool:
    if not line.strip() or _FENCE_RE.match(line) or _HEADING_RE.match(line):
        return True
    if _match_marker(line) is not None:
        return True
    bare = _strip_decor(_LINE_PREFIX_RE.sub("", line, count=1))
    return any(bare.startswith(p) for p in _STOP_PREFIXES)


def parse_upstream_markers(text: str) -> list[UpstreamGap]:
    """Every ``BLOCKED_ON_UPSTREAM: <repo>: <title>`` marker in *text*.

    The body is the run of non-blank lines directly below a marker; it ends
    at a blank line, a code fence, a heading, another marker, or another
    machine-read marker (``SMOKE_TESTS:``, ``ISSUE_RESOLUTION:``, ...).
    Duplicate markers for the same gap (same :func:`gap_key`) collapse to the
    first, keeping the longest body seen.
    """
    lines = (text or "").splitlines()
    gaps: dict[str, UpstreamGap] = {}
    order: list[str] = []
    i = 0
    while i < len(lines):
        hit = _match_marker(lines[i])
        if hit is None:
            i += 1
            continue
        repo, title = hit
        body_lines: list[str] = []
        j = i + 1
        while j < len(lines) and not _is_body_stop(lines[j]):
            if len(body_lines) < MAX_GAP_BODY_LINES:
                body_lines.append(lines[j].rstrip())
            j += 1
        body = textwrap.dedent("\n".join(body_lines)).strip()
        if len(body) > MAX_GAP_BODY_CHARS:
            body = body[:MAX_GAP_BODY_CHARS].rstrip() + "…"
        gap = UpstreamGap(repo=repo, title=title, body=body)
        if gap.key not in gaps:
            gaps[gap.key] = gap
            order.append(gap.key)
        elif len(body) > len(gaps[gap.key].body):
            gaps[gap.key] = UpstreamGap(repo=gaps[gap.key].repo,
                                        title=gaps[gap.key].title, body=body)
        i = j
    return [gaps[k] for k in order]


def final_message_from_log_text(text: str) -> str:
    """The worker's final message out of a raw worker log.

    A ``claude -p --output-format stream-json`` log: the terminal ``result``
    event's text (:attr:`coord.worker_events.WorkerSummary.result_text`),
    falling back to the last assistant turn when the leg died before
    emitting one. Anything else (a plain-text provider log) is returned
    whole — the marker grammar's placeholder rejection keeps an echoed
    briefing from ever parsing as a real gap.
    """
    if not text:
        return ""
    from coord.worker_events import (  # noqa: PLC0415
        WorkerSummary,
        iter_events_from_text,
        latest_assistant_turn_text_from_text,
        update_summary,
    )

    summary = WorkerSummary()
    saw_event = False
    for event in iter_events_from_text(text):
        saw_event = True
        update_summary(summary, event)
    if not saw_event:
        return text
    if summary.result_text:
        return summary.result_text
    return latest_assistant_turn_text_from_text(text) or ""


# ── verification (#3930) ─────────────────────────────────────────────────────

# An inline-code span in the marker's title/body — `` `like_this` `` — is a
# candidate symbol. Only one whose content reads as a single identifier (not
# a sentence, not a shell command, not free prose) is actually checked: this
# is a mechanical filter, not an attempt to understand the marker, so a
# backtick-quoted command or phrase is simply never grepped rather than
# mis-grepped.
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_SYMBOL_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:(?:::|\.)[A-Za-z_][A-Za-z0-9_]*)*(?:\(\))?$"
)
# A non-empty trailing call/tuple-arg list — `Foo::Bar(Baz)`, `foo(x, y)` —
# around a symbol a worker actually names (#3977: quadraui#2326 wrote
# `FieldKind::ComboBox(ComboBox)`, the tuple arg this strips before
# matching). A bare `()` is left alone: `_SYMBOL_RE` already accepts it as
# part of the symbol itself (a literal no-arg call), and stripping it would
# silently change what gets grepped for an already-working case.
_TRAILING_ARGS_RE = re.compile(r"^(.+)\(([^()]+)\)$")


def _strip_symbol_decor(candidate: str) -> str:
    """Strip a leading file-path prefix and a non-empty trailing call/tuple
    arg list from *candidate* before it's checked against :data:`_SYMBOL_RE`
    (#3977).

    A worker names the real spans it's looking at, not a bare identifier:
    ``primitives/form.rs::FieldKind`` (the file the symbol lives in,
    prefixed on) and ``FieldKind::ComboBox(ComboBox)`` (a constructor's own
    arg list). Neither matched the old, bare-identifier-only
    :data:`_SYMBOL_RE`, so markers written exactly this way (quadraui#2325/
    #2326) were never checkable and filed unverified.

    The path prefix is recognised, not merely guessed at: the text before
    the first ``::`` only strips when it itself contains a ``/`` or a
    ``.`` — characters no bare identifier/path segment (``FieldKind``,
    ``Foo::bar``) ever contains, so a real symbol's own leading segment is
    never mistaken for a file path.
    """
    text = candidate.strip()
    head, sep, tail = text.partition("::")
    if sep and tail and ("/" in head or "." in head):
        text = tail
    m = _TRAILING_ARGS_RE.match(text)
    if m:
        text = m.group(1)
    return text


def _named_symbols(gap: UpstreamGap) -> list[str]:
    """The checkable symbols *gap*'s title/body actually name, in first-seen
    order, de-duplicated. Empty when the marker names none — a prose-only
    gap description, with no inline code at all, is the common case and is
    never treated as unverifiable-but-checkable."""
    seen: list[str] = []
    for text in (gap.title, gap.body):
        for m in _INLINE_CODE_RE.finditer(text or ""):
            candidate = _strip_symbol_decor(m.group(1).strip())
            if _SYMBOL_RE.match(candidate) and candidate not in seen:
                seen.append(candidate)
    return seen


@dataclass(frozen=True)
class _SymbolCheck:
    """Outcome of :func:`_verify_symbols` — whether the check itself ran."""

    checked: bool
    missing: tuple[str, ...] = ()
    found_at: dict[str, str] = field(default_factory=dict)
    detail: str = ""


def _run_git(args: list[str], *, cwd, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
    )


def _verify_symbols(upstream: "Repo", config: "Config", symbols: list[str]) -> _SymbolCheck:
    """Check *symbols* against *upstream*'s fetched ``default_branch``.

    Mechanical, not semantic: ``git fetch`` the branch fresh from ``origin``
    into *upstream*'s locally-configured checkout (:func:`coord.revalidate.
    local_repo_dir` — the same repo-path resolution ``coord test``/
    ``coord merge --revalidate`` use), then ``git grep`` each symbol against
    the fetched ref directly. No worktree/checkout step beyond the fetch is
    needed — ``git grep <ref>`` reads the tree object in place.

    ``checked=False`` means the check itself could not run (no local
    checkout of *upstream* on this machine, or the fetch/grep failed) — this
    is distinct from both "ran, found every symbol" and "ran, found a
    missing symbol". A caller must never read an unrunnable check as either
    a confirmation or a refutation of the gap.
    """
    from coord.revalidate import local_repo_dir  # noqa: PLC0415

    repo_dir = local_repo_dir(config, upstream.name)
    if repo_dir is None or not repo_dir.exists():
        return _SymbolCheck(
            checked=False,
            detail=f"no local checkout of {upstream.name} configured on this machine",
        )

    branch = upstream.default_branch or "main"
    try:
        fetched = _run_git(["git", "fetch", "origin", branch], cwd=repo_dir, timeout=120)
    except (subprocess.SubprocessError, OSError) as exc:
        return _SymbolCheck(checked=False, detail=f"git fetch {branch} failed: {exc}")
    if fetched.returncode != 0:
        return _SymbolCheck(
            checked=False,
            detail=f"git fetch {branch} failed: {fetched.stderr.strip() or fetched.returncode}",
        )

    missing: list[str] = []
    found_at: dict[str, str] = {}
    for symbol in symbols:
        try:
            res = _run_git(
                [
                    "git", "grep", "-I", "-n", "-F", "-e", symbol, "FETCH_HEAD",
                    "--",
                    ".",
                    # A symbol mentioned only in a changelog or doc is not
                    # evidence the API exists in code — these two excludes
                    # catch the common case; a mention buried in a source
                    # comment is a real, accepted limitation of a mechanical
                    # `git grep` (see the module docstring).
                    ":(glob,exclude)**/*.md",
                    ":(glob,exclude)*.md",
                    ":(glob,exclude)**/CHANGELOG*",
                    ":(glob,exclude)CHANGELOG*",
                ],
                cwd=repo_dir,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            return _SymbolCheck(checked=False, detail=f"git grep {symbol!r} failed: {exc}")
        if res.returncode == 0 and res.stdout.strip():
            # "FETCH_HEAD:path:line:text" -> "path:line".
            parts = res.stdout.strip().splitlines()[0].split(":", 3)
            found_at[symbol] = f"{parts[1]}:{parts[2]}" if len(parts) >= 3 else symbol
        elif res.returncode == 1:
            missing.append(symbol)
        else:
            return _SymbolCheck(
                checked=False,
                detail=f"git grep {symbol!r} exited {res.returncode}: {res.stderr.strip()}",
            )
    return _SymbolCheck(checked=True, missing=tuple(missing), found_at=found_at)


@dataclass(frozen=True)
class _GapVerification:
    """What :func:`_verify_gap` concluded before filing."""

    # False only when every named symbol was confirmed, by a real check, to
    # already exist upstream — the one case where the gap is refuted.
    # Everything else (nothing to check, or the check itself didn't run)
    # defaults True: a tool failure must never silently swallow a real gap.
    real: bool
    # Appended to the filed issue body when `real` but not actually
    # confirmed (no checkable symbols, or verification couldn't run).
    note: str = ""
    # Why — used for the not-a-gap comment/outcome, and for logging.
    detail: str = ""


def _verify_gap(gap: UpstreamGap, upstream: "Repo", config: "Config") -> _GapVerification:
    """Is *gap* real, as far as a cheap grep of *upstream* can tell (#3930)?"""
    symbols = _named_symbols(gap)
    if not symbols:
        return _GapVerification(
            real=True,
            note=(
                "_Not verified against upstream before filing: the marker names "
                "no checkable symbols (an inline-code span like `` `Foo::bar` ``) "
                "— filed on the worker's word alone._"
            ),
        )
    check = _verify_symbols(upstream, config, symbols)
    if not check.checked:
        return _GapVerification(
            real=True,
            note=f"_Not verified against upstream before filing: {check.detail}._",
        )
    if not check.missing:
        branch = upstream.default_branch or "main"
        locations = "; ".join(
            f"`{s}` ({check.found_at[s]})" for s in symbols if s in check.found_at
        )
        # #3977: this is "unreleased", not "missing" — the symbol is on
        # upstream's own default branch, just not in whatever release the
        # downstream repo pins. Filing upstream work for it (the quadraui#2325/
        # #2326/#2328 incident) asks for something already done; the correct
        # move is to wait for a release + pin bump, which is why `_file_one`
        # parks the downstream row here instead of just leaving a comment.
        return _GapVerification(
            real=False,
            detail=(
                f"{locations} already on {upstream.name}@{branch}, unreleased "
                "— not filed; wait for a release and a pin bump rather than "
                "requesting work that's already done"
            ),
        )
    return _GapVerification(real=True)


# ── filing ───────────────────────────────────────────────────────────────────


def _resolve_repo(config: "Config", name: str) -> "Repo | None":
    """A configured repo by coord name or GitHub slug (case-insensitive);
    a bare name also matches a slug's last component."""
    wanted = name.strip().lower()
    repos = list(getattr(config, "repos", []) or [])
    for repo in repos:
        if repo.name.lower() == wanted or (repo.github or "").lower() == wanted:
            return repo
    if "/" not in wanted:
        for repo in repos:
            if (repo.github or "").lower().rsplit("/", 1)[-1] == wanted:
                return repo
    return None


def _ledger_tag(key: str) -> str:
    return f"(gap-key {key})"


# Marks a ledger entry recorded by the `not-a-gap` path (#3930) rather than an
# actual filing — distinguishes the two in `_already_filed`'s loose
# source+tag match, which would otherwise treat either kind as "filed".
_NOT_A_GAP_MARK = "(verified not-a-gap)"
# #3977: marks a ledger entry recorded by the dedup "recently closed" park
# path (:func:`_file_one`'s dedup branch) — a DIFFERENT finding from
# `_NOT_A_GAP_MARK` (no fetch+grep ever ran for THIS title; an earlier
# differently-worded gap for the same upstream repo closed recently) that
# must not be reported back as "checked against upstream and confirmed not
# real" on replay, which is what reusing `_NOT_A_GAP_MARK` for it would say.
_DEDUP_RECENT_CLOSE_MARK = "(deduped, recently closed)"
# #3977: marks a ledger entry recorded when a DIFFERENT title's gap_key
# blocks on an earlier still-OPEN filing for the same downstream issue +
# upstream repo — so a replay of this exact title finds its own record
# (and the number it blocks on) without re-running the `get_issue_state`
# round-trip every earlier `BLOCKED_ON_UPSTREAM` reword under the same key
# would otherwise repeat.
_DEDUP_OPEN_MARK = "(deduped, open)"
# #3977: marks a "filed" ledger entry (the SAME shape `_already_filed`
# matches) whose issue was filed WITHOUT verification — no checkable
# symbols, or the check itself couldn't run. A replay or a cross-title
# dedup match reading this mark must not auto-queue the referenced upstream
# issue: the whole point of leaving it unqueued at filing time is that a
# coordinator, not a worker, confirms it first, and that hold must survive
# every later read of the same filing, not just the first.
_UNVERIFIED_FILED_MARK = "(unverified filing)"


def _already_verified_not_a_gap(repo_name: str, issue_number: int, key: str) -> dict | None:
    """The downstream issue's existing "checked, not real" ledger entry for
    *key*, if any — a replayed transition must not re-run the fetch+grep
    (nor repost the comment) for a gap already confirmed unreal."""
    from coord.state import list_issue_context  # noqa: PLC0415

    tag = _ledger_tag(key)
    for entry in list_issue_context(repo_name, issue_number):
        body = entry.get("body") or ""
        if entry.get("source") == UPSTREAM_GAP_SOURCE and tag in body and _NOT_A_GAP_MARK in body:
            return entry
    return None


def _already_deduped_recent_close(repo_name: str, issue_number: int, key: str) -> dict | None:
    """The downstream issue's existing "deduped, recently closed" ledger
    entry for *key*, if any — the same idempotent-replay shape as
    :func:`_already_verified_not_a_gap`, for the OTHER park-without-filing
    outcome (see :data:`_DEDUP_RECENT_CLOSE_MARK`)."""
    from coord.state import list_issue_context  # noqa: PLC0415

    tag = _ledger_tag(key)
    for entry in list_issue_context(repo_name, issue_number):
        body = entry.get("body") or ""
        if (entry.get("source") == UPSTREAM_GAP_SOURCE and tag in body
                and _DEDUP_RECENT_CLOSE_MARK in body):
            return entry
    return None


def _already_deduped_open(repo_name: str, issue_number: int, key: str) -> dict | None:
    """The downstream issue's existing "deduped, open" ledger entry for
    *key*, if any (see :data:`_DEDUP_OPEN_MARK`) — lets a replay of a
    cross-title dedup match reassert the block without a fresh
    ``get_issue_state`` round-trip."""
    from coord.state import list_issue_context  # noqa: PLC0415

    tag = _ledger_tag(key)
    for entry in list_issue_context(repo_name, issue_number):
        body = entry.get("body") or ""
        if (entry.get("source") == UPSTREAM_GAP_SOURCE and tag in body
                and _DEDUP_OPEN_MARK in body):
            return entry
    return None


def _already_filed(repo_name: str, issue_number: int, key: str) -> dict | None:
    """The downstream issue's existing "filed" ledger entry for *key*, if
    any — never a park-only entry (:func:`_already_verified_not_a_gap`,
    :func:`_already_deduped_recent_close`, :func:`_already_deduped_open`,
    all checked first by :func:`_file_one`). May carry
    :data:`_UNVERIFIED_FILED_MARK` — callers that re-queue off this entry
    must check for it (see :func:`_reassert_block_and_queue`)."""
    from coord.state import list_issue_context  # noqa: PLC0415

    tag = _ledger_tag(key)
    for entry in list_issue_context(repo_name, issue_number):
        body = entry.get("body") or ""
        if (entry.get("source") == UPSTREAM_GAP_SOURCE and tag in body
                and _NOT_A_GAP_MARK not in body
                and _DEDUP_RECENT_CLOSE_MARK not in body
                and _DEDUP_OPEN_MARK not in body):
            return entry
    return None


def is_upstream_gap_prereq(repo_name: str, issue_number: int, dep: str) -> bool:
    """True iff *dep* (an ``after=`` key, ``"repo#N"``) is the upstream
    issue that *repo_name*#*issue_number*'s own ``BLOCKED_ON_UPSTREAM``
    marker auto-filed (:func:`_file_one`'s ledger write, below) — i.e. this
    ``after=`` edge exists SOLELY because *repo_name*#*issue_number*
    consumes *dep*'s repo as a package (#3676), never because an operator
    or epic chained an ordinary same-fleet dependency.

    :func:`coord.drive_queue.is_release_gated_upstream_gap` reads this to
    decide whether *dep* closing is the same fact as a release — it isn't
    (claude-coordinator#4346) — so this is public, not ``_``-prefixed: that
    caller needs the identical answer this module already has, rather than
    re-deriving (and risking disagreeing with) it from the raw ledger text
    a second time (#2096, "one question, one answer").

    Reads the ledger through :func:`coord.state.list_issue_context` — never
    a ``gh`` call — which is a local DB read ONLY on the daemon host itself;
    with a ``board_service`` configured (a thin client) it is a network call
    to that daemon (:func:`coord.client.fetch_issue_context`), and returns
    ``[]`` on ANY failure there, which this function then reads as "no gap
    recorded" (fail-open, #4346): an unreachable daemon lets a release-gated
    dep silently resume instead of blocking. Still cheap enough to run on
    every tick for every named ``after=`` dep, unlike a release-publication
    check itself (see this module's docstring note on coord#3927) — the
    failure mode above is a correctness gap, not a cost one.
    """
    from coord.state import list_issue_context  # noqa: PLC0415

    # The exact prefix `_file_one` writes at filing time (and ONLY there —
    # the dedup/park replay paths record a differently-worded entry, but
    # the original filing's own entry is never removed, so it is always
    # still present on the ledger for this to find).
    needle = f"Blocked on upstream {dep}:"
    for entry in list_issue_context(repo_name, issue_number):
        if entry.get("source") == UPSTREAM_GAP_SOURCE and needle in (entry.get("body") or ""):
            return True
    return False


def _upstream_issue_body(
    gap: UpstreamGap, *, downstream_ref: str, assignment_id: str | None,
    verify_note: str = "",
) -> str:
    detail = gap.body or "_(The worker gave no further detail.)_"
    leg = f" (assignment `{assignment_id}`)" if assignment_id else ""
    extra = f"\n\n{verify_note}" if verify_note else ""
    return (
        f"{detail}\n\n"
        "---\n\n"
        f"Blocks {downstream_ref}. Auto-filed by the coordinator from a "
        f"`{UPSTREAM_GAP_MARKER}` marker in the final message of a worker on "
        f"{downstream_ref}{leg} (#3676). That issue's drive-queue row waits "
        f"on this one.{extra}\n\n"
        f"<!-- coord:upstream-gap key={gap.key} downstream={downstream_ref} -->"
    )


def _enqueue_kwargs(entry, after: list[str]) -> dict:
    """The operator-declared fields of *entry*, carried through unchanged with
    a new ``after=`` list — :func:`coord.state.enqueue_drive_queue` replaces
    them all on every call (same discipline as ``coord.commands.drive_queue.
    _apply_reversed_overlap_after``)."""
    return dict(
        machine=entry.machine or None,
        after=after,
        hold_after=entry.hold_after,
        hold_reason=entry.hold_reason,
        resume_when=entry.resume_when,
        hold_scope=entry.hold_scope,
        max_fix_rounds=entry.max_fix_rounds,
        no_acceptance=entry.no_acceptance,
        plan_destructive=entry.plan_destructive,
    )


def queue_prereq(
    repo: str,
    number: int,
    *,
    position: int,
    github: str | None = None,
    assume_open: bool = False,
) -> tuple[bool, str]:
    """Enqueue *repo*#*number* as a fresh drive-queue root, idempotently.

    Shared by two callers that both hit the identical "a dependent's
    ``after=`` names an issue nothing ever enqueues" shape: :func:`_queue_upstream`
    (#2056/#1771, an auto-filed ``BLOCKED_ON_UPSTREAM`` gap) and
    :func:`coord.board_doctor_policy._queue_stranded_prereq` (#3944, the
    board-doctor sweep generalizing the same fix to any stranded pre-req,
    not just an auto-filed one). Without this the pre-req is never worked,
    so whatever row holds ``after=`` it defers forever "waiting on <dep>
    (open, not queued)". The pre-req is enqueued as a ROOT: nothing blocks
    it, so it enqueues with no ``after`` of its own.

    *position* is the caller's call — #3944's own dependent-position-or-
    front-of-repo rule lives in the caller, not here, so this stays a pure
    "add the row" primitive one question away from the ordering policy
    above it. Returns ``(enqueued_now, note)``.

    Idempotency / guards (membership alone is NOT enough — the row's live state
    and the issue's resolution matter):

    * Already queued and in flight / waiting (``running``/``waiting``) — left
      EXACTLY as-is; re-enqueuing would reset machine/after/holds to defaults
      and pull it out of flight.
    * Already queued and landed (``done``/``merged-partial``) — left as-is; it
      is satisfied, re-driving would burn a slot the tick reconciles back.
    * Already queued but terminally stuck (``blocked``/``failed``) — NOT
      silently reported as healthy, and deliberately NOT auto-re-driven (that
      would loop a fix-round-ceiling failure on every pass). Surfaced via
      the note so an operator — or the board-doctor — can intervene; the
      dependent already reads this dep as "will never satisfy" (not a silent
      hang).
    * Not queued at all, but the issue is already closed — NOT enqueued (a
      self-heal replay must not re-drive a pre-req resolved out-of-band, e.g.
      closed by hand or its ``done`` row removed). ``assume_open`` skips this
      check on a just-filed path, where the issue was created moments ago and
      the extra ``gh`` round-trip is pure cost.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_BLOCKED,
        STATE_DONE_LIKE,
        STATE_FAILED,
        QueueEntry,
    )
    from coord.state import enqueue_drive_queue, list_drive_queue  # noqa: PLC0415

    existing = next(
        (
            e
            for e in (QueueEntry.from_row(r) for r in list_drive_queue(repo))
            if e.issue == number
        ),
        None,
    )
    if existing is not None:
        if existing.state in STATE_DONE_LIKE:
            return False, f"pre-req already landed ({existing.state}) — not re-queued"
        if existing.state in (STATE_BLOCKED, STATE_FAILED):
            return False, (
                f"pre-req queue row is {existing.state} — needs attention, "
                "not auto-re-driven (would loop); dependent stays blocked on it"
            )
        return False, f"pre-req already in the drive queue ({existing.state}) — left as-is"

    if not assume_open:
        from coord.github_ops import issue_is_closed  # noqa: PLC0415

        # Fail-open: a transient gh error returns False, so we still enqueue
        # rather than silently drop a legitimate pre-req.
        if issue_is_closed(github or repo, number):
            return False, "pre-req already closed — not re-queued"

    enqueue_drive_queue(repo, number, position=position)
    where = "front of queue" if position == 0 else f"position {position}"
    return True, f"pre-req enqueued for drive (fresh root, {where})"


def _queue_upstream(
    upstream_repo: str,
    number: int,
    *,
    upstream_github: str | None = None,
    assume_open: bool = False,
) -> tuple[bool, str]:
    """Enqueue the auto-filed upstream issue as a fresh drive-queue root.

    Thin wrapper over :func:`queue_prereq`, pinned at ``position=0`` (front
    of its repo's queue), not the tail: this is a blocker — a downstream row
    is ``after=`` it and cannot launch until it lands — so sinking it below
    an existing backlog would de-prioritize the very issue holding the
    chain up. See :func:`queue_prereq` for the shared idempotency guards.
    """
    return queue_prereq(
        upstream_repo, number, position=0,
        github=upstream_github, assume_open=assume_open,
    )


def _block_queue_row(downstream_repo: str, issue_number: int, upstream_key: str) -> tuple[bool, str]:
    """Hold the downstream drive-queue row ``after=upstream_key``.

    Returns ``(applied, note)``. An issue with no queue row is left unqueued
    (nothing to block), and an edge that would close a cycle is refused
    rather than written. What "hold" takes depends on the row's state,
    because the tick only reads ``after=`` for a ``waiting`` row
    (``_resolve_prereqs`` is called from the waiting walk alone;
    ``_reconcile_running`` never looks at it):

    * ``waiting`` — the edge alone is enough; written in place.
    * ``running`` (the usual case: this runs as the work leg ends, mid-drive)
      and every other not-yet-landed state (``parked``/``blocked``/
      ``failed``) — an edge on such a row would be dead data: the drive goes
      on to Test → Review → Merge with the partial change, and a merge moves
      the row to ``done`` without the edge ever being read (review of #3676).
      So the row is taken out of flight: removed through
      :func:`coord.state.dequeue_drive_queue` — the #3282 seam that also
      kills the live ``coord drive --tmux`` session on the daemon host, the
      one place a drive session can be reached from — and re-added at the
      SAME queue position as a fresh ``waiting`` row carrying the edge. The
      tick then defers it "waiting on <upstream> (open, not queued)",
      attempts reset (being blocked upstream is not this issue's failed
      attempt) — and relaunches it once the upstream issue lands, UNLESS
      :func:`coord.drive_queue.is_release_gated_upstream_gap` says this
      very edge is one such a landing never satisfies on its own (#4346):
      the upstream issue closing only proves its PR merged, not that a
      release was actually published, so the row instead blocks until an
      operator confirms the release and clears the edge by hand.
    * ``done``/``merged-partial`` — already landed; there is nothing left to
      hold, so nothing is written.

    An edge already present is a no-op in every state — which is also what
    keeps a replayed transition from stopping a drive that was relaunched
    after the upstream issue landed (the requeued row still carries it).
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_DONE_LIKE,
        STATE_WAITING,
        QueueEntry,
        QueueError,
        validate_enqueue,
    )
    from coord.state import (  # noqa: PLC0415
        dequeue_drive_queue,
        enqueue_drive_queue,
        list_drive_queue,
    )

    entries = [QueueEntry.from_row(r) for r in list_drive_queue()]
    entry = next(
        (e for e in entries if e.repo == downstream_repo and e.issue == issue_number),
        None,
    )
    if entry is None:
        return False, "not in the drive queue — nothing to block"
    if upstream_key in entry.after:
        return True, f"already after {upstream_key}"
    if entry.state in STATE_DONE_LIKE:
        return False, (
            f"queue row already {entry.state} — landed before the gap was "
            f"read, nothing left to hold after {upstream_key}"
        )
    new_after = [*entry.after, upstream_key]
    try:
        validate_enqueue(entries, downstream_repo, issue_number, new_after)
    except QueueError as exc:
        return False, f"after={upstream_key} refused: {exc}"

    if entry.state == STATE_WAITING:
        enqueue_drive_queue(entry.repo, entry.issue, position=None,
                            **_enqueue_kwargs(entry, new_after))
        return True, f"queue row now after {upstream_key}"

    # #3944: `operator=False` — this remove is immediately followed by a
    # re-add below (same row, `after` extended), an automated self-heal, not
    # a human `drive-queue remove`.
    removal = dequeue_drive_queue(entry.repo, entry.issue, operator=False)
    if not removal.get("removed"):
        return False, (
            f"queue row ({entry.state}) vanished before it could be held "
            f"after {upstream_key}"
        )
    try:
        enqueue_drive_queue(entry.repo, entry.issue, position=entry.position,
                            **_enqueue_kwargs(entry, new_after))
    except Exception:
        # Never leave the issue dropped from the queue: put the row back as
        # it was declared (still out of flight), then surface the failure.
        try:
            enqueue_drive_queue(entry.repo, entry.issue, position=entry.position,
                                **_enqueue_kwargs(entry, list(entry.after)))
        except Exception:  # noqa: BLE001 — the original error is the one to report
            log.warning("upstream gap: could not restore queue row %s", entry.key)
        raise
    note = (
        f"in-flight queue row ({entry.state}) taken out of flight and "
        f"returned to waiting after {upstream_key}"
    )
    session = removal.get("driver_session")
    if session and removal.get("driver_ok", True):
        note += f"; stopped driver session {session}"
    elif session:
        note += (
            f"; driver session {session} could NOT be confirmed stopped "
            f"({removal.get('driver_detail') or 'unknown'}) — kill it by hand"
        )
    return True, note


# Dedup window (#3977): an upstream gap for this downstream issue closed
# longer ago than this is treated as stale — whatever closed it (a real fix,
# a refusal later overturned) is old enough that a fresh marker is allowed
# to file its own issue rather than being folded into ancient history.
_DEDUP_RECENT_CLOSE_DAYS = 14


def _upstream_number_in(body: str, upstream_name: str) -> int | None:
    """The upstream issue number *body* names for *upstream_name*, if any —
    shared text-parsing for every cached dedup/filed ledger entry this
    module reads back (all of which embed ``{upstream_name}#{number}``
    somewhere in their own text)."""
    m = re.search(re.escape(f"{upstream_name}#") + r"(\d+)", body)
    return int(m.group(1)) if m else None


def _dedup_entry_age_days(entry: dict) -> float:
    """Days since *entry*'s ledger row was recorded.

    A MISSING ``created_at`` reads as recent (age 0), not infinitely old: a
    dedup window exists to say "don't re-file right after a close", so
    missing data must fail toward NOT re-filing, never toward refiling —
    the opposite of what ``float(entry.get("created_at") or 0)`` (treating
    absence as epoch 0) would compute.
    """
    created_at = entry.get("created_at")
    if not created_at:
        return 0.0
    return (time.time() - float(created_at)) / 86400


def _latest_filed_gap_for_downstream(
    repo_name: str, issue_number: int, upstream_name: str,
) -> tuple[dict, int] | None:
    """The most recent ``(entry, upstream_number)`` this downstream issue's
    OWN ledger already carries for *upstream_name*, across every gap_key —
    not just the one being filed right now (#3977).

    Three differently-worded ``BLOCKED_ON_UPSTREAM`` markers for the literal
    same bug (quadraui#2325/#2326/#2328, all from vimcode#2114) each hash to
    a different :func:`gap_key`, so :func:`_already_filed`'s exact-key lookup
    let every one of them file its own issue. Dedup here is per DOWNSTREAM
    issue + upstream repo instead: any earlier filing already covers it,
    whatever its title said. Skips a ``not-a-gap`` ledger entry (it names no
    upstream issue). ``None`` when nothing was ever filed for this pair.
    """
    from coord.state import list_issue_context  # noqa: PLC0415

    prefix = f"Blocked on upstream {upstream_name}#"
    pattern = re.compile(re.escape(prefix) + r"(\d+)")
    latest: tuple[dict, int] | None = None
    for entry in list_issue_context(repo_name, issue_number):
        if entry.get("source") != UPSTREAM_GAP_SOURCE:
            continue
        body = entry.get("body") or ""
        # Only an actual FILING entry (`_already_filed`'s own shape) names
        # an upstream issue this can safely block on — none of the
        # park-only marks do (and none of their messages match `prefix`
        # anyway, but skip explicitly rather than relying on wording).
        if (_NOT_A_GAP_MARK in body or _DEDUP_RECENT_CLOSE_MARK in body
                or _DEDUP_OPEN_MARK in body):
            continue
        m = pattern.search(body)
        if m:
            latest = (entry, int(m.group(1)))  # oldest-first list -> last wins
    return latest


def _reassert_block_and_queue(
    gap: UpstreamGap,
    upstream: "Repo",
    *,
    repo_name: str,
    issue_number: int,
    number: int,
    status: str,
    detail: str,
    unverified: bool = False,
) -> UpstreamGapOutcome:
    """Re-apply the downstream hold and the upstream enqueue for an upstream
    issue *number* that is already filed.

    Shared by an exact :func:`gap_key` replay (:func:`_already_filed`) and a
    #3977 cross-title dedup match (:func:`_latest_filed_gap_for_downstream`
    or its own cached replay, :func:`_already_deduped_open`) — all land on
    the identical "an upstream issue for this already exists; make sure the
    queue still reflects it" shape, so there is one function that does it
    rather than several call sites that could drift (#2096).

    *unverified* — read by the caller off the ORIGINAL filing's own ledger
    entry (:data:`_UNVERIFIED_FILED_MARK`), never re-derived here — decides
    whether the upstream issue gets re-queued, same split as a first filing
    in :func:`_file_one`: the downstream ``after=`` hold always re-applies
    (the dependency is real either way, confirmed or not), but an
    unverified upstream issue is never auto-queued as a drive-queue root on
    ANY pass, first or replayed — only a coordinator spends a worker on one
    of those, by hand, once confirmed.
    """
    from coord.drive_queue import entry_key  # noqa: PLC0415

    outcome = UpstreamGapOutcome(
        gap, status, upstream_repo=upstream.name, number=number, detail=detail,
    )
    try:
        outcome.queued_after, note = _block_queue_row(
            repo_name, issue_number, entry_key(upstream.name, number)
        )
        outcome.notes.append(note)
    except Exception as exc:  # noqa: BLE001
        outcome.notes.append(f"queue block failed: {exc}")
    if unverified:
        outcome.notes.append(
            "unverified filing — left unqueued for a coordinator to "
            "confirm before a worker is spent on it"
        )
        return outcome
    try:
        outcome.upstream_queued, qnote = _queue_upstream(
            upstream.name, number, upstream_github=upstream.github or None,
        )
        outcome.notes.append(qnote)
    except Exception as exc:  # noqa: BLE001
        outcome.notes.append(f"upstream enqueue failed: {exc}")
    return outcome


def _park_queue_row(repo_name: str, issue_number: int, reason: str) -> tuple[bool, str]:
    """Park the downstream drive-queue row on *reason* (#3977), no upstream
    issue and no ``after=`` edge involved — unlike :func:`_block_queue_row`,
    there is nothing filed to wait on here (the "not-a-gap, unreleased" and
    "deduped, recently closed" paths both land without creating an issue), so
    the hold is a direct ``state``/``last_reason`` write, the same two
    tick-owned columns :func:`coord.state.update_drive_queue_entry` already
    exposes for exactly this.

    *reason* always carries :data:`coord.models.UPSTREAM_GAP_PARK_MARKER` on
    write — appended here, once, rather than trusting every caller to embed
    it — so ``coord/drive_queue.py``'s parked walk
    (``is_upstream_gap_park_reason``) can tell this park apart from a
    CI-pending one and never auto-resume it: there is no external verdict
    (a release landing, a coordinator's confirmation) for a tick to poll
    for, so falling through to the default CI-cleared resume would relaunch
    a worker straight into re-emitting the identical marker.

    Returns ``(applied, note)`` — *applied* is the write the DB actually
    confirmed (``coord.state.update_drive_queue_entry``'s own return),
    never an assumption that an unraised call means a row was touched
    (#2096: a zero-row update is reachable when the row changed shape
    between the read above and the write). A `running` row is taken out of
    flight first (its live driver session stopped, #3282, through
    :func:`coord.state.dequeue_drive_queue`'s own seam) — same reasoning as
    `_block_queue_row`: a row left `running` would still sail through
    Test -> Review -> Merge regardless of what this write says. A
    `done`/`merged-partial` row is left alone (already landed — parking it
    now would misreport a completed row), and an already-`parked` row just
    gets its reason refreshed.
    """
    from coord.drive_queue import STATE_DONE_LIKE, STATE_PARKED, QueueEntry  # noqa: PLC0415
    from coord.models import UPSTREAM_GAP_PARK_MARKER  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        dequeue_drive_queue,
        enqueue_drive_queue,
        list_drive_queue,
        update_drive_queue_entry,
    )

    if UPSTREAM_GAP_PARK_MARKER not in reason:
        reason = f"{reason} {UPSTREAM_GAP_PARK_MARKER}"

    entries = [QueueEntry.from_row(r) for r in list_drive_queue(repo_name)]
    entry = next((e for e in entries if e.issue == issue_number), None)
    if entry is None:
        return False, "not in the drive queue — nothing to park"
    if entry.state in STATE_DONE_LIKE:
        return False, f"queue row already {entry.state} — landed, not parked"
    if entry.state == STATE_PARKED:
        updated = update_drive_queue_entry(repo_name, issue_number, last_reason=reason)
        if not updated:
            return False, "already parked — reason refresh wrote no row (vanished first)"
        return True, "already parked — reason refreshed"

    note = f"parked: {reason}"
    if entry.state == "running":
        # #3944: `operator=False` — this is an automated self-heal taking a
        # row out of flight, not a human `drive-queue remove`.
        removal = dequeue_drive_queue(repo_name, issue_number, operator=False)
        if not removal.get("removed"):
            return False, f"running queue row vanished before it could be parked ({reason})"
        try:
            enqueue_drive_queue(
                repo_name, issue_number, position=entry.position,
                **_enqueue_kwargs(entry, list(entry.after)),
            )
        except Exception:
            # Never leave the issue dropped from the queue: retry putting
            # the row back as it was declared (nothing about `after` is
            # changing here, unlike `_block_queue_row`'s edge-add), then
            # surface the original failure.
            try:
                enqueue_drive_queue(
                    repo_name, issue_number, position=entry.position,
                    **_enqueue_kwargs(entry, list(entry.after)),
                )
            except Exception:  # noqa: BLE001 — the original error is the one to report
                log.warning(
                    "upstream gap: could not restore queue row %s#%s after a "
                    "failed park", repo_name, issue_number,
                )
            raise
        session = removal.get("driver_session")
        if session and removal.get("driver_ok", True):
            note += f"; stopped driver session {session}"
        elif session:
            note += (
                f"; driver session {session} could NOT be confirmed stopped "
                f"({removal.get('driver_detail') or 'unknown'}) — kill it by hand"
            )

    updated = update_drive_queue_entry(repo_name, issue_number, state=STATE_PARKED,
                                        last_reason=reason)
    if not updated:
        return False, f"{note} — but the park write affected no row (vanished first)"
    return True, note


def _file_one(
    gap: UpstreamGap,
    *,
    config: "Config",
    repo_name: str,
    issue_number: int,
    assignment_id: str | None,
) -> UpstreamGapOutcome:
    from coord.drive_queue import entry_key  # noqa: PLC0415
    from coord.state import (  # noqa: PLC0415
        add_issue_context_entry,
        comment_on_issue,
        create_issue,
    )

    upstream = _resolve_repo(config, gap.repo)
    if upstream is None:
        return UpstreamGapOutcome(
            gap, "unknown-repo",
            detail=f"{gap.repo!r} is not a repo in coordinator.yml — not filed",
        )
    downstream = _resolve_repo(config, repo_name)
    downstream_ref = (
        f"{downstream.github}#{issue_number}" if downstream is not None and downstream.github
        else f"{repo_name}#{issue_number}"
    )

    already_checked = _already_verified_not_a_gap(repo_name, issue_number, gap.key)
    if already_checked is not None:
        outcome = UpstreamGapOutcome(
            gap, "not-a-gap", upstream_repo=upstream.name,
            detail="already checked against upstream and confirmed not real — not re-checked",
        )
        # Re-assert the park: idempotent, and heals a first pass that
        # recorded the ledger entry but died before parking the row.
        try:
            outcome.parked, pnote = _park_queue_row(
                repo_name, issue_number, already_checked.get("body") or outcome.detail,
            )
            outcome.notes.append(pnote)
        except Exception as exc:  # noqa: BLE001
            outcome.notes.append(f"park failed: {exc}")
        return outcome

    already_deduped_closed = _already_deduped_recent_close(repo_name, issue_number, gap.key)
    if already_deduped_closed is not None:
        body = already_deduped_closed.get("body") or ""
        number = _upstream_number_in(body, upstream.name)
        outcome = UpstreamGapOutcome(
            gap, "deduped", upstream_repo=upstream.name, number=number,
            detail="already deduped against a recently-closed upstream gap — not re-checked",
        )
        # Re-assert the park: idempotent, and heals a first pass that
        # recorded the ledger entry but died before parking the row.
        try:
            outcome.parked, pnote = _park_queue_row(repo_name, issue_number, body)
            outcome.notes.append(pnote)
        except Exception as exc:  # noqa: BLE001
            outcome.notes.append(f"park failed: {exc}")
        return outcome

    existing = _already_filed(repo_name, issue_number, gap.key)
    if existing is not None:
        body = existing.get("body") or ""
        m = re.search(r"#(\d+)", body)
        number = int(m.group(1)) if m else None
        if number is None:
            return UpstreamGapOutcome(
                gap, "already-filed", upstream_repo=upstream.name,
                detail="already filed for this issue — not re-filed",
            )
        # Re-assert the queue/park hold: idempotent, and heals a first pass
        # that filed + recorded but died before holding the row.
        return _reassert_block_and_queue(
            gap, upstream, repo_name=repo_name, issue_number=issue_number,
            number=number, status="already-filed",
            detail="already filed for this issue — not re-filed",
            unverified=_UNVERIFIED_FILED_MARK in body,
        )

    already_deduped_open = _already_deduped_open(repo_name, issue_number, gap.key)
    if already_deduped_open is not None:
        body = already_deduped_open.get("body") or ""
        number = _upstream_number_in(body, upstream.name)
        if number is not None:
            return _reassert_block_and_queue(
                gap, upstream, repo_name=repo_name, issue_number=issue_number,
                number=number, status="deduped",
                detail="already deduped against a still-open upstream gap — not re-checked",
                unverified=_UNVERIFIED_FILED_MARK in body,
            )
        # Unparseable cached entry — should not happen for text this module
        # itself wrote; fall through to a live re-check rather than give up.

    # #3977: dedup per DOWNSTREAM issue, not per gap_key/title — a worker
    # that rewords the same bug files it under a fresh gap_key every time.
    # Any earlier gap this downstream issue already carries for the SAME
    # upstream repo, whatever its title, is treated as the one gap, not a
    # new one.
    dup = _latest_filed_gap_for_downstream(repo_name, issue_number, upstream.name)
    if dup is not None:
        dup_entry, dup_number = dup
        dup_unverified = _UNVERIFIED_FILED_MARK in (dup_entry.get("body") or "")
        from coord.github_ops import get_issue_state  # noqa: PLC0415

        dup_state = get_issue_state(upstream.github or upstream.name, dup_number)
        if dup_state != "closed":
            # Open (or unknown — fail toward not piling on another filing):
            # block on the existing one instead of filing a near-duplicate.
            msg = (
                f"An upstream gap for this issue is already filed as "
                f"{upstream.name}#{dup_number} and still open — not filed "
                "again under new wording."
            )
            # Recorded (and, if the worker gave one, the new marker's own
            # body posted) so this reword's own report isn't silently
            # dropped, and so a replay of THIS title (`_already_deduped_
            # open`) finds its own record instead of re-running the
            # `get_issue_state` round-trip every reword under the same
            # upstream repo would otherwise repeat.
            add_issue_context_entry(
                repo_name, issue_number,
                f"{msg} {_ledger_tag(gap.key)} {_DEDUP_OPEN_MARK}"
                + (f" {_UNVERIFIED_FILED_MARK}" if dup_unverified else ""),
                pinned=True, source=UPSTREAM_GAP_SOURCE,
            )
            try:
                comment_on_issue(
                    repo_name, issue_number,
                    f"{msg}\n\n{gap.body}" if gap.body else msg,
                    repo_github=downstream.github if downstream is not None else None,
                )
            except Exception as exc:  # noqa: BLE001 — the ledger entry already records why
                log.warning("upstream gap %s: dedup comment failed: %s", gap.key, exc)
            return _reassert_block_and_queue(
                gap, upstream, repo_name=repo_name, issue_number=issue_number,
                number=dup_number, status="deduped", detail=msg,
                unverified=dup_unverified,
            )
        if _dedup_entry_age_days(dup_entry) <= _DEDUP_RECENT_CLOSE_DAYS:
            # Closed recently: a third near-duplicate re-filed under new
            # wording moments after the second one closed is the exact loop
            # this issue exists to stop — park it for a human instead.
            msg = (
                f"An upstream gap for this issue was already filed as "
                f"{upstream.name}#{dup_number} and has since closed — not "
                "re-filing automatically under new wording. A coordinator "
                "should confirm whether the gap is still real before another "
                "is filed."
            )
            add_issue_context_entry(
                repo_name, issue_number,
                f"{msg} {_ledger_tag(gap.key)} {_DEDUP_RECENT_CLOSE_MARK}",
                pinned=True, source=UPSTREAM_GAP_SOURCE,
            )
            try:
                comment_on_issue(
                    repo_name, issue_number, msg,
                    repo_github=downstream.github if downstream is not None else None,
                )
            except Exception as exc:  # noqa: BLE001 — the ledger entry already records why
                log.warning("upstream gap %s: dedup comment failed: %s", gap.key, exc)
            outcome = UpstreamGapOutcome(
                gap, "deduped", upstream_repo=upstream.name, number=dup_number, detail=msg,
            )
            try:
                outcome.parked, pnote = _park_queue_row(repo_name, issue_number, msg)
                outcome.notes.append(pnote)
            except Exception as exc:  # noqa: BLE001
                outcome.notes.append(f"park failed: {exc}")
            return outcome
        # Older than the dedup window: stale enough that a fresh marker is
        # allowed to file its own issue — fall through to the normal flow.

    # #3930: a cheap, mechanical check before filing anything — is the gap
    # actually real, against the upstream repo's own fetched default branch?
    verification = _verify_gap(gap, upstream, config)
    if not verification.real:
        # The ledger entry goes first, same discipline as a real filing
        # below: it is what makes a replay a no-op, so the window between
        # "decided" and "recorded" is kept as short as possible.
        add_issue_context_entry(
            repo_name,
            issue_number,
            f"Checked `{UPSTREAM_GAP_MARKER}: {gap.repo}: {gap.title}` against "
            f"{upstream.name} — {verification.detail}; not filed. "
            f"{_ledger_tag(gap.key)} {_NOT_A_GAP_MARK}",
            pinned=True,
            source=UPSTREAM_GAP_SOURCE,
        )
        try:
            comment_on_issue(
                repo_name,
                issue_number,
                f"Checked `{UPSTREAM_GAP_MARKER}: {gap.repo}: {gap.title}` "
                f"against {upstream.name} before filing: {verification.detail}. "
                "Not filed — build on what's already there rather than "
                "re-requesting it; parking this issue's drive-queue row until "
                "the release lands and the pin is bumped (#3977/#3930).",
                repo_github=downstream.github if downstream is not None else None,
            )
        except Exception as exc:  # noqa: BLE001 — the ledger entry already records why
            log.warning("upstream gap %s: not-a-gap comment failed: %s", gap.key, exc)
        outcome = UpstreamGapOutcome(
            gap, "not-a-gap", upstream_repo=upstream.name,
            detail=verification.detail,
        )
        try:
            outcome.parked, pnote = _park_queue_row(
                repo_name, issue_number,
                f"blocked on upstream {upstream.name} release: {verification.detail}",
            )
            outcome.notes.append(pnote)
        except Exception as exc:  # noqa: BLE001
            outcome.notes.append(f"park failed: {exc}")
        return outcome

    unverified = bool(verification.note)
    # #3977: an unverified filing opts the filed issue out of
    # `coord.board_doctor`'s stranded-prereq sweep too — this issue's own
    # queue block below already withholds `_queue_upstream`, but the SAME
    # label keeps the sweep from auto-queueing it on a worker's word alone
    # if some OTHER dependent ever names it directly via a hand-added
    # `after=` edge.
    from coord.board_doctor import STRANDED_PREREQ_OPT_OUT_LABEL  # noqa: PLC0415
    from coord.github_ops import _is_label_not_found  # noqa: PLC0415

    body = _upstream_issue_body(
        gap, downstream_ref=downstream_ref, assignment_id=assignment_id,
        verify_note=verification.note,
    )
    labels = [STRANDED_PREREQ_OPT_OUT_LABEL] if unverified else None
    label_note = ""
    try:
        created = create_issue(
            upstream.name, gap.title, body,
            labels=labels, repo_github=upstream.github or None,
        )
    except Exception as exc:  # noqa: BLE001 — see the fall-back below
        # The opt-out label is a second line of defence (the ledger entry
        # and the withheld `_queue_upstream` below are the first), so a repo
        # whose labels cannot be written must never cost the filing itself:
        # an unfiled gap leaves the downstream row unheld and the next leg
        # re-emits the same marker forever. `github_ops.create_issue`
        # already auto-creates a missing label and retries, so reaching
        # here means the label could not be created at all — file without
        # it and say so. Narrowed to label failures: any other error may
        # have left an issue behind, and a blind retry would duplicate it.
        if not labels or not _is_label_not_found(exc):
            raise
        log.warning(
            "upstream gap %s: filing without %s (%s)",
            gap.key, STRANDED_PREREQ_OPT_OUT_LABEL, exc,
        )
        created = create_issue(
            upstream.name, gap.title, body,
            labels=None, repo_github=upstream.github or None,
        )
        label_note = (
            f"{STRANDED_PREREQ_OPT_OUT_LABEL} could not be applied to "
            f"{upstream.name}: {exc}"
        )
    number = int(created["number"])
    url = created.get("url")
    upstream_ref = f"{upstream.github or upstream.name}#{number}"
    outcome = UpstreamGapOutcome(
        gap, "filed", upstream_repo=upstream.name, number=number, url=url,
    )
    if label_note:
        outcome.notes.append(label_note)

    # The ledger entry goes first — it is what makes a replay a no-op, so
    # the window between "filed" and "recorded" is kept as short as possible.
    add_issue_context_entry(
        repo_name,
        issue_number,
        f"Blocked on upstream {upstream.name}#{number}: {gap.title} — "
        f"auto-filed from a {UPSTREAM_GAP_MARKER} marker; build on it, don't "
        f"re-draft it. {_ledger_tag(gap.key)}"
        + (f" {_UNVERIFIED_FILED_MARK}" if unverified else ""),
        pinned=True,
        source=UPSTREAM_GAP_SOURCE,
    )
    unverified_note = (
        " Not verified before filing — held unqueued for a coordinator to "
        "confirm before a worker is spent on it (#3977)." if unverified else ""
    )
    try:
        comment_on_issue(
            repo_name,
            issue_number,
            f"Blocked on upstream {upstream_ref}: **{gap.title}**\n\n"
            f"Filed automatically from a `{UPSTREAM_GAP_MARKER}` marker in a "
            "worker's final message (#3676). This issue's drive-queue row "
            f"waits on {upstream.name}#{number}.{unverified_note}",
            repo_github=downstream.github if downstream is not None else None,
        )
    except Exception as exc:  # noqa: BLE001 — the context entry already links them
        outcome.notes.append(f"downstream comment failed: {exc}")
    try:
        outcome.queued_after, note = _block_queue_row(
            repo_name, issue_number, entry_key(upstream.name, number)
        )
        outcome.notes.append(note)
    except Exception as exc:  # noqa: BLE001
        outcome.notes.append(f"queue block failed: {exc}")
    if unverified:
        # #3977: filed, but deliberately NOT auto-queued as a drive-queue
        # root — nobody gets a worker leg spent on a gap taken on the
        # reporting worker's word alone until a coordinator confirms it and
        # queues it by hand. The filed issue itself carries
        # `coord.board_doctor.STRANDED_PREREQ_OPT_OUT_LABEL` (above) so
        # that sweep doesn't auto-queue it either if some OTHER dependent
        # ever names it directly, and this filing's own ledger entry
        # carries `_UNVERIFIED_FILED_MARK` so a later replay or cross-title
        # dedup match (`_reassert_block_and_queue`) reads the same hold
        # back rather than re-deriving it and getting it wrong.
        outcome.notes.append(
            "unverified gap — filed but left unqueued for a coordinator to "
            "confirm before a worker is spent on it"
        )
        return outcome
    # Enqueue the upstream itself so it actually gets worked — otherwise the
    # downstream row blocked above waits forever on an unqueued issue (#1771).
    # Just created, so skip the is-closed round-trip (assume_open).
    try:
        outcome.upstream_queued, qnote = _queue_upstream(
            upstream.name, number, upstream_github=upstream.github or None,
            assume_open=True,
        )
        outcome.notes.append(qnote)
    except Exception as exc:  # noqa: BLE001 — a failed enqueue must not sink the filing
        outcome.notes.append(f"upstream enqueue failed: {exc}")
    return outcome


def process_upstream_gaps(
    final_message: str,
    *,
    config: "Config",
    repo_name: str,
    issue_number: int,
    assignment_id: str | None = None,
) -> list[UpstreamGapOutcome]:
    """File, link and block on every gap in *final_message* (see module doc).

    Safe to call repeatedly with the same message: an already-recorded gap is
    reported as ``already-filed`` and never filed twice. Per-gap failures are
    reported as ``status="error"`` and never stop the remaining gaps.
    """
    outcomes: list[UpstreamGapOutcome] = []
    if not issue_number:
        return outcomes
    for gap in parse_upstream_markers(final_message):
        try:
            outcome = _file_one(
                gap, config=config, repo_name=repo_name,
                issue_number=issue_number, assignment_id=assignment_id,
            )
        except Exception as exc:  # noqa: BLE001 — one gap must not sink the rest
            log.warning(
                "upstream gap %r for %s#%s failed: %s",
                gap.title, repo_name, issue_number, exc,
            )
            outcome = UpstreamGapOutcome(gap, "error", detail=str(exc))
        log.info(
            "upstream gap %s#%s -> %s: %s %s %s",
            repo_name, issue_number, gap.repo, outcome.status,
            f"#{outcome.number}" if outcome.number else "",
            "; ".join([outcome.detail, *outcome.notes]).strip("; "),
        )
        outcomes.append(outcome)
    return outcomes


# ── pending-verification doctor tier (#4481) ────────────────────────────────
#
# `_file_one` leaves an unverified gap filed but deliberately unqueued (see
# this module's own docstring, "An unverified filing...") so a worker is
# never spent on a gap taken on the reporting worker's word alone — but
# nothing ever came BACK to confirm or refute it, so the downstream row it
# blocks (`coord.drive_queue._resolve_prereqs`'s plain "open, not queued"
# deferral) waited forever, needing a human to notice, re-grep the upstream
# repo by hand, and `coord drive-queue add` it — exactly the quadraui#3905 /
# beekeeper-quadraui#23 incident this closes. #4480 already makes a HARD
# `after=` edge in this shape surface through `coord drive-queue status`
# instead of `alert: (none)` once it has sat past the usual grace window;
# this section is what actually clears it: re-run the SAME `_verify_symbols`
# check `_verify_gap` ran at filing time (a local checkout that did not exist
# then may exist now), and — only when the gap names no checkable symbol at
# all — fall back to a bounded, read-only `claude -p` leg scoped to the
# upstream repo's own checkout. A confirmed-real gap gets its opt-out label
# dropped and is queued for drive; a refuted one is closed with the evidence
# and the downstream row's `after=` edge to it is released, rather than
# leaving the dependent waiting on an issue that will never reopen.


@dataclass(frozen=True)
class PendingGapVerification:
    """One auto-filed, unverified upstream-gap issue (#3977's
    :data:`_UNVERIFIED_FILED_MARK`) still stranding a queued dependent —
    :func:`pending_gap_verification_candidates`'s own result shape."""

    upstream_repo: str
    upstream_number: int
    downstream_repo: str
    downstream_issue: int
    #: The `after=` key the downstream row's queue entry actually carries
    #: for this gap, e.g. ``"quadraui#3905"`` — not necessarily
    #: ``entry_key(upstream_repo, upstream_number)`` byte-for-byte (an
    #: operator could in principle hand-edit the queue), so this is read
    #: off the live row rather than re-derived.
    dep_key: str


def _unverified_filed_entry(
    downstream_repo: str, downstream_issue: int, upstream_name: str, upstream_number: int,
) -> dict | None:
    """The downstream issue's own ledger entry recording THIS upstream
    filing as unverified (:data:`_UNVERIFIED_FILED_MARK`), if any.

    Ground truth for "was this filed on the worker's word alone", read
    back from the SAME record :func:`_file_one` wrote — never re-derived
    from the issue's current live labels, which a coordinator or an
    unrelated sweep may have touched since filing (#2096: one question,
    one answer, and this module's own filing-time ledger is the one
    authority on what IT asserted).
    """
    from coord.state import list_issue_context  # noqa: PLC0415

    prefix = f"Blocked on upstream {upstream_name}#{upstream_number}:"
    for entry in list_issue_context(downstream_repo, downstream_issue):
        body = entry.get("body") or ""
        if (
            entry.get("source") == UPSTREAM_GAP_SOURCE
            and prefix in body
            and _UNVERIFIED_FILED_MARK in body
        ):
            return entry
    return None


def pending_gap_verification_candidates(*, config: "Config") -> list[PendingGapVerification]:
    """Every live drive-queue row stranded on an unverified, auto-filed
    upstream gap (#4481) — the shape nothing ever revisited before this.

    Walks the FULL live queue (one cheap read, no `gh`) rather than
    anything `coord.board_doctor.collect_rows` already classified: that
    module's own `CAUSE_STRANDED_PREREQ_BLOCKED` deliberately routes an
    opted-out dep straight to the alert tier and stops there (see that
    cause's own docstring) — this is an independent pass over the same raw
    shape, narrowed to the one sub-case this module can actually act on: a
    dep whose last reason is the plain "open, not queued" deferral
    (:func:`coord.drive_queue.is_open_unqueued_prereq_reason`), whose
    `after=` key is itself a `BLOCKED_ON_UPSTREAM` auto-filing
    (:func:`is_upstream_gap_prereq`) that THIS module's own ledger recorded
    as unverified (:func:`_unverified_filed_entry`) — never a plain
    operator/epic opt-out, which stays exactly where
    `coord.board_doctor.stranded_prereq_guard` already leaves it.
    """
    from coord.board_doctor import stranded_prereq_dep  # noqa: PLC0415
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_WAITING,
        entries_from_rows,
        is_open_unqueued_prereq_reason,
        parse_key,
    )
    from coord.state import list_drive_queue  # noqa: PLC0415

    candidates: list[PendingGapVerification] = []
    for entry in entries_from_rows(list_drive_queue()):
        if entry.state != STATE_WAITING or not is_open_unqueued_prereq_reason(entry.last_reason):
            continue
        dep = stranded_prereq_dep(entry.last_reason)
        if dep is None or not is_upstream_gap_prereq(entry.repo, entry.issue, dep):
            continue
        parsed = parse_key(dep)
        if parsed is None:
            continue
        upstream_name, upstream_number = parsed
        if _unverified_filed_entry(entry.repo, entry.issue, upstream_name, upstream_number) is None:
            continue
        candidates.append(
            PendingGapVerification(
                upstream_repo=upstream_name, upstream_number=upstream_number,
                downstream_repo=entry.repo, downstream_issue=entry.issue, dep_key=dep,
            )
        )
    return candidates


_GAP_VERIFY_LEG_SYSTEM_PROMPT = """\
You are verifying whether a reported capability gap genuinely exists in \
the repository checked out at your current working directory, at its \
current HEAD. You will be given the gap's title and description. Use ONLY \
the Read/Grep/Glob tools (you have no Edit/Write/Bash access) to look for \
the described capability. Decide whether it is MISSING (the gap is real) \
or already present there.

Respond with ONLY a single JSON object, no prose, no code fences:
{"missing": <true/false>, "citation": "<file:line of the relevant code, or \
empty if you found nothing relevant>", "reasoning": "<one sentence>"}
"""


def _run_gap_verification_leg(gap: "UpstreamGap", *, cwd: Any, timeout: float = 180.0) -> str:
    """One bounded, read-only ``claude -p`` call answering whether *gap* is
    still real, scoped to *cwd* (#4481's mechanical complement to
    :func:`_verify_symbols`, for a marker that names no checkable inline-
    code symbol at all and so can never be grepped).

    Mirrors `coord.board_doctor_policy._invoke_investigator_model`'s own
    directly-shelled, ``--output-format json`` call (never `coord.brain.
    call_claude`'s oneshot path, which threads neither a `cwd` nor a tool
    allowlist) but additionally scopes the working directory to the
    upstream repo's own checkout and denies every mutating/shell tool
    outright via ``--disallowedTools`` — unlike that call, this one reads a
    REPO rather than just a text prompt, and must never be able to touch
    it.
    """
    from coord.agent import DEFAULT_WORKER_BINARY  # noqa: PLC0415

    cmd = [
        DEFAULT_WORKER_BINARY, "-p", "--system-prompt", _GAP_VERIFY_LEG_SYSTEM_PROMPT,
        "--allowedTools", "Read,Grep,Glob",
        "--disallowedTools", "Edit,Write,NotebookEdit,Bash,WebFetch,WebSearch",
        "--output-format", "json",
    ]
    prompt = f"Title: {gap.title}\n\n{gap.body or '(no further detail given.)'}"
    result = subprocess.run(
        cmd, cwd=str(cwd), input=prompt, capture_output=True, text=True, timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"gap verification leg failed (exit {result.returncode}): "
            f"{result.stderr.strip()}"
        )
    try:
        outer = json.loads(result.stdout)
        if isinstance(outer, dict) and "result" in outer:
            return outer["result"]
    except (json.JSONDecodeError, ValueError):
        pass
    return result.stdout


@contextlib.contextmanager
def _fetched_leg_worktree(repo_dir: Path, branch: str) -> Iterator[Path | None]:
    """Fetch *branch* fresh from ``origin`` into *repo_dir* and hand the leg
    a detached worktree pinned to that fetched commit — never *repo_dir*
    itself (#4481).

    :func:`_verify_symbols` already refuses to trust *repo_dir*'s working
    tree: it fetches and ``git grep``\\ s ``FETCH_HEAD`` directly rather than
    whatever branch/commit the local checkout happens to be sitting on
    (stale, mid-feature-branch, dirty). The investigative leg reads real
    files with Read/Grep/Glob instead of running `git grep`, so it needs an
    actual checked-out tree — this gives it one of the SAME fetched commit,
    via a scratch ``git worktree add --detach ... FETCH_HEAD``, so a stale
    or mid-rebase local checkout can never leak into the leg's answer.

    Yields ``None`` when the fetch or the worktree checkout itself fails —
    the caller reads that exactly like :class:`_SymbolCheck`'s own
    ``checked=False``: the check didn't run, which must never be read as a
    refutation. The worktree (and its ``git worktree`` administrative
    metadata) is always torn down on the way out, fetch failure or not.
    """
    try:
        fetched = _run_git(["git", "fetch", "origin", branch], cwd=repo_dir, timeout=120)
    except (subprocess.SubprocessError, OSError):
        yield None
        return
    if fetched.returncode != 0:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="gap-verify-leg-") as tmp:
        worktree = Path(tmp) / "wt"
        try:
            added = _run_git(
                ["git", "worktree", "add", "--detach", str(worktree), "FETCH_HEAD"],
                cwd=repo_dir, timeout=60,
            )
        except (subprocess.SubprocessError, OSError):
            yield None
            return
        if added.returncode != 0:
            yield None
            return
        try:
            yield worktree
        finally:
            try:
                _run_git(
                    ["git", "worktree", "remove", "--force", str(worktree)],
                    cwd=repo_dir, timeout=60,
                )
            except (subprocess.SubprocessError, OSError):
                pass


def _citation_verifiable(worktree: Path, citation: str) -> bool:
    """Whether *citation* (``"path/to/file.ext:123"`` or a bare path) names
    a real file inside *worktree* (#4481).

    A ``missing: false`` leg reply with no citation, or one pointing at a
    file that does not exist at the fetched commit, is exactly as
    unusable as no answer at all — the caller must treat it as
    inconclusive, never as a confirmed refutation taken on the model's
    word alone.
    """
    if not citation:
        return False
    path_part = citation.rsplit(":", 1)[0] if ":" in citation else citation
    try:
        root = worktree.resolve()
        candidate = (root / path_part).resolve()
    except OSError:
        return False
    return candidate.is_relative_to(root) and candidate.is_file()


@dataclass(frozen=True)
class _LegVerdict:
    """Outcome of :func:`_run_gap_verification_leg` parsed from its JSON
    reply — whether the call itself produced an answer this module trusts,
    separate from what that answer was (the same split
    :class:`_SymbolCheck` draws for the mechanical check, via its own
    ``checked`` flag)."""

    ran: bool
    # Fails toward "still a real gap", same posture as `_GapVerification.
    # real`'s own default — an unusable reply must never read as a
    # confirmed refutation.
    missing: bool = True
    citation: str = ""
    detail: str = ""


def _parse_gap_verification_leg(text: str) -> _LegVerdict:
    """Parse :func:`_run_gap_verification_leg`'s JSON reply.

    Never raises: an unparseable reply, a non-object, or a non-bool
    ``missing`` all read as ``ran=False`` — the call produced nothing this
    module can act on, which the caller then treats exactly like "the
    check itself could not run" and leaves the filing exactly as it was,
    rather than guess.
    """
    cleaned = (text or "").strip()
    fence = re.match(r"^```(?:json)?\s*\n(.*?)```\s*$", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, ValueError) as exc:
        return _LegVerdict(ran=False, detail=f"unparseable leg response: {exc}")
    if not isinstance(data, dict):
        return _LegVerdict(ran=False, detail="leg response was not a JSON object")
    missing = data.get("missing")
    if not isinstance(missing, bool):
        return _LegVerdict(ran=False, detail=f"leg returned invalid 'missing' {missing!r}")
    citation = str(data.get("citation") or "").strip()
    reasoning = str(data.get("reasoning") or "").strip()
    return _LegVerdict(ran=True, missing=missing, citation=citation, detail=reasoning)


def verify_pending_gap(
    pending: PendingGapVerification,
    *,
    config: "Config",
    leg_runner: Callable[..., str] | None = None,
) -> _GapVerification:
    """Re-check whether *pending*'s upstream gap is still real (#4481).

    Re-reads the upstream issue's OWN current title/body (never the
    downstream ledger's cached copy — an operator may have edited the
    issue since filing) and re-runs :func:`_verify_symbols` against it
    exactly as :func:`_verify_gap` did at filing time: a local checkout
    that did not exist then may exist now. Only when the issue names no
    checkable symbol at all does this fall back to *leg_runner* (default
    :func:`_run_gap_verification_leg`), a bounded, read-only investigative
    leg scoped to the upstream checkout — tests inject a stub so this
    never shells out to a real ``claude -p``.

    Same fail-toward-real posture as :func:`_verify_gap`: anything this
    could not actually confirm (an unresolvable repo, an unreadable issue,
    a check that could not run, an unparseable leg reply) comes back
    ``real=True`` with a non-empty ``note`` — a tool failure must never
    silently refute a real gap, and the caller treats a non-empty ``note``
    as "inconclusive, leave it exactly where it was" regardless of
    ``real``.
    """
    from coord import github_ops  # noqa: PLC0415

    upstream = _resolve_repo(config, pending.upstream_repo)
    if upstream is None:
        return _GapVerification(
            real=True,
            note=f"{pending.upstream_repo!r} is no longer a repo in coordinator.yml — not re-verified",
        )
    try:
        issue = github_ops.get_issue(upstream.github or upstream.name, pending.upstream_number)
    except Exception as exc:  # noqa: BLE001 — fail toward real, see docstring
        return _GapVerification(
            real=True,
            note=f"could not read {upstream.name}#{pending.upstream_number}: {exc}",
        )
    if not issue:
        return _GapVerification(
            real=True,
            note=f"could not read {upstream.name}#{pending.upstream_number} — empty response",
        )
    gap = UpstreamGap(
        repo=upstream.name, title=issue.get("title") or "", body=issue.get("body") or "",
    )
    symbols = _named_symbols(gap)
    if symbols:
        check = _verify_symbols(upstream, config, symbols)
        if check.checked:
            branch = upstream.default_branch or "main"
            if check.missing:
                return _GapVerification(
                    real=True,
                    detail=(
                        "named symbol(s) still confirmed missing from "
                        f"{upstream.name}@{branch}: "
                        + ", ".join(f"`{s}`" for s in check.missing)
                    ),
                )
            locations = "; ".join(
                f"`{s}` ({check.found_at[s]})" for s in symbols if s in check.found_at
            )
            return _GapVerification(
                real=False,
                detail=f"{locations} already on {upstream.name}@{branch} — not real",
            )
        return _GapVerification(
            real=True, note=f"re-verification could not run: {check.detail}",
        )

    # No checkable symbol named at all — the cheap mechanical check has
    # nothing to grep for; fall back to a bounded, read-only leg.
    from coord.revalidate import local_repo_dir  # noqa: PLC0415

    repo_dir = local_repo_dir(config, upstream.name)
    if repo_dir is None or not repo_dir.exists():
        return _GapVerification(
            real=True,
            note=f"no local checkout of {upstream.name} configured on this machine — not re-verified",
        )
    run_leg = leg_runner or _run_gap_verification_leg
    branch = upstream.default_branch or "main"
    with _fetched_leg_worktree(repo_dir, branch) as worktree:
        if worktree is None:
            return _GapVerification(
                real=True,
                note=(
                    f"could not fetch {upstream.name}@{branch} for leg "
                    "verification — not re-verified"
                ),
            )
        try:
            raw = run_leg(gap, cwd=worktree)
        except Exception as exc:  # noqa: BLE001 — fail toward real, see docstring
            return _GapVerification(real=True, note=f"verification leg failed: {exc}")
        verdict = _parse_gap_verification_leg(raw)
        if not verdict.ran:
            return _GapVerification(
                real=True, note=f"verification leg gave no usable answer: {verdict.detail}",
            )
        if verdict.missing:
            cite = f" ({verdict.citation})" if verdict.citation else ""
            return _GapVerification(
                real=True,
                detail=f"verification leg confirmed still missing{cite}: {verdict.detail}",
            )
        if not _citation_verifiable(worktree, verdict.citation):
            why = (
                "gave no citation" if not verdict.citation
                else f"cited {verdict.citation!r}, not found at {branch}"
            )
            return _GapVerification(
                real=True,
                note=(
                    f"verification leg claimed it is already present but {why} "
                    f"— treating as inconclusive, not refuted: {verdict.detail}"
                ),
            )
        return _GapVerification(
            real=False,
            detail=(
                f"verification leg found it already present ({verdict.citation}): "
                f"{verdict.detail}"
            ),
        )


def confirm_pending_gap(
    pending: PendingGapVerification, *, config: "Config", detail: str,
) -> tuple[bool, str]:
    """Act on a RE-CONFIRMED gap (#4481): drop the opt-out label, comment,
    and queue the upstream issue for drive — the coordinator confirmation
    :func:`_file_one`'s own docstring says this filing was always waiting
    on.

    Returns ``(enqueued_now, note)`` — *not* just the note — because
    :func:`_queue_upstream` (:func:`queue_prereq`) can legitimately decline
    to enqueue (the issue is already closed, or its row is already
    ``blocked``/``failed``/landed): the caller must report what actually
    happened, never assume "confirmed real" means "queued" (#4481).

    Raises on a hard failure (label drop, comment, enqueue) rather than
    swallowing it — the caller records that as an ``"error"`` outcome
    instead of silently reporting success for a mutation that did not
    actually happen (#2096: a gate must be able to fail).
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.board_doctor import STRANDED_PREREQ_OPT_OUT_LABEL  # noqa: PLC0415
    from coord.state import comment_on_issue  # noqa: PLC0415

    upstream = _resolve_repo(config, pending.upstream_repo)
    if upstream is None:
        raise RuntimeError(f"{pending.upstream_repo!r} is no longer a repo in coordinator.yml")
    github_ops.remove_issue_label(
        upstream.github or upstream.name, pending.upstream_number, STRANDED_PREREQ_OPT_OUT_LABEL,
    )
    comment_on_issue(
        upstream.name, pending.upstream_number,
        "## Board doctor: verified real\n\n"
        f"Independently re-checked this gap against {upstream.name}: {detail}\n\n"
        f"Queued for drive (`{STRANDED_PREREQ_OPT_OUT_LABEL}` dropped) — a worker "
        "is no longer withheld on this (#4481).",
        repo_github=upstream.github or None,
    )
    enqueued, note = _queue_upstream(
        upstream.name, pending.upstream_number, upstream_github=upstream.github or None,
    )
    return enqueued, f"confirmed real ({detail}); {note}"


def refute_pending_gap(pending: PendingGapVerification, *, config: "Config", detail: str) -> str:
    """Act on a REFUTED gap (#4481): close the upstream issue with the
    evidence and release the downstream row's `after=` edge to it —
    otherwise the dependent would wait on a now-closed issue forever, the
    same "open, not queued" shape #4480 already surfaces, just for a dep
    that will never open again.

    Returns a human-readable note. Raises on a hard failure (the close
    itself) rather than swallowing it, same reasoning as
    :func:`confirm_pending_gap`. A missing/already-released queue row or
    edge is tolerated (best-effort) — the close is the fact that matters
    most, and a stray edge is caught by #4480's own alerting if it somehow
    survives this.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.drive_queue import QueueEntry, write_queue_after  # noqa: PLC0415
    from coord.state import comment_on_issue, list_drive_queue  # noqa: PLC0415

    upstream = _resolve_repo(config, pending.upstream_repo)
    if upstream is None:
        raise RuntimeError(f"{pending.upstream_repo!r} is no longer a repo in coordinator.yml")
    github_ops.close_issue(
        upstream.github or upstream.name, pending.upstream_number,
        comment=(
            "## Board doctor: verified not real\n\n"
            f"Independently re-checked this gap against {upstream.name}: {detail}\n\n"
            "Closing — the downstream dependent's wait on this is released (#4481)."
        ),
        reason="not_planned",
    )
    note = ""
    try:
        entries = [QueueEntry.from_row(r) for r in list_drive_queue(pending.downstream_repo)]
        entry = next((e for e in entries if e.issue == pending.downstream_issue), None)
        if entry is not None and pending.dep_key in entry.after:
            write_queue_after(entry, [a for a in entry.after if a != pending.dep_key])
            note = f"; released {pending.dep_key} from {entry.key}'s after="
    except Exception as exc:  # noqa: BLE001 — best-effort, see docstring
        note = f"; could not release {pending.dep_key} from the downstream row: {exc}"
    try:
        downstream = _resolve_repo(config, pending.downstream_repo)
        comment_on_issue(
            pending.downstream_repo, pending.downstream_issue,
            f"Upstream gap {pending.dep_key} was re-checked and refuted: {detail}\n\n"
            "Closed as not planned; this issue's drive-queue row no longer waits "
            "on it (#4481).",
            repo_github=downstream.github if downstream is not None else None,
        )
    except Exception as exc:  # noqa: BLE001 — the upstream close already recorded why
        note += f"; downstream comment failed: {exc}"
    return f"refuted ({detail}); closed {upstream.name}#{pending.upstream_number}{note}"


def run_pending_gap_verify_sweep(*, config: "Config", dry_run: bool = False) -> list[dict]:
    """#4481 production entry point: verify and act on every pending
    upstream-gap filing (:func:`pending_gap_verification_candidates`) still
    stranding a queued dependent.

    Returns one dict per candidate — ``{"repo", "issue", "downstream_repo",
    "downstream_issue", "action", "detail"}`` with *action* one of
    ``"queued"``/``"would-queue"`` (confirmed real AND actually enqueued —
    :func:`confirm_pending_gap` can decline, e.g. the issue is already
    closed or its row is already ``blocked``/``failed``/landed, in which
    case this reports ``"not-queued"`` instead so a declined enqueue is
    never reported as "queued" (#4481)),
    ``"closed"``/``"would-close"`` (refuted), ``"inconclusive"`` (neither
    confirmed nor refuted this round — left exactly as it was) or
    ``"error"`` (an act step raised; the verdict is recorded, the mutation
    is NOT assumed to have happened).

    *dry_run* still runs the read-only verification and reports what it
    WOULD do, never mutating — the "classify, never mutate" contract every
    other sweep in :mod:`coord.board_doctor` keeps for its own *dry_run*.
    """
    results: list[dict] = []
    for pending in pending_gap_verification_candidates(config=config):
        verification = verify_pending_gap(pending, config=config)
        key = {
            "repo": pending.upstream_repo, "issue": pending.upstream_number,
            "downstream_repo": pending.downstream_repo,
            "downstream_issue": pending.downstream_issue,
        }
        if verification.note:
            results.append({**key, "action": "inconclusive", "detail": verification.note})
            continue
        if verification.real:
            if dry_run:
                results.append({**key, "action": "would-queue", "detail": verification.detail})
                continue
            try:
                enqueued, note = confirm_pending_gap(
                    pending, config=config, detail=verification.detail,
                )
            except Exception as exc:  # noqa: BLE001 — recorded, never raised
                results.append({**key, "action": "error", "detail": str(exc)})
                continue
            results.append(
                {**key, "action": "queued" if enqueued else "not-queued", "detail": note}
            )
        else:
            if dry_run:
                results.append({**key, "action": "would-close", "detail": verification.detail})
                continue
            try:
                note = refute_pending_gap(pending, config=config, detail=verification.detail)
            except Exception as exc:  # noqa: BLE001 — recorded, never raised
                results.append({**key, "action": "error", "detail": str(exc)})
                continue
            results.append({**key, "action": "closed", "detail": note})
    return results
