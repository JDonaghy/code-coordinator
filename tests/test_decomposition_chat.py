"""Tests for the decomposition-chat seed builder, machine picker, mode
selection, and dispatcher (#2533, ms-67 contract §4c; #2750, IL-4 — the
ask/propose/decompose intake loop)."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from coord import decomposition_chat
from coord.agent import (
    AssignmentSpec,
    DECOMPOSITION_CHAT_ATTENDED_DENY_COMMANDS,
    DECOMPOSITION_CHAT_DENY_COMMANDS,
    DECOMPOSITION_CHAT_SYSTEM_PROMPT,
    WRITE_CAPABLE_SPEC_TYPES,
    default_worker_command,
)
from coord.config import Config
from coord.models import Machine, Repo


@pytest.fixture(autouse=True)
def _stub_external_io(monkeypatch):
    """Every `dispatch_decomposition_chat` call now also runs #2750's mode
    selection (`_repo_is_greenfield`, which shells out to real `gh api`
    subprocess calls via `coord.github_ops`) and fetches the running-context
    ledger (`fetch_running_context`, a real local `coord.db` read). Neither
    is hermetic, and neither is what most of the tests below are
    exercising — stub the low-level `github_ops` calls to a fixed "repo has
    real product history beyond what `coord repo create` seeds" answer (so
    `_repo_is_greenfield` itself still runs its real logic, just
    network-free) and the ledger fetch to "no ledger yet", so most tests
    stay fast and deterministic. Tests that specifically exercise
    `_repo_is_greenfield`/`select_discuss_mode`/the ledger render override
    these locally.
    """
    monkeypatch.setattr("coord.github_ops.get_branch_sha", lambda repo, branch: "deadbeef")
    monkeypatch.setattr(
        "coord.github_ops.list_repo_dir",
        lambda repo, path, branch: ["README.md", "CLAUDE.md", "app.py"] if path == "" else [],
    )
    monkeypatch.setattr("coord.github_ops.list_repo_subdirs", lambda repo, path, branch: [])
    monkeypatch.setattr(decomposition_chat, "fetch_running_context", lambda submission_id: {})


def _machine(name: str, repos: list[str], host: str = "host") -> Machine:
    return Machine(
        name=name,
        host=host,
        capabilities=[],
        repos=repos,
        repo_paths={r: f"/tmp/{r}" for r in repos},
    )


def _repo(name: str, github: str | None = None, depends_on: list[str] | None = None) -> Repo:
    return Repo(name=name, github=github or f"acme/{name}", depends_on=depends_on or [])


SUBMISSION = {
    "submission_id": "sub_2f6a1c",
    "client": "Heuron Technologies",
    "project_id": "proj_9f2a",
    "project_label": "Portal redesign",
    "outcome": "Customers can self-serve a billing address change.",
    "audience": "Existing subscription customers",
    "done_definition": "Customer edits and saves a new billing address.",
    "constraints": "Must reuse the existing Stripe customer object.",
    "repos": ["api"],
    "received_at": "2026-08-18T09:14:00Z",
    "signoff_status": "approved",
}


# ── pick_decomposition_chat_machine ──────────────────────────────────────────


def test_pick_machine_requires_every_mapped_repo():
    only_api = _machine("a", ["api"])
    both = _machine("b", ["api", "web"])
    cfg = Config(repos=[_repo("api"), _repo("web")], machines=[only_api, both])
    picked = decomposition_chat.pick_decomposition_chat_machine(cfg, ["api", "web"])
    assert picked is both, "must skip a machine that only covers SOME of the mapped repos"


def test_pick_machine_returns_none_when_no_common_machine():
    a = _machine("a", ["api"])
    b = _machine("b", ["web"])
    cfg = Config(repos=[_repo("api"), _repo("web")], machines=[a, b])
    assert decomposition_chat.pick_decomposition_chat_machine(cfg, ["api", "web"]) is None


def test_pick_machine_returns_none_for_empty_repos():
    cfg = Config(repos=[], machines=[_machine("a", ["api"])])
    assert decomposition_chat.pick_decomposition_chat_machine(cfg, []) is None


def test_pick_machine_skips_paused_machines():
    a = _machine("a", ["api"])
    cfg = Config(repos=[_repo("api")], machines=[a])
    with patch("coord.machine_pause.paused_set", return_value={"a"}):
        assert decomposition_chat.pick_decomposition_chat_machine(cfg, ["api"]) is None


def test_pick_machine_single_repo_still_works():
    a = _machine("a", ["api"])
    cfg = Config(repos=[_repo("api")], machines=[a])
    assert decomposition_chat.pick_decomposition_chat_machine(cfg, ["api"]) is a


# ── build_decomposition_chat_briefing ───────────────────────────────────────


def test_briefing_includes_the_four_submission_fields():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="- api (acme/api): depends_on=(none); machines=a",
        discuss=False,
        discuss_reason="well-specified",
    )
    assert SUBMISSION["outcome"] in out
    assert SUBMISSION["audience"] in out
    assert SUBMISSION["done_definition"] in out
    assert SUBMISSION["constraints"] in out


def test_briefing_includes_repos_and_topology():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="- api (acme/api): depends_on=(none); machines=a",
        discuss=False,
        discuss_reason="well-specified",
    )
    assert "api" in out
    assert "depends_on" in out


def test_briefing_mentions_the_write_commands():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="(none)",
        discuss=False,
        discuss_reason="well-specified",
    )
    assert "coord issue create" in out
    assert "coord drive-queue add" in out
    assert "coord portal link" in out


# ── #2750 (IL-4): MODE line + running-context section on the briefing ──────


def test_briefing_mode_line_file_states_mode_and_reason():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="(none)",
        discuss=False,
        discuss_reason="everything is captured",
    )
    assert out.startswith("MODE: FILE — everything is captured")
    # FILE mode keeps the original decompose-straight-through instruction.
    assert "oracle-loop-shaped" in out
    assert "Ask / Propose / Decompose" not in out


def test_briefing_mode_line_discuss_states_mode_and_reason():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="(none)",
        discuss=True,
        discuss_reason="under-specified: audience is missing",
    )
    assert out.startswith("MODE: DISCUSS — under-specified: audience is missing")
    assert "Ask / Propose / Decompose" in out


def test_briefing_includes_custom_running_context_section():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="(none)",
        discuss=True,
        discuss_reason="x",
        running_context_section="RUNNING CONTEXT (from the portal ledger):\n\nTOTALLY_UNIQUE_MARKER",
    )
    assert "TOTALLY_UNIQUE_MARKER" in out


def test_briefing_default_running_context_when_none_given():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="(none)",
        discuss=False,
        discuss_reason="x",
    )
    assert "first iteration" in out


# ── #2750 (IL-4): mode selection ────────────────────────────────────────────


def test_field_missing_true_for_none_empty_and_sentinel():
    assert decomposition_chat._field_missing(None) is True
    assert decomposition_chat._field_missing("") is True
    assert decomposition_chat._field_missing("   ") is True
    assert decomposition_chat._field_missing(decomposition_chat.NOT_CAPTURED_SENTINEL) is True
    assert decomposition_chat._field_missing(f"  {decomposition_chat.NOT_CAPTURED_SENTINEL}  ") is True


def test_field_missing_true_for_portal_real_full_sentinel_string():
    """#2864 bug 1: the portal never sends the bare sentinel — it's the
    leading clause of a longer sentence, em dash and all. This is the
    verbatim string the live portal sent for SUB-1EA1D3's `done_definition`
    and `audience`."""
    real = (
        "Not captured at first contact — this came in through the contact "
        "form, so it still needs to be agreed with the customer."
    )
    assert decomposition_chat._field_missing(real) is True


def test_field_missing_true_for_case_and_whitespace_variants():
    assert decomposition_chat._field_missing("  not   CAPTURED at First Contact  ") is True
    assert decomposition_chat._field_missing("NOT CAPTURED AT FIRST CONTACT — extra tail") is True


def test_field_missing_false_for_real_content():
    assert decomposition_chat._field_missing("Existing subscription customers") is False


def test_field_missing_false_when_sentinel_only_mentioned_mid_sentence():
    """A prefix match must not fire when the phrase merely appears somewhere
    inside otherwise-real content — only a leading match means "missing"."""
    mid_sentence = (
        "The client said this was Not captured at first contact previously, "
        "but confirmed today: existing subscription customers only."
    )
    assert decomposition_chat._field_missing(mid_sentence) is False


def test_repo_is_greenfield_true_when_unmapped():
    cfg = Config(repos=[], machines=[])
    assert decomposition_chat._repo_is_greenfield(cfg, "nope") is True


def test_repo_is_greenfield_true_when_no_commits():
    cfg = Config(repos=[_repo("api")], machines=[])
    with patch("coord.github_ops.get_branch_sha", return_value=None):
        assert decomposition_chat._repo_is_greenfield(cfg, "api") is True


def test_repo_is_greenfield_true_when_commits_but_no_claude_md():
    cfg = Config(repos=[_repo("api")], machines=[])
    with patch("coord.github_ops.get_branch_sha", return_value="deadbeef"), patch(
        "coord.github_ops.list_repo_dir", return_value=["README.md"]
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]):
        assert decomposition_chat._repo_is_greenfield(cfg, "api") is True


def test_repo_is_greenfield_true_when_only_seeded_files():
    """#2864 bug 2: a repo whose default branch contains only what `coord
    repo create` itself seeds (README.md, CLAUDE.md, the CI workflow,
    .githooks/*) must still read as greenfield — `coord repo create`'s own
    genesis commit must never defeat the mode selector it's supposed to
    feed into."""
    cfg = Config(repos=[_repo("api")], machines=[])

    def _list_dir(repo, path, branch):
        return {
            "": ["README.md", "CLAUDE.md"],
            ".github": [],
            ".github/workflows": ["ci.yml"],
            ".githooks": ["_lib.sh", "post-checkout", "post-commit", "post-merge"],
        }.get(path, [])

    def _list_subdirs(repo, path, branch):
        return {
            "": [".github", ".githooks"],
            ".github": ["workflows"],
        }.get(path, [])

    with patch("coord.github_ops.get_branch_sha", return_value="deadbeef"), patch(
        "coord.github_ops.list_repo_dir", side_effect=_list_dir
    ), patch("coord.github_ops.list_repo_subdirs", side_effect=_list_subdirs):
        assert decomposition_chat._repo_is_greenfield(cfg, "api") is True


def test_repo_is_greenfield_false_when_commits_and_claude_md():
    cfg = Config(repos=[_repo("api")], machines=[])
    with patch("coord.github_ops.get_branch_sha", return_value="deadbeef"), patch(
        "coord.github_ops.list_repo_dir",
        return_value=["README.md", "CLAUDE.md", "app.py"],
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]):
        assert decomposition_chat._repo_is_greenfield(cfg, "api") is False


# ── #2997: HOUSE STACK — brief the intake session with the fleet's stack ────


def test_repo_stack_signals_empty_on_lookup_failure():
    """Degrades gracefully: a repo lookup that raises (not a clean 404, some
    other `gh` failure) must contribute nothing rather than crash the whole
    briefing build."""
    with patch("coord.github_ops.list_repo_dir", side_effect=RuntimeError("boom")):
        assert decomposition_chat._repo_stack_signals("acme/api", "main") == []


def test_repo_stack_signals_empty_when_nothing_recognisable():
    with patch(
        "coord.github_ops.list_repo_dir",
        return_value=["README.md", "notes.txt"],
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]):
        assert decomposition_chat._repo_stack_signals("acme/api", "main") == []


def test_repo_stack_signals_detects_root_marker_files():
    with patch(
        "coord.github_ops.list_repo_dir",
        return_value=["README.md", "Cargo.toml"],
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]):
        signals = decomposition_chat._repo_stack_signals("acme/tui", "main")
    assert any("Rust" in s for s in signals)


def test_repo_stack_signals_detects_cloudflare_pages_workflow():
    def _list_dir(repo, path, branch):
        return {
            "": ["README.md", "package.json"],
            ".github/workflows": ["deploy-cloudflare.yml", "ci.yml"],
        }.get(path, [])

    def _list_subdirs(repo, path, branch):
        return {"": [".github"], ".github": ["workflows"]}.get(path, [])

    with patch("coord.github_ops.list_repo_dir", side_effect=_list_dir), patch(
        "coord.github_ops.list_repo_subdirs", side_effect=_list_subdirs
    ):
        signals = decomposition_chat._repo_stack_signals("acme/natal-chart", "main")
    assert any("Cloudflare Pages deploy" in s for s in signals)


def test_repo_stack_signals_detects_wrangler_bindings():
    with patch(
        "coord.github_ops.list_repo_dir",
        return_value=["wrangler.toml"],
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]), patch(
        "coord.github_ops.get_repo_file",
        return_value='[[d1_databases]]\nbinding = "DB"\n\n[[r2_buckets]]\nbinding = "ASSETS"\n',
    ):
        signals = decomposition_chat._repo_stack_signals("acme/coord-portal", "main")
    assert any("Cloudflare D1" in s for s in signals)
    assert any("Cloudflare R2" in s for s in signals)


def test_repo_stack_signals_detects_claude_md_keyword():
    with patch(
        "coord.github_ops.list_repo_dir",
        return_value=["CLAUDE.md"],
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]), patch(
        "coord.github_ops.get_repo_file",
        return_value="This repo deploys via Cloudflare Access for authentication.",
    ):
        signals = decomposition_chat._repo_stack_signals("acme/coord-portal", "main")
    assert any("Cloudflare Access" in s for s in signals)


def test_house_stack_context_empty_when_no_repo_has_signals():
    cfg = Config(repos=[_repo("api")], machines=[])
    with patch("coord.github_ops.list_repo_dir", return_value=["README.md"]), patch(
        "coord.github_ops.list_repo_subdirs", return_value=[]
    ):
        out = decomposition_chat.house_stack_context(cfg, exclude_repos=[])
    assert "no recognisable stack/deploy signal" in out


def test_house_stack_context_excludes_the_submission_own_mapped_repos():
    """The point is "what does the REST of the fleet run" — the submission's
    own mapped repo(s) must not appear in the per-repo list even when they
    themselves show a signal."""
    cfg = Config(
        repos=[_repo("greenfield-app"), _repo("coord-portal")], machines=[]
    )

    def _list_dir(repo, path, branch):
        if path == "":
            return ["wrangler.toml"] if repo == "acme/coord-portal" else ["package.json"]
        return []

    with patch("coord.github_ops.list_repo_dir", side_effect=_list_dir), patch(
        "coord.github_ops.list_repo_subdirs", return_value=[]
    ), patch("coord.github_ops.get_repo_file", return_value=""):
        out = decomposition_chat.house_stack_context(cfg, exclude_repos=["greenfield-app"])
    assert "coord-portal" in out
    assert "greenfield-app" not in out


def test_house_stack_context_names_the_preview_gate_when_cloudflare_seen():
    """#2997 acceptance: a session choosing a stack must SEE the
    `enqueue-preview`/Pages-preview coupling, not just a generic Cloudflare
    mention."""
    cfg = Config(repos=[_repo("coord-portal")], machines=[])
    with patch(
        "coord.github_ops.list_repo_dir", return_value=["wrangler.toml"]
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]), patch(
        "coord.github_ops.get_repo_file", return_value=""
    ):
        out = decomposition_chat.house_stack_context(cfg, exclude_repos=[])
    assert "enqueue-preview" in out
    assert "Cloudflare Pages PREVIEW" in out


def test_house_stack_context_no_preview_gate_line_without_cloudflare_signal():
    cfg = Config(repos=[_repo("tui")], machines=[])
    with patch(
        "coord.github_ops.list_repo_dir", return_value=["Cargo.toml"]
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]):
        out = decomposition_chat.house_stack_context(cfg, exclude_repos=[])
    assert "enqueue-preview" not in out


def test_house_stack_context_frames_itself_as_context_not_mandate():
    cfg = Config(repos=[_repo("coord-portal")], machines=[])
    with patch(
        "coord.github_ops.list_repo_dir", return_value=["wrangler.toml"]
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]), patch(
        "coord.github_ops.get_repo_file", return_value=""
    ):
        out = decomposition_chat.house_stack_context(cfg, exclude_repos=[])
    assert "considered-and-rejected" in out


def test_briefing_includes_house_stack_section():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="(none)",
        discuss=True,
        discuss_reason="x",
        house_stack_context_section="HOUSE STACK (fleet-wide, #2997):\n- coord-portal: Cloudflare",
    )
    assert "HOUSE STACK" in out
    assert "coord-portal" in out


def test_briefing_default_house_stack_when_none_given():
    out = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="(none)",
        discuss=False,
        discuss_reason="x",
    )
    assert "HOUSE STACK" in out
    assert "not computed for this briefing" in out


def test_dispatch_forwards_house_stack_context_into_the_briefing(monkeypatch):
    """Regression case for SUB-1EA1D3 (#2997's own measured example): the
    dispatcher must actually compute and forward the HOUSE STACK section,
    excluding the submission's own mapped repo(s), so a greenfield
    submission's briefing surfaces the fleet's Cloudflare stack as at least
    a weighed alternative instead of omitting it."""
    cfg = Config(
        repos=[_repo("api"), _repo("coord-portal")],
        machines=[_machine("a", ["api", "coord-portal"])],
    )

    def _list_dir(repo, path, branch):
        if path == "" and repo == "acme/coord-portal":
            return ["wrangler.toml"]
        return []

    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: False)
    with patch(
        "coord.approved_work.approved_submissions", return_value=[SUBMISSION]
    ), patch(
        "coord.dispatch.dispatch_with_retry", return_value={"id": "asg-hs"}
    ) as mock_dispatch, patch("coord.state.record_dispatched_assignment"), patch(
        "coord.github_ops.list_repo_dir", side_effect=_list_dir
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]), patch(
        "coord.github_ops.get_repo_file", return_value=""
    ):
        decomposition_chat.dispatch_decomposition_chat("sub_2f6a1c", cfg)
    proposal = mock_dispatch.call_args[0][0]
    assert "coord-portal" in proposal.briefing
    assert "Cloudflare" in proposal.briefing
    # The submission's own mapped repo ("api") must not appear in the
    # HOUSE STACK per-repo list — only as MAPPED REPO(S)/topology.
    house_stack_section = proposal.briefing.split("HOUSE STACK", 1)[1].split(
        "RUNNING CONTEXT", 1
    )[0]
    assert "- api (" not in house_stack_section


# ── #2997 CI-fix round: the HOUSE STACK probe is informational, so NO
# lookup failure of any type may abort an intake dispatch ──────────────────
#
# The `gh`-backed Contents-API seam this walks is not exception-typed end to
# end: `github_ops.list_repo_dir` indexes `entry["name"]` on whatever JSON
# came back, so a malformed/unexpectedly-shaped payload surfaces as
# `KeyError`/`TypeError`, not `RuntimeError`. The first revision caught only
# `RuntimeError`/`ValueError`, which meant one odd repo could crash
# `coord portal decompose-chat` outright — an informational paragraph taking
# down the whole session.


@pytest.mark.parametrize(
    "boom",
    [KeyError("name"), TypeError("not subscriptable"), OSError("gh vanished")],
)
def test_repo_stack_signals_empty_on_non_runtime_lookup_failure(boom):
    with patch("coord.github_ops.list_repo_dir", side_effect=boom):
        assert decomposition_chat._repo_stack_signals("acme/api", "main") == []


def test_repo_stack_signals_keeps_root_markers_when_file_read_raises_non_valueerror():
    """A `wrangler.toml` whose *contents* can't be read still contributes the
    root-marker signal its mere presence implies — partial degradation, not
    total."""
    with patch(
        "coord.github_ops.list_repo_dir", return_value=["wrangler.toml"]
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]), patch(
        "coord.github_ops.get_repo_file", side_effect=KeyError("content")
    ):
        signals = decomposition_chat._repo_stack_signals("acme/coord-portal", "main")
    assert any("Cloudflare Workers/Pages" in s for s in signals)
    # ...but no binding is asserted, since nothing was actually read.
    assert not any("Cloudflare D1" in s for s in signals)


def test_repo_stack_signals_tolerates_non_text_file_payload():
    """`get_repo_file` returning something that isn't `str` must not turn the
    substring probes into a `TypeError`."""
    with patch(
        "coord.github_ops.list_repo_dir", return_value=["CLAUDE.md"]
    ), patch("coord.github_ops.list_repo_subdirs", return_value=[]), patch(
        "coord.github_ops.get_repo_file", return_value=b"\x00binary"
    ):
        assert decomposition_chat._repo_stack_signals("acme/api", "main") == []


def test_repo_stack_signals_survives_a_broken_workflows_listing():
    """The `.github/workflows` walk is a second, independent lookup — its
    failure must cost only the deploy-lane signal, not the root markers."""

    def _list_dir(repo, path, branch):
        if path == "":
            return ["package.json"]
        raise KeyError("name")

    with patch("coord.github_ops.list_repo_dir", side_effect=_list_dir), patch(
        "coord.github_ops.list_repo_subdirs",
        side_effect=lambda repo, path, branch: {"": [".github"], ".github": ["workflows"]}.get(
            path, []
        ),
    ):
        signals = decomposition_chat._repo_stack_signals("acme/natal-chart", "main")
    assert any("Node/TypeScript" in s for s in signals)
    assert not any("deploy" in s for s in signals)


def test_house_stack_context_keeps_healthy_repos_when_one_repo_blows_up():
    """One sick repo must not sink the whole section — the fleet's Cloudflare
    signal still reaches the briefing."""
    cfg = Config(repos=[_repo("api"), _repo("coord-portal")], machines=[])

    def _list_dir(repo, path, branch):
        if repo == "acme/api":
            raise KeyError("name")
        return ["wrangler.toml"] if path == "" else []

    with patch("coord.github_ops.list_repo_dir", side_effect=_list_dir), patch(
        "coord.github_ops.list_repo_subdirs", return_value=[]
    ), patch("coord.github_ops.get_repo_file", return_value=""):
        out = decomposition_chat.house_stack_context(cfg, exclude_repos=[])
    assert "coord-portal" in out
    assert "- api (" not in out


def test_house_stack_context_degrades_to_empty_when_every_repo_blows_up():
    cfg = Config(repos=[_repo("api"), _repo("coord-portal")], machines=[])
    with patch("coord.github_ops.list_repo_dir", side_effect=TypeError("boom")), patch(
        "coord.github_ops.list_repo_subdirs", side_effect=TypeError("boom")
    ):
        out = decomposition_chat.house_stack_context(cfg, exclude_repos=[])
    assert "no recognisable stack/deploy signal" in out


def test_dispatch_still_dispatches_when_the_house_stack_probe_explodes(monkeypatch):
    """End-to-end guard: an intake dispatch must survive a HOUSE STACK probe
    that raises an un-typed failure, falling back to the empty section rather
    than propagating out of `dispatch_decomposition_chat`."""
    cfg = Config(
        repos=[_repo("api"), _repo("coord-portal")],
        machines=[_machine("a", ["api", "coord-portal"])],
    )
    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: False)
    with patch(
        "coord.approved_work.approved_submissions", return_value=[SUBMISSION]
    ), patch(
        "coord.dispatch.dispatch_with_retry", return_value={"id": "asg-hs"}
    ) as mock_dispatch, patch("coord.state.record_dispatched_assignment"), patch(
        "coord.github_ops.list_repo_dir", side_effect=KeyError("name")
    ), patch("coord.github_ops.list_repo_subdirs", side_effect=KeyError("name")):
        decomposition_chat.dispatch_decomposition_chat("sub_2f6a1c", cfg)
    briefing = mock_dispatch.call_args[0][0].briefing
    assert "HOUSE STACK" in briefing
    assert "no recognisable stack/deploy signal" in briefing


def test_select_discuss_mode_override_wins_true(monkeypatch):
    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: False)
    cfg = Config(repos=[_repo("api")], machines=[])
    discuss, reason = decomposition_chat.select_discuss_mode(
        cfg, SUBMISSION, discuss_override=True
    )
    assert discuss is True
    assert "--discuss forced it on" in reason


def test_select_discuss_mode_override_wins_false(monkeypatch):
    """Even a submission missing everything files straight through when the
    operator explicitly forces --no-discuss."""
    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: True)
    cfg = Config(repos=[_repo("api")], machines=[])
    under_specified = dict(SUBMISSION, done_definition="", audience="")
    discuss, reason = decomposition_chat.select_discuss_mode(
        cfg, under_specified, discuss_override=False
    )
    assert discuss is False
    assert "--no-discuss forced it off" in reason


def test_select_discuss_mode_auto_true_when_done_definition_missing(monkeypatch):
    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: False)
    cfg = Config(repos=[_repo("api")], machines=[])
    under_specified = dict(SUBMISSION, done_definition=decomposition_chat.NOT_CAPTURED_SENTINEL)
    discuss, reason = decomposition_chat.select_discuss_mode(cfg, under_specified)
    assert discuss is True
    assert "done_definition" in reason


def test_select_discuss_mode_auto_true_when_audience_missing(monkeypatch):
    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: False)
    cfg = Config(repos=[_repo("api")], machines=[])
    under_specified = dict(SUBMISSION, audience="")
    discuss, reason = decomposition_chat.select_discuss_mode(cfg, under_specified)
    assert discuss is True
    assert "audience" in reason


def test_select_discuss_mode_auto_true_when_repo_greenfield(monkeypatch):
    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: True)
    cfg = Config(repos=[_repo("api")], machines=[])
    discuss, reason = decomposition_chat.select_discuss_mode(cfg, SUBMISSION)
    assert discuss is True
    assert "api" in reason
    assert "coord repo create's seed files" in reason


def test_select_discuss_mode_auto_false_when_well_specified(monkeypatch):
    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: False)
    cfg = Config(repos=[_repo("api")], machines=[])
    discuss, reason = decomposition_chat.select_discuss_mode(cfg, SUBMISSION)
    assert discuss is False
    assert "captured" in reason


def test_select_discuss_mode_true_for_sub_1ea1d3_live_payload(monkeypatch):
    """Regression test for #2864: SUB-1EA1D3, the greenfield grocery-list
    submission #2746 was written around, verbatim as captured off the live
    fleet on 2026-08-28. Before the fix both mechanical triggers failed
    independently (the sentinel matched by equality, not prefix; the
    seeded-only `grocery-list` repo read as non-greenfield because
    `coord repo create` had itself seeded `CLAUDE.md`) and the session
    picked MODE: FILE. Both must now fire, and the reason must name at
    least one of them.
    """
    live_sentinel_tail = (
        "Not captured at first contact — this came in through the contact "
        "form, so it still needs to be agreed with the customer."
    )
    sub_1ea1d3 = {
        "submission_id": "SUB-1EA1D3",
        "client": "grocery-list customer",
        "outcome": "A working grocery-list app for the customer's household.",
        "audience": live_sentinel_tail,
        "done_definition": live_sentinel_tail,
        "constraints": "",
        "repos": ["grocery-list"],
        "signoff_status": "approved",
    }

    def _list_dir(repo, path, branch):
        return {
            "": ["README.md", "CLAUDE.md"],
            ".github": [],
            ".github/workflows": ["ci.yml"],
            ".githooks": ["_lib.sh", "post-checkout", "post-commit", "post-merge"],
        }.get(path, [])

    def _list_subdirs(repo, path, branch):
        return {
            "": [".github", ".githooks"],
            ".github": ["workflows"],
        }.get(path, [])

    cfg = Config(repos=[_repo("grocery-list")], machines=[])
    with patch("coord.github_ops.get_branch_sha", return_value="deadbeef"), patch(
        "coord.github_ops.list_repo_dir", side_effect=_list_dir
    ), patch("coord.github_ops.list_repo_subdirs", side_effect=_list_subdirs):
        discuss, reason = decomposition_chat.select_discuss_mode(cfg, sub_1ea1d3)

    assert discuss is True
    assert "done_definition" in reason or "audience" in reason or "grocery-list" in reason


# ── #2750 (IL-4): render_running_context_section ────────────────────────────


def test_render_running_context_section_empty():
    out = decomposition_chat.render_running_context_section({})
    assert "(none yet)" in out
    assert "(none)" in out


def test_render_running_context_section_pairs_answered_question():
    payload = {
        "qa": [
            {
                "question_revision": 2,
                "question": "Postgres or SQLite?",
                "answers": [{"text": "Postgres", "actor": "client"}],
            }
        ],
        "unpaired_answers": [],
        "decisions": [{"seq": 3, "text": "Use Postgres", "state": "confirmed", "actor": "op"}],
        "archived_decisions": [
            {"seq": 1, "text": "Use MongoDB", "state": "rejected", "reason": "no ops experience"},
        ],
        "narrative": "Greenfield app, backend decided.",
    }
    out = decomposition_chat.render_running_context_section(payload)
    assert "Postgres or SQLite?" in out
    assert "A: Postgres  (by client)" in out
    assert "[3] Use Postgres  [confirmed]" in out
    assert "[1] Use MongoDB  REJECTED: no ops experience" in out
    assert "Greenfield app, backend decided." in out


def test_render_running_context_section_unanswered_question():
    payload = {"qa": [{"question_revision": 1, "question": "Which auth provider?", "answers": []}]}
    out = decomposition_chat.render_running_context_section(payload)
    assert "unanswered — needs-input" in out


def test_render_running_context_section_flags_a_relayed_answer(monkeypatch):
    """#2986: a session briefed from this text has no other way to tell a
    relayed (out-of-band) answer from something the client typed themselves
    — the RELAYED tag, source, and date must show up here, not just in
    `coord portal ledger`'s own CLI rendering."""
    payload = {
        "qa": [
            {
                "question_revision": 11,
                "question": "Who will use this, and how?",
                "answers": [
                    {
                        "text": "Household of two.",
                        "actor": "operator:jane",
                        "recorded_at": 1_700_000_000.0,
                        "relayed": True,
                        "source": "phone",
                    }
                ],
            }
        ],
        "unpaired_answers": [],
    }
    out = decomposition_chat.render_running_context_section(payload)
    assert "RELAYED via phone" in out
    assert "operator:jane" in out
    assert "Household of two." in out
    assert "2023-11-14" in out  # the formatted `recorded_at`


def test_render_running_context_section_unflagged_answer_reads_as_before():
    """No `relayed`/`source` keys at all (a pre-#2986 payload, or a
    genuine client answer) must render exactly as it always has."""
    payload = {
        "qa": [
            {
                "question_revision": 2,
                "question": "Postgres or SQLite?",
                "answers": [{"text": "Postgres", "actor": "client"}],
            }
        ]
    }
    out = decomposition_chat.render_running_context_section(payload)
    assert "A: Postgres  (by client)" in out
    assert "RELAYED" not in out


# ── #2750 (IL-4): resolve_approved_submission (local vs daemon-routed) ──────


def test_resolve_approved_submission_local_when_not_thin_client():
    cfg = _cfg_with_one_machine()
    with patch("coord.board_service.resolve", return_value=None), patch(
        "coord.approved_work.approved_submissions", return_value=[SUBMISSION]
    ):
        found = decomposition_chat.resolve_approved_submission(cfg, "sub_2f6a1c")
    assert found == SUBMISSION


def test_resolve_approved_submission_none_when_not_found_locally():
    cfg = _cfg_with_one_machine()
    with patch("coord.board_service.resolve", return_value=None), patch(
        "coord.approved_work.approved_submissions", return_value=[]
    ):
        assert decomposition_chat.resolve_approved_submission(cfg, "sub_missing") is None


def test_resolve_approved_submission_routes_through_daemon_on_thin_client():
    """#2750: --interactive is allowed on any machine that claims the repo,
    not just the daemon host — so this must NOT read the (possibly empty)
    local DB directly on a thin client, the #2336 failure mode."""
    cfg = _cfg_with_one_machine()
    fake_svc = MagicMock()
    with patch("coord.board_service.resolve", return_value=fake_svc), patch(
        "coord.client.fetch_board_payload", return_value={"approved_submissions": [SUBMISSION]}
    ) as mock_fetch, patch("coord.approved_work.approved_submissions") as mock_local:
        found = decomposition_chat.resolve_approved_submission(cfg, "sub_2f6a1c")
    assert found == SUBMISSION
    mock_fetch.assert_called_once_with(fake_svc)
    mock_local.assert_not_called()


# ── dispatch_decomposition_chat ─────────────────────────────────────────────


def _cfg_with_one_machine() -> Config:
    return Config(repos=[_repo("api")], machines=[_machine("a", ["api"])])


def test_dispatch_raises_when_submission_not_approved():
    cfg = _cfg_with_one_machine()
    with patch("coord.approved_work.approved_submissions", return_value=[]):
        with pytest.raises(RuntimeError, match="not a currently-approved"):
            decomposition_chat.dispatch_decomposition_chat("sub_missing", cfg)


def test_dispatch_raises_when_submission_is_new_not_approved():
    """#2661: `approved_submissions()` now also returns never-signed-off
    `signoff_status == "new"` rows (a request nobody has acted on yet). Those
    must NOT be eligible for decomposition-chat — filing real issues and
    queuing real dispatch work stays gated on an actual customer sign-off."""
    cfg = _cfg_with_one_machine()
    new_row = dict(SUBMISSION, signoff_status="new")
    with patch("coord.approved_work.approved_submissions", return_value=[new_row]):
        with pytest.raises(RuntimeError, match="not a currently-approved"):
            decomposition_chat.dispatch_decomposition_chat("sub_2f6a1c", cfg)


def test_dispatch_raises_when_no_mapped_repo():
    cfg = _cfg_with_one_machine()
    unmapped = dict(SUBMISSION, repos=[])
    with patch("coord.approved_work.approved_submissions", return_value=[unmapped]):
        with pytest.raises(RuntimeError, match="no mapped repo"):
            decomposition_chat.dispatch_decomposition_chat("sub_2f6a1c", cfg)


def test_dispatch_raises_when_no_common_machine():
    cfg = Config(
        repos=[_repo("api"), _repo("web")],
        machines=[_machine("a", ["api"]), _machine("b", ["web"])],
    )
    multi = dict(SUBMISSION, repos=["api", "web"])
    with patch("coord.approved_work.approved_submissions", return_value=[multi]):
        with pytest.raises(RuntimeError, match="no single machine claims every repo"):
            decomposition_chat.dispatch_decomposition_chat("sub_2f6a1c", cfg)


def test_dispatch_machine_override_must_cover_every_repo():
    cfg = Config(
        repos=[_repo("api"), _repo("web")],
        machines=[_machine("a", ["api"]), _machine("b", ["api", "web"])],
    )
    multi = dict(SUBMISSION, repos=["api", "web"])
    with patch("coord.approved_work.approved_submissions", return_value=[multi]):
        with pytest.raises(RuntimeError, match="does not list repo"):
            decomposition_chat.dispatch_decomposition_chat(
                "sub_2f6a1c", cfg, machine_override="a"
            )


def test_dispatch_happy_path_dispatches_and_records_assignment():
    cfg = _cfg_with_one_machine()
    with patch(
        "coord.approved_work.approved_submissions", return_value=[SUBMISSION]
    ), patch(
        "coord.dispatch.dispatch_with_retry", return_value={"id": "asg-123"}
    ) as mock_dispatch, patch(
        "coord.state.record_dispatched_assignment"
    ) as mock_record:
        assignment_id, machine_name = decomposition_chat.dispatch_decomposition_chat(
            "sub_2f6a1c", cfg
        )

    assert assignment_id == "asg-123"
    assert machine_name == "a"
    assert mock_dispatch.call_count == 1
    proposal = mock_dispatch.call_args[0][0]
    assert proposal.type == "decomposition-chat"
    assert proposal.repo_name == "api"
    assert proposal.issue_number == 0
    assert "sub_2f6a1c" in proposal.issue_title
    assert "sub_2f6a1c" in proposal.briefing
    assert mock_record.call_count == 1
    recorded_assignment = mock_record.call_args.kwargs["assignment"]
    assert recorded_assignment.type == "decomposition-chat"
    assert recorded_assignment.machine_name == "a"


def test_dispatch_honours_machine_override():
    cfg = Config(
        repos=[_repo("api")],
        machines=[_machine("a", ["api"]), _machine("b", ["api"])],
    )
    with patch(
        "coord.approved_work.approved_submissions", return_value=[SUBMISSION]
    ), patch(
        "coord.dispatch.dispatch_with_retry", return_value={"id": "asg-456"}
    ), patch("coord.state.record_dispatched_assignment"):
        _assignment_id, machine_name = decomposition_chat.dispatch_decomposition_chat(
            "sub_2f6a1c", cfg, machine_override="b"
        )
    assert machine_name == "b"


def test_dispatch_forwards_discuss_override_into_the_briefing():
    """#2750: `--discuss` must actually change what the session is briefed
    with, not just be accepted and ignored."""
    cfg = _cfg_with_one_machine()
    with patch(
        "coord.approved_work.approved_submissions", return_value=[SUBMISSION]
    ), patch(
        "coord.dispatch.dispatch_with_retry", return_value={"id": "asg-789"}
    ) as mock_dispatch, patch("coord.state.record_dispatched_assignment"):
        decomposition_chat.dispatch_decomposition_chat("sub_2f6a1c", cfg, discuss=True)
    proposal = mock_dispatch.call_args[0][0]
    assert "MODE: DISCUSS" in proposal.briefing
    assert "--discuss forced it on" in proposal.briefing


def test_dispatch_discuss_none_auto_selects_file_for_well_specified_submission():
    """SUBMISSION has done_definition/audience and (via the autouse stub) a
    non-greenfield repo — the well-specified case (#2750's own SUB-95998B
    example) must keep filing straight through by default."""
    cfg = _cfg_with_one_machine()
    with patch(
        "coord.approved_work.approved_submissions", return_value=[SUBMISSION]
    ), patch(
        "coord.dispatch.dispatch_with_retry", return_value={"id": "asg-000"}
    ) as mock_dispatch, patch("coord.state.record_dispatched_assignment"):
        decomposition_chat.dispatch_decomposition_chat("sub_2f6a1c", cfg)
    proposal = mock_dispatch.call_args[0][0]
    assert "MODE: FILE" in proposal.briefing


def test_dispatch_auto_selects_discuss_for_under_specified_submission(monkeypatch):
    """#2750's own SUB-1EA1D3 example: a submission missing audience must
    auto-select MODE: DISCUSS with no --discuss flag at all."""
    monkeypatch.setattr(decomposition_chat, "_repo_is_greenfield", lambda cfg, r: False)
    cfg = _cfg_with_one_machine()
    under_specified = dict(SUBMISSION, audience="")
    with patch(
        "coord.approved_work.approved_submissions", return_value=[under_specified]
    ), patch(
        "coord.dispatch.dispatch_with_retry", return_value={"id": "asg-111"}
    ) as mock_dispatch, patch("coord.state.record_dispatched_assignment"):
        decomposition_chat.dispatch_decomposition_chat("sub_2f6a1c", cfg)
    proposal = mock_dispatch.call_args[0][0]
    assert "MODE: DISCUSS" in proposal.briefing
    assert "audience" in proposal.briefing


# ── coord/agent.py decomposition-chat branch ────────────────────────────────


def test_decomposition_chat_is_write_capable():
    assert "decomposition-chat" in WRITE_CAPABLE_SPEC_TYPES


def test_default_worker_command_decomposition_chat_uses_read_bash():
    spec = AssignmentSpec(
        repo_name="r",
        repo_path="/tmp/r",
        issue_number=0,
        issue_title="decomposition: sub_2f6a1c",
        briefing="b",
        type="decomposition-chat",
    )
    argv = default_worker_command(spec)
    idx = argv.index("--allowedTools")
    assert argv[idx + 1] == "Read,Bash"


def test_default_worker_command_decomposition_chat_uses_its_own_prompt():
    spec = AssignmentSpec(
        repo_name="r",
        repo_path="/tmp/r",
        issue_number=0,
        issue_title="decomposition: sub_2f6a1c",
        briefing="b",
        type="decomposition-chat",
    )
    argv = default_worker_command(spec)
    idx = argv.index("--system-prompt")
    assert DECOMPOSITION_CHAT_SYSTEM_PROMPT in argv[idx + 1]


def test_default_worker_command_decomposition_chat_deny_list_blocks_raw_gh_but_allows_coord_writes():
    spec = AssignmentSpec(
        repo_name="r",
        repo_path="/tmp/r",
        issue_number=0,
        issue_title="decomposition: sub_2f6a1c",
        briefing="b",
        type="decomposition-chat",
    )
    argv = default_worker_command(spec)
    idx = argv.index("--system-prompt")
    system_prompt = argv[idx + 1]
    assert "gh issue create" in system_prompt
    assert "FORBIDDEN" in system_prompt
    # The three write paths this session's whole job needs must NOT be in
    # the forbidden-commands block (they're allowed by omission from
    # DECOMPOSITION_CHAT_DENY_COMMANDS — see coord/agent.py's own comment).
    forbidden_section = system_prompt.split("FORBIDDEN")[-1]
    assert "coord issue create" not in forbidden_section
    assert "coord drive-queue add" not in forbidden_section
    assert "coord portal link" not in forbidden_section


# ── #2750 (IL-4): system prompt covers the ask/propose/decompose loop ──────


def test_system_prompt_describes_both_modes():
    assert "MODE: DISCUSS" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "MODE: FILE" in DECOMPOSITION_CHAT_SYSTEM_PROMPT


def test_system_prompt_ask_terminal_move_uses_enqueue_question_only():
    """#2901: `enqueue_question` now queues its own `needs-input`
    announcement, so the ASK move's own step list must not tell the session
    to run a second `enqueue-status` command — that was the exact
    forgettable two-step sequence #2901 folded away (SUB-1EA1D3)."""
    assert "coord portal enqueue-question" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "needs-input" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    ask_section = DECOMPOSITION_CHAT_SYSTEM_PROMPT.split("1. ASK")[1].split(
        "2. PROPOSE"
    )[0]
    assert "enqueue-status" not in ask_section
    assert "queues its own" in ask_section


def test_system_prompt_propose_terminal_move_uses_decision_commands():
    assert "coord portal decision propose" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "coord portal decision reject" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "coord portal decision supersede" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    # The operator, never the session itself, confirms a proposal.
    assert "Do NOT run `coord portal decision confirm`" in DECOMPOSITION_CHAT_SYSTEM_PROMPT


def test_system_prompt_decompose_step_writes_decisions_archive():
    assert "## Decisions" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "coord portal ledger" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "coord issue edit" in DECOMPOSITION_CHAT_SYSTEM_PROMPT


def test_system_prompt_mentions_running_context_and_ledger_reread():
    assert "RUNNING CONTEXT" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "never re-ask a question already" in DECOMPOSITION_CHAT_SYSTEM_PROMPT


# ── #2997: system prompt requires weighing (never silently skipping) the
# HOUSE STACK section the briefing now carries ─────────────────────────────


def test_system_prompt_mentions_house_stack_section():
    assert "HOUSE STACK" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "#2997" in DECOMPOSITION_CHAT_SYSTEM_PROMPT


def test_system_prompt_house_stack_framed_as_context_not_mandate():
    assert "context, not a mandate" in DECOMPOSITION_CHAT_SYSTEM_PROMPT.lower()


def test_system_prompt_requires_recording_house_stack_alternative():
    """#2997 acceptance: a session proposing a stack outside the house stack
    must record the house alternative as a considered-and-rejected decision
    with a reason, rather than silently omitting it — the SUB-1EA1D3
    failure was silence, not disagreement."""
    assert "considered-and-rejected alternative" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "coord portal decision reject" in DECOMPOSITION_CHAT_SYSTEM_PROMPT
    assert "SUB-1EA1D3" in DECOMPOSITION_CHAT_SYSTEM_PROMPT


def test_deny_list_blocks_self_confirming_a_proposal():
    assert "Bash(coord portal decision confirm *)" in DECOMPOSITION_CHAT_DENY_COMMANDS


# ── #2998: attended sessions may confirm on explicit operator instruction ──


def test_attended_deny_list_omits_only_decision_confirm():
    """The attended deny list is the headless one minus exactly one entry —
    `coord portal decision confirm`. Every genuinely dangerous entry (raw
    `gh` mutations, `git push`/`commit`, destructive git, `coord approve`/
    `merge`/`assign`) must stay denied in both postures."""
    assert (
        "Bash(coord portal decision confirm *)"
        not in DECOMPOSITION_CHAT_ATTENDED_DENY_COMMANDS
    )
    removed = set(DECOMPOSITION_CHAT_DENY_COMMANDS) - set(
        DECOMPOSITION_CHAT_ATTENDED_DENY_COMMANDS
    )
    assert removed == {"Bash(coord portal decision confirm *)"}
    # Nothing was added that wasn't already on the headless list.
    assert set(DECOMPOSITION_CHAT_ATTENDED_DENY_COMMANDS) <= set(
        DECOMPOSITION_CHAT_DENY_COMMANDS
    )


def test_headless_deny_list_is_untouched_by_the_attended_carve_out():
    """Acceptance bar: "the headless posture is unchanged" — the constant the
    headless dispatch path actually uses still hard-denies confirm."""
    assert "Bash(coord portal decision confirm *)" in DECOMPOSITION_CHAT_DENY_COMMANDS


def test_attended_addendum_permits_confirm_on_explicit_operator_instruction():
    from coord.agent import DECOMPOSITION_CHAT_ATTENDED_ADDENDUM

    assert "#2998" in DECOMPOSITION_CHAT_ATTENDED_ADDENDUM
    assert "coord portal decision confirm" in DECOMPOSITION_CHAT_ATTENDED_ADDENDUM
    # Requires an explicit, present-turn instruction — never inferred assent.
    assert "EXPLICIT, PRESENT-TURN instruction" in DECOMPOSITION_CHAT_ATTENDED_ADDENDUM
    assert "own initiative" in DECOMPOSITION_CHAT_ATTENDED_ADDENDUM
    # Attribution: a ledger note recorded BEFORE the confirm runs.
    assert "coord portal note" in DECOMPOSITION_CHAT_ATTENDED_ADDENDUM
    assert "Operator instructed" in DECOMPOSITION_CHAT_ATTENDED_ADDENDUM
    confirm_section = DECOMPOSITION_CHAT_ATTENDED_ADDENDUM.split(
        "Confirming a decision on the operator's instruction"
    )[1]
    assert confirm_section.index("coord portal note") < confirm_section.index(
        "coord portal decision confirm <submission_id> <seq>"
    )
    # The dangerous entries are called out as staying forbidden regardless.
    assert "coord approve" in confirm_section
    assert "coord merge" in confirm_section
    assert "git push" in confirm_section


def test_cli_interactive_dry_run_permits_confirm_but_keeps_dangerous_entries_denied():
    """The system prompt `_run_decompose_chat_interactive` actually builds
    must not list `coord portal decision confirm` under FORBIDDEN COMMANDS
    (the addendum, not a blanket deny, governs it) while every dangerous
    entry stays listed."""
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    local = _machine("here", ["api"])
    cfg = Config(repos=[_repo("api")], machines=[local])
    with patch("coord.commands.portal._load_config", return_value=cfg), patch(
        "coord.decomposition_chat.resolve_approved_submission", return_value=SUBMISSION
    ), patch("coord.test_orchestrator.local_machine", return_value=local), patch(
        "coord.board_service.resolve", return_value=None
    ), patch("coord.state.record_dispatched_assignment"), patch(
        "coord.interactive.launch_human_attended_interactive"
    ):
        result = runner.invoke(
            portal_group,
            ["decompose-chat", "sub_2f6a1c", "--interactive", "--discuss", "--dry-run"],
        )
    assert result.exit_code == 0, result.output
    forbidden_section = result.output.split("FORBIDDEN")[-1]
    assert "coord portal decision confirm" not in forbidden_section
    assert "coord approve" in forbidden_section
    assert "coord merge" in forbidden_section
    assert "git push" in forbidden_section
    assert "rm -rf" in forbidden_section
    # ...but the addendum's own gated carve-out is present elsewhere in the
    # prompt, spelling out how confirm may be used.
    assert "#2998" in result.output
    assert "coord portal note" in result.output


def test_default_worker_command_decomposition_chat_still_forbids_confirm():
    """Headless-unchanged regression guard: the actual argv the headless
    dispatch path builds still lists `coord portal decision confirm` under
    FORBIDDEN COMMANDS, with no operator-instruction carve-out text at all
    (that text lives only in DECOMPOSITION_CHAT_ATTENDED_ADDENDUM, which the
    headless path never appends — see
    test_headless_decomposition_chat_prompt_has_no_attended_posture)."""
    spec = AssignmentSpec(
        repo_name="r",
        repo_path="/tmp/r",
        issue_number=0,
        issue_title="decomposition: sub_2f6a1c",
        briefing="b",
        type="decomposition-chat",
    )
    argv = default_worker_command(spec)
    idx = argv.index("--system-prompt")
    system_prompt = argv[idx + 1]
    forbidden_section = system_prompt.split("FORBIDDEN")[-1]
    assert "coord portal decision confirm" in forbidden_section
    assert "#2998" not in system_prompt


# ── #2750 (IL-4): `coord portal decompose-chat` CLI — --discuss/--interactive ──


def test_cli_discuss_flag_forwarded_to_dispatch():
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    with patch("coord.commands.portal._refuse_if_thin_client"), patch(
        "coord.commands.portal._load_config", return_value=MagicMock()
    ), patch(
        "coord.decomposition_chat.dispatch_decomposition_chat",
        return_value=("asg-1", "a"),
    ) as mock_dispatch:
        result = runner.invoke(portal_group, ["decompose-chat", "sub_1", "--discuss"])
    assert result.exit_code == 0, result.output
    assert mock_dispatch.call_args.kwargs["discuss"] is True


def test_cli_no_discuss_flag_forwarded_to_dispatch():
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    with patch("coord.commands.portal._refuse_if_thin_client"), patch(
        "coord.commands.portal._load_config", return_value=MagicMock()
    ), patch(
        "coord.decomposition_chat.dispatch_decomposition_chat",
        return_value=("asg-1", "a"),
    ) as mock_dispatch:
        result = runner.invoke(portal_group, ["decompose-chat", "sub_1", "--no-discuss"])
    assert result.exit_code == 0, result.output
    assert mock_dispatch.call_args.kwargs["discuss"] is False


def test_cli_omitting_discuss_flag_passes_none():
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    with patch("coord.commands.portal._refuse_if_thin_client"), patch(
        "coord.commands.portal._load_config", return_value=MagicMock()
    ), patch(
        "coord.decomposition_chat.dispatch_decomposition_chat",
        return_value=("asg-1", "a"),
    ) as mock_dispatch:
        result = runner.invoke(portal_group, ["decompose-chat", "sub_1"])
    assert result.exit_code == 0, result.output
    assert mock_dispatch.call_args.kwargs["discuss"] is None


def test_cli_interactive_rejects_wait_and_machine():
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    result = runner.invoke(
        portal_group, ["decompose-chat", "sub_1", "--interactive", "--wait"]
    )
    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def test_cli_interactive_refuses_when_local_machine_covers_nothing():
    """#2750: --interactive must refuse loudly, not fail obscurely, when
    this machine does not claim every mapped repo (its own stated
    local-only limit)."""
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    with patch("coord.commands.portal._load_config", return_value=MagicMock()), patch(
        "coord.decomposition_chat.resolve_approved_submission", return_value=SUBMISSION
    ), patch("coord.test_orchestrator.local_machine", return_value=None):
        result = runner.invoke(portal_group, ["decompose-chat", "sub_2f6a1c", "--interactive"])
    assert result.exit_code == 2
    assert "local-only" in result.output


def test_cli_interactive_refuses_when_local_machine_missing_a_mapped_repo():
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    multi_repo = dict(SUBMISSION, repos=["api", "web"])
    local = _machine("here", ["api"])
    with patch("coord.commands.portal._load_config", return_value=MagicMock()), patch(
        "coord.decomposition_chat.resolve_approved_submission", return_value=multi_repo
    ), patch("coord.test_orchestrator.local_machine", return_value=local):
        result = runner.invoke(portal_group, ["decompose-chat", "sub_2f6a1c", "--interactive"])
    assert result.exit_code == 2
    assert "local-only" in result.output
    assert "web" in result.output


def test_cli_interactive_refuses_when_submission_not_approved():
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    with patch("coord.commands.portal._load_config", return_value=MagicMock()), patch(
        "coord.decomposition_chat.resolve_approved_submission", return_value=None
    ):
        result = runner.invoke(portal_group, ["decompose-chat", "sub_missing", "--interactive"])
    assert result.exit_code == 1
    assert "not a currently-approved" in result.output


def test_cli_dry_run_rejected_without_interactive():
    """--dry-run only makes sense paired with --interactive — mirrors
    `coord assign --interactive --milestone-chat-of --dry-run`'s own seam,
    which is likewise interactive-only."""
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    result = runner.invoke(portal_group, ["decompose-chat", "sub_1", "--dry-run"])
    assert result.exit_code == 2
    assert "--dry-run only applies with --interactive" in result.output


def test_cli_interactive_dry_run_builds_dispatch_without_launching():
    """#2750 fix round: `--interactive --dry-run` must build the real
    spec/argv/system-prompt wiring and print it, WITHOUT attaching tmux or
    persisting an assignment — the `_run_decompose_chat_interactive`
    counterpart to `test_milestone_chat_of_dry_run_builds_dispatch`
    (tests/test_cli_assign.py), which is the established precedent this
    mirrors. In particular this asserts the explicit
    `system_prompt=DECOMPOSITION_CHAT_SYSTEM_PROMPT + build_deny_prompt(...)`
    / `allowed_tools="Read,Bash"` override actually reaches
    `ClaudePtyProvider.build_command` — necessary because that provider's
    own `spec.type` branch table has no `"decomposition-chat"` case, so a
    silent regression there would otherwise fall through to the generic
    work-shaped branch undetected.
    """
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    local = _machine("here", ["api"])
    cfg = Config(repos=[_repo("api")], machines=[local])
    with patch("coord.commands.portal._load_config", return_value=cfg), patch(
        "coord.decomposition_chat.resolve_approved_submission", return_value=SUBMISSION
    ), patch("coord.test_orchestrator.local_machine", return_value=local), patch(
        "coord.board_service.resolve", return_value=None
    ), patch(
        "coord.state.record_dispatched_assignment"
    ) as mock_record, patch(
        "coord.interactive.launch_human_attended_interactive"
    ) as mock_launch:
        result = runner.invoke(
            portal_group,
            ["decompose-chat", "sub_2f6a1c", "--interactive", "--discuss", "--dry-run"],
        )
    assert result.exit_code == 0, result.output
    assert "INTAKE SESSION: sub_2f6a1c" in result.output
    assert "MODE: DISCUSS" in result.output
    assert "(dry run — not launched)" in result.output
    assert "would exec:" in result.output
    # The explicit system_prompt/allowed_tools override actually reached
    # ClaudePtyProvider.build_command (it has no "decomposition-chat"
    # branch of its own, so this is the whole point of passing them
    # explicitly rather than relying on spec.type inference).
    assert "decomposition steward" in result.output.lower()
    assert "Read,Bash" in result.output
    # Dry-run must not attach tmux or persist a board row.
    mock_launch.assert_not_called()
    mock_record.assert_not_called()


# ── #2867: operator notes in RUNNING CONTEXT + the attended posture ──────────

#: Captured at IMPORT time, before this module's autouse `_stub_external_io`
#: fixture rebinds `decomposition_chat.fetch_running_context` to "no ledger
#: yet" — the one test below that exercises the real daemon-routed fetch
#: needs the genuine article.
_REAL_FETCH_RUNNING_CONTEXT = decomposition_chat.fetch_running_context



def test_render_running_context_section_shows_operator_notes_attributed():
    """#2867: what the operator relayed is briefing-visible, verbatim, and
    clearly marked as NOT something the client wrote on the portal."""
    payload = {
        "qa": [],
        "unpaired_answers": [],
        "operator_notes": [
            {"seq": 2, "text": "Household of two; no logins needed.", "actor": "operator:jane"},
            {"seq": 5, "text": "Calendar is a nice-to-have.", "actor": "operator:jane"},
        ],
        "decisions": [],
        "archived_decisions": [],
        "narrative": "",
    }
    out = decomposition_chat.render_running_context_section(payload)
    assert "Operator-supplied background" in out
    assert "relayed by a human" in out
    assert "[2] Household of two; no logins needed.  (by operator:jane)" in out
    assert "[5] Calendar is a nice-to-have.  (by operator:jane)" in out
    # seq order preserved, and notes never render as decisions.
    assert out.index("Household of two") < out.index("Calendar is a nice-to-have")
    decisions_half = out.split("Current decisions", 1)[1]
    assert "Household of two" not in decisions_half


def test_render_running_context_section_omits_the_heading_with_no_notes():
    out = decomposition_chat.render_running_context_section({"qa": []})
    assert "Operator-supplied background" not in out


def test_a_session_on_another_machine_sees_the_note_in_its_running_context(
    monkeypatch,
):
    """#2867's actual acceptance bar, end to end: a note recorded by the
    operator reaches a session briefed on a DIFFERENT machine with no shared
    transcript. The second machine is a thin client, so it fetches the
    ledger over `/portal-ledger` — exactly what #2750's premise ("any
    session is briefable from it") claims and could not previously deliver
    for operator-supplied context.
    """
    import coord.client as cc
    from coord import portal_store

    # ── machine A (the daemon host): the operator records what they know.
    portal_store.seed_revision("sub_2f6a1c", 1)
    portal_store.append_operator_note(
        "sub_2f6a1c",
        "Spoke to her — it's just the two of them; calendar is a nice-to-have.",
        actor="jane",
    )
    wire_payload = portal_store.render_ledger_payload("sub_2f6a1c")

    # ── machine B: a thin client, no shared transcript, reads over HTTP.
    monkeypatch.setattr(
        cc, "resolve_board_service",
        lambda *a, **k: cc.ServiceConfig("http://daemon:7435"),
    )

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"payload": wire_payload}

    monkeypatch.setattr(cc.httpx, "get", lambda url, **kw: _Resp())

    # The module-level autouse fixture stubs `fetch_running_context` to "no
    # ledger yet"; this test is precisely about the real one, so call the
    # reference captured at import time (before any fixture could rebind it).
    fetched = _REAL_FETCH_RUNNING_CONTEXT("sub_2f6a1c")
    briefing = decomposition_chat.build_decomposition_chat_briefing(
        submission=SUBMISSION,
        topology_context="(none)",
        discuss=True,
        discuss_reason="under-specified",
        running_context_section=decomposition_chat.render_running_context_section(fetched),
    )
    assert "Operator-supplied background" in briefing
    assert "it's just the two of them" in briefing
    assert "(by operator:jane)" in briefing


def test_headless_decomposition_chat_prompt_has_no_attended_posture():
    """#2867: headless behaviour is unchanged — still one turn, still
    fire-and-forget. The attended addendum must NOT leak into the prompt the
    headless dispatch builds."""
    from coord.agent import DECOMPOSITION_CHAT_ATTENDED_ADDENDUM

    spec = AssignmentSpec(
        repo_name="api",
        repo_path="/tmp/api",
        issue_number=0,
        issue_title="decomposition: sub_2f6a1c",
        briefing="b",
        type="decomposition-chat",
    )
    argv = default_worker_command(spec)
    joined = " ".join(argv)
    assert "decomposition steward" in joined.lower()
    assert DECOMPOSITION_CHAT_ATTENDED_ADDENDUM not in joined
    assert "YOUR FIRST TURN WRITES NOTHING" not in joined


def test_cli_interactive_dry_run_ships_the_attended_wait_posture():
    """#2867: `--interactive` must build a session that STATES its proposed
    exit and stops — the defect being fixed is that #2750 reused the
    headless prompt verbatim, so the attended session enqueued a question in
    the same turn it decided to ask one."""
    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    runner = CliRunner()
    local = _machine("here", ["api"])
    cfg = Config(repos=[_repo("api")], machines=[local])
    with patch("coord.commands.portal._load_config", return_value=cfg), patch(
        "coord.decomposition_chat.resolve_approved_submission", return_value=SUBMISSION
    ), patch("coord.test_orchestrator.local_machine", return_value=local), patch(
        "coord.board_service.resolve", return_value=None
    ), patch("coord.state.record_dispatched_assignment"), patch(
        "coord.interactive.launch_human_attended_interactive"
    ):
        result = runner.invoke(
            portal_group,
            ["decompose-chat", "sub_2f6a1c", "--interactive", "--discuss", "--dry-run"],
        )
    assert result.exit_code == 0, result.output
    # The base prompt is still there...
    assert "decomposition steward" in result.output.lower()
    # ...plus the attended posture: write nothing, propose, wait.
    assert "YOUR FIRST TURN WRITES NOTHING" in result.output
    assert "END YOUR TURN AND WAIT" in result.output
    assert "PROPOSED EXIT" in result.output
    # ...and the operator-note offer, so the operator need not know the
    # command exists.
    assert "coord portal note" in result.output


def test_cli_interactive_computes_and_writes_house_stack_section(tmp_path, monkeypatch):
    """#2997 fix round: `_run_decompose_chat_interactive` is the documented
    `--interactive` counterpart to the headless `dispatch_decomposition_chat`
    (see `test_dispatch_forwards_house_stack_context_into_the_briefing`
    above) and must compute the same HOUSE STACK section rather than
    silently falling back to `build_decomposition_chat_briefing`'s own
    "(not computed for this briefing)" placeholder. Regression case for the
    review finding on this issue: an attended intake session for a
    greenfield repo must still see the fleet's Cloudflare stack.
    """
    import tempfile as _tempfile
    from pathlib import Path as _Path

    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    # #2170 posture: the CLI drops its briefing in `tempfile.gettempdir()`,
    # a process-global shared path keyed only on the submission id. Point it
    # at this test's own tmp_path so the assertions below can never read a
    # neighbouring test's leftovers (or trip over an unwritable ambient
    # $TMPDIR on some other host).
    monkeypatch.setattr(_tempfile, "tempdir", str(tmp_path))

    local = _machine("here", ["api"])
    cfg = Config(repos=[_repo("api"), _repo("coord-portal")], machines=[local])

    def _list_dir(repo, path, branch):
        if path == "" and repo == "acme/coord-portal":
            return ["wrangler.toml"]
        return []

    monkeypatch.setattr("coord.github_ops.list_repo_dir", _list_dir)
    monkeypatch.setattr("coord.github_ops.list_repo_subdirs", lambda repo, path, branch: [])
    monkeypatch.setattr("coord.github_ops.get_repo_file", lambda repo, path, branch: "")

    runner = CliRunner()
    with patch("coord.commands.portal._load_config", return_value=cfg), patch(
        "coord.decomposition_chat.resolve_approved_submission", return_value=SUBMISSION
    ), patch("coord.test_orchestrator.local_machine", return_value=local), patch(
        "coord.board_service.resolve", return_value=None
    ), patch(
        "coord.state.record_dispatched_assignment"
    ), patch(
        "coord.interactive.launch_human_attended_interactive"
    ):
        result = runner.invoke(
            portal_group,
            ["decompose-chat", "sub_2f6a1c", "--interactive", "--discuss", "--dry-run"],
        )
    assert result.exit_code == 0, result.output

    brief_path = _Path(_tempfile.gettempdir()) / "coord-intake-sub_2f6a1c.md"
    briefing_on_disk = brief_path.read_text(encoding="utf-8")
    assert "HOUSE STACK" in briefing_on_disk
    assert "coord-portal" in briefing_on_disk
    assert "Cloudflare" in briefing_on_disk
    # The submission's own mapped repo ("api") must not appear in the
    # HOUSE STACK per-repo list — only as MAPPED REPO(S)/topology, same as
    # the headless dispatcher's own guarantee.
    house_stack_section = briefing_on_disk.split("HOUSE STACK", 1)[1].split(
        "RUNNING CONTEXT", 1
    )[0]
    assert "- api (" not in house_stack_section
    # ...and the seed prompt pointer now names it too.
    assert "house stack" in result.output.lower() or "house stack" in briefing_on_disk.lower()


def test_cli_interactive_survives_a_house_stack_probe_that_explodes(tmp_path, monkeypatch):
    """#2997 CI-fix round, black-box half: drive the real CLI and assert on
    what it renders. An attended intake session must still start — and still
    write its briefing — when the fleet-stack probe raises an un-typed
    lookup failure, instead of dying with a traceback and costing the
    operator the whole session over an informational paragraph.
    """
    import tempfile as _tempfile
    from pathlib import Path as _Path

    from click.testing import CliRunner

    from coord.commands.portal import portal_group

    # Same #2170 isolation as the sibling test above.
    monkeypatch.setattr(_tempfile, "tempdir", str(tmp_path))

    local = _machine("here", ["api"])
    cfg = Config(repos=[_repo("api"), _repo("coord-portal")], machines=[local])

    def _boom(repo, path, branch):
        raise KeyError("name")

    monkeypatch.setattr("coord.github_ops.list_repo_dir", _boom)
    monkeypatch.setattr("coord.github_ops.list_repo_subdirs", _boom)

    brief_path = _Path(_tempfile.gettempdir()) / "coord-intake-sub_2f6a1c.md"

    runner = CliRunner()
    with patch("coord.commands.portal._load_config", return_value=cfg), patch(
        "coord.decomposition_chat.resolve_approved_submission", return_value=SUBMISSION
    ), patch("coord.test_orchestrator.local_machine", return_value=local), patch(
        "coord.board_service.resolve", return_value=None
    ), patch(
        "coord.state.record_dispatched_assignment"
    ), patch(
        "coord.interactive.launch_human_attended_interactive"
    ):
        result = runner.invoke(
            portal_group,
            ["decompose-chat", "sub_2f6a1c", "--interactive", "--discuss", "--dry-run"],
        )
    assert result.exit_code == 0, result.output
    assert "INTAKE SESSION" in result.output

    briefing_on_disk = brief_path.read_text(encoding="utf-8")
    assert "HOUSE STACK" in briefing_on_disk
    assert "no recognisable stack/deploy signal" in briefing_on_disk


# ── Size-triage work-dispatch entry (read-only, sonnet-pinned) ─────────────────


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeHTTPClient:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, *, json: dict, timeout: float) -> _FakeHTTPResponse:
        self.calls.append((url, json))
        return _FakeHTTPResponse(self._payload)


class _RejectingHTTPClient:
    def post(self, url: str, *, json: dict, timeout: float):
        import httpx

        raise httpx.ConnectError("connection refused")


_SPLIT_RESPONSE = """Looking at this issue now.

SIZE_TRIAGE_VERDICT: split
## Child 1: Add the scorer
Pure heuristic scoring, no agent involved.

## Files
- coord/preflight_size.py
- tests/test_preflight_size.py

## Child 2: Add the triage dispatch entry
Read-only sonnet-pinned agent that proposes SPLIT/PROCEED.

## Files
- coord/decomposition_chat.py
- tests/test_decomposition_chat.py

END_SIZE_TRIAGE
"""

_PROCEED_RESPONSE = """Reviewed the issue; it is small and self-contained.

SIZE_TRIAGE_VERDICT: proceed
END_SIZE_TRIAGE
"""

_MALFORMED_RESPONSE_NO_TERMINATOR = """SIZE_TRIAGE_VERDICT: split
## Child 1: Oops
Response got truncated before the terminator.
"""

_MALFORMED_RESPONSE_NO_VERDICT = """I looked at the issue and think it's fine as-is.
END_SIZE_TRIAGE
"""

_MARKER_MENTIONED_BEFORE_VERDICT_RESPONSE = """I will end with END_SIZE_TRIAGE when done.

SIZE_TRIAGE_VERDICT: split
## Child 1: Only child
Session died here before the terminator.
## Files
- a.py
"""


class TestSizeTriageReviewTargetFor:
    def test_non_numeric_sentinel(self):
        target = decomposition_chat.size_triage_review_target_for(3818)
        assert "3818" in target
        with pytest.raises(ValueError):
            int(target)


class TestIsSizeTriageReviewTarget:
    """#3971: the inverse of `size_triage_review_target_for` — recognising a
    size-triage `review_target` back out of a board row, so a caller like
    `coord.notify` can tell it apart from a real PR review."""

    def test_recognises_its_own_sentinel(self):
        target = decomposition_chat.size_triage_review_target_for(3818)
        assert decomposition_chat.is_size_triage_review_target(target) is True

    def test_rejects_a_real_pr_number(self):
        assert decomposition_chat.is_size_triage_review_target("42") is False

    def test_rejects_none_and_empty(self):
        assert decomposition_chat.is_size_triage_review_target(None) is False
        assert decomposition_chat.is_size_triage_review_target("") is False


class TestIsSizeTriagePendingReason:
    """#3971: the marker `enforce_preflight_guard` embeds in its "retry
    once it posts its verdict" refusal, and nothing else, so
    `coord.drive_queue._reconcile_running` can park on it instead of
    blocking on the generic `exit_refused` classification every other
    `DispatchRefused` shares."""

    def test_recognises_the_marker(self):
        text = (
            f"issue #99 flagged ... retry once it posts its verdict. "
            f"{decomposition_chat.SIZE_TRIAGE_PENDING_MARKER}"
        )
        assert decomposition_chat.is_size_triage_pending_reason(text) is True

    def test_rejects_unrelated_text(self):
        assert decomposition_chat.is_size_triage_pending_reason(
            "issue #99 is part of oracle-opted-in milestone ms-51"
        ) is False

    def test_rejects_none_and_empty(self):
        assert decomposition_chat.is_size_triage_pending_reason(None) is False
        assert decomposition_chat.is_size_triage_pending_reason("") is False


class TestBuildSizeTriageBriefing:
    def test_includes_issue_body_and_contract(self):
        briefing = decomposition_chat.build_size_triage_briefing(
            issue_number=3818,
            issue_title="Preflight guard: work-dispatch entry",
            issue_body="Add a work-dispatch entry point to decomposition_chat.py.",
            repo_github="acme/code-coordinator",
        )
        assert "#3818" in briefing
        assert "Add a work-dispatch entry point" in briefing
        assert "SIZE_TRIAGE_VERDICT: split" in briefing
        assert "SIZE_TRIAGE_VERDICT: proceed" in briefing
        assert "END_SIZE_TRIAGE" in briefing
        assert "HARD REQUIREMENT" in briefing
        # #4031: the required-output template demonstrates the `After:`
        # dependency line and explains when to use it.
        assert "After: Child 1" in briefing
        assert "consumes a type, API, or other seam" in briefing
        assert "no unfilled placeholder" in briefing
        # #4363: the briefing must also teach the escape hatch for a child
        # that names an earlier one purely for context — otherwise the
        # verifier's acceptance of the marker never gets exercised because
        # no agent ever writes it.
        from coord.preflight_size import NO_SEQUENCING_DEPENDENCY_MARKER

        assert NO_SEQUENCING_DEPENDENCY_MARKER in briefing
        assert "can land independently" in briefing

    def test_includes_size_signals_when_given(self):
        briefing = decomposition_chat.build_size_triage_briefing(
            issue_number=3818,
            issue_title="t",
            issue_body="b",
            repo_github="acme/code-coordinator",
            size_signals=["touches 14 files across 5 directories"],
        )
        assert "touches 14 files across 5 directories" in briefing

    def test_includes_graph_context_when_given(self):
        briefing = decomposition_chat.build_size_triage_briefing(
            issue_number=3818,
            issue_title="t",
            issue_body="b",
            repo_github="acme/code-coordinator",
            graph_context="coord/decomposition_chat.py -> coord/gate_b.py (precedent)",
        )
        assert "coord/decomposition_chat.py -> coord/gate_b.py" in briefing

    def test_missing_graph_context_still_builds(self):
        briefing = decomposition_chat.build_size_triage_briefing(
            issue_number=3818,
            issue_title="t",
            issue_body="b",
            repo_github="acme/code-coordinator",
        )
        assert "No graph context was supplied" in briefing


class TestParseSizeTriageResponse:
    def test_parses_split_into_split_proposal_with_ordered_children(self):
        proposal = decomposition_chat.parse_size_triage_response(
            _SPLIT_RESPONSE,
            repo_name="code-coordinator",
            issue_number=3818,
            issue_title="Preflight guard",
        )
        assert proposal is not None
        assert proposal.repo_name == "code-coordinator"
        assert proposal.issue_number == 3818
        assert [c.title for c in proposal.chunks] == [
            "Add the scorer",
            "Add the triage dispatch entry",
        ]
        assert proposal.chunks[0].files_likely == [
            "coord/preflight_size.py",
            "tests/test_preflight_size.py",
        ]
        assert proposal.chunks[1].files_likely == [
            "coord/decomposition_chat.py",
            "tests/test_decomposition_chat.py",
        ]
        assert "Pure heuristic scoring" in proposal.chunks[0].scope
        # The files list itself must not leak into the prose scope text.
        assert "coord/preflight_size.py" not in proposal.chunks[0].scope

    def test_parses_proceed_as_none(self):
        proposal = decomposition_chat.parse_size_triage_response(
            _PROCEED_RESPONSE,
            repo_name="code-coordinator",
            issue_number=3818,
            issue_title="Preflight guard",
        )
        assert proposal is None

    def test_missing_terminator_raises(self):
        with pytest.raises(decomposition_chat.SizeTriageError):
            decomposition_chat.parse_size_triage_response(
                _MALFORMED_RESPONSE_NO_TERMINATOR,
                repo_name="code-coordinator",
                issue_number=3818,
                issue_title="Preflight guard",
            )

    def test_missing_verdict_line_raises(self):
        with pytest.raises(decomposition_chat.SizeTriageError):
            decomposition_chat.parse_size_triage_response(
                _MALFORMED_RESPONSE_NO_VERDICT,
                repo_name="code-coordinator",
                issue_number=3818,
                issue_title="Preflight guard",
            )

    def test_split_with_no_child_headings_raises(self):
        with pytest.raises(decomposition_chat.SizeTriageError):
            decomposition_chat.parse_size_triage_response(
                "SIZE_TRIAGE_VERDICT: split\nEND_SIZE_TRIAGE\n",
                repo_name="code-coordinator",
                issue_number=3818,
                issue_title="Preflight guard",
            )

    def test_takes_the_last_verdict_not_the_briefing_s_worked_example(self):
        """`build_size_triage_briefing` embeds a literal worked example
        containing its own `SIZE_TRIAGE_VERDICT: split` / `## Child 1:` /
        `## Files` / `END_SIZE_TRIAGE` lines. A real response is dispatched
        alongside (and may echo) that briefing, so the parser must take the
        *last* verdict in the text — the agent's actual answer — not the
        first, which would hit the worked example instead."""
        briefing = decomposition_chat.build_size_triage_briefing(
            issue_number=3818,
            issue_title="Preflight guard",
            issue_body="Some oversized issue body.",
            repo_github="acme/code-coordinator",
        )
        raw = briefing + "\n\nSIZE_TRIAGE_VERDICT: proceed\nEND_SIZE_TRIAGE\n"

        proposal = decomposition_chat.parse_size_triage_response(
            raw,
            repo_name="code-coordinator",
            issue_number=3818,
            issue_title="Preflight guard",
        )

        assert proposal is None

    def test_terminator_mentioned_in_prose_before_verdict_does_not_satisfy_gate(self):
        """A truncated response that merely *mentions* END_SIZE_TRIAGE in
        prose before its verdict line must not be accepted as complete —
        the terminator must appear after the chosen verdict line."""
        with pytest.raises(decomposition_chat.SizeTriageError):
            decomposition_chat.parse_size_triage_response(
                _MARKER_MENTIONED_BEFORE_VERDICT_RESPONSE,
                repo_name="code-coordinator",
                issue_number=3818,
                issue_title="Preflight guard",
            )

    def test_after_declaration_is_parsed_onto_the_chunk(self):
        # #4031: an `After: Child N` line declares a semantic dependency
        # file overlap alone can't see — the two children's '## Files'
        # below are disjoint.
        response = """SIZE_TRIAGE_VERDICT: split
## Child 1: Core type
Adds the shared type.

## Files
- coord/a.py

## Child 2: Consumer
Consumes the type Child 1 added.
After: Child 1

## Files
- coord/b.py

END_SIZE_TRIAGE
"""
        proposal = decomposition_chat.parse_size_triage_response(
            response,
            repo_name="code-coordinator",
            issue_number=4031,
            issue_title="Dependent split",
        )
        assert proposal is not None
        assert proposal.chunks[0].after == ()
        assert proposal.chunks[1].after == (1,)
        # The declaration line itself must not leak into the rendered scope.
        assert "After:" not in proposal.chunks[1].scope
        assert "Consumes the type Child 1 added." in proposal.chunks[1].scope

    def test_after_declaration_accepts_multiple_bare_numbers(self):
        response = """SIZE_TRIAGE_VERDICT: split
## Child 1: First
Prose.

## Files
- coord/a.py

## Child 2: Second
Prose.

## Files
- coord/b.py

## Child 3: Third
Depends on both earlier children.
After: 1, 2

## Files
- coord/c.py

END_SIZE_TRIAGE
"""
        proposal = decomposition_chat.parse_size_triage_response(
            response,
            repo_name="code-coordinator",
            issue_number=4031,
            issue_title="Dependent split",
        )
        assert proposal is not None
        assert proposal.chunks[2].after == (1, 2)

    def test_no_after_line_defaults_to_empty_tuple(self):
        proposal = decomposition_chat.parse_size_triage_response(
            _SPLIT_RESPONSE,
            repo_name="code-coordinator",
            issue_number=3818,
            issue_title="Preflight guard",
        )
        assert proposal is not None
        assert all(c.after == () for c in proposal.chunks)

    def test_after_declaration_survives_the_verify_split_proposal_gate(self):
        """End-to-end #4031 acceptance: a parsed `After: Child 1` edge
        between two disjoint-file children lands in the work order
        `verify_split_proposal` hands back — the whole point being that
        `coord.preflight_size.verify_split_proposal` (not just this
        module's own parser) actually honours the declared edge."""
        from coord.preflight_size import verify_split_proposal

        response = """SIZE_TRIAGE_VERDICT: split
## Child 1: Core type
Adds the shared type.

## Files
- coord/core.py

## Child 2: Consumer
Consumes the type Child 1 added.
After: Child 1

## Files
- coord/consumer.py

END_SIZE_TRIAGE
"""
        proposal = decomposition_chat.parse_size_triage_response(
            response,
            repo_name="code-coordinator",
            issue_number=4031,
            issue_title="Dependent split",
        )
        assert proposal is not None

        verification = verify_split_proposal(proposal)
        assert verification.ok is True
        assert verification.work_order is not None
        assert verification.work_order.nodes[1].after == (1,)

    def test_no_sequencing_dependency_marker_survives_parse_and_verify(self):
        """#4363 end-to-end acceptance: a real `SIZE_TRIAGE_VERDICT: split`
        response whose child names an earlier child in prose purely for
        context, backed by the `No sequencing dependency.` marker line
        instead of an `After:` line, parses into `chunk.scope` intact and
        is then ACCEPTED by `verify_split_proposal` — the actual
        quadraui#3253/#3318 shape, as opposed to a hand-built `SplitChunk`
        that never exercises this module's own parser at all."""
        from coord.preflight_size import verify_split_proposal

        response = """SIZE_TRIAGE_VERDICT: split
## Child 1: Core type
Adds the shared type.

## Files
- coord/core.py

## Child 2: Ribbon composite
Depends on Child 1 only for visual completeness, not for compiling — can land independently.
No sequencing dependency.

## Files
- coord/ribbon.py

END_SIZE_TRIAGE
"""
        proposal = decomposition_chat.parse_size_triage_response(
            response,
            repo_name="code-coordinator",
            issue_number=4363,
            issue_title="Context-only mention split",
        )
        assert proposal is not None
        # The marker line is prose, not a structured field like `After:` —
        # it stays in `scope` and is read from there by the verifier.
        assert "No sequencing dependency." in proposal.chunks[1].scope
        assert proposal.chunks[1].after == ()

        verification = verify_split_proposal(proposal)
        assert verification.ok is True
        assert verification.work_order is not None
        assert verification.work_order.nodes[1].after == ()

    def test_child_with_no_declared_files_raises(self):
        """A `## Child N:` section with a `## Files` heading but no file
        bullets underneath (or no `## Files` heading at all) can't be
        dispatched as its own scoped work item, so it must raise rather
        than silently produce a chunk with an empty `files_likely`."""
        response = """SIZE_TRIAGE_VERDICT: split
## Child 1: Scoped child
Some prose.
## Files
- coord/decomposition_chat.py

## Child 2: Unscoped child
Prose only, no files declared anywhere in this section.
END_SIZE_TRIAGE
"""
        with pytest.raises(decomposition_chat.SizeTriageError, match="child 2"):
            decomposition_chat.parse_size_triage_response(
                response,
                repo_name="code-coordinator",
                issue_number=3818,
                issue_title="Preflight guard",
            )


class TestDispatchSizeTriageReview:
    def test_happy_path_dispatches_readonly_sonnet_review(self):
        from coord.models import Board

        board = Board()
        client = _FakeHTTPClient({"id": "st-1"})
        machine = _machine("laptop", ["api"])
        repo = _repo("api")

        with patch("coord.state.record_dispatched_assignment") as mock_record:
            assignment = decomposition_chat.dispatch_size_triage_review(
                repo_cfg=repo,
                machine=machine,
                issue_number=3818,
                issue_title="Preflight guard",
                issue_body="Some oversized issue body.",
                board=board,
                http_client=client,
                now=1000.0,
            )

        # Pinned to sonnet, read-only via type="review", and found on the board.
        assert assignment.model == "sonnet"
        assert assignment.type == "review"
        assert assignment.review_target == "size-triage-3818"
        assert assignment in board.active
        mock_record.assert_called_once()

        assert len(client.calls) == 1
        _url, payload = client.calls[0]
        assert payload["type"] == "review"
        assert payload["model"] == "sonnet"
        assert payload["system_prompt"] == decomposition_chat.SIZE_TRIAGE_SYSTEM_PROMPT
        assert payload["issue_number"] == 3818
        assert "Some oversized issue body." in payload["briefing"]

    def test_never_files_issues_or_mutates_the_drive_queue(self):
        """This entry only proposes — filing/queuing a proposal is a
        separate, later, gated step performed by a different agent.

        Two checks, since patching a seam this function never reaches would
        make the assertion below pass vacuously: (1) a positive control
        proves the `coord.github_ops.post_issue_comment` trap actually
        fires when something calls it, so the negative assertion means
        something; and (2) a structural check confirms
        `dispatch_size_triage_review`'s own source never references
        `coord.github_ops` or `coord.drive_queue` at all, since neither
        module sits on this function's call path for a mock to intercept.
        """
        import inspect

        from coord.models import Board

        board = Board()
        client = _FakeHTTPClient({"id": "st-1"})
        machine = _machine("laptop", ["api"])
        repo = _repo("api")

        with patch("coord.state.record_dispatched_assignment"), patch(
            "coord.github_ops.post_issue_comment",
            side_effect=AssertionError("must not post/file anything"),
        ) as mock_comment:
            decomposition_chat.dispatch_size_triage_review(
                repo_cfg=repo,
                machine=machine,
                issue_number=3818,
                issue_title="Preflight guard",
                issue_body="Some oversized issue body.",
                board=board,
                http_client=client,
            )
            mock_comment.assert_not_called()

            # Positive control: the trap is live, not vacuous — calling the
            # patched function really does raise.
            with pytest.raises(AssertionError, match="must not post"):
                mock_comment("control-call")

        source = inspect.getsource(decomposition_chat.dispatch_size_triage_review)
        assert "github_ops" not in source
        assert "drive_queue" not in source

    def test_raises_size_triage_error_when_machine_unreachable(self):
        from coord.models import Board

        board = Board()
        machine = _machine("laptop", ["api"])
        repo = _repo("api")

        with pytest.raises(decomposition_chat.SizeTriageError):
            decomposition_chat.dispatch_size_triage_review(
                repo_cfg=repo,
                machine=machine,
                issue_number=3818,
                issue_title="Preflight guard",
                issue_body="body",
                board=board,
                http_client=_RejectingHTTPClient(),
            )
        # A failed dispatch must not leave a phantom running assignment.
        assert board.active == []

    def test_raises_size_triage_error_when_machine_missing_repo_path(self):
        from coord.models import Board, Machine

        board = Board()
        bare_machine = Machine(name="bare", host="bare.tail", repos=["api"])
        repo = _repo("api")

        with pytest.raises(decomposition_chat.SizeTriageError):
            decomposition_chat.dispatch_size_triage_review(
                repo_cfg=repo,
                machine=bare_machine,
                issue_number=3818,
                issue_title="Preflight guard",
                issue_body="body",
                board=board,
                http_client=_FakeHTTPClient({"id": "st-1"}),
            )
        assert board.active == []


class TestFileAndQueueSplitProposal:
    """#3830: `file_and_queue_split_proposal` files a verified
    `SplitProposal` as a real epic + children, splices the remapped work
    order into the epic body, chains the children in the drive queue, and
    supersedes (closes, with a confirmed readback) the original issue."""

    def _proposal(self) -> "decomposition_chat.SplitProposal":
        from coord.models import SplitChunk, SplitProposal

        return SplitProposal(
            id=0, repo_name="api", issue_number=99, issue_title="A giant issue",
            rationale="too big for one worker", chunks=[
                SplitChunk(title="Part 1", scope="do part 1", files_likely=["a.py"]),
                SplitChunk(title="Part 2", scope="do part 2", files_likely=["b.py"]),
            ],
        )

    def _verification(self) -> "decomposition_chat.SplitVerification":
        from coord.milestone_order import WorkOrder, WorkOrderNode
        from coord.preflight_size import SplitVerification

        return SplitVerification(
            ok=True, reason=None, epic_body="rationale text",
            work_order=WorkOrder(nodes=(
                WorkOrderNode(issue_number=1, after=()),
                WorkOrderNode(issue_number=2, after=(1,)),
            )),
        )

    @patch("coord.github_ops.get_issue_comments")
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    @patch("coord.state.get_drive_queue_entry")
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    def test_files_epic_children_queues_and_supersedes(
        self, mock_create_issue, mock_update_body, mock_close_issue,
        mock_get_issue_state, mock_enqueue, mock_get_entry,
        mock_get_issue, mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        mock_get_issue_comments.return_value = []
        from coord.models import Repo

        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},
            {"number": 501, "url": "https://x/501"},
            {"number": 502, "url": "https://x/502"},
        ]
        mock_get_entry.return_value = {"after_json": []}
        mock_get_issue_state.return_value = "closed"
        mock_get_issue.return_value = {"milestone": None}
        mock_get_open_issues.return_value = []
        repo = Repo(name="api", github="acme/api")

        epic_number = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        assert epic_number == 500
        # Epic filed first, carrying the tracking label.
        epic_kwargs = mock_create_issue.call_args_list[0].kwargs
        assert epic_kwargs["labels"] == ["epic"]
        assert epic_kwargs["title"] == "A giant issue (split)"
        # Each chunk filed in order as a plain child issue.
        part1_kwargs = mock_create_issue.call_args_list[1].kwargs
        assert part1_kwargs["title"] == "Part 1"
        assert "a.py" in part1_kwargs["body"]
        part2_kwargs = mock_create_issue.call_args_list[2].kwargs
        assert part2_kwargs["title"] == "Part 2"

        # The placeholder work order (1, 2) must be remapped onto the real
        # issue numbers (501, 502) before being spliced into the epic body.
        update_args = mock_update_body.call_args
        assert update_args.args[0] == "acme/api"
        assert update_args.args[1] == 500
        new_body = update_args.args[2]
        assert "#501" in new_body
        assert "#502" in new_body

        # Children queued in `repo#N` `after` form, chained off each other.
        enqueue_calls = {
            call.args[:2]: call.kwargs.get("after") for call in mock_enqueue.call_args_list
        }
        assert enqueue_calls[("api", 501)] is None
        assert enqueue_calls[("api", 502)] == ["api#501"]

        # The original is force-closed (its own body may already carry a
        # `## Sub-issues` block from a prior pass) and the close is
        # confirmed with a readback before the function returns.
        close_args, close_kwargs = mock_close_issue.call_args
        assert close_args == ("acme/api", 99)
        assert close_kwargs["force"] is True
        assert "500" in close_kwargs["comment"]
        mock_get_issue_state.assert_called_once_with("acme/api", 99)

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    @patch("coord.state.get_drive_queue_entry")
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    def test_raises_when_close_does_not_read_back_closed(
        self, mock_create_issue, mock_update_body, mock_close_issue,
        mock_get_issue_state, mock_enqueue, mock_get_entry,
        mock_get_issue, mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        """`close_issue()` returning without raising only proves the close
        REQUEST was issued — if GitHub still reports the original issue as
        open (a race, a no-op implementation, ...) this must raise rather
        than let the caller believe the original was superseded (#2096)."""
        from coord.models import Repo

        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},
            {"number": 501, "url": "https://x/501"},
            {"number": 502, "url": "https://x/502"},
        ]
        mock_get_entry.return_value = {"after_json": []}
        mock_get_issue_state.return_value = "open"
        mock_get_issue.return_value = {"milestone": None}
        mock_get_open_issues.return_value = []
        repo = Repo(name="api", github="acme/api")

        with pytest.raises(RuntimeError, match="did not read back closed"):
            decomposition_chat.file_and_queue_split_proposal(
                proposal=self._proposal(), verification=self._verification(), repo=repo,
            )
        mock_close_issue.assert_called_once()

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    @patch("coord.state.get_drive_queue_entry")
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    def test_raises_when_queued_child_does_not_read_back(
        self, mock_create_issue, mock_update_body, mock_close_issue,
        mock_enqueue, mock_get_entry, mock_get_issue, mock_get_open_issues,
        mock_get_issue_comments,
    ) -> None:
        """An unconfirmed queue insert is not a queued child — the original
        must not be closed if a child never read back from the drive
        queue."""
        from coord.models import Repo

        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},
            {"number": 501, "url": "https://x/501"},
            {"number": 502, "url": "https://x/502"},
        ]
        mock_get_entry.return_value = None
        mock_get_issue.return_value = {"milestone": None}
        mock_get_open_issues.return_value = []
        repo = Repo(name="api", github="acme/api")

        with pytest.raises(RuntimeError, match="did not read back"):
            decomposition_chat.file_and_queue_split_proposal(
                proposal=self._proposal(), verification=self._verification(), repo=repo,
            )
        mock_close_issue.assert_not_called()

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    @patch("coord.state.get_drive_queue_entry")
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    def test_sealed_amendment_node_gets_a_real_filed_issue(
        self, mock_create_issue, mock_update_body, mock_close_issue,
        mock_get_issue_state, mock_enqueue, mock_get_entry,
        mock_get_issue, mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        """#4176: a `group: sealed-amendment` node in `work_order` is a
        synthetic placeholder (#3 — strictly above the 2 real chunk
        positions) `verify_split_proposal` inserted ahead of child 2
        because it found child 2's `removes`/`introduces` symbol still
        referenced in a sealed path. The filer must file a real tracking
        issue for it and remap the DAG onto real numbers — not KeyError
        trying to look up a position no `proposal.chunks` loop ever
        touches."""
        from coord.milestone_order import WorkOrder, WorkOrderNode
        from coord.models import Repo
        from coord.preflight_size import SealedAmendment, SplitVerification

        verification = SplitVerification(
            ok=True, reason=None, epic_body="rationale text",
            work_order=WorkOrder(nodes=(
                WorkOrderNode(issue_number=1, after=()),
                WorkOrderNode(issue_number=3, group="sealed-amendment", after=()),
                WorkOrderNode(issue_number=2, after=(1, 3)),
            )),
            sealed_amendments=(
                SealedAmendment(
                    chunk_position=2, chunk_title="Part 2", symbol="draw_tooltip",
                    declared_as="removes",
                    sealed_paths=("tests/acceptance/c0_paint_smoke.rs",),
                ),
            ),
        )

        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},  # epic
            {"number": 501, "url": "https://x/501"},  # Part 1
            {"number": 502, "url": "https://x/502"},  # Part 2
            {"number": 503, "url": "https://x/503"},  # sealed-amendment step
        ]
        mock_get_entry.return_value = {"after_json": []}
        mock_get_issue_state.return_value = "closed"
        mock_get_issue.return_value = {"milestone": None}
        mock_get_open_issues.return_value = []
        repo = Repo(name="api", github="acme/api")

        epic_number = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=verification, repo=repo,
        )

        assert epic_number == 500
        assert mock_create_issue.call_count == 4
        amendment_kwargs = mock_create_issue.call_args_list[3].kwargs
        assert "#502" in amendment_kwargs["title"]
        assert "draw_tooltip" in amendment_kwargs["body"]
        assert "tests/acceptance/c0_paint_smoke.rs" in amendment_kwargs["body"]

        # #4179: the filed issue names the actual commands a leg runs —
        # the only surface today that tells one this flow exists at all.
        assert "coord acceptance propose-amendment" in amendment_kwargs["body"]
        assert "coord acceptance verify-amendment" in amendment_kwargs["body"]
        assert "coord acceptance approve-amendment" in amendment_kwargs["body"]
        assert "coord acceptance apply-amendment" in amendment_kwargs["body"]

        # The remapped work order spliced into the epic body carries the
        # amendment's real filed number (503), not the synthetic
        # placeholder (3), and child #502 still depends on it.
        new_body = mock_update_body.call_args.args[2]
        assert "#503" in new_body
        assert "#501" in new_body
        assert "#502" in new_body


class TestFileAndQueueSplitProposalRecoversPlaceholderFiles:
    """#4474, the quadraui#3721 incident: a proposal whose only defect was
    two placeholder `## Files` entries among seven real ones got thrown
    away whole by `verify_split_proposal` — this is the end-to-end "files
    anyway" path: `verify_split_proposal` drops the placeholder(s) and
    records them, and the filer notes the drop on the affected child's own
    body rather than silently losing what the triage agent proposed."""

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.github_ops.get_issue", return_value={"milestone": None})
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    def test_placeholder_is_dropped_and_noted_on_the_affected_child(
        self, mock_create_issue, mock_update_body, mock_close_issue,
        mock_get_issue_state, mock_enqueue, mock_get_entry,
        mock_get_issue, mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        from coord.models import Repo, SplitChunk, SplitProposal
        from coord.preflight_size import verify_split_proposal

        proposal = SplitProposal(
            id=0, repo_name="api", issue_number=99, issue_title="A giant issue",
            rationale="too big for one worker", chunks=[
                SplitChunk(title="Part 1", scope="do part 1", files_likely=["a.py"]),
                SplitChunk(
                    title="Part 2", scope="do part 2",
                    files_likely=["b.py", "examples/tui_<name>.rs"],
                    after=(1,),
                ),
            ],
        )
        verification = verify_split_proposal(proposal)
        assert verification.ok is True
        assert len(verification.placeholder_files) == 1

        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},  # epic
            {"number": 501, "url": "https://x/501"},  # Part 1
            {"number": 502, "url": "https://x/502"},  # Part 2
        ]
        repo = Repo(name="api", github="acme/api")

        epic_number = decomposition_chat.file_and_queue_split_proposal(
            proposal=proposal, verification=verification, repo=repo,
        )

        assert epic_number == 500
        part1_kwargs = mock_create_issue.call_args_list[1].kwargs
        assert "examples/tui_<name>.rs" not in part1_kwargs["body"]
        part2_kwargs = mock_create_issue.call_args_list[2].kwargs
        assert "b.py" in part2_kwargs["body"]
        # The dropped placeholder is named in the child's own body, not
        # silently lost.
        assert "examples/tui_<name>.rs" in part2_kwargs["body"]
        assert "placeholder" in part2_kwargs["body"]
        # And the real `## Files` block only ever carried the concrete
        # file as a bullet — the placeholder appears only inside the note's
        # backticked prose, never as a `- <path>` entry
        # `coord.overlap_predict.parse_declared_files` would read.
        assert "- b.py" in part2_kwargs["body"]
        assert "- examples/tui_<name>.rs" not in part2_kwargs["body"]

        # Children still queued and chained — the recovery changes what
        # gets filed, not whether the queue edges land.
        enqueue_calls = {
            call.args[:2]: call.kwargs.get("after")
            for call in mock_enqueue.call_args_list
        }
        assert enqueue_calls[("api", 501)] is None
        assert enqueue_calls[("api", 502)] == ["api#501"]


class TestFileAndQueueSplitProposalCrossBackendOrderingAndBody:
    """#4081 acceptance: a seam+per-backend split's children are chained
    after the seam on BOTH the drive-queue rows and the epic's `##
    Sub-issues`/`## Work order` (parsed), every child carries the parent's
    full original body verbatim, and a root chunk (the seam) inherits
    whatever the original issue's own drive-queue row already declared as
    its own prereq."""

    _PARENT_BODY = (
        "Approved design: ListView becomes a seam-backed widget.\n\n"
        "## Deletion list\n\n- src/tui/list_view.rs\n- src/gtk/list_view.rs\n"
    )

    def _proposal(self) -> "decomposition_chat.SplitProposal":
        from coord.models import SplitChunk, SplitProposal

        return SplitProposal(
            id=0, repo_name="api", issue_number=99,
            issue_title="Pilot 1: ListView end to end",
            rationale="cross-backend rule split", chunks=[
                SplitChunk(
                    title="Pilot 1: ListView end to end (seam)",
                    scope="seam scope", files_likely=["src/shared/contract.rs"],
                ),
                SplitChunk(
                    title="Pilot 1: ListView end to end (tui)",
                    scope="tui scope", files_likely=["src/tui/list_view.rs"],
                    after=(1,),
                ),
                SplitChunk(
                    title="Pilot 1: ListView end to end (gtk)",
                    scope="gtk scope", files_likely=["src/gtk/list_view.rs"],
                    after=(1,),
                ),
            ],
        )

    def _verification(self) -> "decomposition_chat.SplitVerification":
        from coord.milestone_order import WorkOrder, WorkOrderNode, render_sub_issues
        from coord.preflight_size import SplitVerification

        work_order = WorkOrder(nodes=(
            WorkOrderNode(issue_number=1, after=()),
            WorkOrderNode(issue_number=2, after=(1,)),
            WorkOrderNode(issue_number=3, after=(1,)),
        ))
        epic_body = "## Sub-issues\n" + render_sub_issues(work_order)
        return SplitVerification(
            ok=True, reason=None, epic_body=epic_body, work_order=work_order,
        )

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.state.get_drive_queue_entry")
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.get_issue")
    def test_ordering_and_body_on_a_fresh_tracker(
        self, mock_get_issue, mock_create_issue, mock_update_body,
        mock_close_issue, mock_get_issue_state, mock_enqueue, mock_get_entry,
        mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        mock_get_issue.return_value = {
            "milestone": None, "body": self._PARENT_BODY,
        }
        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},  # tracker epic
            {"number": 501, "url": "https://x/501"},  # seam
            {"number": 502, "url": "https://x/502"},  # tui
            {"number": 503, "url": "https://x/503"},  # gtk
        ]
        # First read is the ORIGINAL's own queue entry (its own prereq to
        # inherit); the rest are per-child readback confirmations.
        mock_get_entry.side_effect = [
            {"after_json": ["api#10"]},
            {"issue_number": 501},
            {"issue_number": 502},
            {"issue_number": 503},
        ]
        repo = Repo(name="api", github="acme/api")

        epic_number = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )
        assert epic_number == 500

        # Every filed child body contains the ORIGINAL's full body,
        # verbatim — never a one-line summary (#4081).
        for call in mock_create_issue.call_args_list[1:]:
            assert self._PARENT_BODY in call.kwargs["body"]

        # And each child's own `chunk.scope` — the only per-child spec the
        # paid size-triage / `coord.brain` split paths ever produce — is
        # carried in its header, not dropped (#4081 review).
        seam_body, tui_body, gtk_body = (
            call.kwargs["body"] for call in mock_create_issue.call_args_list[1:]
        )
        assert "seam scope" in seam_body
        assert "tui scope" in tui_body
        assert "gtk scope" in gtk_body

        # The drive-queue rows: the seam (a root — no declared `after`)
        # inherits the original's own prereq; both backend children are
        # chained after the seam's REAL number.
        enqueue_calls = {
            call.args[:2]: call.kwargs.get("after")
            for call in mock_enqueue.call_args_list
        }
        assert enqueue_calls[("api", 501)] == ["api#10"]
        assert enqueue_calls[("api", 502)] == ["api#501"]
        assert enqueue_calls[("api", 503)] == ["api#501"]

        # And the epic's own `## Sub-issues`/`## Work order` (parsed)
        # agrees — not just the queue rows (#2096, one question one
        # answer).
        from coord.milestone_order import parse_sub_issues, parse_work_order

        final_body = mock_update_body.call_args_list[-1].args[2]
        parsed_sub = parse_sub_issues(final_body)
        parsed_work = parse_work_order(final_body)
        all_nodes = list(parsed_sub.nodes) + list(parsed_work.nodes)
        by_number = {n.issue_number: n for n in all_nodes}
        assert 501 in by_number[502].after
        assert 501 in by_number[503].after


class TestFileAndQueueSplitProposalRefusesAlreadySuperseded:
    """#4077: a belt-and-braces re-read right before filing anything —
    catches a duplicate/replayed attempt even when the caller's own
    earlier check (`find_filed_split_epic` in `auto_split_needs_
    decomposition`/`coord.board_doctor_policy`) raced and missed it."""

    def _proposal(self) -> "decomposition_chat.SplitProposal":
        from coord.models import SplitChunk, SplitProposal

        return SplitProposal(
            id=0, repo_name="api", issue_number=99, issue_title="A giant issue",
            rationale="too big for one worker", chunks=[
                SplitChunk(title="Part 1", scope="do part 1", files_likely=["a.py"]),
            ],
        )

    def _verification(self) -> "decomposition_chat.SplitVerification":
        from coord.milestone_order import WorkOrder, WorkOrderNode
        from coord.preflight_size import SplitVerification

        return SplitVerification(
            ok=True, reason=None, epic_body="rationale text",
            work_order=WorkOrder(nodes=(WorkOrderNode(issue_number=1, after=()),)),
        )

    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.get_issue")
    def test_closed_original_files_nothing(
        self, mock_get_issue, mock_create_issue,
    ) -> None:
        from coord.models import Repo

        mock_get_issue.return_value = {"state": "CLOSED", "milestone": None}
        repo = Repo(name="api", github="acme/api")

        epic = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        assert epic is None
        mock_create_issue.assert_not_called()

    @patch("coord.github_ops.get_issue_comments")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.get_issue")
    def test_already_superseded_comment_files_nothing(
        self, mock_get_issue, mock_create_issue, mock_get_issue_comments,
    ) -> None:
        """The original is still open (its own close from an earlier,
        racing attempt hasn't landed yet) but already carries the literal
        close comment that attempt posts — refuse rather than file a
        second epic+children for it."""
        from coord.models import Repo

        mock_get_issue.return_value = {"state": "OPEN", "milestone": None}
        mock_get_issue_comments.return_value = [
            {"body": "Superseded by #900 — split into 1 child issue(s) per the x."},
        ]
        repo = Repo(name="api", github="acme/api")

        epic = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        assert epic is None
        mock_create_issue.assert_not_called()

    @patch("coord.github_ops.get_issue_comments")
    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.get_issue")
    def test_unrelated_comment_does_not_block_filing(
        self, mock_get_issue, mock_create_issue, mock_update_body,
        mock_close_issue, mock_get_issue_state, mock_enqueue, mock_get_entry,
        mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        """A comment that merely mentions "Superseded by #" without the
        rest of the exact marker (or an unrelated comment entirely) must
        not be mistaken for this function's own close comment."""
        from coord.models import Repo

        mock_get_issue.return_value = {"state": "OPEN", "milestone": None}
        mock_get_issue_comments.return_value = [
            {"body": "unrelated comment"},
            {"body": "Superseded by #900 on a totally different issue"},
            # Adversarial: contains both words independently, but not the
            # exact "Superseded by #<N> — split into " phrase — must not
            # match (#4077 review).
            {"body": "Superseded by #900 — I'd rather this were split into three"},
        ]
        mock_create_issue.side_effect = [{"number": 500}, {"number": 501}]
        repo = Repo(name="api", github="acme/api")

        epic = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        assert epic == 500
        mock_create_issue.assert_called()

    @patch("coord.github_ops.get_issue_comments")
    @patch("coord.github_ops.create_issue")
    def test_fetch_failure_does_not_block_filing(
        self, mock_create_issue, mock_get_issue_comments,
    ) -> None:
        """A transient failure fetching comments must never block a
        legitimate split — this guard is a belt-and-braces EXTRA check,
        never the sole gate."""
        with patch(
            "coord.github_ops.get_issue",
            return_value={"state": "OPEN", "milestone": None},
        ), patch(
            "coord.github_ops.get_open_issues", return_value=[],
        ), patch(
            "coord.state.get_drive_queue_entry", return_value={"after_json": []},
        ), patch("coord.state.enqueue_drive_queue"), patch(
            "coord.github_ops.get_issue_state", return_value="closed",
        ), patch("coord.github_ops.close_issue"), patch(
            "coord.github_ops.update_issue_body",
        ):
            from coord.models import Repo

            mock_get_issue_comments.side_effect = RuntimeError("gh exploded")
            mock_create_issue.side_effect = [{"number": 500}, {"number": 501}]
            repo = Repo(name="api", github="acme/api")

            epic = decomposition_chat.file_and_queue_split_proposal(
                proposal=self._proposal(), verification=self._verification(), repo=repo,
            )

        assert epic == 500


class TestFileAndQueueSplitProposalMilestoneAndParentEpic:
    """#4064: every filed child (and a brand-new tracker, when one is
    filed) inherits the original's own milestone, and a split of an issue
    already parented by an open epic splices its children into THAT epic
    instead of filing a second tracker."""

    def _proposal(self) -> "decomposition_chat.SplitProposal":
        from coord.models import SplitChunk, SplitProposal

        return SplitProposal(
            id=0, repo_name="api", issue_number=99, issue_title="A giant issue",
            rationale="too big for one worker", chunks=[
                SplitChunk(title="Part 1", scope="do part 1", files_likely=["a.py"]),
                SplitChunk(title="Part 2", scope="do part 2", files_likely=["b.py"]),
            ],
        )

    def _verification(self) -> "decomposition_chat.SplitVerification":
        from coord.milestone_order import WorkOrder, WorkOrderNode
        from coord.preflight_size import SplitVerification

        return SplitVerification(
            ok=True, reason=None, epic_body="rationale text",
            work_order=WorkOrder(nodes=(
                WorkOrderNode(issue_number=1, after=()),
                WorkOrderNode(issue_number=2, after=(1,)),
            )),
        )

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.github_ops.get_issue")
    def test_children_and_tracker_inherit_original_milestone(
        self, mock_get_issue, mock_get_open_issues, mock_create_issue,
        mock_update_body, mock_close_issue, mock_get_issue_state,
        mock_enqueue, mock_get_entry, mock_get_issue_comments,
    ) -> None:
        from coord.models import Repo

        mock_get_issue.return_value = {
            "milestone": {"number": 7, "title": "v2.0"}
        }
        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},  # tracker epic
            {"number": 501, "url": "https://x/501"},  # Part 1
            {"number": 502, "url": "https://x/502"},  # Part 2
        ]
        repo = Repo(name="api", github="acme/api")

        decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        for call in mock_create_issue.call_args_list:
            assert call.kwargs["milestone"] == "v2.0"

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    def test_splices_into_parent_epic_instead_of_filing_a_second_tracker(
        self, mock_get_issue, mock_get_open_issues, mock_update_body,
        mock_create_issue, mock_close_issue, mock_get_issue_state,
        mock_enqueue, mock_get_entry, mock_get_issue_comments,
    ) -> None:
        from coord.milestone_order import parse_sub_issues
        from coord.models import Repo

        epic_body = (
            "Epic description.\n\n"
            "## Sub-issues\n"
            "- [ ] #5\n"
            "- [ ] #99  {after: #5}\n"
            "- [ ] #20  {after: #99}\n"
        )
        epics = {10: {"number": 10, "body": epic_body}}

        def _get_issue(repo_github, number):
            if number == 99:
                return {"milestone": None}
            return dict(epics[number])

        def _update_body(repo_github, number, body):
            # #4081: every filed child's body is also patched once, to
            # resolve its header's sibling placeholders — not just the
            # epic, so this fixture must tolerate (and record) a write to
            # any issue number, not only the ones it pre-seeded.
            epics[number] = {**epics.get(number, {"number": number}), "body": body}

        mock_get_issue.side_effect = _get_issue
        mock_update_body.side_effect = _update_body
        mock_get_open_issues.return_value = [
            {"number": 10, "labels": [{"name": "epic"}], "body": epic_body},
        ]
        mock_create_issue.side_effect = [
            {"number": 501, "url": "https://x/501"},  # Part 1
            {"number": 502, "url": "https://x/502"},  # Part 2
        ]
        repo = Repo(name="api", github="acme/api")

        epic_number = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        # No second tracker epic — only the two children are filed, and
        # the function reports the REAL parent, not a new issue number.
        assert epic_number == 10
        assert mock_create_issue.call_count == 2
        for call in mock_create_issue.call_args_list:
            assert "labels" not in call.kwargs or call.kwargs["labels"] is None

        final_body = epics[10]["body"]
        work_order = parse_sub_issues(final_body)
        numbers = set(work_order.issue_numbers)
        # #99's own node is gone — replaced by its children.
        assert 99 not in numbers
        assert {5, 20, 501, 502} <= numbers
        # The split's root (501) inherits #99's own predecessor (#5); its
        # internal dependent (502) is unchanged.
        assert work_order.node(501).after == (5,)
        assert work_order.node(502).after == (501,)
        # #20 depended on #99 — it's re-pointed at the split's SINK (502),
        # not its root, so it can't launch before the whole chain lands.
        assert work_order.node(20).after == (502,)
        # #5 is untouched — it never named #99 in its own `after`.
        assert work_order.node(5).after == ()

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    def test_splices_into_epic_whose_only_block_is_work_order(
        self, mock_get_issue, mock_get_open_issues, mock_update_body,
        mock_create_issue, mock_close_issue, mock_get_issue_state,
        mock_enqueue, mock_get_entry, mock_get_issue_comments,
    ) -> None:
        """`coord milestone write-order` only ever writes `## Work order`
        (never `## Sub-issues`), and `coord milestone sync` removes `##
        Sub-issues` once it has folded it in — a work-order-only epic is
        the dominant shape, not an edge case. `_find_parent_epic` must
        still find it, and the splice must still land in that section."""
        from coord.milestone_order import parse_work_order
        from coord.models import Repo

        epic_body = (
            "Epic description.\n\n"
            "## Work order\n"
            "- #5\n"
            "- #99  {after: #5}\n"
            "- #20  {after: #99}\n"
        )
        epics = {10: {"number": 10, "body": epic_body}}

        def _get_issue(repo_github, number):
            if number == 99:
                return {"milestone": None}
            return dict(epics[number])

        def _update_body(repo_github, number, body):
            # #4081: every filed child's body is also patched once, to
            # resolve its header's sibling placeholders — not just the
            # epic, so this fixture must tolerate (and record) a write to
            # any issue number, not only the ones it pre-seeded.
            epics[number] = {**epics.get(number, {"number": number}), "body": body}

        mock_get_issue.side_effect = _get_issue
        mock_update_body.side_effect = _update_body
        mock_get_open_issues.return_value = [
            {"number": 10, "labels": [{"name": "epic"}], "body": epic_body},
        ]
        mock_create_issue.side_effect = [
            {"number": 501, "url": "https://x/501"},  # Part 1
            {"number": 502, "url": "https://x/502"},  # Part 2
        ]
        repo = Repo(name="api", github="acme/api")

        epic_number = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        # No second tracker epic — the work-order-only epic is found and
        # spliced into directly.
        assert epic_number == 10
        assert mock_create_issue.call_count == 2

        final_body = epics[10]["body"]
        work_order = parse_work_order(final_body)
        numbers = set(work_order.issue_numbers)
        assert 99 not in numbers
        assert {5, 20, 501, 502} <= numbers
        assert work_order.node(501).after == (5,)
        assert work_order.node(502).after == (501,)
        assert work_order.node(20).after == (502,)
        # Checkbox-free grammar preserved — no `- [ ] #N` row introduced.
        assert "[ ]" not in final_body
        assert "[x]" not in final_body

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    def test_splice_preserves_hand_written_prose_on_other_rows(
        self, mock_get_issue, mock_get_open_issues, mock_update_body,
        mock_create_issue, mock_close_issue, mock_get_issue_state,
        mock_enqueue, mock_get_entry, mock_get_issue_comments,
    ) -> None:
        """A hand-written row's free-text suffix (e.g. `— tranche 2 of
        #101`) on a sibling the splice never touches must survive
        byte-for-byte — only #99's own row is replaced, and only #20's
        `after:` annotation is rewritten in place."""
        from coord.models import Repo

        epic_body = (
            "Epic description.\n\n"
            "## Sub-issues\n"
            "- [ ] #5 — tranche 1 of #101\n"
            "- [ ] #99  {after: #5} — tranche 2 of #101\n"
            "- [ ] #20  {after: #99} — tranche 3 of #101\n"
        )
        epics = {10: {"number": 10, "body": epic_body}}

        def _get_issue(repo_github, number):
            if number == 99:
                return {"milestone": None}
            return dict(epics[number])

        def _update_body(repo_github, number, body):
            # #4081: every filed child's body is also patched once, to
            # resolve its header's sibling placeholders — not just the
            # epic, so this fixture must tolerate (and record) a write to
            # any issue number, not only the ones it pre-seeded.
            epics[number] = {**epics.get(number, {"number": number}), "body": body}

        mock_get_issue.side_effect = _get_issue
        mock_update_body.side_effect = _update_body
        mock_get_open_issues.return_value = [
            {"number": 10, "labels": [{"name": "epic"}], "body": epic_body},
        ]
        mock_create_issue.side_effect = [
            {"number": 501, "url": "https://x/501"},  # Part 1
            {"number": 502, "url": "https://x/502"},  # Part 2
        ]
        repo = Repo(name="api", github="acme/api")

        decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        final_body = epics[10]["body"]
        # Untouched sibling row's prose survives verbatim.
        assert "- [ ] #5 — tranche 1 of #101" in final_body
        # #20's row keeps its own prose suffix — only the `after:` target
        # inside its annotation changed, from #99 to the split's sink.
        assert "— tranche 3 of #101" in final_body
        section = final_body.split("## Sub-issues")[1]
        assert "#99" not in section

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    def test_in_progress_marker_survives_the_splice_write(
        self, mock_get_issue, mock_get_open_issues, mock_update_body,
        mock_create_issue, mock_close_issue, mock_get_issue_state,
        mock_enqueue, mock_get_entry, mock_get_issue_comments,
    ) -> None:
        """The #4064 in-progress marker `find_filed_split_epic` scans for
        must still be present on the parent epic AFTER the final splice
        write — it is prepended, not appended, specifically so the
        splice's own section-replace (which spans to EOF when the
        checklist is the body's last section) can never silently discard
        it; a crash right after this point must still read as "already
        filed" on retry, never trigger a second, duplicate attempt."""
        from coord.models import Repo

        epic_body = "## Sub-issues\n- [ ] #99\n"
        epics = {10: {"number": 10, "body": epic_body}}

        def _get_issue(repo_github, number):
            if number == 99:
                return {"milestone": None}
            return dict(epics[number])

        def _update_body(repo_github, number, body):
            # #4081: every filed child's body is also patched once, to
            # resolve its header's sibling placeholders — not just the
            # epic, so this fixture must tolerate (and record) a write to
            # any issue number, not only the ones it pre-seeded.
            epics[number] = {**epics.get(number, {"number": number}), "body": body}

        mock_get_issue.side_effect = _get_issue
        mock_update_body.side_effect = _update_body
        mock_get_open_issues.return_value = [
            {"number": 10, "labels": [{"name": "epic"}], "body": epic_body},
        ]
        mock_create_issue.side_effect = [
            {"number": 501, "url": "https://x/501"},
            {"number": 502, "url": "https://x/502"},
        ]
        repo = Repo(name="api", github="acme/api")

        decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )

        assert "Split from #99 by " in epics[10]["body"]


class TestRepointQueuedDependentsAtSplit:
    """#3984: a dependent already queued with ``after=`` naming the issue
    being split must be re-pointed at the split's SINK children before the
    original closes — otherwise #2602/#2850's `live_prereq_terminal`
    recovery reads the original's close as "pre-req satisfied" and the
    dependent launches before any child has landed.

    Exercises the real drive-queue read/write path (only `coord.github_ops`
    is mocked — no real GitHub calls) so the acceptance shape is pinned
    end to end: split O into `C1 -> C2` plus a parallel `C3`, with
    dependents D1 (`after=O`) and D2 (`after=O,X`)."""

    def _proposal(self) -> "decomposition_chat.SplitProposal":
        from coord.models import SplitChunk, SplitProposal

        return SplitProposal(
            id=0, repo_name="api", issue_number=99, issue_title="A giant issue",
            rationale="too big for one worker", chunks=[
                SplitChunk(title="Part 1", scope="do part 1", files_likely=["a.py"]),
                SplitChunk(title="Part 2", scope="do part 2", files_likely=["b.py"]),
                SplitChunk(title="Part 3", scope="do part 3", files_likely=["c.py"]),
            ],
        )

    def _verification(self) -> "decomposition_chat.SplitVerification":
        from coord.milestone_order import WorkOrder, WorkOrderNode
        from coord.preflight_size import SplitVerification

        return SplitVerification(
            ok=True, reason=None, epic_body="rationale text",
            work_order=WorkOrder(nodes=(
                WorkOrderNode(issue_number=1, after=()),
                WorkOrderNode(issue_number=2, after=(1,)),
                WorkOrderNode(issue_number=3, after=()),
            )),
        )

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    @patch("coord.github_ops.get_issue_state")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    def test_dependents_repointed_at_sink_children_and_original_closed(
        self, mock_create_issue, mock_update_body, mock_close_issue, mock_get_issue_state,
        mock_get_issue, mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        from coord.drive_queue import entry_key
        from coord.models import Repo
        from coord.state import enqueue_drive_queue, list_drive_queue

        mock_get_issue.return_value = {"milestone": None}
        mock_get_open_issues.return_value = []
        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},  # epic
            {"number": 501, "url": "https://x/501"},  # C1
            {"number": 502, "url": "https://x/502"},  # C2 (after C1)
            {"number": 503, "url": "https://x/503"},  # C3
        ]
        mock_get_issue_state.return_value = "closed"
        repo = Repo(name="api", github="acme/api")

        original_key = entry_key("api", 99)
        enqueue_drive_queue("api", 201, after=[original_key])  # D1: after=O
        enqueue_drive_queue(
            "other", 777, after=[original_key, "other#300"]
        )  # D2: after=O,X (cross-repo dependent)

        epic_number = decomposition_chat.file_and_queue_split_proposal(
            proposal=self._proposal(), verification=self._verification(), repo=repo,
        )
        assert epic_number == 500

        sink_keys = {entry_key("api", 502), entry_key("api", 503)}
        rows = {(e["repo_name"], e["issue_number"]): e for e in list_drive_queue()}

        d1 = rows[("api", 201)]
        assert set(d1["after_json"]) == sink_keys
        assert original_key not in d1["after_json"]
        assert "99" in d1["last_reason"]

        d2 = rows[("other", 777)]
        assert set(d2["after_json"]) == sink_keys | {"other#300"}
        assert original_key not in d2["after_json"]

        # The original is still force-closed, after the re-point.
        mock_close_issue.assert_called_once()

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.github_ops.get_issue")
    @patch("coord.github_ops.get_issue_state")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    def test_repoint_failure_aborts_before_close_and_leaves_row_untouched(
        self, mock_create_issue, mock_update_body, mock_close_issue, mock_get_issue_state,
        mock_get_issue, mock_get_open_issues, mock_get_issue_comments,
        monkeypatch,
    ) -> None:
        """A failed re-point write must abort BEFORE the original closes,
        and the dependent's own row must be left exactly as it was — never
        partially rewritten."""
        import coord.state as state_mod
        from coord.drive_queue import entry_key
        from coord.models import Repo
        from coord.state import enqueue_drive_queue, list_drive_queue

        mock_get_issue.return_value = {"milestone": None}
        mock_get_open_issues.return_value = []
        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},
            {"number": 501, "url": "https://x/501"},
            {"number": 502, "url": "https://x/502"},
            {"number": 503, "url": "https://x/503"},
        ]
        repo = Repo(name="api", github="acme/api")

        original_key = entry_key("api", 99)
        enqueue_drive_queue("api", 201, after=[original_key])

        real_enqueue = state_mod.enqueue_drive_queue

        def _boom(repo_name, issue_number, **kwargs):
            after = kwargs.get("after")
            if issue_number == 201 and after is not None and original_key not in after:
                raise RuntimeError("boom: simulated drive-queue write failure")
            return real_enqueue(repo_name, issue_number, **kwargs)

        monkeypatch.setattr(state_mod, "enqueue_drive_queue", _boom)

        with pytest.raises(RuntimeError, match="boom"):
            decomposition_chat.file_and_queue_split_proposal(
                proposal=self._proposal(), verification=self._verification(), repo=repo,
            )

        mock_close_issue.assert_not_called()
        row = next(
            e for e in list_drive_queue()
            if e["repo_name"] == "api" and e["issue_number"] == 201
        )
        assert row["after_json"] == [original_key]


class TestAutoSplitNeedsDecomposition:
    """`auto_split_needs_decomposition` files a needs-decomposition work
    leg's machine-readable split through the same verify + file + queue path
    a size-triage SPLIT verdict uses, and files nothing otherwise."""

    _SPLIT = (
        "WORK_OUTCOME: needs-decomposition — two independent halves\n\n"
        "SIZE_TRIAGE_VERDICT: split\n"
        "## Child 1: Parser half\n"
        "Add the parser.\n\n"
        "## Files\n"
        "- coord/parser_part.py\n\n"
        "## Child 2: Wiring half\n"
        "Wire it in.\n\n"
        "## Files\n"
        "- coord/wiring_part.py\n\n"
        "END_SIZE_TRIAGE\n"
    )

    class _Config:
        def __init__(self, enabled: bool = True) -> None:
            from coord.models import Repo

            self._repo = Repo(name="api", github="acme/api")
            self._enabled = enabled

        def repo(self, name: str):
            return self._repo if name == "api" else None

        def auto_split_enabled(self, repo_name: str) -> bool:
            return self._enabled

    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.state.dequeue_drive_queue")
    @patch("coord.decomposition_chat.file_and_queue_split_proposal", return_value=900)
    @patch("coord.github_ops.get_issue")
    def test_files_verified_split_and_dequeues_original(
        self, mock_get_issue, mock_file, mock_dequeue, mock_get_open_issues,
    ) -> None:
        mock_get_issue.return_value = {"state": "OPEN", "title": "Big issue"}

        epic = decomposition_chat.auto_split_needs_decomposition(
            self._SPLIT, config=self._Config(), repo_name="api", issue_number=99,
        )

        assert epic == 900
        kwargs = mock_file.call_args.kwargs
        proposal = kwargs["proposal"]
        assert proposal.issue_number == 99
        assert proposal.issue_title == "Big issue"
        assert [c.title for c in proposal.chunks] == ["Parser half", "Wiring half"]
        assert proposal.chunks[0].files_likely == ["coord/parser_part.py"]
        assert kwargs["verification"].ok is True
        assert kwargs["repo"].github == "acme/api"
        assert kwargs["origin"] == decomposition_chat.NEEDS_DECOMPOSITION_SPLIT_ORIGIN
        mock_dequeue.assert_called_once_with("api", 99, operator=False)

    _SPLIT_WITH_PLACEHOLDER = (
        "WORK_OUTCOME: needs-decomposition — two independent halves\n\n"
        "SIZE_TRIAGE_VERDICT: split\n"
        "## Child 1: Parser half\n"
        "Add the parser.\n\n"
        "## Files\n"
        "- coord/parser_part.py\n\n"
        "## Child 2: Wiring half\n"
        "Wire it in.\n\n"
        "## Files\n"
        "- coord/wiring_part.py\n"
        "- examples/tui_<name>.rs\n\n"
        "END_SIZE_TRIAGE\n"
    )

    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.state.dequeue_drive_queue")
    @patch("coord.decomposition_chat.file_and_queue_split_proposal", return_value=900)
    @patch("coord.github_ops.get_issue")
    def test_placeholder_only_defect_still_gets_filed(
        self, mock_get_issue, mock_file, mock_dequeue, mock_get_open_issues,
    ) -> None:
        """#4474: a split whose ONLY defect is a placeholder `## Files`
        entry mixed in among concrete ones still gets filed — the
        placeholder is dropped and recorded, not treated as a reason to
        throw the whole three-... well, here two-child split away."""
        mock_get_issue.return_value = {"state": "OPEN", "title": "Big issue"}

        epic = decomposition_chat.auto_split_needs_decomposition(
            self._SPLIT_WITH_PLACEHOLDER, config=self._Config(),
            repo_name="api", issue_number=99,
        )

        assert epic == 900
        kwargs = mock_file.call_args.kwargs
        proposal = kwargs["proposal"]
        assert kwargs["verification"].ok is True
        # The chunk's own `files_likely` had the placeholder dropped.
        assert proposal.chunks[1].files_likely == ["coord/wiring_part.py"]
        assert kwargs["verification"].placeholder_files[0].placeholders == (
            "examples/tui_<name>.rs",
        )
        mock_dequeue.assert_called_once_with("api", 99, operator=False)

    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.state.dequeue_drive_queue")
    @patch("coord.decomposition_chat.file_and_queue_split_proposal", return_value=901)
    @patch("coord.github_ops.get_issue")
    def test_fires_with_real_config_even_when_preflight_guard_is_paused_fleet_wide(
        self, mock_get_issue, mock_file, mock_dequeue, mock_get_open_issues,
    ) -> None:
        """#3985: `auto_split_needs_decomposition` is gated on
        `decomposition.auto_split` alone — a real :class:`Config` with
        `preflight_guard.enabled: false` (the fleet-wide pause) must not
        disable auto-split, since auto-split defaults on independently."""
        mock_get_issue.return_value = {"state": "OPEN", "title": "Big issue"}
        config = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(name="dell64", host="dell64.tail", repos=["api"])],
        )
        config.preflight_guard.enabled = False
        assert config.preflight_guard_enabled("api") is False
        assert config.decomposition.auto_split.enabled is True

        epic = decomposition_chat.auto_split_needs_decomposition(
            self._SPLIT, config=config, repo_name="api", issue_number=99,
        )

        assert epic == 901
        mock_file.assert_called_once()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.github_ops.get_issue")
    def test_prose_only_proposal_files_nothing(self, mock_get_issue, mock_file) -> None:
        epic = decomposition_chat.auto_split_needs_decomposition(
            "WORK_OUTCOME: needs-decomposition — split into auth and billing",
            config=self._Config(), repo_name="api", issue_number=99,
        )
        assert epic is None
        mock_get_issue.assert_not_called()
        mock_file.assert_not_called()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.github_ops.get_issue")
    def test_repo_not_opted_in_files_nothing(self, mock_get_issue, mock_file) -> None:
        epic = decomposition_chat.auto_split_needs_decomposition(
            self._SPLIT, config=self._Config(enabled=False),
            repo_name="api", issue_number=99,
        )
        assert epic is None
        mock_get_issue.assert_not_called()
        mock_file.assert_not_called()

    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.github_ops.get_issue")
    def test_closed_original_files_nothing(self, mock_get_issue, mock_file) -> None:
        mock_get_issue.return_value = {"state": "CLOSED", "title": "Big issue"}
        epic = decomposition_chat.auto_split_needs_decomposition(
            self._SPLIT, config=self._Config(), repo_name="api", issue_number=99,
        )
        assert epic is None
        mock_file.assert_not_called()

    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.github_ops.get_issue")
    def test_truncated_block_files_nothing(
        self, mock_get_issue, mock_file, mock_get_open_issues,
    ) -> None:
        mock_get_issue.return_value = {"state": "OPEN", "title": "Big issue"}
        truncated = self._SPLIT.replace("END_SIZE_TRIAGE\n", "")
        epic = decomposition_chat.auto_split_needs_decomposition(
            truncated, config=self._Config(), repo_name="api", issue_number=99,
        )
        assert epic is None
        mock_file.assert_not_called()

    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.decomposition_chat.file_and_queue_split_proposal")
    @patch("coord.preflight_size.verify_split_proposal")
    @patch("coord.github_ops.get_issue")
    def test_gate_rejected_split_raises_with_reason(
        self, mock_get_issue, mock_verify, mock_file, mock_get_open_issues,
    ) -> None:
        """#4474: a structurally broken proposal still never gets filed, but
        the rejection now propagates as `SplitVerificationRejected` (with
        the mechanical gate's own reason attached) instead of silently
        returning `None` the way an unparseable message does — a caller
        needs the reason to surface it (park reason, GitHub comment, a
        WARNING log), not just "nothing happened"."""
        from coord.preflight_size import SplitVerification

        mock_get_issue.return_value = {"state": "OPEN", "title": "Big issue"}
        mock_verify.return_value = SplitVerification(ok=False, reason="overlap")
        with pytest.raises(
            decomposition_chat.SplitVerificationRejected, match="overlap"
        ) as exc_info:
            decomposition_chat.auto_split_needs_decomposition(
                self._SPLIT, config=self._Config(), repo_name="api",
                issue_number=99,
            )
        assert exc_info.value.reason == "overlap"
        mock_file.assert_not_called()

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues", return_value=[])
    @patch("coord.github_ops.get_issue", return_value={"milestone": None})
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    def test_filer_origin_is_quoted_in_epic_and_close_comment(
        self, mock_create_issue, mock_update_body, mock_close_issue,
        mock_get_issue_state, mock_enqueue, mock_get_entry,
        mock_get_issue, mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        from coord.milestone_order import WorkOrder, WorkOrderNode
        from coord.models import Repo, SplitChunk, SplitProposal
        from coord.preflight_size import SplitVerification

        mock_create_issue.side_effect = [{"number": 500}, {"number": 501}]
        decomposition_chat.file_and_queue_split_proposal(
            proposal=SplitProposal(
                id=0, repo_name="api", issue_number=99, issue_title="Big",
                rationale="r", chunks=[
                    SplitChunk(title="P1", scope="s", files_likely=["a.py"]),
                ],
            ),
            verification=SplitVerification(
                ok=True, reason=None, epic_body="e",
                work_order=WorkOrder(nodes=(WorkOrderNode(issue_number=1, after=()),)),
            ),
            repo=Repo(name="api", github="acme/api"),
            origin=decomposition_chat.NEEDS_DECOMPOSITION_SPLIT_ORIGIN,
        )
        origin = decomposition_chat.NEEDS_DECOMPOSITION_SPLIT_ORIGIN
        assert origin in mock_create_issue.call_args_list[0].kwargs["body"]
        assert origin in mock_close_issue.call_args.kwargs["comment"]

    @patch("coord.github_ops.get_issue_comments", return_value=[])
    @patch("coord.github_ops.get_open_issues")
    @patch("coord.state.dequeue_drive_queue")
    @patch("coord.state.get_drive_queue_entry", return_value={"after_json": []})
    @patch("coord.state.enqueue_drive_queue")
    @patch("coord.github_ops.get_issue_state", return_value="closed")
    @patch("coord.github_ops.close_issue")
    @patch("coord.github_ops.update_issue_body")
    @patch("coord.github_ops.create_issue")
    @patch("coord.github_ops.get_issue")
    def test_second_call_for_same_assignment_files_nothing_new(
        self, mock_get_issue, mock_create_issue, mock_update_body,
        mock_close_issue, mock_get_issue_state, mock_enqueue, mock_get_entry,
        mock_dequeue, mock_get_open_issues, mock_get_issue_comments,
    ) -> None:
        """#4077: two back-to-back calls for the SAME terminal work leg —
        the duplicate-transition-delivery shape that doubled a split in
        production — must file exactly one tracker + one set of children.
        The second call's own `find_filed_split_epic` check finds the
        epic the first call just created (its "Split from #99 by " marker
        lands in the epic body before anything else can fail) and returns
        its number without calling the filer again."""
        mock_get_issue.return_value = {"state": "OPEN", "title": "Big issue"}
        mock_create_issue.side_effect = [
            {"number": 500, "url": "https://x/500"},  # tracker epic
            {"number": 501, "url": "https://x/501"},  # Parser half
            {"number": 502, "url": "https://x/502"},  # Wiring half
        ]
        # First call: no epic exists yet.
        mock_get_open_issues.return_value = []

        first = decomposition_chat.auto_split_needs_decomposition(
            self._SPLIT, config=self._Config(), repo_name="api", issue_number=99,
        )
        assert first == 500
        assert mock_create_issue.call_count == 3

        # Second call for the identical assignment/message: the epic
        # `find_filed_split_epic` scans for now exists on GitHub's open
        # issue list (the real effect of the first call having run).
        epic_body = mock_create_issue.call_args_list[0].kwargs["body"]
        mock_get_open_issues.return_value = [
            {"number": 500, "body": epic_body},
        ]

        second = decomposition_chat.auto_split_needs_decomposition(
            self._SPLIT, config=self._Config(), repo_name="api", issue_number=99,
        )

        assert second == 500
        # Still exactly 3 `create_issue` calls — nothing new was filed.
        assert mock_create_issue.call_count == 3
        mock_dequeue.assert_called_once_with("api", 99, operator=False)
