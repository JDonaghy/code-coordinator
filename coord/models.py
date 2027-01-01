"""Dataclasses for the coordinator: repos, machines, assignments, board."""

from __future__ import annotations

import re
import string
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

from coord.uat_checks import UatCheckConfig

# #316: pattern that distinguishes a file-path value for `new_issue_guidance`
# from inline markdown text.  Matches paths like `docs/ISSUE_GUIDANCE.md` or
# `GUIDANCE.txt` but not multi-line or space-containing strings.
#
# The negative lookaheads reject (a) traversal sequences (`../`) and (b) any
# value starting with `/` or `\` (an absolute path).  Both protections matter
# because `Path("/repo") / "/etc/passwd.md"` silently discards the base and
# returns `Path("/etc/passwd.md")`, so absolute paths would otherwise escape
# the repo root just as effectively as `../`.  `resolve_new_issue_guidance`
# adds a second belt-and-braces check via `Path.resolve()` containment.
_GUIDANCE_PATH_RE: re.Pattern[str] = re.compile(
    r"^(?![/\\])(?!.*\.\.[/\\])[\w./\-]+\.(md|txt)$", re.IGNORECASE
)


@dataclass
class WorkerPermissionsConfig:
    """Per-repo allow/deny lists for worker commands.

    When ``deny`` is non-empty the coordinator injects a "forbidden commands"
    section into the worker system prompt so that ``claude -p`` refuses to run
    the listed patterns.  An empty ``deny`` list (``deny: []``) means no
    restrictions.
    """

    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)


@dataclass
class IntegrationSurface:
    """One mechanically-derived set of files this repo's CI regenerates
    from source rather than hand-edits -- e.g. a Rust ratchet-test fixture
    or a generated baseline JSON.

    ``paths`` are the files this surface owns (relative to the repo root).
    ``regen`` is the shell command that rewrites them from current source
    (run in the repo root). ``check`` is the command CI itself runs to
    verify they're up to date -- it MUST be a command CI also runs, so a
    passing ``check`` here means the same thing a passing CI run does.

    This dataclass only describes the surface; nothing in this repo yet
    reads ``regen``/``check`` to act on a conflict or a ratchet-lowering
    delta -- see `Repo.integration_surfaces`'s docstring for which sibling
    issues wire that up.
    """

    paths: list[str] = field(default_factory=list)
    regen: str = ""
    check: str = ""


class _UatPreviewVars(dict):
    """``dict`` for ``str.format_map`` that leaves an unknown ``{placeholder}``
    unrendered instead of raising ``KeyError`` (see ``Repo.uat_preview``)."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


@dataclass
class BoardDoctorRepoConfig:
    """Per-repo board-doctor settings.

    ``investigate`` is this repo's opt-in to the board-doctor investigate
    tier (C1): dispatching a fix-it leg for a stuck drive-queue/merge-queue
    row whose cause needs an agent to look at it, rather than a mechanical
    allowlisted action (C2/C3) or a human-paged alert (C4). The tier has a
    proven fleet-wide track record (every actively-driven repo already
    opts in), so it defaults to `True`: every repo participates unless it
    (or the fleet-wide switch) explicitly opts out. Set this to `False` to
    opt a specific repo out while leaving the rest of the fleet on; such a
    repo's stuck rows fall through to the alert tier exactly as they did
    before the investigate tier existed.
    `coord.board_doctor_policy._investigate_tier_enabled` is the single
    function that reads this alongside the fleet-wide kill switch
    (`Config.board_doctor.investigate`) and the `--no-investigate` CLI
    override, so there is exactly one place to look to answer "will this
    repo's stuck row get investigated".

    ``finish`` is this repo's opt-in to Trigger A (#3835): when a review
    completes `request-changes` with its blocking section confirmed empty
    (`coord.review.classify_blocking_evidence`'s ``confirmed_absent``, which
    is exactly `coord.review.classify_finding_nit_class`'s fallback answer
    with no fix drafted yet), route to a finisher leg
    (`coord.board_doctor_permissions.sweep_dispatch_finisher_leg`) instead
    of the #476 gate's silent approve-with-nits. `False` (the default)
    leaves #476's own behavior — advance as approved, post the nits as an
    advisory comment, apply nothing — completely unchanged.
    `coord.board_doctor_policy._finisher_tier_enabled` is the single
    function that reads this alongside the fleet-wide kill switch
    (`Config.board_doctor.finish`) and its `COORD_BOARD_DOCTOR_NO_FINISHER`
    env-var override.

    ``stale_race`` is this repo's participation in the #3859
    checks-stale-race disposition: a drive-queue row that keeps losing its
    stale-rebase retries to sibling merges landing mid re-run gets a
    per-repo merge-gate reservation ordering it ahead of the next
    leapfrogging sibling, instead of burning its whole retry budget on
    races it cannot win and escalating to a human. Unlike `investigate`/
    `finish` above, this disposition dispatches nothing a repo isn't
    already exposed to — the same stale-rebase conflict-fix fires with or
    without it; the reservation only orders attempts that would otherwise
    collide — so it defaults to `True`: every repo participates unless it
    (or the fleet-wide switch) explicitly opts out. Set this to `False` to
    opt a specific repo out while leaving the rest of the fleet on.
    `coord.board_doctor_policy._stale_race_tier_enabled` is the single
    function that reads this alongside the fleet-wide kill switch
    (`Config.board_doctor.stale_race`) and its
    `COORD_BOARD_DOCTOR_NO_STALE_RACE` env-var override.

    ``followthrough`` is this repo's opt-in to the merged-partial
    follow-through disposition (`coord.board_doctor_followthrough`): a
    read-only plan leg verifies what a ``merged-partial`` issue still lacks,
    then the sweep files linked follow-up issues and closes the original.
    Like ``investigate``, this has a proven fleet-wide track record, so it
    defaults to `True`: every repo participates unless it (or the
    fleet-wide switch) explicitly opts out. Set this to `False` to opt a
    specific repo out, leaving a ``merged-partial`` row untouched exactly
    as before the disposition existed.
    `coord.board_doctor_followthrough.followthrough_enabled` is the single
    function that reads this alongside the fleet-wide kill switch
    (`Config.board_doctor.followthrough`) and its
    `COORD_BOARD_DOCTOR_NO_FOLLOWTHROUGH` env-var override.

    ``followthrough_auto_queue`` additionally drive-queues each follow-up the
    disposition files, pinned to a machine that declares the follow-up's
    capability. `False` (the default) files follow-ups but never queues
    them. It has no effect unless ``followthrough`` is also enabled.

    ``auto_refile`` is this repo's opt-in to the #4038 auto-refile
    disposition: a drive-queue row the #3376 structural dispatch-liveness
    gate refused permanently because one of the issue's own
    ``issue-{N}-*`` branches already merged (`coord.dispatch_liveness.
    is_branch_merged_guard_refusal_reason`) — a shape no retry can ever
    clear, since the guard refuses the SAME dispatch again every time.
    This has a proven fleet-wide track record, so it defaults to `True`:
    every repo participates unless it (or the fleet-wide switch)
    explicitly opts out. Set this to `False` to opt a specific repo out,
    leaving such a row exactly as before: the doctor alerts but never
    writes. `coord.board_doctor_followthrough.
    auto_refile_enabled` is the single function that reads this alongside
    the fleet-wide kill switch (`Config.board_doctor.auto_refile`) and its
    `COORD_BOARD_DOCTOR_NO_AUTO_REFILE` env-var override.

    ``auto_split`` is this repo's opt-in to the #4034 auto-split
    disposition: a drive-queue row that gave up on the #2972 fix-round
    ceiling whose latest review's remaining blocking finding(s) all
    describe scope that was never built (not a defect in what landed) —
    the shape quadraui#2531/#2599 needed an operator to split by hand.
    This has a proven fleet-wide track record, so it defaults to `True`:
    every repo participates unless it (or the fleet-wide switch)
    explicitly opts out. Set this to `False` to opt a specific repo out,
    leaving such a row exactly as before: the doctor alerts but never
    writes. `coord.board_doctor_followthrough.
    auto_split_enabled` is the single function that reads this alongside
    the fleet-wide kill switch (`Config.board_doctor.auto_split`) and its
    `COORD_BOARD_DOCTOR_NO_AUTO_SPLIT` env-var override.

    ``config_drift_autofix`` is this repo's opt-in to the #4035
    config-drift disposition: a Test-stage command still names a cargo
    ``--example``/``--bin``/``--test``/``--bench`` target a branch's own
    diff deletes outright (quadraui#2695's shape) — no amount of retrying
    the branch ever clears it, since the command, not the code, is wrong.
    Neither value writes ``coordinator.yml`` today — no action yet
    commits the patch in ``coord-settings`` — so the sole observable
    difference is the alert's wording: `True` computes the exact one-line
    patch alongside the alert (see `coord.board_doctor_policy.
    plan_config_drift_fix`); `False` only alerts, naming the same patch
    for a human to apply by hand. This has a proven fleet-wide track
    record, so it defaults to `True`: every repo participates unless it
    (or the fleet-wide switch) explicitly opts out.
    `coord.board_doctor_policy._config_drift_autofix_enabled` is the
    single function that reads this alongside the fleet-wide kill switch
    (`Config.board_doctor.config_drift_autofix`).

    ``mechanic`` is this repo's opt-in to the #4094 mechanic leg: a Test-
    stage failure `coord.failure_triage.triage_failure` classifies
    ``BUCKET_MECHANICAL`` — a small, rote fix needing no design judgement —
    routes to a bounded pre-review fixer
    (`coord.board_doctor_permissions.sweep_dispatch_mechanic_leg`) instead
    of spending a full fix round, review and test fan-out on it. `False`
    (the default) leaves every Test-stage failure on this repo going
    through today's ordinary fix-round path regardless of the triage
    verdict. There is deliberately no paired fleet-wide
    `Config.board_doctor.mechanic` switch: the fleet-wide ``triage`` switch
    below already gates whether the classifier runs at ALL, upstream of
    this field's own per-repo opt-in, so a repo opted into ``mechanic``
    still never reaches the mechanic leg while ``triage`` is off fleet-wide
    or for that repo. `coord.board_doctor_policy._mechanic_tier_enabled` is
    the single function that reads this alongside its
    `COORD_BOARD_DOCTOR_NO_MECHANIC` env-var override.

    ``triage`` (#4100) is this repo's opt-in to #4093's triage-first
    routing ACROSS every edge it reaches — the Test-stage retry/route
    table (`coord.drive.MergeVerifier.triage_test_failure`), the CI-red
    merge-gate route (`coord.ci_fix.triage_ci_failure`) and the
    merge-conflict route (`coord.ci_fix.triage_conflict_failure`). This
    has a proven fleet-wide track record, so it defaults to `True`: every
    repo participates unless it (or the fleet-wide switch) explicitly
    opts out. Set this to `False` to opt a specific repo out — NONE of
    those call sites then invoke `coord.failure_triage.triage_failure`
    for this repo, and every edge behaves exactly as it did before #4093
    existed, including #3714's Test-stage retry firing unconditionally
    rather than consulting a bucket. `coord.board_doctor_policy.
    _triage_tier_enabled` is the single function every one of those call
    sites reads this alongside the fleet-wide kill switch
    (`Config.board_doctor.triage`) and its
    `COORD_BOARD_DOCTOR_NO_TRIAGE` env-var override through — never a
    second, independently-gated copy of the same decision (#2096).

    ``mechanic_leg_cap`` (#4100) is this repo's OWN budget for mechanic
    legs running *concurrently* — distinct from the #4094 one-per-SHA
    budget (which blocks a second attempt at the SAME failure) and from
    the shared `max_parallel`-keyed capacity cap
    (`coord.board_doctor_policy._at_repo_capacity`) the investigate/
    finisher tiers also draw from. Default ``1``, mirroring
    :data:`coord.board_doctor_policy.FIXIT_LEG_BUDGET_DEFAULT`'s own
    posture: a bounded, pre-review fixer dispatched autonomously is not
    ordinary throughput and should not scale with the repo's normal
    concurrency. `coord.board_doctor_policy._at_mechanic_leg_capacity`
    reads this.

    ``auto_close_already_done`` (#4261) is this repo's opt-in to
    verifying and closing a parked #3164 premise-refusal row whose own
    worker evidence tags it #3931 already-done (the requested work was
    found already shipped, not a missing prerequisite) — instead of
    paging the same `cause=premise-refusal tier=alert` finding every
    sweep until an operator closes it by hand. `False` (the default)
    leaves such a row exactly as before: alert-only, same as every other
    premise refusal. `coord.board_doctor.run_already_done_verify_sweep`
    is the single function that reads this; it still independently
    re-runs the repo's own `test_command` against the default branch
    HEAD before acting — the opt-in alone never closes anything, it only
    permits the verified close once that run (and the named `##
    Acceptance` test files, if any) actually passes. A premise refusal
    whose own evidence names a missing prerequisite, rather than
    already-done work, is never eligible here regardless of this flag.
    """

    investigate: bool = True
    finish: bool = False
    stale_race: bool = True
    followthrough: bool = True
    followthrough_auto_queue: bool = False
    auto_refile: bool = True
    auto_split: bool = True
    config_drift_autofix: bool = True
    auto_close_already_done: bool = False
    mechanic: bool = False
    triage: bool = True
    mechanic_leg_cap: int = 1


@dataclass
class TrancheRepoConfig:
    """Per-repo opt-in to the native tranche row kind (#4129 Phase 1,
    this slice #4199): N children dispatched in parallel off one shared
    ``base_sha``, with one coord-side merge/integration, one Test, one
    bound review set and one closing PR — instead of today's only
    decomposition outcome, a serial chain of child issues.

    ``enabled`` is ``False`` by default: an un-opted-in repo's
    decomposition stays exactly as it is today — nothing in
    `coord.drive_queue`/`coord.dispatch`/`coord.merge_queue`/
    `coord.review` reads a `TrancheRow` for a repo that hasn't set this,
    since none of those call sites exist yet. This slice ONLY parses the
    flag and gives a `TrancheRow` somewhere to persist
    (`coord.state.save_tranche_row`/`load_tranche_row`); the sibling
    slices named in #4129 (parallel child dispatch, coord-side merge, the
    capability-routed Test/review/PR) are what will actually read it.

    Not to be confused with the PRE-EXISTING, unrelated `coord:tranche`
    issue LABEL (#4128) — that one opts a single leg into a canned
    decomposition-workflow template
    (`coord.agent.AssignmentSpec.tranche`) and has nothing to do with
    this repo-level config block or the `TrancheRow` it gates. The two
    reuse the same word ("a bounded batch of work") independently.

    ``auto`` (#4226) is a SEPARATE opt-in, one rung further: with
    ``enabled`` alone, a `TrancheRow` can exist for this repo but nothing
    forms one on its own — a human (or a future caller) still has to
    build and save it. ``auto`` lets the pre-start size-triage pass
    (`coord.preflight_size.propose_tranche`) go the rest of the way and
    actually form the row for a proposal it finds, instead of only
    posting an advisory for an operator to act on. ``False`` by default,
    same as ``enabled`` — and meaningless on its own: a caller must check
    ``enabled`` too, since `auto=True, enabled=False` has nothing to turn
    the proposal into.
    """

    enabled: bool = False
    auto: bool = False


@dataclass
class RideAlongRepoConfig:
    """Per-repo opt-in to ride-along (#4243, Phase 2 of the #4220
    workflow-mode trial): bundling same-epic siblings into ONE
    workflow-mode Work leg that runs its members SERIALLY, in dependency
    order, instead of dispatching each as its own leg.

    Distinct from :class:`TrancheRepoConfig`: a tranche row dispatches N
    children in PARALLEL off one shared ``base_sha`` and needs at least
    `coord.preflight_size.MIN_TRANCHE_MEMBERS`; ride-along runs serially
    inside one leg, so two members (an anchor plus one rider) are enough,
    and an ``after`` chain — which a tranche refuses outright
    (``serial_recommended``) — is ride-along's main case.

    ``enabled`` is ``False`` by default: an un-opted-in repo's
    decomposition is completely unaffected, same posture as
    :attr:`TrancheRepoConfig.enabled`. Nothing reads this field yet —
    `coord.preflight_size.propose_ride_along` is pure and takes every
    one of these knobs (already resolved) as plain arguments, never
    config; the caller that resolves THIS dataclass into those arguments
    is a separate, later slice (#4243 part 7).

    ``max_members`` (riders only — the anchor is never counted against
    it) and ``max_combined_score`` bound how large a bundled leg can
    grow: ``max_members`` caps the rider COUNT, ``max_combined_score``
    (when set) overrides the repo's own `SizeThresholds.triage_threshold`
    as the `score_issue_size` budget the bundle's combined body size must
    stay under. ``None`` (the default) means "use the resolved triage
    threshold" — see `propose_ride_along`'s ``size_budget`` parameter.
    """

    enabled: bool = False
    max_members: int = 3
    max_combined_score: float | None = None


@dataclass
class Repo:
    name: str
    github: str
    depends_on: list[str] = field(default_factory=list)
    default_branch: str = "main"
    # #934 (Pipeline v2 Phase 4, docs/PIPELINE_V2.md "Git model"): when set,
    # this repo has opted into the develop + feature-branch-per-milestone
    # git model — `develop` is the integration branch (`default_branch`
    # becomes the release branch) and milestone issues branch off
    # `feature/ms-NN` (see coord/branch_model.py) instead of
    # `default_branch` directly. `None` (the default) means the repo is
    # unaffected: every branch-resolution call site falls back to today's
    # flat `default_branch` behavior. This is the opt-in guard that keeps
    # in-flight work on `main` from breaking when `develop` appears for
    # repos that adopt the new model.
    develop_branch: str | None = None
    build_command: str | None = None
    test_command: str | None = None
    # #2091: the command this repo's CI actually runs — the "CI-equivalent"
    # suite.  The Test stage (`coord.smoke`) prefers this over
    # `test_command`/`smoke_tests.default_command`, so a green Test verdict
    # means the same thing a green CI run does.
    #
    # Why this is a SEPARATE field and not just "set test_command to the CI
    # command": `test_command` is also what a human runs locally and what
    # several narrower call sites use; it is routinely (and legitimately) a
    # fast subset — coord-portal's was a ~2 min slice while CI ran a 45 min
    # `npm run test:e2e` across two Playwright projects.  That divergence is
    # fine as long as the Test GATE runs the wider one, which is what this
    # field declares.  Leave it unset and the gate falls back to the old
    # behaviour, but `dispatch_smoke` logs that the verdict it is about to
    # produce is narrower than CI (see `resolve_smoke_command`).
    ci_command: str | None = None
    # #4166: the repo's declared fast compliance set — e.g. for quadraui,
    # CI-shaped clippy, both ratchets, fmt, `gen_wire_types --check`, and
    # the binding checks when binding-core is touched. A work/fix leg's
    # briefing (`coord.agent`'s catch-all system-prompt branch) tells the
    # worker to run this before its final push. `None` (the default) means
    # no precheck is declared for this repo — a leg sees no such
    # instruction, byte-for-byte the pre-#4166 behaviour.
    precheck: str | None = None
    # The shell command that launches this repo's app in its NATIVE
    # (non-headless) UI mode -- e.g. quadrapost's `node src/main.ts --gui`.
    # Distinct from `run_cmd` (manual-smoke launch, which may already be
    # headless/TUI): lets `coord.config.is_native_visible` tell "this repo
    # HAS a native mode" apart from "a human might want to run it". `None`
    # (the default) means no native UI, so signal (a) of that predicate
    # never fires regardless of what an issue's body says.
    native_run_cmd: str | None = None
    # #296: optional shell command to interactively run the app for manual
    # smoke testing.  Surfaced in the TUI Test stage detail panel so the
    # tester knows exactly what to launch.
    run_cmd: str | None = None
    worker_permissions: WorkerPermissionsConfig | None = None
    housekeeping: list[str] = field(default_factory=list)
    coordinator_only_files: list[str] = field(default_factory=list)
    # #268: repos a worker may reference for context but doesn't actually
    # build against.  Common cases: sister projects extracted from a
    # common ancestor (quadraui ← vimcode), reference implementations,
    # "lift X out of Y into Z" issues.
    #
    # Honoured by the freshness check (pulled alongside `depends_on`)
    # but ignored by the cycle detector — so a repo can list a sibling
    # that already points back via `depends_on` without tripping the
    # validator.  Reference entries do NOT walk transitively — they're
    # a flat list.
    reference_repos: list[str] = field(default_factory=list)
    # #4346: repos this repo consumes ONLY as a published package release
    # (an exact PyPI/crates.io/npm pin), never as source. An upstream issue
    # in one of these repos closing proves only that its PR merged, not that
    # a release shipped, so a drive-queue `after=` edge from this repo to it
    # never resolves on the close alone — see
    # `coord.drive_queue.is_release_gated_upstream_gap`. A flat list of repo
    # names, validated like `reference_repos` and likewise kept out of the
    # cycle detector.
    release_dependencies: list[str] = field(default_factory=list)
    # #316: per-repo guidance for drafting new GitHub issues. Accepts either
    # an inline markdown string OR a file path relative to the repo root
    # (e.g. `docs/ISSUE_GUIDANCE.md`). See `resolve_new_issue_guidance`.
    new_issue_guidance: str | None = None
    # #305: glob patterns (relative to the worktree root) for build artifacts
    # to stash before the worktree is removed.  Matches are copied to
    # ~/.coord/artifacts/<repo>/<branch>/ on the agent with latest-wins
    # semantics per (repo, branch) pair.  Files under 100 bytes or ending
    # in `.d` are excluded (dependency files, not binaries).
    artifact_paths: list[str] = field(default_factory=list)
    # Filenames (relative to the repo root, e.g. "CHANGELOG.md",
    # "README.md") whose conflict resolution is always mechanical — the
    # scoped-review voiding in `coord.merge_queue.scan_approved_reviews`/
    # `find_scoped_review_candidate` is skipped when a rebase's entire
    # file delta is confined to this list, since the re-review it would
    # otherwise trigger always just confirms "both sides' additions are
    # present".  Unset/empty means every content-changing rebase voids
    # the approval.
    ancillary_files: list[str] = field(default_factory=list)
    # #4151: integration_surfaces -- mechanically-derived files this repo's
    # CI regenerates from source (e.g. a ratchet-test fixture or a generated
    # baseline JSON), each with its own `regen`/`check` command. See
    # `IntegrationSurface`'s docstring for the shape and validation.
    #
    # This field is the foundation three sibling issues read from (#4123):
    # mechanical conflict regen when every conflicted path is a declared
    # surface, auto-reaffirming an approval on a surface-only
    # ratchet-lowering delta, and having `coord.overlap_predict` ignore
    # overlap confined to surface files. None of that wiring exists yet --
    # parsing this block into `Repo.integration_surfaces` has no effect on
    # behavior until a sibling issue reads it.
    integration_surfaces: list[IntegrationSurface] = field(default_factory=list)
    # #323: optional provider override for workers dispatched to this repo.
    # When set, overrides providers.default from coordinator.yml.  The value
    # must match a key in providers.definitions (or be "claude" which is
    # always implicit).  None means "use the global default".
    provider: str | None = None
    # #2687/#2948: per-PR preview URL template for the pre-merge UAT gate —
    # e.g. "https://github.com/{repo}/pull/{pr_number}" (natal-chart's actual
    # interim config, #2948). `None` (the default) is the "no override
    # configured" state.
    #
    # #2948: this is now an OPTIONAL OVERRIDE, not the primary way a repo
    # opts into the gate. It exists only for a repo whose preview host has a
    # genuinely templatable URL. The primary path — `coord.merge_queue.
    # evaluate_uat_verdict` reading the real preview URL off the GitHub
    # Deployment the CI action already creates per PR — needs no template at
    # all; see `uat_live_preview` for that opt-in. Before #2948 this template
    # ALSO offered a `{pr_branch_slug}` substitution meant to reconstruct a
    # Cloudflare Pages branch-alias subdomain — removed entirely, because it
    # was confirmed live (2026-08-29, against natal-chart) to never resolve:
    # Cloudflare Pages publishes no branch aliases at all (`main` itself
    # 404s), and even the pages.dev subdomain isn't derivable from the
    # project name, so no algorithm operating on the branch name alone could
    # ever have produced a working URL. A working preview link there can only
    # come from the live GitHub Deployment lookup, not a template.
    #
    # `coord.merge_queue.requires_uat` treats `uat_preview` OR
    # `uat_live_preview` as "this repo has opted in", REGARDLESS of whether
    # "uat" appears in `pipeline.default_gates` — the deliberate per-repo
    # half of the two-part opt-in (the other half is adding "uat" to the gate
    # list itself, which is fleet-wide). Substitution variables available in
    # the template — see `resolve_uat_preview_url` — are `{branch}` (raw
    # branch name), `{issue_number}`, `{pr_number}`, and `{repo}`. An unknown
    # `{...}` placeholder in the template is left unrendered rather than
    # raising, so a typo shows up as a visibly broken URL instead of crashing
    # the gate.
    uat_preview: str | None = None
    # #2948: per-repo opt-in to the LIVE preview-URL lookup — the primary
    # resolution path, used when `uat_preview` is unset (an explicit
    # `uat_preview` override always wins when both are set). `False` (the
    # default) means "not opted in", matching `uat_preview is None`'s
    # existing meaning for `coord.merge_queue.requires_uat` — a repo that
    # sets neither this nor `uat_preview` never blocks on the UAT gate, no
    # matter what `pipeline.default_gates` says. Set this for a repo like
    # natal-chart, whose preview host (Cloudflare Pages) has no derivable
    # URL of any kind and must be read from the GitHub Deployment the CI
    # action creates per PR (`coord.github_ops.get_pr_deployment_url`).
    uat_live_preview: bool = False
    # #3198: declared, machine-checkable UAT assertions -- the third way to
    # satisfy the UAT gate, alongside an operator's `coord uat --passed` and
    # a customer's portal sign-off (#3188). `None` (the default) means "no
    # declared checks" -- the gate stays exactly as human as it always was.
    # See `coord.uat_checks` for the assertion vocabulary and the safety
    # rationale, and `coord.merge_queue._run_declared_uat_checks` for how a
    # passing evaluation is folded into the SAME `uat_state`/`uat_reason`
    # `coord uat --passed` writes (attributed to `actor="checker"`), so
    # `evaluate_uat_verdict` never needs to know a third path exists.
    uat_checks: UatCheckConfig | None = None
    # #3351: capabilities EVERY leg of this repo needs, regardless of which
    # files a diff touches — the repo-level counterpart to
    # `smoke_tests.capability_rules`, which can only gate on a matched file
    # path (`coord.smoke.match_rules`). vimcode's `tests/nvim_conformance.rs`
    # (vimcode#865) is the motivating case: it hard-fails on EVERY lane
    # regardless of which files changed, so a `files:`-keyed rule can never
    # correctly cover it — worse, `capability_rules` patterns are matched by
    # PATH PREFIX across the WHOLE fleet, not scoped to one repo (see the
    # `#2899, AND THE SHARP EDGE...` comment in coordinator.example.yml), and
    # vimcode shares `Cargo.toml`/`Cargo.lock`/`src/` with every other Rust
    # repo in this fleet (quadraui, coord-tui) — a "catch-all" files glob
    # broad enough to cover vimcode would also over-match those siblings and
    # needlessly gate THEIR routing on `nvim`. This field sidesteps both
    # problems: it is keyed by repo name (this dataclass), never by path.
    #
    # `coord.smoke.required_capabilities` is the single function that unions
    # this list with `match_rules`'s file-matched result — both
    # `coord.smoke.dispatch_smoke` (Test-stage routing) and
    # `coord.dispatch.route_work_by_capability` (#3241, Work-leg routing)
    # call it, so the two can never drift into disagreeing answers about
    # what a diff needs (#2096, "one question, one answer").
    requires: list[str] = field(default_factory=list)
    # #3423: this repo's OWN per-repo drive-queue concurrency ceiling — the
    # per-repo override of `pipeline.max_parallel_per_repo` (#2573), which is
    # a single fleet-wide number every repo shares. One number for the whole
    # fleet forces the ceiling down to the most serialisation-sensitive repo
    # in it: code-coordinator must stay at 1 (two drives editing the
    # coordinator's own `coord/` at once conflict constantly), which pinned
    # vimcode — whose issues are routinely disjoint — to 1 as well.
    #
    # `None` (the default) means "no opinion": that repo uses whatever
    # `coord.drive_queue.resolve_repo_max_parallel` resolves as the fleet
    # default, so an unset repo behaves EXACTLY as it did before #3423. An
    # explicit value here is the MOST SPECIFIC source and wins over both
    # `pipeline.max_parallel_per_repo` and an explicit
    # `--max-parallel-per-repo` flag (including a systemd unit's hardcoded
    # one) — deliberately unlike every other ceiling in #3408's table, where
    # the flag wins outright. The reason is #3408's own incident inverted: a
    # hardcoded flag on one machine's unit silently outranking coordinator.yml
    # is exactly the failure mode that wasted an operator's afternoon, and a
    # fleet-wide flag nullifying every deliberate per-repo setting would be
    # the same bug with a wider blast radius. `coord config --effective`
    # prints both, per repo, with the losing source named.
    #
    # `0` is "no ceiling for this repo" (the same meaning `0` has for
    # `max_parallel_per_repo`), NOT "never launch" — the global
    # `--max-parallel` still bounds it.
    max_parallel: int | None = None
    # #3771: this repo's opt-in to the board-doctor investigate tier. See
    # `BoardDoctorRepoConfig.investigate` for the full rationale.
    board_doctor: BoardDoctorRepoConfig = field(default_factory=BoardDoctorRepoConfig)
    # #4129/#4199: this repo's opt-in to the native tranche row kind. See
    # `TrancheRepoConfig.enabled` for the full rationale.
    tranche: TrancheRepoConfig = field(default_factory=TrancheRepoConfig)
    # #4243: this repo's opt-in to ride-along. See
    # `RideAlongRepoConfig.enabled` for the full rationale.
    ride_along: RideAlongRepoConfig = field(default_factory=RideAlongRepoConfig)
    # #4531: opt-in to let a headless `claude -p` leg for this repo load the
    # operator's OWN Claude Code plugins (`~/.claude/settings.json`'s
    # `enabledPlugins`) — in particular LSP plugins like `rust-analyzer-lsp`,
    # which start one language server (several GB, its own background
    # `cargo check`) per worker, in that worker's worktree, counted against
    # no machine limit. `False` (the default) means every leg for this
    # repo — work, fix, review, test-chat, smoke — gets its plugins
    # suppressed via `coord.agent.default_worker_command`'s `--settings`
    # override, regardless of what the dispatching operator's machine has
    # installed. Set `True` only once the machine's memory budget accounts
    # for the extra footprint.
    worker_plugins: bool = False

    def unresolved_uat_preview_placeholder(
        self,
        *,
        branch: str | None = None,
        issue_number: int | None = None,
        pr_number: int | None = None,
    ) -> str | None:
        """Name of the first `{placeholder}` this repo's `uat_preview`
        template actually REFERENCES but has no value for in this call, or
        ``None`` when the template is unset, has no such placeholder, or
        every placeholder it uses has a value.

        The single source of truth for "can this template resolve for this
        entry" — :meth:`resolve_uat_preview_url` (render-or-``None``) and
        :func:`coord.merge_queue._resolve_uat_preview_url` (the caller that
        needs to NAME the gap in its "preview unresolved" message, #3350)
        both call this rather than each re-deriving it, so the two can never
        disagree about which entries are resolvable (#2096: one question,
        one answer).

        Only the three substitutable values are checked — ``{repo}`` always
        has a value (``self.name``), and an unknown/typo'd placeholder
        (e.g. ``{pr_branch_slug}``) is a template bug, not a missing-value
        case; it renders verbatim instead (see `resolve_uat_preview_url`).
        """
        if not self.uat_preview:
            return None
        present = {
            "branch": branch,
            "issue_number": issue_number,
            "pr_number": pr_number,
        }
        try:
            referenced = {
                field_name
                for _, field_name, _, _ in string.Formatter().parse(self.uat_preview)
                if field_name
            }
        except ValueError:
            referenced = set()
        for key, value in present.items():
            if value is None and key in referenced:
                return key
        return None

    def resolve_uat_preview_url(
        self,
        *,
        branch: str | None = None,
        issue_number: int | None = None,
        pr_number: int | None = None,
    ) -> str | None:
        """Render this repo's `uat_preview` OVERRIDE template for one PR.

        Returns ``None`` when `uat_preview` is unset — including when the
        repo instead relies on `uat_live_preview`'s live lookup, which this
        method knows nothing about (see `coord.merge_queue.
        evaluate_uat_verdict`, which tries this first and falls back to the
        live lookup). Never raises: an unresolvable `{placeholder}` in the
        template leaves it unrendered rather than raising ``KeyError`` — see
        the field docstring.

        #3350: also returns ``None`` — never a partially-rendered URL — when
        `unresolved_uat_preview_placeholder` reports a placeholder the
        template actually REFERENCES (``{branch}``, ``{issue_number}`` or
        ``{pr_number}``) has no value for this call. The old behaviour
        coerced a missing value to ``""``, so ``.../pull/{pr_number}``
        rendered as ``.../pull/`` — a syntactically valid but dead link
        indistinguishable from success (the #2948 bug recurring through a
        different door: that one guarded "neither resolution path produces
        a URL", not "the override path produces a URL string that resolves
        to nothing"). A template that references only placeholders it HAS
        values for (e.g. ``{branch}``/``{repo}`` alone) is unaffected — this
        checks "placeholders this template uses", not "all placeholders
        exist". An unknown/typo'd placeholder (not one of the three above)
        is untouched by this check and still renders verbatim as
        ``{typo_field}``, matching existing behavior.
        """
        if not self.uat_preview:
            return None
        if self.unresolved_uat_preview_placeholder(
            branch=branch, issue_number=issue_number, pr_number=pr_number
        ):
            return None
        values: dict[str, str | int] = {
            "branch": branch if branch is not None else "",
            "issue_number": issue_number if issue_number is not None else "",
            "pr_number": pr_number if pr_number is not None else "",
            "repo": self.name,
        }
        try:
            return self.uat_preview.format_map(_UatPreviewVars(values))
        except (ValueError, IndexError):
            # `str.format_map` can still raise on malformed format specs
            # (e.g. a stray "{}" or "{0}") that `_UatPreviewVars.__missing__`
            # can't intercept — fall back to the raw template rather than
            # taking down the merge gate over a typo in coordinator.yml.
            return self.uat_preview

    def resolve_new_issue_guidance(self, repo_path: Path) -> str:
        """Return the new-issue guidance string for this repo.

        Resolution order:
        1. If ``new_issue_guidance`` is ``None`` (or empty), return a
           generic default describing the required issue sections.
        2. If the value matches ``[\\w/.-]+\\.(md|txt)$`` **and** the file
           exists at ``repo_path / value``, return the file contents.
        3. If the pattern matches but the file is missing, return the value
           verbatim as inline text (so a misconfigured path is still visible
           to the worker rather than silently replaced).
        4. Otherwise, return the value verbatim (it is inline markdown).
        """
        _DEFAULT = (
            "Required sections: "
            "Title (active voice, ≤80 chars), "
            "What (1-3 sentences), "
            "Acceptance (bulleted, observable), "
            "Out of scope"
        )
        if not self.new_issue_guidance or not self.new_issue_guidance.strip():
            return _DEFAULT
        value = self.new_issue_guidance.strip()
        if _GUIDANCE_PATH_RE.match(value):
            # Belt-and-braces against an escape from `repo_path`: resolve the
            # candidate and the base, then confirm the candidate stays under
            # the base.  This guards against any future regex regression as
            # well as edge cases like symlinks pointing outside the tree.
            try:
                base = repo_path.resolve()
                candidate = (repo_path / value).resolve()
            except (OSError, RuntimeError):
                # Resolution failure (e.g. permission denied, symlink loop) —
                # treat as inline so we never silently read a surprising file.
                return value
            try:
                candidate.relative_to(base)
            except ValueError:
                # Path escapes the repo root — treat as inline rather than
                # reading a file outside the trusted tree.
                return value
            try:
                return candidate.read_text(encoding="utf-8", errors="replace")
            except (OSError, FileNotFoundError):
                # File missing — fall back to inline so the value is at least
                # surfaced in the prompt rather than silently defaulting.
                return value
        return value


@dataclass
class QuietHours:
    """A machine's recurring daily no-new-dispatch window (#1862).

    ``start``/``end`` are wall-clock ``datetime.time`` values evaluated in
    ``tz`` — a REQUIRED IANA zone name (see ``coord.config._parse_machines``,
    which refuses to parse a ``quiet_hours`` block with a missing/invalid
    ``tz`` rather than silently defaulting). `coord serve` runs on UTC; a
    naive ``"23:00"`` compared against the daemon's own clock would fire at
    the wrong wall-clock hour for any non-UTC operator — exactly the bug
    this field exists to prevent.

    This reuses ``coord.machine_pause``'s existing routing-pause semantics:
    it governs the ROUTING decision for *new* dispatch only and never
    cancels an in-flight assignment — a task still running when the window
    opens finishes normally.

    ``start == end`` is rejected at config-parse time (ambiguous — "quiet
    all day" vs "never quiet" — rather than guessed; a machine that wants to
    be quiet all day should just be `coord pause`d).

    Known limitation (#1862 review, not blocking, no issue filed yet):
    ``covers()``/``window_end_instant()`` do plain wall-clock arithmetic via
    ``ZoneInfo`` with no special-casing for the two annual DST-transition
    days in ``tz``. A window boundary that falls in a nonexistent (spring-
    forward) or ambiguous (fall-back) local hour on those two days could be
    off by up to an hour. Not called out by #1862 and not a regression from
    anything that existed before it — a fix would need to decide which of
    the two ambiguous instants "wins" and is a candidate for its own
    follow-up rather than folding into this feature.
    """

    start: time
    end: time
    tz: str

    def covers(self, now: datetime | None = None) -> bool:
        """True when *now* falls inside this window, evaluated in ``tz``.

        Half-open interval ``[start, end)``: the instant ``start`` is
        covered, the instant ``end`` is not — the machine wakes up exactly
        at ``end``, not a minute after. ``start > end`` denotes a window
        that wraps midnight (e.g. ``23:00`` → ``08:00``).
        """
        moment = self._local_time(now)
        if self.start <= self.end:
            return self.start <= moment < self.end
        return moment >= self.start or moment < self.end

    def window_end_instant(self, now: datetime | None = None) -> datetime:
        """The absolute UTC instant the window containing *now* ends.

        Only meaningful when ``self.covers(now)`` is true — used by
        ``coord.machine_pause`` to size a ``coord unpause`` override so it
        expires exactly when the window would have anyway, rather than a
        fixed duration that could outlive or undershoot it.
        """
        now = self._aware(now)
        zone = ZoneInfo(self.tz)
        local_now = now.astimezone(zone)
        end_dt = local_now.replace(
            hour=self.end.hour, minute=self.end.minute, second=0, microsecond=0,
        )
        if self.start > self.end and local_now.time() >= self.start:
            # Wrapping window, currently in the "evening" half — the window
            # ends tomorrow's clock time, not today's.
            end_dt = end_dt + timedelta(days=1)
        return end_dt.astimezone(timezone.utc)

    def _local_time(self, now: datetime | None) -> time:
        return self._aware(now).astimezone(ZoneInfo(self.tz)).time()

    @staticmethod
    def _aware(now: datetime | None) -> datetime:
        now = now if now is not None else datetime.now(timezone.utc)
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)


@dataclass
class Machine:
    name: str
    host: str
    capabilities: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    repo_paths: dict[str, str] = field(default_factory=dict)
    # #1417: optional per-machine override of `concurrency.max_workers`.
    # `None` means "no override" — the machine's effective cap is the
    # fleet-wide default. Set this lower on hardware that can't keep up with
    # the fleet norm (e.g. a 4-core box among 20-core desktops) so automated
    # capacity checks (`coord retry`) don't pile concurrent workers onto it.
    max_workers: int | None = None
    # #1862: optional recurring daily no-new-dispatch window. `None` (unset,
    # the default) means "behaves exactly as before this feature" — see
    # `QuietHours` above. Routing consults this only through
    # `coord.machine_pause.paused_set()`, never directly.
    quiet_hours: QuietHours | None = None
    # #3340: optional per-machine floor for the `/health` reachability probe
    # budget (`coord.network.check_machine`'s `timeout`). `None` (unset, the
    # default) means "no override" — every other machine keeps
    # `network.DEFAULT_TIMEOUT` (3.0s) exactly as before. This exists because
    # a fixed, fleet-wide timeout is a cliff: the macOS agent's cold `/health`
    # measured 2-7s (#3340), any other platform could differ again, and
    # simply raising the module constant just moves the cliff onto whichever
    # host is slowest next. `check_machine` takes the *larger* of the
    # caller's requested timeout and this value — a per-machine floor, never
    # a ceiling that could silently shrink a caller's own longer request.
    health_timeout: float | None = None
    # #3366: optional operator-set fact about which init system supervises
    # `coord agent` on this host — "systemd" or "launchd" (see
    # `coord.restart_cmd`). `None` (the default, and every config that
    # predates this field) means "unknown, assume systemd" — the exact
    # pre-#3366 behaviour, never a guess: launchd hosts do not reliably
    # carry any other distinguishing config (macmini's own capabilities
    # are `[python, rust]`, not `macos` — `docs/MAC_MINI.md`), so this is
    # deliberately a fact an operator states, not one inferred. Only
    # consulted as a FALLBACK behind a live `/health` "supervisor"
    # self-report — see `coord.restart_cmd.resolve_supervisor` — and never
    # by the SSH escalation itself, which auto-detects on the target host
    # regardless of what this says.
    supervisor: str | None = None
    # #3440: operator-set alias list of OS short hostnames that identify THIS
    # machine as the local host — the escape hatch for when the OS hostname
    # (e.g. macOS's default `Johns-Mac-mini`) matches neither `name` nor the
    # first label of `host`. Consulted by `coord.config.resolve_local_machine`
    # before the Tailscale-identity and name/host fallbacks; empty (the
    # default) means "no alias, behave exactly as before this field existed".
    local_hostnames: list[str] = field(default_factory=list)

    def can_work_on(self, repo_name: str) -> bool:
        return repo_name in self.repos

    def repo_path(self, repo_name: str) -> str | None:
        return self.repo_paths.get(repo_name)

    def covers_capabilities(self, capabilities: "Iterable[str]") -> bool:
        """Whether this machine declares EVERY capability in *capabilities*
        (#4147). Used to score a machine against one failing Test-fan-out
        leg's own capability set (e.g. ``("gtk", "windows")`` for a
        combined leg) — a partial match does not count as covering that
        leg, since the leg's own suite needs all of them together to run
        at all. An empty *capabilities* is trivially covered by every
        machine (vacuous truth), matching `all()`'s own behaviour.
        """
        return all(cap in self.capabilities for cap in capabilities)


@dataclass(frozen=True)
class FanoutLegVerdict:
    """One capability-partition leg of a #3182 Test-stage fan-out, as read
    back off the board (#4147).

    Shared shape between `coord.smoke.fanout_leg_verdicts` (the one reader)
    and its two callers — `coord.smoke.finalize_smoke_fanout`'s own verdict
    fold, and `coord.dispatch`'s fix-leg capability routing — so a fan-out
    leg's identity (``leg_id``), the capability set it ran
    (``capabilities``, e.g. ``("macos",)`` or ``("gtk", "windows")`` for a
    combined partition), its own terminal verdict (``state``: ``"passed"``
    / ``"failed"`` / ``"skipped"`` / `coord.state.TEST_STATE_BLOCKED` /
    `None` if still running), the one-line reason recorded alongside it,
    and the Test-stage command it ran, are read exactly once rather than
    reconstructed independently by each caller (#2096, "one question, one
    answer").
    """

    leg_id: str
    capabilities: tuple[str, ...]
    state: str | None
    reason: str | None
    command: str | None


# #930 review fix: assignment ``type`` values that should flow through the
# normal Work → Test → Review → Merge pipeline like any other "work" — i.e.
# their completion is eligible for `coord.review.dispatch_review` /
# `dispatch_pending_reviews` and for the merge-queue auto-enqueue
# (`coord.merge_queue.enqueue_approved_work`, `coord.commands.merge`'s
# auto-enqueue scan). "work" is the default worker type; "mock-author"
# (#930, Gate A) commits `tests/acceptance/ms-NN/contract.md` and its own
# docstring/system-prompt promise it dispatches through the *same* pipeline
# as any other branch — so every completion-side filter that only matched
# ``type == "work"`` must also match this set, or a mock-author branch can
# never actually reach a review or the merge queue. "test-author" (#931,
# #1141) is structurally identical — it commits only
# `tests/acceptance/ms-NN/**` and needs a `skipped` test verdict — but was
# never added when mock-author landed, so every per-issue JIT acceptance
# slice silently stalled before review/merge with no error (confirmed live,
# #1141). "epic-decompose" (#3132) is also structurally identical — it opens
# a real PR (the first slice's implementation) that must reach review/merge
# like any other work — but unlike "work" its ``issue_number`` is the
# epic/tracking issue itself, never something that PR resolves (see
# CLOSES_ISSUE_TYPES below). Keep this set — not a bare string check — as
# the single source of truth so a future work-like type only needs to be
# added here.
WORK_LIKE_TYPES: frozenset[str] = frozenset({"work", "mock-author", "test-author", "epic-decompose"})

# #3132: the dispatch type for handing an epic/tracking issue to a worker for
# IN-PICKUP decomposition — file every child issue, queue the first batch
# (see docstring on ``coord.dispatch.epic_decompose_briefing``), implement
# only the first slice, and leave the epic open (its checklist, not this
# PR, is what closes it). Named here — not just inlined as a string literal
# — so every membership check below (``WORK_LIKE_TYPES``, deliberately NOT
# ``CLOSES_ISSUE_TYPES``) and every other module that dispatches or guards
# this type (``coord.dispatch``, ``coord.drive``, ``coord.drive_queue``,
# ``coord.agent.WRITE_CAPABLE_SPEC_TYPES``) reference the exact same string.
EPIC_DECOMPOSE_TYPE = "epic-decompose"

# #1175: subset of WORK_LIKE_TYPES whose entire job is writing under a
# repo's sealed acceptance paths (docs/ORACLE_LOOP.md — today just
# `tests/acceptance/`). `coord.review`'s oracle-tamper rule normally treats
# ANY diff touching a sealed path as a mandatory `request-changes` — correct
# for a `type="work"` PR (a worker must never edit the suite it's graded
# against) but a guaranteed false positive for these types, since authoring
# `tests/acceptance/ms-NN/**` (contract.md + mocks for "mock-author", the
# acceptance slice itself for "test-author") *is* the assignment. For these
# types the rule inverts: the violation is touching anything OUTSIDE the
# sealed path, not touching it. Keep this as a set here (not a bare string
# check in coord/review.py) so a future sealed-path-authoring type only
# needs to be added in one place.
SEALED_PATH_AUTHOR_TYPES: frozenset[str] = frozenset({"test-author", "mock-author"})

# #2555: filename of the shared sealed-acceptance manifest a
# `type="conflict-fix"` dispatch is authorized to edit additively for a
# SEALED_PATH_AUTHOR_TYPES branch — every milestone's
# `tests/acceptance/ms-NN/manifest.yml`. `coord.conflict_fix`'s sealed-author
# dispatch branch and `coord.notify`'s stalled-pipeline confinement check
# both key off this exact name, kept here as a single shared constant so they
# can't drift.
#
# #2543: as of the per-issue manifest-fragment restructure, this file no
# longer carries the routine per-issue `issues:`/`expected_red:` traffic
# that used to make it a two-slice collision point — that now lives in
# `tests/acceptance/ms-NN/manifest.d/<issue>.(yml|json)`, one file per issue,
# which two different issues' slices can never textually conflict on (see
# `coord.acceptance.MANIFEST_FRAGMENTS_DIRNAME`). This file is left as a
# single shared manifest by choice, not oversight — it now holds only rare,
# milestone-level, usually-hand-edited blocks (`gate_a:`, `exempt:`).
# `coord.conflict_fix._is_sealed_manifest_path` recognizes fragment paths
# too, for the legacy shape and the same-issue-retry edge case.
SEALED_MANIFEST_FILENAME = "manifest.yml"

# #1077: subset of WORK_LIKE_TYPES whose ``issue_number`` is the issue the PR
# actually *resolves* — i.e. merging it should auto-close that issue. "work"
# qualifies. "mock-author" (Gate A) is WORK_LIKE (it flows through the same
# Work → Test → Review → Merge pipeline) but its ``issue_number`` is the
# *milestone's tracking/epic issue* (see ``coord/mock_author.py``), not
# something the contract PR resolves — merging it must NOT close that issue,
# or the epic reads as "done" while its real sub-issues are still open/
# untouched (claude-coordinator#1041 got closed this way). This is the single
# source of truth for both the PR-body "Closes #N" vs "Refs #N" keyword
# choice (``coord/review.py``, ``coord/merge_queue.py``'s ``_briefing_body``)
# and the deterministic post-merge ``close_issue`` call
# (``coord/merge_queue.py``'s ``process``). "test-author" (#1141) deliberately
# stays OUT of this set too — its ``issue_number`` is likewise always the
# milestone's tracking issue (see ``for_issue_number`` below for the actual
# per-slice issue), never something the contract/fixture PR resolves.
# Verified against confirmed-live behaviour (PR #1139 correctly used
# "Refs #1117"), not merely assumed.
#
# #3132: "epic-decompose" stays OUT of this set for the identical reason —
# its ``issue_number`` IS the epic/tracking issue by design (that's the
# entire point of the type: hand the epic itself to a worker for in-pickup
# decomposition), and closing it the moment the first slice merges is
# precisely the bug this exclusion prevents (the epic would read "done"
# while every remaining child issue sits unfiled — the same shape
# claude-coordinator#1041 hit for "work"). See
# ``coord.dispatch.enforce_epic_dispatch_guard`` for the dispatch-time half
# of this guarantee.
CLOSES_ISSUE_TYPES: frozenset[str] = frozenset({"work"})

# #3502: the three values a worker (or reviewer) may self-report via the
# `ISSUE_RESOLUTION:` marker, parsed like `SMOKE_TESTS:`/`REVIEW_VERDICT:`
# from the final message:
#
#   * "resolved"      — this PR fully resolves the issue (the default, and
#                        today's unconditional behaviour, when the marker
#                        is absent/malformed).
#   * "partial"       — this PR makes progress but the issue's own problem
#                        is NOT fixed yet (e.g. the root cause lives in a
#                        dependency and only HALF the fix landed here).
#   * "investigation" — this PR is investigation-only (no production
#                        change, or only one hypothesis ruled out) — the
#                        issue is exactly as unresolved as before it merged.
#
# Ranked so :func:`effective_issue_resolution` can pick "the more cautious
# of two opinions" with a plain `max()` — higher rank means LESS resolved.
ISSUE_RESOLUTION_VALUES: frozenset[str] = frozenset(
    {"resolved", "partial", "investigation"}
)
_ISSUE_RESOLUTION_RANK: dict[str, int] = {
    "resolved": 0,
    "partial": 1,
    "investigation": 2,
}
DEFAULT_ISSUE_RESOLUTION = "resolved"


@dataclass(frozen=True)
class IssueResolution:
    """One self-reported `ISSUE_RESOLUTION:` judgment (#3502).

    ``value`` is always one of :data:`ISSUE_RESOLUTION_VALUES` — never the
    raw, possibly-malformed marker text. ``reason`` is the free-text
    remainder after the value (e.g. "the quadraui issue was only drafted,
    not filed"), empty when the marker carried none or wasn't present at
    all.

    ``explicit`` (#3966) is the presence bit: ``True`` only when
    :func:`parse_issue_resolution` actually matched a real marker in the
    source text, ``False`` for the default it returns when none was found
    (or the text was empty/``None``). Without this bit, a round that
    states nothing and a round that explicitly writes
    ``ISSUE_RESOLUTION: resolved`` are the same value and indistinguishable
    — which is exactly what let a multi-round fold (#3966's
    `coord.merge_queue._issue_resolution_for_entry`) never clear a prior
    `partial`/`investigation`, even when a later, independent reviewer
    deliberately restated `resolved`. Callers that fold multiple rounds
    together use this bit to tell "silent" (carry the prior value forward)
    apart from "stated" (let it win the tie); callers combining a single
    worker/reviewer pair (:func:`effective_issue_resolution`) do not need
    it — "never the reverse" there is unconditional regardless of how the
    reviewer's value was produced.
    """

    value: str = DEFAULT_ISSUE_RESOLUTION
    reason: str = ""
    explicit: bool = False


# Mirrors `SMOKE_TESTS:`/`REVIEW_VERDICT:`'s tolerance for trailing
# Markdown decoration and picks the LAST occurrence in the text (a worker
# that redoes its final summary after further edits should win). The
# reason is everything after the value on the same line, with a leading
# separator (em/en-dash, hyphen, or colon) stripped so both
# "ISSUE_RESOLUTION: partial — foo" and "ISSUE_RESOLUTION: partial: foo"
# read the same remainder.
#
# #3915: anchored to the START of a line (`re.MULTILINE`'s `^`), with only
# leading whitespace and markdown emphasis/blockquote/backtick/list/heading
# decoration allowed before the literal marker — so prose that merely
# *mentions* the marker mid-sentence (e.g. "...whose merge carried
# ISSUE_RESOLUTION: partial drives the real...") never counts as a claim.
# A real marker still starts the line it's on, optionally after
# `>`/`*`/`_`/`#`/`+`/`-`/backtick decoration — #3928 widened the prefix to
# `#`/`+`/`-` so a Markdown list item ("- ISSUE_RESOLUTION: …") or heading
# ("## ISSUE_RESOLUTION: …") parses exactly like a `*` bullet already did;
# before that, those two prefixes fell through to the "no match" default
# ("resolved") instead of being read as the claim they are. The same
# decoration is also tolerated between the colon and the value
# (`**ISSUE_RESOLUTION:** partial`, where the bold closes right after the
# colon) — same reasoning as `_MD` in `coord/review.py`'s `REVIEW_VERDICT:`
# parser.
#
# #3928: a backtick immediately before the marker is ALSO how prose quotes
# the literal marker text (e.g. a review comment's "`ISSUE_RESOLUTION:
# partial`. This matches exactly what review expected.") — accepting that
# backtick unconditionally as mere decoration (as #3915 did) let a quoted
# example masquerade as a real claim, which is exactly what made #3915
# itself merge as "partial". `prefix`/`mid`/`reason` are captured as named
# groups so :func:`parse_issue_resolution` can tell "real marker" apart
# from "quoted mention" after the fact: a backtick in `prefix` that is
# closed by another backtick later on the same line (anywhere in `mid` or
# `reason`) means the whole marker sits inside an inline code span —
# i.e. is quoted, not claimed — regardless of what precedes that opening
# backtick.
_ISSUE_RESOLUTION_RE = re.compile(
    r"^(?P<prefix>[ \t>*_#+`-]*)ISSUE_RESOLUTION:"
    r"(?P<mid>[ \t*_`]*)(?P<value>resolved|partial|investigation)\b"
    r"[ \t]*(?P<reason>.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_ISSUE_RESOLUTION_REASON_SEP_RE = re.compile(r"^[\s*_`:—–-]+")
# #3915: a reason left over after stripping the separator may still be
# nothing but trailing punctuation/decoration (e.g. a quoting sentence's
# closing "`." or "**"), which should read as "no reason" rather than a
# dangling fragment.
_ISSUE_RESOLUTION_REASON_EMPTY_RE = re.compile(r"^[\s*_`.,:;!?—–-]*$")


def is_blank_issue_resolution_reason(reason: str | None) -> bool:
    """True when *reason* carries nothing but whitespace/markdown punctuation
    (#3915) — the same test :func:`parse_issue_resolution` applies to its own
    extracted reason, exposed so callers building a "What remains:"-style
    message from an :class:`IssueResolution` (however it was constructed,
    not only via :func:`parse_issue_resolution`) can fall back to generic
    wording instead of printing a dangling fragment.
    """
    return not reason or bool(_ISSUE_RESOLUTION_REASON_EMPTY_RE.match(reason))


def parse_issue_resolution(text: str | None) -> IssueResolution:
    """Extract the last `ISSUE_RESOLUTION:` marker from *text*, or the
    "resolved" default when absent — or malformed, e.g. an unrecognized
    value, which this regex simply never matches (#3502 acceptance:
    absent/malformed both read as "resolved", today's unconditional
    behaviour, never a crash and never a silently-invented new value).

    Walks matches from the last line backwards, same "last occurrence
    wins" precedent as before, but skips any match whose marker sits
    inside a backtick-quoted code span on its own line (#3928) — those are
    quotations of the marker text, not claims. A real, unquoted marker
    earlier in the text still wins once every later quoted mention has
    been skipped, rather than falling all the way back to the default.

    The returned :class:`IssueResolution`'s ``explicit`` bit (#3966) is
    ``True`` only on the "found a real marker" return below — the
    absent/malformed default always comes back with ``explicit=False``,
    so a caller folding several of these together can tell a genuine
    `ISSUE_RESOLUTION: resolved` apart from a line that was never written.
    """
    if not text:
        return IssueResolution()
    for match in reversed(list(_ISSUE_RESOLUTION_RE.finditer(text))):
        prefix = match.group("prefix")
        rest_of_line = match.group("mid") + match.group("reason")
        if "`" in prefix and "`" in rest_of_line:
            continue  # quoted mention, not a claim — keep looking.
        value = match.group("value").lower()
        reason = _ISSUE_RESOLUTION_REASON_SEP_RE.sub(
            "", match.group("reason").strip()
        ).strip()
        if is_blank_issue_resolution_reason(reason):
            reason = ""
        return IssueResolution(value=value, reason=reason, explicit=True)
    return IssueResolution()


def effective_issue_resolution(
    worker: IssueResolution, reviewer: IssueResolution | None
) -> IssueResolution:
    """Combine a worker's and (optionally) a reviewer's `IssueResolution`
    into the single verdict the merge gate acts on (#3502).

    The more cautious of the two wins — a reviewer's "partial" overrides a
    worker's "resolved", but a reviewer can never downgrade a worker's
    "partial"/"investigation" back down to "resolved" ("never the
    reverse", per the issue). Ties prefer the reviewer's own wording (the
    independent, later-arriving opinion) when both flagged the same
    non-default rank; the worker's is used otherwise.
    """
    if reviewer is None:
        return worker
    worker_rank = _ISSUE_RESOLUTION_RANK.get(worker.value, 0)
    reviewer_rank = _ISSUE_RESOLUTION_RANK.get(reviewer.value, 0)
    if reviewer_rank >= worker_rank and reviewer_rank > 0:
        return reviewer
    if worker_rank > reviewer_rank:
        return worker
    return worker


# #1142: the assignment `type` `coord pr` gives its PR-opening helper session
# when the *original* assignment it's opening a PR for is NOT itself in
# ``CLOSES_ISSUE_TYPES`` (e.g. "test-author"/"mock-author", whose
# ``issue_number`` is the milestone's tracking issue, not something this PR
# resolves — see ``CLOSES_ISSUE_TYPES`` above). Before #1142, `coord pr`
# unconditionally dispatched its helper with the default `type="work"`,
# which made ``coord.stage_projection.merge_stage_status_for``'s #775
# fallback (and ``issue_has_any_approved_review``) mistake a merged
# PR-helper for the *tracking issue's own* merged work, showing an open epic
# as "Done". Giving the helper this distinct type keeps it out of both
# ``WORK_LIKE_TYPES`` and ``CLOSES_ISSUE_TYPES`` (and therefore out of every
# heuristic keyed on either) while still being dispatched exactly like a
# normal "work" session otherwise — see ``coord.agent.WRITE_CAPABLE_SPEC_TYPES``,
# which must also list it since it mutates GitHub via `gh pr create`.
PR_HELPER_TYPE = "pr-helper"

# #2966: "only the coordinator writes docs" (this repo's CLAUDE.md says so
# for every worker) was text-only enforcement — `Repo.coordinator_only_files`
# is the config key that was clearly designed to seed a work dispatch's
# `files_forbidden` with the repo's shared docs (see `coord.dispatch.dispatch`
# lines around #587), but it was set by ZERO of the fleet's 10 repos, so
# `files_forbidden` started empty for every work dispatch and only ever
# gained sealed acceptance paths (#944), never a doc. Two workers in the same
# repo consequently rewrote the same CLAUDE.md section in the same week,
# producing a semantic (prose) merge conflict that stalled a five-issue
# cross-repo chain for ~98 ticks until an operator intervened.
#
# Mirror the #944 sealed-paths fix for the same class of problem: don't
# depend on every operator remembering to configure this per repo. A repo's
# own rulebook is auto-forbidden unconditionally — `coordinator_owned_docs()`
# below UNIONS this default in regardless of what `coordinator_only_files`
# says, the same way sealed acceptance paths are auto-added regardless of
# `coordinator_only_files` (`coord.dispatch.dispatch`'s #944 comment).
COORDINATOR_OWNED_DOC_DEFAULTS: tuple[str, ...] = ("CLAUDE.md",)


def coordinator_owned_docs(repo: "Repo | None") -> list[str]:
    """Coordinator-only doc paths for *repo* (#2966).

    Returns :data:`COORDINATOR_OWNED_DOC_DEFAULTS` UNIONED with *repo*'s own
    ``coordinator_only_files`` (if any), deduped and order-preserving
    (defaults first). Callers use this instead of reading
    ``repo.coordinator_only_files`` directly so the fleet-wide default keeps
    applying even for the common case — today, every repo — where
    ``coordinator_only_files`` is unset.

    #1388-style fail-open: some ``Repo``-shaped stand-ins (a
    wire-reconstructed object, or a stale install predating this field)
    don't carry ``coordinator_only_files`` at all — ``getattr`` with a
    default treats that the same as "unset" rather than raising, matching
    how ``dispatch_review`` already tolerates a stand-in missing
    ``develop_branch``.
    """
    result: list[str] = list(COORDINATOR_OWNED_DOC_DEFAULTS)
    if repo is not None:
        for f in getattr(repo, "coordinator_only_files", None) or []:
            if f not in result:
                result.append(f)
    return result


def path_is_sealed_entry(path: str, sealed: str) -> bool:
    """Does *path* fall under the sealed/coordinator-owned entry *sealed*?

    The ONE matching rule for "is this path covered by that declared
    prefix/file" — shared by :func:`coord.review`'s sealed-acceptance-path
    check (``test-author``/``mock-author`` tamper detection, #944/#1552) and
    :func:`coordinator_doc_overlap` below (#2966/#4008), so the two can never
    drift onto different answers for the same path (#4008's "one question,
    one answer" requirement). ``coord.review`` imports this directly as its
    own ``_path_is_sealed`` rather than keeping a second copy.

    An entry ending in ``/`` (``tests/acceptance/``) is a directory prefix —
    everything beneath it matches. Anything else names exactly one FILE
    (``CLAUDE.md``, ``tui/tests/acceptance.rs``) and must match exactly: a
    bare ``startswith`` would also swallow ``CLAUDE.md.bak``.
    """
    if sealed.endswith("/"):
        return path.startswith(sealed)
    return path == sealed


def coordinator_doc_overlap(
    paths: Iterable[str], coordinator_doc_paths: Iterable[str],
) -> list[str]:
    """Entries of *coordinator_doc_paths* that any of *paths* falls under.

    (#4008) The shared predicate for "would ``coord.review``'s mandatory
    COORDINATOR-OWNED DOC EDITED gate reject a diff touching this path?" —
    used both by that gate itself (``coord.review._coordinator_doc_
    violation_lines``, fed paths parsed out of a real diff) and by callers
    that only ever see a declared path string, never a diff:
    ``coord.commands.drive_queue``'s enqueue-time warning and
    ``coord.dispatch``'s Work-briefing do-not-touch split. One function
    answering the question for both sides means an edit to the matching rule
    can't update one copy and silently leave the other stale.
    """
    touched: list[str] = []
    paths = list(paths)
    for doc in coordinator_doc_paths:
        if any(path_is_sealed_entry(p, doc) for p in paths):
            touched.append(doc)
    return touched


def trust_issue_closed_for(assignment_type: str | None) -> bool:
    """Whether :func:`coord.github_ops.work_is_terminal` may trust
    ``issue_is_closed`` for a row of *assignment_type* (#2639).

    ``False`` for any :data:`WORK_LIKE_TYPES` member whose ``issue_number``
    is NOT its own deliverable — i.e. everything in ``WORK_LIKE_TYPES -
    CLOSES_ISSUE_TYPES`` (``test-author``/``mock-author``, whose
    ``issue_number`` is always the milestone's *tracking* issue — the
    per-slice issue lives in ``for_issue_number``; and, since #3132,
    ``epic-decompose``, whose ``issue_number`` is the epic itself, deliberately
    never closed by its own merge — see :data:`CLOSES_ISSUE_TYPES`). A
    tracking/epic issue can stay open (or closed) for reasons with nothing to
    do with THIS row's own landed-ness, so trusting ``issue_is_closed`` here
    would report every such row "terminal" — or never terminal — regardless
    of whether this row's own branch ever landed.

    ``True`` for everything else, including :data:`CLOSES_ISSUE_TYPES`
    (``work``, whose ``issue_number`` genuinely is its own deliverable — the
    #522 flood guard requires this), any assignment type outside
    :data:`WORK_LIKE_TYPES` entirely (``review``, ``smoke``, ...), and
    interactive ``--merge-of`` sessions (``type="conflict-fix"`` with no
    tracking-issue semantics) — matching the pre-#3132 behaviour for every
    type that existed before it. Derived from ``CLOSES_ISSUE_TYPES``
    membership (rather than re-deriving ``type not in
    SEALED_PATH_AUTHOR_TYPES`` at each call site, which silently assumed
    ``WORK_LIKE_TYPES - SEALED_PATH_AUTHOR_TYPES == CLOSES_ISSUE_TYPES`` — an
    invariant #3132 broke by adding a third WORK_LIKE_TYPES member that is
    neither sealed-path-authoring nor closes-issue) so a future work-like
    type only needs to pick a side of ``CLOSES_ISSUE_TYPES``, never touch
    this function.

    Every call site that can process a :data:`WORK_LIKE_TYPES` row (or an
    interactive merge session) should pass
    ``trust_issue_closed=trust_issue_closed_for(row.type)`` to
    :func:`coord.github_ops.work_is_terminal` rather than relying on that
    kwarg's ``True`` default.
    """
    if assignment_type in WORK_LIKE_TYPES:
        return assignment_type in CLOSES_ISSUE_TYPES
    return True

# #685: the per-issue Test-stage POLICY labels, and the one pure function that
# reads them. ``test-mode:auto`` → the headless Test stage auto-dispatches
# (`coord.smoke.dispatch_pending_smoke`); ``test-mode:smoke`` → it deliberately
# does NOT, because the Test stage for that issue is human-attended (the TUI
# offers an interactive smoke agent instead); no label → back-compat, respect
# ``smoke_tests.auto_queue``.
#
# #2024: this used to be an inline pair of `in labels` checks inside
# ``coord.state._get_issue_test_mode_local`` and nowhere else, because only the
# dispatcher ever asked. The DRIVER has to ask too — a `test-mode:smoke` issue
# is precisely the shape where a completed fix round's Test stage will never be
# dispatched by anything automatic (``coord.dead_end`` shape 3), and a driver
# that can't see the policy counts "no state change" against a transition that
# is never coming (vimcode#635: 25 min, then 160 min, on one issue). Hoisted
# here — import-light, no DB — so the dispatcher's reading and the driver's
# reading are the same three lines and cannot drift.
TEST_MODE_AUTO_LABEL = "test-mode:auto"
TEST_MODE_SMOKE_LABEL = "test-mode:smoke"


def test_mode_from_labels(labels) -> str | None:
    """``"auto"`` / ``"smoke"`` / ``None`` for an issue's GitHub *labels*.

    ``auto`` wins when both are present (an explicit opt-in to the headless
    path beats the human-attended default), matching the original
    ``_get_issue_test_mode_local`` ordering exactly. Tolerates ``None`` and
    any non-list input by returning ``None`` — every caller here fails OPEN
    onto "no policy set", never onto a policy nobody asked for.
    """
    if not labels:
        return None
    try:
        names = list(labels)
    except TypeError:
        return None
    if TEST_MODE_AUTO_LABEL in names:
        return "auto"
    if TEST_MODE_SMOKE_LABEL in names:
        return "smoke"
    return None


# #2188: the per-issue DELIVERABLE policy label — mirrors `TEST_MODE_*_LABEL`'s
# shape (cheapest fit, no body parsing). An issue whose deliverable is a
# written artifact (a diagnosis, an audit, a spike/investigation writeup)
# rather than a diff cannot succeed in the default pipeline: a worker that
# does exactly what was asked ends with 0 commits by design, which the reap
# otherwise reads as the #448 "worker did nothing" ADVISORY and `coord drive`
# gives up on — discarding the whole deliverable (#2188's own worked example,
# #2132, lost $1.65 of correct, on-topic analysis this way). Labelling the
# issue `deliverable:analysis` inverts that reading: a clean exit with 0
# commits is `coord.agent.AgentServer._reap`'s SUCCESS condition for this
# issue, not its anomaly — see `_ZERO_COMMIT_TYPES`/`AgentAssignment.
# analysis_deliverable` in coord/agent.py and the `decide()` short-circuit in
# coord/drive.py that skips Test/Review/Merge for it.
DELIVERABLE_ANALYSIS_LABEL = "deliverable:analysis"


# #2234: the machine-readable tag `coord.drive.decide` embeds in its
# `_die()` message when a work row reaps as `coord.agent.
# REFUSED_POLICY` — a worker that exited cleanly (exit_code==0), pushed 0
# commits, and whose OWN final message cited a standing repo-rule
# prohibition as the reason it stopped (`coord.agent._looks_like_policy_
# refusal`; the #2195 shape: "only the coordinator writes docs"). That is a
# PERMANENT property of the issue, not a property of the attempt — nothing
# about waiting and relaunching changes a standing rule — so it must never
# be treated as a transient death.
#
# Text-marker matching (not a dedicated exit code) mirrors `coord.gate_a.
# park_marker`/`is_gate_a_refusal_reason` (#2063): `coord/drive_queue.py`'s
# `_reconcile_running` recognises this straight out of the drive's own
# `drive_exited` audit summary (`own_reason`), independent of the run's exit
# code, and routes it to `STATE_PARKED` rather than burning one of the
# queue's two launch attempts rediscovering a rule that cannot change
# on retry (#1844's same principle, applied post-dispatch) — and rather than
# `STATE_BLOCKED`, which nothing re-evaluates and reads, at a glance, exactly
# like a genuine crash (the whole complaint #2234 exists to fix). Hoisted
# here — import-light, no DB — so `coord/drive.py` (which writes the marker)
# and `coord/drive_queue.py` (which reads it back, on every subsequent tick
# too — see its parked-entry pre-pass) share one literal string.
POLICY_REFUSAL_MARKER = "[refused-by-policy #2234]"


def is_policy_refusal_reason(text: str | None) -> bool:
    """Whether *text* is a #2234 policy-refusal park reason.

    Unlike a Gate-A park (#2063), a policy refusal has no external verdict
    that can arrive and clear it — the rule it names is standing, not
    pending — so nothing auto-resumes an entry parked for this reason (see
    the pre-pass in `coord.drive_queue.plan_tick`, which checks this
    predicate and deliberately leaves the entry alone rather than falling
    through to the CI-park "resume" default). An operator clears it the same
    way they clear a `blocked` entry: do the coordinator-side work (or
    re-scope the issue), then `coord drive-queue remove`.
    """
    return bool(text) and POLICY_REFUSAL_MARKER in text


# #3164: the machine-readable tag `coord.drive.decide` embeds in its
# `_die()` message when a work row reaps as `coord.agent.REFUSED_PREMISE` —
# the SIBLING shape to `POLICY_REFUSAL_MARKER` immediately above, for a
# worker that exited cleanly (exit_code==0), pushed 0 commits, and whose OWN
# final message shows it investigated the issue and found its stated premise
# false or its prerequisite unmet (`coord.worker_events.
# classify_zero_commit_refusal`; the quadraui#812 shape: an issue claiming a
# dependency was met when the worker's own count showed it was ~8% met). No
# repo rule was involved — nothing about WHO may do the work is wrong, only
# WHETHER there is anything correct to build yet — so the correct operator
# remedy is different in kind from a policy refusal's: retargeting the
# issue's title cannot make a missing prerequisite exist, so #2871's
# "rewrite the title, the next drive dispatches fresh work" story does not
# apply here. The right fix is to re-scope or close the issue and audit its
# dependents' `after=` edges, since whatever they were waiting on is not
# landing on the timescale they assumed.
#
# Text-marker matching (not a dedicated exit code), same rationale as
# `POLICY_REFUSAL_MARKER`: `coord/drive_queue.py`'s `_reconcile_running`
# recognises this straight out of the drive's own `drive_exited` audit
# summary (`own_reason`) and routes it to `STATE_PARKED` — no attempt spent
# rediscovering a premise that hasn't changed — with remediation text that
# does NOT mention a title retarget.
PREMISE_REFUSAL_MARKER = "[refused-by-premise #3164]"


def is_premise_refusal_reason(text: str | None) -> bool:
    """Whether *text* is a #3164 premise-refusal park reason.

    Like a policy refusal (`is_policy_refusal_reason`), a premise refusal has
    no external verdict that can arrive and clear it on its own — the
    prerequisite it names does not exist yet, and nothing on the board
    signals when that changes — so nothing auto-resumes an entry parked for
    this reason. An operator clears it by re-scoping or closing the issue
    (never by retargeting the title alone — see the module comment above),
    auditing its dependents' `after=` edges, and — #3339: this is the piece
    that actually unblocks dispatch, `drive-queue remove` alone does NOT —
    running `coord drive-queue clear-refusal <repo> <issue> --reason "..."`
    to assert the premise has been rechecked, then `coord drive-queue
    remove` + `add` for a fresh queue row.
    """
    return bool(text) and PREMISE_REFUSAL_MARKER in text


# #3931: the machine-readable tag `coord.drive.decide` embeds in its `_die()`
# message when a work row reaps as `coord.agent.NEEDS_DECOMPOSITION` — a
# THIRD permanent, zero-attempt-spent shape alongside `POLICY_REFUSAL_MARKER`
# and `PREMISE_REFUSAL_MARKER` above. The worker exited cleanly, pushed 0
# commits, and concluded the issue itself is too large for one leg (its own
# `WORK_OUTCOME: needs-decomposition` marker, or an `ISSUE_RESOLUTION:
# investigation` 0-commit exit with no other marker — see
# `coord.worker_events.classify_zero_commit_outcome`). Unlike a premise
# refusal, there is no missing prerequisite to wait on and no repo rule to
# retarget past — the remedy is epic decomposition by the coordinator, which
# cannot happen on a retry of the SAME issue, so relaunching would just
# reproduce the identical split proposal (#3922's incident: three legs, same
# proposal, ~$0.90 for nothing).
#
# Text-marker matching (not a dedicated exit code), same rationale as
# `POLICY_REFUSAL_MARKER`/`PREMISE_REFUSAL_MARKER`: `coord/drive_queue.py`'s
# `_reconcile_running` recognises this straight out of the drive's own
# `drive_exited` audit summary (`own_reason`) and routes it to
# `STATE_PARKED` — no attempt spent re-proposing the same split.
NEEDS_DECOMPOSITION_MARKER = "[needs-decomposition #3931]"


def is_needs_decomposition_reason(text: str | None) -> bool:
    """Whether *text* is a #3931 needs-decomposition park reason.

    Like a policy or premise refusal (`is_policy_refusal_reason`/
    `is_premise_refusal_reason`), this has no external verdict that can
    arrive and clear it on its own — the issue needs decomposing, and
    nothing on the board signals when that has happened — so nothing
    auto-resumes an entry parked for this reason. An operator clears it by
    decomposing the issue into the proposed sub-issues (posted to the issue
    by the coordinator — see `coord.notify.post_transition`'s
    `EVENT_NEEDS_DECOMPOSITION` arm) and closing or re-scoping this one, then
    `coord drive-queue remove` + `add` for a fresh queue row on whatever
    replaces it.
    """
    return bool(text) and NEEDS_DECOMPOSITION_MARKER in text


# #3977: the machine-readable tag `coord.upstream_gaps._park_queue_row`
# embeds in a downstream drive-queue row's `last_reason` when it parks the
# row directly — no upstream issue, no `after=` edge: a symbol confirmed on
# the upstream default branch (unreleased, not missing) or a dedup match
# that closed within the recent-close window. Same SIBLING shape as
# `POLICY_REFUSAL_MARKER`/`PREMISE_REFUSAL_MARKER`/`NEEDS_DECOMPOSITION_
# MARKER` above: nothing on the board signals a release landing or a
# coordinator's confirmation, so there is no external verdict to poll for.
#
# Text-marker matching (not a dedicated exit code), same rationale as the
# three markers above: `coord/drive_queue.py`'s parked pre-pass recognises
# this straight out of the row's own `last_reason` and leaves the row
# parked rather than falling through to the CI-park "resume" default, which
# would otherwise flip it back to `waiting` on the very next tick and
# relaunch a worker straight into re-emitting the identical marker.
UPSTREAM_GAP_PARK_MARKER = "[parked-on-upstream-gap #3977]"


def is_upstream_gap_park_reason(text: str | None) -> bool:
    """Whether *text* is a #3977 upstream-gap park reason.

    Like a policy/premise refusal or a needs-decomposition park, this has
    no external verdict that can arrive and clear it on its own — a
    release landing, or a coordinator confirming a dedup/unverified gap,
    leaves no trace on the board that this module (or anything else) polls
    for — so nothing auto-resumes an entry parked for this reason. An
    operator clears it by hand once the release lands / the pin is bumped,
    or once the gap is confirmed, the same way they clear a `blocked` entry
    (`coord drive-queue remove` + `add` for a fresh row).
    """
    return bool(text) and UPSTREAM_GAP_PARK_MARKER in text


# #4284 (slice 4, #4288): the machine-readable tag `coord/drive.py`'s
# `_decide_review` embeds in its `_die()` message when a native-visible
# drive's ONLY open review finding is #4287's mechanical "native evidence
# missing" verdict (`coord.review.is_native_evidence_missing_mechanical_
# verdict`) and `coord.dispatch.route_native_evidence_host` found no
# capability-matched machine available for ANY known native backend right
# now — the #37/#39 shape #4284 reports: a worker sandbox has no display,
# so every fix round only reproduces the identical mechanical verdict, and
# merging the diff without ever looking at the native window is the defect
# the whole epic exists to close.
#
# SAME SIBLING shape as `POLICY_REFUSAL_MARKER`/`PREMISE_REFUSAL_MARKER`/
# `NEEDS_DECOMPOSITION_MARKER`/`UPSTREAM_GAP_PARK_MARKER` above: no external
# verdict can arrive and clear this on its own — a paused/cordoned/absent
# native-capable machine does not start existing on a timer — so
# `coord/drive_queue.py`'s parked pre-pass recognises this marker and leaves
# the entry parked rather than falling through to the CI-park "resume"
# default, which would otherwise relaunch a worker straight into
# re-emitting the identical mechanical verdict.
NATIVE_EVIDENCE_PARK_MARKER = "[parked-needs-native-evidence #4284]"


def is_native_evidence_park_reason(text: str | None) -> bool:
    """Whether *text* is a #4284 needs-native-evidence park reason.

    An operator clears it by adding or un-pausing a capability-matched
    machine (or dispatching the capture by hand and posting the
    ``coord:event=native_evidence`` comment themselves), then `coord
    drive-queue remove` + `add` for a fresh queue row — the same two-step
    every other permanent park above requires.
    """
    return bool(text) and NATIVE_EVIDENCE_PARK_MARKER in text


# #2850: the machine-readable tag `coord.drive.decide` embeds in its
# `_succeed()` message when the "terminal: merged" branch's own LIVE check
# (`MergeVerifier.verify_merged`) confirms the issue has genuinely landed —
# not merely that the board's cached `merge_status` claims so.
#
# Text-marker matching (not a dedicated exit code) mirrors
# `POLICY_REFUSAL_MARKER` immediately above: `EXIT_OK` is shared by every
# clean drive exit — this one, a `deliverable:analysis` 0-commit stop, and a
# `--no-merge` "review approved, stopping here" — so the exit code alone
# cannot distinguish "confirmed merged" from "stopped short of merging on
# purpose". `coord/drive_queue.py`'s `_reconcile_running` recognises this
# straight out of the drive's own `drive_exited` audit summary (`own_reason`)
# and marks the queue entry `done` instead of requeuing a launch that has
# nothing left to do — closing the #2850 failure mode: a drive that exits 0
# having MERGED got requeued and relaunched into dead air, with the bogus
# `running` row shadowing #2602's own live re-check for every dependent
# chained `--after` it.
MERGE_LANDED_MARKER = "[drive-merged #2850]"


def is_merge_landed_reason(text: str | None) -> bool:
    """Whether *text* is a #2850 confirmed-merge drive-exit reason."""
    return bool(text) and MERGE_LANDED_MARKER in text


# #4533: the machine-readable tag `coord.drive`'s RUN-action executor embeds
# in a `DriveError` message when a `coord fix` dispatch exhausted its
# bounded in-process retry budget against a TRANSIENT failure (an HTTP read
# timeout, a connection reset, or a 5xx) — never for a deterministic refusal
# (a 4xx, or a guard saying no), which exits at once with no retry and
# carries no such marker.
#
# `coord/drive_queue.py`'s `_retry_backoff_reason` recognises this straight
# out of the drive's own `drive_exited` audit summary (`own_reason`) and
# waives the #2273 retry-spacing window entirely for this row: the drive
# already spent its own bounded retry budget — and, before each retry,
# confirmed via a live board re-read that the dispatch had not actually
# landed — before giving up, so there is nothing left for more wall-clock
# spacing to buy. The repo's freed slot goes back to THIS row on the very
# next tick, ahead of any other row merely waiting its turn, rather than
# let a competing row win the race while this one serves out a spacing
# window it already earned past.
TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER = (
    "[drive-transient-dispatch-retry-exhausted #4533]"
)


def is_transient_dispatch_retry_exhausted_reason(text: str | None) -> bool:
    """Whether *text* is a #4533 transient-dispatch-retry-exhausted drive-exit
    reason — see :data:`TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER`.
    """
    return bool(text) and TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER in text


# #4233 (part 1 of #4220): the three turn shapes a workflow-mode Work leg's
# own orchestration can run. `implement` is the initial (or a later
# fix-round) worker turn producing/updating the diff; `review` is an
# adversarial-review turn judging that diff; `fix` is a turn responding to a
# `review` turn's findings. Exhaustive — `PhaseRecord.type` is never anything
# else.
PHASE_TYPE_IMPLEMENT = "implement"
PHASE_TYPE_REVIEW = "review"
PHASE_TYPE_FIX = "fix"
PHASE_TYPES = (PHASE_TYPE_IMPLEMENT, PHASE_TYPE_REVIEW, PHASE_TYPE_FIX)

# #4233: the three values `Assignment.mode`/`derive_leg_mode` can produce.
# `MODE_SINGLE` and `MODE_WORKFLOW` keep the #3681 spelling so every existing
# reader (`coord.gates`, the TUI, `coord.state.load_assignment_mode`'s own
# docstring) that already compares against the literal strings "single"/
# "workflow" keeps working unchanged; `MODE_WORKFLOW_DEGRADED` is the new
# third value this issue adds.
MODE_SINGLE = "single"
MODE_WORKFLOW = "workflow"
MODE_WORKFLOW_DEGRADED = "workflow-degraded"


@dataclass
class PhaseRecord:
    """One turn of a workflow-mode Work leg's own orchestration (#4233, part
    1 of #4220).

    The #4220 orchestrator (part 2 — not implemented here) appends one of
    these per phase it actually runs, via
    :func:`coord.state.record_workflow_phase`. ``cost_usd``/
    ``duration_seconds`` are THIS PHASE's own cost/wall-clock, not the leg's
    running total (``Assignment.cost_usd`` stays the leg-wide figure).
    ``verdict`` is populated only for ``type == PHASE_TYPE_REVIEW`` — the
    same ``"approve"``/``"request-changes"`` vocabulary as
    ``Assignment.review_verdict`` — and left ``None`` for ``implement``/
    ``fix`` phases, which have no verdict of their own.
    """

    type: str
    cost_usd: float | None = None
    duration_seconds: float | None = None
    verdict: str | None = None

    def to_dict(self) -> dict:
        """JSON-safe representation — the shape stored in
        ``assignments.phases_json`` and sent over the wire."""
        return {
            "type": self.type,
            "cost_usd": self.cost_usd,
            "duration_seconds": self.duration_seconds,
            "verdict": self.verdict,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PhaseRecord":
        """Inverse of :meth:`to_dict`. Tolerates extra/missing keys so a
        future field addition or an older row never raises here — unknown
        keys are dropped, missing ones fall back to the dataclass defaults."""
        return cls(
            type=d.get("type", ""),
            cost_usd=d.get("cost_usd"),
            duration_seconds=d.get("duration_seconds"),
            verdict=d.get("verdict"),
        )


def derive_leg_mode(
    phases: "Iterable[PhaseRecord | dict] | None",
    degraded_reason: str | None,
) -> str:
    """The #4233 replacement for #3681's label-only ``mode`` derivation —
    reads what actually ran instead of the opt-in label.

    * :data:`MODE_WORKFLOW` when *phases* contains at least one
      ``PHASE_TYPE_REVIEW`` record — the leg genuinely ran a review turn,
      regardless of what label the issue carried or whether a degraded
      reason was ALSO recorded earlier in the same run (a later successful
      review turn outweighs an earlier fallback).
    * :data:`MODE_WORKFLOW_DEGRADED` when there's no recorded review phase
      but *degraded_reason* is set — the leg was dispatched intending to run
      as a workflow but a phase dispatch fell back, recorded by
      :func:`coord.state.record_mode_degraded`.
    * :data:`MODE_SINGLE` otherwise — including every ordinary label-less
      Work leg and a freshly-dispatched (zero-phase, no fallback) leg, even
      one carrying ``coord:workflow``: the label alone is never enough.

    Accepts either :class:`PhaseRecord` instances or plain dicts (the
    decoded-JSON shape) in *phases* so callers reading straight off a DB row
    don't have to re-wrap each entry first.
    """
    for p in phases or ():
        ptype = p.type if isinstance(p, PhaseRecord) else p.get("type")
        if ptype == PHASE_TYPE_REVIEW:
            return MODE_WORKFLOW
    if degraded_reason:
        return MODE_WORKFLOW_DEGRADED
    return MODE_SINGLE


@dataclass
class Assignment:
    machine_name: str
    repo_name: str
    issue_number: int
    issue_title: str
    files_allowed: list[str] = field(default_factory=list)
    files_forbidden: list[str] = field(default_factory=list)
    briefing: str = ""
    assignment_id: str | None = None
    status: str = "pending"  # pending | running | done | failed | advisory | refused_policy | refused_premise | needs_decomposition
    branch: str | None = None
    pr_url: str | None = None
    dispatched_at: float | None = None
    finished_at: float | None = None
    smoke_test: str | None = None  # None | pass | fail
    smoke_test_reason: str | None = None
    # "work" (default), "review", "plan", "smoke", "conflict-fix", "audit",
    # or a handful of other human-attended flavours (troubleshoot, chat,
    # merge). Review assignments target an existing PR rather than
    # implementing a fresh issue. Plan assignments are read-only: the worker
    # analyses the codebase and outputs a structured plan without writing any
    # code. conflict-fix is dispatched when a merge fails with a mechanical
    # (non-semantic) conflict — the worker rebases, resolves obvious
    # additive merges, and force-pushes; the coordinator owns the retry.
    # audit (#885) is a read-only, human-attended milestone-outcome analyst —
    # dispatched via `--audit-of <epic_issue>`, never through the headless
    # Work → Test → Review → Merge pipeline.
    type: str = "work"
    review_target: str | None = None
    review_of_assignment_id: str | None = None
    unreachable_count: int = 0
    # Model tier the worker was dispatched with (e.g. "haiku", "sonnet",
    # "opus"). None means the worker used claude's default. Tracked on the
    # board so escalation in `coord fix` / `coord retry` / `coord resume-stuck`
    # can step up the ladder.
    model: str | None = None
    # Parsed structured plan from a plan-only worker (type="plan"). Stored as
    # a plain dict (the serialised form of WorkerPlan.to_dict()) so it round-
    # trips cleanly through JSON without a custom encoder.
    plan: dict | None = None
    # Review lifecycle state for type="work" assignments.
    # None  — not applicable (review/smoke/plan assignments, or pre-feature boards)
    # "pending"    — work done, review not yet dispatched
    # "dispatched" — review assignment is in flight
    # "done"       — review assignment completed
    review_state: str | None = None
    # #1627: human-readable reason `dispatch_review()` set on THIS assignment
    # the last time it returned ``None`` without dispatching a review — e.g.
    # "assignment is type 'smoke', not reviewable work" or "a work/fix
    # assignment is actively rewriting the branch for this issue". Transient:
    # set in-memory on every early-return guard so a caller in the same
    # process (the `coord review` CLI, chiefly) can report *why* nothing was
    # dispatched instead of guessing. Not read back out of storage by
    # `row_to_assignment` — it isn't meant to survive a reload, only the one
    # dispatch_review() call that produced it.
    review_dispatch_reason: str | None = None
    # Pipeline gate requirements — controls which approval steps are enforced.
    # Empty list means "use config.pipeline.default_gates".
    # Examples: ["review", "merge"], ["merge"], ["review", "smoke", "merge"]
    required_gates: list[str] = field(default_factory=list)
    # Auto-loop iteration counter. For the original work assignment this is 0.
    # Each fix worker dispatched by auto_loop increments this by 1. Used to
    # enforce pipeline.max_review_iterations and stop runaway loops.
    review_iteration: int = 0
    # Timestamp when review findings were successfully posted to GitHub (as a
    # PR review or issue comment).  None means findings have not been posted
    # yet — either the review is still running, the worker produced no
    # structured output, or notify never saw the completion event.
    review_posted_at: float | None = None
    # #200: human-driven Test gate verdict for type="work" assignments.
    # None | "passed" | "failed" | "skipped". Review auto-dispatch is gated on
    # this being passed/skipped (or no Test stage configured).
    # #1395: also "running" — a transient, non-verdict marker an unattended
    # driver (scripts/drive-issue.sh) sets while it runs the suite locally
    # (bypassing dispatch_smoke), so coord.stage_projection.test_stage_status_for
    # can show the Test box Active instead of indistinguishable-from-idle
    # Pending. Every gate that reads this field keys off the terminal
    # passed/skipped/failed values explicitly, so "running" fails closed
    # everywhere by construction — never add a bare `is not None` check here.
    test_state: str | None = None
    test_reason: str | None = None
    # #2687: human UAT (User Acceptance Test) verdict for type="work"
    # assignments on a repo with `Repo.uat_preview` configured — a deliberate
    # per-repo opt-in, unlike the Test gate above which every repo shares.
    # None | "passed" | "failed". Recorded via `coord uat <id> --passed|
    # --failed [--note TEXT]`, mirroring the Test gate's verdict shape (see
    # `coord.state.record_uat_verdict`). Gated by `coord.merge_queue.
    # requires_uat`/`evaluate_uat_verdict` — unlike the Test/Review gates,
    # this one carries no SHA/patch-id staleness tracking: it's a human's
    # judgment on the rendered preview, not a re-runnable measurement, so
    # there's nothing to mechanically re-verify against a moved SHA.
    uat_state: str | None = None
    uat_reason: str | None = None
    # #3188: WHO recorded uat_state/uat_reason -- "customer" (the portal's
    # preview sign-off, `preview.approved`/`preview.changes_requested` via
    # `coord.portal_sync._consume_preview_verdicts`) or "operator" (`coord
    # uat <id> --passed|--failed`, the only source before #3188 and still
    # the default an operator call records). None for rows predating this
    # column, treated identically to "operator" everywhere it's read.
    # Attribution only -- `coord.merge_queue.evaluate_uat_verdict` does not
    # read this field and does not need to: it is the exact same uat_state/
    # uat_reason `coord uat --passed` already wrote, so there remains
    # exactly one function answering "is UAT ok" regardless of who supplied
    # the verdict (#2096, "one question, one answer").
    uat_actor: str | None = None
    # #3188: the ONE verdict `uat_state`/`uat_reason`/`uat_actor` just
    # replaced, JSON-encoded (``{"state", "reason", "actor"}``) — set only
    # when `coord.state.record_uat_verdict` actually overrides a prior,
    # different verdict (a customer's `changes_requested` overwritten by a
    # later operator `--passed`, or the reverse). None when no override has
    # happened. Not a full history — the audit log is — just enough for a
    # caller displaying the current verdict to also show the one it
    # replaced, so an override can never read as if the earlier verdict
    # never existed.
    uat_prior: str | None = None
    # #1479: staleness anchor for a terminal (passed/skipped) Test-gate
    # verdict — captured once, best-effort, when the verdict is recorded
    # (``coord.state._record_test_verdict_local``). Mirrors the review gate's
    # ``review_head_sha``/``review_patch_id`` (#821/#1475) but adds a THIRD
    # value the review gate deliberately doesn't need: the merge base's own
    # HEAD SHA at test time. Review staleness is about what changed in the
    # branch; test staleness is also about what the branch was combined
    # with — a rebase onto a moved base can break tests without changing the
    # branch's own diff, so the merge gate (``coord.merge_queue.
    # has_smoke_verdict``) must re-verify even when the content is byte-
    # identical. All three are None for rows predating this feature or where
    # the anchor could not be captured (fails open — the staleness check is
    # skipped, matching #821/#1475's convention).
    test_head_sha: str | None = None
    test_patch_id: str | None = None
    test_base_sha: str | None = None
    # #1629 (H-2): the toolchain that produced this verdict — e.g.
    # "rustc 1.95.0" or "python 3.12.4, node 20.11.0" — captured (best-effort,
    # via coord.health.checks.toolchain) alongside a terminal test_state
    # write. Annotation only: no gate reads this field to block anything (see
    # coord.health.checks.toolchain.probe_toolchain_skew, the fleet-scope
    # check that judges skew — it is advisory, same as every other fleet
    # check). None for every row predating this feature or where the
    # producing toolchain could not be resolved — renders as "unknown", not
    # as a mismatch.
    test_toolchain: str | None = None
    # #3357: machine-readable provenance for `test_state` — was this write
    # actually BACKED by an observation (coord.confirm_test's out-of-band
    # re-run, #2464), or just carried forward from the worker's own claim?
    # None | "confirmed" | "unconfirmed" | "refuted" | "baseline_red" (see
    # coord.confirm_test.TEST_CONFIRMATION_VALUES for the exhaustive set).
    # Before this field, that distinction lived ONLY as English prose inside
    # `test_reason` — every consumer (the merge gate, `coord gates`, the
    # dashboard, the auto-loop) read the identical `test_state="passed"`
    # whether a real suite run backed it or nobody could even attempt one
    # (grocery-list#36: "test : passed" printed over a row whose own reason
    # said "NOTHING was learned about the branch"). `test_state` itself is
    # UNCHANGED by this field — #2464's fallback (record `passed` on an
    # inconclusive result) stays exactly as it was; this only makes the
    # provenance queryable instead of requiring a human to parse
    # `test_reason`. None for every write that never asked the confirmation
    # question at all (a headless smoke FAILURE, a mute-leg park, a fresh
    # `coord test --passed` not yet reaped by a notify pass, every row
    # predating this column) — rendered as "no confirmation attempted",
    # never as either extreme. Written in the SAME statement as `test_state`
    # (`coord.state._record_test_verdict_local`), mirroring `test_toolchain`
    # just above: it describes THIS verdict, so it must never survive a
    # later verdict that didn't supply one.
    test_confirmation: str | None = None
    # #253: parsed adversarial-review verdict for type="review" assignments.
    # None | "approve" | "request-changes". Set when notify or auto_loop
    # extracts the structured REVIEW_VERDICT from the reviewer's log; consumed
    # by the merge-queue gate (`has_approved_review`) to refuse merging work
    # whose review has not approved.
    review_verdict: str | None = None
    # #1456: audit trail for a coordinator-side verdict override.  When the
    # #476 approve-with-nits gate downgrades a reviewer's "request-changes" to
    # "approve", the reviewer's OWN verdict is preserved here and the evidence
    # that justified the override (the parsed finding counts) in
    # `review_verdict_override_reason`.  Both are None for the overwhelming
    # majority of reviews — a non-None `review_verdict_original` is the signal
    # that `review_verdict` is the coordinator's opinion, not the reviewer's.
    # A verdict that changes must be auditable, never overwritten in place: the
    # #1445 incident (a well-formed request-changes silently rewritten to
    # approve) was invisible precisely because only the final value was stored.
    review_verdict_original: str | None = None
    review_verdict_override_reason: str | None = None
    # #1956: provenance for `review_verdict` — WHO decided it and HOW, not
    # just what was decided. A relayed verdict (`coord report-result
    # --verdict` posted by an operator, not parsed from the reviewer's own
    # log) is otherwise indistinguishable from one the reviewer agent
    # produced itself — every downstream reader (merge gate, `coord gates`,
    # the TUI) sees a plain "approve" either way. Four values:
    #   "agent"      — parsed from the reviewer's own transcript (the
    #                  overwhelming common case; also the default when this
    #                  column is NULL, for every row predating this feature).
    #   "recovered"  — the reviewer reached a verdict and said so in prose,
    #                  but never emitted the machine-readable REVIEW_VERDICT
    #                  header; an operator (or the #1956 transcript-floor
    #                  fallback) rescued it from the transcript. Asserts
    #                  "the reviewer decided this, we merely restored it."
    #   "overridden" — a human (or the #476 approve-with-nits gate) recorded
    #                  a DIFFERENT verdict than the reviewer's own. Asserts
    #                  "the reviewer decided otherwise and this overrides
    #                  it." Always paired with `review_verdict_original`
    #                  when the override happened automatically (#476); a
    #                  manual override may have no prior agent verdict at
    #                  all (e.g. an interactive review that never finished).
    #   "mechanical" — (#3180) request-changes recorded WITHOUT ever
    #                  dispatching a reviewer session at all: the diff trips
    #                  a rule (coordinator-owned doc / sealed path) that
    #                  `coord.review.build_review_briefing` already computes,
    #                  unconditionally, at prompt-assembly time — spending a
    #                  review leg to have an LLM read the same banner and
    #                  agree with it added no information. There is no
    #                  reviewer transcript behind this verdict at all, unlike
    #                  every other source above.
    # `verdict_source_reason` is a required, human-readable justification for
    # anything that isn't "agent" — see issue_store._validate_result.
    verdict_source: str | None = None
    verdict_source_reason: str | None = None
    # #821: SHA of the branch HEAD captured at the time the review assignment
    # ran.  When set, `has_approved_review` compares this against the merge
    # queue entry's `branch_head_sha` to reject stale approvals — if the
    # branch gained commits after the review ran, the approval no longer
    # covers the current HEAD and the entry is re-blocked until re-reviewed.
    # None for review assignments predating this field or where SHA tracking
    # is not available.
    review_head_sha: str | None = None
    # #1475: content-addressed fingerprint (`git patch-id --stable`) of the
    # diff the review covered, captured alongside `review_head_sha`. When a
    # later commit-bound staleness check finds the SHAs differ (e.g. a
    # conflict-fix rebase moved the head), `has_approved_review` falls back
    # to comparing this against the branch's *current* patch-id — identical
    # ⇒ the rebase changed no content and the approval still covers it;
    # different (or either side unavailable) ⇒ stale, same as before this
    # field existed. Stored alongside `review_head_sha`, never replacing it
    # — the SHA remains the audit/#821 trail. None for rows predating #1475
    # or where the diff/patch-id could not be computed.
    review_patch_id: str | None = None
    # #1476: True when this ``type="review"`` assignment is a SCOPED
    # re-review — dispatched because a conflict-fix rebase changed content
    # under an already-`approve`d review (`review_patch_id` mismatch), with
    # no other intervening work/fix commit. The reviewer was handed the
    # prior approved diff as established context plus only the resolution
    # delta, not the full PR — so a `False`/default here means "read the
    # whole diff" for every audit consumer. `review_scope_base_sha` records
    # the prior review's `review_head_sha`, i.e. which commit the delta was
    # computed FROM, so the audit trail can reconstruct exactly what was
    # (and wasn't) re-read. Both None/False for every row predating this
    # feature and for ordinary full reviews.
    review_scoped: bool = False
    review_scope_base_sha: str | None = None
    # #4029: the work-like assignment a SCOPED re-review ACTUALLY reviewed,
    # captured deterministically at dispatch time from the (possibly
    # throwaway) merge-queue entry's own ``assignment_id`` —
    # ``coord.review.dispatch_scoped_review``'s *entry* argument, which both
    # the merge-queue sweep and ``maybe_scoped_review_for_completed_fix``
    # already keep pointed at the branch's current work leg. Deliberately a
    # SEPARATE field from ``review_of_assignment_id``, which must keep
    # carrying the #3310 claim-key (an OLDER round on the same chain) so the
    # claim this review was dispatched under still releases correctly at its
    # own terminal-status write. ``coord.auto_loop.propagate_review_verdict``
    # prefers this exact id over its ``newest_done_work_leg`` timestamp
    # heuristic when present — the heuristic compares ``dispatched_at``/
    # ``finished_at`` across potentially different machines' clocks (the
    # coordinator's for the review, the fix worker's own agent for its
    # completion), which a few seconds of clock skew can flip. None for rows
    # predating this field and for every non-scoped (full) review, which
    # never needs it — ``review_of_assignment_id`` is already exact there.
    review_scoped_work_id: str | None = None
    # #208: parsed worker cost from the final stream-json `result` event.
    # None means "not yet captured" (older rows, in-flight workers, or
    # workers whose log lacked usage data).  Set on completion by
    # notify.py / reconcile via coord.usage.parse_usage_from_log.
    cost_usd: float | None = None
    # #3158: distinguishes "genuinely un-measured" (a full re-parse of the
    # log found no `total_cost_usd` at all) from "uncaptured" (cost_usd IS
    # NULL and this is ALSO None — nobody has looked yet) — both used to
    # collapse to the same NULL, which is exactly the "silently priced at
    # $0" trap #1763 warns about. Set to ``"captured"`` alongside cost_usd
    # by `coord.state.update_assignment_cost`, or to ``"unmeasured"`` by
    # `coord.state.mark_cost_unmeasured` when a full-log parse conclusively
    # finds nothing. None for every row predating this column and for any
    # terminal row not yet (re-)examined.
    cost_capture_state: str | None = None
    # #252: worker-emitted smoke-test list parsed from the SMOKE_TESTS
    # block.  None = no block emitted (graceful TUI placeholder); [] =
    # explicit "(none — change is internal)"; non-empty list = bullets.
    smoke_tests: list[str] | None = None
    # #324: resolved provider name recorded at dispatch time so the TUI
    # can surface it in the assignment detail panel (#327).  None means
    # "dispatched before #324 landed or via a path that doesn't set this
    # field" — the TUI should show the implicit default ("claude") in that
    # case.  Always the *resolved* name (after the spec > repo > default
    # precedence chain), not just the raw proposal.provider field.
    provider_name: str | None = None
    # #1649 review: WHY `provider_name`/`model` were overridden from what
    # plan/label/pin resolution would otherwise have chosen — today only
    # the usage-gate reroute writes this (`coord approve`'s per-proposal
    # loop, carrying the same prose `describe_model_choice`'s "warning:"/
    # "model:" echo already printed live). None for every row predating
    # this column and for every normal dispatch that was never rerouted —
    # read as "no override reason recorded", never as "no override
    # happened" (a reroute that landed before this field existed has no
    # way to retroactively populate it). This is what makes a degraded
    # dispatch discoverable after the fact, once `coord approve`'s
    # terminal output has scrolled away — see `coord/usage_limits.py`'s
    # module docstring for the reroute feature itself.
    model_reason: str | None = None
    # #546: token counts for automated (claude -p) assignments.  Parsed from
    # the final stream-json result event at the same time as cost_usd.  All
    # default to 0; interactive (Max/OAuth) sessions stay at 0 and the TUI
    # labels them "Max (subscription)" rather than projecting a dollar figure.
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    # #618: short one-liner written immediately when an interactive session
    # fails to launch (e.g. "branch already checked out at <path>").  Lets
    # the TUI explain the red box without any log file being present.
    # None for assignments that launched successfully.
    failure_reason: str | None = None
    # #944: Acceptance-gate verdict (oracle loop, docs/ORACLE_LOOP.md) for
    # type="work" assignments. None | "passed" | "failed" — set by `coord
    # acceptance record --issue N --sha <sha>`, the coordinator's external
    # re-run of the sealed suite against the pushed SHA (the trust gate a
    # headless worker's in-session "green" claim can't fake).
    acceptance_state: str | None = None
    acceptance_reason: str | None = None
    # SHA the last `acceptance record` verdict was recorded against — lets a
    # future gate detect staleness (new commits since the last record) the
    # same way review_head_sha detects a stale review approval.
    acceptance_sha: str | None = None
    # #932: per-test counts from the same verdict, so the Acceptance box can
    # read as partial progress ("3/7 acceptance green") rather than a bare
    # pass/fail — a growing suite is expected to be sub-100% until the
    # feature completes (docs/ORACLE_LOOP.md). None for rows predating #932.
    acceptance_total: int | None = None
    acceptance_passed: int | None = None
    # #874: prose summary extracted from the worker's "### Summary" block
    # and persisted at completion time.  NULL when the worker emitted no
    # summary.  A durable, board-sourced complement to the ephemeral GitHub
    # comment (which already contained the same text).
    completion_summary: str | None = None
    # #886 Phase 2: Milestone Outcome Audit structured verdict, set only on
    # type="audit" assignments (see #885's --audit-of).  audit_goals_json is
    # a raw JSON string — a list of {goal, metric_before, metric_after,
    # verdict, evidence} — deliberately NOT decoded here (mirrors
    # review_findings: the coord-tui client consumes it as Option<String>).
    # audit_run_number increments once per `--audit-of <epic>` run against
    # the same (repo_name, issue_number) so later runs can diff against
    # earlier ones. All None for rows predating this feature.
    audit_goals_json: str | None = None
    audit_bottom_line: str | None = None
    audit_run_number: int | None = None
    # #1084: for type="test-author" assignments, the specific work-order
    # member issue this JIT dispatch is extending the acceptance suite for
    # (`coord.test_author.dispatch_test_author`'s `issue_number` argument).
    # NOT the same as `issue_number` above, which test-author always sets to
    # the milestone's *tracking* issue (every JIT dispatch for a milestone
    # shares one branch/PR, so `issue_number` alone can't distinguish "this
    # is issue #1039's slice" from "issue #1042's slice" — see #1084's
    # friction log). None for milestone-mode (Gate A) authoring and for
    # every other assignment type.
    #
    # #1553: this is now the *attribution* field for the whole oracle-loop
    # slice chain, not just the originating test-author dispatch. Every
    # follow-up derived from a slice (its review, its `[fix-N]` bounces, its
    # smoke, a retry) inherits the same value, either explicitly at the
    # dispatch site or via the parent lookup in
    # `coord.state._record_dispatched_assignment_local`. Read it through
    # :func:`effective_issue_number` rather than by hand so "which issue is
    # this work actually for" has one answer everywhere.
    for_issue_number: int | None = None
    # #1499: durable provenance — set when this assignment was dispatched by
    # `coord drive` (never by a hand `coord assign`). Carries
    # `f"drive:{repo_name}#{issue_number}"` (the DRIVEN issue, which for most
    # assignment types is the same repo/issue this row is already keyed on,
    # but is spelled out explicitly so the value is self-describing on its
    # own in the audit log / board without a join). `None` means "dispatched
    # by hand" (or predates this column) — the whole point is that a drive's
    # own dispatches are distinguishable from a human's after the driver
    # process has exited and left nothing else behind. Threaded through
    # `coord assign --driven-by` (`coord.commands.dispatch.assign`), which
    # `coord/drive.py`'s work-stage `Action` sets on every `coord assign` it
    # shells out to.
    driven_by: str | None = None
    # #2316: the worker's own terminal `stop_reason` (e.g. `"end_turn"`,
    # opencode's `"length"`, claude's `"max_tokens"`) — persisted for EVERY
    # terminal work-like assignment, not just failed ones, so `coord gates`/
    # `coord status`/the dashboard can show it and a future gate can act on
    # it. Captured from the agent's own `/status` `completed` entry (already
    # sent by every agent build — `coord.agent.AgentServer.list_assignments`
    # parses the worker's log and includes it there) by
    # `coord.reconcile._capture_stop_reason_best_effort`. `None` for rows
    # predating this column and for a non-stream-json / PTY worker whose log
    # carries no such field.
    #
    # This is the raw diagnostic value, distinct from `failure_reason`: a
    # truncated (`stop_reason` in `coord.agent._TRUNCATION_STOP_REASONS`),
    # 0-commit run is separately classified FAILED by `AgentServer._reap`
    # with a human-readable `failure_reason` naming the truncation — see
    # `coord.agent.AgentAssignment.truncation_reason`. Before #2316 that same
    # shape (space-invaders#1: the model spent its whole output budget on one
    # reasoning block and hit opencode's 32k-token ceiling) landed on
    # `advisory` — the same bucket as a worker that looked and correctly
    # found nothing to do — so nobody re-drove it.
    stop_reason: str | None = None
    # #2417: the CALLING assignment's id when this row was dispatched by a
    # `coord` subcommand run from INSIDE another worker's own turn (e.g. a
    # `type="work"` session shelling out to `coord acceptance author repo ms
    # --issue N` or `coord fix <other-id>`), as opposed to a human typing the
    # same command in their own shell. Populated centrally in
    # `coord.state.record_dispatched`/`record_dispatched_assignment` from the
    # `COORD_ASSIGNMENT_ID` env var (see `coord.agent._build_worker_env`'s
    # #2217 note — every headless worker's subprocess environment carries its
    # own assignment id, so a `coord` CLI the worker shells out to inherits
    # it automatically; a human's own shell never has it set). `None` for a
    # hand dispatch, a coordinator/brain-proposed dispatch, and rows
    # predating this column.
    #
    # This is the missing link #2417 reported: before this field, the only
    # way to discover that a work row had dispatched an independent sibling
    # assignment (and whether that sibling then succeeded) was grepping the
    # worker's raw `claude -p` transcript for the printed "Dispatched ... to
    # ..." line and manually cross-referencing a second `coord log` by hand.
    # With this field, the ORIGIN row can be found by any consumer (the
    # board, `coord audit`, the TUI) via a reverse lookup: "which assignment
    # has `dispatched_by_assignment_id == this row's id`?" — see
    # `coord.state.find_dispatched_children`.
    dispatched_by_assignment_id: str | None = None
    # #3339: the operator's explicit "I rechecked, the premise holds now"
    # assertion against a terminal `refused_premise` row (#3164) — written
    # by `coord drive-queue clear-refusal` via `coord.state.
    # mark_premise_rechecked`. `None` for every row where nobody has
    # asserted this (the overwhelming majority — including every ordinary
    # non-refused work row), read identically to "still blocking" by
    # `coord.drive.decide()`'s `refused_premise` branch. Unlike
    # `refused_policy`'s branch-vs-title staleness check, a premise refusal
    # has no mechanical signal of its own to compare against, so this
    # column is the ONLY thing that can bypass the `_die()` there.
    premise_rechecked_at: float | None = None
    premise_rechecked_reason: str | None = None
    # #3681/#3686, re-derived by #4233 (part 1 of #4220): "single",
    # "workflow", or "workflow-degraded" — see `coord.models.derive_leg_mode`
    # for the exact rule and `MODE_SINGLE`/`MODE_WORKFLOW`/
    # `MODE_WORKFLOW_DEGRADED` for the three values.
    #
    # Originally (#3681) this was set ONCE at dispatch time from whether the
    # issue carried `coord.agent.WORKFLOW_LEG_LABEL` (or an implying label)
    # and never touched again — which meant it recorded the OPT-IN, not
    # whether a workflow (implement -> adversarial review -> fix, several
    # agent turns) actually ran. #4233 replaces that: a freshly-dispatched
    # row (no phases recorded yet) now always reads "single", regardless of
    # label, and only flips to "workflow" once `phases` actually contains a
    # recorded `PHASE_TYPE_REVIEW` entry — see
    # `coord.state.record_workflow_phase`. A labelled leg whose orchestration
    # fell back before running a review turn records "workflow-degraded"
    # (with `mode_degraded_reason` set) instead of silently staying
    # "single" — see `coord.state.record_mode_degraded`. A tranche leg
    # (#4128) is a workflow leg running a canned template and is judged by
    # the same rule, not a third value — see
    # `coord.agent.AssignmentSpec.tranche` for the separate flag that
    # distinguishes it. `None` for a row predating the `mode` column
    # (#3681) — every caller must read that identically to `"single"`
    # (every pre-#3681 leg ran single-agent), never leave it unhandled,
    # since this is the field `coord gates`/cost reporting needs to compare
    # review-round and request-changes rates between workflow and single
    # legs before anyone relaxes Test/Review for workflow legs.
    mode: str | None = None
    # #4233: machine-readable reason a workflow-mode Work leg's phase
    # dispatch fell back (so `mode` reads "workflow-degraded" instead of
    # silently "single") — see `coord.state.record_mode_degraded`. `None`
    # for every row predating this column and for every leg that never had
    # a fallback recorded (including every ordinary single-mode leg and
    # every workflow leg that ran its review turn cleanly).
    mode_degraded_reason: str | None = None
    # #4233 (part 1 of #4220): one `PhaseRecord` per phase the leg's own
    # orchestration actually ran (`implement` / `review` / `fix`), appended
    # by `coord.state.record_workflow_phase` as each phase completes. Empty
    # for every row predating this column and for every ordinary
    # single-agent leg — `mode`'s own derivation is what reads this list, so
    # readers that only care about single-vs-workflow should prefer `mode`
    # over re-deriving it from `phases` themselves.
    phases: list[PhaseRecord] = field(default_factory=list)
    # #4147: capabilities `coord.dispatch.route_work_by_capability` could
    # not satisfy on ANY configured machine for this `type="work"`
    # dispatch — the leg still dispatched to the best-covering machine
    # (routing never refuses), this just names what that machine can't
    # verify. Empty for every row predating this column and for the
    # overwhelming common case (every machine, or the one actually chosen,
    # already covers the diff's required capabilities). Set once, at
    # dispatch time, from `route_work_by_capability`'s own
    # `CapabilityRouting.unmet_capabilities` — see
    # `coord.state._record_dispatched_local`.
    unsatisfied_capabilities: list[str] = field(default_factory=list)
    # #4496: `<repo>#<issue>@<sha>` naming the in-flight hard pre-req (or
    # inferred overlap edge, #2247) THIS Work leg actually dispatched from,
    # instead of the repo's base branch — the parallel, assignment-side
    # twin of `coord.drive_queue.QueueEntry.stacked_on`. `None` for every
    # row predating this column and for every leg that dispatched from the
    # base branch as usual — which is every leg today, since nothing
    # resolves or writes a real value here yet (that is the dispatch-side
    # follow-up tranche's job).
    stacked_on: str | None = None


def effective_issue_number(assignment: "Assignment | dict") -> int:
    """The issue this assignment's work is *attributed* to (#1553).

    For ordinary work this is simply ``issue_number``. For oracle-loop
    acceptance-slice work (``coord acceptance author <repo> <tracking>
    --issue N`` and everything derived from it — its review, its
    ``[fix-N]`` bounces, its smoke, a retry) ``issue_number`` is the
    milestone's **tracking/epic** issue, because the whole milestone's JIT
    slices share one branch and one PR. The child issue the work is really
    *for* lives in ``for_issue_number``; this helper prefers it.

    Both halves are deliberately kept on the row:

    * ``issue_number`` stays the tracking issue, so the epic keeps its
      parent link, the shared branch/PR bookkeeping keeps working, and
      ``coord.stage_projection``'s merge attribution keeps deliberately
      skipping non-``CLOSES_ISSUE_TYPES`` rows (re-attributing *that* was
      tried in #1203 and reverted in #1652 — do not repeat it).
    * ``for_issue_number`` is the effective/attributed issue, which is what
      "is this child being worked on right now?" and "what did this child
      cost?" must key on.

    Accepts either an :class:`Assignment` or a wire/DB ``dict`` row so the
    board-JSON consumers (``coord.usage_rollup``) share one definition.
    Returns ``0`` for a row carrying neither field rather than raising —
    every caller here is a display/aggregation path.

    Readers that deliberately still key on the RAW ``issue_number``, so a
    future change doesn't "fix" them by accident:

    * ``coord.stage_projection.compute_board_stage_projection`` — the
      per-issue stage grouping and its merge-queue attribution. #1203 tried
      re-attributing that half by ``for_issue_number`` and #1652 reverted it
      (it moved a false "merged/Done" green from the epic onto the child).
    * ``coord.notify`` — ``_pipeline_heads``/``_has_live_session_for`` and
      every GitHub-comment target. Stall notices are posted to the issue
      whose branch/PR the work lives on, which for a slice IS the tracking
      issue; re-keying only the heads would desync the two.
    * ``coord.pipeline.PipelineView.issue_number`` — the CLI's per-assignment
      pipeline view, which reports the row as dispatched.

    ``coord.claim.has_active_work_followup`` itself keys its scan on the
    effective issue (it calls this helper internally), so BOTH of its
    callers — ``coord.review.dispatch_review`` and
    ``coord.review.dispatch_pending_reviews`` — must pass
    ``effective_issue_number(...)`` too, not the raw ``.issue_number``.
    Passing the raw value there silently reopens the #459 stale-review
    guard for exactly the oracle-loop slices this function exists for: an
    in-flight ``type="work"`` retry for child A (carrying
    ``for_issue_number``) would no longer be detected as "actively
    rewriting the branch" when checking a completed round for that same
    child, because the two sides would be comparing effective-vs-raw
    instead of effective-vs-effective.
    """
    if isinstance(assignment, dict):
        raw_for = assignment.get("for_issue_number")
        raw_own = assignment.get("issue_number")
    else:
        raw_for = getattr(assignment, "for_issue_number", None)
        raw_own = getattr(assignment, "issue_number", None)
    for raw in (raw_for, raw_own):
        if raw is None or raw == "":
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return 0


@dataclass
class Proposal:
    id: int
    machine_name: str
    repo_name: str
    issue_number: int
    issue_title: str
    rationale: str
    files_likely: list[str] = field(default_factory=list)
    briefing: str = ""
    # Optional model override. When None, the dispatcher falls back to
    # config.models.default.
    model: str | None = None
    # "work" (default) or "plan". Plan proposals dispatch read-only planning
    # workers that analyse the codebase and produce a structured plan without
    # writing any code.
    type: str = "work"
    # Pipeline gate requirements — mirrors Assignment.required_gates.
    # Set by the coordinator before dispatch so the ledger records intent.
    required_gates: list[str] = field(default_factory=list)
    # Optional explicit branch the agent must check out, bypassing the
    # slugified-title-derived branch name.  Used by follow-up dispatches
    # (pr, fix-up, continuation) so prefixed issue titles like
    # `[fix-1] …` or `[conflict-fix] …` don't push to a new orphan
    # branch — the worker must land commits on the parent assignment's
    # branch instead.
    target_branch: str | None = None
    # #315: when set, the dispatch payload includes `--resume <session_id>`
    # so the worker loads the prior claude conversation and continues it.
    # Only set by `coord chat-continue`; regular dispatches leave this None.
    resume_session_id: str | None = None
    # #324: optional provider override for this proposal's worker.  Mirrors
    # ``Repo.provider`` and ``AssignmentSpec.provider`` — uses the same
    # precedence chain: spec > repo > providers.default.  When None the
    # coordinator and agent both fall back to the global default.  Set by
    # ``coord assign --provider`` (#1707, the human escape hatch — validated
    # against ``providers.definitions`` at the CLI before it ever reaches
    # here) for a hand dispatch; brain-side automatic selection is not yet
    # implemented (deliberately out of scope for #1707).
    provider: str | None = None
    # #934: the GitHub Milestone number the target issue belongs to, when
    # known. Set by callers that already fetched the issue (e.g.
    # ``coord.milestone_dispatch.dispatch_entry``) so ``coord.dispatch.
    # dispatch()`` can resolve the worker's base branch via
    # ``coord.branch_model.resolve_base_branch`` — `feature/ms-NN` for a repo
    # that opted into the #934 git model, otherwise the existing
    # `default_branch` behavior. `None` (the default) preserves today's
    # behavior exactly: brain-proposed and other non-milestone-aware
    # dispatches are unaffected.
    milestone_number: int | None = None
    # #1430: the issue's GitHub label names, when the caller already fetched
    # them (avoids a redundant GH call).  ``coord.dispatch.dispatch()``
    # consults this via ``config.models.model_for_labels()`` to resolve
    # ``models.labels`` for ``type="work"`` proposals when *model* wasn't
    # already set by the caller.  Empty by default — callers that don't
    # populate it simply get today's ``models.default`` behavior.
    issue_labels: list[str] = field(default_factory=list)
    # #1499: mirrors `Assignment.driven_by` — set by `coord/drive.py`'s
    # work-stage dispatch so the resulting assignment row (recorded via
    # `_record_dispatched_local`, the Proposal-based INSERT path every plain
    # non-`--interactive` `coord assign` — including `coord drive`'s — goes
    # through) carries durable provenance. `None` for every other caller
    # (brain-proposed, milestone dispatch, ...).
    driven_by: str | None = None
    # #2417: mirrors `Assignment.dispatched_by_assignment_id` — see that
    # field's docstring. Set here (rather than left for the caller to
    # populate) by `coord.state.record_dispatched` reading
    # `COORD_ASSIGNMENT_ID` from the environment at record time, so every
    # `Proposal`-based dispatch path (`coord fix`/`coord pr`/`coord review`
    # follow-ups via `_dispatch_followup`, `coord assign`,
    # `coord/dispatch_workers.py`, ...) gets this for free without each call
    # site threading it through by hand.
    dispatched_by_assignment_id: str | None = None
    # #3945: overrides the `type="plan"` dispatch's default system prompt
    # (`coord.agent.WORKER_PLAN_PROMPT`'s own FILES_READ/FILES_MODIFY/
    # APPROACH/RISKS/ESTIMATE schema) — set by the board-doctor merged-
    # partial follow-through's plan leg, whose contract is a different
    # fixed JSON shape (`coord.board_doctor_followthrough.build_plan_leg_
    # prompt`). `None` for every other caller, which keeps today's
    # `WORKER_PLAN_PROMPT` behaviour exactly.
    system_prompt: str | None = None


@dataclass
class SplitChunk:
    title: str
    scope: str
    files_likely: list[str] = field(default_factory=list)
    #: #4031: 1-based positions (matching this proposal's own `## Child N:`
    #: numbering, i.e. `chunks` index + 1 — never a real GitHub issue
    #: number, which doesn't exist until the proposal is filed) of other
    #: chunks this one was EXPLICITLY declared to depend on, e.g. an
    #: `After: Child 1` line in the size-triage wire format
    #: (`coord.decomposition_chat.parse_size_triage_response`). Empty by
    #: default — every existing producer (`coord.brain.parse_split_
    #: proposals`'s JSON wire shape) never sets this, so it keeps
    #: producing chunks with no declared dependency, exactly as before
    #: this field existed. `coord.preflight_size.verify_split_proposal`
    #: unions this with whatever file-overlap prediction finds; it does
    #: not trust this field on its own, since a child can declare a
    #: dependency on something undeclared or filed later.
    after: tuple[int, ...] = field(default_factory=tuple)
    #: #4175: symbol names (free-form strings — a function, type, API, or
    #: any other seam the agent names) this chunk DELETES, e.g. a `Removes:
    #: Foo::bar` line in the size-triage wire format
    #: (`coord.decomposition_chat.parse_size_triage_response`). Carried
    #: alongside `introduces`/`consumes` so a later chunk's `Consumes:` can
    #: be checked against an earlier chunk's `Introduces:`/`Removes:` — this
    #: slice only parses and stores the declaration; a sibling slice (#4176)
    #: owns grepping a removed symbol against `AcceptanceConfig.
    #: sealed_paths()`. Empty by default — no existing producer sets this.
    removes: tuple[str, ...] = field(default_factory=tuple)
    #: #4175: symbol names this chunk ADDS, e.g. an `Introduces: Foo::bar`
    #: line. `coord.preflight_size.verify_split_proposal` cross-references
    #: this against every LATER chunk's `consumes` to require a matching
    #: `after:` edge — the same "a semantic dependency file-overlap can
    #: never see must be declared" posture `after` itself already enforces
    #: for prose dependencies. Empty by default.
    introduces: tuple[str, ...] = field(default_factory=tuple)
    #: #4175: symbol names this chunk USES but did not itself introduce,
    #: e.g. a `Consumes: Foo::bar` line. A symbol here that matches an
    #: EARLIER chunk's `introduces` is a dependency `verify_split_proposal`
    #: requires a matching `after:` edge for — see `introduces` above. Empty
    #: by default.
    consumes: tuple[str, ...] = field(default_factory=tuple)


@dataclass
class SplitProposal:
    id: int
    repo_name: str
    issue_number: int
    issue_title: str
    rationale: str
    chunks: list[SplitChunk] = field(default_factory=list)


#: Lifecycle states for `TrancheRow.state` (#4129 Phase 1, this slice
#: #4199). ``"pending"`` -> ``"dispatched"`` -> ``"integrating"`` ->
#: ``"done"``/``"failed"``, in that order — see `TrancheRow`'s docstring
#: for what each means. Nothing in this slice transitions a row through
#: these; the sibling slices that dispatch/merge/review do. Exposed as a
#: tuple (not an enum) so a reader can validate against it the same way
#: `coord.config`'s other string-literal lifecycle fields do.
TRANCHE_ROW_STATES: tuple[str, ...] = (
    "pending",
    "dispatched",
    "integrating",
    "done",
    "failed",
)


@dataclass
class TrancheChild:
    """One child of a native `TrancheRow` (#4129 Phase 1, this slice
    #4199) — a single unit of work dispatched in parallel against the
    row's shared ``base_sha``, with no per-child PR or review of its own
    (#4129: "Children run in parallel off one `base_sha`, with no
    per-child PR or review").

    ``result`` reserves the slot for the structured per-child result
    contract #4129's sibling slice (#4200, parallel child dispatch) still
    has to define ("Each child returns a structured result. An
    unparseable result fails closed.") — this slice only carries it
    through `coord.state.save_tranche_row`/`load_tranche_row` so the row
    shape doesn't change out from under that sibling. ``None`` until a
    later slice writes it; this slice never does.
    """

    issue_number: int
    repo_name: str
    title: str = ""
    state: str = "pending"
    result: dict | None = None


@dataclass
class TrancheRow:
    """A native tranche (#4129 Phase 1, this slice #4199): N children
    sharing one ``base_sha``, with one coord-side merge/integration, one
    Test, one bound review set and one closing PR — the alternative to
    today's only decomposition outcome, a serial chain of child issues.

    This dataclass only describes the row's SHAPE; nothing in this slice
    dispatches, merges, tests or reviews anything. It exists so the
    sibling slices #4129 names (#4200 parallel child dispatch and its
    result contract, #4201 coord-side merge/integration-surface regen/LLM
    integrator fallback, #4202 capability-routed Test + three-way bound
    review + the single closing PR) have one row shape to build against,
    instead of each inventing its own.

    Not to be confused with the PRE-EXISTING, unrelated `coord:tranche`
    issue LABEL (#4128) — see `TrancheRepoConfig`'s docstring for that
    distinction.

    ``id`` is this row's own persistence identity: ``None`` until the
    first `coord.state.save_tranche_row` call assigns one. ``repo_name``/
    ``issue_number``/``issue_title`` identify the PARENT tranche issue
    that decomposed into ``children`` — mirroring `SplitProposal`'s own
    identifying fields. ``base_sha`` is the single commit every child
    branches from, set once at creation and never rewritten (a rebase
    onto a new base is a new row, not a mutation of this one).

    ``state`` is this row's own lifecycle — one of `TRANCHE_ROW_STATES`.
    Each child's own ``state`` (`TrancheChild.state`) is independent of
    this row's ``state``: deciding "do all children agree, is the row
    ready to advance" is explicitly a sibling slice's job, not this
    dataclass's. `coord.state.save_tranche_row`/`load_tranche_row`
    round-trip every field here; nothing in this slice transitions
    ``state`` on its own.
    """

    id: int | None = None
    repo_name: str = ""
    issue_number: int = 0
    issue_title: str = ""
    base_sha: str = ""
    children: list[TrancheChild] = field(default_factory=list)
    state: str = "pending"
    created_at: float | None = None


#: A `RideAlongMember.state` lifecycle (#4243 part 7): `"riding"` while the
#: anchor's workflow-mode leg is in flight, `"done"` once the anchor's own
#: drive-queue row lands, `"released"` once the anchor is removed or fails.
RIDE_ALONG_MEMBER_STATES: tuple[str, ...] = ("riding", "done", "released")


@dataclass
class RideAlongMember:
    """One sibling bundled onto the anchor's workflow-mode leg by
    `coord.preflight_size.propose_ride_along` (part 6, #4243) and wired in by
    the drive queue's pre-start hook (part 7, #4220 Phase 2).

    Unlike `TrancheRow`/`TrancheChild`, there is no separate "row" — the
    bundle's own identity IS the anchor's drive-queue row, keyed on
    ``anchor_repo``/``anchor_issue`` (see `coord.state.save_ride_along`'s
    docstring). A riding member has no queue row of its own: it is never
    launched independently while ``state == "riding"``, the same posture a
    `TrancheChild` takes while its row is in flight.

    ``position`` is the member's index in `RideAlongProposal.
    ordered_issue_numbers` (`coord.preflight_size.propose_ride_along`) — the
    dependency order the anchor's own leg works through its members in, NOT
    a drive-queue queue position.

    ``state`` is one of `RIDE_ALONG_MEMBER_STATES`. ``"riding"`` is the
    initial state a proposal is saved in; it becomes ``"done"`` once the
    anchor's row reaches `coord.drive_queue.STATE_DONE` (the member's own
    work landed with it — nothing to hand back), or ``"released"`` once the
    anchor is removed or reaches `coord.drive_queue.STATE_FAILED` (the
    bundle never landed, so the member goes back to the ordinary queue as a
    plain `waiting` row).

    ``original_after``/``original_position`` remember a never-launched
    `waiting` row's own ``after=``/``position`` at the moment the pre-start
    hook removed it to ride (`None` for a member that had no queue row of
    its own before riding) — a `"released"` member's requeue uses these
    when present, or appends at the end of the queue otherwise.
    """

    id: int | None = None
    anchor_repo: str = ""
    anchor_issue: int = 0
    member_issue: int = 0
    title: str = ""
    position: int = 0
    state: str = "riding"
    reason: str = ""
    created_at: float | None = None
    original_after: tuple[str, ...] | None = None
    original_position: int | None = None


@dataclass(frozen=True)
class SealedAmendmentArtifact:
    """A sealed-amendment patch, proposed as DATA by a worker or planner
    session instead of edited directly (#4178, docs/ORACLE_LOOP.md's
    "Sealed amendment as data" flow — the properly-typed path for the
    quadraui#2876 shape: a deleted/changed symbol breaks a sealed call
    site or struct literal under ``AcceptanceConfig.sealed_paths()``, see
    :class:`coord.preflight_size.SealedAmendment`, the detector this
    artifact's shape satisfies).

    No model ever applies this diff to a real checkout. The flow is:
    (1) a worker/planner session emits this artifact; (2)
    ``coord acceptance verify-amendment`` applies it to a throwaway
    scratch copy and re-runs the sealed suite there, read-only toward the
    real checkout — see :func:`coord.commands.acceptance.
    _verify_sealed_amendment`; (3) a human approves it; (4) a
    ``test-author`` leg applies exactly the approved bytes as its own
    commit (#4179 — the next slice in this flow).

    ``repo_name``/``issue_number`` name the work-in-progress issue the
    amendment unblocks. ``diff`` is a plain unified diff (``git
    apply``-compatible, e.g. the output of ``git diff``). ``touched_paths``
    is the repo-relative file(s) the proposer declares the diff edits —
    ``verify-amendment`` cross-checks this declaration against the file
    paths the diff text itself touches (:func:`coord.github_ops.
    diff_file_paths`) rather than trusting either one alone, since a
    worker/planner-emitted artifact is untrusted input. ``rationale`` is
    the human-readable "why" an approver reads before signing off.
    ``proposed_by`` records which kind of session emitted it, for audit
    purposes only — it does not change how the artifact is verified.
    """

    repo_name: str
    issue_number: int
    diff: str
    touched_paths: tuple[str, ...]
    rationale: str
    proposed_by: str = "worker"


@dataclass(frozen=True)
class SealedAmendmentVerdict:
    """The read-only result of ``coord acceptance verify-amendment``
    (#4178) — never a mutation of the real checkout, and never itself an
    approval (see :class:`SealedAmendmentArtifact`'s docstring for the
    full propose/verify/approve/apply flow).

    ``ok`` is ``True`` only when the diff's own file paths (not the
    artifact's self-declared ``touched_paths`` alone) all resolved inside
    the repo's declared sealed set, those paths matched the declared
    ``touched_paths`` exactly, the diff applied cleanly in the scratch
    copy, AND the sealed suite re-run there came back green — each a
    real, independently-failing check (never a default-permissive
    fallback). ``reason`` carries the first failure's cause when ``ok`` is
    ``False``. ``acceptance_verdict`` is the raw
    :func:`coord.acceptance.build_verdict` dict from the scratch-copy
    re-run, present only once the suite actually ran — ``None`` when
    verification failed earlier (out-of-scope path, declared/actual
    mismatch, or the diff didn't apply).
    """

    ok: bool
    reason: str | None
    acceptance_verdict: dict | None = None


@dataclass
class Board:
    repos: list[Repo] = field(default_factory=list)
    machines: list[Machine] = field(default_factory=list)
    active: list[Assignment] = field(default_factory=list)
    completed: list[Assignment] = field(default_factory=list)
    round_number: int = 0

    def repo(self, name: str) -> Repo | None:
        return next((r for r in self.repos if r.name == name), None)

    def machine(self, name: str) -> Machine | None:
        return next((m for m in self.machines if m.name == name), None)

    def idle_machines(self) -> list[Machine]:
        busy = {a.machine_name for a in self.active if a.status == "running"}
        return [m for m in self.machines if m.name not in busy]

    def active_files_by_repo(self) -> dict[str, list[str]]:
        """Map of repo_name -> files currently being touched by running assignments."""
        result: dict[str, list[str]] = {}
        for a in self.active:
            if a.status != "running":
                continue
            result.setdefault(a.repo_name, []).extend(a.files_allowed)
        return result

    def mark_done(
        self,
        machine_name: str,
        branch: str | None = None,
        pr_url: str | None = None,
    ) -> Assignment | None:
        for a in self.active:
            if a.machine_name == machine_name and a.status == "running":
                a.status = "done"
                a.branch = branch
                a.pr_url = pr_url
                self.completed.append(a)
                self.active.remove(a)
                return a
        return None

    def mark_failed(self, machine_name: str) -> Assignment | None:
        for a in self.active:
            if a.machine_name == machine_name and a.status == "running":
                a.status = "failed"
                self.completed.append(a)
                self.active.remove(a)
                return a
        return None

    def find_by_id(self, assignment_id: str) -> Assignment | None:
        for a in self.active:
            if a.assignment_id == assignment_id:
                return a
        for a in self.completed:
            if a.assignment_id == assignment_id:
                return a
        return None

    def mark_done_by_id(
        self,
        assignment_id: str,
        branch: str | None = None,
        pr_url: str | None = None,
        finished_at: float | None = None,
    ) -> Assignment | None:
        for a in self.active:
            if a.assignment_id == assignment_id:
                a.status = "done"
                if branch is not None:
                    a.branch = branch
                if pr_url is not None:
                    a.pr_url = pr_url
                a.finished_at = finished_at
                self.completed.append(a)
                self.active.remove(a)
                return a
        return None

    def mark_failed_by_id(
        self,
        assignment_id: str,
        finished_at: float | None = None,
    ) -> Assignment | None:
        for a in self.active:
            if a.assignment_id == assignment_id:
                a.status = "failed"
                a.finished_at = finished_at
                self.completed.append(a)
                self.active.remove(a)
                return a
        return None

    def gc(self, keep: int = 50) -> int:
        """Remove oldest completed assignments beyond *keep*. Returns count removed."""
        if len(self.completed) <= keep:
            return 0
        by_time = sorted(self.completed, key=lambda a: a.finished_at or 0)
        to_remove = len(self.completed) - keep
        self.completed = by_time[to_remove:]
        return to_remove
