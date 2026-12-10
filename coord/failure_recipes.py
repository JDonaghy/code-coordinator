"""Persisted failure-recipe cache (#4356), in front of the per-occurrence
triage classifier.

WHY THIS EXISTS. `coord.failure_triage.triage_failure` (#4093) already has a
deterministic "mechanical" rule plus a cheap-model fallback, but every
occurrence of the SAME failure shape — a known test-name/error signature
that recurs by design (e.g. a repo-wide registration-completeness check that
trips every time a new case is added without being wired in) — still pays
for a fresh classification. This module is a small, append-only, human- and
model-readable markdown cache of signatures already diagnosed once, checked
BEFORE the model tier (and ahead of the generic pattern-based mechanical
rule, since an exact known signature is more authoritative than a guess):
a match short-circuits straight to a ``mechanical`` verdict with the
diagnosis and fix template already in hand, spending no classification
call at all.

The cache is prose on purpose — the fix template IS the ``--guidance``/
briefing text a mechanic leg receives, with no serialization step, and it
stays directly appendable (:func:`append_recipe`) and human-skimmable
without touching code or going through a review for a logic change: it is
data, never control flow. :data:`DEFAULT_RECIPES_PATH` lives at
``coord/docs/FAILURE_RECIPES.md`` — deliberately NOT under the repo's
top-level ``docs/`` (reserved for coordinator-only shared documentation);
this file is append-only per-signature data a worker/mechanic leg writes to
routinely, not shared narrative docs.

Never raises: a missing, empty, or malformed cache file degrades to "no
recipes" (:func:`load_recipes` returns ``()``), which `coord.failure_triage`
treats exactly like today's "fall through to the next tier" behaviour —
never a worse outcome than before this module existed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

#: Where the cache lives by default — see this module's own docstring for
#: why it is NOT under the repo's top-level ``docs/``.
DEFAULT_RECIPES_PATH = Path(__file__).resolve().parent / "docs" / "FAILURE_RECIPES.md"

#: Every recipe entry's required bold-field labels, in the order a
#: well-formed entry carries them. ``Signature`` is kept for the human
#: reader's benefit (a free-text note on scope/applicability) — this
#: module's own matching is on the heading's backtick token alone, never on
#: this field's text.
_FIELD_LABELS = ("Signature", "Diagnosis", "Fix template", "Verify", "First seen")

_HEADING_RE = re.compile(r"^##\s+`([^`]+)`[^\n]*$", re.MULTILINE)
_FIELD_RE = re.compile(
    r"\*\*(?P<field>" + "|".join(re.escape(label) for label in _FIELD_LABELS) + r"):\*\*"
    r"\s*(?P<value>.*?)(?=\n\s*\*\*(?:" + "|".join(re.escape(label) for label in _FIELD_LABELS)
    + r"):\*\*|\Z)",
    re.DOTALL,
)


@dataclass(frozen=True)
class FailureRecipe:
    """One cached signature → diagnosis/fix-template entry.

    ``signature_token`` is the literal substring :func:`match_recipe` looks
    for in a failure's extracted error text — the heading's backtick token,
    e.g. a test function name. ``heading_note`` is the heading's own
    trailing free text (a filename/context hint for the human reader,
    carried through for :func:`render_recipe_markdown` round-tripping but
    not consulted by matching).
    """

    signature_token: str
    heading_note: str
    diagnosis: str
    fix_template: str
    verify: str
    first_seen: str

    def to_dict(self) -> dict:
        return {
            "signature_token": self.signature_token,
            "heading_note": self.heading_note,
            "diagnosis": self.diagnosis,
            "fix_template": self.fix_template,
            "verify": self.verify,
            "first_seen": self.first_seen,
        }


def _parse_block(token: str, heading_note: str, block: str) -> FailureRecipe | None:
    fields: dict[str, str] = {}
    for m in _FIELD_RE.finditer(block):
        fields[m.group("field")] = " ".join(m.group("value").split())
    # A recipe missing its diagnosis or fix template is unusable as a
    # verdict — skip it (never raise) rather than hand a caller a half
    # entry that would render as empty guidance.
    if not fields.get("Diagnosis") or not fields.get("Fix template"):
        return None
    return FailureRecipe(
        signature_token=token,
        heading_note=heading_note,
        diagnosis=fields.get("Diagnosis", ""),
        fix_template=fields.get("Fix template", ""),
        verify=fields.get("Verify", ""),
        first_seen=fields.get("First seen", ""),
    )


def parse_recipes(text: str) -> tuple[FailureRecipe, ...]:
    """Parse every well-formed ``## `token` ...`` entry out of *text*.

    An entry missing its ``Diagnosis``/``Fix template`` fields is skipped
    (see :func:`_parse_block`) rather than raising — one malformed entry
    (a hand-edit typo) must not take down every other cached recipe.
    """
    headings = list(_HEADING_RE.finditer(text))
    recipes: list[FailureRecipe] = []
    for i, m in enumerate(headings):
        token = m.group(1)
        heading_line = m.group(0)
        heading_note = heading_line.split("`", 2)[-1].strip()
        if heading_note.startswith("(") and heading_note.endswith(")"):
            heading_note = heading_note[1:-1].strip()
        block_start = m.end()
        block_end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        recipe = _parse_block(token, heading_note, text[block_start:block_end])
        if recipe is not None:
            recipes.append(recipe)
    return tuple(recipes)


def load_recipes(path: Path | str | None = None) -> tuple[FailureRecipe, ...]:
    """Load every recipe from *path* (default :data:`DEFAULT_RECIPES_PATH`).

    Returns ``()`` — "no recipes available" — for a missing file, an
    unreadable one, or one with no well-formed entries. Never raises.
    """
    target = Path(path) if path is not None else DEFAULT_RECIPES_PATH
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return ()
    return parse_recipes(text)


def match_recipe(
    text: str | None, recipes: Sequence[FailureRecipe],
) -> FailureRecipe | None:
    """The first *recipes* entry whose ``signature_token`` literally occurs
    in *text* (e.g. a failure's extracted error text), or ``None``.

    Plain substring matching, deliberately: signature tokens are curated,
    specific identifiers (a test function name, a distinctive error
    phrase) — not a regex a hand-edited entry could get subtly wrong.
    Checked in file order, so an operator who wants a more specific entry
    to win over a more general one can order the file accordingly.
    """
    if not text:
        return None
    for recipe in recipes:
        if recipe.signature_token and recipe.signature_token in text:
            return recipe
    return None


def render_recipe_markdown(recipe: FailureRecipe) -> str:
    """The exact ``## `token` ...`` block :func:`append_recipe` writes —
    also used by this module's own tests to round-trip
    :func:`parse_recipes`."""
    heading = f"## `{recipe.signature_token}`"
    if recipe.heading_note:
        heading += f" ({recipe.heading_note})"
    lines = [
        heading,
        f"**Signature:** {recipe.signature_token}",
        f"**Diagnosis:** {recipe.diagnosis}",
        f"**Fix template:** {recipe.fix_template}",
        f"**Verify:** {recipe.verify}",
        f"**First seen:** {recipe.first_seen}",
    ]
    return "\n".join(lines) + "\n"


def append_recipe(recipe: FailureRecipe, *, path: Path | str | None = None) -> None:
    """Append *recipe* to *path* (default :data:`DEFAULT_RECIPES_PATH`).

    For a future triage/mechanic leg that resolves a genuinely novel
    ``mechanical``-bucket failure to record its own diagnosis back into the
    cache, the same way a human operator would note it down — no wiring
    into any dispatch path exists yet (same "no production caller" posture
    `coord.failure_triage` itself shipped with before #4095 wired a caller
    in); this is the API a future caller uses to do that.

    Creates *path*'s parent directory if missing. Always separates the new
    entry from existing content with a blank line, including on a file that
    does not yet end in one.
    """
    target = Path(path) if path is not None else DEFAULT_RECIPES_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    block = render_recipe_markdown(recipe)
    existing = target.read_text(encoding="utf-8") if target.exists() else ""
    if existing and not existing.endswith("\n\n"):
        block = ("\n" if not existing.endswith("\n") else "") + "\n" + block
    target.write_text(existing + block, encoding="utf-8")
