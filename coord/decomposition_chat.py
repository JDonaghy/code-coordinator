"""#2533 (ms-67 contract §4c): dispatch a `type="decomposition-chat"` session
for "Pull into decomposition session" — the TUI action that turns an
Approved-work-items row that the client has actually signed off on into a
briefed `claude -p` chat whose job is to decide whether the work is
oracle-loop-shaped, file the resulting GitHub issue(s) via `coord issue
create`, and queue them via `coord drive-queue add`.

Used by `coord portal decompose-chat <submission_id>` (the CLI command the
TUI shells out to, mirroring `coord new-issue-chat` / `coord milestone chat`
— see `coord/new_issue_chat.py` / `coord/milestone_dispatch.py` for the two
precedents this module follows).

**Reads through the existing bridge, never a new direct portal read**
(#2533's own briefing): the submission's four briefing fields (outcome /
audience / done-definition / constraints) plus its server-resolved mapped
repo(s) come from :func:`coord.approved_work.approved_submissions` — the same
function that already serves the TUI's `/board` `approved_submissions` block
(#2532) — rather than re-deriving them from `coord.portal_store` directly.

**#2661:** that shared function now also returns never-signed-off
`signoff_status == "new"` rows (a request that has arrived but that nobody
has acted on yet), so :func:`dispatch_decomposition_chat` filters on
`signoff_status == "approved"` itself before treating a row as eligible —
see that function's docstring. Filing real issues and queuing real dispatch
work must stay gated on an actual customer sign-off; the panel's own
"nothing started yet" widening must not silently become a second way to
skip that gate.

**Machine selection is generalized to every mapped repo** (contract §4c):
unlike :func:`coord.new_issue_chat.pick_new_issue_chat_machine` (one repo),
a submission can map to more than one repo, and the picked machine must be
able to work on ALL of them — a session that can only reach some of the
repos it's meant to decompose into is worse than refusing outright. §6.7
flags this as a genuinely open question the contract does not resolve beyond
"refuse clearly" — this module's refusal is a plain `RuntimeError`, same
posture every other dispatcher in this file already uses.
"""
from __future__ import annotations

import datetime
import logging
import re
import time
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from coord.config import Config
    from coord.milestone_order import WorkOrderNode
    from coord.models import Assignment, Board, Machine, Repo, SplitProposal
    from coord.parentage import ParentRef
    from coord.preflight_size import SplitVerification

_log = logging.getLogger(__name__)

#: Sentinel `issue_title` this module writes onto the dispatched assignment
#: — mirrors `dispatch_new_issue_chat`'s own `"(new issue draft)"` sentinel
#: for a chat type with no real GitHub issue yet. The TUI's own bind path
#: (`tui/src/app/dialogs.rs::maybe_bind_pending_decomposition_chat`) matches
#: on this exact string (with the submission id substituted in) since
#: `Assignment` carries no `submission_id` column of its own — see that
#: function's doc comment for why this is the module's own choice, not
#: something #2533's contract pins.
def _issue_title(submission_id: str) -> str:
    return f"decomposition: {submission_id}"


# ── #2750 (IL-4): mode selection — ask/propose posture vs file-straight-through ──

#: The portal's own placeholder for a field the client's quick-submission
#: flow never asked for (see #2750's issue body, `portal_submissions.
#: customer_json`) — coord doesn't own this string, it just recognizes it as
#: equivalent to "missing" the same way an empty string is.
NOT_CAPTURED_SENTINEL = "Not captured at first contact"


def _field_missing(value: Any) -> bool:
    """True when *value* carries no real content — absent, blank, or the
    portal's own "not captured at first contact" placeholder (#2750).

    #2864: the portal never sends the bare sentinel — it's the leading
    clause of a longer sentence (e.g. ``"Not captured at first contact —
    this came in through the contact form, so it still needs to be agreed
    with the customer."``, em dash and all), so this matches the sentinel
    as a **prefix**, casefolded and whitespace-normalised, rather than by
    exact equality. A prefix match still leaves real content that merely
    *mentions* the phrase mid-sentence reading as present, since the
    sentinel then isn't at the start.
    """
    if not isinstance(value, str):
        return True
    text = " ".join(value.split())
    if not text:
        return True
    sentinel = " ".join(NOT_CAPTURED_SENTINEL.split())
    return text.casefold().startswith(sentinel.casefold())


#: Files `coord repo create` seeds into a brand-new repo as its first
#: commit(s) (#2747): `README.md` from `create_repo`'s own `--add-readme`,
#: plus `CLAUDE.md`, a CI workflow, and the ported `.githooks/*` from its
#: own seed commit (`coord.commands.repo._seed_files`). Kept here rather
#: than imported from `coord.commands.repo` — this module's briefing scopes
#: it to `coord/decomposition_chat.py` alone, and the set is small and
#: unlikely to drift silently (a drift only ever costs one extra spurious
#: DISCUSS round, never a false FILE).
_SEEDED_ROOT_FILES = frozenset({"README.md", "CLAUDE.md"})
_SEEDED_ROOT_DIRS = frozenset({".github", ".githooks"})
_SEEDED_GITHUB_WORKFLOW_FILES = frozenset({"ci.yml"})
_SEEDED_GITHOOKS_FILES = frozenset(
    {"_lib.sh", "post-checkout", "post-commit", "post-merge"}
)


def _dir_entries(repo: str, path: str, branch: str) -> tuple[list[str], list[str]]:
    """``(files, dirs)`` directly under *path* on *branch* — ``([], [])``
    when *path* doesn't exist there at all (e.g. a repo that never got
    `.githooks/` seeded) rather than raising, mirroring `github_ops.
    repo_file_exists`'s own not-found handling. Any failure that isn't a
    clean 404 propagates, same reasoning: a caller here must not read
    "couldn't check" as "empty directory".
    """
    from coord import github_ops  # noqa: PLC0415

    try:
        files = github_ops.list_repo_dir(repo, path, branch)
        dirs = github_ops.list_repo_subdirs(repo, path, branch)
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "not found" in msg or "404" in msg:
            return [], []
        raise
    return files, dirs


def _repo_has_only_seeded_files(repo: str, branch: str) -> bool:
    """True when every tracked file on *branch* of *repo* is one that
    `coord repo create` itself seeds (#2864 bug 2) — walks the small, fixed
    set of directories seeding can ever touch (root, `.github/`,
    `.github/workflows/`, `.githooks/`); any file or directory outside that
    set is real product history.
    """
    files, dirs = _dir_entries(repo, "", branch)
    if not set(files) <= _SEEDED_ROOT_FILES:
        return False
    if not set(dirs) <= _SEEDED_ROOT_DIRS:
        return False

    if ".github" in dirs:
        gh_files, gh_dirs = _dir_entries(repo, ".github", branch)
        if gh_files or set(gh_dirs) - {"workflows"}:
            return False
        if "workflows" in gh_dirs:
            wf_files, wf_dirs = _dir_entries(repo, ".github/workflows", branch)
            if not set(wf_files) <= _SEEDED_GITHUB_WORKFLOW_FILES or wf_dirs:
                return False

    if ".githooks" in dirs:
        hook_files, hook_dirs = _dir_entries(repo, ".githooks", branch)
        if not set(hook_files) <= _SEEDED_GITHOOKS_FILES or hook_dirs:
            return False

    return True


def _repo_is_greenfield(cfg: "Config", repo_name: str) -> bool:
    """Mechanical "nothing to decompose against yet" signal for *repo_name*
    (#2750's second mode-selection trigger): no commits on its default
    branch, or every tracked file there is one `coord repo create` itself
    seeds (:func:`_repo_has_only_seeded_files`).

    #2864: used to be "no `CLAUDE.md` there", which `coord repo create`
    (#2747) broke — it seeds `CLAUDE.md` as part of a brand-new repo's
    first commit, so a repo created through the intake lane's own genesis
    command could never be detected as greenfield by the intake lane's own
    mode selector.

    Fails safe toward ``True`` (i.e. toward MODE: DISCUSS) on an unmapped
    repo or any lookup failure — a false positive here costs one extra
    discuss round; a false negative means filing straight through against a
    repo with no history and no rules to decompose against, which is
    exactly the failure #2750 exists to prevent.
    """
    from coord import github_ops  # noqa: PLC0415

    repo_cfg = cfg.repo(repo_name)
    if repo_cfg is None:
        return True
    branch = repo_cfg.default_branch or "main"
    # get_branch_sha is itself fail-safe (returns None on any lookup
    # failure, transient or not) — that None is indistinguishable here from
    # "genuinely no commits yet", which is the conservative reading anyway.
    sha = github_ops.get_branch_sha(repo_cfg.github, branch)
    if sha is None:
        return True
    try:
        return _repo_has_only_seeded_files(repo_cfg.github, branch)
    except RuntimeError:
        return True


def select_discuss_mode(
    cfg: "Config",
    submission: dict[str, Any],
    *,
    discuss_override: bool | None = None,
) -> tuple[bool, str]:
    """Pick MODE: DISCUSS (ask/propose/decompose loop) vs MODE: FILE
    (decompose straight through, #2533's original single posture) for
    *submission* — #2750's "Mode selection" section.

    *discuss_override* is ``--discuss``/``--no-discuss`` from the CLI: when
    not ``None`` it wins outright over the mechanical triggers below. The
    two triggers are deliberately mechanical, no judgment call:

    * `done_definition` / `audience` missing, blank, or the portal's own
      "not captured at first contact" sentinel;
    * any mapped repo with no commits on its default branch, or whose
      tracked files are only what `coord repo create` itself seeds
      (:func:`_repo_is_greenfield`).

    Returns ``(discuss, reason)`` — *reason* is always non-empty and is
    meant to be the first thing the operator reads (#2750: "a session that
    silently chose to file is the failure being fixed").
    """
    if discuss_override is not None:
        return (
            discuss_override,
            "--discuss forced it on" if discuss_override else "--no-discuss forced it off",
        )

    reasons: list[str] = []
    if _field_missing(submission.get("done_definition")):
        reasons.append("done_definition is missing/blank/not captured")
    if _field_missing(submission.get("audience")):
        reasons.append("audience is missing/blank/not captured")

    repos: list[str] = submission.get("repos") or []
    greenfield = [r for r in repos if _repo_is_greenfield(cfg, r)]
    if greenfield:
        reasons.append(
            f"mapped repo(s) {', '.join(greenfield)} have no commits or only "
            "coord repo create's seed files — nothing to decompose against yet"
        )

    if reasons:
        return True, "under-specified/greenfield: " + "; ".join(reasons)
    return (
        False,
        "done_definition and audience are captured and every mapped repo "
        "has history to decompose against",
    )


def fetch_running_context(submission_id: str) -> dict[str, Any]:
    """*submission_id*'s running-context ledger payload (#2749's four-layer
    store), routed through the daemon when this machine is a thin client —
    the same #2751 exception `coord portal ledger` already gets, so a
    briefing built on ANY machine sees the exact same context a daemon-host
    invocation would (#2750's own "Done when": a different session, on a
    different machine, briefed with everything so far).

    The daemon GET itself is :func:`coord.client.fetch_portal_ledger` —
    shared with `coord portal ledger`'s own remote read (#2750 fix round:
    the two used to carry independent near-verbatim copies of the same
    GET/params/header/wire-shape logic; factored into `coord.client`'s
    `fetch_*` family, which both callers already reach into for other
    daemon calls, so the two can't drift on the wire shape again).
    """
    from coord import board_service  # noqa: PLC0415

    svc = board_service.resolve()
    if svc is not None:
        from coord.client import fetch_portal_ledger  # noqa: PLC0415

        return fetch_portal_ledger(svc, submission_id)
    from coord import portal_store  # noqa: PLC0415

    return portal_store.render_ledger_payload(submission_id)


def _render_answer_line(a: dict[str, Any]) -> str:
    """One rendered answer line — mirrors :func:`coord.commands.portal.
    _render_answer_line` exactly (kept as a separate copy since the two
    modules render different surrounding structure — a plain-text agent
    briefing here, ``coord portal ledger``'s CLI output there).

    #2986: a relayed (out-of-band) answer must never read as something the
    client typed themselves — a session briefed from this text has no other
    way to tell the difference, so the RELAYED tag, its source, and when it
    was recorded are load-bearing here, not cosmetic. ``.get`` throughout
    because a thin client's daemon may predate #2986 and never sets either
    key."""
    if not a.get("relayed"):
        return f"A: {a.get('text', '')}  (by {a.get('actor') or 'customer'})"
    recorded_at = a.get("recorded_at")
    when = (
        datetime.datetime.fromtimestamp(recorded_at, tz=datetime.timezone.utc)
        .strftime("%Y-%m-%d %H:%M UTC")
        if recorded_at
        else "unknown date"
    )
    source = a.get("source") or "unknown"
    return (
        f"A [RELAYED via {source}, {when}, by {a.get('actor') or 'operator'}]: "
        f"{a.get('text', '')}"
    )


def render_running_context_section(payload: dict[str, Any]) -> str:
    """Render *payload* (:func:`fetch_running_context`'s shape) as the
    briefing's RUNNING CONTEXT section — every question asked and its
    answer (if any), every decision on record (current + archived, archived
    ones carrying why), and the current narrative. This is what lets a
    fresh iteration pick up exactly where the last one left off with no
    memory of the prior session (#2750's "the loop").

    Since #2867 it also renders the ledger's operator-note layer — what a
    human relayed out of band ("I spoke to her; it's just the two of them")
    — attributed as operator-supplied so a session can tell it from
    something the client wrote on the portal itself.
    """
    lines: list[str] = ["RUNNING CONTEXT (from the portal ledger):", "", "Q&A so far:"]
    qa = payload.get("qa") or []
    unpaired = payload.get("unpaired_answers") or []
    if not qa and not unpaired:
        lines.append("  (none yet)")
    for entry in qa:
        rev = entry.get("question_revision")
        lines.append(f"  - Q[{rev if rev is not None else '?'}] {entry.get('question', '')}")
        answers = entry.get("answers") or []
        if answers:
            for a in answers:
                lines.append(f"      {_render_answer_line(a)}")
        else:
            lines.append("      (unanswered — needs-input)")
    for a in unpaired:
        tag = " RELAYED" if a.get("relayed") else ""
        lines.append(
            f"  - A{tag} (unpaired, question_revision={a.get('question_revision')}): "
            f"{a.get('text', '')}  (by {a.get('actor') or 'customer'})"
        )

    # #2867: verbatim and attributed, so a session on a different machine
    # with no shared transcript still sees what the operator was told out of
    # band. Placed ahead of decisions because it is INPUT to them.
    notes = payload.get("operator_notes") or []
    if notes:
        lines.append("")
        lines.append(
            "Operator-supplied background (relayed by a human, NOT written by "
            "the client on the portal — treat as fact, do not re-ask it):"
        )
        for n in notes:
            lines.append(
                f"  - [{n.get('seq')}] {n.get('text')}  "
                f"(by {n.get('actor') or 'operator'})"
            )

    lines.append("")
    lines.append("Current decisions (proposed/confirmed — treat as live guidance):")
    current = payload.get("decisions") or []
    if not current:
        lines.append("  (none yet)")
    for d in current:
        who = f"  (by {d.get('actor')})" if d.get("actor") else ""
        lines.append(f"  - [{d.get('seq')}] {d.get('text')}  [{d.get('state')}]{who}")

    lines.append("")
    lines.append(
        "Archived decisions (superseded/rejected — do NOT re-propose without "
        "new information):"
    )
    archived = payload.get("archived_decisions") or []
    if not archived:
        lines.append("  (none)")
    for d in archived:
        if d.get("state") == "rejected":
            lines.append(f"  - [{d.get('seq')}] {d.get('text')}  REJECTED: {d.get('reason')}")
        else:
            lines.append(
                f"  - [{d.get('seq')}] {d.get('text')}  superseded by "
                f"#{d.get('superseded_by_seq')}"
            )

    narrative = (payload.get("narrative") or "").strip()
    if narrative:
        lines += ["", "Narrative:", narrative]

    return "\n".join(lines)


def pick_decomposition_chat_machine(cfg: "Config", repos: list[str]) -> "Machine | None":
    """Pick a machine that can work on EVERY repo in *repos*.

    Contract §4c: "the picked machine must list **all** of the submission's
    mapped repos ... not just one." Returns the first unpaused machine
    satisfying `m.can_work_on(r)` for every `r` in *repos*. `None` when
    *repos* is empty (nothing to route) or no single machine covers them
    all — callers must treat `None` as a hard refusal, never fall back to a
    partial match.
    """
    from coord.machine_pause import paused_set

    if not repos:
        return None
    paused = paused_set(cfg.machines)
    for m in cfg.machines:
        if m.name in paused:
            continue
        if all(m.can_work_on(r) for r in repos):
            return m
    return None


# ── #2997: HOUSE STACK — the fleet's existing stack, not just this
# submission's mapped repo(s). See the module briefing (SUB-1EA1D3, the
# grocery-list submission) for why this section exists: a MODE: DISCUSS
# iteration proposed Vite+React+Supabase for a greenfield repo without ever
# weighing Cloudflare — the stack every other repo in this org already runs
# and pays for — because nothing in the briefing carried it. This section is
# CONTEXT, not a mandate (the design sketch's own framing): a session may
# still propose something else, but the system prompt (coord/agent.py) is
# what requires it to then record the house alternative as a
# considered-and-rejected decision rather than staying silent about it.

#: Root-level marker file -> the stack signal its mere presence implies.
#: Deliberately mechanical and small, same posture as `_SEEDED_ROOT_FILES`
#: above: cheap to check, cheap to extend, wrong at worst by omission (a
#: repo using something unlisted here just contributes nothing) never by a
#: false positive.
_ROOT_STACK_MARKERS: dict[str, str] = {
    "wrangler.toml": "Cloudflare Workers/Pages (wrangler.toml)",
    "Cargo.toml": "Rust (Cargo.toml)",
    "package.json": "Node/TypeScript (package.json)",
    "pyproject.toml": "Python (pyproject.toml)",
}

#: Same idea, scoped to `.github/workflows/` — a deploy LANE is a workflow
#: file, not a root marker.
_WORKFLOW_STACK_MARKERS: dict[str, str] = {
    "deploy-cloudflare.yml": "Cloudflare Pages deploy (.github/workflows/deploy-cloudflare.yml)",
}

#: `wrangler.toml` binding keys -> the managed Cloudflare service they name
#: (Cloudflare's own `wrangler.toml` schema) — read only when the file is
#: actually present, so this never guesses at a service that isn't wired up.
_WRANGLER_BINDING_MARKERS: dict[str, str] = {
    "d1_databases": "Cloudflare D1 (bound in wrangler.toml)",
    "r2_buckets": "Cloudflare R2 (bound in wrangler.toml)",
    "kv_namespaces": "Cloudflare KV (bound in wrangler.toml)",
}

#: Keywords worth a mention when they show up in a repo's own `CLAUDE.md` —
#: the design sketch's "cheapest read from each repo's own CLAUDE.md" half,
#: for a lane that leaves no marker file at all (e.g. Cloudflare Access,
#: which is edge config, never a repo artifact — coord-portal's own
#: `docs/CUSTOMER_PORTAL.md` names it in prose, not in a file this module
#: could otherwise detect). Casefolded substring match: a false positive
#: here only adds one extra weighed line, never a wrong guess about what
#: exists, since the word is genuinely present in the repo's own docs.
_CLAUDE_MD_KEYWORD_MARKERS: dict[str, str] = {
    "cloudflare access": "Cloudflare Access (mentioned in CLAUDE.md)",
    "cloudflare pages": "Cloudflare Pages (mentioned in CLAUDE.md)",
    "cloudflare d1": "Cloudflare D1 (mentioned in CLAUDE.md)",
    "cloudflare r2": "Cloudflare R2 (mentioned in CLAUDE.md)",
}


def _repo_stack_signals(repo_github: str, branch: str) -> list[str]:
    """Mechanical, best-effort stack signals for *repo_github* on *branch* —
    root-level marker files, known deploy-workflow files under
    `.github/workflows/`, and (when `wrangler.toml` is present) the managed
    Cloudflare services it binds.

    **Degrades gracefully** (#2997 acceptance criterion): any lookup
    failure, or a repo with nothing recognisable, returns `[]` rather than a
    guess — this feeds an informational briefing section, not a gate, so
    silence is always the safe failure mode.

    "Any lookup failure" is meant literally, hence the deliberately broad
    ``except Exception`` guards below rather than the narrow
    ``RuntimeError``/``ValueError`` pair an earlier revision used. The
    Contents-API seam this walks is not exception-typed end to end:
    ``github_ops.list_repo_dir`` indexes ``entry["name"]`` on whatever JSON
    came back (``KeyError``/``TypeError`` on a malformed or
    unexpectedly-shaped payload), and ``_gh`` itself is a subprocess
    boundary that a caller lower in the stack can surface as ``OSError``.
    None of those are worth turning an *informational* paragraph into a
    hard failure of ``coord portal decompose-chat`` for — a crash here
    costs the operator the whole intake session, while a swallowed lookup
    costs one unweighed line.
    """
    from coord import github_ops  # noqa: PLC0415

    try:
        root_files, root_dirs = _dir_entries(repo_github, "", branch)
    except Exception:  # noqa: BLE001 - informational section, never a gate
        return []

    signals = [label for marker, label in _ROOT_STACK_MARKERS.items() if marker in root_files]

    def _file_text(path: str) -> str:
        """*path*'s contents on *branch*, or ``""`` on any lookup failure."""
        try:
            text = github_ops.get_repo_file(repo_github, path, branch)
            # `isinstance` rather than a bare return: a Contents-API payload
            # that decodes to something other than text must not turn a
            # substring probe below into a `TypeError`.
            return text if isinstance(text, str) else ""
        except Exception:  # noqa: BLE001 - see the docstring
            # Covers `binascii.Error` (a ValueError subclass) from
            # `get_repo_file_with_sha`'s `base64.b64decode` on a malformed
            # Contents-API response, `GhError` from the subprocess boundary,
            # and anything else the seam can surface: this feeds an
            # informational section, not a gate, so a failed read degrades
            # to "no signal" rather than blowing up the briefing build.
            return ""

    def _entries(path: str) -> tuple[list[str], list[str]]:
        """``(files, dirs)`` under *path*, or ``([], [])`` on any failure."""
        try:
            return _dir_entries(repo_github, path, branch)
        except Exception:  # noqa: BLE001 - see the docstring
            return [], []

    if "wrangler.toml" in root_files:
        wrangler_text = _file_text("wrangler.toml")
        signals += [
            label for key, label in _WRANGLER_BINDING_MARKERS.items() if key in wrangler_text
        ]

    if "CLAUDE.md" in root_files:
        claude_md_text = _file_text("CLAUDE.md").casefold()
        signals += [
            label for key, label in _CLAUDE_MD_KEYWORD_MARKERS.items() if key in claude_md_text
        ]

    if ".github" in root_dirs:
        _, gh_dirs = _entries(".github")
        if "workflows" in gh_dirs:
            wf_files, _ = _entries(".github/workflows")
            signals += [
                label for marker, label in _WORKFLOW_STACK_MARKERS.items() if marker in wf_files
            ]

    return signals


def house_stack_context(cfg: "Config", exclude_repos: list[str] | None = None) -> str:
    """Render the HOUSE STACK briefing section: what the *rest* of the
    fleet's repos already run and deploy on, derived mechanically from each
    registered repo's tracked files rather than hand-maintained (the design
    sketch's own preference — a hand-maintained approved-stack list rots and
    suppresses the reasoning the decision archive exists to capture).

    *exclude_repos* is normally the submission's own mapped repo(s) — the
    one(s) actually being decomposed, which say nothing about "the REST of
    the fleet" even when they aren't greenfield.

    A repo that contributes no recognisable signal (no CLAUDE.md, no known
    marker file, no known workflow file) is omitted from the per-repo list
    entirely — #2997's "degrades gracefully" criterion: nothing beats a
    wrong guess. When *no* repo in the fleet contributes anything, the whole
    section reads as empty rather than asserting a managed-services list or
    a host-coupled gate that nothing here actually evidences.

    One sick repo never costs the operator the whole intake session: each
    repo's probe is isolated, so a lookup that blows up for `acme/api`
    still leaves `acme/coord-portal`'s Cloudflare signal in the rendered
    section. This section is built on the critical path of *every*
    `coord portal decompose-chat` (headless and `--interactive` alike) —
    an informational paragraph must never be able to abort a dispatch.
    """
    exclude = set(exclude_repos or [])
    per_repo: list[str] = []
    saw_cloudflare = False
    for repo_cfg in cfg.repos:
        if repo_cfg.name in exclude:
            continue
        branch = repo_cfg.default_branch or "main"
        try:
            signals = _repo_stack_signals(repo_cfg.github, branch)
        except Exception:  # noqa: BLE001 - one repo must not sink the section
            continue
        if not signals:
            continue
        per_repo.append(f"- {repo_cfg.name} ({repo_cfg.github}): {'; '.join(signals)}")
        if any("Cloudflare" in s for s in signals):
            saw_cloudflare = True

    if not per_repo:
        return (
            "HOUSE STACK (fleet-wide, #2997): no recognisable stack/deploy signal on any "
            "other registered repo — nothing to weigh here."
        )

    lines = [
        "HOUSE STACK (fleet-wide, not just this submission's mapped repo(s) — #2997):",
        *per_repo,
        "",
        "This is CONTEXT, not a mandate: propose something else if it genuinely fits "
        "better, but if you do, record the house-stack alternative as a "
        "considered-and-rejected decision with a reason (`coord portal decision propose` "
        "then `coord portal decision reject ... \"<why the house stack loses>\"`) instead "
        "of leaving it unweighed.",
    ]
    if saw_cloudflare:
        lines.append("")
        lines.append(
            "Gate that assumes a host: `coord portal enqueue-preview` reads a Cloudflare "
            "Pages PREVIEW deployment URL created per-PR by `cloudflare/pages-action` "
            "(docs/CUSTOMER_PORTAL.md) — choosing a different host means the #2359 "
            "customer preview-approval gate does not apply without new coord work."
        )
    return "\n".join(lines)


def repo_topology_context(cfg: "Config", repos: list[str]) -> str:
    """One paragraph of `coordinator.yml` topology per mapped repo — the
    "coordinator.yml topology context ... the same way docs/CUSTOMER_PORTAL.md's
    design-round step already uses it" #2533's own body asks for.

    No design-round dispatcher exists yet to copy a wire shape from (flagged
    in ms-67 contract.md §5's own notes as a proposal, not a read-off-the-
    schema fact) — this is this module's own reasonable rendering: the
    repo's GitHub slug, its `depends_on`, and which configured machines
    claim it.
    """
    lines: list[str] = []
    for repo_name in repos:
        repo_cfg = cfg.repo(repo_name)
        if repo_cfg is None:
            lines.append(f"- {repo_name}: (not found in coordinator.yml — check the mapping)")
            continue
        machines = [m.name for m in cfg.machines if m.can_work_on(repo_name)]
        depends = ", ".join(repo_cfg.depends_on) if repo_cfg.depends_on else "(none)"
        lines.append(
            f"- {repo_cfg.name} ({repo_cfg.github}): depends_on={depends}; "
            f"machines={', '.join(machines) if machines else '(none configured)'}"
        )
    return "\n".join(lines) if lines else "(no mapped repos)"


def build_decomposition_chat_briefing(
    *,
    submission: dict[str, Any],
    topology_context: str,
    discuss: bool,
    discuss_reason: str,
    running_context_section: str = "",
    house_stack_context_section: str = "",
) -> str:
    """Compose the seed briefing the worker sees as its first user message.

    Carries a MODE line (#2750, IL-4 — "say which mode was picked and why,
    in the first thing the operator sees") ahead of everything else, then
    exactly the four submission fields #2533's own body names (outcome /
    audience / done-definition / constraints) plus the mapped repo(s),
    `coordinator.yml` topology context, and the running-context ledger
    section — identical substance to what the Approved-work-items detail
    pane already shows the operator (ms-67 contract §4b: "nothing hidden
    between 'looks right in the panel' and 'is what the session got'"),
    plus everything #2749's ledger has accumulated across prior iterations.

    **#2997:** also carries a HOUSE STACK section (*house_stack_context_section*,
    normally :func:`house_stack_context`'s output) — the fleet's existing
    stack and infrastructure conventions, which used to be entirely absent
    from this briefing. That gap is what let a MODE: DISCUSS iteration on a
    greenfield repo propose a brand-new vendor (Supabase) without ever
    weighing the Cloudflare stack the rest of this org already runs and
    pays for (SUB-1EA1D3, this issue's own measured regression case). Empty
    by default so every existing caller/test keeps working unchanged.
    """
    submission_id = submission.get("submission_id", "")
    repos = submission.get("repos") or []
    mode_word = "DISCUSS" if discuss else "FILE"
    parts: list[str] = []
    parts.append(f"MODE: {mode_word} — {discuss_reason}")
    parts.append("")
    parts.append(f"=== Decomposition chat context for submission {submission_id} ===\n")
    parts.append(f"Client: {submission.get('client', '')}")
    parts.append(
        f"Project: {submission.get('project_id', '')} ({submission.get('project_label', '')})"
    )
    parts.append("")
    parts.append("OUTCOME:")
    parts.append(submission.get("outcome", "") or "(none provided)")
    parts.append("")
    parts.append("AUDIENCE:")
    parts.append(submission.get("audience", "") or "(none provided)")
    parts.append("")
    parts.append("DONE DEFINITION:")
    parts.append(submission.get("done_definition", "") or "(none provided)")
    parts.append("")
    parts.append("CONSTRAINTS:")
    parts.append(submission.get("constraints", "") or "(none provided)")
    parts.append("")
    parts.append(f"MAPPED REPO(S): {', '.join(repos) if repos else '(none)'}")
    parts.append("")
    parts.append("COORDINATOR.YML TOPOLOGY CONTEXT:")
    parts.append(topology_context)
    parts.append("")
    parts.append(
        house_stack_context_section.strip()
        or "HOUSE STACK (fleet-wide, #2997): (not computed for this briefing)"
    )
    parts.append("")
    parts.append(
        running_context_section.strip()
        or "RUNNING CONTEXT (from the portal ledger): (none yet — first iteration)"
    )
    parts.append("")
    parts.append("---")
    if discuss:
        parts.append(
            "This is a MODE: DISCUSS iteration: end in exactly one of Ask / "
            "Propose / Decompose — see your system prompt for the exact "
            "commands and rules for each. Open your final response by "
            "restating the MODE line above and which of the three you chose."
        )
    else:
        parts.append(
            "Decide whether this is oracle-loop-shaped work (docs/ORACLE_LOOP.md) "
            "or small enough to skip straight to normal dispatch, then produce one "
            "or more GitHub issues via `coord issue create` and queue them via "
            "`coord drive-queue add`. Once queued, record the portal link via "
            "`coord portal link` — see your system prompt for the exact command "
            "and the one-off-issue caveat."
        )
    return "\n".join(parts)


def resolve_approved_submission(config: "Config", submission_id: str) -> dict[str, Any] | None:
    """*submission_id*'s row from :func:`coord.approved_work.
    approved_submissions`, or ``None`` if it isn't currently ``"approved"``.

    Routed through the daemon's ``GET /board`` (``approved_submissions`` is a
    sibling projection key computed server-side, #2532) when this machine is
    a thin client (#2751-style exception, needed for #2750's ``--interactive``
    flavour, which — unlike the headless CLI dispatch path — is allowed to
    run on any machine that claims the submission's repo(s), not just the
    daemon host). :func:`coord.approved_work.approved_submissions` itself
    reads local SQLite directly with no daemon-awareness of its own, so a
    thin-client caller that invoked it unguarded would silently read that
    machine's own empty ``~/.coord/coord.db`` — exactly the #2336 failure
    mode every other portal command in :mod:`coord.commands.portal` guards
    against with ``_refuse_if_thin_client``. This path refuses to be wrong
    instead: it fetches the real answer from the daemon.
    """
    from coord import board_service  # noqa: PLC0415

    svc = board_service.resolve()
    if svc is not None:
        from coord.client import fetch_board_payload  # noqa: PLC0415

        rows = fetch_board_payload(svc).get("approved_submissions") or []
    else:
        from coord.approved_work import approved_submissions  # noqa: PLC0415

        rows = approved_submissions(config)

    return next(
        (
            r
            for r in rows
            if r.get("submission_id") == submission_id
            and r.get("signoff_status") == "approved"
        ),
        None,
    )


def describe_unapproved_submission(config: "Config", submission_id: str) -> str:
    """Human-readable reason :func:`resolve_approved_submission` returned
    ``None`` for *submission_id* (#2996).

    Names the disqualifying ``last_status`` when that is actually why — most
    often an operator's own ``coord portal enqueue-status`` push to a
    :data:`coord.approved_work._PULLED_STATUSES` value on a submission that
    had not, in fact, been decomposed yet — instead of the generic "is not a
    currently-approved portal submission", which names neither the cause nor
    the status that caused it (the whole complaint in #2996's issue body).

    Best-effort: the disqualifying-status lookup
    (:func:`coord.approved_work.disqualifying_status`) needs to read the
    daemon's own local :mod:`coord.portal_store` directly, so it is skipped
    (falling back to the plain generic message) when this machine is a thin
    client — the same constraint :func:`resolve_approved_submission` itself
    already works around by routing through the daemon's ``/board`` instead
    of reading the wrong box's empty tables.

    **This function must never raise.** It exists only to phrase a failure
    its callers have already decided on — ``dispatch_decomposition_chat``
    raises ``RuntimeError(describe_unapproved_submission(...))`` and
    ``_run_decompose_chat_interactive`` prints it — so an exception escaping
    the *enrichment* lookup would replace a clear, actionable error with a
    traceback about a completely different subsystem. The store read is
    therefore best-effort: any failure (an unreadable/locked portal store, a
    schema older than :func:`coord.approved_work.disqualifying_status`
    expects, a thin client that slipped past the ``board_service`` check)
    degrades to the plain generic message, which is exactly the pre-#2996
    behaviour and still correct — just less specific.
    """
    base = f"submission {submission_id!r} is not a currently-approved portal submission"

    reason: str | None = None
    try:
        from coord import board_service  # noqa: PLC0415

        if board_service.resolve() is None:
            from coord.approved_work import disqualifying_status  # noqa: PLC0415

            reason = disqualifying_status(submission_id)
    except Exception:  # noqa: BLE001 — best-effort enrichment, never break the message
        _log.debug(
            "describe_unapproved_submission: disqualifying-status lookup failed "
            "for %s; falling back to the generic message",
            submission_id,
            exc_info=True,
        )
        reason = None

    if reason:
        return (
            f"{base} — its last_status is {reason!r}, which coord already treats "
            "as pulled into decomposition/delivery (coord.approved_work."
            "_PULLED_STATUSES), so it no longer shows up in the TUI's Approved "
            "work items panel and this command refuses it. If it was pushed to "
            f"that status before decomposition actually happened, `coord portal "
            f"enqueue-status {submission_id} in-design` puts it back on the "
            "queue without re-mailing the customer. Nothing to decompose."
        )
    return (
        f"{base} (coord.approved_work.approved_submissions) — nothing to decompose"
    )


def dispatch_decomposition_chat(
    submission_id: str,
    config: "Config",
    *,
    machine_override: str | None = None,
    discuss: bool | None = None,
) -> tuple[str, str]:
    """End-to-end: look up *submission_id*, pick a machine, seed the
    briefing, dispatch a ``type="decomposition-chat"`` assignment. Returns
    ``(assignment_id, machine_name)``.

    *discuss* is ``--discuss``/``--no-discuss``/unset from the CLI — see
    :func:`select_discuss_mode` for how it combines with the mechanical
    under-specified/greenfield triggers to pick MODE: DISCUSS vs MODE: FILE.

    Raises ``RuntimeError`` when the submission isn't a currently-approved
    one, has no mapped repo, no machine claims every mapped repo (or the
    forced ``machine_override`` doesn't), or the agent rejects the dispatch.

    **#2661 note:** :func:`coord.approved_work.approved_submissions` now also
    returns never-signed-off ``signoff_status == "new"`` rows — that widening
    is correct for the TUI panel (a FIFO backlog of "not started yet" should
    show requests nobody has touched), but it is wrong for *this* function.
    Filing real GitHub issues and queuing real dispatch work is exactly the
    "customer signed off" gate this module exists to enforce, so only
    ``signoff_status == "approved"`` rows are eligible here — a ``"new"`` row
    is treated identically to a submission this function has never heard of.
    """
    submission = resolve_approved_submission(config, submission_id)
    if submission is None:
        raise RuntimeError(describe_unapproved_submission(config, submission_id))

    repos: list[str] = submission.get("repos") or []
    if not repos:
        raise RuntimeError(
            f"submission {submission_id!r} has no mapped repo (portal.project_repos "
            "in coordinator.yml) — map its project before pulling it into a "
            "decomposition session"
        )

    if machine_override:
        machine = next((m for m in config.machines if m.name == machine_override), None)
        if machine is None:
            raise RuntimeError(f"machine {machine_override!r} not in coordinator.yml")
        missing = [r for r in repos if not machine.can_work_on(r)]
        if missing:
            raise RuntimeError(
                f"machine {machine_override!r} does not list repo(s) "
                f"{', '.join(missing)} — submission {submission_id!r} maps to "
                f"{', '.join(repos)}, all of which the target machine must claim"
            )
    else:
        picked = pick_decomposition_chat_machine(config, repos)
        if picked is None:
            raise RuntimeError(
                f"no single machine claims every repo submission {submission_id!r} "
                f"maps to ({', '.join(repos)}) — decomposition-chat refuses rather "
                "than dispatching a session that can't reach all of them "
                "(ms-67 contract §4c/§6.7)"
            )
        machine = picked

    topology_context = repo_topology_context(config, repos)
    house_stack = house_stack_context(config, exclude_repos=repos)
    discuss_mode, discuss_reason = select_discuss_mode(
        config, submission, discuss_override=discuss
    )
    running_context = render_running_context_section(fetch_running_context(submission_id))
    briefing = build_decomposition_chat_briefing(
        submission=submission,
        topology_context=topology_context,
        discuss=discuss_mode,
        discuss_reason=discuss_reason,
        running_context_section=running_context,
        house_stack_context_section=house_stack,
    )

    resolved_model = config.models.default
    from coord.models import Assignment, Proposal

    proposal = Proposal(
        id=0,
        machine_name=machine.name,
        repo_name=repos[0],
        # No existing issue yet — same 0 sentinel `new-issue-chat` uses.
        issue_number=0,
        issue_title=_issue_title(submission_id),
        rationale="decomposition-chat",
        briefing=briefing,
        model=resolved_model,
        type="decomposition-chat",
        required_gates=[],
    )

    from coord.dispatch import dispatch_with_retry
    from coord.network import claude_credential_reachable  # noqa: PLC0415
    from coord.state import record_dispatched_assignment

    # #3371: a dead claude credential on the target host is not a
    # transient failure backoff can fix — refuse before POSTing an
    # assignment that would fail at turn 1 for $0 (dispatch()'s
    # STRUCTURAL CREDENTIAL-HEALTH GATE raises ValueError).
    # #3376 review round 1: NOT wiring `issue_liveness_fetcher` here on
    # purpose — this proposal carries the "No existing issue yet" 0
    # sentinel (see above), so there is no real issue/branch to check
    # liveness of. See `coord.new_issue_chat`'s identical dispatch site for
    # the full rationale; every dispatcher in this family that carries a
    # REAL issue number (milestone-chat, refine-chat, mock-author) wires
    # it.
    response = dispatch_with_retry(
        proposal,
        config,
        max_retries=config.concurrency.max_retries,
        backoff_base=config.concurrency.backoff_base,
        credential_fetcher=claude_credential_reachable,
    )

    assignment_id = response.get("id") or uuid.uuid4().hex[:12]

    repo_cfg = config.repo(repos[0])
    asg = Assignment(
        machine_name=machine.name,
        repo_name=repos[0],
        issue_number=0,
        issue_title=_issue_title(submission_id),
        files_allowed=[],
        files_forbidden=[],
        briefing=briefing,
        assignment_id=assignment_id,
        status="running",
        dispatched_at=time.time(),
        type="decomposition-chat",
        model=resolved_model,
    )
    record_dispatched_assignment(
        assignment=asg,
        repo_github=repo_cfg.github if repo_cfg is not None else repos[0],
    )

    return assignment_id, machine.name


# ── Size-triage work-dispatch entry ──
#
# `coord/preflight_size.py`'s heuristic scorer flags already-filed issues
# that look oversized for one worker, but it has no agent in the loop. This
# entry dispatches a **read-only** `claude -p` session — pinned to sonnet,
# never write-capable — that reads the issue body plus whatever graphify
# graph context the caller supplies and returns either a SPLIT proposal
# (candidate children, each with its own `## Files` scope) or a PROCEED
# verdict. It never files an issue or queues anything itself: filing and
# queuing a proposal is a separate, later, gated step — this module only
# produces the proposal.
#
# Read-only enforcement is borrowed from `coord/gate_b.py`'s own reuse of
# `type="review"`: `coord/agent.py`'s `default_worker_command()` applies
# `REVIEW_DENY_COMMANDS` and `allowed_tools="Read,Bash"` unconditionally for
# that type, regardless of which `system_prompt` is supplied — so a
# task-specific system prompt (`SIZE_TRIAGE_SYSTEM_PROMPT`, not the generic
# `REVIEWER_SYSTEM_PROMPT`, which is tied to code-review verdicts) still gets
# the same no-edit/no-git-write guarantee for free. That CLI-enforced deny
# list does *not* cover `coord issue create` or `coord drive-queue add` —
# Bash stays allowed, and neither command is in `REVIEW_DENY_COMMANDS` — so
# "never files or queues" for those two specifically rests on
# `SIZE_TRIAGE_SYSTEM_PROMPT` telling the agent not to — a prompt-only rule
# that `coord/agent.py`'s `worker_disallowed_tools` docstring (#3663) notes
# was proven insufficient on its own elsewhere (a worker ran a forbidden
# command ~40 times with that exact instruction already in its prompt).
# Dispatch goes straight to the agent's `/assign` HTTP endpoint with a raw
# dict payload (mirroring `dispatch_gate_b_review`) rather than through
# `Proposal`/`dispatch_with_retry`, since `Proposal` has no `system_prompt`
# field to carry a custom prompt.


class SizeTriageError(Exception):
    """Raised when a size-triage dispatch cannot proceed, or when the
    agent's response cannot be parsed into a SPLIT/PROCEED verdict.

    Covers both dispatch-time failures (unreachable machine, no repo path)
    and response-parsing failures (missing verdict line, missing terminator)
    — in both cases, the caller must treat this as a failed triage, never as
    an implicit PROCEED. "A gate must be able to fail."
    """


class SplitVerificationRejected(SizeTriageError):
    """Raised by :func:`consume_split_verdict` specifically when a SPLIT
    verdict parsed cleanly but :func:`coord.preflight_size.
    verify_split_proposal` rejected it (#4474) — the one
    :class:`SizeTriageError` shape that carries a STRUCTURED rejection
    ``reason`` (``verification.reason``, never ``None`` for this subclass)
    rather than only the free-form message string every other
    `SizeTriageError` carries. A catch-all ``except SizeTriageError`` still
    catches this unchanged (it IS one), so every existing caller keeps
    today's behaviour; a caller that needs to surface the rejection reason
    specifically — rather than treating "parsed but rejected" the same as
    "could not even parse a verdict" — catches this subclass first, the
    same specific-before-general ordering every other `except` chain in
    this module already uses.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def size_triage_review_target_for(issue_number: int) -> str:
    """Non-numeric `review_target` sentinel for a size-triage dispatch.

    Mirrors `coord.gate_b.review_target_for`: keeping it non-int-parseable
    means `coord.notify._try_parse_and_post_review`'s `int(review_target)`
    sniff falls through rather than mistaking this for a per-issue code
    review of a real PR. It also exists so `latest`-style lookups (if one
    is ever needed) can find this assignment unambiguously among a repo's
    other `type="review"` rows, and so `coord.notify.notify`'s own
    completion handler (#3971) can recognise this ONE `type="review"`
    shape and skip review-findings extraction / the "Review assignment
    completed" comment for it — a leg this dispatch-time sentinel marks is
    a read-only size triage, never a real code review, whatever its
    board-row `type` says.
    """
    return f"size-triage-{issue_number}"


def is_size_triage_review_target(review_target: str | None) -> bool:
    """Whether *review_target* identifies a size-triage dispatch rather than
    a real code review (#3971) — the inverse of
    :func:`size_triage_review_target_for`, for a caller holding only the
    string back out of an `Assignment` row.
    """
    return bool(review_target) and str(review_target).startswith("size-triage-")


def board_doctor_decomposition_review_target_for(issue_number: int) -> str:
    """Non-numeric `review_target` sentinel for the board-doctor's #3986
    act-tier decomposition-followup leg.

    Deliberately shares :func:`size_triage_review_target_for`'s
    `"size-triage-"` PREFIX (`is_size_triage_review_target` only ever
    tests that prefix, never parses what follows it) so this leg reuses,
    for free, every piece of machinery already keyed off that one boolean
    check: `coord.notify`'s skip-the-review-comment branch,
    `coord.gates`'s `"size-triage"` row relabel, `coord.stage_projection`'s
    stage-count exclusion, and `coord.agent`'s zero-commit-branch /
    no-push handling. It is still a DISTINCT string from
    `size_triage_review_target_for(issue_number)` — never the exact same
    value — so the preflight guard's own pre-dispatch (#3818) and this
    tier's pre-dispatch (#3986) can never mistake the other's terminal
    leg for their own "has MY session already run for this issue" check;
    each only ever matches its own sentinel.
    """
    return f"size-triage-boarddoc-{issue_number}"


def collect_needs_decomposition_comments(
    repo_github: str, issue_number: int
) -> tuple[str, ...]:
    """Every `coord:event=needs_decomposition` comment body already posted
    on *issue_number* (#3931's `post_needs_decomposition`), oldest first.

    Reads straight off `github_ops.get_issue_comments` +
    `coord.comments.parse_marker` — the SAME marker grammar every other
    reader of a coordinator-authored comment already answers to (#2096) —
    rather than re-deriving a second "is this a needs-decomposition
    comment" test. Feeds the board-doctor's #3986 decomposition-followup
    leg exactly what one or more parked worker legs already proposed in
    prose, so the agent starts from their reasoning instead of from
    nothing. Returns an empty tuple (never raises) when the issue has no
    comments, no needs-decomposition comment, or the fetch itself fails —
    a best-effort enrichment, not a precondition for dispatching the leg.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.comments import parse_marker  # noqa: PLC0415

    try:
        raw_comments = github_ops.get_issue_comments(repo_github, issue_number)
    except Exception:  # noqa: BLE001 — best-effort enrichment only
        return ()

    out: list[str] = []
    for comment in raw_comments:
        body = comment.get("body") or ""
        marker = parse_marker(body)
        if marker is not None and marker.event == "needs_decomposition":
            out.append(body)
    return tuple(out)


# #3971: a TEMPORARY wait, not a permanent pre-dispatch guard refusal
# (#1844) — unlike `enforce_oracle_readiness`/`enforce_epic_dispatch_guard`'s
# refusals, `enforce_preflight_guard`'s "a size-triage review is running —
# retry once it posts its verdict" refusal clears on its own the moment that
# leg reaches a terminal status, no operator action needed. Embedded in that
# refusal's text so `coord.drive_queue._reconcile_running` can recognise it
# BEFORE the generic `exit_refused` → `blocked` branch (#1844) every other
# `DispatchRefused` falls into, and park instead — the same precedent
# `coord.gate_a.is_gate_a_refusal_reason`'s own marker set for a refusal with
# a self-clearing condition. Lives here, not in `coord.dispatch`, because
# this module already owns every other size-triage-shaped sentinel
# (`size_triage_review_target_for`, `is_size_triage_review_target`) and
# `coord.dispatch`/`coord.drive_queue` both already import from it.
SIZE_TRIAGE_PENDING_MARKER = "[size-triage-pending]"


def is_size_triage_pending_reason(text: str | None) -> bool:
    """Whether *text* is `enforce_preflight_guard`'s triage-in-flight
    refusal (#3971) — see :data:`SIZE_TRIAGE_PENDING_MARKER`."""
    return bool(text) and SIZE_TRIAGE_PENDING_MARKER in text


SIZE_TRIAGE_SYSTEM_PROMPT = """You are an independent triage agent dispatched by the coordinator to \
decide whether a single GitHub issue, already flagged by a heuristic size \
scorer as plausibly too large for one worker, should be split into smaller \
child issues before any worker touches it.

You are READ-ONLY. You may read the issue, the repository, and the \
graphify knowledge graph, but you must NOT edit any file, create any git \
branch or commit, run `gh` in any form, run `coord issue create`, or run \
`coord drive-queue add`. Proposing children is your entire job; filing and \
queuing them is a separate, later, gated step performed by a different \
agent after your proposal is reviewed. You have no memory of who filed \
this issue or why beyond what is in the briefing below — treat the issue \
body as your only source of truth about intent.

At the end of your session you must emit your verdict in the exact format \
described in the briefing below. Follow it literally."""


def build_size_triage_briefing(
    *,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    repo_github: str,
    graph_context: str | None = None,
    size_signals: list[str] | None = None,
    prior_proposals: Sequence[str] | None = None,
) -> str:
    """Pure function: assemble the size-triage briefing for issue
    `#issue_number` in `repo_github`.

    `graph_context` is an optional pre-fetched excerpt of the graphify graph
    (e.g. the module-relationship neighborhood of the files the issue's own
    `## Files` section names) — this function never fetches it itself, so it
    stays a pure string-assembly function and is trivially unit-testable.
    `size_signals` is `coord/preflight_size.py`'s own reasons for flagging
    the issue, included verbatim so the agent knows *why* it was asked to
    look. Deliberately typed as plain `list[str]` rather than importing
    `SizeScore`/`SizeSignal` directly: this function only ever renders
    already-explained reason strings into the briefing, so it stays
    decoupled from the scorer's internal dataclass shape — the caller is
    responsible for turning a `SizeScore` into the strings it passes here.

    `prior_proposals` (#3986) is the board-doctor's own trigger: the raw
    `coord:event=needs_decomposition` comment bodies one or more EARLIER
    worker legs already posted on this issue (`coord.decomposition_chat.
    collect_needs_decomposition_comments`), each one a prose-only split
    proposal the auto-split gate in #3980 could not file verbatim. Included
    in full, oldest first — this agent's job is to turn that prose into the
    machine-readable block :func:`parse_size_triage_response` can file, not
    to re-discover from scratch that a split is warranted.
    """
    from coord.preflight_size import NO_SEQUENCING_DEPENDENCY_MARKER  # noqa: PLC0415

    lines: list[str] = []
    lines.append(f"# Size triage: {repo_github}#{issue_number}")
    lines.append("")
    lines.append(f"## Issue #{issue_number}: {issue_title}")
    lines.append("")
    lines.append(issue_body.strip() if issue_body else "(issue has no body)")
    lines.append("")

    if prior_proposals:
        lines.append("## Prior needs-decomposition proposals from worker legs")
        lines.append(
            "One or more worker legs already concluded this issue needs "
            "splitting and proposed a split in prose, oldest first. Your "
            "job is to turn the best of these (or your own reading of the "
            "issue, if they disagree or are incomplete) into the "
            "machine-readable block below — not to re-decide from scratch "
            "whether a split is warranted."
        )
        lines.append("")
        for i, proposal in enumerate(prior_proposals, start=1):
            lines.append(f"### Proposal {i}")
            lines.append(proposal.strip())
            lines.append("")

    if size_signals:
        lines.append("## Why this issue was flagged for triage")
        for signal in size_signals:
            lines.append(f"- {signal}")
        lines.append("")

    if graph_context:
        lines.append("## Graphify graph context")
        lines.append(graph_context.strip())
        lines.append("")
    else:
        lines.append(
            "## Graphify graph context\n\nNo graph context was supplied for "
            "this dispatch — query the graph yourself (`graphify query "
            "\"...\"`) before deciding, if one is available in this checkout."
        )
        lines.append("")

    lines.append("## What to decide")
    lines.append(
        "Can one worker deliver this issue as a single, reviewable diff "
        "(PROCEED), or does it span unrelated files/modules badly enough "
        "that splitting it into independently-assignable children first is "
        "safer (SPLIT)? For a SPLIT, give each child a clear title, a short "
        "prose rationale/scope, and a `## Files` list of exactly the files "
        "it should touch, with no unfilled placeholder like `<new-file>` or "
        "`<name>` in it — the same declaration convention every issue in "
        "this repo already uses for its own scope. List the children in the "
        "order they should be worked, chaining later ones on earlier ones "
        "where one genuinely depends on another."
    )
    lines.append("")
    lines.append(
        "File-overlap between two children's `## Files` lists is detected "
        "and chained automatically — you do not need to declare that case. "
        "Declare an `After: Child N[, Child M...]` line (see the format "
        "below) ONLY when a child depends on another in a way file overlap "
        "can never see: it consumes a type, API, or other seam an earlier "
        "child adds, even though the two children's `## Files` are "
        "disjoint. Omit it when there is no such dependency — most splits "
        "need no `After:` line at all. If you DO state a dependency on an "
        "earlier child — in prose, e.g. \"Depends on Child 1\", \"once "
        "Child 2 merges\", \"after Child 1 lands\" — it MUST be backed by a "
        "matching `After:` line: a prose-only dependency with no `After:` "
        "line is a verification failure, and the whole split is rejected, "
        "nothing filed. If you name an earlier child for context only — "
        "e.g. \"Depends on Child 1 only for visual completeness, not for "
        f"compiling — can land independently\" — add a {NO_SEQUENCING_DEPENDENCY_MARKER!r} "
        "line (on its own line, verbatim) instead of an `After:` line: it "
        "tells the verifier there is no real sequencing edge despite the "
        "mention, so the split is accepted rather than rejected. Use one "
        "or the other, never neither, whenever a child's prose names an "
        "earlier child at all."
    )
    lines.append("")
    lines.append(
        "Optionally declare `Removes:`, `Introduces:`, and `Consumes:` "
        "lines (comma-separated symbol names — functions, types, or any "
        "other named seam) to state which symbols each child deletes, "
        "adds, or merely uses. If a LATER child's `Consumes:` names a "
        "symbol an EARLIER child's `Introduces:` named, that later child "
        "MUST also declare an `After:` edge to the earlier one — a "
        "consumed symbol with no matching `After:` line is a verification "
        "failure, the same as a prose-only dependency above. Omit all "
        "three when a child's symbol sequencing doesn't matter — most "
        "splits need none of them."
    )
    lines.append("")

    lines.append("## Required output format — HARD REQUIREMENT")
    lines.append(
        "End your session with exactly one of the two blocks below. "
        "`SIZE_TRIAGE_VERDICT:` and, for a split, the terminating "
        "`END_SIZE_TRIAGE` line are both mandatory — an otherwise-complete "
        "proposal missing `END_SIZE_TRIAGE` is discarded in its entirety, "
        "never best-guessed from a partial response."
    )
    lines.append("")
    lines.append("For a split:")
    lines.append("")
    lines.append("SIZE_TRIAGE_VERDICT: split")
    lines.append("## Child 1: <title>")
    lines.append("<one paragraph of rationale/scope>")
    lines.append("Introduces: Foo.bar")
    lines.append("")
    lines.append("## Files")
    lines.append("- path/a.py")
    lines.append("- path/b.py")
    lines.append("")
    lines.append("## Child 2: <title>")
    lines.append("<one paragraph of rationale/scope>")
    lines.append("After: Child 1")
    lines.append("Consumes: Foo.bar")
    lines.append("")
    lines.append("## Files")
    lines.append("- path/c.py")
    lines.append("")
    lines.append("## Child 3: <title>")
    lines.append(
        "<one paragraph of rationale/scope, e.g. \"Depends on Child 1 "
        "only for visual completeness, not for compiling — can land "
        "independently\">"
    )
    lines.append(NO_SEQUENCING_DEPENDENCY_MARKER)
    lines.append("")
    lines.append("## Files")
    lines.append("- path/d.py")
    lines.append("")
    lines.append("END_SIZE_TRIAGE")
    lines.append("")
    lines.append("For a single worker proceeding as-is:")
    lines.append("")
    lines.append("SIZE_TRIAGE_VERDICT: proceed")
    lines.append("END_SIZE_TRIAGE")

    return "\n".join(lines)


#  This module's own wire format (`SIZE_TRIAGE_VERDICT:` / `## Child N:` /
# `## Files` prose, parsed below) is independent of `coord.brain`'s
# `parse_split_proposals`, which parses a JSON array instead — two separate
# parsers producing the same `SplitProposal`/`SplitChunk` dataclasses from
# two different agent-response shapes. That is intentional, not drift: the
# size-triage agent is a plain-prose `claude -p` session sharing this
# module's other markdown-section conventions, while `coord.brain`'s
# planning agent already speaks JSON for its other proposal types.
_SIZE_TRIAGE_VERDICT_RE = re.compile(
    r"SIZE_TRIAGE_VERDICT:\s*(split|proceed)\b", re.IGNORECASE
)
_SIZE_TRIAGE_CHILD_HEADING_RE = re.compile(
    r"^##\s*Child\s+\d+\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE
)
_SIZE_TRIAGE_FILES_HEADING_RE = re.compile(
    r"^##\s*Files\s*$", re.IGNORECASE | re.MULTILINE
)
#: #4031: a child's declared dependency on an earlier one — see
#: `build_size_triage_briefing`'s own "when to use it" guidance (a seam a
#: child consumes that file-overlap can never see). Matched only against
#: the scope prose ahead of a child's own `## Files` heading, never across
#: the whole response — see `_split_after_declaration`.
_SIZE_TRIAGE_AFTER_RE = re.compile(r"^After:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
#: #4175: a child's declared symbol sequencing — which named symbols
#: (functions, types, APIs; free-form strings, never parsed as code) it
#: removes, introduces, or merely consumes. Matched the same way `After:`
#: is: only against the scope prose ahead of a child's own `## Files`
#: heading — see `_split_symbol_declaration`.
_SIZE_TRIAGE_REMOVES_RE = re.compile(r"^Removes:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_SIZE_TRIAGE_INTRODUCES_RE = re.compile(
    r"^Introduces:\s*(.+)$", re.IGNORECASE | re.MULTILINE
)
_SIZE_TRIAGE_CONSUMES_RE = re.compile(
    r"^Consumes:\s*(.+)$", re.IGNORECASE | re.MULTILINE
)
SIZE_TRIAGE_END_MARKER = "END_SIZE_TRIAGE"


def _split_after_declaration(scope_text: str) -> tuple[str, tuple[int, ...]]:
    """Pull an `After: Child N[, Child M...]` line (#4031) out of
    *scope_text*, returning ``(scope_without_that_line, positions)``.

    *positions* are every integer found in the line's value, in the order
    they appear, deduplicated — "Child 1, Child 2" and "1, 2" both parse
    the same way, since the agent is free to phrase it either way and only
    the numbers matter to the caller. ``()`` (and *scope_text* returned
    unchanged) when no `After:` line is present — the common case, and the
    one that keeps a response with no declared dependency behaving exactly
    as it did before this line existed.

    Only the FIRST `After:` line is recognised, matching `## Child N:`'s
    own one-heading-per-child convention — a child declares at most one
    dependency line, even though it may name several earlier children on
    it.
    """
    match = _SIZE_TRIAGE_AFTER_RE.search(scope_text)
    if match is None:
        return scope_text, ()
    positions: list[int] = []
    seen: set[int] = set()
    for raw in re.findall(r"\d+", match.group(1)):
        n = int(raw)
        if n not in seen:
            seen.add(n)
            positions.append(n)
    remaining = scope_text[: match.start()] + scope_text[match.end() :]
    return remaining, tuple(positions)


def _split_symbol_declaration(
    scope_text: str, pattern: re.Pattern[str]
) -> tuple[str, tuple[str, ...]]:
    """Pull a `<Keyword>: symbol[, symbol...]` line matching *pattern*
    (#4175 — one of `_SIZE_TRIAGE_REMOVES_RE`/`_INTRODUCES_RE`/`_CONSUMES_RE`)
    out of *scope_text*, returning ``(scope_without_that_line, symbols)``.

    *symbols* are free-form strings — this never attempts to parse them as
    code, only to split the line's value on commas — in first-seen order,
    deduplicated. ``()`` (and *scope_text* unchanged) when no matching line
    is present, the same "absent means no declaration" posture
    `_split_after_declaration` already uses for `After:`.

    Only the FIRST matching line is recognised, matching `## Child N:`'s
    own one-heading-per-child convention — a child declares at most one
    `Removes:`/`Introduces:`/`Consumes:` line each, even though it may name
    several symbols on it.
    """
    match = pattern.search(scope_text)
    if match is None:
        return scope_text, ()
    symbols: list[str] = []
    seen: set[str] = set()
    for raw in match.group(1).split(","):
        name = raw.strip()
        if name and name not in seen:
            seen.add(name)
            symbols.append(name)
    remaining = scope_text[: match.start()] + scope_text[match.end() :]
    return remaining, tuple(symbols)


def parse_size_triage_response(
    text: str,
    *,
    repo_name: str,
    issue_number: int,
    issue_title: str,
) -> "SplitProposal | None":
    """Parse a size-triage agent's response into a `SplitProposal`, or
    `None` for an explicit PROCEED verdict.

    Raises `SizeTriageError` — never returns `None` — for anything that is
    not a clean, complete PROCEED or SPLIT: a missing/unrecognized
    `SIZE_TRIAGE_VERDICT:` line, a missing `END_SIZE_TRIAGE` terminator
    *after* that line, or a SPLIT verdict with no parseable `## Child N:`
    sections. PROCEED (a deliberate `None`) and "unparseable" (an
    exception) must never be conflated — "Unconfirmed success is a defect."

    Takes the **last** `SIZE_TRIAGE_VERDICT:` match in the text, not the
    first: `build_size_triage_briefing` embeds a literal worked example
    containing `SIZE_TRIAGE_VERDICT: split` and `END_SIZE_TRIAGE`, and a
    real response typically echoes (or is dispatched alongside) that
    briefing. A first-match `.search()` would hit the worked example
    instead of the agent's actual answer — the same hazard
    `coord.review._parse_review_text` guards against with `matches[-1]`
    for `REVIEW_VERDICT:`.

    The terminator check likewise searches only *after* the chosen verdict
    line (`raw.find(SIZE_TRIAGE_END_MARKER, match.end())`), not anywhere in
    the full text — a substring-anywhere test would let a truncated
    response that merely mentions "...end with END_SIZE_TRIAGE..." in
    prose *before* its verdict line pass as complete.
    """
    raw = text or ""

    matches = list(_SIZE_TRIAGE_VERDICT_RE.finditer(raw))
    if not matches:
        raise SizeTriageError(
            "no 'SIZE_TRIAGE_VERDICT: split|proceed' line found in the "
            "agent's response"
        )
    match = matches[-1]

    end_index = raw.find(SIZE_TRIAGE_END_MARKER, match.end())
    if end_index == -1:
        raise SizeTriageError(
            f"{SIZE_TRIAGE_END_MARKER} terminator missing after the verdict "
            "line — an otherwise-complete proposal without it is discarded "
            "in its entirety, never best-guessed from a partial response"
        )

    verdict = match.group(1).lower()
    if verdict == "proceed":
        return None

    body = raw[match.end() : end_index]

    headings = list(_SIZE_TRIAGE_CHILD_HEADING_RE.finditer(body))
    if not headings:
        raise SizeTriageError(
            "SIZE_TRIAGE_VERDICT: split but no '## Child N: <title>' "
            "sections were found to propose"
        )

    from coord.models import SplitChunk, SplitProposal
    from coord.overlap_predict import parse_declared_files

    chunks: list[SplitChunk] = []
    for i, heading in enumerate(headings):
        title = heading.group(1).strip()
        block_start = heading.end()
        block_end = (
            headings[i + 1].start() if i + 1 < len(headings) else len(body)
        )
        block = body[block_start:block_end]

        files_heading = _SIZE_TRIAGE_FILES_HEADING_RE.search(block)
        scope_text = block[: files_heading.start()] if files_heading else block
        scope_text, after_positions = _split_after_declaration(scope_text)
        scope_text, removes = _split_symbol_declaration(
            scope_text, _SIZE_TRIAGE_REMOVES_RE
        )
        scope_text, introduces = _split_symbol_declaration(
            scope_text, _SIZE_TRIAGE_INTRODUCES_RE
        )
        scope_text, consumes = _split_symbol_declaration(
            scope_text, _SIZE_TRIAGE_CONSUMES_RE
        )
        files_likely = parse_declared_files(block)
        if not files_likely:
            raise SizeTriageError(
                f"SIZE_TRIAGE_VERDICT: split but child {i + 1} ({title!r}) "
                "declares no files under its '## Files' section — a child "
                "with no scoped files can't be dispatched as its own "
                "work item"
            )
        chunks.append(
            SplitChunk(
                title=title,
                scope=scope_text.strip(),
                files_likely=files_likely,
                after=after_positions,
                removes=removes,
                introduces=introduces,
                consumes=consumes,
            )
        )

    return SplitProposal(
        # Placeholder, not a real id — this function only proposes a split,
        # it never calls `coord.state.save_split_proposals`. Whichever later,
        # separate step persists this proposal (and makes it selectable via
        # `coord split <id>`) is responsible for assigning the real id; it
        # must not persist this `0` unchanged. Same sentinel idiom as the
        # `Proposal(id=0, ...)` above for a not-yet-queued proposal.
        id=0,
        repo_name=repo_name,
        issue_number=issue_number,
        issue_title=issue_title,
        rationale=(
            "size-triage agent proposed a split after the preflight size "
            "scorer flagged this issue"
        ),
        chunks=chunks,
    )


def _repoint_queued_dependents_at_split(
    *,
    repo_name: str,
    original_issue: int,
    epic_number: int,
    remapped_nodes: tuple["WorkOrderNode", ...],
    origin: str,
) -> None:
    """Re-point every queued entry whose ``after=`` names *original_issue*
    onto the split's sink children (#3984).

    Without this, ``drive_queue._resolve_prereqs``'s ``live_prereq_
    terminal`` recovery (#2602/#2850) reads a prerequisite a live re-check
    finds CLOSED as satisfied, whatever the reason it closed — so a
    dependent chained on the original would read it as "done" the instant
    :func:`file_and_queue_split_proposal` closes it as superseded, and
    launch before any split child has merged (the quadraui#2341 incident:
    13 rows would have launched against code the split hadn't landed yet).

    Walks the WHOLE drive queue, not just *repo_name*'s — an ``after=`` key
    is fully-qualified (``repo#N``) and a dependent can live in a different
    repo than the original. Every matching row is rewritten with the SAME
    write path ``coord drive-queue add`` itself uses
    (:func:`coord.state.enqueue_drive_queue`), carrying forward every
    OTHER operator-declared field on that row untouched, then confirmed
    with a readback before moving to the next row — an unconfirmed rewrite
    is not a rewrite, same discipline the child-queuing loop above already
    applies. A row's ``last_reason`` also records why its edges changed, so
    ``coord drive-queue list`` doesn't just show a different ``after=``
    with no explanation.

    Raises (never swallows) on the first row that doesn't read back the new
    ``after=`` — propagating straight out of
    :func:`file_and_queue_split_proposal`, which calls this BEFORE closing
    the original, so a raise here always aborts before that close.

    #4263: once the rewrite reads back, carries PREDICTED or
    ``--order-only`` provenance for this edge across the split
    (:func:`coord.drive_queue.record_predicted_after_split_rewrite`) —
    without it, a dependent whose ``after=original_key`` was #2247's own
    predicted edge, or an operator's own ``--order-only`` edge, would land
    on the sink children looking like an un-droppable plain operator edge,
    and the stale-edge sweep would never recognise it again.
    """
    from coord.drive_queue import (
        entry_key,
        record_predicted_after_split_rewrite,
        rewrite_after_for_split,
        sink_children,
    )
    from coord.state import (
        enqueue_drive_queue,
        get_drive_queue_entry,
        list_drive_queue,
        update_drive_queue_entry,
    )

    sink_issue_numbers = sink_children(remapped_nodes)
    original_key = entry_key(repo_name, original_issue)
    sink_keys = [entry_key(repo_name, n) for n in sink_issue_numbers]

    for row in list_drive_queue():
        current_after = [str(a) for a in (row.get("after_json") or [])]
        if original_key not in current_after:
            continue
        dep_repo = str(row.get("repo_name") or "")
        dep_issue = int(row.get("issue_number") or 0)
        new_after = rewrite_after_for_split(current_after, original_key, sink_keys)

        enqueue_drive_queue(
            dep_repo,
            dep_issue,
            machine=row.get("machine") or None,
            after=new_after,
            hold_after=bool(row.get("hold_after")),
            hold_reason=str(row.get("hold_reason") or ""),
            resume_when=str(row.get("resume_when") or ""),
            hold_scope=str(row.get("hold_scope") or "entry"),
            max_fix_rounds=row.get("max_fix_rounds"),
            no_acceptance=bool(row.get("no_acceptance")),
            plan_destructive=bool(row.get("plan_destructive")),
        )
        update_drive_queue_entry(
            dep_repo,
            dep_issue,
            last_reason=(
                f"re-pointed off superseded {original_key} onto #{epic_number}'s "
                f"split children ({', '.join(sink_keys)}) by the {origin}"
            ),
        )

        confirmed = get_drive_queue_entry(dep_repo, dep_issue)
        confirmed_after = (
            [str(a) for a in (confirmed.get("after_json") or [])]
            if confirmed is not None
            else None
        )
        if confirmed is None or sorted(confirmed_after) != sorted(new_after):
            raise RuntimeError(
                f"filed epic #{epic_number} but re-pointing queued dependent "
                f"{dep_repo}#{dep_issue} off superseded {original_key} did not "
                f"read back the new after= list"
            )
        record_predicted_after_split_rewrite(
            dep_repo, dep_issue, original_key, sink_keys,
        )


def _original_milestone_title(issue_data: dict) -> str | None:
    """The milestone title *issue_data* already carries, or ``None``.

    #4064: a split's children (and its tracker epic, when one is filed)
    must land on the SAME milestone as the issue being split — otherwise
    they're invisible in the Plans panel and ``coord milestone
    write-order`` refuses them outright (it requires every node to share
    one milestone). *issue_data* is :func:`coord.github_ops.get_issue`'s
    own response — its ``milestone`` field is already
    ``None``/``{"number": ..., "title": ...}``, the exact shape ``coord
    milestone order`` resolves a tracking issue's milestone from, so this
    reads through that one answer rather than deriving a second notion of
    "this issue's milestone" (#2096). Takes the caller's own already-
    fetched issue dict rather than re-fetching by number (#4077 review) —
    every call site already has one on hand by the time it needs this.
    """
    milestone = issue_data.get("milestone")
    if isinstance(milestone, dict):
        title = milestone.get("title")
        if title:
            return str(title)
    return None


def _find_parent_epic(repo: "Repo", issue_number: int) -> "ParentRef | None":
    """The open epic whose `## Sub-issues`/`## Work order` already lists
    *issue_number* as a node, if any (#4064).

    "Is issue N a child of an open epic" is already fully answered by
    :class:`coord.parentage.MarkdownParentage`'s ``parent()`` method — this
    just supplies it the one input it needs (every open, ``epic``-labelled
    issue in *repo*, body included) rather than re-deriving its own
    "which issues are epics" notion. ``fallback_to_work_order=True`` since
    an epic that carries only a `## Work order` block (no separately
    maintained `## Sub-issues`) is the dominant shape, not an edge case —
    ``coord milestone write-order`` only ever writes `## Work order`, and
    ``coord milestone sync`` removes `## Sub-issues` once it has folded it
    in.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.milestone_order import TRACKING_ISSUE_LABEL  # noqa: PLC0415
    from coord.parentage import MarkdownParentage  # noqa: PLC0415

    open_issues = github_ops.get_open_issues(repo.github)
    candidate_epics = [
        issue
        for issue in open_issues
        if TRACKING_ISSUE_LABEL
        in {str(label.get("name") or "") for label in (issue.get("labels") or [])}
    ]
    return MarkdownParentage().parent(
        repo.github, issue_number, epics=candidate_epics,
        fallback_to_work_order=True,
    )


def _mark_split_in_progress_on_parent_epic(
    *, repo: "Repo", parent_number: int, marker: str
) -> None:
    """Prepend *marker* (the same ``"Split from #N by ..."`` text
    :func:`find_filed_split_epic` scans for) onto the open parent epic
    BEFORE any child is filed.

    Mirrors the ordering the brand-new-tracker path already gets for free
    by creating that issue with the marker baked into its very first body:
    a crash partway through filing children leaves the marker already
    visible, so a retry's :func:`find_filed_split_epic` check stops a
    blind second attempt rather than filing a duplicate set of children —
    the exact recovery contract `coord.board_doctor_policy` already
    depends on for the brand-new-tracker path.

    PREPENDED, not appended: the real epic's `## Sub-issues`/`## Work
    order` section is often the last thing in its body, and
    :func:`_splice_split_into_parent_epic`'s own later write only edits
    the one line naming the original issue within that section — an
    appended marker landing inside the section would be indistinguishable
    from a free-text checklist annotation. Prepending keeps it strictly
    before any heading, outside every section a splice ever touches.

    No-ops when *marker* is already present — this can legitimately run
    more than once across a crash + retry, and a second identical marker
    line would be pure body clutter. Confirms the write landed with a
    readback — ``update_issue_body`` returning without raising only
    proves the PATCH request was issued, not that GitHub persisted it.
    """
    from coord import github_ops  # noqa: PLC0415

    body = github_ops.get_issue(repo.github, parent_number).get("body") or ""
    if marker in body:
        return
    new_body = f"{marker}\n\n{body}" if body.strip() else f"{marker}\n"
    github_ops.update_issue_body(repo.github, parent_number, new_body)
    confirmed = github_ops.get_issue(repo.github, parent_number).get("body") or ""
    if marker not in confirmed:
        raise RuntimeError(
            f"wrote the in-progress split marker onto parent epic "
            f"#{parent_number}, but re-reading it back did not confirm it"
        )


def _splice_split_into_parent_epic(
    *,
    repo: "Repo",
    parent_number: int,
    original_issue: int,
    remapped_nodes: tuple["WorkOrderNode", ...],
) -> None:
    """Replace *original_issue*'s node in epic *parent_number*'s
    `## Sub-issues` and/or `## Work order` sections with *remapped_nodes*
    — instead of filing a second tracker when the original was already a
    child of a real epic.

    Mirrors what :func:`_repoint_queued_dependents_at_split` already does
    for drive-queue rows, one level up: the original's own ``after``
    predecessors (whatever had to land before it could start) become the
    predecessors of the split's own ROOTS (the children with no internal
    dependency on another child of this same split — see
    :func:`coord.drive_queue.sink_children`'s sibling concept, computed the
    same way at the other end), and any OTHER node in the epic that named
    the original in its own ``after`` is re-pointed at the split's SINKS
    (the children nothing else in the split depends on) — a dependent
    re-pointed at only the first-filed child would be allowed to launch the
    moment that one lands, while a sibling chain is still mid-flight.

    Splices line-wise via :func:`coord.milestone_order.
    splice_replace_sub_issues_node` / :func:`coord.milestone_order.
    splice_replace_work_order_node` — not the whole-section
    parse-then-render those functions' own docstrings describe as lossy for
    a hand-written row's free-text suffix. Edits whichever of `##
    Sub-issues` / `## Work order` actually lists *original_issue* (an epic
    may carry either, or — mid #1061 migration — both); raises
    :class:`RuntimeError` when NEITHER does, since the caller only reaches
    here because :func:`coord.parentage.MarkdownParentage` already found
    *original_issue* listed in one of them. Re-parses the computed body
    under the exact same grammar before writing it (never trusting the
    splice step blindly) and reads the epic back afterwards to confirm the
    write actually landed — ``update_issue_body`` returning without
    raising only proves the PATCH request was issued, never that GitHub
    actually persisted it.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.drive_queue import sink_children  # noqa: PLC0415
    from coord.milestone_order import (  # noqa: PLC0415
        parse_sub_issues,
        parse_work_order,
        splice_replace_sub_issues_node,
        splice_replace_work_order_node,
    )

    sinks = tuple(sink_children(remapped_nodes))

    epic = github_ops.get_issue(repo.github, parent_number)
    body = epic.get("body") or ""

    new_body = body
    spliced_any = False
    for splice_fn in (splice_replace_sub_issues_node, splice_replace_work_order_node):
        spliced = splice_fn(
            new_body,
            original_issue=original_issue,
            replacement_nodes=remapped_nodes,
            repoint_after_to=sinks,
        )
        if spliced is not None:
            new_body = spliced
            spliced_any = True

    if not spliced_any:
        raise RuntimeError(
            f"epic #{parent_number} was found to parent #{original_issue}, "
            "but re-parsing its '## Sub-issues'/'## Work order' sections no "
            "longer lists it — nothing to splice"
        )

    # Verify the computed splice round-trips under the real grammar BEFORE
    # sending it — never trust the splice step blindly.
    reparsed_sub = parse_sub_issues(new_body)
    reparsed_work = parse_work_order(new_body)
    expected_numbers = {n.issue_number for n in remapped_nodes}
    still_lists_original = (
        original_issue in reparsed_sub.issue_numbers
        or original_issue in reparsed_work.issue_numbers
    )
    missing_expected = expected_numbers - (
        set(reparsed_sub.issue_numbers) | set(reparsed_work.issue_numbers)
    )
    if still_lists_original or missing_expected:
        raise RuntimeError(
            f"computed splice for epic #{parent_number} does not round-trip "
            "as expected — refusing to write it (still lists original: "
            f"{still_lists_original}, missing children: "
            f"{sorted(missing_expected)})"
        )

    github_ops.update_issue_body(repo.github, parent_number, new_body)

    # `update_issue_body()` returning without raising only proves the PATCH
    # REQUEST was issued, not that GitHub actually ended up with the new
    # body (#2096) — read it back before trusting the splice happened.
    confirmed_body = github_ops.get_issue(repo.github, parent_number).get("body") or ""
    confirmed_sub = parse_sub_issues(confirmed_body)
    confirmed_work = parse_work_order(confirmed_body)
    still_lists_original = (
        original_issue in confirmed_sub.issue_numbers
        or original_issue in confirmed_work.issue_numbers
    )
    missing_children = [
        n for n in expected_numbers
        if n not in confirmed_sub.issue_numbers and n not in confirmed_work.issue_numbers
    ]
    if still_lists_original or missing_children:
        raise RuntimeError(
            f"spliced epic #{parent_number} for the #4064 split of "
            f"#{original_issue}, but re-reading it back did not confirm "
            f"the change (still lists original: {still_lists_original}, "
            f"missing children: {sorted(missing_children)})"
        )


#: Matches the one fixed phrase :func:`file_and_queue_split_proposal`'s own
#: close comment always contains — `f"Superseded by #{epic_number} — split
#: into {len(proposal.chunks)} child issue(s) per the {origin}."` — as a
#: single anchored sequence rather than two substrings matched
#: independently anywhere in the body, so an unrelated comment that merely
#: happens to contain both words (e.g. "Superseded by #900 — I'd rather
#: this were split into three") can never false-positive this guard
#: (#2096, #4077).
_SUPERSEDED_COMMENT_RE = re.compile(r"Superseded by #\d+ — split into ")


def _already_has_superseded_comment(repo: "Repo", issue_number: int) -> bool:
    """True when *issue_number* already carries the "Superseded by #N —
    split into" comment :func:`file_and_queue_split_proposal` posts on the
    original it closes (#4077).

    Best-effort, mirroring :func:`find_filed_split_epic`'s own "the issue
    list itself cannot be fetched" fallback: a transient failure fetching
    comments must never block a legitimate split, so this reports ``False``
    (same as "no such comment found") rather than letting the fetch
    failure propagate out of a guard that is only ever a belt-and-braces
    extra check, never the sole gate.
    """
    from coord import github_ops  # noqa: PLC0415

    try:
        comments = github_ops.get_issue_comments(repo.github, issue_number)
    except Exception:  # noqa: BLE001 — best-effort guard, not a precondition
        return False
    return any(
        _SUPERSEDED_COMMENT_RE.search(comment.get("body") or "")
        for comment in comments
    )


def file_and_queue_split_proposal(
    *,
    proposal: "SplitProposal",
    verification: "SplitVerification",
    repo: "Repo",
    origin: str = "preflight size-triage review",
) -> int | None:
    """File *proposal*'s chunks as real child issues and queue them (#4064).

    *origin* names what proposed the split; it is quoted in the epic body
    (when a new tracker is filed) and in the comment closing the
    superseded original.

    Returns ``None``, filing nothing, when a belt-and-braces re-read of the
    original right here finds it already superseded — see the "Idempotency"
    paragraph below. Every other documented outcome below still returns the
    real epic number.

    Called only after :func:`coord.preflight_size.verify_split_proposal` has
    returned ``ok=True`` for *verification* — this function trusts
    ``verification.work_order`` and ``verification.epic_body`` without
    re-validating them. ``work_order``'s nodes carry placeholder positions
    (both as ``issue_number`` and inside each node's ``after`` tuple), not
    real GitHub issue numbers — filing each child in order and remapping
    those positions to the real numbers it gets back is this function's
    own job. Positions ``1..len(proposal.chunks)`` match ``proposal.
    chunks``' order 1-for-1; a node with ``group == "sealed-amendment"``
    (#4176) carries a synthetic position strictly above that range instead
    — :func:`coord.preflight_size.sealed_amendment_numbers` is the one
    place both this function and the verifier derive that numbering from,
    so a real tracking issue gets filed for it here too, same as any
    other node.

    Order of operations: resolve the original's own milestone (#4064 —
    every child, and a new tracker if one is filed, inherits it so none of
    them vanish from the Plans panel / ``coord milestone write-order``'s
    one-shared-milestone requirement) and look for an open epic that
    already parents the original (:func:`_find_parent_epic`); file each
    child in ``proposal.chunks`` order on that milestone, its body built by
    :func:`coord.preflight_size.build_slice_child_body` (a short header
    naming this slice's own scope and every sibling's, followed by the
    ORIGINAL's complete body, verbatim — #4081, never a one-line summary)
    and then re-written once every child exists so the header's sibling
    placeholders resolve to their real issue numbers
    (:func:`coord.preflight_size.substitute_slice_tokens`); either splice
    the remapped work order into that parent epic
    (:func:`_splice_split_into_parent_epic`) or, when the original has no
    parent, file a brand-new tracker epic and splice into THAT instead
    (never both — #4064's whole point is one parent, not two); queue each
    child, its own ``after=`` the union of its proposal-declared
    predecessors with whatever the ORIGINAL issue's own drive-queue row
    already declared (#4081 — a root chunk, e.g. the cross-backend split's
    seam, inherits the original's own prereqs so nothing in the split can
    launch before the original itself could have; mirrors
    `coord.milestone_order._splice_replace_node`'s identical "a node with
    no declared `after` inherits the node it replaced" rule for the epic
    body one line below) — confirming every queue write with a readback,
    since an unconfirmed queue insert is not a queued child; re-point every
    ALREADY-queued entry whose ``after=`` names the original onto the
    split's sink children (:func:`_repoint_queued_dependents_at_split`,
    #3984 — otherwise ``drive_queue._resolve_prereqs``'s
    ``live_prereq_terminal`` recovery reads the original's close as
    "pre-req satisfied" and launches every dependent before any child has
    landed); then close the original issue pointing at the new epic —
    forcing past the "open children" guard (the original's own body is
    exactly the shape expected to trip it once it already carries a ``##
    Sub-issues``/``## Work order`` block, e.g. from a prior triage pass)
    and confirming the close itself with a readback, since `close_issue()`
    returning without raising only proves the close *request* was issued,
    not that GitHub actually ended up with the issue closed (#2096).
    Returns the epic's issue number — the real parent's, when one was
    spliced into, else the freshly filed tracker's.

    A failure partway through (a `gh` call failing, a queue write or close
    that doesn't read back) is allowed to raise — by that point real
    issues already exist on GitHub, so there is no "abort to dispatching
    the original" left to fall back to; the caller's own abort-on-rejection
    path is for *before* this function is ever called, when
    ``verification.ok`` is still ``False``.

    **Idempotency (#4077):** before touching anything, re-reads *proposal*'s
    own original issue and refuses — logging and returning ``None``,
    filing nothing — when it is already closed, or already carries the
    literal ``"Superseded by #N — split into"`` comment the close below
    writes. This is a best-effort, SEPARATE, later read than whatever
    check a caller made first (:func:`find_filed_split_epic` in
    :func:`auto_split_needs_decomposition` / `coord.board_doctor_policy`'s
    decomposition act tier) — two attempts for the same original close
    enough together that neither has filed anything yet can both pass
    this re-read too, so it is a backstop for an already-superseded
    original reopened or otherwise re-triggered later, NOT the primary
    defense against two overlapping deliveries of the SAME work
    assignment's transition. That primary defense is
    :func:`coord.state.claim_needs_decomposition_split` — an atomic DB-
    level claim taken in `coord.notify._capture_needs_decomposition_split`
    BEFORE either delivery ever reaches this function at all, so the
    loser never calls it. `coord.dispatch`'s two inline call sites have no
    such upstream claim (they are not keyed on a work assignment id, so
    there is nothing to claim against) — this re-read is their only
    protection, and it is what they get: best-effort, not atomic.
    """
    from coord import github_ops
    from coord.milestone_order import (
        TRACKING_ISSUE_LABEL,
        WorkOrder,
        WorkOrderNode,
        render_sub_issues,
        replace_sub_issues_section,
    )
    from coord.preflight_size import (
        build_slice_child_body,
        sealed_amendment_numbers,
        substitute_slice_tokens,
    )
    from coord.state import enqueue_drive_queue, get_drive_queue_entry

    original = github_ops.get_issue(repo.github, proposal.issue_number)
    if str(original.get("state") or "").upper() == "CLOSED":
        _log.warning(
            "file_and_queue_split_proposal: %s#%s is already closed — "
            "refusing to file a second split for it",
            repo.name, proposal.issue_number,
        )
        return None
    if _already_has_superseded_comment(repo, proposal.issue_number):
        _log.warning(
            "file_and_queue_split_proposal: %s#%s already carries a "
            "superseded-by-split comment — refusing to file a second "
            "split for it",
            repo.name, proposal.issue_number,
        )
        return None

    assert verification.work_order is not None  # guaranteed by ok=True

    milestone_title = _original_milestone_title(original)
    parent = _find_parent_epic(repo, proposal.issue_number)

    split_marker_prefix = f"Split from #{proposal.issue_number} by the {origin}."

    # Mark intent BEFORE filing any child — matches the ordering the
    # brand-new-tracker path below already has for free (the marker is
    # baked into that issue's very first body) — see
    # `_mark_split_in_progress_on_parent_epic`'s own docstring for why.
    if parent is not None:
        epic_number = parent.number
        split_marker = (
            f"{split_marker_prefix} Children are spliced into this epic's "
            "own '## Sub-issues'/'## Work order' below and queued in "
            "overlap order."
        )
        _mark_split_in_progress_on_parent_epic(
            repo=repo, parent_number=epic_number, marker=split_marker
        )
    else:
        split_marker = (
            f"{split_marker_prefix} Children are filed below and queued "
            "in overlap order."
        )
        epic_body = f"{proposal.rationale}\n\n{split_marker}"
        epic = github_ops.create_issue(
            repo.github,
            title=f"{proposal.issue_title} (split)",
            body=epic_body,
            labels=[TRACKING_ISSUE_LABEL],
            milestone=milestone_title,
        )
        epic_number = epic["number"]

    # #4081: the parent's own body — every child below carries this
    # verbatim, never a one-line summary.
    parent_body = original.get("body")
    # #4474: every placeholder `verify_split_proposal` had to drop, keyed
    # by chunk position, so each affected child's body can note the drop —
    # see `coord.preflight_size.build_slice_child_body`'s own docstring.
    placeholder_by_position = {
        p.chunk_position: p for p in verification.placeholder_files
    }

    position_to_real: dict[int, int] = {}
    for position, chunk in enumerate(proposal.chunks, start=1):
        child_body = build_slice_child_body(
            parent_issue_number=proposal.issue_number,
            parent_body=parent_body,
            position=position,
            chunks=proposal.chunks,
            placeholder_note=placeholder_by_position.get(position),
        )
        child = github_ops.create_issue(
            repo.github, title=chunk.title, body=child_body,
            milestone=milestone_title,
        )
        position_to_real[position] = child["number"]

    # Every child body just filed above named its siblings with a
    # placeholder token (no real issue number existed for any of them
    # until the loop above finished) — now that every one does, patch
    # each child's body in place so a reader sees real sibling issue
    # numbers, not placeholder tokens.
    for position in position_to_real:
        resolved_body = substitute_slice_tokens(
            build_slice_child_body(
                parent_issue_number=proposal.issue_number,
                parent_body=parent_body,
                position=position,
                chunks=proposal.chunks,
                placeholder_note=placeholder_by_position.get(position),
            ),
            position_to_real,
        )
        github_ops.update_issue_body(
            repo.github, position_to_real[position], resolved_body,
        )

    # #4176: `verification.work_order` may also carry synthetic
    # `group: sealed-amendment` nodes — one ahead of any child whose
    # `removes`/`introduces` symbol(s) `verify_split_proposal` found still
    # referenced in the target repo's sealed acceptance paths. Those
    # placeholder numbers aren't proposal chunk positions, so the loop
    # above never files them; `sealed_amendment_numbers` (the same scheme
    # `verify_split_proposal` used to build `verification.work_order` in
    # the first place) maps each affected chunk's position back to its
    # synthetic number, so a real tracking issue can be filed for it here
    # and folded into `position_to_real` alongside every real child —
    # `remapped_nodes` below looks both kinds of number up in that same
    # dict, with no way to tell which is which once resolved.
    amendment_numbers = sealed_amendment_numbers(
        len(proposal.chunks), verification.sealed_amendments
    )
    for position, synthetic_number in amendment_numbers.items():
        affected_real_number = position_to_real[position]
        hits = [
            a for a in verification.sealed_amendments
            if a.chunk_position == position
        ]
        body_lines = [
            f"Filed by the {origin}: splitting #{proposal.issue_number} "
            f"found that #{affected_real_number} "
            f"({proposal.chunks[position - 1].title!r}) removes or newly "
            "requires symbol(s) still referenced in this repo's sealed "
            "acceptance paths. Merging that child before these references "
            "are amended would merge it partial over a sealed literal:",
            "",
        ]
        for hit in hits:
            body_lines.append(
                f"- `{hit.symbol}` ({hit.declared_as}) referenced in: "
                + ", ".join(hit.sealed_paths)
            )
        body_lines += [
            "",
            f"Blocks #{affected_real_number} until the sealed amendment "
            "above is proposed, approved by a human, and applied verbatim "
            "— never edited by a worker or a model. Sequence (see "
            "docs/ORACLE_LOOP.md, 'Sealed amendment as data'):",
            "",
            "1. `coord acceptance propose-amendment --repo R --issue N "
            "DIFF_FILE --touches PATH --rationale TEXT` — worker/planner, "
            "in-session, writes the artifact.",
            "2. `coord acceptance verify-amendment --repo R ARTIFACT_FILE` "
            "— read-only, checks it in a scratch copy.",
            "3. `coord acceptance approve-amendment --repo R ARTIFACT_FILE "
            "--approved-by YOU` — a HUMAN only, never a model.",
            "4. `coord acceptance apply-amendment --repo R "
            "APPROVED_ARTIFACT_FILE` — a `test-author` leg, in its own "
            "checkout, applies exactly the approved bytes as its own "
            "commit and re-runs the sealed suite.",
        ]
        amendment_issue = github_ops.create_issue(
            repo.github,
            title=f"Sealed amendment needed before #{affected_real_number}",
            body="\n".join(body_lines),
            milestone=milestone_title,
        )
        position_to_real[synthetic_number] = amendment_issue["number"]

    remapped_nodes = tuple(
        WorkOrderNode(
            issue_number=position_to_real[node.issue_number],
            group=node.group,
            after=tuple(sorted(position_to_real[a] for a in node.after)),
        )
        for node in verification.work_order.nodes
    )

    if parent is not None:
        _splice_split_into_parent_epic(
            repo=repo,
            parent_number=epic_number,
            original_issue=proposal.issue_number,
            remapped_nodes=remapped_nodes,
        )
    else:
        new_block = render_sub_issues(WorkOrder(nodes=remapped_nodes))
        github_ops.update_issue_body(
            repo.github,
            epic_number,
            replace_sub_issues_section(epic_body, new_block),
        )

    # #4081: whatever the ORIGINAL issue's own drive-queue row already
    # declared as its own prereq — same "root inherits the node it
    # replaced" rule `coord.milestone_order._splice_replace_node` applies
    # to the epic body just above, kept consistent here so the queue rows
    # never disagree with what the epic body now says (#2096, one
    # question one answer): a node this split gives NO declared `after`
    # (a root — e.g. the cross-backend split's seam) inherits the
    # original's own prereq instead of launching unconditionally; a node
    # that DOES declare one (e.g. a backend child chained after the seam)
    # keeps only that — it is already ordered behind the root that
    # inherited the original's prereq, so nothing here can launch earlier
    # than the original itself could have.
    original_queue_entry = get_drive_queue_entry(repo.name, proposal.issue_number)
    inherited_after: tuple[str, ...] = tuple(
        str(a) for a in (original_queue_entry.get("after_json") or ())
    ) if original_queue_entry is not None else ()

    for node in remapped_nodes:
        if node.after:
            after_keys = [f"{repo.name}#{a}" for a in node.after]
        else:
            after_keys = list(inherited_after)
        enqueue_drive_queue(repo.name, node.issue_number, after=after_keys or None)
        if get_drive_queue_entry(repo.name, node.issue_number) is None:
            raise RuntimeError(
                f"queued child #{node.issue_number} in {repo.name!r} but it "
                "did not read back from the drive queue"
            )

    # #3984: before closing the original, re-point every dependent ALREADY
    # queued against it onto the split's children — a failure here raises
    # and propagates straight out of this function, same as every other
    # step above, so the original is never closed with a dependent still
    # pointing at it.
    _repoint_queued_dependents_at_split(
        repo_name=repo.name,
        original_issue=proposal.issue_number,
        epic_number=epic_number,
        remapped_nodes=remapped_nodes,
        origin=origin,
    )

    # `force=True`: the original being split is likely to already carry a
    # `## Sub-issues`/`## Work order` block of its own (e.g. a prior triage
    # pass), which would otherwise trip `close_issue()`'s open-children
    # guard (#1196) and leave real epic+children already filed on GitHub
    # but the original still open and re-dispatchable. Superseding the
    # original is exactly this function's job, so bypassing that guard
    # here is deliberate, not a workaround.
    github_ops.close_issue(
        repo.github,
        proposal.issue_number,
        comment=(
            f"Superseded by #{epic_number} — split into "
            f"{len(proposal.chunks)} child issue(s) per the {origin}."
        ),
        force=True,
    )
    # `close_issue()` returning without raising only proves the close
    # REQUEST was issued, not that the issue actually ended up closed on
    # GitHub — read it back before claiming "superseded" (#2096).
    post_close_state = github_ops.get_issue_state(repo.github, proposal.issue_number)
    if post_close_state != "closed":
        raise RuntimeError(
            f"filed epic #{epic_number} and queued its children, but "
            f"closing the superseded original #{proposal.issue_number} "
            f"did not read back closed (got {post_close_state!r})"
        )

    return epic_number


#: The ``origin`` text :func:`auto_split_needs_decomposition` passes to
#: :func:`file_and_queue_split_proposal`.
NEEDS_DECOMPOSITION_SPLIT_ORIGIN = "work leg's needs-decomposition split proposal"

#: The ``origin`` text the board-doctor's decomposition act tier
#: (`coord.board_doctor_policy`) passes to :func:`consume_split_verdict`.
BOARD_DOCTOR_DECOMPOSITION_ORIGIN = "board-doctor decomposition-followup leg"

#: :func:`consume_split_verdict`'s filed-proposal rationale, keyed by
#: *origin* — the two callers describe genuinely different provenance (a
#: worker leg's own proposal versus a dedicated read-only followup leg
#: the board doctor dispatched), so one hardcoded sentence for both would
#: misstate whichever one did not actually happen. A caller passing some
#: other *origin* string gets a rationale built straight from it instead
#: of a silently wrong guess.
_SPLIT_RATIONALE_BY_ORIGIN: dict[str, str] = {
    NEEDS_DECOMPOSITION_SPLIT_ORIGIN: (
        "a worker leg concluded this issue needs decomposition and "
        "proposed this split"
    ),
    BOARD_DOCTOR_DECOMPOSITION_ORIGIN: (
        "a worker leg concluded this issue needs decomposition and a "
        "read-only decomposition-followup leg proposed this split"
    ),
}


def find_filed_split_epic(repo: "Repo", issue_number: int) -> int | None:
    """An already-filed split epic for *issue_number* in *repo*, if its
    original is still open.

    :func:`file_and_queue_split_proposal` writes the literal body text
    ``f"Split from #{issue_number} by "`` onto the epic BEFORE doing
    anything else that can fail (filing children, re-pointing queued
    dependents, closing the original) — into the body of the epic it
    creates when the original has no parent, or appended onto the real
    parent epic's own body (#4064) when it is spliced into one instead —
    so a caller that wants to know "did an earlier attempt already get far
    enough to start this split, even if it never finished superseding the
    original" can answer from that marker alone, without needing its own
    separate bookkeeping. The trailing ``" by "`` anchors the match so
    issue ``#397`` can never match a marker actually written for
    ``#3979``.

    Scans *repo*'s OPEN issues only — a split epic is itself an open
    tracking issue the moment it is filed, and the original being
    superseded is the only thing this exists to protect against re-filing
    for. Returns ``None`` when nothing matches, or when the issue list
    itself cannot be fetched — a best-effort guard against a duplicate
    filing, never a precondition the caller must satisfy first.
    """
    from coord import github_ops  # noqa: PLC0415

    marker = f"Split from #{issue_number} by "
    try:
        candidates = github_ops.get_open_issues(repo.github)
    except Exception:  # noqa: BLE001 — best-effort guard, not a precondition
        return None
    for candidate in candidates:
        if marker in (candidate.get("body") or ""):
            number = candidate.get("number")
            if isinstance(number, int):
                return number
    return None


def consume_split_verdict(
    raw_response: str,
    *,
    repo: "Repo",
    issue_number: int,
    issue_title: str,
    origin: str,
) -> int | None:
    """Parse an already-terminal size-triage-shaped agent response and, for
    a verified SPLIT verdict, file + queue it.

    This is the ONE place the `parse_size_triage_response` ->
    `coord.preflight_size.verify_split_proposal` -> `file_and_queue_split_
    proposal` chain lives (#2096/#2085 — "one question, one answer"):
    :func:`auto_split_needs_decomposition` below (#3980, a worker leg's own
    proposal) and `coord.board_doctor_policy`'s decomposition act tier
    (#3986, a leg THIS repo's board-doctor dispatched) both call this
    function rather than keeping two copies of the chain that could
    silently drift. (`coord.dispatch.enforce_preflight_guard`'s own
    pre-dispatch consumption, #3818, predates this extraction and is left
    with its own inline copy — out of this function's scope to touch.)

    Returns the new epic's issue number for a filed split, or ``None`` for
    a clean PROCEED verdict — the agent read the issue and decided no
    split is warranted after all. Raises `SizeTriageError` for anything
    that is NOT a clean PROCEED or a verified SPLIT: an unparseable
    response (`parse_size_triage_response` itself raising) or a SPLIT
    verdict `verify_split_proposal` rejects — the latter specifically as
    `SplitVerificationRejected` (#4474), a `SizeTriageError` subclass that
    additionally carries the structured rejection reason
    (`.reason`), so a caller that wants to surface WHY a parsed proposal
    was rejected (as opposed to "couldn't even parse a verdict") can catch
    it before the general `SizeTriageError`. The three outcomes —
    "no split needed", "couldn't even parse an answer", "proposed a split
    but it failed the mechanical gate" — read identically to a caller only
    interested in "did a split get filed", but a caller that needs to
    alert differently for "parked, now confirmed proceed-worthy" versus
    "parked, and the followup leg ALSO couldn't produce anything usable"
    should catch `SizeTriageError` separately from a bare `None` return.

    A failure *inside* `file_and_queue_split_proposal` itself propagates
    unchanged (never caught here) — by that point real issues already
    exist on GitHub, so there is no "fall back to None" left to return.
    """
    proposal = parse_size_triage_response(
        raw_response,
        repo_name=repo.name,
        issue_number=issue_number,
        issue_title=issue_title,
    )
    if proposal is None:
        return None
    proposal.rationale = _SPLIT_RATIONALE_BY_ORIGIN.get(
        origin,
        f"a worker leg concluded this issue needs decomposition; {origin} "
        "proposed this split",
    )

    from coord.preflight_size import verify_split_proposal  # noqa: PLC0415

    verification = verify_split_proposal(proposal)
    if not verification.ok:
        raise SplitVerificationRejected(
            f"split proposal for {repo.name}#{issue_number} rejected by "
            f"verify_split_proposal: {verification.reason}",
            reason=verification.reason or "",
        )

    return file_and_queue_split_proposal(
        proposal=proposal,
        verification=verification,
        repo=repo,
        origin=origin,
    )


def auto_split_needs_decomposition(
    final_message: str | None,
    *,
    config: "Config",
    repo_name: str,
    issue_number: int,
) -> int | None:
    """File the split a ``needs-decomposition`` work leg proposed, if it
    proposed one in the machine-readable size-triage format.

    *final_message* is the worker's own final message. The worker states its
    split as a ``SIZE_TRIAGE_VERDICT: split`` / ``## Child N:`` /
    ``## Files`` / ``END_SIZE_TRIAGE`` block — the same wire format the
    size-triage agent uses, parsed by :func:`parse_size_triage_response` —
    and the split then goes through the identical
    :func:`coord.preflight_size.verify_split_proposal` gate and
    :func:`file_and_queue_split_proposal` filer a size-triage SPLIT verdict
    does: an epic plus chained children are filed and queued, and the
    original is closed as superseded. The original's own (parked) drive-
    queue row is then removed, since the issue it tracks is closed.

    Returns the new epic's issue number, or ``None`` when nothing was filed
    because there was genuinely nothing TO file: the repo has not opted
    into auto-split (:meth:`coord.config.Config.auto_split_enabled` — its
    own switch, independent of the preflight decomposition guard: that
    guard decides whether an issue is worth a size-triage leg *before* Work
    runs, while this only acts on a split a Work leg already proposed and
    the mechanical verification gate below already passed), the message
    carries no complete split block (prose-only proposals stay with the
    coordinator, exactly as before), the message's block was unparseable
    (missing terminator, ...), or the original issue is already closed (a
    replayed transition, or someone already decomposed it).

    Raises :class:`SplitVerificationRejected` (#4474) — never silently
    returns ``None`` for this shape — when the message DID parse into a
    complete, structured proposal and
    :func:`coord.preflight_size.verify_split_proposal` rejected it: a
    broken epic is still never filed, but the caller gets the rejection
    reason to act on (surface it on the parked row, on the issue, ...)
    rather than the attempt vanishing without a trace. A failure *inside*
    the filer propagates too (unchanged): by then real issues exist on
    GitHub.

    **Idempotent across repeated calls for the same work leg (#4077):**
    when an epic for *issue_number*'s split already exists
    (:func:`find_filed_split_epic`), this returns ITS number straight away
    and files nothing new — a duplicate transition delivery for the same
    terminal assignment (the observed cause of a #4077-style double split)
    costs one extra read, not a second tracker and a second set of
    children.
    """
    text = final_message or ""
    if not _SIZE_TRIAGE_VERDICT_RE.search(text):
        return None
    repo = config.repo(repo_name)
    if repo is None or not config.auto_split_enabled(repo_name):
        return None

    from coord import github_ops

    issue_data = github_ops.get_issue(repo.github, issue_number)
    if str(issue_data.get("state") or "").upper() == "CLOSED":
        return None
    issue_title = issue_data.get("title") or f"issue #{issue_number}"

    # #4077: claim before filing. A replayed/duplicate transition for the
    # SAME terminal work leg can call this function a second time before
    # the first attempt's own close of the original has even started —
    # the closed-check above alone cannot catch that, since both calls
    # still read the original as open. `find_filed_split_epic` is the
    # existing answer to "did an attempt already get far enough to start
    # this split" (`coord.board_doctor_policy`'s decomposition act tier
    # already relies on it for the identical race before ever calling
    # `consume_split_verdict` — this was the one caller that didn't).
    # `file_and_queue_split_proposal`'s own belt-and-braces re-read is the
    # backstop for the window this check cannot close either (two calls
    # landing close enough together that neither epic exists yet when
    # both check); this one just avoids spending that second attempt at
    # all in the common case where the first has already filed something.
    existing_epic = find_filed_split_epic(repo, issue_number)
    if existing_epic is not None:
        _log.info(
            "auto_split_needs_decomposition: %s#%s already has a filed "
            "split epic #%s — not filing a second one",
            repo_name, issue_number, existing_epic,
        )
        return existing_epic

    try:
        epic_number = consume_split_verdict(
            text,
            repo=repo,
            issue_number=issue_number,
            issue_title=issue_title,
            origin=NEEDS_DECOMPOSITION_SPLIT_ORIGIN,
        )
    except SplitVerificationRejected:
        # #4474: a parsed, structured proposal that `verify_split_proposal`
        # rejected — propagate so the caller can surface WHY (park reason,
        # GitHub comment, a WARNING-level log — see
        # `coord.notify._capture_needs_decomposition_split`), instead of
        # this silently disappearing into the INFO-level "unparseable or
        # rejected" catch-all below the way it used to.
        raise
    except SizeTriageError as exc:
        _log.info(
            "auto_split_needs_decomposition: %s#%s split block unparseable: "
            "%s",
            repo_name, issue_number, exc,
        )
        return None
    if epic_number is None:
        return None

    from coord.state import dequeue_drive_queue

    try:
        dequeue_drive_queue(repo_name, issue_number, operator=False)
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "auto_split_needs_decomposition: filed epic #%s but could not "
            "dequeue superseded %s#%s: %s",
            epic_number, repo_name, issue_number, exc,
        )
    return epic_number


def dispatch_size_triage_review(
    *,
    repo_cfg: "Repo",
    machine: "Machine",
    issue_number: int,
    issue_title: str,
    issue_body: str,
    board: "Board",
    graph_context: str | None = None,
    size_signals: list[str] | None = None,
    prior_proposals: Sequence[str] | None = None,
    review_target: str | None = None,
    http_client: Any = None,
    now: float | None = None,
) -> "Assignment":
    """Dispatch a read-only, sonnet-pinned size-triage session for an
    already-filed issue the size scorer flagged.

    Pinned to `model="sonnet"` as a literal, not `config.models.default` —
    unlike this module's other dispatch functions — because this leg must run
    on sonnet regardless of what the coordinator's default model happens to
    be configured to. Posts straight to the picked machine's `/assign`
    endpoint with a raw dict payload (mirroring
    `coord.gate_b.dispatch_gate_b_review`), because `Proposal` carries no
    `system_prompt` field.

    Deliberately posts **no** GitHub issue comment (unlike Gate B's
    best-effort announcement) — this entry's only side effects are the one
    HTTP POST to the agent and appending the resulting `Assignment` to
    `board.active`; it never calls anything that files an issue or mutates
    the drive-queue. Raises `SizeTriageError` on an unreachable machine, a
    missing repo path, or an HTTP failure, leaving `board.active` untouched.

    `prior_proposals` (#3986) is threaded straight through to
    :func:`build_size_triage_briefing`. `review_target` defaults to
    :func:`size_triage_review_target_for` (the preflight guard's own
    dispatch, #3818) but a caller with a DIFFERENT trigger for the same
    read-only session shape — the board-doctor act tier
    (:func:`board_doctor_decomposition_review_target_for`, #3986) — passes
    its own, so the two dispatch sources never collide on one issue's
    `review_target` and each can independently tell "has MY leg already
    run for this issue" apart from the other's.
    """
    import httpx

    from coord.dispatch import AGENT_PORT, ASSIGN_POST_TIMEOUT_SECS
    from coord.models import Assignment

    repo_path = machine.repo_path(repo_cfg.name)
    if repo_path is None:
        raise SizeTriageError(
            f"machine {machine.name!r} has no repo_path configured for "
            f"repo {repo_cfg.name!r}"
        )

    briefing = build_size_triage_briefing(
        issue_number=issue_number,
        issue_title=issue_title,
        issue_body=issue_body,
        repo_github=repo_cfg.github,
        graph_context=graph_context,
        size_signals=size_signals,
        prior_proposals=prior_proposals,
    )
    review_target = review_target or size_triage_review_target_for(issue_number)

    payload = {
        "repo_name": repo_cfg.name,
        "repo_path": repo_path,
        "issue_number": issue_number,
        "issue_title": f"[size-triage] {issue_title}",
        "briefing": briefing,
        "files_allowed": [],
        "files_forbidden": [],
        "pull_repos": [],
        # "review" only to reuse coord.agent's CLI-enforced read-only
        # deny-list for that type (see the module comment above) — it is
        # not a real code review. coord.notify's completion-comment
        # formatting for type="review" expects REVIEW_VERDICT/END_REVIEW,
        # not this module's SIZE_TRIAGE_VERDICT/END_SIZE_TRIAGE, so a
        # completion comment posted for this assignment type will not
        # render the triage verdict. Teaching coord.notify a size-triage
        # format is out of this module's scope; left as a known gap for
        # whichever later step consumes this assignment's result.
        "type": "review",
        "model": "sonnet",
        "system_prompt": SIZE_TRIAGE_SYSTEM_PROMPT,
        "review_target": review_target,
        "branch": repo_cfg.default_branch or "main",
    }

    client = http_client or httpx
    url = f"http://{machine.host}:{AGENT_PORT}/assign"
    try:
        resp = client.post(url, json=payload, timeout=ASSIGN_POST_TIMEOUT_SECS)
        resp.raise_for_status()
        agent_response = resp.json()
    except (httpx.HTTPError, httpx.TimeoutException) as exc:
        raise SizeTriageError(
            f"agent {machine.name!r} rejected the size-triage dispatch: {exc}"
        ) from exc

    assignment = Assignment(
        machine_name=machine.name,
        repo_name=repo_cfg.name,
        issue_number=issue_number,
        issue_title=f"[size-triage] {issue_title}",
        files_allowed=[],
        files_forbidden=[],
        briefing=briefing,
        assignment_id=agent_response.get("id") or uuid.uuid4().hex[:12],
        status="running",
        branch=repo_cfg.default_branch,
        dispatched_at=now if now is not None else time.time(),
        type="review",
        review_target=review_target,
        model="sonnet",
    )
    board.active.append(assignment)

    from coord.state import record_dispatched_assignment

    record_dispatched_assignment(assignment=assignment, repo_github=repo_cfg.github)

    return assignment
