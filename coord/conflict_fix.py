"""Auto-dispatch a worker to rebase a merge-conflicted branch (#241).

When ``coord merge`` fails with a mechanical rebase conflict (classified by
:func:`coord.merge_queue.classify_conflict` as ``"rebaseable"``), the
coordinator queues a ``type="conflict-fix"`` assignment that:

1. Pulls the latest target branch.
2. Rebases the worker's branch on top of it.
3. Resolves obvious additive merges (non-overlapping struct fields, list
   entries, imports).
4. Runs the project's test command.
5. ``git push --force-with-lease`` to the same branch.

On success, the coordinator re-enqueues the original merge entry so
``coord merge`` retries.  On failure, the merge entry is marked
:data:`coord.merge_queue.HUMAN_REQUIRED` and surfaced in the TUI.

Why a separate module: same reason :mod:`coord.review` lives apart from
``coord.dispatch`` — conflict-fix is triggered by a merge_queue event, not
by a planner proposal, so it shares little with the work-dispatch shape.

#2555: a merge conflict on a :data:`coord.models.SEALED_PATH_AUTHOR_TYPES`
branch (``test-author``/``mock-author``) is a special case — this repo's own
CLAUDE.md tells every worker to never touch ``tests/acceptance/**``, so the
*ordinary* conflict-fix worker above structurally refuses the only edit
that would resolve it (almost always another slice's additive block in the
milestone's ``manifest.yml``) and no-ops. ``dispatch_conflict_fix`` detects
this from ``entry.assignment_type`` and dispatches a differently-briefed
worker instead — see :func:`build_sealed_manifest_conflict_briefing` — that
is explicitly authorized to resolve a ``manifest.yml`` conflict additively
and nothing else. It refuses (and the entry escalates to a human exactly
like any other conflict-fix failure) the moment the conflict reaches beyond
that one file.

#3349: a merge entry can also be refused with no conflict at all — a
``checks_stale`` merge-gate refusal (:data:`coord.merge_queue.CI_STALE_PREFIX`)
means the branch's CI ran against a base that has since moved, and only a
rebase clears it. ``dispatch_conflict_fix(..., stale_rebase=True)`` reuses
this same worker for that case, briefed narrowly (see
:func:`build_stale_rebase_briefing`) to perform a PURE, content-preserving
rebase and refuse — rather than resolve — the instant a real conflict or a
content change (a ``git patch-id --stable`` mismatch) shows up, since that
would mean the "just stale" premise was wrong.

#3462: a patch-id mismatch caught by the stale-rebase worker has TWO
distinct causes, not one — a genuine overlapping edit against the moved
base, OR the branch being SUPERSEDED (its content already landed on the
target through another change, so ``git pull --rebase`` drops the now-
empty commit, or the post-rebase diff is a strict subset of the original).
:func:`build_stale_rebase_briefing` checks patch-equivalence against the
target (``git merge-tree``, before and after the rebase) and emits a
distinct :data:`ALREADY_UPSTREAM_MARKER` for the superseded case, so
:func:`coord.reconcile.on_conflict_fix_done` can park the entry with
accurate "nothing to merge" text instead of escalating a conflict that
does not exist.

#3522: a fourth no-conflict-expected shape, dispatched directly by
``coord.merge_queue.process()`` the moment its own
``issue_resolution_closing_keyword_in_commit`` gate fires (#3502) — a
commit message on the branch carries a GitHub closing keyword for this
entry's own issue even though the PR is marked ``ISSUE_RESOLUTION:
partial``/``investigation``. ``dispatch_conflict_fix(..., reword_commit=
True)`` sends a worker authorized ONLY to reword that commit's wording
(never its content), verified content-preserving the same way the
stale-rebase worker verifies its own premise — see
:func:`build_reword_commit_briefing`. Before this, nothing ever remedied
that refusal: the merge gate correctly kept refusing forever, and the
drive-queue's own resume sweep kept burning its budget relaunching into
the identical, unfixable-by-relaunch block (claude-coordinator#3519).

#4050: a fifth no-mechanical-conflict shape, dispatched by
``coord.board_doctor``'s own sweep for a drive-queue row that is BOTH
ceiling-blocked (#2972/#3454) AND currently diagnosed
``coord.queue_diagnose.CAUSE_INTEGRATION_RED`` — a PR with no textual
conflict and a branch Test verdict that already reads green, whose
required CI is red only because the target branch moved under it
(quadraui#2726). ``dispatch_conflict_fix(..., base_sync_fix=True)`` sends
a worker authorized to bring the target in and fix exactly that breakage
— see :func:`build_base_sync_fix_briefing`. Before this, the only remedy
for that cause was ``coord.ci_fix.dispatch_ci_fix``, a ``type="work"``
fix-it leg that competes for the same #2972 fix-round budget as every
other investigate-tier dispatch; a row that had already spent that
budget got no further attempt at all even though the cause was
positively confirmed, not a guess.

#4152: a conflict whose every touched path is covered by one of the
repo's declared ``Repo.integration_surfaces`` (#4151) never reaches any
of the above — :func:`attempt_mechanical_surface_resolution` resolves it
directly, in a local throwaway worktree: take the base side of each
conflicted surface file, run that surface's ``regen`` command, run its
``check`` command, commit, and push. No ``claude -p`` leg is ever
dispatched for this shape; ``coord.merge_queue.process()`` calls it the
moment it would otherwise record a ``rebaseable`` conflict, and falls
through to the ordinary conflict-fix dispatch the instant any conflicted
path isn't covered, no local checkout is available, or any step fails.
"""

from __future__ import annotations

import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from coord.acceptance import MANIFEST_FRAGMENTS_DIRNAME
from coord.config import Config
from coord.dispatch import AGENT_PORT, ASSIGN_POST_TIMEOUT_SECS
from coord.merge_queue import QueuedMerge
from coord.models import (
    SEALED_MANIFEST_FILENAME,
    SEALED_PATH_AUTHOR_TYPES,
    Assignment,
    Board,
    IntegrationSurface,
    Machine,
)
from coord.network import StatusResult, probe_reachable


# A `claude -p` leg's session ends the INSTANT it ends its turn — there is
# no next turn for a backgrounded step to report back to, and no reaper
# grace period that counts as "still working". A worker that runs a test
# suite or a multi-stage gate via a background tool (e.g. `Monitor`) and
# then ends its turn with a status line like "Waiting for the gate." has
# just ended its OWN session: the push that line implies is coming never
# happens, and 30s later the reaper SIGTERMs the still-running process
# group. Every conflict-fix variant in this module shares that single-shot-
# session risk, not just the ordinary rebase briefing, so this rule is
# spliced into each one's "Rules" section rather than copied by hand — one
# string, one place to keep it accurate.
SESSION_ENDS_ON_TURN_END_RULE = (
    "- Your session ends the moment you end your turn — there is no next "
    "turn. Run the test command (and any other check) in the foreground, "
    "in THIS turn; if something takes a while, wait on it here rather than "
    "backgrounding it. Push BEFORE your final message, not after. A final "
    'message like "Waiting for the gate." or "Waiting for tests to '
    "finish.\" is a failure, not progress — the session is already over "
    "and nothing you backgrounded gets a chance to finish."
)

CONFLICT_FIX_SYSTEM_PROMPT = f"""\
You are a Claude Code conflict-fix worker. The merge of a worker's branch \
into the project's target branch failed because the branch is out of date \
or has a conflict. Your job is to rebase the branch and push it back.

Rules:
- The coordinator denies `gh` and `git push --force` for this worker. \
Don't try to use them — the harness will reject the call.
- Stay on the worker's branch — do NOT push to main / develop / target.
- Use git push --force-with-lease (NOT --force).
{SESSION_ENDS_ON_TURN_END_RULE}
- If conflicts are mechanical (non-overlapping struct fields, list entries, \
imports, separate functions), resolve them additively — keep both sides.
- If conflicts are SEMANTIC (same function modified two ways, contradictory \
logic), DO NOT GUESS. Stop and end your turn with a STUCK: line that starts \
with the marker `coord:conflict=semantic` and then names the conflicting \
files and line ranges, e.g.
  STUCK: coord:conflict=semantic src/foo.py:40-72 — both sides rewrote \
parse_args() differently
The coordinator reads that marker from your transcript, not your process \
exit code (which you cannot control), and decides what happens next.

Progress reporting:
- After each significant step (rebase started, conflicts resolved, tests \
passed, pushed), output:
  STATUS: [what you just did] → [what you're about to do] → [confidence]
- If you've tried and failed, output:
  STUCK: [what you tried] [why it failed]
  Then stop and wait for guidance.\
"""

# Denied for conflict-fix workers. The agent's deny_commands enforcement
# (coord/agent.py:build_deny_prompt + harness gate) refuses these patterns
# regardless of what the prompt asks for. Keeps CLAUDE.md's "gh is denied"
# claim honest (#243-review-2).
CONFLICT_FIX_DENY_COMMANDS = [
    "Bash(gh *)",
    "Bash(git push --force *)",
    "Bash(git push -f *)",
    # #2314: the two entries above only match `--force`/`-f` IMMEDIATELY
    # after `push` — a `--force-with-lease` push (the sanctioned, allowed
    # form, see this module's own guidance above) must stay clear, but
    # `git push --quiet --force ...` / `git push --quiet -f ...` (the flag
    # pushed after some other one) must not evade the ban either.
    "Bash(git push * --force *)",
    "Bash(git push * -f *)",
]


# ── #1291: semantic-conflict escalation ─────────────────────────────────────
#
# A conflict-fix worker decides for itself whether a conflict is mechanical or
# semantic (see the "When NOT to guess" section of the briefing below) and
# reports the verdict on its STUCK: line.  The verdict is machine-parseable —
# a fixed marker, NOT a prose regex over "semantic"/"same function"/… which
# would rot the first time a worker phrased its give-up differently.
SEMANTIC_STUCK_MARKER = "coord:conflict=semantic"

# Prefix on the escalated worker's `issue_title`.  Coordinator-generated (so
# matching it is not prose-matching), and it is what makes the escalation
# visible: the TUI Pipeline renders the conflict-fix row's title, and
# `has_prior_semantic_escalation` uses it to enforce exactly-one-retry.
SEMANTIC_FIX_TITLE_PREFIX = "[semantic-merge]"

SEMANTIC_CONFLICT_SYSTEM_PROMPT = f"""\
You are a Claude Code merge worker. A first worker rebased a branch onto its \
target branch, hit a conflict it judged SEMANTIC — the two sides changed the \
same behaviour in incompatible ways — and stopped rather than guess. You are \
the second attempt: your job is to understand both intents and produce a \
resolution that honours both.

Constraints:
- The coordinator denies `gh` and `git push --force` for this worker.
- Stay on the worker's branch — never push to main / develop / the target \
branch. Push with `git push --force-with-lease`.
{SESSION_ENDS_ON_TURN_END_RULE}
- The project's tests must pass before you push. A resolution that compiles \
but breaks behaviour is worse than no resolution.
- If you cannot honour both intents with confidence, stop and say so with a \
`STUCK:` line. The coordinator escalates to a human; that is a fine outcome \
and much better than a plausible guess.

Progress reporting: emit `STATUS:` lines as you go, and a `STUCK:` line if \
you stop.\
"""


def build_semantic_conflict_briefing(
    *,
    entry: QueuedMerge,
    repo_path: str,
    test_command: str | None,
    stuck_summary: str | None = None,
) -> str:
    """#1291: briefing for the escalated (semantic) second attempt.

    Deliberately goal-and-constraint shaped rather than a numbered recipe —
    the mechanical briefing's step list is the right shape for a rebase, and
    the wrong shape here: over-prescriptive prompts measurably reduce the
    stronger model's output quality on open-ended reasoning.  The first
    worker already proved the mechanical path doesn't apply.
    """
    test_cmd = test_command or "echo '(no test command configured)'"
    lines: list[str] = [
        f"# Semantic merge: {entry.repo_github} `{entry.branch}` → "
        f"`{entry.target_branch}`",
        "",
        f"Issue: #{entry.issue_number} — {entry.issue_title}",
        "",
        "A first conflict-fix worker attempted the rebase and stopped: it "
        "judged the conflict **semantic** — both sides changed the same "
        "behaviour in incompatible ways, so keeping both hunks is not a "
        "resolution.",
        "",
        f"You are already in a dedicated git worktree on `{entry.branch}`. "
        f"Work here — do NOT `cd {repo_path}` (the machine's shared base "
        "checkout) and do NOT `git checkout` / `git switch` anywhere; that is "
        "what leaves the base parked on a feature branch and breaks later "
        "dispatches (#1694).",
        "",
    ]
    if stuck_summary:
        lines += [f"What it reported: {stuck_summary}", ""]
    lines += [
        "## Goal",
        "",
        f"`{entry.branch}` rebased onto `{entry.target_branch}`, with a "
        "resolution that preserves what BOTH sides were trying to do, "
        "tests green, pushed to the same branch.",
        "",
        "Read enough of the history and the surrounding code to know what "
        "each side intended before you write the resolution. Intent, not "
        "textual reconciliation, is the whole job here.",
        "",
        "## Constraints",
        "",
        f"- Tests must pass: `{test_cmd}`. Do not push a red tree.",
        f"- Push only `{entry.branch}`, only with `git push --force-with-lease`.",
        "- `gh` and `git push --force` are denied by the harness. The "
        "coordinator owns PR retries, merges, and issue comments.",
        "- Every merge gate still applies after you finish (tests, CI, "
        "verify-merge, review). Nothing here is force-merged, so a "
        "resolution you are not confident in will be caught — but it will "
        "cost a human a review cycle.",
        "- If both intents cannot be honoured together, stop and explain on "
        "a `STUCK:` line. Handing this to a human is the correct outcome; "
        "guessing is not.",
        "",
        f"Last merge error: {entry.error or 'unknown conflict'}",
    ]
    return "\n".join(lines)


# ── #2555: sealed-author (test-author/mock-author) conflict resolution ─────
#
# An ordinary conflict-fix worker (the briefing above) is dispatched with the
# generic CONFLICT_FIX_SYSTEM_PROMPT — no mention of `tests/acceptance/` at
# all — and every worker session, regardless of `system_prompt`, still gets
# this repo's own CLAUDE.md loaded, which tells it to never touch
# `tests/acceptance/**`. For a SEALED_PATH_AUTHOR_TYPES branch that IS almost
# always exactly where the conflict lives (another slice's block in the
# milestone's `manifest.yml`), so the ordinary worker structurally refuses
# the only edit that would resolve it and no-ops — the gap #2555 exists to
# close. This section gives that class of entry a differently-briefed worker
# that is explicitly, narrowly authorized to resolve a `manifest.yml`
# conflict additively, and told to refuse (STUCK, no guessing) the instant
# the conflict reaches beyond that one file — mirroring the existing
# mechanical/semantic self-classification pattern above, not a new
# escalation tier: a sealed-scope refusal has no stronger-model retry,
# since the file stays sealed regardless of which model resolves it.

# Marker a sealed conflict-fix worker's STUCK: line starts with when the
# conflict reaches outside the one file it's authorized to touch (a test
# body, contract.md, a mock, a fixture, an entry-point registration, or a
# manifest.yml edit that isn't a clean additive case). Same shape as
# SEMANTIC_STUCK_MARKER above — a fixed, machine-parseable string, not prose
# — but deliberately a DIFFERENT marker: `detect_semantic_conflict`/
# `semantic_verdict_in_text` must not mistake this for a mechanical/semantic
# verdict and route it into the (not sealed-aware) stronger-model escalation
# path, which would just reproduce the same self-refusal one level up.
SEALED_SCOPE_STUCK_MARKER = "coord:conflict=sealed-scope"

# Title prefix for a sealed-author conflict-fix dispatch — visible in the TUI
# Pipeline row so an operator can tell at a glance that this conflict-fix
# used the narrower, sealed-aware briefing rather than the ordinary one.
SEALED_CONFLICT_FIX_TITLE_PREFIX = "[sealed-conflict-fix]"

SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT = f"""\
You are a Claude Code conflict-fix worker for a SEALED acceptance-oracle \
branch (a test-author/mock-author slice under `tests/acceptance/`). The \
merge of this branch into its target failed because the branch is out of \
date or conflicts with another slice.

This repo's CLAUDE.md tells every ordinary worker to never touch \
`tests/acceptance/**` — that rule keeps the acceptance oracle independent \
of the workers it grades. It does NOT apply to you for this one narrow \
purpose: resolving a merge conflict in a milestone's shared \
`tests/acceptance/ms-NN/{SEALED_MANIFEST_FILENAME}` and/or a per-issue \
`tests/acceptance/ms-NN/manifest.d/<issue>.(yml|json)` fragment (#2543 — \
each issue's own manifest data lives in its own fragment file now, so a \
DIFFERENT-issue collision mostly can't happen any more; this path is for a \
legacy single-file milestone or a same-issue retry). You are explicitly \
authorized to edit ONLY those manifest file(s), and only additively.

Rules:
- The coordinator denies `gh` and `git push --force` for this worker. \
Don't try to use them — the harness will reject the call.
- Stay on the worker's branch — do NOT push to main / develop / target.
- Use git push --force-with-lease (NOT --force).
{SESSION_ENDS_ON_TURN_END_RULE}
- Rebase onto the target branch. If the ONLY conflict is inside a \
`{SEALED_MANIFEST_FILENAME}` or a `manifest.d/<issue>.(yml|json)` fragment \
under `tests/acceptance/`, resolve it ADDITIVELY: keep BOTH sides' issue \
blocks, without reordering or rewriting any block that isn't yours. Never \
delete or rewrite another issue's block — this mirrors the "one block per \
issue, later slices merge in" rule the manifest files document in their \
own header comment.
- Do NOT create, edit, or delete ANY OTHER file under `tests/acceptance/` \
— not a test body, not `contract.md`, not a mock, not a fixture, not an \
entry-point registration. Those stay sealed even for you.
- If the conflict is NOT confined to a `{SEALED_MANIFEST_FILENAME}` or a \
`manifest.d/<issue>.(yml|json)` fragment — it also touches a test body or \
any other sealed file, OR the manifest conflict itself is not a clean \
additive case (e.g. the same issue's own block was edited two different \
ways) — DO NOT GUESS and do NOT touch it. Stop and end your turn with a \
STUCK: line that starts with the exact marker \
`{SEALED_SCOPE_STUCK_MARKER}` and then names the file(s) in conflict, e.g.
  STUCK: {SEALED_SCOPE_STUCK_MARKER} tests/acceptance/ms-33/audit.rs:1-40 \
— conflict is in a test body, not {SEALED_MANIFEST_FILENAME}
The coordinator reads that marker from your transcript, not your process \
exit code (which you cannot control), and hands this off to a human — \
there is no stronger-model retry for this class of conflict, since the \
file stays sealed regardless of which model resolves it.

Progress reporting:
- After each significant step (rebase started, manifest conflict resolved, \
tests passed, pushed), output:
  STATUS: [what you just did] → [what you're about to do] → [confidence]
- If you stop, output the STUCK: line described above and wait for \
guidance.\
"""


def build_sealed_manifest_conflict_briefing(
    *,
    entry: QueuedMerge,
    repo_path: str,
    test_command: str | None,
) -> str:
    """Briefing for a conflict-fix dispatched against a
    :data:`coord.models.SEALED_PATH_AUTHOR_TYPES` branch (#2555).

    Unlike :func:`build_conflict_fix_briefing`, this worker IS authorized to
    edit the sealed manifest — the milestone's shared ``manifest.yml`` and/or
    a per-issue ``manifest.d/<issue>.(yml|json)`` fragment (#2543) — because
    those are mechanical, written-down-rule merges (an issue's own block, or
    a legacy milestone's additive block), not semantic ones. Since #2543 the
    common two-DIFFERENT-slices collision this was built for mostly can't
    happen any more (each issue writes its own fragment file), but a legacy
    milestone or a same-issue retry can still land here. Everything else
    under ``tests/acceptance/`` stays off-limits — see
    :data:`SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT`'s "Rules" for the exact
    boundary and :data:`SEALED_SCOPE_STUCK_MARKER`, the marker the worker
    uses to escalate when the conflict crosses it.
    """
    test_cmd = test_command or "echo '(no test command configured)'"
    lines: list[str] = [
        f"# Sealed conflict fix: {entry.repo_github} branch `{entry.branch}`",
        "",
        f"The merge of `{entry.branch}` → `{entry.target_branch}` failed.",
        f"Reason: {entry.error or 'unknown conflict'}",
        "",
        f"Issue: #{entry.issue_number} — {entry.issue_title}",
        f"Assignment type: `{entry.assignment_type}` — this branch's whole "
        "job was authoring under `tests/acceptance/`, so its conflict is "
        f"almost always an additive edit to a `{SEALED_MANIFEST_FILENAME}` "
        "or a `manifest.d/<issue>.(yml|json)` fragment (#2543).",
        "",
        "## Where you are",
        "",
        f"You are already in a dedicated git worktree checked out on "
        f"`{entry.branch}` — the coordinator created it for you. Work HERE.",
        "",
        f"Do **NOT** `cd {repo_path}` (that is the machine's shared base "
        "checkout) and do NOT `git checkout` / `git switch` anywhere. Leaving "
        f"the base checkout parked on `{entry.branch}` breaks every later "
        "dispatch against that branch on this machine (#1694).",
        "",
        "## Steps",
        "",
        "1. `git fetch origin`",
        f"2. `git pull --rebase origin {entry.target_branch}`",
        f"3. If a conflict marker appears in a `{SEALED_MANIFEST_FILENAME}` "
        "or a `manifest.d/<issue>.(yml|json)` fragment under "
        "`tests/acceptance/`, resolve it by keeping BOTH sides' issue "
        "blocks (additive — see the system prompt's rules). If a conflict "
        "marker appears ANYWHERE ELSE, stop — see \"When NOT to guess\" "
        "below.",
        "4. Run the project's FULL configured test command — never just a "
        f"build/compile check — and confirm it passes: `{test_cmd}`. "
        "Merging the target branch can break a guard test (a README "
        "test-count check, a doc-vs-code consistency test, ...) even when "
        "the conflict hunk itself is additive and trivial.",
        f"5. `git push --force-with-lease origin {entry.branch}`",
        "6. Exit 0 if push succeeds; non-zero otherwise.",
        "",
        "## When NOT to guess",
        "",
        f"You are authorized to edit ONLY a `{SEALED_MANIFEST_FILENAME}` or "
        "a `manifest.d/<issue>.(yml|json)` fragment under "
        "`tests/acceptance/`, and only additively. If the conflict "
        "touches a test body, `contract.md`, a mock, a fixture, an "
        "entry-point registration, or anything else sealed — or the "
        "manifest conflict is not a clean additive case — DO NOT touch it. "
        "Stop and end your turn with a `STUCK:` line "
        f"starting with the exact marker `{SEALED_SCOPE_STUCK_MARKER}` and "
        "the file(s)/reason, e.g.",
        "",
        f"    STUCK: {SEALED_SCOPE_STUCK_MARKER} tests/acceptance/ms-33/"
        "audit.rs:1-40 — conflict is in a test body, not "
        f"{SEALED_MANIFEST_FILENAME}",
        "",
        "The coordinator reads that marker from your transcript, not your "
        "process exit code (which you cannot control), and hands this off "
        "to a human — there is no stronger-model retry for this class of "
        "conflict, since the file stays sealed regardless of which model "
        "resolves it.",
        "",
        "You will NOT use `gh` or `git push --force` — both are denied by "
        "the harness. The coordinator owns PR retries and issue posting.",
    ]
    return "\n".join(lines)


def sealed_scope_verdict_in_text(text: str | None) -> bool:
    """True when a sealed conflict-fix worker's log carries the
    :data:`SEALED_SCOPE_STUCK_MARKER` — i.e. it refused because the conflict
    reached outside the one ``manifest.yml`` it was authorized to touch.
    Mirrors :func:`semantic_verdict_in_text`.
    """
    if not text:
        return False
    return SEALED_SCOPE_STUCK_MARKER in _decode_worker_text(text)


def _is_sealed_manifest_path(path: str) -> bool:
    """True when *path* is (any milestone's) shared ``manifest.yml`` OR a
    per-issue ``manifest.d/<issue>.(yml|yaml|json)`` fragment (#2543) — the
    files a sealed-author conflict-fix dispatch is authorized to touch.

    #2543 moves the routine per-issue `issues:`/`expected_red:` traffic out
    of the single shared file into per-issue fragments (two different
    fragment files can't textually conflict at all — the collision this
    whole sealed-conflict-fix mechanism exists to resolve mostly stops
    happening by construction going forward), but a fragment path is still
    recognized here for completeness — a legacy single-file milestone, or a
    same-issue retry that manages to conflict with itself, still resolves
    the same additive way.
    """
    parts = path.split("/")
    name = parts[-1]
    if name == SEALED_MANIFEST_FILENAME:
        return True
    return (
        len(parts) >= 2
        and parts[-2] == MANIFEST_FRAGMENTS_DIRNAME
        and name.rsplit(".", 1)[-1] in ("yml", "yaml", "json")
        and "." in name
    )


def sealed_conflict_is_manifest_only(files: list[str]) -> bool:
    """True when every path in *files* is a milestone acceptance
    ``manifest.yml`` — exactly the shape :func:`dispatch_conflict_fix`'s
    sealed-author branch (#2555) is authorized to resolve.

    *files* is expected to already be confirmed confined to a repo's sealed
    acceptance paths (e.g. via ``coord.notify._conflict_confined_to_sealed_
    paths``, a GitHub-compare-API best-effort check) — this function only
    narrows that further, from "somewhere under the sealed tree" to
    "nowhere but a manifest.yml". A conflict that also touches a test body,
    ``contract.md``, a mock, or any other sealed file returns ``False`` —
    out of this resolver's authority, still needs a human. An empty list
    also returns ``False`` (nothing to confirm as manifest-only).

    NOTE (#2555 review): this is an EXACT-match test, and *files* coming
    from a whole-branch compare (as opposed to the actual git-conflicting
    subset) is normally a SUPERSET of what is really in conflict — a real
    test-author/mock-author slice's own diff almost always also contains
    the spec/test file(s) it authored alongside its ``manifest.yml`` edit.
    Do not use this function to GATE a dispatch decision against a whole-
    branch-diff file list — it will reject the common, textbook-compliant
    case outright. Use :func:`sealed_conflict_could_touch_manifest` for
    that; this function stays as the precise "IS it manifest-only" test for
    a caller that already has the true conflicting-file set (e.g. a future
    local ``git merge-tree``-based check — #2555 review, fix direction b).
    """
    return bool(files) and all(_is_sealed_manifest_path(f) for f in files)


def sealed_conflict_could_touch_manifest(files: list[str]) -> bool:
    """True when at least one path in *files* is a milestone acceptance
    ``manifest.yml`` — i.e. the sealed-aware conflict-fix branch (#2555)
    MIGHT have something to resolve here.

    Unlike :func:`sealed_conflict_is_manifest_only` (which requires EVERY
    file to be a manifest.yml), *files* here is expected to be a branch's
    WHOLE changed-file list (``coord.notify._conflict_confined_to_sealed_
    paths``'s three-dot compare) — a SUPERSET of whatever is actually in
    git-merge conflict, since GitHub's compare API has no notion of "which
    files conflict", only "which files differ between two refs". Requiring
    every file in that superset to be a manifest.yml rejects the common,
    textbook-compliant test-author/mock-author shape outright: such a
    branch's own diff almost always also contains the new spec/test file(s)
    it authored alongside its ``manifest.yml`` edit (#2555 review finding).

    Requiring only that a manifest.yml appears SOMEWHERE in the branch's
    diff is still a sound negative filter: a file can only be in conflict
    if this branch's diff touches it too, so when no manifest.yml appears
    in *files* at all, no manifest.yml conflict is possible and dispatching
    the sealed-aware resolver is a guaranteed no-op — safe to skip. When a
    manifest.yml IS present (whether alongside other sealed files or not),
    dispatch and let the worker's own additive-only restriction
    (:data:`SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT`) do the PRECISE
    filtering at rebase time — it refuses via
    :data:`SEALED_SCOPE_STUCK_MARKER` the instant the actual conflict
    reaches beyond that one file, exactly as designed.
    """
    return any(_is_sealed_manifest_path(f) for f in files)


# ── #3349: stale-CI rebase (no expected conflict) ───────────────────────────
#
# A `checks_stale` merge-gate refusal (`coord.merge_queue.CI_STALE_PREFIX`)
# means the PR's CI ran against a base that has since moved — nothing is
# actually IN CONFLICT, only stale. A plain `git pull --rebase` is expected
# to apply cleanly and reproduce the EXACT same diff (content-addressed
# patch-id unchanged) — the #951 reference case this issue is built from was
# one clean commit, `git patch-id --stable` byte-identical before and after.
# If that does NOT hold — a real conflict marker appears, or the rebase
# completes but the patch-id changed anyway — the "just stale" premise was
# wrong: the base's move actually overlaps this branch's own changes, which
# needs a human judgment call, not a guess from an automatic worker. This
# briefing is deliberately narrower than :func:`build_conflict_fix_briefing`
# (which expects and resolves real conflicts): it refuses to touch a
# conflict marker at all, mirroring the sealed-author briefing's "refuse the
# instant scope is exceeded" shape rather than the mechanical/semantic
# self-classification one.

# Marker a stale-rebase conflict-fix worker's log carries when it refuses
# because the rebase was not content-preserving (a real conflict, or a
# patch-id mismatch) — mirrors SEMANTIC_STUCK_MARKER/SEALED_SCOPE_STUCK_
# MARKER: a fixed, machine-parseable string, not prose.
STALE_REBASE_MISMATCH_MARKER = "coord:conflict=stale-rebase-mismatch"

# Marker a stale-rebase conflict-fix worker's log carries when it finds the
# branch's content is already fully present on the target branch — a
# patch-id (or diff) mismatch that comes from the branch being SUPERSEDED
# (the same change landed via another issue, maybe with extra tests) rather
# than from a real overlapping edit (#3462). This is the twin of
# STALE_REBASE_MISMATCH_MARKER: both fire on a patch-id difference, but only
# one of them means there is a genuine conflict to resolve — this one means
# there is nothing left to land at all.
ALREADY_UPSTREAM_MARKER = "coord:conflict=already-upstream"

# Title prefix for a stale-rebase conflict-fix dispatch — visible in the TUI
# Pipeline row so an operator can tell at a glance this used the narrower,
# no-conflict-expected briefing rather than the ordinary one.
STALE_REBASE_FIX_TITLE_PREFIX = "[stale-rebase-fix]"

# #3859 review: `has_prior_conflict_fix`'s `current_base_sha` skip (a
# base-move-granted re-dispatch isn't "the same block recurring") has no
# ceiling of its own — on a repo whose sibling merges land faster than one
# PR's own CI wall-clock, that skip can fire every tick forever, each one a
# fresh paid conflict-fix leg with no escalation. `count_stale_rebase_
# attempts` lets a caller bound the total number of stale-rebase rows one
# merge entry may accumulate regardless of why each prior one didn't block —
# a genuine failure, a base-move skip, or even a clean success immediately
# invalidated by the next sibling merge all count the same way here, because
# from the operator's perspective it is the identical "this PR keeps losing
# races" situation either way.
MAX_STALE_REBASE_RACE_ATTEMPTS = 5

STALE_REBASE_FIX_SYSTEM_PROMPT = f"""\
You are a Claude Code conflict-fix worker. This branch's CI ran against a \
base that has since moved (a `checks_stale` merge-gate refusal) — there is \
no known content conflict, only a stale base. Your job is a PURE rebase: \
replay the branch's existing commits onto the current target branch and \
push, with no content changes.

Rules:
- The coordinator denies `gh` and `git push --force` for this worker. \
Don't try to use them — the harness will reject the call.
- Stay on the worker's branch — do NOT push to main / develop / target.
- Use git push --force-with-lease (NOT --force).
{SESSION_ENDS_ON_TURN_END_RULE}
- BEFORE rebasing, check whether this branch's content is already fully \
present on the target (the same change landed via another issue, maybe \
with extra tests): compare `git merge-tree --write-tree origin/<target> \
HEAD` against `git rev-parse origin/<target>^{{tree}}`. If they match, \
merging this branch would add nothing — there is no conflict AND nothing \
to rebase. Stop immediately (do not rebase, do not push) and end your turn \
with a STUCK: line starting with the marker `coord:conflict=already-upstream`.
- Otherwise, before pushing, confirm the rebase changed nothing: compare \
the branch's content-addressed `git patch-id --stable` against the target \
branch BEFORE and AFTER the rebase. They must match exactly.
- AFTER rebasing, also check whether the branch ended up with zero commits \
ahead of the target (`git rev-list origin/<target>..HEAD` empty) or an \
empty diff (`git diff origin/<target> HEAD` empty) — `git pull --rebase` \
silently drops a commit that turned out to already be applied. That is the \
SAME already-upstream conclusion as the pre-rebase check, just caught \
later: stop, do NOT push, and use the same `coord:conflict=already-upstream` \
marker.
- If a real conflict marker appears during the rebase, OR the before/after \
patch-id differs and the branch is NOT already-upstream by the checks \
above, DO NOT resolve it and DO NOT push. This dispatch is only authorized \
for a clean, content-preserving rebase — a real conflict means the base's \
move genuinely overlaps this branch's own changes, which needs a human \
judgment call, not a guess. Stop and end your turn with a STUCK: line \
that starts with the marker `coord:conflict=stale-rebase-mismatch`, e.g.
  STUCK: coord:conflict=stale-rebase-mismatch — patch-id before <hash>, \
after <hash> differ
The coordinator reads these markers from your transcript, not your process \
exit code (which you cannot control), and escalates to a human either way \
— `coord:conflict=already-upstream` gets accurate "nothing to merge" \
text instead of being treated as a real conflict.

Progress reporting:
- After each significant step (already-upstream checked, rebase started, \
patch-id verified, tests passed, pushed), output:
  STATUS: [what you just did] → [what you're about to do] → [confidence]
- If you stop, output the STUCK: line described above and wait for \
guidance.\
"""


def build_stale_rebase_briefing(
    *,
    entry: QueuedMerge,
    repo_path: str,
    test_command: str | None,
) -> str:
    """Briefing for a conflict-fix dispatched against a ``checks_stale``-only
    merge-gate refusal (#3349) — no known content conflict, just a base that
    moved since CI last ran.

    Distinct from :func:`build_conflict_fix_briefing`: that one expects and
    resolves real conflicts additively; this one explicitly refuses to guess
    at one at all — a genuine conflict here means the "just stale" premise
    that triggered this dispatch was wrong, so the worker escalates instead
    of resolving it.
    """
    test_cmd = test_command or "echo '(no test command configured)'"
    lines: list[str] = [
        f"# Stale-CI rebase: {entry.repo_github} branch `{entry.branch}`",
        "",
        f"`{entry.branch}` was refused for merge into `{entry.target_branch}` "
        "solely because its CI checks predate the current base — no content "
        "conflict is known.",
        f"Reason: {entry.error or 'CI stale'}",
        f"Target base SHA: {entry.target_branch_head_sha or 'unknown'}",
        "",
        f"Issue: #{entry.issue_number} — {entry.issue_title}",
        "",
        "## Where you are",
        "",
        f"You are already in a dedicated git worktree checked out on "
        f"`{entry.branch}` — the coordinator created it for you. Work HERE.",
        "",
        f"Do **NOT** `cd {repo_path}` (that is the machine's shared base "
        "checkout) and do NOT `git checkout` / `git switch` anywhere. Leaving "
        f"the base checkout parked on `{entry.branch}` breaks every later "
        "dispatch against that branch on this machine (#1694).",
        "",
        "## Steps",
        "",
        "1. `git fetch origin`",
        "2. Check whether this branch is already fully upstream BEFORE "
        "rebasing (#3462): `git merge-tree --write-tree "
        f"origin/{entry.target_branch} HEAD` and compare its output tree "
        f"hash against `git rev-parse origin/{entry.target_branch}^{{tree}}`. "
        "If they match, merging this branch adds NOTHING — the same change "
        "already landed on the target (e.g. via another issue). Stop here: "
        "do not rebase, do not push — see \"When the branch is already "
        "upstream\" below.",
        "3. Record the pre-rebase content fingerprint: "
        f"`git diff origin/{entry.target_branch}...HEAD | git patch-id --stable`",
        f"4. `git pull --rebase origin {entry.target_branch}`",
        "5. If a conflict marker appears ANYWHERE, stop — see \"When NOT to "
        "guess\" below. Do not resolve it.",
        "6. Check again whether the branch is already upstream, this time "
        "AFTER rebasing: `git rev-list "
        f"origin/{entry.target_branch}..HEAD` is empty, or "
        f"`git diff origin/{entry.target_branch} HEAD` is empty. "
        "`git pull --rebase` silently drops a commit that turns out to "
        "already be applied, so this catches the same already-upstream "
        "case step 2 might have missed (e.g. a subset diff that only "
        "becomes empty once the rebase itself replays it). If either is "
        "empty, stop here too — see \"When the branch is already upstream\" "
        "below. Do not push.",
        "7. Record the post-rebase fingerprint the same way as step 3: "
        f"`git diff origin/{entry.target_branch}...HEAD | git patch-id --stable`. "
        "It must EXACTLY match step 3's. If it doesn't, stop — see \"When "
        "NOT to guess\" below.",
        "8. Run the project's FULL configured test command — never just a "
        f"build/compile check — and confirm it passes: `{test_cmd}`. "
        "Merging the target branch can break a guard test (a README "
        "test-count check, a doc-vs-code consistency test, ...) even when "
        "the rebase itself is purely mechanical.",
        f"9. `git push --force-with-lease origin {entry.branch}`",
        "10. Exit 0 if push succeeds; non-zero otherwise.",
        "",
        "## When the branch is already upstream",
        "",
        "Steps 2 and 6 both exist to catch the SAME conclusion at different "
        "points: this branch's content is already fully present on "
        f"`{entry.target_branch}` — landed through another change, possibly "
        "with extra tests added alongside it. There is nothing left to "
        "merge, and this is NOT a conflict of any kind (mechanical or "
        "genuine) — do not rebase further, do not resolve anything, and do "
        "NOT push. Stop and end your turn with a `STUCK:` line that begins "
        f"with the exact marker `{ALREADY_UPSTREAM_MARKER}` and names which "
        "check caught it, e.g.",
        "",
        f"    STUCK: {ALREADY_UPSTREAM_MARKER} — merge-tree matches target, "
        "branch adds nothing",
        "",
        "## When NOT to guess",
        "",
        "This dispatch is authorized for a PURE, content-preserving rebase "
        "only — not conflict resolution. If a conflict marker appears "
        "during the rebase, or the patch-id from step 7 differs from step "
        "3's, AND the branch is NOT already-upstream per steps 2/6 above, "
        "DO NOT resolve it and DO NOT push: that means the base genuinely "
        "overlaps this branch's own changes, which is a human judgment "
        "call, not this worker's. Stop and end your turn with a "
        "`STUCK:` line that begins with the exact marker "
        f"`{STALE_REBASE_MISMATCH_MARKER}` and then names what happened, e.g.",
        "",
        f"    STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before <hash>, "
        "after <hash> differ",
        "",
        "The coordinator reads these markers from your transcript, not your",
        "process exit code (which you cannot control), and escalates to a",
        f"human on issue #{entry.issue_number} either way — the "
        f"`{ALREADY_UPSTREAM_MARKER}` marker gets accurate \"nothing to "
        f"merge\" text instead of being treated as a real conflict.",
        "",
        "You will NOT use `gh` or `git push --force` — both are denied by",
        "the harness. The coordinator owns PR retries and issue posting.",
    ]
    return "\n".join(lines)


def stale_rebase_mismatch_verdict_in_text(text: str | None) -> bool:
    """True when a stale-rebase conflict-fix worker's log carries the
    :data:`STALE_REBASE_MISMATCH_MARKER` — i.e. it refused because the
    rebase was not content-preserving (a real conflict, or a patch-id
    mismatch). Mirrors :func:`semantic_verdict_in_text`/
    :func:`sealed_scope_verdict_in_text`.
    """
    if not text:
        return False
    return STALE_REBASE_MISMATCH_MARKER in _decode_worker_text(text)


def already_upstream_verdict_in_text(text: str | None) -> bool:
    """True when a stale-rebase conflict-fix worker's log carries the
    :data:`ALREADY_UPSTREAM_MARKER` — i.e. it found the branch's content
    already fully present on the target (#3462), not a genuine conflict.

    Deliberately does NOT also match :data:`STALE_REBASE_MISMATCH_MARKER` —
    the two markers are distinct verdicts about the SAME underlying
    patch-id difference, and callers need to tell them apart (see
    :func:`detect_already_upstream`'s docstring for why order matters when
    checking both).
    """
    if not text:
        return False
    return ALREADY_UPSTREAM_MARKER in _decode_worker_text(text)


# ── #4050: base-sync fix (a SEMANTIC conflict with the CI merge ref) ──────
#
# `queue_diagnose.CAUSE_INTEGRATION_RED` names a PR with no textual
# conflict at all — GitHub reports it mergeable, and this branch's own
# latest Test-gate verdict already reads green — whose required CI is red
# anyway, because GitHub's checks build the merge REF (this branch plus the
# target's CURRENT tip) while the Test stage built the branch alone
# (quadraui#2726: develop gained `CellGridController`'s required
# `CellGrid` fields while a sibling PR's own branch sat untouched; the
# combination failed to compile, every CI workflow went red, and the branch
# itself stayed green forever). `coord.ci_fix.dispatch_ci_fix` already
# remedies this cause, but as a ``type="work"`` fix-it leg — it competes for
# the per-repo #2972 fix-round budget like any other investigate-tier
# dispatch, and a row that has already spent that budget (#3454's "stop —
# remove+add only" give-up) gets no further attempt at all, even though the
# cause is positively confirmed, not a guess (the quadraui#2726 incident
# itself: four fix-it legs against a budget of three, the row ceiling-
# blocked with `next_action: dispatch_ci_fix` and `merge: READY`, and
# nothing further dispatched until a human merged develop by hand).
#
# This section gives that one evidence-backed shape a `type="conflict-fix"`
# dispatch instead — the SAME budget-free lane #4036 already established
# for a ceiling-blocked row a conflict-fix leg just pushed a resolution
# for (`coord.board_doctor._ceiling_blocked_ci_pending_candidates`/
# `run_conflict_fix_ceiling_pending_sweep`): never `WORK_LIKE_TYPES`, so it
# neither spends a #2972 fix round nor is refused by #3454's ceiling check
# (that check is something every CALLER of `dispatch_conflict_fix`
# consults for itself — see `coord.drive_queue.fix_round_ceiling_blocked_
# for_issue` — and the sweep this dispatches from is deliberately the one
# caller that does NOT, because being ceiling-blocked is the very thing
# that qualifies a row for this lane; see
# `coord.board_doctor._ceiling_blocked_integration_red_candidates`).
#
# Unlike the stale-rebase briefing above, this worker is NOT authorized to
# assume a pure, content-preserving rebase resolves everything: a semantic
# break needs a worker that can genuinely change code, the same shape as
# `coord.ci_fix`'s own briefing. What IS narrow here is the premise: the
# break must be confirmed caused SOLELY by the base's move (the branch's
# own pre-rebase diff already read green). If reproducing the failure shows
# otherwise — the branch's own change is independently broken, or no
# failure reproduces at all — guessing at a fix would mean "resolving"
# something that was never this cause's problem; the worker refuses
# instead (see `BASE_SYNC_MISMATCH_MARKER` below), mirroring every other
# conflict-fix variant's "stop rather than guess" posture.

# Marker a base-sync-fix worker's STUCK: line starts with when the
# premise that qualified this dispatch — a break caused solely by the
# target branch's move, not a problem with the branch's own diff — turns
# out not to hold once it actually reproduces the merged tree. Same
# convention as STALE_REBASE_MISMATCH_MARKER/REWORD_MISMATCH_MARKER: a
# fixed, machine-parseable string, not prose.
BASE_SYNC_MISMATCH_MARKER = "coord:conflict=base-sync-mismatch"

# Title prefix for a base-sync-fix conflict-fix dispatch — visible in the
# TUI Pipeline row so an operator can tell at a glance this used the
# #4050 budget-free lane rather than an ordinary investigate-tier fix-it
# leg.
BASE_SYNC_FIX_TITLE_PREFIX = "[base-sync-fix]"

BASE_SYNC_FIX_SYSTEM_PROMPT = f"""\
You are a Claude Code conflict-fix worker. This branch has NO textual merge \
conflict — GitHub reports it mergeable, and its own latest Test-gate \
verdict already read green — but a REQUIRED CI check is failing on the \
PR's merge ref anyway. GitHub's checks build this branch PLUS the target \
branch's current tip; the Test stage built this branch alone. The target \
branch moved under you and the combination broke, most often a compile \
error from a sibling PR's change to a shared type. Your job is to bring \
the current target branch in, fix exactly that breakage, and push.

Rules:
- The coordinator denies `gh` and `git push --force` for this worker. \
Don't try to use them — the harness will reject the call.
- Stay on the worker's branch — do NOT push to main / develop / target.
- Use git push --force-with-lease (NOT --force).
{SESSION_ENDS_ON_TURN_END_RULE}
- Rebase (not merge) onto the target branch, then reproduce the failure on \
that combined tree before touching anything. If nothing fails, or the \
SAME failure already reproduces on the branch's own pre-rebase diff \
alone, the premise behind this dispatch does not hold — stop with a \
STUCK: line starting with the exact marker \
`coord:conflict=base-sync-mismatch` rather than guess at an unrelated fix.
- Fix ONLY the breakage the base's move introduced — do not use this as a \
license for a broader refactor.
- Before you push, run the project's FULL local gate set — build AND \
test, never just a narrow compile check — and confirm every one of them \
passes. Merging the target branch can break a guard test (fmt, a \
line-count ratchet, a README-vs-code truth check, a comment lint, ...) \
even when the compile error itself is trivial.
- If you cannot fix the breakage with confidence, stop and say so with a \
STUCK: line. The coordinator escalates to a human; that is a fine outcome.

Progress reporting:
- After each significant step (rebased, failure reproduced, fix applied, \
full gate set green, pushed), output:
  STATUS: [what you just did] → [what you're about to do] → [confidence]
- If you stop, output the STUCK: line described above and wait for \
guidance.\
"""


def build_base_sync_fix_briefing(
    *,
    entry: QueuedMerge,
    repo_path: str,
    build_command: str | None,
    test_command: str | None,
) -> str:
    """Briefing for a conflict-fix dispatched against
    :data:`coord.queue_diagnose.CAUSE_INTEGRATION_RED` on a ceiling-blocked
    row (#4050) — see this module's own "base-sync fix" section header for
    the full shape and why this is a `type="conflict-fix"` dispatch rather
    than another `coord.ci_fix` fix-it leg.

    *build_command*/*test_command* come straight off `Config.repo(...)` —
    whichever of the two is configured is included as its own numbered
    step, so "the full local gate set" names a concrete command rather
    than leaving the worker to guess what else besides `test_command`
    counts as a gate.
    """
    test_cmd = test_command or "echo '(no test command configured)'"
    gate_steps = []
    if build_command:
        gate_steps.append(f"`{build_command}`")
    gate_steps.append(f"`{test_cmd}`")
    gate_set = " and ".join(gate_steps)
    lines: list[str] = [
        f"# Base-sync fix: {entry.repo_github} branch `{entry.branch}`",
        "",
        f"Issue: #{entry.issue_number} — {entry.issue_title}",
        "",
        f"`{entry.branch}` has no textual merge conflict against "
        f"`{entry.target_branch}` and its own latest Test-gate verdict "
        "already read green, but GitHub's required CI is failing on the "
        "PR's MERGE REF — this branch combined with the target branch's "
        "CURRENT tip, which the Test stage never builds. The target branch "
        "moved since this branch forked from it, and the combination "
        "broke.",
        f"Last known merge-gate error: {entry.error or 'unknown'}",
        "",
        "## Where you are",
        "",
        f"You are already in a dedicated git worktree checked out on "
        f"`{entry.branch}` — the coordinator created it for you. Work HERE.",
        "",
        f"Do **NOT** `cd {repo_path}` (that is the machine's shared base "
        "checkout) and do NOT `git checkout` / `git switch` anywhere. Leaving "
        f"the base checkout parked on `{entry.branch}` breaks every later "
        "dispatch against that branch on this machine (#1694).",
        "",
        "## Steps",
        "",
        "1. `git fetch origin`",
        f"2. `git rebase origin/{entry.target_branch}` — a rebase, not a "
        "merge, so this branch stays eligible for GitHub's rebase-merge "
        "and reproduces the exact tree GitHub's merge-ref CI builds.",
        "3. If a textual conflict appears during the rebase, this was not "
        "the semantic-only shape this dispatch was sent for — resolve it "
        "the same way an ordinary conflict-fix would (keep both sides' "
        "intent) and continue; a real conflict existing alongside the "
        "base-move breakage does not invalidate the rest of these steps.",
        f"4. Run the project's full local gate set — {gate_set} — on the "
        "now-rebased tree.",
        "5. If EVERY one of those commands passes, OR the same failure "
        "already reproduces when you check out the branch's own pre-"
        "rebase commit in isolation, the premise behind this dispatch "
        "does not hold (either nothing is actually broken, or the branch's "
        "own diff is independently broken, not just the combination). "
        "Stop here — do not guess at a fix, do not push — and end your "
        "turn with a STUCK: line starting with the exact marker "
        f"`{BASE_SYNC_MISMATCH_MARKER}` and a one-line reason, e.g.",
        "",
        f"    STUCK: {BASE_SYNC_MISMATCH_MARKER} — full gate set already "
        "passes on the rebased tree, nothing reproduces",
        "",
        "6. Otherwise, fix ONLY the breakage the target branch's move "
        "introduced — most often a compile error from a shared type a "
        "sibling PR changed underneath this branch. This is not a license "
        "for a broader refactor.",
        f"7. Re-run the full local gate set from step 4 — {gate_set} — and "
        "confirm every one of them passes.",
        f"8. `git push --force-with-lease origin {entry.branch}`",
        "9. Exit 0 if push succeeds; non-zero otherwise.",
        "",
        "The coordinator reads your STUCK: marker from your transcript, "
        "not your process exit code (which you cannot control), and "
        f"escalates to a human on issue #{entry.issue_number} if you stop.",
        "",
        "You will NOT use `gh` or `git push --force` — both are denied by",
        "the harness. The coordinator owns PR retries and issue posting.",
    ]
    return "\n".join(lines)


def base_sync_mismatch_verdict_in_text(text: str | None) -> bool:
    """True when a base-sync-fix conflict-fix worker's log carries the
    :data:`BASE_SYNC_MISMATCH_MARKER` — i.e. it refused because the
    #4050 "break caused solely by the base's move" premise did not hold
    once it actually reproduced the merged tree. Mirrors
    :func:`stale_rebase_mismatch_verdict_in_text`.
    """
    if not text:
        return False
    return BASE_SYNC_MISMATCH_MARKER in _decode_worker_text(text)


# ── #3522: reword-commit (issue_resolution_closing_keyword_in_commit) ──────
#
# `coord.merge_queue.process()`'s `issue_resolution_closing_keyword_in_commit`
# gate refuses to merge a branch whose PR is marked `ISSUE_RESOLUTION:
# partial`/`investigation` but whose commit message(s) still carry a
# GitHub closing keyword (`Fix`/`Fixes`/`Closes`/`Resolves #N`) for that
# SAME issue — GitHub auto-closes the issue from the commit message on
# merge regardless of what the PR body or the coordinator's own
# `close_issue()` chokepoint say. Unlike the PR-body half of the same gate
# (#1196/#1318), there is no `gh`-only rewrite for a commit message already
# on the branch — only a local rebase that REWORDS it can fix this, and
# nothing ever dispatched that rebase, so every such PR deadlocked:
# `coord merge` refuses every attempt, the drive-queue's own resume sweep
# (`coord.drive_queue._reconcile_blocked`) saw the same unfixable refusal
# and burned its resume budget relaunching into it, and only an operator
# force-push ever cleared it (claude-coordinator#3519).
#
# This section gives that gate a remedy worker, dispatched by
# `coord.merge_queue.process()` itself the moment the gate fires (see that
# module): a message-only rewrite, narrower even than the stale-rebase
# briefing above — it is authorized to change ONLY the wording of a commit
# SUBJECT that references this entry's own issue with a closing keyword,
# never the tree. Verified the same way the stale-rebase worker verifies a
# "just stale" premise: a content-addressed `git patch-id --stable` (and
# the working tree itself) must be byte-identical before and after the
# reword — if it isn't, something touched content, not just the message,
# and the worker refuses rather than force-push a silently-changed diff out
# from under a review that already approved a different tree.

# Marker a reword-commit worker's STUCK: line starts with when the rewrite
# was not content-preserving — a patch-id or tree mismatch, or a rebase
# conflict encountered while rewording. Same convention as
# STALE_REBASE_MISMATCH_MARKER/SEALED_SCOPE_STUCK_MARKER: a fixed,
# machine-parseable string, not prose.
REWORD_MISMATCH_MARKER = "coord:conflict=reword-mismatch"

# Title prefix for a reword-commit conflict-fix dispatch — visible in the
# TUI Pipeline row so an operator can tell at a glance this used the
# narrow, message-only briefing rather than the ordinary conflict-fix one.
REWORD_COMMIT_FIX_TITLE_PREFIX = "[reword-commit-fix]"

REWORD_COMMIT_FIX_SYSTEM_PROMPT = f"""\
You are a Claude Code conflict-fix worker. This branch's PR is marked \
`ISSUE_RESOLUTION: partial` or `ISSUE_RESOLUTION: investigation` — it does \
NOT fully resolve its issue — but one of its own commit messages still \
uses a GitHub closing keyword (`Fix`/`Fixes`/`Closes`/`Resolves #N`) for \
that same issue. GitHub auto-closes the issue from the commit message on \
merge, independent of the PR body, so this blocks the merge until the \
wording is fixed. Your job is a MESSAGE-ONLY rewrite: change the wording, \
never the content.

Rules:
- The coordinator denies `gh` and `git push --force` for this worker. \
Don't try to use them — the harness will reject the call.
- Stay on the worker's branch — do NOT push to main / develop / target.
{SESSION_ENDS_ON_TURN_END_RULE}
- Use git push --force-with-lease (NOT --force).
- Rewrite ONLY the commit subject/body wording that uses a closing keyword \
for this entry's own issue number — e.g. `Fix #N: ...` / `Fixes #N ...` / \
`Closes #N` / `Resolves #N` becomes `Refs #N: ...` (same text otherwise). \
Leave every other commit, and every other word of the ones you touch, \
untouched.
- Before rewriting, record the branch's content fingerprint: `git diff \
<target-branch>...HEAD | git patch-id --stable`, and its tree: `git \
diff <target-branch> HEAD` (expect no output — nothing ahead of the merge \
base besides this branch's own already-landed changes).
- Use `git rebase -i <target-branch>` with `reword` on the affected \
commit(s) (or, for a simple one-commit rewrite, `git commit --amend`), \
editing ONLY the wording described above.
- After rewriting, confirm BOTH fingerprints are UNCHANGED: the patch-id \
must match exactly, and `git diff <target-branch> HEAD` must produce the \
IDENTICAL output as before. A rewording that changes either means \
something touched content, not just the message — DO NOT push.
- If a conflict marker appears during the rebase, or either fingerprint \
differs after the reword, DO NOT push. Stop and end your turn with a \
STUCK: line that starts with the exact marker \
`coord:conflict=reword-mismatch`, e.g.
  STUCK: coord:conflict=reword-mismatch — patch-id before <hash>, after \
<hash> differ
The coordinator reads that marker from your transcript, not your process \
exit code (which you cannot control), and escalates to a human rather than \
force-pushing a diff review never saw.

Progress reporting:
- After each significant step (fingerprint recorded, reword done, \
fingerprint verified, pushed), output:
  STATUS: [what you just did] → [what you're about to do] → [confidence]
- If you stop, output the STUCK: line described above and wait for \
guidance.\
"""


def build_reword_commit_briefing(
    *,
    entry: QueuedMerge,
    repo_path: str,
    test_command: str | None,
) -> str:
    """Briefing for a conflict-fix dispatched against the #3522
    `issue_resolution_closing_keyword_in_commit` merge-gate refusal — a
    message-only rewrite of whichever commit(s) use a GitHub closing
    keyword for *entry.issue_number*, verified content-preserving (patch-id
    and tree both unchanged) the same way :func:`build_stale_rebase_briefing`
    verifies its "just stale" premise.

    *test_command* is accepted for signature symmetry with the other
    ``build_*_briefing`` functions, but a pure message rewrite changes no
    code, so this briefing does not ask the worker to re-run it — unlike
    :func:`build_conflict_fix_briefing`/:func:`build_stale_rebase_briefing`,
    both of which DO change (or might change) tracked files.
    """
    lines: list[str] = [
        f"# Reword commit for ISSUE_RESOLUTION: ambiguous closing keyword — "
        f"{entry.repo_github} branch `{entry.branch}`",
        "",
        f"`{entry.branch}`'s PR is marked `ISSUE_RESOLUTION: partial` or "
        "`ISSUE_RESOLUTION: investigation` — it does NOT fully resolve "
        f"#{entry.issue_number} — but a commit message on this branch still "
        f"uses a GitHub closing keyword for #{entry.issue_number}.",
        f"Reason: {entry.error or 'issue_resolution_closing_keyword_in_commit'}",
        "",
        f"Issue: #{entry.issue_number} — {entry.issue_title}",
        "",
        "## Where you are",
        "",
        f"You are already in a dedicated git worktree checked out on "
        f"`{entry.branch}` — the coordinator created it for you. Work HERE.",
        "",
        f"Do **NOT** `cd {repo_path}` (that is the machine's shared base "
        "checkout) and do NOT `git checkout` / `git switch` anywhere. Leaving "
        f"the base checkout parked on `{entry.branch}` breaks every later "
        "dispatch against that branch on this machine (#1694).",
        "",
        "## Steps",
        "",
        "1. `git fetch origin`",
        f"2. Record the pre-rewrite fingerprint: `git diff "
        f"origin/{entry.target_branch}...HEAD | git patch-id --stable` and "
        f"confirm `git diff origin/{entry.target_branch} HEAD` is what you "
        "expect it to be (whatever it is now, it must be IDENTICAL after "
        "the reword).",
        f"3. Find the commit(s) whose subject or body references "
        f"`#{entry.issue_number}` with a closing keyword — `Fix`/`Fixes`/"
        f"`Fixed`/`Close`/`Closes`/`Closed`/`Resolve`/`Resolves`/`Resolved` "
        f"immediately followed by `#{entry.issue_number}` — and reword ONLY "
        "that wording to `Refs`, via `git rebase -i "
        f"origin/{entry.target_branch}` (`reword` on each such commit) or "
        "`git commit --amend` if it is the tip commit. Change nothing else "
        "in the message and nothing in the diff.",
        f"4. Re-check the fingerprint from step 2: `git diff "
        f"origin/{entry.target_branch}...HEAD | git patch-id --stable` must "
        f"match EXACTLY, and `git diff origin/{entry.target_branch} HEAD` "
        "must be byte-identical to step 2's. If either differs, see "
        '"When NOT to guess" below.',
        f"5. `git push --force-with-lease origin {entry.branch}`",
        "6. Exit 0 if push succeeds; non-zero otherwise.",
        "",
        "## When NOT to guess",
        "",
        "This dispatch is authorized for a MESSAGE-ONLY rewrite — never a "
        "content change. If a conflict marker appears during the rebase, "
        "or either fingerprint from step 4 differs from step 2's, DO NOT "
        "push: something touched content, not just wording, and this "
        "worker's narrow authorization does not cover resolving that. Stop "
        "and end your turn with a `STUCK:` line that begins with the exact "
        f"marker `{REWORD_MISMATCH_MARKER}` and then names what happened, "
        "e.g.",
        "",
        f"    STUCK: {REWORD_MISMATCH_MARKER} — patch-id before <hash>, "
        "after <hash> differ",
        "",
        "The coordinator reads that marker from your transcript, not your "
        "process exit code (which you cannot control), and escalates to a "
        f"human on issue #{entry.issue_number} rather than force-pushing a "
        "diff the review that already approved this branch never saw.",
        "",
        "You will NOT use `gh` or `git push --force` — both are denied by "
        "the harness. The coordinator owns PR retries and issue posting.",
    ]
    return "\n".join(lines)


def reword_mismatch_verdict_in_text(text: str | None) -> bool:
    """True when a reword-commit conflict-fix worker's log carries the
    :data:`REWORD_MISMATCH_MARKER` — i.e. it refused to push because the
    rewrite was not content-preserving (a real conflict, or a patch-id/tree
    mismatch). Mirrors :func:`stale_rebase_mismatch_verdict_in_text`.
    """
    if not text:
        return False
    return REWORD_MISMATCH_MARKER in _decode_worker_text(text)


def detect_reword_mismatch(
    *,
    log_path: str | None = None,
    host: str | None = None,
    assignment_id: str | None = None,
    port: int = AGENT_PORT,
    timeout: float = 15.0,
) -> bool:
    """True when a finished reword-commit conflict-fix worker refused to
    push because its rewrite was not content-preserving (caught in step 4
    of :func:`build_reword_commit_briefing`).

    Mirrors :func:`detect_stale_rebase_mismatch` exactly (same
    local-log-then-agent-endpoint lookup, same best-effort ``False`` on any
    read/transport failure) but reads for :data:`REWORD_MISMATCH_MARKER` via
    :func:`reword_mismatch_verdict_in_text`.
    """
    if log_path:
        try:
            from pathlib import Path  # noqa: PLC0415

            p = Path(log_path)
            if p.exists():
                raw = p.read_text(encoding="utf-8", errors="replace")
                if reword_mismatch_verdict_in_text(raw):
                    return True
        except OSError:
            pass

    if host and assignment_id:
        try:
            resp = httpx.get(
                f"http://{host}:{port}/logs/{assignment_id}", timeout=timeout
            )
            resp.raise_for_status()
            return reword_mismatch_verdict_in_text(resp.text)
        except (httpx.HTTPError, httpx.TimeoutException):
            return False

    return False


def build_conflict_fix_briefing(
    *,
    entry: QueuedMerge,
    repo_path: str,
    test_command: str | None,
) -> str:
    """Assemble the conflict-fix worker's briefing. Pure function — testable."""
    test_cmd = test_command or "echo '(no test command configured)'"
    lines: list[str] = [
        f"# Conflict fix: {entry.repo_github} branch `{entry.branch}`",
        "",
        f"The merge of `{entry.branch}` → `{entry.target_branch}` failed.",
        f"Reason: {entry.error or 'unknown conflict'}",
        "",
        f"Issue: #{entry.issue_number} — {entry.issue_title}",
        "",
        "## Where you are",
        "",
        f"You are already in a dedicated git worktree checked out on "
        f"`{entry.branch}` — the coordinator created it for you. Work HERE.",
        "",
        f"Do **NOT** `cd {repo_path}` (that is the machine's shared base "
        "checkout) and do NOT `git checkout` / `git switch` anywhere. Leaving "
        f"the base checkout parked on `{entry.branch}` breaks every later "
        "dispatch against that branch on this machine (#1694).",
        "",
        "## Steps",
        "",
        "1. `git fetch origin`",
        f"2. `git pull --rebase origin {entry.target_branch}`",
        "3. Resolve any conflict markers.  Prefer additive merges; preserve",
        "   both sides when the conflict is in non-overlapping struct fields,",
        "   list entries, imports, or separate functions.",
        "4. Run the project's FULL configured test command — never just a "
        f"build/compile check — and confirm it passes: `{test_cmd}`. "
        "Merging the target branch can break a guard test (a README "
        "test-count check, a doc-vs-code consistency test, ...) even when "
        "the conflict hunk itself is additive and trivial.",
        f"5. `git push --force-with-lease origin {entry.branch}`",
        "6. Exit 0 if push succeeds; non-zero otherwise.",
        "",
        "## When NOT to guess",
        "",
        "If the conflict is **semantic** — the same function modified two",
        "different ways, contradictory logic, an API rename that the other",
        "side doesn't know about — DO NOT guess. Stop and end your turn",
        "with a `STUCK:` line that begins with the exact marker",
        f"`{SEMANTIC_STUCK_MARKER}` and then names the file(s) and line",
        "ranges in conflict, e.g.",
        "",
        f"    STUCK: {SEMANTIC_STUCK_MARKER} src/foo.py:40-72 — both sides",
        "    rewrote parse_args() differently",
        "",
        "The coordinator reads that marker from your transcript, not your",
        "process exit code (which you cannot control), to decide what",
        f"happens next: the outcome is posted on issue #{entry.issue_number}",
        "and the merge entry is either escalated for one stronger attempt",
        "or marked as needing human resolution.",
        "",
        "You will NOT use `gh` or `git push --force` — both are denied by",
        "the harness. The coordinator owns PR retries and issue posting.",
    ]
    return "\n".join(lines)


# ── Semantic-verdict detection (#1291) ──────────────────────────────────────


def _decode_worker_text(raw: str) -> str:
    """Return the human-readable text of a worker log.

    Handles both plain-text logs and the stream-json format (each line a
    JSON event) the agent writes by default — in the latter case the
    assistant text blocks are concatenated.  Mirrors the detection used by
    :func:`coord.progress.parse_completion_summary_from_agent`.

    #1710 inventory: kept as a direct ``coord.worker_events`` import — this
    decodes the generic Anthropic-Messages-API ``type: "assistant"`` /
    ``message.content`` envelope (not claude business semantics), same
    reasoning as the equivalent helpers in ``coord.review``/
    ``coord.plan_parser``.
    """
    if not _looks_like_stream_json(raw):
        return raw

    from coord.worker_events import _assistant_text, parse_event  # noqa: PLC0415

    decoded: list[str] = []
    for line in raw.splitlines():
        event = parse_event(line.rstrip("\n"))
        if event is None or event.type != "assistant":
            continue
        text = _assistant_text(event)
        if text:
            decoded.append(text)
    return "\n".join(decoded)


def _looks_like_stream_json(raw: str) -> bool:
    """True when *raw* is the agent's default stream-json log format (each
    non-comment, non-blank line a JSON event) rather than a plain-text log.

    Shared sniff used by :func:`_decode_worker_text` (whole-transcript
    decode, for marker search) and :func:`_latest_turn_text` (last-turn-only
    decode, for the final-message check) — the two need the same answer to
    "is this stream-json", so exactly one place answers it (#2096 "one
    question, one answer").
    """
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return stripped.startswith("{")
    return False


def semantic_verdict_in_text(text: str | None) -> bool:
    """True when a worker log carries the semantic-conflict marker."""
    if not text:
        return False
    return SEMANTIC_STUCK_MARKER in _decode_worker_text(text)


def detect_semantic_conflict(
    *,
    log_path: str | None = None,
    host: str | None = None,
    assignment_id: str | None = None,
    port: int = AGENT_PORT,
    timeout: float = 15.0,
) -> bool:
    """True when the finished conflict-fix worker reported a SEMANTIC conflict.

    Tries the local log file first (coordinator-local worker), then falls
    back to the agent's ``/logs/<id>`` endpoint for remote workers — the
    same two-step every other log-parsing consumer uses (review findings,
    plans, completion summaries).  Best-effort: any read/transport failure
    returns ``False``, which means "not semantic" and preserves today's
    HUMAN_REQUIRED behaviour.
    """
    if log_path:
        try:
            from pathlib import Path  # noqa: PLC0415

            p = Path(log_path)
            if p.exists():
                raw = p.read_text(encoding="utf-8", errors="replace")
                if semantic_verdict_in_text(raw):
                    return True
        except OSError:
            pass

    if host and assignment_id:
        try:
            resp = httpx.get(
                f"http://{host}:{port}/logs/{assignment_id}", timeout=timeout
            )
            resp.raise_for_status()
            return semantic_verdict_in_text(resp.text)
        except (httpx.HTTPError, httpx.TimeoutException):
            return False

    return False


def detect_stale_rebase_mismatch(
    *,
    log_path: str | None = None,
    host: str | None = None,
    assignment_id: str | None = None,
    port: int = AGENT_PORT,
    timeout: float = 15.0,
) -> bool:
    """True when a finished stale-rebase conflict-fix worker refused to push
    because its rebase was not content-preserving (a real conflict, or a
    patch-id mismatch it caught in step 7 of :func:`build_stale_rebase_briefing`).

    Mirrors :func:`detect_semantic_conflict` exactly (same local-log-then-
    agent-endpoint lookup, same best-effort ``False`` on any read/transport
    failure) but reads for :data:`STALE_REBASE_MISMATCH_MARKER` via
    :func:`stale_rebase_mismatch_verdict_in_text` instead of the semantic
    marker — the two dispatch types (stale-rebase vs. ordinary conflict-fix)
    are mutually exclusive per assignment, but callers that don't already
    know which kind they're looking at can safely check both (#3349 review).
    """
    if log_path:
        try:
            from pathlib import Path  # noqa: PLC0415

            p = Path(log_path)
            if p.exists():
                raw = p.read_text(encoding="utf-8", errors="replace")
                if stale_rebase_mismatch_verdict_in_text(raw):
                    return True
        except OSError:
            pass

    if host and assignment_id:
        try:
            resp = httpx.get(
                f"http://{host}:{port}/logs/{assignment_id}", timeout=timeout
            )
            resp.raise_for_status()
            return stale_rebase_mismatch_verdict_in_text(resp.text)
        except (httpx.HTTPError, httpx.TimeoutException):
            return False

    return False


def detect_already_upstream(
    *,
    log_path: str | None = None,
    host: str | None = None,
    assignment_id: str | None = None,
    port: int = AGENT_PORT,
    timeout: float = 15.0,
) -> bool:
    """True when a finished stale-rebase conflict-fix worker found the
    branch's content already fully present on the target (#3462) — the
    ``git merge-tree``/empty-diff checks in :func:`build_stale_rebase_briefing`
    steps 2/6 caught the branch being SUPERSEDED rather than in genuine
    conflict.

    Mirrors :func:`detect_stale_rebase_mismatch` exactly (same local-log-
    then-agent-endpoint lookup, same best-effort ``False`` on any read/
    transport failure) but reads for :data:`ALREADY_UPSTREAM_MARKER` via
    :func:`already_upstream_verdict_in_text`.

    Callers that check both this and :func:`detect_stale_rebase_mismatch`
    against the same log MUST check this one first (#3462 fix) — an
    already-upstream verdict must win over a bare "genuine content
    conflict" framing, since the two questions ("is there anything left to
    merge at all?" vs. "does the rebase conflict?") are answered by
    distinct, mutually exclusive markers in the same transcript.
    """
    if log_path:
        try:
            from pathlib import Path  # noqa: PLC0415

            p = Path(log_path)
            if p.exists():
                raw = p.read_text(encoding="utf-8", errors="replace")
                if already_upstream_verdict_in_text(raw):
                    return True
        except OSError:
            pass

    if host and assignment_id:
        try:
            resp = httpx.get(
                f"http://{host}:{port}/logs/{assignment_id}", timeout=timeout
            )
            resp.raise_for_status()
            return already_upstream_verdict_in_text(resp.text)
        except (httpx.HTTPError, httpx.TimeoutException):
            return False

    return False


# ── premature session end (backgrounded gate, no push) ─────────────────────
#
# Every verdict detector above (`detect_semantic_conflict`,
# `detect_stale_rebase_mismatch`, `detect_already_upstream`,
# `detect_reword_mismatch`) recognises a worker that investigated and
# DELIBERATELY stopped, via a fixed `STUCK:` marker — a sanctioned non-push
# outcome. A different shape leaves no marker at all: a worker rebases,
# launches the test/gate run with a background tool, and ends its turn with
# a status line like "Waiting for the gate." In `-p` mode that ended turn
# ends the whole session, so nothing it backgrounded ever finishes and no
# push is sent.
#
# Whether a leg actually pushed is answered in exactly one place —
# `coord.reconcile._head_unmoved_verdict`, which compares the branch's live
# head on GitHub against the head this attempt was dispatched against
# (#2096 "one question, one answer"; a worker's own prose claiming success
# is not evidence of it). The helper below answers a strictly different
# question — WHY a leg that provably did not push ended anyway — and only
# feeds the operator-facing diagnosis on that single path. It never decides
# success or failure on its own.

_PREMATURE_WAIT_MARKERS = (
    "waiting for",
    "wait for",
    "will wait for",
    "i'll wait for",
    "we'll wait for",
    "let's wait for",
    "while the gate",
    "while it finishes",
    "while they finish",
    "once the gate",
    "running in the background",
    "monitoring it in the background",
)


def looks_like_premature_wait(text: str | None) -> bool:
    """Best-effort prose check: does *text* — a conflict-fix worker's OWN
    final assistant turn — read as an announcement that it backgrounded a
    long-running step (a test run, a multi-stage gate) and would wait for
    that step to finish?

    A final turn carrying a `STUCK:` line is never a premature wait: every
    `coord:conflict=...` marker this module defines is written on such a
    line per the system prompts above, and a deliberate give-up may itself
    mention waiting (e.g. "waiting on a human decision"). Checking the
    marker family's shared `STUCK:` prefix keeps that exclusion correct as
    new marker kinds are added.

    Best-effort, and never a success/failure verdict on its own: it only
    sharpens the human-facing explanation of a leg that already provably
    did not push, mirroring the precedent in
    :func:`coord.worker_events.looks_like_policy_refusal`/
    :func:`coord.worker_events.looks_like_premise_refusal`.
    """
    if not text or "STUCK:" in text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _PREMATURE_WAIT_MARKERS)


def _latest_turn_text(raw: str) -> str | None:
    """Return the worker's most recent assistant turn's text out of *raw*.

    Handles both the agent's default stream-json log format (delegates to
    :func:`coord.worker_events.latest_assistant_turn_text_from_text`, which
    knows the real turn boundaries) and a plain-text log (no turn
    boundaries exist to find, so the whole decoded text stands in for "the
    final turn" — the same fallback :func:`_decode_worker_text` uses for
    marker search). Returns ``None`` when no assistant turn is found at
    all (distinct from an empty string, which means a real turn produced
    neither text nor a recognised tool call).
    """
    if not _looks_like_stream_json(raw):
        return raw or None

    from coord.worker_events import latest_assistant_turn_text_from_text  # noqa: PLC0415

    return latest_assistant_turn_text_from_text(raw)


def detect_premature_wait(
    *,
    log_path: str | None = None,
    host: str | None = None,
    assignment_id: str | None = None,
    port: int = AGENT_PORT,
    timeout: float = 15.0,
) -> bool:
    """Log-fetching counterpart to :func:`looks_like_premature_wait`, read
    against the worker's FINAL turn only (:func:`_latest_turn_text`) rather
    than the whole transcript — a mid-session "waiting for the tests" note
    before a later real push is not this failure shape.

    Tries the local log file first (coordinator-local worker), then falls
    back to the agent's ``/logs/<id>`` endpoint for remote workers, the same
    two-step every other detector in this module uses. Best-effort: any
    read/transport failure that leaves no transcript to examine returns
    ``False``, the same "cannot prove it" default as the sibling detectors.

    Callers reach this only for a leg already confirmed not to have pushed;
    it never answers that question itself (see this section's comment).
    """
    if log_path:
        try:
            from pathlib import Path  # noqa: PLC0415

            p = Path(log_path)
            if p.exists():
                raw = p.read_text(encoding="utf-8", errors="replace")
                return looks_like_premature_wait(_latest_turn_text(raw))
        except OSError:
            pass

    if host and assignment_id:
        try:
            resp = httpx.get(
                f"http://{host}:{port}/logs/{assignment_id}", timeout=timeout
            )
            resp.raise_for_status()
            return looks_like_premature_wait(_latest_turn_text(resp.text))
        except (httpx.HTTPError, httpx.TimeoutException):
            return False

    return False


def semantic_escalation_disabled(config: Config | None) -> bool:
    """True when a SEMANTIC give-up has nowhere to escalate to (#2566).

    ``pipeline.escalate_semantic_conflicts`` (#1291) defaults to ``False``
    and ``~/.coord/coordinator.yml`` does not turn it on, so on today's
    fleet a conflict-fix worker's semantic verdict always lands here: the
    tier-2 escalation is fully built but switched off. Distinguishing this
    from an ordinary "conflict-fix could not resolve" failure lets the
    HUMAN_REQUIRED message and GitHub comment say *why* no second attempt
    was made, instead of reading as if the tier ran and failed.

    This is the single source of truth for "is escalation allowed" — both
    the *whether to attempt it* decision
    (:func:`coord.reconcile._try_semantic_escalation`) and the *why not*
    message (:func:`coord.reconcile.on_conflict_fix_done`) call this rather
    than re-deriving the flag check independently, so the two can never
    disagree about the reason (#2566 review).

    Returns ``True`` (escalation unavailable) whenever *config* or its
    ``pipeline`` block is unavailable, matching ``_try_semantic_escalation``'s
    treatment of a missing config/pipeline as "cannot escalate" — a missing
    ``Config.pipeline`` is unreachable today (it always defaults via
    ``field(default_factory=PipelineConfig)``), so this only matters for
    defensive callers passing ``None`` directly.
    """
    pipeline = getattr(config, "pipeline", None)
    if pipeline is None:
        return True
    return not getattr(pipeline, "escalate_semantic_conflicts", False)


def has_prior_semantic_escalation(board: Board, merge_entry_id: str | None) -> bool:
    """True when this merge entry already had its ONE escalated attempt.

    Matches on any status — running, done, failed — so the escalation can
    never fire twice for the same entry.  A second semantic failure falls
    through to HUMAN_REQUIRED exactly as before (#1291: one retry, no loop).
    """
    if merge_entry_id is None:
        return False
    for a in list(board.active) + list(board.completed):
        if a.type != "conflict-fix":
            continue
        if a.review_of_assignment_id != merge_entry_id:
            continue
        if (a.issue_title or "").startswith(SEMANTIC_FIX_TITLE_PREFIX):
            return True
    return False


# ── Retry-cap guard ─────────────────────────────────────────────────────────


def _active_conflict_fix(board: Board, merge_entry_id: str | None) -> Assignment | None:
    """The running/pending conflict-fix row for *merge_entry_id*, if any.

    #4520: a sibling to :func:`_has_active_conflict_fix` that also hands
    back WHICH assignment is in flight, so a caller declining dispatch for
    this reason can name it (``conflict-fix <aid> already in flight``)
    instead of only asserting the bare fact.
    """
    if merge_entry_id is None:
        return None
    for a in list(board.active) + list(board.completed):
        if (
            a.type == "conflict-fix"
            and a.review_of_assignment_id == merge_entry_id
            and a.status in ("running", "pending")
        ):
            return a
    return None


def _has_active_conflict_fix(board: Board, merge_entry_id: str | None) -> bool:
    """True when a conflict-fix for *merge_entry_id* is running or pending."""
    return _active_conflict_fix(board, merge_entry_id) is not None


def _dispatched_error(assignment: Assignment) -> str | None:
    """The merge-failure text *assignment*'s briefing was built from.

    ``build_conflict_fix_briefing``/``build_semantic_conflict_briefing``
    both embed the triggering ``QueuedMerge.error`` verbatim (as a
    ``"Reason: …"``/``"Last merge error: …"`` line) — that's the only durable
    record of what the merge looked like *at dispatch time*, since
    ``on_conflict_fix_done`` clears ``entry.error`` back to ``None`` on
    success before the merge is retried. Returns ``None`` when the briefing
    doesn't carry either marker (e.g. a hand-built test ``Assignment``).
    """
    briefing = assignment.briefing or ""
    for line in briefing.splitlines():
        if line.startswith("Reason: "):
            return line[len("Reason: "):]
        if line.startswith("Last merge error: "):
            return line[len("Last merge error: "):]
    return None


def _dispatched_base_sha(assignment: Assignment) -> str | None:
    """The target-branch SHA a stale-rebase conflict-fix's briefing was
    dispatched against (#3859).

    :func:`build_stale_rebase_briefing` embeds the entry's live
    ``target_branch_head_sha`` verbatim as a ``"Target base SHA: …"`` line —
    the only durable record of which base THAT attempt actually targeted,
    since the merge queue never persists ``target_branch_head_sha`` itself
    (it is recomputed from GitHub on every ``process()`` tick). Returns
    ``None`` when the briefing carries no such line (an ordinary
    conflict-fix, a hand-built test ``Assignment``, or the literal
    ``"unknown"`` placeholder written when the base SHA could not be read at
    dispatch time) — callers must then fall back to the pre-#3859,
    base-SHA-blind behaviour rather than treat an absent anchor as a match
    or a mismatch.
    """
    briefing = assignment.briefing or ""
    for line in briefing.splitlines():
        if line.startswith("Target base SHA: "):
            value = line[len("Target base SHA: "):].strip()
            return value if value and value != "unknown" else None
    return None


# #3871: marker line :func:`dispatch_conflict_fix` appends to a conflict-fix
# Assignment's own STORED ``briefing`` — never sent to the worker (the
# worker gets the unmodified briefing text; this is appended only to the
# copy recorded on the Assignment/dispatched-ledger row) — recording the
# entry branch's HEAD SHA at the moment this attempt was dispatched. The
# only durable record of that anchor: ``QueuedMerge.branch_head_sha`` is
# transient and already holds the CURRENT (post-attempt) value by the time
# a completion hook asks, not the value it held at dispatch time.
DISPATCH_HEAD_SHA_PREFIX = "Conflict-fix dispatch anchor — branch HEAD SHA was "


def dispatched_branch_head_sha(briefing: str | None) -> str | None:
    """The entry branch's HEAD SHA recorded when a conflict-fix carrying
    *briefing* was dispatched (#3871).

    Takes the raw briefing text rather than an ``Assignment`` so any caller
    holding just that string — e.g. ``coord.notify``'s dispatched-ledger
    ``record["briefing"]``, which never builds a full ``Assignment`` — can
    use it without round-tripping through the board. Returns ``None`` when
    *briefing* carries no such line (predates this feature, a hand-built
    test briefing, or the literal ``"unknown"`` placeholder written when the
    SHA could not be read at dispatch time) — callers must then treat the
    push as unverifiable and fall back to trusting the worker's own exit
    status, exactly like the pre-#3871 behaviour.

    Takes the LAST matching line, not the first: the anchor is always
    appended as the final line of the stored briefing (see the one write
    site below), but ``entry.error``/``entry.issue_title`` — both
    GitHub-sourced, both embedded earlier in the briefing text — are
    free-form and could themselves start with this exact prefix, which
    would otherwise shadow the real anchor.
    """
    text = briefing or ""
    value: str | None = None
    for line in text.splitlines():
        if line.startswith(DISPATCH_HEAD_SHA_PREFIX):
            value = line[len(DISPATCH_HEAD_SHA_PREFIX):].strip()
    return value if value and value != "unknown" else None


def has_prior_conflict_fix(
    board: Board,
    merge_entry_id: str | None,
    *,
    current_error: str | None = None,
    ignore_stale_rebase_attempts: bool = False,
    current_base_sha: str | None = None,
    ignore_assignment_id: str | None = None,
) -> bool:
    """True when a second conflict-fix dispatch for *merge_entry_id* is blocked.

    Blocks when a conflict-fix is **active** (running/pending — don't spawn a
    duplicate) or has **genuinely failed** (failed/advisory — retry cap
    consumed, escalate to human).

    #784: a conflict-fix that completed **successfully** (``status="done"``)
    does *not* block a subsequent dispatch.  A successful rebase can be
    followed by a new conflict if other PRs merged in the meantime; that is a
    fresh situation and warrants a fresh fix attempt.  Only actual failures
    consume the one-per-entry cap.

    #2475: that "successful" carve-out assumed a ``done`` conflict-fix always
    resolved *something*. It doesn't when the merge was never blocked by a
    content conflict in the first place (e.g. a permanently-unmergeable
    branch-protection state) — the worker finds nothing to rebase, exits
    ``done``, and the merge queue retries into the *identical* failure
    forever (#2009's 38-turn thrash). When *current_error* is given and a
    prior ``done`` conflict-fix's dispatch-time error
    (:func:`_dispatched_error`) matches it exactly, that's the same blocker
    recurring unchanged — not a fresh conflict — so it now consumes the cap
    too. Callers that don't pass *current_error* keep the pre-#2475 behaviour
    (``done`` never blocks) since they have no error text to compare.

    *ignore_stale_rebase_attempts* (#3444): a stale-rebase dispatch
    (``dispatch_conflict_fix(..., stale_rebase=True)``, title prefixed
    :data:`STALE_REBASE_FIX_TITLE_PREFIX`) never even attempts a mechanical
    resolution — it is authorized ONLY for a pure, content-preserving
    rebase, and its own briefing embeds the SAME ``entry.error`` as its
    "Reason:" line. Without this flag, its refusal (agent-reported ``done``,
    downgraded to a give-up by the ``stale-rebase-mismatch`` marker — see
    :func:`detect_stale_rebase_mismatch`) would trip the #2475
    identical-error check above and block the ordinary conflict-fix #3444
    escalates to right after, even though the ordinary path hasn't been
    tried yet. Set by the one caller doing that escalation
    (:func:`coord.reconcile._try_ordinary_escalation_after_stale_mismatch`)
    to skip every stale-rebase-titled row entirely — active or not — so
    ONLY prior *ordinary* conflict-fix attempts count against the cap.

    *current_base_sha* (#3859): without it, a stale-rebase attempt's
    ``failed``/``advisory`` status consumes the cap FOREVER, regardless of
    whether the target branch has since moved again — treating "the base
    moved a second time" as indistinguishable from "the fix genuinely
    failed against the base that is still current". quadraui#1961 lived
    this: a stale-rebase attempt failed (or an ordinary conflict-fix did)
    against one base, a sibling PR merged and moved the base again, and the
    NEXT rebase attempt — against the new base — would have succeeded, but
    never got the chance because this function kept reporting the cap as
    spent. When *current_base_sha* is given, a stale-rebase row's own
    dispatched base (:func:`_dispatched_base_sha`) is compared against it:
    a MISMATCH means the base has moved since that attempt ran, so it is
    stale evidence about a block that no longer exists — it is skipped
    entirely (continues to the next assignment) rather than consuming the
    cap, for both the ``failed``/``advisory`` branch and the ``done`` +
    identical-error branch. A row with no recoverable base SHA
    (:func:`_dispatched_base_sha` returns ``None`` — predates #3859, or the
    base genuinely couldn't be read at dispatch time) is treated exactly as
    before: *current_base_sha* has nothing to compare against for it, so it
    falls through to the base-SHA-blind rules unchanged. Callers that don't
    pass *current_base_sha* get the pre-#3859 behaviour byte-for-byte.

    *ignore_assignment_id*: skip the ONE row whose own ``assignment_id``
    matches, regardless of its status. Unlike *ignore_stale_rebase_attempts*
    (which excludes a whole class of rows by title prefix), this excludes a
    single, specific attempt — the leg a caller already knows, by other
    means, did not represent a genuine failure (e.g. a conflict-fix that
    exited clean but never actually moved the branch: the SAME dispatch-time
    ``Reason:`` text as *current_error* would otherwise read, via the
    ``done`` + identical-error rule above, as "the same blocker recurring
    unchanged" and consume the cap — even though nothing was shown to have
    actually failed). The one caller doing that
    (:func:`coord.reconcile._try_ordinary_escalation_after_head_unmoved`)
    passes the just-completed leg's own ``assignment_id`` so ONLY an
    earlier, *different* ordinary attempt can still consume the cap.

    Thin wrapper around :func:`_classify_prior_conflict_fix`, which makes
    the same decision and additionally says WHY — used where the caller
    needs accurate escalation wording rather than a plain bool.
    """
    return _classify_prior_conflict_fix(
        board, merge_entry_id,
        current_error=current_error,
        ignore_stale_rebase_attempts=ignore_stale_rebase_attempts,
        current_base_sha=current_base_sha,
        ignore_assignment_id=ignore_assignment_id,
    ) is not None


# #3859 review: the escalation `_run_auto_revalidate_checks_stale` writes when
# `has_prior_conflict_fix` returns `True` used to assert "a fresh rebase
# cannot clear it (same base)" unconditionally — true for exactly one of
# three shapes that function folds into a single `True`. These let a caller
# pick accurate wording instead.
BLOCK_REASON_ACTIVE = "active"
BLOCK_REASON_SAME_BASE = "same_base"
BLOCK_REASON_BASE_UNKNOWN = "base_unknown"
BLOCK_REASON_ORDINARY_FAILURE = "ordinary_failure"


def _classify_prior_conflict_fix_detail(
    board: Board,
    merge_entry_id: str | None,
    *,
    current_error: str | None = None,
    ignore_stale_rebase_attempts: bool = False,
    current_base_sha: str | None = None,
    ignore_assignment_id: str | None = None,
) -> "tuple[str, Assignment] | tuple[None, None]":
    """The reason :func:`has_prior_conflict_fix` returns ``True``, the
    specific assignment that triggered it, or ``(None, None)`` when nothing
    blocks (#3859; the assignment half added by #4520).

    Exactly the same walk and the same decision points as
    :func:`has_prior_conflict_fix` — see that function's docstring for the
    full rationale of each branch — just returning WHY (and the triggering
    row) instead of only whether, for accurate escalation wording:

    * :data:`BLOCK_REASON_ACTIVE` — a conflict-fix is running/pending right
      now.
    * :data:`BLOCK_REASON_SAME_BASE` — a stale-rebase attempt failed (or
      recurred identically) against the base that is CONFIRMED still
      current: a fresh rebase genuinely cannot clear it.
    * :data:`BLOCK_REASON_BASE_UNKNOWN` — the same shape, but either
      *current_base_sha* or the attempt's own dispatched base
      (:func:`_dispatched_base_sha`) could not be read, so "same base" is
      not a claim this function can make — only "not known to have moved".
    * :data:`BLOCK_REASON_ORDINARY_FAILURE` — a non-stale-rebase
      conflict-fix failed or recurred; the base comparison never applies to
      it (it never claimed to be a pure rebase).

    :func:`_classify_prior_conflict_fix` is the pre-#4520 thin wrapper that
    drops the assignment and keeps returning only the reason — every
    existing caller of that name is unaffected.
    """
    if merge_entry_id is None:
        return None, None
    for a in list(board.active) + list(board.completed):
        if a.type != "conflict-fix":
            continue
        if a.review_of_assignment_id != merge_entry_id:
            continue
        if ignore_assignment_id is not None and a.assignment_id == ignore_assignment_id:
            continue
        is_stale_rebase_row = (a.issue_title or "").startswith(
            STALE_REBASE_FIX_TITLE_PREFIX,
        )
        if ignore_stale_rebase_attempts and is_stale_rebase_row:
            continue
        if (
            current_base_sha is not None
            and is_stale_rebase_row
            and a.status in ("failed", "advisory", "done", "cancelled")
        ):
            dispatched_base = _dispatched_base_sha(a)
            if dispatched_base is not None and dispatched_base != current_base_sha:
                # The base moved again since this attempt ran — new
                # evidence, not the same block recurring. Does not consume
                # the cap, same as an unrelated "done".
                continue
        # Active attempt in flight — prevent duplicate dispatch.
        if a.status in ("running", "pending"):
            return BLOCK_REASON_ACTIVE, a
        # Genuine failure — retry cap consumed, surface to human.
        if a.status in ("failed", "advisory"):
            if not is_stale_rebase_row:
                return BLOCK_REASON_ORDINARY_FAILURE, a
            if current_base_sha is None or _dispatched_base_sha(a) is None:
                return BLOCK_REASON_BASE_UNKNOWN, a
            return BLOCK_REASON_SAME_BASE, a
        if a.status == "done":
            if current_error is not None and _dispatched_error(a) == current_error:
                # Same failure text recurring after a "successful" fix means
                # nothing was actually fixed — treat like a genuine failure.
                if not is_stale_rebase_row:
                    return BLOCK_REASON_ORDINARY_FAILURE, a
                if current_base_sha is None or _dispatched_base_sha(a) is None:
                    return BLOCK_REASON_BASE_UNKNOWN, a
                return BLOCK_REASON_SAME_BASE, a
            # Otherwise: successful rebase, different (or unknown) situation
            # now → cap not consumed; a re-conflict is new.
        # "cancelled" falls through here too — a cancelled attempt did no
        # work, so it is treated the same as an unrelated "done": re-dispatch
        # is allowed.
    return None, None


def _classify_prior_conflict_fix(
    board: Board,
    merge_entry_id: str | None,
    *,
    current_error: str | None = None,
    ignore_stale_rebase_attempts: bool = False,
    current_base_sha: str | None = None,
    ignore_assignment_id: str | None = None,
) -> str | None:
    """Pre-#4520 shape of :func:`_classify_prior_conflict_fix_detail`: the
    reason alone, without the triggering assignment. Every caller that only
    ever needed the reason (:func:`has_prior_conflict_fix`,
    ``coord.commands.drive_queue``'s escalation wording) keeps this name.
    """
    reason, _assignment = _classify_prior_conflict_fix_detail(
        board, merge_entry_id,
        current_error=current_error,
        ignore_stale_rebase_attempts=ignore_stale_rebase_attempts,
        current_base_sha=current_base_sha,
        ignore_assignment_id=ignore_assignment_id,
    )
    return reason


def count_stale_rebase_attempts(board: Board, merge_entry_id: str | None) -> int:
    """Total stale-rebase conflict-fix dispatches ever made for
    *merge_entry_id*, regardless of status (#3859).

    This is the absolute bound :func:`has_prior_conflict_fix`'s
    *current_base_sha* skip does not provide on its own: that skip is
    correct in isolation (a base-move IS new evidence, not the same block
    recurring), but it has no ceiling — on a repo whose sibling merges land
    faster than one PR's own CI wall-clock, the skip can fire every tick
    forever, each one a fresh paid conflict-fix leg with no escalation
    (quadraui#1961's livelock, unbounded). A caller compares this against
    :data:`MAX_STALE_REBASE_RACE_ATTEMPTS` and escalates once the row has
    accumulated that many stale-rebase rows, win or lose — "this PR keeps
    losing races against its own repo's merge cadence" needs a human either
    way, not a fourth, fifth, sixth paid retry.
    """
    if merge_entry_id is None:
        return 0
    return sum(
        1
        for a in list(board.active) + list(board.completed)
        if a.type == "conflict-fix"
        and a.review_of_assignment_id == merge_entry_id
        and (a.issue_title or "").startswith(STALE_REBASE_FIX_TITLE_PREFIX)
    )


# ── Machine selection ───────────────────────────────────────────────────────


# #3353 root cause: the old picker's only exclusion was `busy` (derived
# purely from board rows), so a machine that had been offline for hours —
# zero `pending`/`running` assignments, same as a genuinely idle one — read
# as the BEST candidate and was picked ahead of healthy machines further
# down `coordinator.yml`'s machine list. `NO_MACHINE_CONFIGURED` and
# `ALL_CANDIDATES_UNREACHABLE` let a caller tell "nobody declares this
# repo" apart from "a live agent problem", instead of one ambiguous
# "no machine" bucket that was — per the issue's branch-3 analysis — nearly
# always actually the second thing.
NO_MACHINE_CONFIGURED = "no_capable_machine"
ALL_CANDIDATES_UNREACHABLE = "all_candidates_unreachable"
# #3599: every machine that declares this repo is paused, inside its
# quiet-hours window, or (the issue's own scope — "a cordoned host accepts
# NO new assignment of any type") under an active release cordon right now.
# This picker is reached from the MERGE side (`coord merge`'s conflict-fix
# dispatch, `coord/notify.py`'s stalled-pipeline arms) for a mechanical
# rebase that is new work for the machine it lands on — it did not
# previously exist anywhere, so there is no "tail of an in-flight leg"
# exemption to reach for here even in #2240's original theory. Distinct
# from ALL_CANDIDATES_UNREACHABLE (an agent/network problem) and
# NO_MACHINE_CONFIGURED (nobody declares the repo at all) — this is "every
# declared candidate is routable in principle, just not accepting new work
# right now", the same bounded, self-clearing wait every other #3599 picker
# leaves the row in rather than forcing it onto a draining host.
ALL_CANDIDATES_PAUSED = "all_candidates_paused"
# #3353 review (round 2): selection SUCCEEDED — a machine was picked and
# passed its liveness probe — and then the `POST /assign` to that very
# machine failed anyway. This is the "flapping machine" case the issue's
# "Second half" calls out: the probe and the real request disagree because
# they are seconds apart. Set on the pick handed back through
# `dispatch_conflict_fix`'s *machine_pick_out* (and ONLY there — never
# returned by `select_conflict_fix_machine`, which cannot know about a POST
# it doesn't make), so a caller's decline message can say "picked X, X then
# refused the assignment" instead of misreporting it as a config problem.
ASSIGN_POST_FAILED = "assign_post_failed"
# #3353 review (round 3): selection picked a machine, but that machine has
# no `repo_paths` entry for this repo — a `coordinator.yml` error, not a
# liveness or capacity problem. It used to be the one decline shape that
# left `pick.reason` empty, so `_record_conflict_fix_machine_failure`'s
# `if pick.reason:` guard skipped it and it produced NO durable audit row
# at all — the "silent failure" #3353 exists to eliminate, surviving in the
# one branch nobody looked at.
NO_REPO_PATH_CONFIGURED = "no_repo_path_configured"


@dataclass
class ConflictFixMachinePick:
    """Outcome of :func:`select_conflict_fix_machine` (#3353).

    As returned by :func:`select_conflict_fix_machine`, ``reason`` is only
    meaningful when ``machine is None``:

    - :data:`NO_MACHINE_CONFIGURED` — no configured machine declares this
      repo at all (unchanged from the pre-#3353 picker's only ``None``
      case).
    - :data:`ALL_CANDIDATES_UNREACHABLE` — one or more machines declare the
      repo, but a live reachability check (only performed when the caller
      opts in via *status_fetcher* — see that parameter below) found every
      one of them down right now. ``unreachable`` names them.
    - :data:`ALL_CANDIDATES_PAUSED` (#3599) — one or more machines declare
      the repo, but every one of them is currently paused, quiet-hours
      covered, or under a release cordon — see that constant.

    Never returned for "everyone's busy" — a busy-but-reachable machine is
    still picked (queues on the agent), exactly like before #3353.

    One reason DOES travel with a non-``None`` ``machine``, and only ever
    on the copy :func:`dispatch_conflict_fix` hands back through its
    *machine_pick_out* sink: :data:`ASSIGN_POST_FAILED`, meaning selection
    picked ``machine`` and then the ``POST /assign`` to it failed. See that
    constant. Callers reading a pick out of *machine_pick_out* must
    therefore test ``reason`` BEFORE falling back to a ``machine is not
    None`` branch.
    """

    machine: Machine | None
    reason: str = ""
    unreachable: tuple[str, ...] = ()


def select_conflict_fix_machine(
    repo_name: str,
    board: Board,
    config: Config,
    *,
    prefer_machine: str | None = None,
    status_fetcher: Callable[..., StatusResult] | None = None,
) -> ConflictFixMachinePick:
    """Pick a machine that has *repo_name* checked out. ``prefer_machine``
    wins if it can handle the repo (typically the original worker), so the
    rebase uses an existing local checkout.

    #3353: *status_fetcher* is the liveness-check opt-in. When ``None``
    (the default), this behaves EXACTLY like the pre-#3353 picker — busy
    exclusion only, "anyone (including busy)" as the last resort — so every
    existing caller that doesn't pass it is unaffected byte-for-byte.
    Passing a fetcher (production: :func:`coord.network.fetch_status`,
    tests: a fake) turns on a live ``/status`` probe of each candidate
    (:func:`coord.network.probe_reachable` — the SAME seam
    :func:`coord.dispatch.select_fix_machine` (#3208) uses, never
    ``/health``'s much heavier, cache-cold-prone check — see that
    function's docstring) and EXCLUDES a candidate confirmed unreachable,
    at any busy/idle rank, rather than treating "no assignments" as
    equivalent to "alive". A candidate with no probe result yet (the
    fetcher never got a chance to run because a higher-ranked one already
    won) is never probed at all — "unknown" is never manufactured into
    "dead"; it just never comes up.

    Ranking, best first, once liveness-checking is on:
    1. *prefer_machine*, if idle and reachable.
    2. Idle and reachable.
    3. Busy and reachable (still queues on the agent, but the agent is
       actually there to receive it).
    Only when NO candidate is reachable does this return ``None`` with
    :data:`ALL_CANDIDATES_UNREACHABLE` — distinct from
    :data:`NO_MACHINE_CONFIGURED`, and from the retry-cap "already in
    flight" refusal callers check for separately before ever reaching this
    function.

    #3599: candidates are filtered through the FULL cordon-inclusive
    `paused_set()` BEFORE any of the busy/liveness ranking above runs — the
    issue's own scope statement ("a cordoned host accepts NO new assignment
    of any type") names a conflict-fix leg explicitly, and unlike
    `select_fix_machine`/`pick_reviewer_machine`/`rank_smoke_machines`
    there was never a #2240 "tail of an in-flight leg" argument for this
    picker to begin with — a mechanical rebase is new work for whichever
    machine it lands on. A capable machine that is merely paused/quiet/
    cordoned is excluded the same way an unreachable one is, but reported
    under the distinct :data:`ALL_CANDIDATES_PAUSED` reason — this is a
    bounded, self-clearing wait (a pause lifts, a cordon expires), never an
    agent/network problem.
    """
    from coord.machine_pause import paused_set  # noqa: PLC0415

    all_capable = [m for m in config.machines if m.can_work_on(repo_name)]
    if not all_capable:
        return ConflictFixMachinePick(None, reason=NO_MACHINE_CONFIGURED)
    paused = paused_set(config.machines)
    candidates = [m for m in all_capable if m.name not in paused]
    if not candidates:
        return ConflictFixMachinePick(None, reason=ALL_CANDIDATES_PAUSED)

    busy = {a.machine_name for a in board.active if a.status in ("pending", "running")}
    live_check = status_fetcher is not None
    _reachable_cache: dict[str, bool] = {}

    def _alive(m: Machine) -> bool:
        if not live_check:
            return True
        if m.name not in _reachable_cache:
            ok, _reason = probe_reachable(m, status_fetcher=status_fetcher)
            _reachable_cache[m.name] = ok
        return _reachable_cache[m.name]

    # 1. The preferred machine if it's idle, can handle the repo, and (when
    #    liveness-checking is on) reachable.
    if prefer_machine is not None:
        preferred = next((m for m in candidates if m.name == prefer_machine), None)
        if preferred is not None and preferred.name not in busy and _alive(preferred):
            return ConflictFixMachinePick(preferred)

    # 2. Any idle, reachable machine that handles the repo.
    idle = [m for m in candidates if m.name not in busy and _alive(m)]
    if idle:
        return ConflictFixMachinePick(idle[0])

    if not live_check:
        # Pre-#3353 behaviour, preserved exactly: no liveness signal at
        # all → anyone (including busy) — the assignment queues on the
        # agent.
        return ConflictFixMachinePick(candidates[0])

    # 3. Busy but reachable — queues on the agent, which is at least there.
    busy_alive = [m for m in candidates if m.name in busy and _alive(m)]
    if busy_alive:
        return ConflictFixMachinePick(busy_alive[0])

    # Every candidate confirmed unreachable.
    dead = tuple(m.name for m in candidates if not _alive(m))
    return ConflictFixMachinePick(None, reason=ALL_CANDIDATES_UNREACHABLE, unreachable=dead)


def pick_conflict_fix_machine(
    repo_name: str,
    board: Board,
    config: Config,
    *,
    prefer_machine: str | None = None,
    status_fetcher: Callable[..., StatusResult] | None = None,
) -> Machine | None:
    """Back-compat thin wrapper around :func:`select_conflict_fix_machine`
    for callers that only want the picked machine, not the full reason —
    unchanged signature/behaviour by default (#3353)."""
    return select_conflict_fix_machine(
        repo_name, board, config,
        prefer_machine=prefer_machine, status_fetcher=status_fetcher,
    ).machine


# ── Dispatch ────────────────────────────────────────────────────────────────


def _record_rework_guard_decline(
    entry: QueuedMerge, kind: str, reason: str,
) -> None:
    """#4136: the durable, greppable trace a
    :func:`coord.drive_queue.may_dispatch_rework` refusal leaves — this
    module's own counterpart to :func:`_record_conflict_fix_machine_failure`
    (#3353), which only ever fires once machine selection has already run.
    This guard sits ahead of that, so without a row of its own here the
    refusal would leave no trace anywhere, and every caller of
    :func:`dispatch_conflict_fix` that reports a decline (e.g.
    ``board_doctor_permissions.sweep_dispatch_fixit_leg``,
    ``coord/commands/merge.py``) would keep blaming "no capable machine or
    one already active" for a cause that is neither.

    ``record_audit`` is itself best-effort (swallows all write failures),
    so a DB hiccup here never takes down the dispatch decline it's
    recording.
    """
    from coord.audit import record_audit  # noqa: PLC0415

    record_audit(
        tier="operational",
        category="merge",
        event_type="rework_guard_declined",
        actor="daemon",
        summary=f"{kind} not dispatched for {entry.repo_name}#{entry.issue_number}: {reason}",
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details={"reason": reason, "kind": kind},
    )


def _record_conflict_fix_machine_failure(
    entry: QueuedMerge, pick: ConflictFixMachinePick,
) -> None:
    """#3353: the durable, greppable trace a declined machine-selection used
    to never leave anywhere but a single ambiguous ``click.echo`` line at
    whichever of :func:`dispatch_conflict_fix`'s several call sites happened
    to trigger it (``coord/commands/merge.py``, ``coord/notify.py`` x2,
    ``coord/reconcile.py``'s semantic-escalation path). One audit row here
    covers all of them, keyed on the SAME ``pick.reason`` the caller-facing
    message can now quote instead of guessing.

    ``record_audit`` is itself best-effort (swallows all write failures),
    so a DB hiccup here never takes down the dispatch decline it's
    recording.
    """
    from coord.audit import record_audit  # noqa: PLC0415

    record_audit(
        tier="operational",
        category="merge",
        event_type="conflict_fix_dispatch_declined",
        actor="daemon",
        summary=(
            f"conflict-fix not dispatched for "
            f"{entry.repo_name}#{entry.issue_number}: {pick.reason}"
        ),
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details={"reason": pick.reason, "unreachable": list(pick.unreachable)},
    )


def _record_conflict_fix_early_decline(entry: QueuedMerge, reason: str) -> None:
    """#4520: the sibling of :func:`_record_conflict_fix_machine_failure`
    for a decline that happens BEFORE machine selection ever runs (no
    matching ``repos:`` entry, a conflict-fix already in flight, the retry
    cap). Before this, those three early-return paths left NO
    ``conflict_fix_dispatch_declined`` audit row at all — only the
    post-selection declines did — so an operator grepping the audit trail
    for this event type saw every post-selection decline but silently
    nothing for the three that are arguably the more common case (a
    conflict-fix already in flight is the everyday "nothing to do, it's
    already running" outcome). Same event type, same best-effort write
    (``record_audit`` swallows all write failures) as that sibling, just
    keyed on a plain reason string rather than a
    :class:`ConflictFixMachinePick`.
    """
    from coord.audit import record_audit  # noqa: PLC0415

    record_audit(
        tier="operational",
        category="merge",
        event_type="conflict_fix_dispatch_declined",
        actor="daemon",
        summary=(
            f"conflict-fix not dispatched for "
            f"{entry.repo_name}#{entry.issue_number}: {reason}"
        ),
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=entry.assignment_id,
        details={"reason": reason},
    )


def describe_conflict_fix_decline(
    machine_pick_out: "list[ConflictFixMachinePick]",
    decline_reason_out: "list[str] | None" = None,
) -> str:
    """Render the caller-facing reason a :func:`dispatch_conflict_fix` call
    returned ``None`` (#3353 item 4; #4520 split the pre-selection half out
    of the one combined string).

    ``machine_pick_out`` is the sink list the caller handed to
    ``dispatch_conflict_fix``; this is the ONE answer to "why didn't the
    conflict-fix land" for every caller that reports one — ``coord
    merge``'s ``_dispatch_conflict_fixes`` and ``coord/notify.py``'s two
    stalled-pipeline arms (#3353 review round 3: those two still printed a
    hardcoded ``(no machine / no repo_path)`` that conflated all four
    shapes, which is the same ambiguity item 4 set out to kill, and a
    second copy of this branching would be the #2096 drift the durable
    audit row already had to work around).

    *decline_reason_out* (#4520) is the sibling sink for every decline that
    happens BEFORE machine selection ever runs — no matching ``repos:``
    entry, a conflict-fix already in flight, the retry cap, or the #4133
    rework guard refusing (most commonly: the PR already merged or closed).
    When a caller passes it (and it was filled in), its first entry is
    THE answer — rendered verbatim, since :func:`dispatch_conflict_fix`
    already built the precise, caller-facing string at the point it had
    all the context (the repo name, the in-flight assignment id, …) to do
    so. A caller that still only passes the old ``machine_pick_out`` sink
    (pre-#4520 call sites this change does not touch) falls back to the
    same generic wording as before — accurate as "selection never ran",
    just not as specific as a caller that opts into the new sink gets.
    """
    if decline_reason_out:
        return decline_reason_out[0]
    if not machine_pick_out:
        return (
            "no repo config matches this repo, or dispatch was declined "
            "before machine selection ran"
        )
    pick = machine_pick_out[0]
    if pick.reason == ALL_CANDIDATES_UNREACHABLE:
        return (
            "every capable machine is unreachable right now "
            f"({', '.join(pick.unreachable)}) — an agent problem, not a "
            "capacity stall"
        )
    if pick.reason == NO_MACHINE_CONFIGURED:
        return "no configured machine can work on this repo"
    if pick.reason == ALL_CANDIDATES_PAUSED:
        return (
            "every capable machine is paused, quiet-hours covered, or "
            "cordoned for a release right now — waiting; none of those "
            "need a human to clear (#3599)"
        )
    if pick.reason == ASSIGN_POST_FAILED:
        # Selection ran and PICKED a machine; the `/assign` POST to it then
        # failed. The "flapping machine" the issue's Second half warns
        # about — a live probe and the real request seconds apart can
        # genuinely disagree. Must be tested before the `pick.machine is
        # not None` fallback below, which would otherwise mislabel it.
        name = pick.machine.name if pick.machine else "the picked machine"
        return (
            f"{name} passed its liveness probe but then refused the "
            "assignment POST — a flapping agent, not a capacity stall"
        )
    if pick.reason == NO_REPO_PATH_CONFIGURED:
        name = pick.machine.name if pick.machine else "the picked machine"
        return (
            f"no repo_path configured for {name} — a coordinator.yml "
            "problem, not a machine problem"
        )
    if pick.machine is not None:  # pragma: no cover — every decline shape
        # that carries a machine now sets an explicit reason above; kept as
        # a safety net rather than an unhandled branch.
        return "machine selection succeeded but dispatch declined downstream"
    # pragma: no cover — `pick.machine is None` always sets `pick.reason`
    # (see ConflictFixMachinePick's docstring).
    return "machine selection declined for an unrecorded reason"


# ── #4152: mechanical conflict regen via declared integration surfaces ─────


@dataclass(frozen=True)
class MechanicalSurfaceResolution:
    """Outcome of :func:`attempt_mechanical_surface_resolution`.

    ``ok`` is derived from an observation taken AFTER the push — a
    re-fetched ``git ls-remote`` of the branch, not merely the absence of
    an exception from the push subprocess — so a caller can trust it the
    same way it trusts :meth:`coord.merge_queue.GhOps.merge_pr`'s boolean
    return. ``detail`` is a human-readable reason (decline) or summary
    (success); never used for control flow.
    """

    ok: bool
    detail: str


def _surface_tail(text: str, limit: int = 4000) -> str:
    """Trim *text* to its last *limit* characters (#4152 decline/detail
    messages embed raw command output; this keeps them bounded)."""
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


def _surface_run(
    args: "list[str] | str",
    *,
    cwd: Path,
    timeout: float,
    shell: bool = False,
) -> subprocess.CompletedProcess:
    """``subprocess.run`` wrapper used by every step of the #4152 mechanical
    resolver: a ``subprocess.TimeoutExpired`` or ``OSError`` — both routine
    for a ``regen``/``check`` that legitimately takes up to 1800s — is
    turned into a synthetic non-zero :class:`subprocess.CompletedProcess`
    instead of propagating. Every call site already treats a non-zero
    ``returncode`` as "decline and clean up", so this keeps that the ONLY
    failure shape the resolver has to handle, and no exception can escape
    :func:`attempt_mechanical_surface_resolution` into its caller.
    """
    try:
        return subprocess.run(
            args, shell=shell, cwd=str(cwd),  # noqa: S602
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(
            args, 124, stdout="", stderr=f"timed out after {timeout}s: {e}",
        )
    except (subprocess.SubprocessError, OSError) as e:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr=str(e))


def _surface_rev_parse(cwd: Path, ref: str) -> str | None:
    """Resolve *ref* to a full SHA in *cwd*, or ``None`` on any failure."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", ref],
            cwd=str(cwd), capture_output=True, text=True, timeout=60,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if res.returncode != 0:
        return None
    sha = res.stdout.strip()
    return sha or None


def _surface_conflicted_paths(worktree: Path) -> list[str] | None:
    """List files *worktree* currently reports as unmerged, or ``None`` on
    a subprocess failure (never on "no conflicts" — that is ``[]``)."""
    try:
        res = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=str(worktree), capture_output=True, text=True, timeout=60,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if res.returncode != 0:
        return None
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _surface_worktree_path(repo_name: str, target_branch: str, branch: str) -> Path:
    """Throwaway worktree for one #4152 mechanical-resolution attempt.

    Under ``~/.coord/`` — separate from
    :func:`coord.revalidate.revalidation_worktree_path`'s directory (this one
    is pushed FROM, that one never is) — namespaced by repo/target/branch so
    two entries in the same repo never collide.
    """
    from coord.state import COORD_DIR  # noqa: PLC0415

    name = f"{repo_name}-{target_branch}--{branch}".replace("/", "-")
    return COORD_DIR / "conflict-fix-surface-worktrees" / name


def _remove_surface_worktree(repo_dir: Path, wt_path: Path) -> None:
    """Best-effort cleanup of *wt_path* — mirrors
    :func:`coord.revalidate._remove_worktree`'s belt-and-suspenders shape
    (an orphaned worktree registration, from a repo re-clone or a moved
    ``repo_path``, can make ``git worktree remove`` itself fail; ``prune``
    and an ``rmtree`` fallback still leave the daemon host clean). Never
    raises — called from a ``finally`` block.
    """
    import shutil  # noqa: PLC0415

    for args in (
        ["git", "worktree", "remove", "--force", str(wt_path)],
        ["git", "worktree", "prune"],
    ):
        try:
            subprocess.run(
                args, cwd=str(repo_dir), capture_output=True, text=True, timeout=60,
            )
        except (subprocess.SubprocessError, OSError):
            pass
    shutil.rmtree(wt_path, ignore_errors=True)


def _resolve_surfaces_in_worktree(
    wt_path: Path,
    entry: QueuedMerge,
    surfaces: list[IntegrationSurface],
    declared_paths: set[str],
    old_branch_sha: str,
) -> MechanicalSurfaceResolution:
    """Do the actual merge/resolve/regen/check/commit/push inside *wt_path*
    (already checked out at ``origin/{entry.target_branch}``).

    Never leaves *wt_path* mid-merge on a decline — every early return is
    preceded by ``git merge --abort``; the caller removes the worktree
    itself regardless of outcome. Every subprocess call (including the
    abort itself) goes through :func:`_surface_run`, so a
    ``TimeoutExpired``/``OSError`` anywhere in here degrades to an ordinary
    non-zero-returncode decline rather than propagating out of this
    function — see that helper's docstring.
    """
    def _abort() -> None:
        _surface_run(["git", "merge", "--abort"], cwd=wt_path, timeout=60)

    merged = _surface_run(
        ["git", "merge", "--no-ff", "--no-commit", f"origin/{entry.branch}"],
        cwd=wt_path, timeout=120,
    )
    if merged.returncode == 0:
        # A clean local merge is not the shape this resolves (the conflict
        # that triggered this call may already be stale) — decline and let
        # the caller's own unchanged CONFLICT handling re-evaluate it.
        _abort()
        return MechanicalSurfaceResolution(
            False, "merge is clean locally — not a real conflict"
        )

    conflicted = _surface_conflicted_paths(wt_path)
    if not conflicted:
        _abort()
        return MechanicalSurfaceResolution(
            False, "merge failed but reported no conflicted paths"
        )

    uncovered = sorted(p for p in conflicted if p not in declared_paths)
    if uncovered:
        _abort()
        return MechanicalSurfaceResolution(
            False,
            "conflicted path(s) not covered by a declared integration "
            f"surface: {', '.join(uncovered)}",
        )

    # Every conflicted path is a declared surface — take the base side
    # (`origin/{target_branch}`, checked out as `ours` in this worktree).
    for path in conflicted:
        took_base = _surface_run(
            ["git", "checkout", "--ours", "--", path], cwd=wt_path, timeout=60,
        )
        if took_base.returncode != 0:
            _abort()
            return MechanicalSurfaceResolution(
                False,
                f"could not take the base side of {path}: "
                f"{_surface_tail(took_base.stderr)}",
            )
        staged = _surface_run(["git", "add", "--", path], cwd=wt_path, timeout=60)
        if staged.returncode != 0:
            _abort()
            return MechanicalSurfaceResolution(
                False, f"could not stage {path}: {_surface_tail(staged.stderr)}",
            )

    conflicted_set = set(conflicted)
    ran_surfaces = [s for s in surfaces if conflicted_set & set(s.paths)]
    for surface in ran_surfaces:
        regen = _surface_run(
            surface.regen, shell=True, cwd=wt_path, timeout=1800,
        )
        if regen.returncode != 0:
            _abort()
            return MechanicalSurfaceResolution(
                False,
                f"regen command failed for {surface.paths}: "
                f"{_surface_tail(regen.stdout + regen.stderr)}",
            )
        for path in surface.paths:
            _surface_run(["git", "add", "--", path], cwd=wt_path, timeout=60)
        check = _surface_run(
            surface.check, shell=True, cwd=wt_path, timeout=1800,
        )
        if check.returncode != 0:
            _abort()
            return MechanicalSurfaceResolution(
                False,
                f"check command failed for {surface.paths}: "
                f"{_surface_tail(check.stdout + check.stderr)}",
            )

    remaining = _surface_conflicted_paths(wt_path)
    if remaining:
        _abort()
        return MechanicalSurfaceResolution(
            False,
            f"unresolved conflict remains after regen: {', '.join(remaining)}",
        )

    commit = _surface_run(
        [
            "git", "commit", "-m",
            f"Merge {entry.target_branch} into {entry.branch} "
            "(mechanical integration-surface regen)",
        ],
        cwd=wt_path, timeout=120,
    )
    if commit.returncode != 0:
        _abort()
        return MechanicalSurfaceResolution(
            False, f"commit failed: {_surface_tail(commit.stderr)}",
        )

    new_sha = _surface_rev_parse(wt_path, "HEAD")
    if not new_sha:
        return MechanicalSurfaceResolution(
            False, "resolved and committed, but could not read the new HEAD sha",
        )

    pushed = _surface_run(
        [
            "git", "push",
            f"--force-with-lease={entry.branch}:{old_branch_sha}",
            "origin", f"HEAD:{entry.branch}",
        ],
        cwd=wt_path, timeout=180,
    )
    if pushed.returncode != 0:
        return MechanicalSurfaceResolution(
            False, f"push failed: {_surface_tail(pushed.stderr)}",
        )

    # #2096: confirm from an observation taken AFTER the push — re-fetch the
    # branch ref from the remote rather than trusting the push subprocess's
    # exit code alone.
    confirm = _surface_run(
        ["git", "ls-remote", "origin", f"refs/heads/{entry.branch}"],
        cwd=wt_path, timeout=60,
    )
    remote_sha = confirm.stdout.split()[0] if confirm.stdout.strip() else None
    if confirm.returncode != 0 or not remote_sha:
        return MechanicalSurfaceResolution(
            False, "push reported success but the remote ref could not be "
            "re-confirmed afterward",
        )
    if remote_sha != new_sha:
        return MechanicalSurfaceResolution(
            False,
            f"push reported success but origin/{entry.branch} now reads "
            f"{remote_sha}, not the pushed {new_sha}",
        )

    names = ", ".join(sorted({p for s in ran_surfaces for p in s.paths}))
    return MechanicalSurfaceResolution(
        True,
        f"resolved {len(conflicted)} conflicted path(s) ({names}) via "
        f"{len(ran_surfaces)} integration surface(s); pushed {new_sha} to "
        f"{entry.branch}",
    )


def attempt_mechanical_surface_resolution(
    entry: QueuedMerge, config: Config | None,
) -> MechanicalSurfaceResolution:
    """#4152: resolve *entry*'s conflict mechanically when every file it
    touches is covered by one of the repo's declared
    ``Repo.integration_surfaces`` (#4151) — no ``claude -p`` worker.

    Builds a throwaway worktree at ``origin/{entry.target_branch}``, merges
    ``origin/{entry.branch}`` into it, and — only when EVERY conflicted path
    is a declared surface path — takes the base side of each (``git
    checkout --ours``), runs that surface's ``regen`` command, runs its
    ``check`` command, commits the resolved merge, and
    ``git push --force-with-lease``s the result back onto ``entry.branch``
    (never ``target_branch``). The merge commit's first parent is already
    ``target_branch``'s current tip, so the pushed branch composes onto it
    trivially — this is the same "the branch no longer conflicts" outcome a
    rebase-based conflict-fix worker produces, just reached as a merge
    commit rather than a linear replay; same as any other conflict-fix,
    this voids a prior review approval bound to the old patch-id (#4153 is
    the auto-reaffirm half of this story, not this slice's job).

    Declines (``ok=False``, *entry* untouched) the moment: *config* is
    ``None``; the repo declares no ``integration_surfaces``; no local
    checkout for the repo exists on this machine
    (:func:`coord.revalidate.local_repo_dir`); any git/subprocess step
    fails; the local merge turns out clean (no real conflict); ANY
    conflicted path is not covered by a declared surface; or a surface's
    own ``check`` command fails after its ``regen`` ran. The worktree is
    always removed before returning, success or decline.
    """
    if config is None:
        return MechanicalSurfaceResolution(False, "no config available")
    # `.repo()` is optional here the same way `GhOps.check_pr_mergeable` is
    # elsewhere in this codebase — a duck-typed test stub or an older/
    # minimal `Config`-alike without it must decline, not raise.
    repo_fn = getattr(config, "repo", None)
    repo_cfg = repo_fn(entry.repo_name) if repo_fn is not None else None
    surfaces = list(getattr(repo_cfg, "integration_surfaces", None) or [])
    if not surfaces:
        return MechanicalSurfaceResolution(
            False, f"{entry.repo_name} declares no integration_surfaces",
        )
    declared_paths: set[str] = set()
    for surface in surfaces:
        declared_paths.update(surface.paths)

    from coord.revalidate import local_repo_dir  # noqa: PLC0415

    repo_dir = local_repo_dir(config, entry.repo_name)
    if repo_dir is None or not repo_dir.exists():
        return MechanicalSurfaceResolution(
            False, "no local repo checkout available on this machine",
        )

    fetched = _surface_run(
        ["git", "fetch", "origin", "--prune"], cwd=repo_dir, timeout=120,
    )
    if fetched.returncode != 0:
        return MechanicalSurfaceResolution(
            False, f"git fetch failed: {_surface_tail(fetched.stderr)}",
        )

    old_branch_sha = _surface_rev_parse(repo_dir, f"origin/{entry.branch}")
    if not old_branch_sha:
        return MechanicalSurfaceResolution(
            False, f"could not resolve origin/{entry.branch}",
        )

    wt_path = _surface_worktree_path(
        entry.repo_name, entry.target_branch, entry.branch,
    )
    _remove_surface_worktree(repo_dir, wt_path)
    try:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return MechanicalSurfaceResolution(
            False, f"could not create worktree parent directory: {e}",
        )

    added = _surface_run(
        [
            "git", "worktree", "add", "--force", "--detach",
            str(wt_path), f"origin/{entry.target_branch}",
        ],
        cwd=repo_dir, timeout=120,
    )
    if added.returncode != 0:
        return MechanicalSurfaceResolution(
            False,
            f"could not create worktree at origin/{entry.target_branch}: "
            f"{_surface_tail(added.stderr)}",
        )

    try:
        result = _resolve_surfaces_in_worktree(
            wt_path, entry, surfaces, declared_paths, old_branch_sha,
        )
    finally:
        _remove_surface_worktree(repo_dir, wt_path)

    # #3696: same reasoning as `dispatch_conflict_fix`'s own post-dispatch
    # cancellation — the push above replaces whatever head `entry.branch`
    # currently points at, so a Test-stage leg still running/queued against
    # it would be verifying a commit that no longer exists. This function
    # (unlike `dispatch_conflict_fix`) receives no `board` to mutate and
    # have a caller persist later, so it loads and saves its own — best
    # effort, and never allowed to turn an already-pushed success into a
    # reported failure.
    if result.ok and entry.branch:
        try:
            from coord.smoke import cancel_stale_smoke_legs  # noqa: PLC0415
            from coord.state import load_board, save_board  # noqa: PLC0415

            fresh_board = load_board()
            if fresh_board is not None:
                cancel_stale_smoke_legs(
                    fresh_board, config,
                    repo_name=entry.repo_name, branch=entry.branch,
                )
                save_board(fresh_board)
        except Exception:  # noqa: BLE001 — best-effort, never voids a success
            pass

    return result


def dispatch_conflict_fix(
    entry: QueuedMerge,
    board: Board,
    config: Config,
    *,
    http_client: httpx.Client | None = None,
    prefer_machine: str | None = None,
    now: float | None = None,
    semantic: bool = False,
    model: str | None = None,
    stuck_summary: str | None = None,
    stale_rebase: bool = False,
    after_stale_rebase_mismatch: bool = False,
    after_head_unmoved_fix_assignment_id: str | None = None,
    reword_commit: bool = False,
    base_sync_fix: bool = False,
    mergeable: bool | None = None,
    status_fetcher: Callable[..., StatusResult] | None = None,
    machine_pick_out: "list[ConflictFixMachinePick] | None" = None,
    decline_reason_out: "list[str] | None" = None,
) -> Assignment | None:
    """Send a ``type="conflict-fix"`` assignment for *entry* to an agent.

    Returns the new ``Assignment``, or ``None`` when dispatch couldn't proceed
    (no capable machine, no ``repo_path`` configured, agent unreachable, …).
    The caller is responsible for persisting the board.

    *decline_reason_out* (#4520): an optional caller-supplied list this
    function appends a single, human-readable reason string to IMMEDIATELY
    BEFORE any ``None`` return that happened BEFORE machine selection ever
    ran — the sibling sink to *machine_pick_out* below, which only ever
    fills in for a decline that happens AFTER selection runs. Before this,
    every one of those early declines (no matching ``repos:`` entry, a
    conflict-fix already in flight, the retry cap, the #4133 rework guard)
    left *machine_pick_out* empty with no way to tell them apart, so
    :func:`describe_conflict_fix_decline` had to render ONE ambiguous
    string for all of them ("no repo config matches this repo, or
    dispatch was declined before machine selection ran") — which actively
    misled an operator reading it for a repo that very much HAS a
    ``repos:`` entry, because the real reason was an entirely different
    one of those four. Left empty (never appended) exactly when
    *machine_pick_out* would also stay empty: selection ran, in which case
    *machine_pick_out* carries the reason instead.

    *machine_pick_out* (#3353 review): an optional caller-supplied list this
    function appends the internal :class:`ConflictFixMachinePick` to,
    IMMEDIATELY BEFORE any ``None`` return that happened after selection
    actually ran. A caller that wants to explain WHY dispatch declined
    (``coord.commands.merge``'s failure echo) used to re-call
    :func:`select_conflict_fix_machine` a second time just to reconstruct
    that reason — doubling the live ``/status`` probes to every candidate
    for every declined dispatch, and opening a (very unlikely) TOCTOU
    window where the two calls could disagree if reachability flips
    between them. Passing a list here instead lets the caller read the
    SAME pick this call already made, at zero extra cost. Left empty (never
    appended) when dispatch declined BEFORE selection ever ran — the retry
    cap, an active conflict-fix already in flight, or no matching ``repos:``
    entry in ``coordinator.yml`` — which is itself useful signal: an empty
    list tells the caller "selection was never reached", distinct from
    "selection ran and declined".

    That includes the case where selection SUCCEEDED and the ``POST
    /assign`` to the picked machine then failed (a machine that passed its
    liveness probe and refused the request seconds later — the issue's
    "flapping machine"): the pick is appended with
    :data:`ASSIGN_POST_FAILED` and its ``machine`` still set, so the caller
    can name the machine that refused instead of reporting a config
    problem that doesn't exist.

    *status_fetcher* (#3353) opts machine selection into a live liveness
    check — see :func:`select_conflict_fix_machine`'s docstring; ``None``
    (the default) preserves the pre-#3353 busy-only selection exactly.
    Whenever selection declines with a machine-related reason (as opposed
    to the retry-cap/in-flight checks above, which already leave their own
    trace via the caller's ``HUMAN_REQUIRED``/audit handling), this writes
    a durable audit row (see :func:`_record_conflict_fix_machine_failure`)
    — #3353's #3: a conflict-fix that couldn't be dispatched used to leave
    no assignment row, no retry-cap consumption, and one ambiguous caller
    log line as its only trace. This makes that trace durable and
    greppable regardless of which of this function's several call sites
    triggered it.

    Retry cap: blocks on two conditions — (1) an **active** conflict-fix
    (``running``/``pending``) for this entry is already in flight, preventing
    duplicate dispatch; or (2) a **failed** conflict-fix (``failed``/
    ``advisory``) already completed, consuming the one-per-entry retry cap so
    the caller marks the entry ``HUMAN_REQUIRED``.  A ``done`` (successful)
    conflict-fix does *not* block a new dispatch — a successful rebase can be
    followed by a fresh conflict if other PRs merged in the meantime, and that
    warrants a new attempt rather than an immediate human escalation (#784) —
    UNLESS (#2475) *entry.error* is identical to the error the prior ``done``
    attempt was dispatched for, which means the merge failed the same way
    again with nothing actually fixed; see :func:`has_prior_conflict_fix`.

    ``semantic=True`` (#1291) dispatches the escalated second attempt: a
    different, less prescriptive briefing (see
    :func:`build_semantic_conflict_briefing`) and, with *model*, a stronger
    model.  It deliberately bypasses the *failed-prior* half of the retry
    cap — the mechanical attempt that just failed is precisely what triggers
    it — but is itself capped at one per entry by
    :func:`has_prior_semantic_escalation`, and still refuses to dispatch
    while another conflict-fix is in flight.  Because the escalated attempt
    is itself a ``conflict-fix`` row, its failure consumes the ordinary
    retry cap and the entry goes HUMAN_REQUIRED — no loop.

    #2555: when *entry.assignment_type* is a
    :data:`coord.models.SEALED_PATH_AUTHOR_TYPES` member (``test-author``/
    ``mock-author``) — captured on the entry at ``enqueue()`` time, so no
    extra board lookup is needed — and *semantic* is ``False``, this
    dispatches the sealed-aware briefing (see
    :func:`build_sealed_manifest_conflict_briefing`) instead of the ordinary
    one. The ordinary briefing is a guaranteed no-op for this branch class:
    its worker gets no authorization to touch ``tests/acceptance/**`` and
    this repo's own CLAUDE.md, loaded into every session regardless of
    ``system_prompt``, tells it never to. The sealed-aware briefing narrowly
    authorizes exactly the one file (a milestone's ``manifest.yml``) most of
    these conflicts actually live in, and refuses (STUCK, retry cap consumed
    exactly like any other conflict-fix failure) the moment the conflict
    reaches beyond it — same retry-cap and machine-selection logic as
    everywhere else in this function, only the briefing/system-prompt/title
    differ. Not wired into the ``semantic=True`` escalation path: a sealed
    entry's refusal is a scope boundary, not a call for a stronger model —
    the file stays sealed regardless of which model resolves it.

    ``stale_rebase=True`` (#3349) dispatches the remedy for a merge-gate
    refusal recorded SOLELY as CI staleness
    (``coord.notify``'s ``merge_gate_checks_stale`` stall reason) — no
    content conflict is known, only a base that moved since CI last ran.
    Uses :func:`build_stale_rebase_briefing` instead of the ordinary
    briefing: that one is narrower, authorizing only a PURE,
    content-preserving rebase (``git patch-id --stable`` verified
    unchanged before/after) and refusing — STUCK, retry cap consumed
    exactly like any other conflict-fix failure — the instant a real
    conflict marker or a content change shows up, rather than attempting
    to resolve it. Goes through the SAME retry-cap check as the ordinary
    (non-``semantic``) path below — a staleness-only block that recurs
    against the same error after a prior conflict-fix attempt escalates to
    a human exactly like a recurring mechanical conflict would.

    ``after_stale_rebase_mismatch=True`` (#3444) dispatches the ORDINARY
    conflict-fix path (same briefing/system-prompt/title as the plain
    ``else`` branch below — this is not a distinct dispatch kind, just a
    retry-cap carve-out) right after a stale-rebase worker's
    ``stale-rebase-mismatch`` refusal (not to be confused with an
    ``already-upstream`` verdict, #3462 — that one is NOT a conflict and
    never reaches this function): that verdict means the *just-stale*
    premise was wrong — the rebase was not content-preserving, so this may
    be an ordinary conflict that deserves the ordinary mechanical attempt,
    not an immediate HUMAN_REQUIRED. Passes
    ``ignore_stale_rebase_attempts=True`` to :func:`has_prior_conflict_fix`
    so the just-failed stale-rebase attempt — which never even tried a
    mechanical resolution — doesn't itself consume this cap; only a prior
    *ordinary* conflict-fix attempt does, capping this escalation at one
    per entry same as everything else here. #3349's safety property is
    unaffected: the stale-rebase worker itself still never resolves
    anything — only this ordinary worker (or its own semantic-escalation
    tier) may.

    ``reword_commit=True`` (#3522) dispatches the remedy for a merge-gate
    refusal recorded as ``issue_resolution_closing_keyword_in_commit``
    (``coord.merge_queue.process()``'s own gate, fired the moment it sees
    that refusal — no separate sweep call site needed) — a commit message
    on the branch carries a GitHub closing keyword for this entry's own
    issue even though the PR is marked ``ISSUE_RESOLUTION: partial``/
    ``investigation``. Uses :func:`build_reword_commit_briefing` instead of
    the ordinary briefing: narrower even than the stale-rebase one, it is
    authorized ONLY to reword the offending commit message(s) — never to
    change content — and verifies that with the same patch-id/tree
    fingerprint technique :func:`build_stale_rebase_briefing` uses to prove
    its own "just stale" premise. A mismatch (real content change, or a
    rebase conflict) refuses — STUCK, retry cap consumed exactly like any
    other conflict-fix failure — rather than force-pushing a diff the
    review that already approved this branch never saw. Goes through the
    SAME retry-cap check as the ordinary (non-``semantic``) path above — a
    reword that recurs against the same error after a prior attempt
    escalates to a human exactly like a recurring mechanical conflict
    would.

    *after_head_unmoved_fix_assignment_id* dispatches the ORDINARY
    conflict-fix path (same shape as ``after_stale_rebase_mismatch`` above —
    a retry-cap carve-out, not a distinct dispatch kind) right after a
    conflict-fix leg exited clean without ever moving the branch (see
    ``coord.reconcile._head_unmoved_verdict``). That leg's own dispatch-time
    briefing embeds the SAME ``entry.error`` as its ``Reason:`` line, so
    without an exclusion it would trip the ``done`` + identical-error rule
    in :func:`has_prior_conflict_fix` above and consume the cap even though
    it never demonstrated a genuine failure — only a missing or rejected
    push. Passes the just-completed leg's own ``assignment_id`` as
    ``ignore_assignment_id`` to :func:`has_prior_conflict_fix` so ONLY an
    earlier, *different* ordinary attempt still counts against the cap.

    ``base_sync_fix=True`` (#4050) dispatches the remedy for
    :data:`coord.queue_diagnose.CAUSE_INTEGRATION_RED` on a row that has
    already exhausted the #2972 fix-round ceiling — see this module's own
    "base-sync fix" section header above for the full shape. Uses
    :func:`build_base_sync_fix_briefing` instead of the ordinary briefing:
    broader than the stale-rebase one (it IS authorized to change code,
    not just rebase), but narrower than an ordinary fix-it leg — confined
    to the breakage the target branch's move introduced, with a worker-
    reported :data:`BASE_SYNC_MISMATCH_MARKER` refusal when that premise
    turns out not to hold. Goes through the SAME retry-cap check as the
    ordinary (non-``semantic``) path above — a base-sync fix that recurs
    against the same error after a prior attempt escalates to a human
    exactly like a recurring mechanical conflict would. The caller (see
    ``coord.board_doctor._dispatch_base_sync_fix``) is the one that
    confirms the #2972 ceiling AND re-confirms the cause live immediately
    before calling this — this function itself never consults either.

    #3871: every path above stamps the dispatched Assignment's STORED
    ``briefing`` (never the one sent to the worker) with the entry branch's
    pre-dispatch HEAD SHA — see :data:`DISPATCH_HEAD_SHA_PREFIX` and
    :func:`dispatched_branch_head_sha`. A clean worker exit is not proof the
    branch actually moved (a missing or rejected push looks identical), so
    the completion hook (``coord.reconcile.on_conflict_fix_done``) re-reads
    the branch's LIVE head from GitHub and compares it against this anchor
    before trusting a reported success.

    #4136: before any of the above, consults
    :func:`coord.drive_queue.may_dispatch_rework` for ``(entry.repo_name,
    entry.issue_number)`` — the same live question every rework dispatch
    site answers identically (#2096/#2085) — and returns ``None`` on a
    refusal without touching the retry cap, machine selection, or any
    GitHub write. This is the one call site among the seven that does NOT
    already have a caller that asked the same question moments earlier
    (``coord.board_doctor._dispatch_base_sync_fix`` does, for its own
    ``base_sync_fix=True`` path only — see that function's docstring — so
    this doubles one live read for that one path; every other path through
    here had no such caller).

    *mergeable* (#4563): the caller's own live reading of
    :func:`coord.github_ops.check_pr_mergeable` (or the equivalent
    bool-or-None vocabulary read off a cached gate snapshot) for
    *entry*'s PR — checked against
    :func:`coord.dispatch.may_dispatch_conflict_fix` right after the
    rework guard above, for every path EXCEPT ``stale_rebase``/
    ``reword_commit``/``base_sync_fix``, which address a stale CI read, a
    commit message, and a base-sync breakage respectively, none of which
    is the "is there a content conflict" question this guard answers.
    Declines (same early-decline shape as the rework guard, retry cap
    untouched) only when *mergeable* reads ``True`` — GitHub itself
    already reports no content conflict, so an ordinary/semantic
    conflict-fix leg would find nothing to resolve (quadraui#4103: four
    such legs in a row against a branch whose real, and only, problem was
    red CI). Defaults to ``None`` (unknown), which
    :func:`~coord.dispatch.may_dispatch_conflict_fix` always allows — a
    caller that hasn't read mergeability live is unaffected.
    """
    from coord.dispatch import may_dispatch_conflict_fix  # noqa: PLC0415
    from coord.drive_queue import may_dispatch_rework  # noqa: PLC0415

    rework_allowed, rework_reason = may_dispatch_rework(
        entry.repo_name, entry.issue_number, "conflict_fix", board=board,
    )
    if not rework_allowed:
        _record_rework_guard_decline(entry, "conflict_fix", rework_reason)
        if decline_reason_out is not None:
            decline_reason_out.append(rework_reason)
        return None

    if (
        not stale_rebase
        and not reword_commit
        and not base_sync_fix
        and not may_dispatch_conflict_fix(mergeable)
    ):
        reason = (
            "GitHub reports this PR as cleanly mergeable — no content "
            "conflict for a conflict-fix leg to resolve (#4563)"
        )
        _record_conflict_fix_early_decline(entry, reason)
        if decline_reason_out is not None:
            decline_reason_out.append(reason)
        return None

    if semantic:
        if has_prior_semantic_escalation(board, entry.assignment_id):
            reason = (
                "retry cap reached (1/1) — the one escalated semantic "
                "attempt for this entry is already spent"
            )
            _record_conflict_fix_early_decline(entry, reason)
            if decline_reason_out is not None:
                decline_reason_out.append(reason)
            return None
        active = _active_conflict_fix(board, entry.assignment_id)
        if active is not None:
            reason = f"conflict-fix {active.assignment_id} already in flight"
            _record_conflict_fix_early_decline(entry, reason)
            if decline_reason_out is not None:
                decline_reason_out.append(reason)
            return None
    else:
        block_reason, block_assignment = _classify_prior_conflict_fix_detail(
            board, entry.assignment_id, current_error=entry.error,
            ignore_stale_rebase_attempts=after_stale_rebase_mismatch,
            ignore_assignment_id=after_head_unmoved_fix_assignment_id,
        )
        if block_reason is not None:
            if block_reason == BLOCK_REASON_ACTIVE:
                aid = (
                    block_assignment.assignment_id
                    if block_assignment is not None else "?"
                )
                reason = f"conflict-fix {aid} already in flight"
            else:
                reason = "retry cap reached (1/1)"
            _record_conflict_fix_early_decline(entry, reason)
            if decline_reason_out is not None:
                decline_reason_out.append(reason)
            return None

    sealed_author = (
        not semantic
        and not stale_rebase
        and not reword_commit
        and not base_sync_fix
        and entry.assignment_type in SEALED_PATH_AUTHOR_TYPES
    )

    repo = config.repo(entry.repo_name)
    if repo is None:
        reason = f"no repos: entry for {entry.repo_name}"
        _record_conflict_fix_early_decline(entry, reason)
        if decline_reason_out is not None:
            decline_reason_out.append(reason)
        return None

    pick = select_conflict_fix_machine(
        entry.repo_name, board, config,
        prefer_machine=prefer_machine, status_fetcher=status_fetcher,
    )
    machine = pick.machine
    if machine is None:
        if pick.reason:
            _record_conflict_fix_machine_failure(entry, pick)
        if machine_pick_out is not None:
            machine_pick_out.append(pick)
        return None

    repo_path = machine.repo_path(entry.repo_name)
    if repo_path is None:
        # #3353 review (round 3): tag the reason and record the audit row
        # here too. Previously this branch left `pick.reason == ""`, so the
        # `if pick.reason:` guard above meant this was the ONE decline
        # shape with no durable trace — the exact silent-failure shape
        # item 3 of the issue exists to close, just via a config error
        # rather than a dead box.
        pick.reason = NO_REPO_PATH_CONFIGURED
        _record_conflict_fix_machine_failure(entry, pick)
        if machine_pick_out is not None:
            machine_pick_out.append(pick)
        return None

    if semantic:
        briefing = build_semantic_conflict_briefing(
            entry=entry,
            repo_path=repo_path,
            test_command=repo.test_command,
            stuck_summary=stuck_summary,
        )
        system_prompt = SEMANTIC_CONFLICT_SYSTEM_PROMPT
        # #1291 visibility: the title is what the TUI Pipeline row shows, so
        # the operator can see a semantic merge was attempted (and by which
        # model) rather than discovering it post-merge.
        title = f"{SEMANTIC_FIX_TITLE_PREFIX} {entry.issue_title}"
        if model:
            title = f"{SEMANTIC_FIX_TITLE_PREFIX}[{model}] {entry.issue_title}"
    elif stale_rebase:
        briefing = build_stale_rebase_briefing(
            entry=entry,
            repo_path=repo_path,
            test_command=repo.test_command,
        )
        system_prompt = STALE_REBASE_FIX_SYSTEM_PROMPT
        title = f"{STALE_REBASE_FIX_TITLE_PREFIX} {entry.issue_title}"
    elif reword_commit:
        briefing = build_reword_commit_briefing(
            entry=entry,
            repo_path=repo_path,
            test_command=repo.test_command,
        )
        system_prompt = REWORD_COMMIT_FIX_SYSTEM_PROMPT
        title = f"{REWORD_COMMIT_FIX_TITLE_PREFIX} {entry.issue_title}"
    elif base_sync_fix:
        briefing = build_base_sync_fix_briefing(
            entry=entry,
            repo_path=repo_path,
            build_command=repo.build_command,
            test_command=repo.test_command,
        )
        system_prompt = BASE_SYNC_FIX_SYSTEM_PROMPT
        title = f"{BASE_SYNC_FIX_TITLE_PREFIX} {entry.issue_title}"
    elif sealed_author:
        briefing = build_sealed_manifest_conflict_briefing(
            entry=entry,
            repo_path=repo_path,
            test_command=repo.test_command,
        )
        system_prompt = SEALED_MANIFEST_CONFLICT_SYSTEM_PROMPT
        title = f"{SEALED_CONFLICT_FIX_TITLE_PREFIX} {entry.issue_title}"
    else:
        briefing = build_conflict_fix_briefing(
            entry=entry,
            repo_path=repo_path,
            test_command=repo.test_command,
        )
        system_prompt = CONFLICT_FIX_SYSTEM_PROMPT
        title = f"[conflict-fix] {entry.issue_title}"

    # Merge repo-level deny rules with the conflict-fix-specific ones so
    # `gh` and `git push --force` are actually denied (not just discouraged
    # by the system prompt).  Dedupe by simple set conversion — patterns
    # are exact strings on the agent side, so collisions are safe to fold.
    repo_deny = (
        list(repo.worker_permissions.deny) if repo.worker_permissions else []
    )
    deny_commands = list(dict.fromkeys(repo_deny + CONFLICT_FIX_DENY_COMMANDS))

    payload = {
        "repo_name": entry.repo_name,
        "repo_path": repo_path,
        "issue_number": entry.issue_number,
        "issue_title": title,
        "briefing": briefing,
        "files_allowed": [],
        "files_forbidden": [],
        "pull_repos": [],
        "deny_commands": deny_commands,
        "type": "conflict-fix",
        "system_prompt": system_prompt,
        "review_target": entry.branch,
        # #1694 (review finding): `branch` is the wire field every other
        # dispatcher (dispatch.py/review.py/smoke.py/gate_b.py/auto_loop.py/
        # reconcile.py) fills with the REPO'S REAL default/integration branch
        # — `_setup_worktree`'s and `_restore_base_checkout`'s `default_branch`
        # come straight from it (`assignment.spec.branch or "main"`). This
        # dispatcher used to send `entry.branch` here too — the SAME value as
        # `target_branch` below (the work branch) — so a base checkout parked
        # on `entry.branch` looked identical to "already on the default
        # branch" and both Part A's restore and Part B's `_git_worktree_add`
        # remedy silently no-op'd (`branch == default_branch` short-circuit).
        # `entry.target_branch` is the merge target `QueuedMerge` actually
        # carries for this entry (repo.default_branch, or the milestone
        # feature branch when the repo opted into that git model — see
        # merge_queue.enqueue) — exactly the "default branch" Part A/B need,
        # and never equal to `entry.branch` by construction.
        "branch": entry.target_branch or "main",
        # #277: pin the agent to the original branch — otherwise it derives a
        # slug from the "[conflict-fix] …" issue_title and pushes the rebase
        # to an orphan branch, leaving the real PR stale.
        "target_branch": entry.branch,
    }
    if model:
        # Same wire shape the fix/review dispatchers use: the alias is
        # resolved to a pinned exact model id when `models.versions` maps it.
        payload["model"] = config.models.resolve(model)

    url = f"http://{machine.host}:{AGENT_PORT}/assign"
    client = http_client or httpx
    try:
        resp = client.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
        resp.raise_for_status()
        agent_response = resp.json()
    except (httpx.HTTPError, httpx.TimeoutException):
        # #3353 review (round 2): selection RAN and succeeded here — the
        # machine was picked and (when the caller opted into
        # *status_fetcher*) passed a live probe moments ago — and the
        # `/assign` POST still failed. Without this append, *machine_pick_out*
        # stayed empty and the caller's decline message read "selection was
        # never reached", which is the opposite of what happened. Mutating
        # `pick.reason` rather than building a new pick keeps `pick.machine`
        # (the machine that actually refused) attached to the reason.
        pick.reason = ASSIGN_POST_FAILED
        if machine_pick_out is not None:
            machine_pick_out.append(pick)
        return None

    # #3871: record the branch's pre-dispatch HEAD SHA on the STORED copy
    # of the briefing only — `payload["briefing"]` above (already sent to
    # the agent) is untouched, so the worker's own instructions never
    # change. `coord.reconcile.on_conflict_fix_done` reads this back via
    # `dispatched_branch_head_sha` to confirm a clean worker exit actually
    # moved the branch, instead of trusting the exit status alone.
    recorded_briefing = (
        f"{briefing}\n\n{DISPATCH_HEAD_SHA_PREFIX}"
        f"{entry.branch_head_sha or 'unknown'}"
    )

    fix_assignment = Assignment(
        machine_name=machine.name,
        repo_name=entry.repo_name,
        issue_number=entry.issue_number,
        issue_title=title,
        files_allowed=[],
        files_forbidden=[],
        briefing=recorded_briefing,
        model=model,
        assignment_id=agent_response.get("id") or uuid.uuid4().hex[:12],
        status="running",
        branch=entry.branch,
        dispatched_at=now if now is not None else time.time(),
        type="conflict-fix",
        review_target=entry.branch,
        review_of_assignment_id=entry.assignment_id,
    )
    board.active.append(fix_assignment)

    from coord.state import record_dispatched_assignment  # noqa: PLC0415

    record_dispatched_assignment(
        assignment=fix_assignment,
        repo_github=repo.github,
    )

    # #1038: operational-tier row alongside the business-tier "dispatched"
    # row `record_dispatched_assignment` already writes.  The business row
    # marks WHAT happened (a conflict-fix assignment was dispatched); this
    # marks that it was the coordinator's own automatic mechanical-conflict
    # classification/retry-cap logic that decided to do it, not a human
    # picking this entry — the same distinction the other #1038 hooks draw.
    from coord.audit import record_audit  # noqa: PLC0415

    record_audit(
        tier="operational",
        category="merge",
        event_type=(
            "semantic_conflict_escalated" if semantic else "conflict_fix_dispatched"
        ),
        actor="daemon",
        summary=(
            f"semantic conflict escalated to {model or 'default model'}: "
            f"{entry.repo_name}#{entry.issue_number} → {machine.name}"
            if semantic
            else f"conflict-fix dispatched: {entry.repo_name}#{entry.issue_number} "
            f"→ {machine.name}"
        ),
        repo=entry.repo_name,
        issue=entry.issue_number,
        assignment_id=fix_assignment.assignment_id,
        machine=machine.name,
        details={
            "merge_entry_id": entry.assignment_id,
            "semantic": semantic,
            "model": model,
            # #2555: lets the audit trail (and anyone diffing it) tell a
            # narrowly-authorized sealed-manifest dispatch apart from the
            # ordinary conflict-fix without re-deriving it from the title.
            "sealed_author": sealed_author,
            # #3349 review (non-blocking): same reasoning as sealed_author
            # above — lets the audit trail distinguish a staleness-only
            # rebase dispatch from an ordinary conflict-fix without
            # re-deriving it from the assignment title prefix.
            "stale_rebase": stale_rebase,
            # #3444: distinguishes an ordinary conflict-fix dispatched
            # normally from one escalated right after a stale-rebase
            # worker's mismatch refusal — same title/briefing either way,
            # so this is the only durable trace of which path led here.
            "after_stale_rebase_mismatch": after_stale_rebase_mismatch,
            # #3522: same reasoning — distinguishes the message-only reword
            # remedy from every other conflict-fix flavour without
            # re-deriving it from the title prefix.
            "reword_commit": reword_commit,
            # #4050: same reasoning — distinguishes the budget-free
            # base-sync remedy for a ceiling-blocked `integration-red` row
            # from every other conflict-fix flavour without re-deriving it
            # from the title prefix.
            "base_sync_fix": base_sync_fix,
        },
    )

    # #3696: the rebase/force-push this conflict-fix is about to perform
    # replaces whatever head `entry.branch` currently points at — any
    # Test-stage leg still running/queued against that branch is about to
    # be testing a commit that's going away. Cancel it rather than let it
    # burn a machine producing a verdict nobody will trust.
    if entry.branch:
        from coord.smoke import cancel_stale_smoke_legs  # noqa: PLC0415

        cancel_stale_smoke_legs(
            board, config, repo_name=entry.repo_name, branch=entry.branch,
        )

    return fix_assignment
