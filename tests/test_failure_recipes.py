"""#4356: the persisted failure-recipe cache module itself — parsing,
matching, and append round-tripping. Wiring into
`coord.failure_triage.triage_failure` is covered in
``TestRecipeCacheRule`` in ``tests/test_failure_triage.py``.
"""

from __future__ import annotations

from pathlib import Path

from coord.failure_recipes import (
    DEFAULT_RECIPES_PATH,
    FailureRecipe,
    append_recipe,
    load_recipes,
    match_recipe,
    parse_recipes,
    render_recipe_markdown,
)

_SAMPLE = """# Failure recipes

Some intro prose that is not itself an entry.

## `every_scenario_is_registered_or_excluded_in_every_runner` (conformance_registration.rs)
**Signature:** test name match, any repo using the shared `ConformanceDriver` pattern.
**Diagnosis:** a new conformance scenario was added without registering it in one of the
driver runner lists this test enumerates.
**Fix template:** grep the diff for the new scenario's id/name; add it to the runner list(s)
missing it.
**Verify:** `cargo test -p <crate> --test conformance_registration` specifically.
**First seen:** quadracalc#115, 2026-12-10.

## `some_other_signature`
**Signature:** a second, unrelated entry.
**Diagnosis:** something else entirely.
**Fix template:** do the other thing.
**Verify:** `pytest tests/test_other.py`
**First seen:** otherrepo#1, 2026-01-01.
"""


class TestParseRecipes:
    def test_parses_both_entries(self) -> None:
        recipes = parse_recipes(_SAMPLE)
        assert [r.signature_token for r in recipes] == [
            "every_scenario_is_registered_or_excluded_in_every_runner",
            "some_other_signature",
        ]

    def test_fields_extracted_correctly(self) -> None:
        recipes = parse_recipes(_SAMPLE)
        recipe = recipes[0]
        assert "new conformance scenario was added" in recipe.diagnosis
        assert "grep the diff" in recipe.fix_template
        assert "cargo test -p <crate>" in recipe.verify
        assert recipe.first_seen == "quadracalc#115, 2026-12-10."
        assert recipe.heading_note == "conformance_registration.rs"

    def test_entry_missing_diagnosis_or_fix_template_is_skipped(self) -> None:
        text = (
            "## `broken_entry`\n"
            "**Signature:** incomplete.\n"
            "**Verify:** `pytest`\n"
        )
        assert parse_recipes(text) == ()

    def test_empty_text_yields_no_recipes(self) -> None:
        assert parse_recipes("") == ()

    def test_prose_with_no_heading_yields_no_recipes(self) -> None:
        assert parse_recipes("just some words, no ## headings at all") == ()


class TestMatchRecipe:
    def test_matches_on_substring_in_error_text(self) -> None:
        recipes = parse_recipes(_SAMPLE)
        text = (
            "test conformance_registration::"
            "every_scenario_is_registered_or_excluded_in_every_runner ... FAILED"
        )
        match = match_recipe(text, recipes)
        assert match is not None
        assert match.signature_token == "every_scenario_is_registered_or_excluded_in_every_runner"

    def test_no_match_returns_none(self) -> None:
        recipes = parse_recipes(_SAMPLE)
        assert match_recipe("totally unrelated failure text", recipes) is None

    def test_none_text_returns_none(self) -> None:
        recipes = parse_recipes(_SAMPLE)
        assert match_recipe(None, recipes) is None

    def test_empty_recipes_returns_none(self) -> None:
        assert match_recipe("anything at all", ()) is None

    def test_first_match_in_file_order_wins(self) -> None:
        recipes = parse_recipes(_SAMPLE)
        text = (
            "every_scenario_is_registered_or_excluded_in_every_runner and "
            "some_other_signature both appear here"
        )
        match = match_recipe(text, recipes)
        assert match is not None
        assert match.signature_token == "every_scenario_is_registered_or_excluded_in_every_runner"


class TestLoadRecipes:
    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        assert load_recipes(tmp_path / "does_not_exist.md") == ()

    def test_loads_from_a_real_file(self, tmp_path: Path) -> None:
        path = tmp_path / "recipes.md"
        path.write_text(_SAMPLE, encoding="utf-8")
        recipes = load_recipes(path)
        assert len(recipes) == 2

    def test_default_path_points_at_the_seeded_cache(self) -> None:
        assert DEFAULT_RECIPES_PATH.name == "FAILURE_RECIPES.md"
        recipes = load_recipes()
        assert any(
            r.signature_token == "every_scenario_is_registered_or_excluded_in_every_runner"
            for r in recipes
        )


class TestRenderAndAppend:
    def test_render_round_trips_through_parse(self) -> None:
        recipe = FailureRecipe(
            signature_token="my_signature",
            heading_note="some_file.rs",
            diagnosis="diagnosis text here.",
            fix_template="fix template text here.",
            verify="run the tests",
            first_seen="somerepo#42, 2026-12-10.",
        )
        rendered = render_recipe_markdown(recipe)
        parsed = parse_recipes(rendered)
        assert len(parsed) == 1
        assert parsed[0] == recipe

    def test_append_to_missing_file_creates_it(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "recipes.md"
        recipe = FailureRecipe(
            signature_token="fresh_signature",
            heading_note="",
            diagnosis="diagnosis.",
            fix_template="fix it.",
            verify="",
            first_seen="repo#1, 2026-12-10.",
        )
        append_recipe(recipe, path=path)
        assert path.exists()
        loaded = load_recipes(path)
        assert len(loaded) == 1
        assert loaded[0].signature_token == "fresh_signature"

    def test_append_preserves_existing_entries(self, tmp_path: Path) -> None:
        path = tmp_path / "recipes.md"
        path.write_text(_SAMPLE, encoding="utf-8")
        new_recipe = FailureRecipe(
            signature_token="brand_new_signature",
            heading_note="",
            diagnosis="a fresh diagnosis.",
            fix_template="a fresh fix.",
            verify="",
            first_seen="repo#99, 2026-12-10.",
        )
        append_recipe(new_recipe, path=path)
        loaded = load_recipes(path)
        assert [r.signature_token for r in loaded] == [
            "every_scenario_is_registered_or_excluded_in_every_runner",
            "some_other_signature",
            "brand_new_signature",
        ]
