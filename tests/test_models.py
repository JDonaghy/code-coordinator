"""Tests for coord.models — Board state operations."""

from __future__ import annotations

import pytest

from coord.models import (
    CLOSES_ISSUE_TYPES,
    EPIC_DECOMPOSE_TYPE,
    SEALED_PATH_AUTHOR_TYPES,
    TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER,
    WORK_LIKE_TYPES,
    Assignment,
    Board,
    IssueResolution,
    Machine,
    Repo,
    is_blank_issue_resolution_reason,
    is_transient_dispatch_retry_exhausted_reason,
    parse_issue_resolution,
    trust_issue_closed_for,
)


def _board() -> Board:
    return Board(
        repos=[
            Repo(name="api", github="acme/api"),
            Repo(name="shared", github="acme/shared"),
        ],
        machines=[
            Machine(name="laptop", host="laptop.tailnet", repos=["api", "shared"]),
            Machine(name="server", host="server.tailnet", repos=["api"]),
        ],
    )


def test_idle_machines_all_idle() -> None:
    b = _board()
    assert [m.name for m in b.idle_machines()] == ["laptop", "server"]


def test_idle_machines_one_busy() -> None:
    b = _board()
    b.active.append(
        Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=1,
            issue_title="x",
            status="running",
        )
    )
    assert [m.name for m in b.idle_machines()] == ["server"]


def test_mark_done_moves_assignment_to_completed() -> None:
    b = _board()
    b.active.append(
        Assignment(
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title="x",
            status="running",
        )
    )
    done = b.mark_done("laptop", branch="feat/x", pr_url="http://pr/1")
    assert done is not None
    assert done.status == "done"
    assert done.branch == "feat/x"
    assert b.active == []
    assert b.completed[0].issue_number == 42


def test_mark_failed_moves_assignment_to_completed() -> None:
    b = _board()
    b.active.append(
        Assignment(
            machine_name="server",
            repo_name="api",
            issue_number=7,
            issue_title="y",
            status="running",
        )
    )
    failed = b.mark_failed("server")
    assert failed is not None
    assert failed.status == "failed"
    assert b.active == []
    assert b.completed[0].status == "failed"


def test_active_files_by_repo_groups_by_repo() -> None:
    b = _board()
    b.active.extend(
        [
            Assignment(
                machine_name="laptop",
                repo_name="api",
                issue_number=1,
                issue_title="x",
                files_allowed=["a.py"],
                status="running",
            ),
            Assignment(
                machine_name="server",
                repo_name="api",
                issue_number=2,
                issue_title="y",
                files_allowed=["b.py"],
                status="running",
            ),
        ]
    )
    files = b.active_files_by_repo()
    assert set(files["api"]) == {"a.py", "b.py"}


def test_machine_can_work_on() -> None:
    m = Machine(name="laptop", host="h", repos=["api"])
    assert m.can_work_on("api")
    assert not m.can_work_on("other")


# ── #685/#2024: the per-issue Test-stage policy label ────────────────────────


def test_test_mode_from_labels_reads_both_policies():
    from coord.models import test_mode_from_labels

    assert test_mode_from_labels(["enhancement", "test-mode:smoke"]) == "smoke"
    assert test_mode_from_labels(["test-mode:auto"]) == "auto"


def test_test_mode_from_labels_prefers_auto_when_both_are_present():
    """Preserves `coord.state._get_issue_test_mode_local`'s original ordering
    exactly — this function was hoisted out of it (#2024) so the dispatcher's
    reading and the driver's reading cannot drift, which only holds if the
    hoist changed no behaviour."""
    from coord.models import test_mode_from_labels

    assert test_mode_from_labels(["test-mode:smoke", "test-mode:auto"]) == "auto"


@pytest.mark.parametrize("labels", [None, [], ["enhancement"], 7, "test-mode:smoke"])
def test_test_mode_from_labels_fails_open(labels):
    """Anything that isn't an explicit policy label reads as "no policy set" —
    never as a policy nobody asked for. A bare string is deliberately included:
    `"test-mode:smoke" in "test-mode:smoke"` is True for a substring check, and
    a policy inferred from a stray string would silently switch the headless
    Test stage off for an issue."""
    from coord.models import test_mode_from_labels

    assert test_mode_from_labels(labels) is None


# ── #2234: the policy-refusal park marker ────────────────────────────────────


def test_is_policy_refusal_reason_matches_the_marker():
    from coord.models import POLICY_REFUSAL_MARKER, is_policy_refusal_reason

    reason = (
        f"drive exited for api#1 (exit_code=1): refused on a standing "
        f"repo-rule prohibition. {POLICY_REFUSAL_MARKER}"
    )
    assert is_policy_refusal_reason(reason) is True


@pytest.mark.parametrize("text", [None, "", "drive session died", "a Gate A refusal"])
def test_is_policy_refusal_reason_fails_open_on_anything_else(text):
    from coord.models import is_policy_refusal_reason

    assert is_policy_refusal_reason(text) is False


# ── #3977: the upstream-gap park marker ──────────────────────────────────────


def test_is_upstream_gap_park_reason_matches_the_marker():
    from coord.models import UPSTREAM_GAP_PARK_MARKER, is_upstream_gap_park_reason

    reason = (
        f"blocked on upstream quadraui release: `RowAlign` already on "
        f"quadraui@main, unreleased {UPSTREAM_GAP_PARK_MARKER}"
    )
    assert is_upstream_gap_park_reason(reason) is True


@pytest.mark.parametrize("text", [None, "", "CI checks have reported", "a policy refusal"])
def test_is_upstream_gap_park_reason_fails_open_on_anything_else(text):
    from coord.models import is_upstream_gap_park_reason

    assert is_upstream_gap_park_reason(text) is False


# ── #2966: coordinator_owned_docs — "only the coordinator writes docs" ──────


def test_coordinator_owned_docs_defaults_to_claude_md_when_unconfigured():
    """coordinator_only_files was set by zero repos fleet-wide — the fleet
    default must not depend on it."""
    from coord.models import coordinator_owned_docs

    repo = Repo(name="api", github="acme/api")
    assert coordinator_owned_docs(repo) == ["CLAUDE.md"]


def test_coordinator_owned_docs_unions_configured_files_after_default():
    from coord.models import coordinator_owned_docs

    repo = Repo(
        name="api", github="acme/api",
        coordinator_only_files=["README.md", "CLAUDE.md", "CHANGELOG.md"],
    )
    # Dedupe: CLAUDE.md is already in the default, so it must not repeat.
    assert coordinator_owned_docs(repo) == ["CLAUDE.md", "README.md", "CHANGELOG.md"]


def test_coordinator_owned_docs_handles_none_repo():
    from coord.models import coordinator_owned_docs

    assert coordinator_owned_docs(None) == ["CLAUDE.md"]


def test_coordinator_owned_docs_fails_open_on_repo_stand_in_missing_attribute():
    """#1388-style stand-in: a Repo-shaped object predating this field must
    not raise AttributeError — same fail-open discipline as develop_branch."""
    from coord.models import coordinator_owned_docs

    class _StandInRepo:
        name = "api"
        github = "acme/api"

    assert coordinator_owned_docs(_StandInRepo()) == ["CLAUDE.md"]


# ── Repo.uat_preview / uat_live_preview (#2687, #2948) ──────────────────────
#
# #2948: `{pr_branch_slug}` — a substitution meant to reconstruct a
# Cloudflare Pages branch-alias subdomain from the branch name — was removed.
# Confirmed live (2026-08-29, against JDonaghy/natal-chart) that Cloudflare
# Pages publishes NO branch aliases at all (`main` itself 404s), so no
# function of the branch name alone could ever have produced a working URL.
# `uat_preview` is now an optional override template for a repo whose preview
# host genuinely IS templatable; `uat_live_preview` opts a repo into the
# primary resolution path instead — the live GitHub-Deployment lookup in
# `coord.merge_queue.evaluate_uat_verdict` / `coord.github_ops.
# get_pr_deployment_url` (outside this module's scope; not re-tested here).


def test_uat_live_preview_defaults_false() -> None:
    repo = Repo(name="api", github="acme/api")
    assert repo.uat_live_preview is False


def test_uat_preview_default_none_and_resolve_returns_none() -> None:
    repo = Repo(name="api", github="acme/api")
    assert repo.uat_preview is None
    assert repo.resolve_uat_preview_url(branch="issue-1-x") is None


def test_resolve_uat_preview_url_substitutes_supported_variables() -> None:
    repo = Repo(
        name="api", github="acme/api",
        uat_preview="https://preview/{repo}/{issue_number}/{pr_number}/{branch}",
    )
    url = repo.resolve_uat_preview_url(branch="b1", issue_number=42, pr_number=7)
    assert url == "https://preview/api/42/7/b1"


def test_resolve_uat_preview_url_pr_branch_slug_is_no_longer_special() -> None:
    """#2948: `{pr_branch_slug}` is just an unknown placeholder now — left
    verbatim, exactly like a typo'd variable name, never silently rendering
    a plausible-but-dead Cloudflare Pages URL."""
    repo = Repo(
        name="natal-chart", github="acme/natal-chart",
        uat_preview="https://{pr_branch_slug}.natal-chart-3ew.pages.dev/",
    )
    url = repo.resolve_uat_preview_url(branch="issue-42-fix-chart-colors")
    assert url == "https://{pr_branch_slug}.natal-chart-3ew.pages.dev/"


def test_resolve_uat_preview_url_unknown_placeholder_left_verbatim() -> None:
    repo = Repo(
        name="api", github="acme/api",
        uat_preview="https://{typo_field}.example.pages.dev/",
    )
    assert repo.resolve_uat_preview_url(branch="b1") == (
        "https://{typo_field}.example.pages.dev/"
    )


def test_resolve_uat_preview_url_malformed_format_spec_falls_back_to_raw() -> None:
    # `str.format_map` can still raise on a stray "{}" that `__missing__`
    # can't intercept — never crash the merge gate over a coordinator.yml typo.
    repo = Repo(name="api", github="acme/api", uat_preview="https://example/{}/")
    assert repo.resolve_uat_preview_url(branch="b1") == "https://example/{}/"


# ── #3350: a referenced placeholder with no value must not render empty ─────


def test_resolve_uat_preview_url_missing_referenced_value_returns_none() -> None:
    """The grocery-list#36 case verbatim: `{pr_number}` is referenced by the
    template but has no value for this entry — must resolve to `None`, never
    a partial URL ending in a dead trailing `/pull/` (the #2948 bug through a
    different door)."""
    repo = Repo(
        name="grocery-list", github="acme/grocery-list",
        uat_preview="https://github.com/JDonaghy/grocery-list/pull/{pr_number}",
    )
    assert repo.resolve_uat_preview_url(branch="issue-36-x", pr_number=None) is None


def test_resolve_uat_preview_url_unreferenced_missing_value_still_resolves() -> None:
    """A template that never references `{pr_number}` must still resolve
    when `pr_number` is `None` — the check is "placeholders this template
    USES", never "every placeholder has a value"."""
    repo = Repo(name="api", github="acme/api", uat_preview="https://preview.example/{branch}")
    assert (
        repo.resolve_uat_preview_url(branch="b1", pr_number=None)
        == "https://preview.example/b1"
    )


def test_resolve_uat_preview_url_fully_resolvable_template_unchanged() -> None:
    """Regression guard: every placeholder with a value renders exactly as
    before this fix — this must not make a working preview stricter."""
    repo = Repo(
        name="api", github="acme/api",
        uat_preview="https://preview/{repo}/{issue_number}/{pr_number}/{branch}",
    )
    url = repo.resolve_uat_preview_url(branch="b1", issue_number=42, pr_number=7)
    assert url == "https://preview/api/42/7/b1"


def test_unresolved_uat_preview_placeholder_names_the_missing_field() -> None:
    repo = Repo(
        name="grocery-list", github="acme/grocery-list",
        uat_preview="https://github.com/JDonaghy/grocery-list/pull/{pr_number}",
    )
    assert (
        repo.unresolved_uat_preview_placeholder(branch="issue-36-x", pr_number=None)
        == "pr_number"
    )
    assert repo.unresolved_uat_preview_placeholder(branch="issue-36-x", pr_number=37) is None


def test_unresolved_uat_preview_placeholder_none_when_uat_preview_unset() -> None:
    repo = Repo(name="api", github="acme/api")
    assert repo.unresolved_uat_preview_placeholder(pr_number=None) is None


# ── #3132: epic-decompose type membership ────────────────────────────────────


def test_epic_decompose_is_work_like() -> None:
    """It must flow through the normal Work → Test → Review → Merge pipeline
    like any other work-like type — the whole point of #3132 is that its
    first-slice PR gets reviewed and merged normally."""
    assert EPIC_DECOMPOSE_TYPE in WORK_LIKE_TYPES


def test_epic_decompose_never_closes_its_issue() -> None:
    """The entire point of the type: its `issue_number` IS the epic, and
    merging its PR must never auto-close it (that's `CLOSES_ISSUE_TYPES`'
    job, and epic-decompose must stay out of it — see #1077/#1314)."""
    assert EPIC_DECOMPOSE_TYPE not in CLOSES_ISSUE_TYPES


def test_epic_decompose_is_not_a_sealed_path_author() -> None:
    """Unlike mock-author/test-author, epic-decompose writes ordinary code
    (the epic's first slice) plus files new issues — it does NOT author
    under `tests/acceptance/`, so the oracle-tamper inversion rule in
    coord.review must not apply to it."""
    assert EPIC_DECOMPOSE_TYPE not in SEALED_PATH_AUTHOR_TYPES


@pytest.mark.parametrize(
    ("assignment_type", "expected"),
    [
        ("work", True),
        ("mock-author", False),
        ("test-author", False),
        (EPIC_DECOMPOSE_TYPE, False),
        ("conflict-fix", True),
        ("review", True),
        ("smoke", True),
        (None, True),
    ],
)
def test_trust_issue_closed_for(assignment_type: str | None, expected: bool) -> None:
    """#2639/#3132: only CLOSES_ISSUE_TYPES members get their `issue_number`
    trusted as their own deliverable. `epic-decompose`'s `issue_number` is
    the epic itself — never closed by its own merge — so it must read
    exactly like mock-author/test-author here (False), even though it isn't
    in SEALED_PATH_AUTHOR_TYPES. Every non-epic-decompose case pins down
    pre-#3132 behaviour is unchanged."""
    assert trust_issue_closed_for(assignment_type) is expected


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (None, True),
        ("", True),
        (".", True),
        ("  — .  ", True),
        ("**`.`**", True),
        ("root cause not fixed yet", False),
        ("quadraui#999", False),
    ],
)
def test_is_blank_issue_resolution_reason(reason: str | None, expected: bool) -> None:
    """#3915: a `What remains:`-style builder must treat a reason left
    over after separator-stripping as blank when it carries nothing but
    whitespace/markdown punctuation — never a real explanation."""
    assert is_blank_issue_resolution_reason(reason) is expected


def test_parse_issue_resolution_backtick_quoted_marker_is_not_a_claim() -> None:
    """#3928: a line-leading backtick-quoted mention of the marker (e.g. a
    reviewer's prose repeating the literal marker text inside an inline
    code span) must not read as a real claim — the code span's opening
    backtick closes again later on the same line, which is what tells a
    quotation apart from a real marker."""
    text = "`ISSUE_RESOLUTION: partial`. This matches exactly what review expected."
    assert parse_issue_resolution(text) == IssueResolution("resolved", "")


def test_parse_issue_resolution_real_marker_wins_over_later_quoted_one() -> None:
    """#3928: a real, unquoted `ISSUE_RESOLUTION: resolved` line followed
    later by a backtick-quoted mention must still read as "resolved" — the
    quoted line is skipped, not treated as a later, winning claim."""
    text = (
        "ISSUE_RESOLUTION: resolved\n\n"
        "Reviewer note: `ISSUE_RESOLUTION: partial`. This matches exactly "
        "what review expected."
    )
    assert parse_issue_resolution(text) == IssueResolution(
        "resolved", "", explicit=True
    )


@pytest.mark.parametrize(
    "prefix",
    ["-", "+", "#", "##", "###", "*"],
)
def test_parse_issue_resolution_list_and_heading_prefixes(prefix: str) -> None:
    """#3928: `-`/`+`/`#` prefixes (Markdown list items and headings) must
    parse exactly like a `*` bullet already did — not fail open to the
    "resolved" default."""
    text = f"{prefix} ISSUE_RESOLUTION: partial — X"
    assert parse_issue_resolution(text) == IssueResolution(
        "partial", "X", explicit=True
    )


def test_parse_issue_resolution_3916_review_text_regression() -> None:
    """Regression fixture for #3928: the #3916 review comment text that
    made #3915 itself merge as "partial" must now read as "resolved". The
    review approved #3916 but flagged a residual non-blocking finding in
    prose, which happened to wrap so one line began with a backtick-quoted
    repetition of the marker itself."""
    text = (
        "Verdict: resolved. The start-of-line anchoring fix is correct. "
        "One residual worth a follow-up: a reviewer quoting the marker "
        "verbatim still reads as a claim, e.g. if the text wraps so a line "
        "begins\n"
        "`ISSUE_RESOLUTION: partial`. This matches exactly what review "
        "expected."
    )
    assert parse_issue_resolution(text) == IssueResolution("resolved", "")


def test_is_transient_dispatch_retry_exhausted_reason_matches_the_marker() -> None:
    """#4533: `coord/drive.py` embeds this marker verbatim somewhere inside
    a `DriveError` message built from `action.error_message` plus the
    captured subprocess output — never as the whole string — so the
    predicate must match it as a substring, in context, and reject ordinary
    prose that merely mentions a dispatch failure without the marker."""
    message = (
        "coord fix w1 failed to dispatch.\n"
        f"   {TRANSIENT_DISPATCH_RETRY_EXHAUSTED_MARKER}\n"
        "   output: error: dispatch failed: httpx.ReadTimeout: timed out"
    )
    assert is_transient_dispatch_retry_exhausted_reason(message)
    assert not is_transient_dispatch_retry_exhausted_reason(
        "coord fix w1 failed to dispatch: httpx.ReadTimeout: timed out"
    )
    assert not is_transient_dispatch_retry_exhausted_reason(None)
    assert not is_transient_dispatch_retry_exhausted_reason("")
