"""#2247: predicted file-overlap ORDERING for the drive queue.

``coord/brain.py``'s planning prompt tells an LLM not to assign two issues
that would touch the same files — but that rule lives on the ``coord plan`` →
``coord approve`` path, which unattended work never takes. The drive queue
dispatches through ``coord drive-queue add`` → ``tick`` → ``coord drive`` and
has never consulted it, so the queue would happily run two issues that edit
the same file; the collision only surfaced after one merged and the other had
burned its attempts (2026-08-14: quadraui #306/#307/#308/#309 all appending to
one test file; claude-coordinator #2230/#2234 both editing
``coord/drive_queue.py``).

This module is the *prediction* half. #1720's :mod:`coord.overlap_fence` is a
sibling but NOT the same thing: that one runs at dispatch, is advisory prose
in the worker's briefing, and never changes what runs when. This one runs at
enqueue and changes the ORDER.

THREE DESIGN RULES, all load-bearing:

1. **ORDER, never REFUSE.** A false-positive prediction that blocked a
   dispatch would be worse than the conflict it prevents — it stops work that
   would have been fine, for a reason nobody can verify. A false negative just
   returns us to today. So an overlap chains the newcomer ``--after`` the work
   already in flight (a flag the queue already has) and says why. Serializing
   costs latency; refusing costs work.

2. **Check a guess against GROUND TRUTH where one exists.** Work already in
   flight has a real diff — one compare call away via
   :func:`coord.github_ops.get_compare_files`, the same seam #1720 uses. So
   only ONE side of the comparison is a guess. Where the other side is *also*
   only queued (no branch yet), this module compares DECLARED file lists only
   — both authors wrote the list down; that is two statements, not two
   guesses. It never infers a footprint from prose.

3. **No prediction is a valid answer.** An issue with no ``## Files`` block
   and no in-flight branch yields an empty :class:`Prediction`, and the caller
   behaves exactly as it did before this module existed. Every fetch here
   fails open to "no prediction" — an unreachable board, an unreadable body, a
   force-pushed branch: none of them may change an enqueue.

DELIBERATELY NOT IMPLEMENTED: graph-derived prediction. The issue lists
``graphify`` as a second source for a candidate's file list, below the
author's own declaration. The seam for it is
:func:`collect_candidate_files`'s ``extra_sources`` argument; nothing wires
one up yet, because rule 3 says a missing prediction is fine and a *bad* one
is not. Ship the cheap, exact source first and let the recorded accuracy
(see :func:`classify_outcome`) justify adding a fuzzier one.

DELIBERATELY NOT IMPLEMENTED (#2601): a hardcoded exclusion list for
"universal" directory tokens (``tests/``, ``docs/``) that every issue touches.
It was considered — #2601 found that a single bare ``tests/`` declaration
chained one issue behind fourteen others that each named a specific,
disjoint file — but excluding it outright would make rule 1 lie: those
fourteen ARE what :func:`paths_overlap`'s directory rule says they are, a
match. The chosen fix is :func:`fanout_warnings`, which leaves the ORDER
alone and instead tells the author their token was too broad to carry much
signal, so they can narrow it on the next ``add``.

#2602: a squash-merged branch is a permanent false candidate, not a stale
one. :func:`inflight_assignments` deliberately widens past ``status ==
"running"`` to include ``status == "done"`` — a worker that finished but
whose PR has not merged yet is exactly the collision this feature exists to
catch, and the ``status`` field genuinely lags: the flip to ``"merged"``
happens later, in ``coord/reconcile.py``, gated on a live GitHub read. In the
gap, a ``"done"`` assignment whose branch has ALREADY landed (issue closed,
PR merged) reads exactly like one that is still in flight — and unlike the
gap itself, that reading never heals: this fleet's mandated squash-merge
policy means the branch head is never an ancestor of the base branch, so
``main...branch`` keeps returning the full original file list forever, not
just until the next sync. #2247's rule 2 ("check a guess against ground
truth") is intact — the diff IS real — but it answers the wrong question,
because the candidate SET it was asked about is stale. :func:`inflight_footprints`
is therefore the one place that runs a POSITIVE liveness check —
``github_ops.work_is_terminal`` (issue closed OR PR merged) — against every
candidate before trusting its diff. Not ancestry (broken by squash-merge,
above); not widening :data:`LANDED_STATUSES` to include ``"done"`` (that
would also exclude the finished-but-unmerged case this module exists to
catch — see that constant's own docstring).

#2603: a prediction that only ever shows its CONCLUSION is indistinguishable
from a stale one at the one moment an operator can act on it — enqueue time.
The inputs were always computed (this module has carried them since #2247)
but never carried past the point they were used, so :class:`Footprint` and
:class:`Overlap` now also record ``head_sha`` (the branch compare's actual
commit, from :func:`inflight_footprints`'s new ``head_sha_fetcher`` seam),
``synced_at`` (when a ``declared`` footprint's cached body was last synced —
wired up by the caller, since only it has the DB connection to answer that),
and ``liveness_checked`` (whether #2602's terminal check actually RAN, vs.
raised and fell open to "still in flight" — the one case where "not excluded"
does not mean "confirmed open"). :meth:`Overlap.describe` renders the branch
detail because it is pure data with no wall-clock dependency; the cached-body
age is a relative-time string and is therefore the CLI layer's job (see
``coord.commands.drive_queue``), the same split that module already draws
for the candidate's own staleness note.

#3395: this module already predicted against every non-terminal QUEUED entry,
not just in-flight branches (:func:`coord.commands.drive_queue._predict_overlap`
builds :class:`Footprint`\\ s from both) — the gap was DIRECTION, not
coverage. Chaining every overlap the newcomer's own ``--after`` is only
correct when the newcomer runs SECOND. When it is inserted ahead of an
already-queued, not-yet-dispatched entry it overlaps with (``--position``
placing it before that entry's slot), chaining it after that entry as well
would force it to run LAST despite the operator's own ordering — while the
incumbent, now scheduled to run FIRST, sails past the newcomer's fresher
files with no edge stopping it, exactly vimcode#1117/#1090's shape.
:func:`overlap_would_run_before` answers "who runs first" as a pure position
comparison; :meth:`Overlap.describe_reversed` renders the edge the other way
round when the answer says to reverse it. The decision of WHICH overlaps to
reverse still lives in ``coord.commands.drive_queue`` (it needs the queue's
positions and the write path to apply an edge onto an entry other than the
one being added), so this module only supplies the pure primitives.

#4304: ``paths_overlap``'s directory rule treats a changelog-fragment
directory (``changelog.d/``) exactly like any other directory declaration —
but a fragment directory's whole point is that every issue adds a NEW file
named after its own number (``changelog.d/3193.fixed.md``), so two such
files can never textually conflict even though the directory rule says they
do. Two independent fixes, because the two shapes this module sees carry
different evidence:

* **Ground truth (branch footprints).** A real compare already says which
  paths were ADDED (git status ``A``, see :func:`inflight_footprints`'s new
  ``added_files_fetcher``) versus merely touched. An added path is never
  matched through the directory rule — only an identical path counts — so a
  candidate's bare ``changelog.d/`` declaration no longer swallows another
  branch's brand-new fragment file. This is deliberately not scoped to
  fragment directories specifically: ANY newly added file is, by
  construction, not something another issue could already share.
* **Declared vs. declared (no branch yet).** There is no diff to ask, so
  :func:`fragment_directories` instead asks the base branch's tracked tree:
  a directory where every file besides a README matches the per-issue
  ``NNN.suffix`` shape (or has no tracked files at all) is classified a
  fragment directory, and a directory-rule match against one is dropped —
  :func:`is_fragment_directory_listing` is the pure predicate, scoped
  exactly to this one shape so #2601's ordinary directories (``tests/``,
  ``docs/``) are completely unaffected.

Both land through the same seam: :func:`_intersect` takes the dropped
reason as data (``other_added`` / ``fragment_dirs``), :func:`predict_overlap`
diffs the suppressed result against the un-suppressed one to record what
it dropped, and :data:`Prediction.fragment_drops` /
:func:`fragment_directory_notes` carry that to `coord drive-queue add`'s
output — rule 1 still holds, a drop only removes a false edge, it never
adds a refusal.

#4154: an intersection that falls ENTIRELY on a repo's declared
``integration_surfaces`` paths (#4151 — a mechanically-derived file like a
ratchet-test fixture or a generated baseline, regenerated from source rather
than hand-edited) is not a real collision between two branches' own work; it
is two branches both touching the same derived artifact, which #4152's
mechanical conflict resolution already untangles without a worker leg. Rule
1 still holds — this does not add a NEW way to refuse an edge, it narrows
what counts as an intersection in the first place, the same way `exclude_keys`
already does. :func:`_intersect` takes the declared surface paths as an
optional, purely-data argument (never a config/DB read of its own — callers
that have :class:`coord.models.IntegrationSurface`\\ s flatten their `paths`
before passing them in) and returns an EMPTY hit list when every matched path
is covered; a hit list with even one non-surface path is untouched, because
that one file is still real, uncovered work. :func:`predict_overlap` threads
the same ``surface_paths`` through to every footprint it compares against —
dropping the resulting empty-hit overlap via the existing ``if hits:`` guard,
not a new code path — so a candidate whose ONLY overlap with an in-flight
branch is a surface file now yields a falsy prediction with no overlaps for
that footprint (rule 3: no prediction, not a refusal), exactly as if the two
branches had never touched the same file at all. :func:`classify_outcome`
does not take this parameter: scoring a PAST prediction against the real
diffs is a different question ("was the recorded claim true") from
ordering a NEW one, and widening that signature was not asked for here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

from coord.drive_state import WORK_LIKE
from coord.drive_queue import entry_key

# Statuses whose branch can no longer collide with a newcomer — see
# :func:`inflight_assignments`. A subset of
# ``coord.drive_state.TERMINAL_STATUSES``: that set counts ``done`` as
# terminal (the tick's question is "is this issue still being worked"), and
# ``done`` is precisely the state a finished-but-unmerged PR sits in.
LANDED_STATUSES = frozenset(
    {
        "merged", "cancelled", "advisory", "refused_policy", "refused_premise",
        "needs_decomposition", "failed",
    }
)

# Where one side's file list came from. Recorded on every overlap so a later
# reader can weigh a branch-vs-declared match (half ground truth) differently
# from a declared-vs-declared one (two statements of intent).
SOURCE_BRANCH = "branch"
SOURCE_DECLARED = "declared"

# Audit-log coordinates for the events this feature emits. All three are
# business tier: an order change to real dispatched work is a board decision,
# not tick housekeeping, and it must survive `audit.level = business`.
AUDIT_CATEGORY = "drive-queue"
EVENT_PREDICTED = "overlap_predicted"
EVENT_SCORED = "overlap_scored"
#: A PREDICTED ``after=`` edge dropped by the board-doctor sweep because its
#: target can no longer land soon (dequeued, blocked, parked, or stuck
#: behind one of those transitively). See
#: ``coord.drive_queue.record_predicted_after_drop``.
EVENT_PREDICTED_DROPPED = "overlap_predicted_dropped"
#: #4263: an operator-declared `--after` edge explicitly marked
#: `--order-only` at `add` time — a real edge, just not a real dependency.
#: See :func:`order_only_after_targets` and
#: ``coord.commands.drive_queue._record_order_only_after``, this feature's
#: write path.
EVENT_ORDER_ONLY = "order_only_after"
#: An ORDER-ONLY ``after=`` edge dropped by the board-doctor sweep because
#: its target can no longer land soon — the `--order-only` twin of
#: :data:`EVENT_PREDICTED_DROPPED`. See
#: ``coord.drive_queue.record_order_only_after_drop``.
EVENT_ORDER_ONLY_DROPPED = "order_only_after_dropped"

# Outcome verdicts from :func:`classify_outcome`.
OUTCOME_CONFIRMED = "confirmed"
OUTCOME_FALSE_POSITIVE = "false-positive"
OUTCOME_UNKNOWN = "unknown"


# ── declared-file parsing ────────────────────────────────────────────────────
#
# The one prediction source that is not a guess: an explicit block the issue
# author wrote. Recognised forms, all of which the refinement / new-issue chat
# paths can emit without a schema:
#
#     ## Files                     ### Files touched            Files:
#     - `coord/drive_queue.py`     * coord/drive_queue.py       files: a.py, b.py
#     - coord/state.py               tests/test_x.py
#
# and a fenced block under such a heading. Anything else — prose, a sentence
# that merely mentions a filename — is NOT a declaration and yields nothing.

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*files\b\s*:?\s*(.*)$", re.IGNORECASE)
_INLINE_RE = re.compile(r"^\s{0,3}(?:\*\*)?files(?:\s+\w+)?(?:\*\*)?\s*:\s*(.*)$", re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s{0,6}[-*+]\s+(.*)$")
_FENCE_RE = re.compile(r"^\s{0,3}```")
_ANY_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")

# Cheap sanity bound: a path token longer than this is prose that happened to
# contain no space, never a repo path.
_MAX_PATH_LEN = 240


def _clean_path(token: str) -> str:
    """Normalise one candidate path token, or ``""`` if it isn't one.

    Conservative on purpose (rule 3): every rejection here costs at most a
    prediction we didn't have before, while every false acceptance would
    serialize unrelated work.
    """
    text = str(token or "").strip()
    # A bullet may carry a trailing explanation: "`a/b.py` — why". Take the
    # first whitespace-delimited token; the rest is prose by construction.
    text = text.split()[0] if text.split() else ""
    # ONE combined strip, not a sequence of them: "`a.py`," needs the comma
    # and the backtick taken off in either order, and two ordered strips only
    # ever get one of those cases right.
    text = text.strip(" \t`\"'()[]<>,;:*")
    text = text.lstrip("/")
    while text.startswith("./"):
        text = text[2:]
    if not text or len(text) > _MAX_PATH_LEN:
        return ""
    if text.lower().startswith(("http://", "https://")):
        return ""
    if "#" in text:  # an issue reference ("#2247"), not a path
        return ""
    # A repo path has a directory separator or an extension. "TODO" doesn't.
    if "/" not in text and "." not in text:
        return ""
    if text in {".", "..", "/"} or set(text) == {"."}:
        return ""
    return text


# #3258: a label prefix inside a ## Files block that names one purpose.
# `Touch:` declares files IN scope and is parsed exactly like an inline
# `Files:` line (comma/whitespace-separated, so it also fixes "multiple paths
# on one bullet" — the split just never ran on a bulleted line before).
# `Forbidden:` declares files OUT of scope and must NEVER be read as a
# declaration — recognised (so it doesn't look like prose and end the block)
# but always yields zero paths.
_LABEL_RE = re.compile(r"^\s*(touch|forbidden)\s*:\s*(.*)$", re.IGNORECASE)

# #3258: a markdown table row — `| coord/foo.py | why |`. Only the first cell
# is ever read as a path; a header (`| File | Why |`) or separator
# (`|---|---|`) row yields no path (neither cell has a `/` or `.`) but is
# still a RECOGNISED table line, so it doesn't end the block either.
_TABLE_ROW_RE = re.compile(r"^\s{0,3}\|")


def _table_cell(line: str) -> str:
    """The first non-empty cell of a ``| a | b |``-shaped row, or ``""``."""
    parts = [p.strip() for p in line.strip().strip("|").split("|")]
    return parts[0] if parts else ""


def _parse_entry(text: str) -> tuple[list[str], bool]:
    """One bullet's or bare line's paths, plus whether the line was
    RECOGNISED at all (as opposed to prose).

    A recognised-but-empty line (``Forbidden: ...``) must not be mistaken for
    prose by the caller — see the two ``collected``-gated branches in
    :func:`parse_declared_files` for why that distinction is what lets
    prose-before-the-first-entry (#3258 shape 1) be skipped instead of
    ending the block, while prose AFTER a real entry still ends it exactly
    as before.
    """
    label = _LABEL_RE.match(text)
    if label is not None:
        verb, rest = label.group(1).lower(), label.group(2)
        if verb == "forbidden":
            return [], True
        paths = [p for p in (_clean_path(c) for c in re.split(r"[,\s]+", rest)) if p]
        return paths, True
    cleaned = _clean_path(text)
    if cleaned:
        return [cleaned], True
    return [], False


def parse_declared_files(body: str | None) -> list[str]:
    """File paths the issue author explicitly declared, in declaration order.

    Returns ``[]`` for a body with no recognised block — which is the common
    case and an entirely valid answer (rule 3). Never raises: a malformed
    body degrades to "no declaration", not to an exception on the enqueue
    path.
    """
    try:
        lines = str(body or "").splitlines()
    except Exception:  # noqa: BLE001 — a body is never worth an exception here
        return []

    out: list[str] = []
    seen: set[str] = set()

    def take(path: str) -> None:
        if path and path not in seen:
            seen.add(path)
            out.append(path)

    def take_inline(rest: str) -> None:
        for chunk in re.split(r"[,\s]+", rest or ""):
            take(_clean_path(chunk))

    index = 0
    while index < len(lines):
        line = lines[index]
        heading = _HEADING_RE.match(line)
        inline = None if heading else _INLINE_RE.match(line)
        if heading is None and inline is None:
            index += 1
            continue

        take_inline((heading or inline).group(1))
        index += 1
        in_fence = False
        collected = False
        # Consume the block: bullets, fenced lines, table rows and bare
        # paths. Stop at the next heading, or at the first UNRECOGNISED
        # (plainly prose) line — but only once something real has already
        # been collected (#3258 shape 1): an explanatory sentence BETWEEN the
        # heading and the actual list is skipped rather than ending the block
        # before a single bullet is read. Prose AFTER a real entry still ends
        # the block exactly as before — that asymmetry is what keeps a
        # trailing paragraph from being swallowed (see the existing test for
        # it).
        while index < len(lines):
            entry = lines[index]
            if _FENCE_RE.match(entry):
                in_fence = not in_fence
                index += 1
                continue
            if in_fence:
                cleaned = _clean_path(entry)
                if cleaned:
                    take(cleaned)
                    collected = True
                index += 1
                continue
            if not entry.strip():
                index += 1
                continue
            if _ANY_HEADING_RE.match(entry):
                break
            bullet = _BULLET_RE.match(entry)
            if bullet is not None:
                paths, recognized = _parse_entry(bullet.group(1))
                for path in paths:
                    take(path)
                if paths:
                    collected = True
                elif not recognized and collected:
                    break
                index += 1
                continue
            if _TABLE_ROW_RE.match(entry):
                cleaned = _clean_path(_table_cell(entry))
                if cleaned:
                    take(cleaned)
                    collected = True
                index += 1
                continue
            paths, recognized = _parse_entry(entry)
            for path in paths:
                take(path)
            if paths:
                collected = True
                index += 1
                continue
            if recognized:
                # Recognised-but-empty (e.g. a bare `Forbidden: ...` line) —
                # structural, not prose; keep scanning without ending the
                # block.
                index += 1
                continue
            if collected:
                break
            index += 1
    return out


def has_files_heading(body: str | None) -> bool:
    """Whether *body* has a recognised ``## Files`` heading or inline
    ``Files:`` declarator — independent of whether anything under it parses.

    #3258: this is what lets :func:`malformed_files_warning` tell "no
    declaration" (silence is correct — rule 3) apart from "a declaration was
    attempted and nothing in it parsed" (silence was the bug). Keys off the
    SAME two regexes :func:`parse_declared_files` starts a block on, so the
    two can never disagree about what counts as an attempt.
    """
    try:
        lines = str(body or "").splitlines()
    except Exception:  # noqa: BLE001 — an unreadable body is just "no heading"
        return False
    return any(_HEADING_RE.match(line) or _INLINE_RE.match(line) for line in lines)


def malformed_files_warning(body: str | None) -> str:
    """#3258: the line `add` should print when a Files declaration was
    attempted but parsed to zero paths.

    Purely advisory — it never changes the ORDER (rule 1), the same posture
    :func:`fanout_warnings` takes for a declaration that is too broad rather
    than too malformed to carry any signal. Returns ``""`` both for the
    common case (no heading at all — nothing to warn about) and the success
    case (it parsed fine), so a caller can append the result unconditionally.
    """
    if parse_declared_files(body):
        return ""
    if not has_files_heading(body):
        return ""
    return (
        "warning: this issue has a `## Files` heading but it parsed to zero "
        "paths (#3258) — it will NOT be used to order this entry against "
        "other in-flight work. Supported shapes: one path per bullet or "
        "line, a `Touch:` (or `Forbidden:`) label per line, or a markdown "
        "table with the path as the first column."
    )


# ── footprints ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Footprint:
    """One side of a comparison: whose files these are and how we know.

    ``head_sha`` / ``synced_at`` / ``liveness_checked`` are #2603's
    provenance fields — none of them change what a footprint MATCHES, only
    what a later reader can tell about how current the match was. All three
    default to "unknown"/"assume current" so every existing caller that
    builds a ``Footprint`` by hand (mostly tests) keeps working unchanged.
    """

    key: str
    issue_number: int
    files: tuple[str, ...]
    source: str = SOURCE_DECLARED
    branch: str = ""
    # #2603: the branch compare's actual commit — set only for `branch`
    # footprints, and only when the fetch succeeds (fails open to "").
    head_sha: str = ""
    # #2603: unix timestamp the `declared` footprint's cached issue body was
    # last synced, or `None` when the caller didn't wire one up (or the body
    # was never synced). Only ever set for `declared` footprints — a
    # `branch` footprint's freshness is the head SHA above, not a body sync.
    synced_at: float | None = None
    # #2603: whether #2602's terminal (closed/merged) check actually RAN for
    # this branch, as opposed to raising and falling open to "still in
    # flight". `True` by default — a `declared` footprint never runs that
    # check at all, so "checked" is vacuously true for it.
    liveness_checked: bool = True
    # #4304: the subset of `files` the branch's compare recorded as ADDED
    # (git status "A"), rather than modified/deleted/renamed. Only ever
    # populated for a `branch` footprint — see `inflight_footprints`'s
    # `added_files_fetcher`; a `declared` footprint has no diff to ask, and
    # defaults to empty like every provenance field above when a caller
    # builds one by hand. `_intersect` matches an added path ONLY by exact
    # equality, never through `paths_overlap`'s directory rule: two
    # different brand-new files were never the same work just because they
    # landed in the same directory (the changelog.d/<N>.fixed.md shape).
    added: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Overlap:
    """A predicted collision with ONE other piece of work."""

    key: str
    source: str
    files: tuple[str, ...]
    branch: str = ""
    head_sha: str = ""
    synced_at: float | None = None
    liveness_checked: bool = True

    def describe(self) -> str:
        shown = ", ".join(f"`{f}`" for f in self.files[:3])
        if len(self.files) > 3:
            shown += f" (+{len(self.files) - 3} more)"
        return f"{self.key} [{self.source}]{self._provenance()}: {shown}"

    def _provenance(self) -> str:
        """#2603: what a `[branch]` edge actually compared, appended AFTER
        the `[source]` tag rather than inside it — `[branch]` / `[declared]`
        is matched verbatim as the whole tag by existing callers (and their
        tests); this is additive detail, not a tag rename.

        Declared-source freshness (the cached body's age) needs a wall
        clock this pure module deliberately doesn't touch — see the module
        docstring — so it isn't rendered here; the CLI layer adds it as a
        separate note from `synced_at` when it's set.
        """
        if self.source != SOURCE_BRANCH or not self.branch:
            return ""
        sha = f"@{self.head_sha[:7]}" if self.head_sha else ""
        stale = ", liveness check failed" if not self.liveness_checked else ""
        return f" ({self.branch}{sha}{stale})"

    def describe_reversed(self, new_key: str) -> str:
        """#3395: the same rendering as :meth:`describe`, but for the
        REVERSED chaining direction rule 2 requires when a newcomer is
        positioned AHEAD of the entry this overlap names.

        :meth:`describe` reads as "the OTHER entry, which the candidate is
        chained after" — correct when the candidate runs second. Here it is
        the other way around: ``self.key`` (the entry already sitting in the
        queue) is the one that must now wait, and *new_key* is the newcomer
        it waits ON. Only ever called for a :data:`SOURCE_DECLARED` overlap
        (see :func:`overlap_would_run_before`'s caller) — a `[branch]` edge
        is already running and can never be the one reversed.
        """
        shown = ", ".join(f"`{f}`" for f in self.files[:3])
        if len(self.files) > 3:
            shown += f" (+{len(self.files) - 3} more)"
        return f"{self.key} --after {new_key} [{self.source}]{self._provenance()}: {shown}"


@dataclass(frozen=True)
class Prediction:
    """What :func:`predict_overlap` concluded. Empty == "no prediction"."""

    predicted_files: tuple[str, ...] = ()
    overlaps: tuple[Overlap, ...] = ()
    # #4304: ``(other_key, dropped_paths)`` pairs — candidate paths a plain
    # :func:`paths_overlap` directory-rule match found against *other_key*,
    # but which the added-file / fragment-directory rule says were never
    # the same work, so no :class:`Overlap` was recorded for them. Never
    # changes the ORDER (rule 1 untouched by this field) — it is purely the
    # explainability trail :func:`fragment_directory_notes` renders for
    # `coord drive-queue add`'s output, so a dropped false positive reads
    # differently from "never matched at all".
    fragment_drops: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __bool__(self) -> bool:
        return bool(self.overlaps)

    @property
    def after_keys(self) -> tuple[str, ...]:
        return tuple(o.key for o in self.overlaps)

    @property
    def reason(self) -> str:
        """The sentence recorded on the entry and echoed to the operator.

        Names the files AND the other entry, because "ordered after #123" with
        no cause is exactly the kind of unexplained sequencing an operator
        deletes at 2am. #2603: also names the CANDIDATE's own declared files,
        because "these collide" is only checkable when both sides of the
        claim are visible — before this, `predicted_files` was computed and
        persisted (`audit_details`) but never shown to the operator reading
        this line.
        """
        if not self.overlaps:
            return ""
        own = ", ".join(f"`{f}`" for f in self.predicted_files[:3])
        if len(self.predicted_files) > 3:
            own += f" (+{len(self.predicted_files) - 3} more)"
        return (
            "predicted file overlap (#2247) — ordered --after "
            + "; ".join(o.describe() for o in self.overlaps)
            + f" | this entry's own declared files: {own}"
        )

    def audit_details(self) -> dict[str, Any]:
        """The JSON payload recorded with :data:`EVENT_PREDICTED`.

        Carries both sides' file lists, not just the verdict: scoring the
        prediction later (:func:`classify_outcome`) needs to know what was
        claimed, and a verdict with no claim behind it cannot be checked.
        #2603: also carries each overlap's provenance (head SHA / cache
        sync time / liveness-check success) so a later reader — a human
        auditing an old prediction, or a future `overlap-report` extension —
        can tell how current the claim was, not just what it claimed.
        """
        return {
            "predicted_files": list(self.predicted_files),
            "overlaps": [
                {
                    "key": o.key,
                    "source": o.source,
                    "branch": o.branch,
                    "head_sha": o.head_sha,
                    "synced_at": o.synced_at,
                    "liveness_checked": o.liveness_checked,
                    "files": list(o.files),
                }
                for o in self.overlaps
            ],
            "after": list(self.after_keys),
        }


def fragment_directory_notes(prediction: Prediction) -> list[str]:
    """One line per footprint whose directory-rule match against this
    candidate was dropped as a fragment-directory / added-file false
    positive — see :data:`Prediction.fragment_drops`.

    Same advisory posture as :func:`fanout_warnings`: the match is already
    gone from `prediction.overlaps` (or never applied a `--after` edge),
    this only says so, so the drop stays explainable instead of reading
    like the two sides never overlapped at all. The wording stays agnostic
    between the two reasons a path can land in `fragment_drops` — a brand
    new file on the other branch, or a declared fragment directory — since
    either way the point is the same: a directory-rule hit that was never
    actually shared work.
    """
    out: list[str] = []
    for key, dropped in prediction.fragment_drops:
        shown = ", ".join(f"`{p}`" for p in dropped[:3])
        if len(dropped) > 3:
            shown += f" (+{len(dropped) - 3} more)"
        out.append(
            f"note: dropped a predicted overlap with {key} — "
            f"{shown} matched a directory rule but is new, per-issue work, "
            "not shared with this candidate"
        )
    return out


def paths_overlap(left: str, right: str) -> bool:
    """Whether two declared/actual paths name the same work.

    Exact match, plus a directory declaration (``coord/dashboard/``) covering
    everything beneath it — the one generalisation an author can write down
    unambiguously. No globbing: a guess about what ``tests/*`` matches is a
    guess, and this module does not make those.
    """
    if not left or not right:
        return False
    if left == right:
        return True
    if left.endswith("/") and right.startswith(left):
        return True
    return bool(right.endswith("/") and left.startswith(right))


# #4304: a fragment file is named after its own issue and nothing else —
# `3193.fixed.md`, `3224.added`. Permissive on the suffix (any run of
# letters/digits/dots/dashes/underscores after the first dot): the one
# invariant every such naming convention shares is "digits, then a dot,
# then a type", never a name two issues could plausibly BOTH write.
_FRAGMENT_FILE_RE = re.compile(r"^\d+\.[A-Za-z][A-Za-z0-9_.\-]*$")
_README_LIKE_RE = re.compile(r"^readme(\.[A-Za-z0-9]+)?$", re.IGNORECASE)


def is_fragment_directory_listing(names: Iterable[str], *, has_subdirs: bool = False) -> bool:
    """#4304: whether a directory is consistent with a changelog-fragment-
    style directory: every tracked FILE apart from a README matches the
    per-issue ``\\d+.suffix`` shape, or there are no tracked files besides a
    README (or none at all) — AND the directory holds no subdirectory.

    *names* are tracked filenames directly under the directory, the same
    shape :func:`coord.github_ops.list_repo_dir` returns (files only). That
    call silently drops subdirectories, so a dir-only tree such as
    ``crates/`` or ``src/`` would otherwise come back as ``[]`` and get
    misclassified as a fragment directory even though it holds real tracked
    files further down. *has_subdirs* carries that missing half of the
    listing — :func:`coord.github_ops.list_repo_subdirs` — in; any
    subdirectory disqualifies the directory outright, regardless of what
    the files at this level are named.

    A pure predicate over plain data on purpose — the base-branch listing
    itself is fetched by :func:`fragment_directories`; this is the half a
    test can drive without faking `gh`.
    """
    if has_subdirs:
        return False
    non_readme = [
        str(n or "").strip() for n in (names or ()) if not _README_LIKE_RE.match(str(n or "").strip())
    ]
    non_readme = [n for n in non_readme if n]
    if not non_readme:
        return True
    return all(_FRAGMENT_FILE_RE.match(n) for n in non_readme)


# ``(repo_github, base_branch, directory) -> (tracked filenames directly
# under *directory*, whether it also holds any subdirectory) on
# *base_branch*, or None on failure`` — injectable for tests.
FragmentDirListingFetcher = Callable[[str, str, str], "tuple[list[str], bool] | None"]


def _default_fragment_dir_listing_fetcher(
    repo_github: str, base_branch: str, directory: str,
) -> tuple[list[str], bool] | None:
    from coord import github_ops  # noqa: PLC0415

    directory = directory.rstrip("/")
    try:
        files = github_ops.list_repo_dir(repo_github, directory, base_branch)
        subdirs = github_ops.list_repo_subdirs(repo_github, directory, base_branch)
    except RuntimeError:
        return None
    return files, bool(subdirs)


def fragment_directories(
    directories: Iterable[str],
    repo_github: str,
    base_branch: str,
    *,
    listing_fetcher: FragmentDirListingFetcher | None = None,
) -> frozenset[str]:
    """#4304: which of *directories* (trailing-slash tokens) are
    changelog-fragment-style directories on *base_branch* right now.

    Fails open PER DIRECTORY, same posture as every other fetch in this
    module: a listing failure, or a directory that genuinely isn't one,
    simply leaves that token OUT of the result — :func:`paths_overlap`'s
    ordinary directory rule then stays in force for it, which is at worst
    today's behaviour (rule 1), never a missed real collision.
    """
    fetch = listing_fetcher or _default_fragment_dir_listing_fetcher
    out: set[str] = set()
    for d in dict.fromkeys(str(p) for p in (directories or ()) if p):
        if not d.endswith("/"):
            continue
        try:
            result = fetch(repo_github, base_branch, d)
        except Exception:  # noqa: BLE001 — a bad listing excludes this token only
            result = None
        if result is None:
            continue
        names, has_subdirs = result
        if is_fragment_directory_listing(names, has_subdirs=has_subdirs):
            out.add(d)
    return frozenset(out)


def overlap_would_run_before(
    new_position: int | None,
    other_position: int,
    *,
    previous_position: int | None = None,
) -> bool:
    """#3395: would the entry landing at *new_position* dispatch BEFORE the
    already-queued entry sitting at *other_position*?

    This is rule 2 of the issue's fix, in its testable pure form: an overlap
    against a `[declared]` (still-queued, not-yet-dispatched) entry must be
    chained the NORMAL way (newcomer ``--after`` the incumbent) UNLESS the
    newcomer is being inserted ahead of it in queue order — in which case the
    edge has to run the other way, or the incumbent's stale files would
    collide with a newcomer that starts first. The caller
    (`coord.commands.drive_queue._partition_overlap_after`) is what decides
    WHICH direction to apply based on this answer; this function only answers
    "who runs first".

    ``new_position=None`` means "appends at the tail" — `coord.state.
    enqueue_drive_queue`'s own contract for an omitted ``--position`` — which
    can never be ahead of anything already queued, so this is unconditionally
    ``False``. A tie (``new_position == other_position``) resolves to
    ``True``: inserting AT an occupied slot pushes the incumbent back one
    (`coord.state._move_drive_queue_entry_local`'s renumbering), so the
    newcomer is the one that ends up running first.

    ``previous_position`` is the entry's OWN position before this call, when
    it is already queued and being repositioned (``None`` for a brand-new
    entry). `_move_drive_queue_entry_local` implements a reposition as
    remove-then-reinsert: removing the entry from its old slot shifts every
    entry that was originally AFTER it down by one index, before the entry
    is reinserted at the clamped destination. `other_position` (taken from
    the pre-write snapshot) does not reflect that shift, so comparing it
    directly against `new_position` is only correct when nothing was
    removed first — i.e. a brand-new entry, where `previous_position` is
    `None`. When repositioning, and `other_position` was originally after
    `previous_position` (the entry's own old slot), the removal already
    moved `other` one slot earlier — accounted for here by comparing against
    ``other_position - 1`` instead. Getting this backwards does not just
    miss an edge (the pre-#3395 failure mode) — it applies the REVERSE edge,
    ordering the entry that will actually dispatch first to wait on the one
    that dispatches second.
    """
    if new_position is None:
        return False
    if previous_position is not None and other_position > previous_position:
        other_position -= 1
    return int(new_position) <= int(other_position)


def _surface_covers(path: str, surface: str) -> bool:
    """Whether a declared ``integration_surfaces`` path covers *path*.

    Directed, unlike :func:`paths_overlap`: a surface covers a path only
    when they are identical, or *surface* is a directory declaration
    (trailing slash) that *path* sits under. The reverse — *path* being a
    directory that happens to contain *surface* — does NOT count, because
    that shape is a coarse ``## Files`` declaration (``scripts/``) that
    also covers real, non-surface work (``scripts/deploy.py``) the surface
    itself says nothing about; only the narrower side of the relationship
    is evidence that the matched path is purely the mechanical artifact.
    """
    if not path or not surface:
        return False
    if path == surface:
        return True
    return bool(surface.endswith("/") and path.startswith(surface))


def shared_surface(
    left_files: Sequence[str], right_files: Sequence[str], surface_paths: Sequence[str],
) -> str | None:
    """The first declared ``integration_surfaces`` path (#4151) that
    *both* file lists have at least one file under, or ``None`` when none
    does (#4226).

    The POSITIVE counterpart to :func:`predict_overlap`'s own
    ``surface_paths=`` handling: there, a match confined to a declared
    surface is evidence the "collision" is just shared mechanical
    regen/check noise, so it is DROPPED from the predicted overlap rather
    than ordering one side after the other. Here, two issues both
    declaring files under the SAME surface (a schema, a trait
    implementation list, a ratchet-test fixture) is exactly the opposite
    signal — real, shared-contract coupling a tranche candidate scan
    (`coord.preflight_size.propose_tranche`) wants to find, even when the
    two sides' declared files otherwise have no plain overlap at all.
    Reuses :func:`_surface_covers` — the one function that already answers
    "does this surface cover this path" — rather than a second, directed
    containment check of its own (#2096).

    Checked in *surface_paths*' own order; the first surface satisfied by
    at least one file on EACH side wins — a caller that cares which file
    on each side matched can re-derive it from the returned surface via
    the same :func:`_surface_covers` check.
    """
    for surface in surface_paths or ():
        if not surface:
            continue
        if any(_surface_covers(f, surface) for f in left_files or ()) and any(
            _surface_covers(f, surface) for f in right_files or ()
        ):
            return surface
    return None


def _path_match(
    path: str, other: str, *, other_added: frozenset[str], fragment_dirs: frozenset[str],
) -> bool:
    """Whether *path* (candidate) and *other* (a footprint's file) name the
    same work — :func:`paths_overlap`, narrowed by #4304's two false-positive
    rules.

    An identical literal (non-directory) path always counts, ahead of
    either rule — two branches genuinely adding/declaring the SAME fragment
    file is a real collision (the one case #4304 explicitly keeps).
    Otherwise: *other* having been recorded as an ADDED path on a real
    branch (``other_added``, ground truth — see :func:`inflight_footprints`)
    means only an identical path can match it, never
    :func:`paths_overlap`'s directory rule — a brand-new file was never
    shared work just because it landed in a directory another issue also
    named. Failing that, a directory token (either side) that is itself a
    classified fragment directory (``fragment_dirs`` — see
    :func:`fragment_directories`, the declared-vs-declared case with no
    diff to ask) is excluded from the directory rule the same way.
    """
    if path == other and not path.endswith("/"):
        return True
    if not paths_overlap(path, other):
        return False
    if other in other_added:
        return False
    directories = {p for p in (path, other) if p.endswith("/")}
    return not (directories & fragment_dirs)


def _intersect(
    candidate: Sequence[str],
    other: Sequence[str],
    *,
    surface_paths: Sequence[str] = (),
    other_added: Sequence[str] = (),
    fragment_dirs: Sequence[str] = (),
) -> tuple[str, ...]:
    """The candidate paths that also appear in *other*, via :func:`_path_match`.

    *other_added* / *fragment_dirs* default to ``()`` — a no-op, identical
    to calling :func:`paths_overlap` directly, so every existing caller
    that doesn't pass them keeps today's behaviour (#4304).

    #4154: when *surface_paths* is given, the whole match is dropped
    (``()``) only when EVERY candidate hit AND every ``other`` path it
    matched against is covered by a declared surface (:func:`_surface_covers`,
    directed — see its docstring for why the direction matters). Checking
    only the candidate-side hits is not enough: a coarse directory
    declaration on the ``other`` side (``scripts/``) can match a candidate's
    exact surface file while itself standing in for real, non-surface work
    that this function never sees directly — requiring the matched ``other``
    paths to also be covered closes that gap. A single uncovered path on
    either side keeps the ENTIRE result, surface hits included: this only
    decides whether the match counts as a collision at all, it does not
    selectively hide files from an edge that is real for another reason.
    """
    added = frozenset(other_added or ())
    frags = frozenset(fragment_dirs or ())
    hits: list[str] = []
    matched_other: set[str] = set()
    for path in candidate:
        matches = [
            o for o in other if _path_match(path, o, other_added=added, fragment_dirs=frags)
        ]
        if matches:
            if path not in hits:
                hits.append(path)
            matched_other.update(matches)
    if hits and surface_paths:
        def covered(p: str) -> bool:
            return any(_surface_covers(p, surface) for surface in surface_paths)

        if all(covered(h) for h in hits) and all(covered(o) for o in matched_other):
            return ()
    return tuple(hits)


def predict_overlap(
    candidate_files: Sequence[str],
    footprints: Iterable[Footprint],
    *,
    exclude_keys: Iterable[str] = (),
    surface_paths: Iterable[str] = (),
    fragment_directories: Iterable[str] = (),
) -> Prediction:
    """Pure core: intersect the candidate's predicted files with *footprints*.

    ``exclude_keys`` drops entries the caller must not chain against — the
    candidate itself above all (a redispatch of an issue that already has a
    running branch must never be ordered after itself).

    ``surface_paths`` (#4154) is the repo's declared ``integration_surfaces``
    paths (#4151), flattened by the caller — this function never fetches
    config itself. Threaded into every :func:`_intersect` call below: a
    footprint whose ONLY matched file is a declared surface yields no hit at
    all, so no :class:`Overlap` is recorded for it and `--after` is never
    applied for that reason alone. Defaults to ``()``, which is a no-op —
    every existing caller that doesn't pass it keeps today's behaviour.

    ``fragment_directories`` (#4304) is the caller's precomputed result of
    :func:`fragment_directories` — directory tokens classified as
    changelog-fragment-style on the base branch. Only applied against a
    :data:`SOURCE_DECLARED` footprint (a :data:`SOURCE_BRANCH` one already
    has its own, stronger, ``added``-file signal — see :func:`_path_match`).
    Also defaults to ``()``, same no-op posture.
    """
    files = tuple(dict.fromkeys(f for f in (candidate_files or ()) if f))
    if not files:
        return Prediction()
    skip = {str(k) for k in exclude_keys}
    surfaces = tuple(dict.fromkeys(str(p) for p in (surface_paths or ()) if p))
    frag_dirs = frozenset(str(p) for p in (fragment_directories or ()) if p)
    overlaps: list[Overlap] = []
    drops: list[tuple[str, tuple[str, ...]]] = []
    for fp in footprints or ():
        if not fp or fp.key in skip or not fp.files:
            continue
        other_added = fp.added if fp.source == SOURCE_BRANCH else frozenset()
        other_frags = frag_dirs if fp.source == SOURCE_DECLARED else frozenset()
        hits = _intersect(
            files, fp.files, surface_paths=surfaces,
            other_added=other_added, fragment_dirs=other_frags,
        )
        if hits:
            overlaps.append(
                Overlap(
                    key=fp.key,
                    source=fp.source,
                    files=hits,
                    branch=fp.branch,
                    head_sha=fp.head_sha,
                    synced_at=fp.synced_at,
                    liveness_checked=fp.liveness_checked,
                )
            )
        if other_added or other_frags:
            # #4304: the explainability trail — what would `_intersect` have
            # hit WITHOUT the added-file/fragment-directory rule, so the
            # drop can be shown rather than looking identical to "never
            # matched at all".
            plain_hits = _intersect(files, fp.files, surface_paths=surfaces)
            dropped = tuple(p for p in plain_hits if p not in hits)
            if dropped:
                drops.append((fp.key, dropped))
    return Prediction(
        predicted_files=files, overlaps=tuple(overlaps), fragment_drops=tuple(drops),
    )


# Above this many DISTINCT entries hit by one declared directory token, the
# match is far more likely a token that happens to be common across the whole
# repo (``tests/``, ``docs/``) than a deliberate "this covers one feature's
# tests" declaration. #2601's incident was 14 against a threshold this
# conservative; two or three files genuinely clustered under one directory is
# unremarkable and must not warn.
FANOUT_WARN_THRESHOLD = 3


def fanout_warnings(
    prediction: Prediction, *, threshold: int = FANOUT_WARN_THRESHOLD,
) -> list[str]:
    """Declared directory tokens that matched implausibly many entries (#2601).

    :func:`paths_overlap`'s directory rule — a trailing-slash declaration
    covers everything beneath it — is deliberate: it is the one
    generalisation an author can write down unambiguously. But a token that
    is common across the whole repo (``tests/``, ``docs/``) satisfies that
    rule while carrying almost no signal: #2601 watched one bare ``tests/``
    declaration chain an issue behind fourteen others it never actually
    conflicted with.

    This does NOT change the ORDER — rule 1 ("order, never refuse") holds
    regardless of fanout; every one of those fourteen edges is still applied.
    It only surfaces the count, so an author can tell a token was too broad
    and narrow it to a specific file on the next ``add``.
    """
    counts: dict[str, int] = {}
    for overlap in prediction.overlaps:
        for path in overlap.files:
            if path.endswith("/"):
                counts[path] = counts.get(path, 0) + 1
    return [
        f"warning: `{path}` matched {count} entries — did you mean a "
        "specific file? (#2247 orders against all of them regardless — this "
        "changes nothing, it only flags the token)"
        for path, count in sorted(counts.items())
        if count > threshold
    ]


# ── gathering the two sides ──────────────────────────────────────────────────

# ``(repo_github, base, head) -> changed paths or None`` — same shape as
# :data:`coord.overlap_fence.DiffFilesFetcher`, injectable for tests.
DiffFilesFetcher = Callable[[str, str, str], "list[str] | None"]
# ``(repo_name, issue_number) -> issue body or None``.
BodyFetcher = Callable[[str, int], "str | None"]
# ``(repo_github, issue_number, branch) -> True if the work already landed``
# (issue closed OR PR merged) — #2602's positive liveness test, injectable
# for tests the same way ``DiffFilesFetcher`` is.
TerminalChecker = Callable[[str, int, str], bool]
# ``(repo_github, branch) -> the branch's current HEAD sha, or None`` — #2603:
# the compare's OWN provenance, so a later reader can tell WHAT was compared,
# not just that a compare happened. Injectable the same way as the others.
HeadShaFetcher = Callable[[str, str], "str | None"]
# ``(repo_github, base, head) -> paths the compare recorded as ADDED (git
# status "A"), or None on failure`` — #4304's ground truth for "this is a
# brand new file, not shared with anything already on the base branch".
# Injectable the same way as the others; a failure just leaves a
# :class:`Footprint`'s ``added`` empty, which is today's behaviour.
AddedFilesFetcher = Callable[[str, str, str], "list[str] | None"]


def _default_diff_fetcher(repo_github: str, base: str, head: str) -> list[str] | None:
    from coord import github_ops  # noqa: PLC0415

    return github_ops.get_compare_files(repo_github, base, head)


def _default_added_files_fetcher(repo_github: str, base: str, head: str) -> list[str] | None:
    """#4304: the subset of the ``base...head`` compare's files with git
    status ``added`` — one extra ``gh api`` call alongside
    :func:`_default_diff_fetcher`'s, since the plain-filename ``--jq``
    selector that function uses (and :func:`coord.overlap_fence`'s sibling
    fetcher also relies on) carries no per-file status.

    Uses ``github_ops._gh`` directly rather than a new ``github_ops``
    wrapper — the same cross-module seam ``coord.smoke._fetch_deleted_files``
    already uses for its own ``status=="removed"`` filter on the same
    compare/PR-files shape. Returns ``None`` (not ``[]``) on failure so the
    caller can tell "no files were added" apart from "couldn't ask" — the
    latter must leave ``added`` empty, never pretend every file was added.
    """
    from coord import github_ops  # noqa: PLC0415

    try:
        raw = github_ops._gh(  # noqa: SLF001
            "api", f"repos/{repo_github}/compare/{base}...{head}",
            "--jq", '.files[] | select(.status=="added") | .filename',
            caller="overlap_predict._default_added_files_fetcher",
        )
    except RuntimeError:
        return None
    return [line for line in (ln.strip() for ln in raw.splitlines()) if line]


def _default_terminal_checker(repo_github: str, issue_number: int, branch: str) -> bool:
    from coord import github_ops  # noqa: PLC0415

    return github_ops.work_is_terminal(repo_github, issue_number, branch)


def _default_terminal_checker_for_type(assignment_type: str | None) -> TerminalChecker:
    """A :data:`TerminalChecker` closure over *assignment_type* (#2639).

    ``inflight_footprints`` filters candidates to :data:`coord.models.
    WORK_LIKE_TYPES`, which includes test-author/mock-author — whose
    ``issue_number`` is the milestone's tracking issue, not the row's own
    deliverable. Trusting a closed tracking epic here would wrongly report
    a still-in-flight branch "already landed" and drop it from the
    candidate set, defeating #2602's whole purpose: never miss a real
    collision. Kept as a closure (rather than widening the public
    :data:`TerminalChecker` signature every injected test double would then
    need to match) so the production default path gets the right answer
    without disturbing the 3-arg ``(repo_github, issue_number, branch)``
    contract callers already inject stubs against.
    """
    from coord.models import trust_issue_closed_for  # noqa: PLC0415

    trust = trust_issue_closed_for(assignment_type)

    def _check(repo_github: str, issue_number: int, branch: str) -> bool:
        from coord import github_ops  # noqa: PLC0415

        return github_ops.work_is_terminal(
            repo_github, issue_number, branch, trust_issue_closed=trust
        )

    return _check


def _default_head_sha_fetcher(repo_github: str, branch: str) -> str | None:
    from coord import github_ops  # noqa: PLC0415

    return github_ops.get_branch_sha(repo_github, branch)


def inflight_assignments(
    board: Any, repo_name: str, *, exclude_issue_number: int | None = None,
) -> list[Any]:
    """Work-like assignments in *repo_name* whose branch is still IN FLIGHT.

    Deliberately WIDER than #1720's fence, which looks only at ``status ==
    "running"``. A worker that has finished but whose PR has not merged is
    `status == "done"` and therefore lives in ``board.completed``, not
    ``board.active`` — and it is exactly the work a newcomer collides with:
    both 2026-08-14 collisions were against branches in that state. So this
    scans both buckets and subtracts only the statuses that mean the branch
    can no longer collide with anything:

    * ``merged`` — it IS the base now;
    * ``cancelled`` / ``advisory`` / ``refused_policy`` / ``refused_premise``
      — never produced work;
    * ``failed`` — a dead branch. Excluded deliberately: a failed attempt can
      sit on the board indefinitely, and ordering live work behind a corpse
      would be a permanent latency cost with no collision to prevent. A retry
      of that issue creates a fresh non-failed assignment, which this does see.

    Deliberately does NOT also exclude a ``"done"`` assignment whose branch
    has actually landed on GitHub already (#2602) — that status flip is
    asynchronous (``coord/reconcile.py``, gated on a live read) and folding
    ``"done"`` into the excluded set here would silently drop the
    finished-but-unmerged case this function exists to catch. The positive
    liveness check that DOES catch a landed ``"done"`` branch lives one layer
    up, in :func:`inflight_footprints`, right before its diff would otherwise
    be trusted — see that function and the module docstring.
    """
    out: list[Any] = []
    seen_ids: set[int] = set()
    for bucket in ("active", "completed"):
        for a in list(getattr(board, bucket, ()) or []):
            if id(a) in seen_ids:
                continue
            seen_ids.add(id(a))
            if getattr(a, "type", "") not in WORK_LIKE:
                continue
            if getattr(a, "status", "") in LANDED_STATUSES:
                continue
            if getattr(a, "repo_name", "") != repo_name:
                continue
            if not getattr(a, "branch", ""):
                continue
            if exclude_issue_number is not None and a.issue_number == exclude_issue_number:
                continue
            out.append(a)
    return out


def inflight_footprints(
    repo_name: str,
    repo_github: str,
    base_branch: str,
    *,
    board: Any = None,
    exclude_issue_number: int | None = None,
    diff_files_fetcher: DiffFilesFetcher | None = None,
    terminal_checker: TerminalChecker | None = None,
    head_sha_fetcher: HeadShaFetcher | None = None,
    added_files_fetcher: AddedFilesFetcher | None = None,
) -> list[Footprint]:
    """GROUND TRUTH: the real diff of every in-flight branch in *repo_name*.

    Fails open at every layer, exactly as :func:`coord.overlap_fence.
    compute_overlap_fence` does: an unreadable board yields ``[]``, and one
    branch whose compare fails is skipped rather than sinking the rest. The
    worst case is a missed prediction, i.e. today's behaviour.

    #2602: before trusting a candidate's diff, each one is checked against
    ``terminal_checker`` (default :func:`_default_terminal_checker`, i.e.
    ``github_ops.work_is_terminal`` — issue closed OR PR merged). This is
    what keeps a squash-merged ``"done"`` assignment from citing its real,
    but permanently stale, diff forever — see the module docstring. A
    checker that raises, like every other fetch here, fails OPEN: the
    candidate is treated as still in flight, which is at worst today's
    latency cost, never a missed real collision (design rule 1) — but that
    fallback is now recorded on the resulting :class:`Footprint` as
    ``liveness_checked=False`` (#2603), so a reader downstream can tell
    "confirmed still open" apart from "couldn't tell, assumed open".

    #2603: also records the branch's actual HEAD sha via ``head_sha_fetcher``
    (default :func:`_default_head_sha_fetcher`) — the compare's own
    provenance. A fetch failure leaves ``head_sha`` empty rather than
    dropping the footprint; the sha is detail on top of a real diff, not a
    precondition for trusting it.

    #4304: also records which of those files were ADDED via
    ``added_files_fetcher`` (default :func:`_default_added_files_fetcher`)
    — same fail-open posture as the sha: a fetch failure (or an added path
    the diff itself didn't also report) leaves ``added`` empty rather than
    dropping the footprint, which is at worst today's over-broad directory
    match, never a missed real collision.
    """
    try:
        if board is None:
            from coord.board_service import read_board  # noqa: PLC0415

            board = read_board()
        assignments = inflight_assignments(
            board, repo_name, exclude_issue_number=exclude_issue_number
        )
    except Exception:  # noqa: BLE001 — never block an enqueue on a board read
        return []

    fetch = diff_files_fetcher or _default_diff_fetcher
    fetch_head_sha = head_sha_fetcher or _default_head_sha_fetcher
    fetch_added = added_files_fetcher or _default_added_files_fetcher
    out: list[Footprint] = []
    seen: set[str] = set()
    for a in assignments:
        # #2639: an explicitly injected terminal_checker (tests) is used
        # verbatim; the production default is rebuilt per-assignment so it
        # can trust_issue_closed correctly for this row's own `type` (see
        # _default_terminal_checker_for_type).
        check_terminal = terminal_checker or _default_terminal_checker_for_type(
            getattr(a, "type", None)
        )
        liveness_checked = True
        try:
            if check_terminal(repo_github, int(a.issue_number), str(a.branch or "")):
                continue  # #2602: already landed on GitHub — not a candidate
        except Exception:  # noqa: BLE001 — an unreadable liveness check must
            liveness_checked = False  # not sink a real candidate; fall
            # through, still in flight — but say we couldn't confirm it (#2603)
        try:
            files = fetch(repo_github, base_branch, a.branch)
        except Exception:  # noqa: BLE001 — one bad branch, not all of them
            files = None
        if not files:
            continue
        key = entry_key(repo_name, int(a.issue_number))
        if key in seen:
            continue
        seen.add(key)
        try:
            head_sha = fetch_head_sha(repo_github, str(a.branch or "")) or ""
        except Exception:  # noqa: BLE001 — the sha is detail, not load-bearing
            head_sha = ""
        try:
            added_raw = fetch_added(repo_github, base_branch, a.branch)
        except Exception:  # noqa: BLE001 — the added set is a refinement, not load-bearing
            added_raw = None
        files_set = set(files)
        added = frozenset(f for f in (added_raw or ()) if f in files_set)
        out.append(
            Footprint(
                key=key,
                issue_number=int(a.issue_number),
                files=tuple(dict.fromkeys(files)),
                source=SOURCE_BRANCH,
                branch=str(a.branch or ""),
                head_sha=str(head_sha or ""),
                liveness_checked=liveness_checked,
                added=added,
            )
        )
    return out


# ``(repo_name, issue_number) -> the cached body's sync timestamp, or None``
# — #2603. Left unwired (``None``) by default: the module itself has no DB
# handle, only the caller does (see ``coord.commands.drive_queue``).
SyncedAtFetcher = Callable[[str, int], "float | None"]


def declared_footprints(
    candidates: Iterable[tuple[str, int]],
    body_fetcher: BodyFetcher,
    *,
    exclude_keys: Iterable[str] = (),
    synced_at_fetcher: SyncedAtFetcher | None = None,
) -> list[Footprint]:
    """Declared footprints for already-queued ``(repo, issue)`` pairs.

    This is the declared-vs-declared half — used only for work that has no
    branch yet, where there is no ground truth to check against and the
    alternative is no prediction at all. Both sides are the authors' own
    words, never inferred from prose.

    #2603: *synced_at_fetcher*, when given, stamps each footprint with when
    ITS OWN cached body was last synced — so a later `declared` overlap can
    say how old the OTHER side of the claim is, not just the candidate's
    (which `_candidate_body` in `coord.commands.drive_queue` already
    live-refreshes). ``None`` (the default) leaves every footprint's
    ``synced_at`` unset, identical to pre-#2603 behaviour.
    """
    skip = {str(k) for k in exclude_keys}
    out: list[Footprint] = []
    for repo, issue in candidates or ():
        key = entry_key(repo, int(issue))
        if key in skip:
            continue
        skip.add(key)
        try:
            files = parse_declared_files(body_fetcher(repo, int(issue)))
        except Exception:  # noqa: BLE001 — one unreadable body, not all of them
            files = []
        if files:
            synced_at: float | None = None
            if synced_at_fetcher is not None:
                try:
                    synced_at = synced_at_fetcher(repo, int(issue))
                except Exception:  # noqa: BLE001 — the timestamp is detail only
                    synced_at = None
            out.append(
                Footprint(
                    key=key,
                    issue_number=int(issue),
                    files=tuple(files),
                    source=SOURCE_DECLARED,
                    synced_at=synced_at,
                )
            )
    return out


def collect_candidate_files(
    repo_name: str,
    issue_number: int,
    body_fetcher: BodyFetcher,
    *,
    extra_sources: Iterable[Callable[[str, int], "Sequence[str] | None"]] = (),
) -> list[str]:
    """The candidate's predicted file list, cheapest source first.

    Source 1 is the author's own declaration. ``extra_sources`` is the seam a
    graph-derived source would plug into (see the module docstring); it is
    consulted only when the declaration is empty, so a written-down list is
    never overridden by an inferred one.
    """
    try:
        files = parse_declared_files(body_fetcher(repo_name, int(issue_number)))
    except Exception:  # noqa: BLE001 — fail open to "no prediction"
        files = []
    if files:
        return files
    for source in extra_sources or ():
        try:
            extra = source(repo_name, int(issue_number)) or ()
        except Exception:  # noqa: BLE001 — same
            continue
        cleaned = [p for p in (_clean_path(x) for x in extra) if p]
        if cleaned:
            return list(dict.fromkeys(cleaned))
    return []


# ── measuring the predictor ──────────────────────────────────────────────────


def classify_outcome(
    overlap_files: Sequence[str],
    candidate_actual: Sequence[str] | None,
    other_actual: Sequence[str] | None,
) -> str:
    """Score one recorded prediction against what the two branches DID touch.

    Returns :data:`OUTCOME_CONFIRMED` (the two diffs really do intersect —
    serializing was right), :data:`OUTCOME_FALSE_POSITIVE` (they don't — we
    paid latency for nothing), or :data:`OUTCOME_UNKNOWN` when either actual
    diff could not be read, which is NOT a false positive: scoring a
    prediction against a diff we failed to fetch would be exactly the
    "predictor nobody measures" the issue warns about, dressed up as data.

    Note what is and is not claimed. This scores the prediction's own claim —
    "these two file sets will intersect" — against ground truth, not the
    counterfactual "would git have conflicted", which is unknowable once the
    work has been serialized.
    """
    if candidate_actual is None or other_actual is None:
        return OUTCOME_UNKNOWN
    real = _intersect(list(candidate_actual), list(other_actual))
    if real:
        return OUTCOME_CONFIRMED
    # An empty predicted-overlap list should never have been recorded, but if
    # one was, it cannot be confirmed by anything — call it unknown, not a
    # false positive.
    return OUTCOME_FALSE_POSITIVE if overlap_files else OUTCOME_UNKNOWN


@dataclass(frozen=True)
class Accuracy:
    """Precision of the predictor over a set of scored predictions."""

    confirmed: int = 0
    false_positive: int = 0
    unknown: int = 0

    @property
    def scored(self) -> int:
        return self.confirmed + self.false_positive

    @property
    def precision(self) -> float | None:
        return None if not self.scored else self.confirmed / self.scored

    def render(self) -> str:
        if not self.scored:
            return (
                f"no scored predictions yet ({self.unknown} unscoreable) — "
                "precision unknown"
            )
        pct = f"{(self.precision or 0.0) * 100:.0f}%"
        return (
            f"{self.confirmed} confirmed · {self.false_positive} false-positive "
            f"· {self.unknown} unscoreable — precision {pct}"
        )


def tally(outcomes: Iterable[str]) -> Accuracy:
    counts: dict[str, int] = {
        OUTCOME_CONFIRMED: 0, OUTCOME_FALSE_POSITIVE: 0, OUTCOME_UNKNOWN: 0,
    }
    for outcome in outcomes or ():
        if outcome in counts:
            counts[outcome] += 1
    return Accuracy(
        confirmed=counts[OUTCOME_CONFIRMED],
        false_positive=counts[OUTCOME_FALSE_POSITIVE],
        unknown=counts[OUTCOME_UNKNOWN],
    )


def predictions_from_audit(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Flatten :data:`EVENT_PREDICTED` audit rows into one record per overlap.

    One enqueue can predict overlaps against several in-flight branches, and
    each of those is a separate claim that succeeds or fails on its own.
    """
    out: list[dict[str, Any]] = []
    for row in entries or ():
        details = row.get("details") or {}
        repo = row.get("repo") or ""
        issue = row.get("issue")
        if not repo or issue is None:
            continue
        for overlap in details.get("overlaps") or ():
            if not isinstance(overlap, Mapping):
                continue
            out.append(
                {
                    "ts": row.get("ts"),
                    "repo": str(repo),
                    "issue": int(issue),
                    "key": entry_key(str(repo), int(issue)),
                    "other_key": str(overlap.get("key") or ""),
                    "source": str(overlap.get("source") or ""),
                    "files": [str(f) for f in (overlap.get("files") or ())],
                    # #2603: carried through for provenance, unused by
                    # `classify_outcome`/`tally` today — a later reader (or a
                    # future `overlap-report` extension) can still ask how
                    # current a PAST prediction's inputs were.
                    "branch": str(overlap.get("branch") or ""),
                    "head_sha": str(overlap.get("head_sha") or ""),
                    "synced_at": overlap.get("synced_at"),
                    "liveness_checked": bool(overlap.get("liveness_checked", True)),
                }
            )
    return out


def predicted_after_targets(
    repo: str,
    issue: int,
    *,
    query: Callable[..., Mapping[str, Any]] | None = None,
) -> frozenset[str]:
    """Which of *repo*#*issue*'s own ``after=`` keys the PREDICTOR wrote,
    as opposed to an operator's ``--after`` or an epic's ``{after:}`` (#4037).

    Reads the durable :data:`EVENT_PREDICTED` trail :func:`coord.commands.
    drive_queue._record_overlap_prediction` / `._record_reverse_overlap_
    prediction` already write on every ``add`` that applies a predicted
    edge — no new column, no second write path. A forward record's own
    ``applied_after`` names exactly the candidates THAT add call chained
    (``details["after"]`` alone overclaims — it is every overlap the
    predictor merely CONSIDERED, applied or not, see :meth:`Prediction.
    audit_details`); a reversed record's ``after`` already names only the
    one key #3395 actually wrote onto this row (see
    ``_record_reverse_overlap_prediction``), under its own ``"reversed":
    True`` marker.

    Returns the UNION across every such record ever written for this
    entry — a safe over-approximation of "currently predicted", not an
    exact one: a key recorded here may since have been dropped (an
    operator's ``--reject-after``, or :func:`coord.board_doctor.
    drop_stale_predicted_after_edges` itself) or never actually applied.
    Callers that care which edges are LIVE right now (every one today)
    intersect this against the entry's current ``after=`` tuple
    themselves — this function has no board/queue access to do that here.

    *query* defaults to :func:`coord.audit.query_audit_log`; injectable so
    a pure-logic caller (tests, :func:`coord.board_doctor.
    drop_stale_predicted_after_edges`'s own tests) never needs a real DB.
    """
    if query is None:
        from coord.audit import query_audit_log as query  # noqa: PLC0415

    result = query(
        event_type=EVENT_PREDICTED, category=AUDIT_CATEGORY, repo=repo, issue=issue,
        limit=200,
    )
    predicted: set[str] = set()
    for row in (result or {}).get("entries") or ():
        details = row.get("details") if isinstance(row, Mapping) else None
        if not isinstance(details, Mapping):
            continue
        if details.get("reversed"):
            predicted.update(str(k) for k in (details.get("after") or ()))
        else:
            predicted.update(str(k) for k in (details.get("applied_after") or ()))
    return frozenset(predicted)


def order_only_after_targets(
    repo: str,
    issue: int,
    *,
    query: Callable[..., Mapping[str, Any]] | None = None,
) -> frozenset[str]:
    """Which of *repo*#*issue*'s own ``after=`` keys were declared
    ``--order-only`` at `add` time (#4263) — the operator's own explicit
    statement that an edge is pure ordering, not a real dependency.

    Reads the durable :data:`EVENT_ORDER_ONLY` trail
    ``coord.commands.drive_queue._record_order_only_after`` writes on every
    ``add --order-only`` — the same "no new column, no second write path"
    shape :func:`predicted_after_targets` already uses for a predicted
    edge. Returns the UNION across every such record ever written for this
    entry, same over-approximation caveat as that function: a key here may
    since have been dropped (``coord.board_doctor.
    drop_stale_predicted_after_edges``'s order-only pass) or superseded by
    a later ``add`` that re-declared the SAME key without ``--order-only``.
    Callers that care which edges are LIVE right now intersect this
    against the entry's current ``after=`` tuple themselves.

    Known hazard from the union-forever shape: if a row is dequeued and
    later re-``add``-ed with a PLAIN ``--after`` onto the same key — now
    meant as a real dependency, not ordering — this function still
    returns that key, because the old ``--order-only`` record is never
    retracted. A caller that treats the result as "currently order-only"
    will wrongly let the sweep drop what is now meant to be a real edge.
    No superseding write exists yet to close this; a caller for whom that
    matters needs its own guard (e.g. only trusting records at or after
    the row's current ``enqueued_at``).

    *query* defaults to :func:`coord.audit.query_audit_log`; injectable so
    a pure-logic caller never needs a real DB.
    """
    if query is None:
        from coord.audit import query_audit_log as query  # noqa: PLC0415

    result = query(
        event_type=EVENT_ORDER_ONLY, category=AUDIT_CATEGORY, repo=repo, issue=issue,
        limit=200,
    )
    order_only: set[str] = set()
    for row in (result or {}).get("entries") or ():
        details = row.get("details") if isinstance(row, Mapping) else None
        if not isinstance(details, Mapping):
            continue
        order_only.update(str(k) for k in (details.get("after") or ()))
    return frozenset(order_only)
