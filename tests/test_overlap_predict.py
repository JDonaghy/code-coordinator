"""Unit tests for :mod:`coord.overlap_predict` — #2247's queue-ordering predictor.

The decision half only: parsing a declared file block, intersecting it with
in-flight footprints, and scoring the resulting claim. The CLI half (an
enqueue that actually chains `--after`) is black-box tested in
``tests/test_cli_drive_queue.py``.
"""

from __future__ import annotations

from types import SimpleNamespace

from coord.overlap_predict import (
    FANOUT_WARN_THRESHOLD,
    OUTCOME_CONFIRMED,
    OUTCOME_FALSE_POSITIVE,
    OUTCOME_UNKNOWN,
    SOURCE_BRANCH,
    SOURCE_DECLARED,
    Footprint,
    Overlap,
    Prediction,
    _default_fragment_dir_listing_fetcher,
    _intersect,
    _surface_covers,
    classify_outcome,
    collect_candidate_files,
    declared_footprints,
    fanout_warnings,
    fragment_directories,
    fragment_directory_notes,
    has_files_heading,
    inflight_assignments,
    inflight_footprints,
    is_fragment_directory_listing,
    malformed_files_warning,
    overlap_would_run_before,
    parse_declared_files,
    paths_overlap,
    predict_overlap,
    predictions_from_audit,
    shared_surface,
    tally,
)

REPO = "claude-coordinator"
GITHUB = "john/claude-coordinator"


# ── parse_declared_files ─────────────────────────────────────────────────────


def test_parses_a_markdown_files_heading_with_bullets():
    body = (
        "Some intro.\n\n"
        "## Files\n"
        "- `coord/drive_queue.py` — the queue\n"
        "- coord/state.py\n"
        "* tests/test_drive_queue.py\n\n"
        "## Acceptance\n"
        "- something else entirely\n"
    )
    assert parse_declared_files(body) == [
        "coord/drive_queue.py",
        "coord/state.py",
        "tests/test_drive_queue.py",
    ]


def test_parses_a_fenced_block_under_the_heading():
    body = "### Files touched\n```\ncoord/a.py\ncoord/b.py\n```\n"
    assert parse_declared_files(body) == ["coord/a.py", "coord/b.py"]


def test_parses_an_inline_files_line():
    assert parse_declared_files("files: a/b.py, c.py") == ["a/b.py", "c.py"]


def test_a_prose_mention_is_not_a_declaration():
    body = "This will probably touch coord/drive_queue.py, among other things."
    assert parse_declared_files(body) == []


def test_a_files_section_does_not_swallow_the_paragraph_after_it():
    body = "## Files\n- coord/a.py\n\nThis paragraph explains why, at length.\n"
    assert parse_declared_files(body) == ["coord/a.py"]


def test_issue_references_and_urls_are_not_paths():
    body = "## Files\n- #2247\n"
    assert parse_declared_files(body) == []
    assert parse_declared_files("files: https://example.com/x.py") == []


def test_a_missing_or_malformed_body_yields_no_prediction():
    assert parse_declared_files(None) == []
    assert parse_declared_files("") == []
    assert parse_declared_files("## Files\n") == []


def test_duplicate_declarations_collapse_in_declaration_order():
    body = "## Files\n- coord/a.py\n- coord/a.py\n- coord/b.py\n"
    assert parse_declared_files(body) == ["coord/a.py", "coord/b.py"]


# ── #3258: shapes that used to parse to zero paths ──────────────────────────


def test_shape_1_prose_before_the_bullets_is_skipped_not_fatal():
    # claude-coordinator#3246 — seven well-formed bullets, all previously
    # discarded because an explanatory sentence preceded them.
    body = (
        "## Files\n"
        "This issue touches the queue's overlap prediction and its tests:\n"
        "- coord/overlap_predict.py\n"
        "- tests/test_overlap_predict.py\n"
        "- coord/commands/drive_queue.py\n"
    )
    assert parse_declared_files(body) == [
        "coord/overlap_predict.py",
        "tests/test_overlap_predict.py",
        "coord/commands/drive_queue.py",
    ]


def test_prose_after_the_bullets_still_ends_the_block():
    # The asymmetry that makes shape 1's fix safe: prose BEFORE the first
    # entry is tolerated, but prose AFTER a real entry still terminates the
    # block exactly as before #3258 (see the pre-existing swallow test).
    body = (
        "## Files\n"
        "- coord/a.py\n"
        "This explains why, and then trails off without more paths.\n"
        "- coord/b.py\n"
    )
    assert parse_declared_files(body) == ["coord/a.py"]


def test_shape_2_multiple_comma_separated_paths_on_one_touch_bullet():
    # claude-coordinator#2305 — `_clean_path` took only the first token
    # ("Touch:") and discarded the five real paths behind it.
    body = (
        "## Files\n"
        "- Touch: `coord/progress.py`, `coord/usage.py`, `coord/failure_class.py`\n"
    )
    assert parse_declared_files(body) == [
        "coord/progress.py",
        "coord/usage.py",
        "coord/failure_class.py",
    ]


def test_shape_3_touch_and_forbidden_labels_are_asymmetric():
    # claude-coordinator#1708 — `Touch:` names files to declare; `Forbidden:`
    # names the opposite and must NEVER be read as a declaration.
    body = "## Files\nTouch: coord/a.py\nForbidden: coord/secrets.py\n"
    assert parse_declared_files(body) == ["coord/a.py"]


def test_shape_3_forbidden_only_declares_nothing_but_does_not_break_the_block():
    body = "## Files\nForbidden: coord/secrets.py\nTouch: coord/a.py\n"
    assert parse_declared_files(body) == ["coord/a.py"]


def test_shape_4_a_markdown_table_reads_the_first_column():
    # quadraui#192 — a `| File | Why |` table; the block consumer previously
    # handled bullets, fences and bare paths only.
    body = (
        "## Files\n"
        "| File | Why |\n"
        "| --- | --- |\n"
        "| `coord/a.py` | fixes the bug |\n"
        "| `coord/b.py` | its test |\n"
    )
    assert parse_declared_files(body) == ["coord/a.py", "coord/b.py"]


def test_an_all_dots_token_is_never_a_path():
    # A defensive tightening alongside the shape-2 comma split: a bare `...`
    # left over from a truncated list must not slip through as a path (it has
    # a "." but is not one).
    body = "## Files\n- Touch: `coord/a.py`, ...\n"
    assert parse_declared_files(body) == ["coord/a.py"]


# ── #3258: has_files_heading / malformed_files_warning ──────────────────────


def test_has_files_heading_true_for_heading_and_inline_forms():
    assert has_files_heading("## Files\n- a.py\n")
    assert has_files_heading("Files: a.py, b.py")
    assert not has_files_heading("This mentions coord/a.py in passing.")
    assert not has_files_heading(None)


def test_malformed_files_warning_fires_only_when_heading_present_but_empty():
    # The common case (no block at all) must stay silent — rule 3.
    assert malformed_files_warning("no files block here") == ""
    # A block that parses fine must also stay silent.
    assert malformed_files_warning("## Files\n- coord/a.py\n") == ""
    # A heading present but nothing recognisable beneath it: warn.
    warning = malformed_files_warning("## Files\nThis is just prose, no list.\n")
    assert warning != ""
    assert "#3258" in warning


def test_malformed_files_warning_is_silent_once_the_parser_is_widened():
    # Shapes 1-4 above now parse — so a real-world issue written in any of
    # those forms must NOT trigger the malformed warning.
    assert malformed_files_warning("## Files\nTouch: coord/a.py\n") == ""
    assert (
        malformed_files_warning("## Files\n| File |\n| --- |\n| coord/a.py |\n") == ""
    )


# ── overlap ──────────────────────────────────────────────────────────────────


def test_paths_overlap_is_exact_plus_declared_directories():
    assert paths_overlap("coord/a.py", "coord/a.py")
    assert not paths_overlap("coord/a.py", "coord/b.py")
    assert paths_overlap("coord/dashboard/", "coord/dashboard/app.py")
    assert paths_overlap("coord/dashboard/app.py", "coord/dashboard/")
    assert not paths_overlap("coord/a.py", "")


# ── #3395: direction ─────────────────────────────────────────────────────────


def test_overlap_would_run_before_is_false_when_appending_at_the_tail():
    # `new_position=None` is `enqueue_drive_queue`'s own "no --position given,
    # appends at the tail" contract — that can never be ahead of an entry
    # already sitting somewhere in the queue.
    assert overlap_would_run_before(None, 0) is False
    assert overlap_would_run_before(None, 99) is False


def test_overlap_would_run_before_compares_explicit_positions():
    assert overlap_would_run_before(0, 1) is True
    assert overlap_would_run_before(2, 1) is False
    # A tie resolves to "runs before": inserting AT an occupied slot pushes
    # the incumbent back one, so the newcomer is the one that ends up first.
    assert overlap_would_run_before(1, 1) is True


def test_overlap_would_run_before_accounts_for_the_targets_own_removal_when_repositioning():
    # #3395 review: `coord.state._move_drive_queue_entry_local` implements a
    # reposition as remove-then-reinsert — removing the target from its OLD
    # slot shifts every entry originally after it down by one index, before
    # the target is reinserted at the (clamped) destination. The raw
    # comparison above (no `previous_position`) is only correct for a
    # brand-new entry, where nothing was removed first.
    #
    # T at position 0, O at position 1, both declare the same file. Re-adding
    # T with --position 1 is a SWAP: O ends up dispatching first, T second —
    # so the correct edge is the ordinary forward one (T --after O), i.e.
    # this must resolve to False, even though the brand-new-entry (no
    # `previous_position`) comparison of the same two raw numbers says True.
    assert overlap_would_run_before(1, 1) is True  # brand-new entry: reverse
    assert overlap_would_run_before(1, 1, previous_position=0) is False

    # When `other`'s old slot was already AHEAD of the target's own old
    # slot, the target's removal never shifted it — the raw, unshifted
    # comparison already has the right answer baked in, so a non-`None`
    # `previous_position` changes nothing here. O at position 0, target's
    # own old slot at 2, target repositioned to 0: both end up wanting to
    # run first, so O (now pushed to second) must wait on the target.
    assert overlap_would_run_before(0, 0, previous_position=2) is True


def test_overlap_describe_reversed_names_the_incumbent_and_the_newcomer():
    overlap = Overlap(
        key=f"{REPO}#1090",
        source=SOURCE_DECLARED,
        files=("src/harness.rs", "src/tui_main/shell_app.rs"),
    )
    rendered = overlap.describe_reversed(f"{REPO}#1117")
    assert rendered.startswith(f"{REPO}#1090 --after {REPO}#1117 [declared]")
    assert "src/harness.rs" in rendered


def test_predicts_an_overlap_against_a_live_branch_footprint():
    footprint = Footprint(
        key=f"{REPO}#2230",
        issue_number=2230,
        files=("coord/drive_queue.py", "tests/test_drive_queue.py"),
        source=SOURCE_BRANCH,
        branch="issue-2230",
    )
    prediction = predict_overlap(["coord/drive_queue.py"], [footprint])
    assert prediction
    assert prediction.after_keys == (f"{REPO}#2230",)
    assert prediction.overlaps[0].files == ("coord/drive_queue.py",)
    assert "coord/drive_queue.py" in prediction.reason
    assert f"{REPO}#2230" in prediction.reason


def test_no_intersection_predicts_nothing():
    footprint = Footprint(
        key=f"{REPO}#1", issue_number=1, files=("coord/other.py",), source=SOURCE_BRANCH,
    )
    assert not predict_overlap(["coord/drive_queue.py"], [footprint])


def test_an_empty_candidate_list_is_no_prediction_at_all():
    footprint = Footprint(
        key=f"{REPO}#1", issue_number=1, files=("coord/a.py",), source=SOURCE_BRANCH,
    )
    prediction = predict_overlap([], [footprint])
    assert not prediction
    assert prediction.predicted_files == ()


def test_excluded_keys_never_become_pre_reqs():
    footprint = Footprint(
        key=f"{REPO}#7", issue_number=7, files=("coord/a.py",), source=SOURCE_BRANCH,
    )
    prediction = predict_overlap(
        ["coord/a.py"], [footprint], exclude_keys={f"{REPO}#7"}
    )
    assert not prediction


# ── #4304: changelog-fragment directories must not serialize unrelated rows ─


def test_is_fragment_directory_listing_classifies_pure_fragment_names():
    assert is_fragment_directory_listing(["3193.fixed.md", "3224.fixed.md"])


def test_is_fragment_directory_listing_ignores_a_readme():
    assert is_fragment_directory_listing(["README.md"])
    assert is_fragment_directory_listing([])


def test_is_fragment_directory_listing_false_for_an_ordinary_module_file():
    assert not is_fragment_directory_listing(["3193.fixed.md", "helpers.py"])
    assert not is_fragment_directory_listing(["conftest.py", "test_a.py"])


def test_is_fragment_directory_listing_false_when_a_subdir_is_present():
    # A subdirectory may hold tracked files of its own that a plain file
    # listing never sees — it disqualifies the directory outright, even
    # when the files visible at this level look fragment-shaped or the
    # level is otherwise empty (e.g. `crates/`, `packages/`, `src/`).
    assert not is_fragment_directory_listing(["README.md"], has_subdirs=True)
    assert not is_fragment_directory_listing([], has_subdirs=True)
    assert not is_fragment_directory_listing(["3193.fixed.md"], has_subdirs=True)


def test_fragment_directories_classifies_via_the_injected_listing_fetcher():
    result = fragment_directories(
        ["changelog.d/", "tests/"],
        GITHUB,
        "main",
        listing_fetcher=lambda repo, base, directory: {
            "changelog.d/": (["README.md"], False),
            "tests/": (["test_a.py", "test_b.py", "conftest.py"], False),
        }[directory],
    )
    assert result == frozenset({"changelog.d/"})


def test_fragment_directories_excludes_a_directory_whose_top_level_is_only_subdirs():
    # `list_repo_dir` returns only files and silently drops subdirectories,
    # so a dir-only tree (`crates/`, `packages/`, `src/`, a `tests/` split
    # into `tests/unit/` + `tests/acceptance/`) comes back with an empty (or
    # README-only) file listing. The fetcher must report the subdirectory so
    # this is NOT classified a fragment directory — it may hold real tracked
    # files further down.
    assert fragment_directories(
        ["crates/"], GITHUB, "main",
        listing_fetcher=lambda r, b, d: ([], True),
    ) == frozenset()
    assert fragment_directories(
        ["crates/"], GITHUB, "main",
        listing_fetcher=lambda r, b, d: (["README.md"], True),
    ) == frozenset()


def test_default_fragment_dir_listing_fetcher_reports_a_subdir_from_the_real_api_shape(
    monkeypatch,
):
    # Wires the production fetcher against `github_ops.list_repo_dir` /
    # `list_repo_subdirs` directly (rather than the injected test double
    # above) — the actual seam that was dropping subdirectories.
    from coord import github_ops

    monkeypatch.setattr(
        github_ops, "list_repo_dir", lambda repo, path, branch: ["README.md"],
    )
    monkeypatch.setattr(
        github_ops, "list_repo_subdirs", lambda repo, path, branch: ["unit", "acceptance"],
    )
    assert _default_fragment_dir_listing_fetcher(GITHUB, "main", "tests/") == (
        ["README.md"], True,
    )


def test_fragment_directories_fails_open_per_directory_on_a_raising_fetcher():
    def exploding(repo, base, directory):
        raise RuntimeError("gh exploded")

    assert fragment_directories(["changelog.d/"], GITHUB, "main", listing_fetcher=exploding) == (
        frozenset()
    )


def test_fragment_directories_fails_open_when_the_fetcher_returns_none():
    assert fragment_directories(
        ["changelog.d/"], GITHUB, "main", listing_fetcher=lambda r, b, d: None,
    ) == frozenset()


def test_fragment_directories_skips_non_directory_tokens():
    assert fragment_directories(
        ["changelog.d/3193.fixed.md"], GITHUB, "main",
        listing_fetcher=lambda r, b, d: (["README.md"], False),
    ) == frozenset()


def test_two_disjoint_added_fragment_files_give_no_edge():
    # Both branches ADD a different per-issue fragment file and otherwise
    # touch disjoint files — never a collision, fix or no fix, but this
    # confirms the `other_added`-aware matching agrees.
    footprint = Footprint(
        key=f"{REPO}#3193",
        issue_number=3193,
        files=("changelog.d/3193.fixed.md", "coord/other_b.py"),
        source=SOURCE_BRANCH,
        branch="issue-3193",
        added=frozenset({"changelog.d/3193.fixed.md"}),
    )
    prediction = predict_overlap(
        ["changelog.d/3224.fixed.md", "coord/other_a.py"], [footprint],
    )
    assert not prediction


def test_a_declared_bare_directory_does_not_match_another_branchs_added_fragment_file():
    # The real quadraui#3224 shape: the candidate's OWN `## Files` just
    # names the bare directory, and the OTHER side is a real in-flight
    # branch's ground-truth diff that ADDED one fragment file beneath it.
    # The directory rule used to match this every time (#4304's incident).
    footprint = Footprint(
        key=f"{REPO}#3193",
        issue_number=3193,
        files=("changelog.d/3193.fixed.md",),
        source=SOURCE_BRANCH,
        branch="issue-3193",
        added=frozenset({"changelog.d/3193.fixed.md"}),
    )
    assert not predict_overlap(["changelog.d/"], [footprint])


def test_two_branches_adding_the_same_fragment_path_still_overlap():
    footprint = Footprint(
        key=f"{REPO}#1",
        issue_number=1,
        files=("changelog.d/42.fixed.md",),
        source=SOURCE_BRANCH,
        branch="issue-1",
        added=frozenset({"changelog.d/42.fixed.md"}),
    )
    prediction = predict_overlap(["changelog.d/42.fixed.md"], [footprint])
    assert prediction
    assert prediction.overlaps[0].files == ("changelog.d/42.fixed.md",)


def test_both_declaring_the_bare_fragment_directory_gives_no_edge():
    # #4304: a base tree of only `changelog.d/README.md` classifies the
    # directory as fragment-only — two DECLARED (no branch yet) entries
    # both naming the bare directory must not chain against each other.
    footprint = Footprint(
        key=f"{REPO}#3193", issue_number=3193, files=("changelog.d/",), source=SOURCE_DECLARED,
    )
    prediction = predict_overlap(
        ["changelog.d/"], [footprint], fragment_directories=frozenset({"changelog.d/"}),
    )
    assert not prediction


def test_both_declaring_an_ordinary_directory_still_overlaps():
    # #2601's behaviour is unchanged for a directory NOT classified as a
    # fragment directory (`tests/`, or any directory with real shared
    # tracked files).
    footprint = Footprint(
        key=f"{REPO}#1", issue_number=1, files=("tests/",), source=SOURCE_DECLARED,
    )
    prediction = predict_overlap(["tests/"], [footprint])
    assert prediction
    assert prediction.overlaps[0].files == ("tests/",)
    # Even when SOME directory token happens to be a classified fragment
    # directory elsewhere, an unrelated ordinary one is untouched.
    prediction = predict_overlap(
        ["tests/"], [footprint], fragment_directories=frozenset({"changelog.d/"}),
    )
    assert prediction


def test_fragment_directory_drop_is_only_applied_to_declared_footprints():
    # A BRANCH footprint's directory-rule match is governed by its own
    # `added` set (see `_path_match`), never by `fragment_directories` —
    # a MODIFIED (not added) pre-existing file under a classified fragment
    # directory is still real, shared work and must still match.
    footprint = Footprint(
        key=f"{REPO}#1",
        issue_number=1,
        files=("changelog.d/README.md",),
        source=SOURCE_BRANCH,
        branch="issue-1",
        # Not in `added` — this branch only EDITED the README, didn't add it.
    )
    prediction = predict_overlap(
        ["changelog.d/"], [footprint], fragment_directories=frozenset({"changelog.d/"}),
    )
    assert prediction
    assert prediction.overlaps[0].files == ("changelog.d/",)


def test_fragment_drops_are_recorded_for_the_cli_explainability_note():
    footprint = Footprint(
        key=f"{REPO}#3193", issue_number=3193, files=("changelog.d/",), source=SOURCE_DECLARED,
    )
    prediction = predict_overlap(
        ["changelog.d/"], [footprint], fragment_directories=frozenset({"changelog.d/"}),
    )
    assert prediction.fragment_drops == ((f"{REPO}#3193", ("changelog.d/",)),)
    notes = fragment_directory_notes(prediction)
    assert len(notes) == 1
    assert f"{REPO}#3193" in notes[0]
    assert "changelog.d/" in notes[0]


def test_fragment_directory_notes_empty_when_nothing_was_dropped():
    assert fragment_directory_notes(predict_overlap(["coord/a.py"], [])) == []


def test_regression_rebuild_quadraui_3224_footprint_gives_no_fragment_edges():
    # #4304's own incident: `drive-queue add quadraui 3224` chained after
    # #3193/#3223/#3194/#3195/#3220/#3221, every edge a `changelog.d/`
    # directory-rule match against a different per-issue fragment file.
    # Rebuilding the shape against the first three must give NO overlaps
    # at all now, since the candidate's only declared file is the bare
    # directory and every one of these is a branch footprint that only
    # ADDED its own distinct fragment file.
    footprints = [
        Footprint(
            key=f"{REPO}#{n}",
            issue_number=n,
            files=(f"changelog.d/{n}.fixed.md",),
            source=SOURCE_BRANCH,
            branch=f"issue-{n}",
            added=frozenset({f"changelog.d/{n}.fixed.md"}),
        )
        for n in (3193, 3223, 3194)
    ]
    prediction = predict_overlap(["changelog.d/"], footprints)
    assert not prediction
    assert prediction.overlaps == ()


# ── #4304: ground truth — inflight_footprints' added-file fetcher ──────────


def test_inflight_footprints_record_which_files_were_added():
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])
    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: [
            "changelog.d/9.fixed.md", "coord/other.py",
        ],
        added_files_fetcher=lambda repo, base, head: ["changelog.d/9.fixed.md"],
    )
    assert prints[0].added == frozenset({"changelog.d/9.fixed.md"})


def test_inflight_footprints_added_set_is_intersected_with_the_real_diff():
    # A fetcher that (wrongly) reports an added path the diff itself never
    # listed must not leak into `added` — it is detail on top of the real
    # diff, not an independent source of truth.
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])
    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/a.py"],
        added_files_fetcher=lambda repo, base, head: ["coord/a.py", "coord/phantom.py"],
    )
    assert prints[0].added == frozenset({"coord/a.py"})


def test_a_raising_added_files_fetcher_leaves_the_footprint_intact():
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])

    def exploding(repo, base, head):
        raise RuntimeError("gh exploded")

    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/a.py"],
        added_files_fetcher=exploding,
    )
    assert [f.key for f in prints] == [f"{REPO}#9"]
    assert prints[0].added == frozenset()


def test_a_none_returning_added_files_fetcher_leaves_added_empty():
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])
    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/a.py"],
        added_files_fetcher=lambda repo, base, head: None,
    )
    assert prints[0].added == frozenset()


# ── #4154: surface-only intersections are not collisions ───────────────────


def test_a_surface_only_intersection_predicts_nothing():
    footprint = Footprint(
        key=f"{REPO}#1",
        issue_number=1,
        files=("tests/backend_method_ratchet.rs",),
        source=SOURCE_BRANCH,
    )
    prediction = predict_overlap(
        ["tests/backend_method_ratchet.rs"],
        [footprint],
        surface_paths=["tests/backend_method_ratchet.rs"],
    )
    assert not prediction


def test_a_partially_surface_intersection_still_predicts():
    # One of the two matched files is a real, uncovered collision — the
    # whole hit list (surface file included) is kept, not filtered down to
    # just the non-surface file.
    footprint = Footprint(
        key=f"{REPO}#1",
        issue_number=1,
        files=("tests/backend_method_ratchet.rs", "coord/drive_queue.py"),
        source=SOURCE_BRANCH,
    )
    prediction = predict_overlap(
        ["tests/backend_method_ratchet.rs", "coord/drive_queue.py"],
        [footprint],
        surface_paths=["tests/backend_method_ratchet.rs"],
    )
    assert prediction
    assert prediction.overlaps[0].files == (
        "tests/backend_method_ratchet.rs",
        "coord/drive_queue.py",
    )


def test_no_surface_paths_behaves_exactly_as_before():
    footprint = Footprint(
        key=f"{REPO}#1", issue_number=1, files=("coord/a.py",), source=SOURCE_BRANCH,
    )
    prediction = predict_overlap(["coord/a.py"], [footprint])
    assert prediction
    assert prediction.overlaps[0].files == ("coord/a.py",)


def test_surface_paths_honor_the_directory_overlap_rule():
    footprint = Footprint(
        key=f"{REPO}#1",
        issue_number=1,
        files=("scripts/baselines/backend_loc.json",),
        source=SOURCE_BRANCH,
    )
    prediction = predict_overlap(
        ["scripts/baselines/backend_loc.json"],
        [footprint],
        surface_paths=["scripts/baselines/"],
    )
    assert not prediction


def test_surface_covers_is_directed_not_bidirectional():
    # The surface is the specific file; a candidate declaring the whole
    # directory is NOT "covered" just because `paths_overlap` would match
    # both ways -- only the surface side is allowed to be the directory.
    assert not _surface_covers("scripts/", "scripts/backend_loc_baseline.json")
    # The forward direction (surface is the directory) still works.
    assert _surface_covers("scripts/backend_loc_baseline.json", "scripts/")
    # Exact match either way.
    assert _surface_covers("scripts/backend_loc_baseline.json", "scripts/backend_loc_baseline.json")


def test_a_coarse_directory_candidate_is_not_dropped_as_surface_only():
    # #4154 review: a candidate that declares the bare directory `scripts/`
    # overlaps a footprint that touches both the declared surface
    # (`scripts/backend_loc_baseline.json`) and real, non-surface work
    # (`scripts/deploy.py`). The old bidirectional check treated the
    # candidate's directory hit as "covered" by the surface file and
    # dropped the whole match -- hiding the genuine collision on
    # `scripts/deploy.py`.
    footprint = Footprint(
        key=f"{REPO}#1",
        issue_number=1,
        files=("scripts/deploy.py", "scripts/backend_loc_baseline.json"),
        source=SOURCE_BRANCH,
    )
    prediction = predict_overlap(
        ["scripts/"],
        [footprint],
        surface_paths=["scripts/backend_loc_baseline.json"],
    )
    assert prediction
    assert prediction.overlaps[0].files == ("scripts/",)


def test_a_coarse_directory_on_the_other_side_is_not_dropped_either():
    # The candidate declares the exact surface file; the OTHER side only
    # declares the bare directory `scripts/` (a coarse `## Files` entry on
    # a queued-but-unbranched sibling). That directory declaration could be
    # standing in for non-surface work this function never sees directly,
    # so the matched `other` path must also be covered before the hit is
    # dropped.
    footprint = Footprint(
        key=f"{REPO}#1",
        issue_number=1,
        files=("scripts/",),
        source=SOURCE_DECLARED,
    )
    prediction = predict_overlap(
        ["scripts/backend_loc_baseline.json"],
        [footprint],
        surface_paths=["scripts/backend_loc_baseline.json"],
    )
    assert prediction
    assert prediction.overlaps[0].files == ("scripts/backend_loc_baseline.json",)


def test_intersect_drop_rule_directly():
    # Every hit AND every matched `other` path covered -- dropped.
    assert _intersect(
        ["a/surface.json"], ["a/surface.json"], surface_paths=["a/surface.json"],
    ) == ()
    # A non-surface hit alongside a surface one -- kept in full.
    assert _intersect(
        ["a/surface.json", "a/real.py"],
        ["a/surface.json", "a/real.py"],
        surface_paths=["a/surface.json"],
    ) == ("a/surface.json", "a/real.py")


def test_intersect_no_surface_paths_given_zero_hits():
    assert _intersect(["a/x.py"], ["b/y.py"], surface_paths=["a/x.py"]) == ()


def test_intersect_every_hit_covered_but_by_different_surfaces():
    assert _intersect(
        ["a/one.json", "b/two.json"],
        ["a/one.json", "b/two.json"],
        surface_paths=["a/one.json", "b/two.json"],
    ) == ()


# ── shared_surface (#4226) ───────────────────────────────────────────────────


def test_shared_surface_finds_a_path_both_sides_declare():
    assert (
        shared_surface(
            ["coord/schema.py"],
            ["coord/schema.py", "coord/other.py"],
            ["coord/schema.py"],
        )
        == "coord/schema.py"
    )


def test_shared_surface_honors_directory_declarations():
    assert (
        shared_surface(
            ["scripts/baselines/one.json"],
            ["scripts/baselines/two.json"],
            ["scripts/baselines/"],
        )
        == "scripts/baselines/"
    )


def test_shared_surface_none_when_only_one_side_matches():
    assert shared_surface(
        ["coord/schema.py"], ["coord/unrelated.py"], ["coord/schema.py"],
    ) is None


def test_shared_surface_none_with_no_surface_paths():
    assert shared_surface(["a/x.py"], ["a/x.py"], []) is None


def test_shared_surface_returns_first_satisfied_surface_in_order():
    assert (
        shared_surface(
            ["a/one.json", "b/two.json"],
            ["a/one.json", "b/two.json"],
            ["b/two.json", "a/one.json"],
        )
        == "b/two.json"
    )


# ── #2603: an edge's PROVENANCE, not just its conclusion ────────────────────


def test_describe_shows_the_compared_branch_and_head_sha():
    footprint = Footprint(
        key=f"{REPO}#9",
        issue_number=9,
        files=("coord/a.py",),
        source=SOURCE_BRANCH,
        branch="issue-9",
        head_sha="a1b2c3d4e5f6",
    )
    prediction = predict_overlap(["coord/a.py"], [footprint])
    described = prediction.overlaps[0].describe()
    # The bare `[branch]` tag stays verbatim (existing callers match it as a
    # whole word) — the sha is additive detail appended after it.
    assert "[branch]" in described
    assert "issue-9" in described
    assert "a1b2c3d" in described  # first 7 chars of the sha, not the full 12
    assert "a1b2c3d4e5f6" not in described


def test_describe_omits_the_sha_when_it_could_not_be_fetched():
    footprint = Footprint(
        key=f"{REPO}#9", issue_number=9, files=("coord/a.py",),
        source=SOURCE_BRANCH, branch="issue-9",
    )
    prediction = predict_overlap(["coord/a.py"], [footprint])
    described = prediction.overlaps[0].describe()
    assert "issue-9" in described
    assert "@" not in described


def test_describe_flags_an_unconfirmed_liveness_check():
    # #2602's terminal check raised rather than confirming the branch was
    # still open — the footprint survived (fail-open), but describe() must
    # say so rather than reading identically to a confirmed-live edge.
    footprint = Footprint(
        key=f"{REPO}#9", issue_number=9, files=("coord/a.py",),
        source=SOURCE_BRANCH, branch="issue-9", liveness_checked=False,
    )
    prediction = predict_overlap(["coord/a.py"], [footprint])
    assert "liveness check failed" in prediction.overlaps[0].describe()


def test_describe_says_nothing_extra_when_liveness_was_confirmed():
    footprint = Footprint(
        key=f"{REPO}#9", issue_number=9, files=("coord/a.py",),
        source=SOURCE_BRANCH, branch="issue-9", liveness_checked=True,
    )
    prediction = predict_overlap(["coord/a.py"], [footprint])
    assert "liveness" not in prediction.overlaps[0].describe()


def test_declared_source_describe_has_no_branch_detail():
    # No wall clock in this module (see the module docstring) — a `declared`
    # overlap's cache-age note is the CLI layer's job, not describe()'s.
    footprint = Footprint(
        key=f"{REPO}#9", issue_number=9, files=("coord/a.py",),
        source=SOURCE_DECLARED, synced_at=123.0,
    )
    prediction = predict_overlap(["coord/a.py"], [footprint])
    described = prediction.overlaps[0].describe()
    assert described == f"{REPO}#9 [declared]: `coord/a.py`"


def test_reason_includes_the_candidates_own_declared_files():
    footprint = Footprint(
        key=f"{REPO}#7", issue_number=7, files=("coord/a.py",), source=SOURCE_BRANCH,
        branch="issue-7",
    )
    prediction = predict_overlap(["coord/a.py", "coord/b.py"], [footprint])
    # `coord/b.py` didn't collide with anything, but it is still part of
    # what THIS entry declared, and an operator reading the reason should be
    # able to see the full claim, not just the half that matched.
    assert "coord/a.py" in prediction.reason
    assert "coord/b.py" in prediction.reason


# ── fanout_warnings (#2601) ──────────────────────────────────────────────────


def _footprints_declaring_specific_files(count: int) -> list[Footprint]:
    return [
        Footprint(
            key=f"{REPO}#{100 + i}",
            issue_number=100 + i,
            files=(f"tests/test_{i}.py",),
            source=SOURCE_DECLARED,
        )
        for i in range(count)
    ]


def test_a_bare_directory_declaration_matching_many_entries_warns():
    footprints = _footprints_declaring_specific_files(FANOUT_WARN_THRESHOLD + 1)
    prediction = predict_overlap(["tests/"], footprints)
    assert len(prediction.overlaps) == FANOUT_WARN_THRESHOLD + 1

    warnings = fanout_warnings(prediction)
    assert len(warnings) == 1
    assert "`tests/`" in warnings[0]
    assert str(FANOUT_WARN_THRESHOLD + 1) in warnings[0]
    # The order is NOT touched by the warning — every edge is still applied.
    assert len(prediction.after_keys) == FANOUT_WARN_THRESHOLD + 1


def test_a_directory_declaration_at_or_under_the_threshold_does_not_warn():
    footprints = _footprints_declaring_specific_files(FANOUT_WARN_THRESHOLD)
    prediction = predict_overlap(["tests/"], footprints)
    assert fanout_warnings(prediction) == []


def test_a_specific_file_match_never_warns_regardless_of_count():
    footprints = [
        Footprint(
            key=f"{REPO}#{200 + i}",
            issue_number=200 + i,
            files=("coord/drive_queue.py",),
            source=SOURCE_DECLARED,
        )
        for i in range(FANOUT_WARN_THRESHOLD + 5)
    ]
    prediction = predict_overlap(["coord/drive_queue.py"], footprints)
    assert fanout_warnings(prediction) == []


def test_audit_details_carry_both_sides_of_the_claim():
    prediction = Prediction(
        predicted_files=("coord/a.py",),
        overlaps=(
            Overlap(key=f"{REPO}#7", source=SOURCE_BRANCH, files=("coord/a.py",), branch="b"),
        ),
    )
    details = prediction.audit_details()
    assert details["predicted_files"] == ["coord/a.py"]
    assert details["after"] == [f"{REPO}#7"]
    assert details["overlaps"][0]["files"] == ["coord/a.py"]
    assert details["overlaps"][0]["source"] == SOURCE_BRANCH


def test_audit_details_carry_provenance_for_later_readers(): # #2603
    prediction = Prediction(
        predicted_files=("coord/a.py",),
        overlaps=(
            Overlap(
                key=f"{REPO}#7", source=SOURCE_BRANCH, files=("coord/a.py",),
                branch="issue-7", head_sha="abc123", liveness_checked=False,
            ),
        ),
    )
    overlap_details = prediction.audit_details()["overlaps"][0]
    assert overlap_details["head_sha"] == "abc123"
    assert overlap_details["liveness_checked"] is False
    assert overlap_details["branch"] == "issue-7"


# ── gathering footprints ─────────────────────────────────────────────────────


def _assignment(**kw):
    base = {
        "type": "work",
        "status": "running",
        "repo_name": REPO,
        "branch": "issue-1",
        "issue_number": 1,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_inflight_includes_finished_but_unmerged_work():
    board = SimpleNamespace(
        active=[
            _assignment(issue_number=1, status="running", branch="issue-1"),
            # Worker done, PR still open — the exact case #1720's running-only
            # fence misses and both 2026-08-14 collisions actually hit.
            _assignment(issue_number=2, status="done", branch="issue-2"),
            _assignment(issue_number=3, status="merged", branch="issue-3"),
            _assignment(issue_number=4, type="review", branch="issue-4"),
            _assignment(issue_number=5, branch=""),
            _assignment(issue_number=6, repo_name="quadraui", branch="issue-6"),
        ],
    )
    numbers = {a.issue_number for a in inflight_assignments(board, REPO)}
    assert numbers == {1, 2}


def test_inflight_scans_the_completed_bucket_where_open_prs_actually_live():
    # `board.active` is running/pending ONLY (`_board_mapping._ACTIVE_STATUSES`),
    # so a finished worker whose PR is still open is in `completed`. Missing
    # that bucket would mean missing every collision this feature exists for.
    board = SimpleNamespace(
        active=[],
        completed=[
            _assignment(issue_number=2, status="done", branch="issue-2"),
            _assignment(issue_number=3, status="merged", branch="issue-3"),
            _assignment(issue_number=4, status="failed", branch="issue-4"),
            # #3931: a needs_decomposition row is terminal (LANDED_STATUSES)
            # exactly like refused_policy/refused_premise — its branch can
            # no longer collide with a newcomer.
            _assignment(issue_number=5, status="needs_decomposition", branch="issue-5"),
        ],
    )
    assert [a.issue_number for a in inflight_assignments(board, REPO)] == [2]


def test_inflight_excludes_the_issue_being_queued():
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])
    assert inflight_assignments(board, REPO, exclude_issue_number=9) == []


def test_inflight_footprints_read_the_real_diff():
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])
    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/drive_queue.py"],
    )
    assert [(f.key, f.files, f.source) for f in prints] == [
        (f"{REPO}#9", ("coord/drive_queue.py",), SOURCE_BRANCH)
    ]


def test_inflight_footprints_record_the_compared_head_sha():
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])
    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/drive_queue.py"],
        head_sha_fetcher=lambda repo, branch: f"sha-for-{branch}",
    )
    assert [f.head_sha for f in prints] == ["sha-for-issue-9"]
    assert prints[0].liveness_checked is True


def test_a_failed_head_sha_fetch_leaves_the_footprint_intact():
    # The sha is detail on top of a real diff, not a precondition for
    # trusting it — a failure here must not drop the footprint.
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])

    def exploding_sha(repo, branch):
        raise RuntimeError("gh exploded")

    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/drive_queue.py"],
        head_sha_fetcher=exploding_sha,
    )
    assert [f.key for f in prints] == [f"{REPO}#9"]
    assert prints[0].head_sha == ""


def test_a_terminal_checker_that_raises_marks_liveness_unchecked():
    # #2602 fails this open (still-in-flight) — #2603 records that the
    # openness was ASSUMED, not confirmed, so a reader downstream can tell
    # the two apart.
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])

    def exploding_checker(repo, issue, branch):
        raise RuntimeError("gh exploded")

    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/a.py"],
        terminal_checker=exploding_checker,
    )
    assert [f.key for f in prints] == [f"{REPO}#9"]
    assert prints[0].liveness_checked is False


def test_a_successful_terminal_checker_marks_liveness_checked():
    board = SimpleNamespace(active=[_assignment(issue_number=9, branch="issue-9")])
    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/a.py"],
        terminal_checker=lambda repo, issue, branch: False,
    )
    assert [f.key for f in prints] == [f"{REPO}#9"]
    assert prints[0].liveness_checked is True


def test_one_undiffable_branch_is_skipped_not_fatal():
    board = SimpleNamespace(
        active=[
            _assignment(issue_number=1, branch="issue-1"),
            _assignment(issue_number=2, branch="issue-2"),
        ],
    )

    def fetcher(repo, base, head):
        if head == "issue-1":
            raise RuntimeError("gh exploded")
        return ["coord/b.py"]

    prints = inflight_footprints(REPO, GITHUB, "main", board=board, diff_files_fetcher=fetcher)
    assert [f.key for f in prints] == [f"{REPO}#2"]


def test_an_unreadable_board_yields_no_footprints_rather_than_raising():
    class Exploding:
        @property
        def active(self):
            raise RuntimeError("board unreachable")

    assert inflight_footprints(REPO, GITHUB, "main", board=Exploding()) == []


# ── #2602: a landed branch is not a footprint candidate ─────────────────────
#
# `status == "done"` is deliberately still IN `inflight_assignments`'s output
# (that's the finished-but-unmerged case #2247 exists to catch) — but by the
# time `inflight_footprints` is about to trust that branch's diff, it must
# check whether the branch has ACTUALLY landed on GitHub already (a squash
# merge closes the issue/merges the PR well before the assignment's own
# `status` field catches up). A landed branch's diff is real but permanently
# stale, so it must never become a footprint.


def test_a_landed_done_status_branch_is_excluded_from_footprints():
    board = SimpleNamespace(
        active=[
            _assignment(issue_number=1, status="running", branch="issue-1"),
            # #144 in the incident: status still "done", but already merged
            # on GitHub — the reconcile flip to "merged" hasn't landed yet.
            _assignment(issue_number=2, status="done", branch="issue-2"),
        ],
    )
    fetched: list[str] = []

    def fetcher(repo, base, head):
        fetched.append(head)
        return ["coord/whatever.py"]

    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=fetcher,
        terminal_checker=lambda repo, issue, branch: issue == 2,
    )
    assert [f.key for f in prints] == [f"{REPO}#1"]
    # The landed branch's diff is never even fetched — no wasted compare call
    # and no chance its stale file list leaks into a footprint some other way.
    assert fetched == ["issue-1"]


def test_a_finished_but_unmerged_branch_still_becomes_a_footprint():
    board = SimpleNamespace(
        active=[_assignment(issue_number=2, status="done", branch="issue-2")],
    )
    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/a.py"],
        terminal_checker=lambda repo, issue, branch: False,
    )
    assert [f.key for f in prints] == [f"{REPO}#2"]


def test_the_default_terminal_checker_is_github_ops_work_is_terminal(monkeypatch):
    calls: list[tuple] = []

    def fake_work_is_terminal(repo_github, issue_number, branch, **kwargs):
        calls.append((repo_github, issue_number, branch))
        return issue_number == 2

    monkeypatch.setattr(
        "coord.github_ops.work_is_terminal", fake_work_is_terminal
    )
    board = SimpleNamespace(
        active=[
            _assignment(issue_number=1, status="running", branch="issue-1"),
            _assignment(issue_number=2, status="done", branch="issue-2"),
        ],
    )
    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/a.py"],
    )
    assert [f.key for f in prints] == [f"{REPO}#1"]
    assert (GITHUB, 2, "issue-2") in calls


def test_an_erroring_terminal_checker_fails_open_to_still_in_flight():
    board = SimpleNamespace(
        active=[_assignment(issue_number=2, status="done", branch="issue-2")],
    )

    def exploding_checker(repo, issue, branch):
        raise RuntimeError("gh exploded")

    prints = inflight_footprints(
        REPO, GITHUB, "main",
        board=board,
        diff_files_fetcher=lambda repo, base, head: ["coord/a.py"],
        terminal_checker=exploding_checker,
    )
    assert [f.key for f in prints] == [f"{REPO}#2"]


def test_declared_footprints_only_cover_issues_that_declared_something():
    bodies = {1: "## Files\n- coord/a.py\n", 2: "no declaration here"}
    prints = declared_footprints(
        [(REPO, 1), (REPO, 2)], lambda repo, number: bodies.get(number)
    )
    assert [(f.key, f.files, f.source) for f in prints] == [
        (f"{REPO}#1", ("coord/a.py",), SOURCE_DECLARED)
    ]


def test_declared_footprints_stamp_synced_at_via_the_fetcher(): # #2603
    bodies = {1: "## Files\n- coord/a.py\n"}
    prints = declared_footprints(
        [(REPO, 1)],
        lambda repo, number: bodies.get(number),
        synced_at_fetcher=lambda repo, number: 1000.0,
    )
    assert prints[0].synced_at == 1000.0


def test_declared_footprints_default_to_no_synced_at():
    # The default (`None`) leaves every footprint's `synced_at` unset —
    # identical to pre-#2603 behaviour when a caller doesn't wire one up.
    bodies = {1: "## Files\n- coord/a.py\n"}
    prints = declared_footprints([(REPO, 1)], lambda repo, number: bodies.get(number))
    assert prints[0].synced_at is None


def test_a_raising_synced_at_fetcher_still_yields_the_footprint():
    bodies = {1: "## Files\n- coord/a.py\n"}

    def exploding_fetcher(repo, number):
        raise RuntimeError("db unreachable")

    prints = declared_footprints(
        [(REPO, 1)],
        lambda repo, number: bodies.get(number),
        synced_at_fetcher=exploding_fetcher,
    )
    assert prints[0].key == f"{REPO}#1"
    assert prints[0].synced_at is None


def test_collect_candidate_files_prefers_the_declaration_over_extra_sources():
    files = collect_candidate_files(
        REPO, 1,
        lambda repo, number: "## Files\n- coord/declared.py\n",
        extra_sources=[lambda repo, number: ["coord/guessed.py"]],
    )
    assert files == ["coord/declared.py"]


def test_collect_candidate_files_falls_back_to_an_extra_source():
    files = collect_candidate_files(
        REPO, 1,
        lambda repo, number: "nothing declared",
        extra_sources=[lambda repo, number: ["`coord/guessed.py`"]],
    )
    assert files == ["coord/guessed.py"]


def test_collect_candidate_files_fails_open_when_the_body_cannot_be_read():
    def explode(repo, number):
        raise RuntimeError("no body")

    assert collect_candidate_files(REPO, 1, explode) == []


# ── measuring the predictor ──────────────────────────────────────────────────


def test_a_prediction_borne_out_by_the_real_diffs_is_confirmed():
    assert classify_outcome(
        ["coord/a.py"], ["coord/a.py", "coord/z.py"], ["coord/a.py"],
    ) == OUTCOME_CONFIRMED


def test_a_prediction_the_diffs_contradict_is_a_false_positive():
    assert classify_outcome(
        ["coord/a.py"], ["coord/x.py"], ["coord/y.py"],
    ) == OUTCOME_FALSE_POSITIVE


def test_an_unreadable_diff_is_unknown_never_a_false_positive():
    assert classify_outcome(["coord/a.py"], None, ["coord/a.py"]) == OUTCOME_UNKNOWN
    assert classify_outcome(["coord/a.py"], ["coord/a.py"], None) == OUTCOME_UNKNOWN


def test_precision_counts_only_scored_predictions():
    accuracy = tally([
        OUTCOME_CONFIRMED, OUTCOME_CONFIRMED, OUTCOME_FALSE_POSITIVE, OUTCOME_UNKNOWN,
    ])
    assert (accuracy.confirmed, accuracy.false_positive, accuracy.unknown) == (2, 1, 1)
    assert accuracy.precision == 2 / 3
    assert "false-positive" in accuracy.render()


def test_precision_is_unknown_before_anything_is_scoreable():
    accuracy = tally([OUTCOME_UNKNOWN])
    assert accuracy.precision is None
    assert "precision unknown" in accuracy.render()


def test_audit_rows_flatten_to_one_record_per_predicted_overlap():
    rows = predictions_from_audit([
        {
            "ts": 1.0,
            "repo": REPO,
            "issue": 2247,
            "details": {
                "overlaps": [
                    {"key": f"{REPO}#1", "source": SOURCE_BRANCH, "files": ["coord/a.py"]},
                    {"key": f"{REPO}#2", "source": SOURCE_DECLARED, "files": ["coord/b.py"]},
                ]
            },
        },
        {"ts": 2.0, "repo": REPO, "issue": None, "details": {}},
    ])
    assert [(r["key"], r["other_key"]) for r in rows] == [
        (f"{REPO}#2247", f"{REPO}#1"),
        (f"{REPO}#2247", f"{REPO}#2"),
    ]


def test_audit_rows_carry_provenance_through_to_the_flattened_record(): # #2603
    rows = predictions_from_audit([
        {
            "ts": 1.0,
            "repo": REPO,
            "issue": 2247,
            "details": {
                "overlaps": [
                    {
                        "key": f"{REPO}#1",
                        "source": SOURCE_BRANCH,
                        "branch": "issue-1",
                        "head_sha": "abc123",
                        "liveness_checked": False,
                        "files": ["coord/a.py"],
                    },
                ]
            },
        },
    ])
    assert rows[0]["branch"] == "issue-1"
    assert rows[0]["head_sha"] == "abc123"
    assert rows[0]["liveness_checked"] is False


def test_audit_rows_default_provenance_for_a_pre_2603_row():
    # A row recorded before #2603 shipped has no provenance keys at all —
    # flattening must not raise, and must default `liveness_checked` to
    # `True` (the pre-#2603 implicit assumption) rather than `False`.
    rows = predictions_from_audit([
        {
            "ts": 1.0,
            "repo": REPO,
            "issue": 2247,
            "details": {
                "overlaps": [
                    {"key": f"{REPO}#1", "source": SOURCE_BRANCH, "files": ["coord/a.py"]},
                ]
            },
        },
    ])
    assert rows[0]["branch"] == ""
    assert rows[0]["head_sha"] == ""
    assert rows[0]["synced_at"] is None
    assert rows[0]["liveness_checked"] is True
