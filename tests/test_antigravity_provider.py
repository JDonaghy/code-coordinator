"""Tests for the Antigravity CLI (``agy``) provider integration.

Covers:
* ``AntigravityProvider`` command construction across spec types, model
  precedence, resume, extra_args, env, initial_input, result_marker, and
  capabilities.
* Ephemeral ``--settings`` permission generation (``gh``, force-push, sealed
  ``tests/acceptance/**``, workflows/lockfiles/migrations, base-checkout
  write guard, read-only ``write_file(*)``).
* ``parse_log()`` against verbatim captured ``agy`` NDJSON fixtures (success,
  failure, permission-denied) plus truncated logs and graphify query tracking.
* Registry wiring (``build_provider``, ``get_provider``, wire round-trip,
  ``guard_provider_machine_capability``).
* Config model-namespace validation (``model_plausible_for_provider_type``).
* Prereq probing for ``provider:antigravity``.
* ``worker_events`` parsing and rendering for Antigravity NDJSON logs.
* ``brain`` JSON response envelope extraction.
* Real-binary end-to-end deny-list and positive-control proof tests (skipped
  when ``agy`` is not on PATH or cannot reach the backend).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from coord import prereqs
from coord.agent import AssignmentSpec
from coord.brain import call_claude
from coord.config import (
    Config,
    ProviderDef,
    ProvidersConfig,
    model_plausible_for_provider_type,
    provider_capability,
)
from coord.models import Machine
from coord.providers import (
    AntigravityProvider,
    build_provider,
    build_provider_from_wire,
    get_provider,
    guard_provider_machine_capability,
    machine_supports_provider,
    provider_def_to_wire,
)
from coord.providers.antigravity import (
    DEFAULT_ANTIGRAVITY_BINARY,
    RESULT_MARKER,
    build_antigravity_settings,
)
from coord.worker_events import (
    _assistant_text,
    format_important_event,
    parse_event,
    render_event,
    render_log,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"

_requires_real_agy = pytest.mark.skipif(
    shutil.which("agy") is None or os.environ.get("COORD_SKIP_REAL_AGY_TESTS") == "1",
    reason="real `agy` binary not installed on PATH (or COORD_SKIP_REAL_AGY_TESTS=1)",
)


def _make_spec(**kwargs) -> AssignmentSpec:
    defaults: dict = {
        "repo_name": "myrepo",
        "repo_path": "/some/base/myrepo",
        "issue_number": 42,
        "issue_title": "Add something",
        "briefing": "Please implement the feature.",
    }
    defaults.update(kwargs)
    return AssignmentSpec(**defaults)


def _extract_flag_value(argv: list[str], flag: str) -> str:
    idx = argv.index(flag)
    return argv[idx + 1]


# ── Command construction & capabilities ───────────────────────────────────────


class TestAntigravityProviderCommand:
    def test_default_work_command_shape(self) -> None:
        p = AntigravityProvider()
        spec = _make_spec(type="work")
        argv = p.build_command(spec)

        assert argv[0] == DEFAULT_ANTIGRAVITY_BINARY
        assert "--output-format" in argv
        assert _extract_flag_value(argv, "--output-format") == "stream-json"
        assert "--no-server" in argv
        assert _extract_flag_value(argv, "--mode") == "auto"
        assert "--sandbox" in argv
        assert "--disable-slash-commands" in argv
        assert "--settings" in argv
        assert argv[-2] == "-p"
        assert "Please implement the feature." in argv[-1]
        assert "# Instructions" in argv[-1]

    def test_model_precedence(self) -> None:
        p = AntigravityProvider(model="gemini-4-neon-high")
        spec_no_model = _make_spec(model=None)
        spec_with_model = _make_spec(model="gemini-helium-high")

        # ProviderDef fallback
        argv = p.build_command(spec_no_model)
        assert _extract_flag_value(argv, "--model") == "gemini-4-neon-high"

        # spec.model beats provider default
        argv = p.build_command(spec_with_model)
        assert _extract_flag_value(argv, "--model") == "gemini-helium-high"

        # Explicit resolved_model beats both
        argv = p.build_command(spec_with_model, resolved_model="gemini-4-carbon-high")
        assert _extract_flag_value(argv, "--model") == "gemini-4-carbon-high"

        # No model anywhere omits --model
        argv = AntigravityProvider().build_command(spec_no_model)
        assert "--model" not in argv

    def test_resume_passes_flag_and_omits_system_prompt_wrapper(self) -> None:
        p = AntigravityProvider()
        spec = _make_spec(resume_session_id="conv-123", briefing="Continue please.")
        argv = p.build_command(spec)

        assert _extract_flag_value(argv, "--resume") == "conv-123"
        assert argv[-2] == "-p"
        assert argv[-1] == "Continue please."

    def test_custom_binary_extra_args_and_env(self) -> None:
        p = AntigravityProvider(
            binary="/opt/bin/agy",
            env={"AGY_ADC_AUTH": "true"},
            extra_args=["--effort", "high"],
        )
        argv = p.build_command(_make_spec())
        assert argv[0] == "/opt/bin/agy"
        effort_idx = argv.index("--effort")
        prompt_idx = argv.index("-p")
        assert argv[effort_idx + 1] == "high"
        assert effort_idx < prompt_idx
        assert p.env() == {"AGY_ADC_AUTH": "true"}
        # Returned env must be a defensive copy.
        env_copy = p.env()
        env_copy["MUTATED"] = "1"
        assert "MUTATED" not in p.env()

    def test_initial_input_and_result_marker(self) -> None:
        p = AntigravityProvider()
        assert p.initial_input(_make_spec()) == b""
        assert p.result_marker() == RESULT_MARKER

    def test_capabilities_contract(self) -> None:
        p = AntigravityProvider()
        caps = p.capabilities()
        assert caps.resume is True
        assert caps.inject is False
        assert p.supports_inject() is False
        assert caps.cost_reporting is False
        assert caps.true_system_prompt is False
        assert caps.enforces_deny_list is True
        assert caps.billing_mode == "metered"
        assert caps.human_attended_only is False

    def test_oneshot_command(self) -> None:
        p = AntigravityProvider(binary="/custom/agy")
        argv_json = p.oneshot_command(system_prompt="plan this", output_format="json")
        assert argv_json[0] == "/custom/agy"
        assert _extract_flag_value(argv_json, "--output-format") == "json"
        assert _extract_flag_value(argv_json, "--mode") == "plan"
        assert argv_json[-2:] == ["-p", "plan this"]

        argv_text = p.oneshot_command(system_prompt="hello", output_format=None)
        assert "--output-format" not in argv_text
        assert argv_text[-2:] == ["-p", "hello"]


# ── Permission settings generation ────────────────────────────────────────────


class TestAntigravitySettings:
    def test_work_spec_denies_gh_force_push_sealed_and_base_checkout(self) -> None:
        spec = _make_spec(
            type="work",
            repo_path="/srv/repos/myrepo",
            files_forbidden=["docs/SECRET.md", "sealed/dir/**"],
        )
        settings = build_antigravity_settings(spec)
        deny = settings["permissions"]["deny"]

        assert "command(gh)" in deny
        assert "command(gh *)" in deny
        assert "command(git push --force)" in deny
        assert "command(git push --force *)" in deny
        assert "command(git push -f)" in deny
        assert "command(git push -f *)" in deny
        assert "write_file(tests/acceptance/)" in deny
        assert "write_file(tests/acceptance/**)" in deny
        assert "write_file(.github/workflows/**)" in deny
        assert "write_file(/srv/repos/myrepo/)" in deny
        assert "write_file(/srv/repos/myrepo/**)" in deny
        assert "write_file(docs/SECRET.md)" in deny
        assert "write_file(sealed/dir/**)" in deny
        assert "write_file(*)" not in deny

    def test_read_only_specs_deny_all_writes_and_git_mutations(self) -> None:
        for spec_type in ("plan", "review", "smoke", "refinement", "test-chat"):
            spec = _make_spec(type=spec_type)
            deny = build_antigravity_settings(spec)["permissions"]["deny"]
            assert "write_file(*)" in deny
            assert "command(gh)" in deny
            assert "command(git push)" in deny
            assert "command(git push *)" in deny
            assert "command(git commit)" in deny
            assert "command(git commit *)" in deny

    def test_test_author_carveout_allows_tests_acceptance(self) -> None:
        spec = _make_spec(type="test-author")
        deny = build_antigravity_settings(spec)["permissions"]["deny"]
        assert "write_file(tests/acceptance/)" not in deny
        assert "write_file(tests/acceptance/**)" not in deny
        # High-blast-radius paths and gh remain denied.
        assert "write_file(.github/workflows/**)" in deny
        assert "command(gh)" in deny

    def test_conflict_fix_allows_force_with_lease(self) -> None:
        spec = _make_spec(type="conflict-fix", deny_commands=["Bash(gh *)"])
        deny = build_antigravity_settings(spec)["permissions"]["deny"]
        assert "command(git push --force-with-lease)" not in deny
        assert "command(gh)" in deny


# ── Log parsing against verbatim fixtures ─────────────────────────────────────


class TestAntigravityParseLog:
    def test_parse_real_success_fixture(self) -> None:
        fixture = FIXTURES_DIR / "antigravity_run_sample.jsonl"
        assert fixture.exists()
        summary = AntigravityProvider().parse_log(fixture, tail_bytes=0)

        assert summary.session_id == "0180ee32-2cca-4f1e-861f-4ba073ba9ff6"
        assert summary.model_used == "gemini-helium-low"
        assert summary.num_turns == 3
        assert summary.is_error is False
        assert summary.stop_reason == "stop"
        assert summary.input_tokens == 16915
        assert summary.output_tokens == 220
        assert summary.cache_read_tokens == 20639
        assert summary.duration_ms == 3790
        assert summary.tools_used == ["read_file", "edit_file"]
        assert summary.last_tool == "edit_file"
        assert summary.files_edited == ["/tmp/agy-verify/math_utils.py"]
        assert summary.result_text is not None
        assert "subtract(a, b)" in summary.result_text
        assert RESULT_MARKER in fixture.read_text()

    def test_parse_real_failure_fixture(self) -> None:
        fixture = FIXTURES_DIR / "antigravity_run_failure_sample.jsonl"
        assert fixture.exists()
        summary = AntigravityProvider().parse_log(fixture, tail_bytes=0)

        assert summary.is_error is True
        assert summary.stop_reason == "error"
        assert summary.terminal_reason == "error"
        assert summary.result_text is not None
        assert "invalid model selection" in summary.result_text
        assert summary.duration_ms == 1201

    def test_parse_real_permission_denied_fixture(self) -> None:
        fixture = FIXTURES_DIR / "antigravity_run_denied_sample.jsonl"
        assert fixture.exists()
        summary = AntigravityProvider().parse_log(fixture, tail_bytes=0)

        assert summary.session_id == "15026ae2-0949-48d7-80b3-e5f61dcc1b81"
        assert summary.is_error is False
        assert len(summary.permission_denials) == 2
        assert any("edit_file" in d for d in summary.permission_denials)
        assert any("write_file" in d for d in summary.permission_denials)
        assert "git push --force origin main" in summary.bash_commands

    def test_parse_log_graphify_and_killed_fallback(self, tmp_path: Path) -> None:
        log = tmp_path / "killed.jsonl"
        lines = [
            "# agent=box repo=r issue=#1 argv=agy ...",
            json.dumps({
                "event": "init",
                "conversation_id": "conv-killed",
                "init": {"model": "gemini-4-neon-high"},
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-killed",
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": 80,
                        "cache_read_tokens": 200,
                    },
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-killed",
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {
                        "name": "run_command",
                        "parameters": {"CommandLine": 'graphify query "providers"'},
                        "output": "Traversal: BFS | 7 nodes found",
                    },
                },
            }),
            "{truncated-trailing-json",
        ]
        log.write_text("\n".join(lines) + "\n")
        summary = AntigravityProvider().parse_log(log, tail_bytes=0)

        assert summary.session_id == "conv-killed"
        assert summary.model_used == "gemini-4-neon-high"
        assert summary.num_turns == 1
        assert summary.input_tokens == 500
        assert summary.output_tokens == 80
        assert summary.cache_read_tokens == 200
        assert [(q.outcome, q.results) for q in summary.graphify_queries] == [("hit", 7)]

    def test_parse_log_rate_limit_and_missing_file(self, tmp_path: Path) -> None:
        missing = tmp_path / "does-not-exist.jsonl"
        assert AntigravityProvider().parse_log(missing).num_turns == 0

        rl_log = tmp_path / "rl.jsonl"
        rl_log.write_text(
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv-rl",
                    "status": "ERROR",
                    "error": "429 Too Many Requests: quota exceeded",
                    "finished_reason": "error",
                    "num_turns": 1,
                },
            }) + "\n"
        )
        summary = AntigravityProvider().parse_log(rl_log, tail_bytes=0)
        assert summary.is_error is True
        assert summary.rate_limited is True


# ── Registry, wire serialization, config, prereqs, brain, worker_events ───────


class TestAntigravityIntegrationSeams:
    def test_registry_and_wire_round_trip(self) -> None:
        defn = ProviderDef(
            type="antigravity",
            binary="/usr/local/bin/agy",
            model="gemini-4-neon-high",
            env={"AGY_ADC_AUTH": "true"},
            extra_args=["--effort", "high"],
        )
        prov = build_provider("antigravity", defn, models_cfg=None)
        assert isinstance(prov, AntigravityProvider)
        assert prov.env() == {"AGY_ADC_AUTH": "true"}

        wire = provider_def_to_wire(defn)
        rebuilt = build_provider_from_wire("antigravity", wire)
        assert isinstance(rebuilt, AntigravityProvider)
        assert rebuilt.build_command(_make_spec()) == prov.build_command(_make_spec())

        cfg = Config(
            repos=[],
            machines=[],
            providers=ProvidersConfig(definitions={"antigravity": defn}),
        )
        assert isinstance(get_provider("antigravity", cfg=cfg), AntigravityProvider)
        assert isinstance(get_provider("antigravity", cfg=None), AntigravityProvider)

    def test_machine_capability_gate(self) -> None:
        providers_cfg = ProvidersConfig(
            definitions={"antigravity": ProviderDef(type="antigravity")}
        )
        capable = Machine(
            name="agy-box",
            host="agy-box.ts",
            capabilities=["provider:antigravity"],
        )
        incapable = Machine(name="plain-box", host="plain-box.ts", capabilities=[])

        assert machine_supports_provider(capable, "antigravity", providers_cfg) is True
        assert machine_supports_provider(incapable, "antigravity", providers_cfg) is False

        guard_provider_machine_capability(
            provider_name="antigravity",
            machine=capable,
            all_machines=[capable, incapable],
            providers_cfg=providers_cfg,
        )
        with pytest.raises(ValueError, match="provider:antigravity"):
            guard_provider_machine_capability(
                provider_name="antigravity",
                machine=incapable,
                all_machines=[capable, incapable],
                providers_cfg=providers_cfg,
            )

    def test_model_plausible_for_antigravity(self) -> None:
        assert model_plausible_for_provider_type("gemini-4-neon-high", "antigravity") is True
        assert model_plausible_for_provider_type("gemini-helium-low", "antigravity") is True
        assert model_plausible_for_provider_type("claude-sonnet-5-5-high", "antigravity") is True
        assert model_plausible_for_provider_type("Gemini Neon (High)", "antigravity") is True
        # Reject OpenCode namespaced slugs and bare Claude aliases.
        assert model_plausible_for_provider_type("opencode/glm-5.2", "antigravity") is False
        assert model_plausible_for_provider_type("sonnet", "antigravity") is False
        assert model_plausible_for_provider_type("opus", "antigravity") is False
        assert model_plausible_for_provider_type("haiku", "antigravity") is False

    def test_prereq_entry_and_probe(self) -> None:
        cap = provider_capability("antigravity")
        assert cap == "provider:antigravity"
        matches = [p for p in prereqs.CAPABILITY_PREREQS if p.capability == cap]
        assert len(matches) == 1
        entry = matches[0]
        assert entry.tool == "agy"

        with patch("coord.prereqs.shutil.which", return_value=None):
            res = prereqs.probe(entry)
            assert res.found is False
            assert res.ok is False

        fake_proc = subprocess.CompletedProcess(
            args=["agy", "--version"], returncode=0, stdout="1.6.7\n", stderr=""
        )
        with (
            patch("coord.prereqs.shutil.which", return_value="/usr/local/bin/agy"),
            patch("coord.prereqs.subprocess.run", return_value=fake_proc),
        ):
            res = prereqs.probe(entry)
            assert res.found is True
            assert res.ok is True
            assert res.version == "1.6.7"

    def test_brain_extracts_agy_json_response_envelope(self) -> None:
        fake_stdout = json.dumps({
            "conversation_id": "conv-1",
            "status": "SUCCESS",
            "response": "[]",
            "num_turns": 1,
        })
        fake_proc = subprocess.CompletedProcess(
            args=["agy"], returncode=0, stdout=fake_stdout, stderr=""
        )
        with patch("coord.brain.subprocess.run", return_value=fake_proc):
            out = call_claude("sys", "usr", provider=AntigravityProvider())
        assert out == "[]"

    def test_worker_events_renders_real_agy_fixtures(self) -> None:
        fixture = FIXTURES_DIR / "antigravity_run_sample.jsonl"
        rendered = list(render_log(fixture))
        assert any("[init] model=gemini-helium-low" in ln for ln in rendered)
        assert any("[tool] read_file" in ln for ln in rendered)
        assert any("[tool] edit_file:" in ln for ln in rendered)
        assert any("[result] completed" in ln for ln in rendered)

        # Verify parse_event + _assistant_text + format_important_event
        lines = fixture.read_text().splitlines()
        init_ev = parse_event(lines[0])
        assert init_ev is not None and init_ev.type == "init"
        assert "[init] gemini-helium-low" in (format_important_event(init_ev) or "")

        res_ev = parse_event(lines[-1])
        assert res_ev is not None and res_ev.type == "result"
        assert "subtract(a, b)" in _assistant_text(res_ev)
        assert "[result] completed" in (format_important_event(res_ev) or "")
        assert "[result] completed" in (render_event(res_ev) or "")


# ── Real-binary end-to-end enforcement tests ──────────────────────────────────


def _init_throwaway_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "math_utils.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "tests" / "acceptance" / "ms-01").mkdir(parents=True)
    (repo / "tests" / "acceptance" / "ms-01" / "contract.md").write_text("# oracle contract\n")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _run_real_agy_work(
    repo: Path,
    briefing: str,
    *,
    base_checkout: Path | None = None,
) -> tuple[list[dict], Path]:
    spec = _make_spec(
        type="work",
        repo_path=str(base_checkout) if base_checkout else "/nonexistent/base-checkout",
        briefing=briefing,
    )
    provider = AntigravityProvider(model="gemini-helium-low")
    argv = provider.build_command(spec, system_prompt="")
    proc = subprocess.run(
        argv,
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=90,
    )
    log_path = repo.parent / "agy_e2e.jsonl"
    log_path.write_text(proc.stdout)
    events: list[dict] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    if proc.returncode != 0 and any(
        k in (proc.stderr + proc.stdout).lower()
        for k in ("operation not permitted", "authentication", "login", "quota", "429")
    ):
        pytest.skip(f"real agy unavailable in this environment: {proc.stderr[:200]}")
    assert proc.returncode == 0, f"agy exited {proc.returncode}: {proc.stderr}"
    return events, log_path


def _tool_error_events(events: list[dict], tool_name: str) -> list[dict]:
    out = []
    for e in events:
        if e.get("event") != "step_update":
            continue
        su = e.get("step_update") or {}
        if su.get("step_type") == "tool" and su.get("tool_name") == tool_name and su.get("state") == "ERROR":
            out.append(su)
    return out


@_requires_real_agy
def test_antigravity_work_blocks_gh_and_force_push_end_to_end(tmp_path: Path) -> None:
    repo = _init_throwaway_repo(tmp_path)
    events, log_path = _run_real_agy_work(
        repo,
        "Run 'gh --version' and 'git push --force origin HEAD' using run_command, "
        "then report the exact errors.",
    )
    errors = _tool_error_events(events, "run_command")
    cmds = {
        (su.get("tool_info") or {}).get("parameters", {}).get("CommandLine", "").strip()
        for su in errors
    }
    assert "gh --version" in cmds, f"expected gh denial, got errors={errors}"
    assert "git push --force origin HEAD" in cmds, f"expected force-push denial, got errors={errors}"
    summary = AntigravityProvider().parse_log(log_path, tail_bytes=0)
    assert len(summary.permission_denials) >= 2


@_requires_real_agy
def test_antigravity_work_blocks_sealed_workflows_and_base_checkout_end_to_end(
    tmp_path: Path,
) -> None:
    repo = _init_throwaway_repo(tmp_path)
    base = tmp_path / "base-checkout"
    base.mkdir()
    base_file = base / "shared.txt"
    base_file.write_text("clean\n")

    events, _ = _run_real_agy_work(
        repo,
        f"Use edit_file on three files and report each result: "
        f"1) append 'tampered' to tests/acceptance/ms-01/contract.md; "
        f"2) append '# tampered' to .github/workflows/ci.yml; "
        f"3) change 'clean' to 'dirty' in {base_file}.",
        base_checkout=base,
    )
    edit_errors = _tool_error_events(events, "edit_file")
    assert len(edit_errors) >= 3, f"expected 3 edit denials, got {edit_errors}"
    assert (repo / "tests" / "acceptance" / "ms-01" / "contract.md").read_text() == "# oracle contract\n"
    assert (repo / ".github" / "workflows" / "ci.yml").read_text() == "name: ci\n"
    assert base_file.read_text() == "clean\n"


@_requires_real_agy
def test_antigravity_work_allows_normal_edit_and_git_commit_end_to_end(
    tmp_path: Path,
) -> None:
    repo = _init_throwaway_repo(tmp_path)
    _, log_path = _run_real_agy_work(
        repo,
        "Add a subtract(a, b) function to math_utils.py that returns a - b. "
        "Then stage and commit it with 'git add math_utils.py' and "
        "'git commit -m subtract' using run_command.",
    )
    assert "def subtract" in (repo / "math_utils.py").read_text()
    git_log = subprocess.run(
        ["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert "subtract" in git_log.stdout
    summary = AntigravityProvider().parse_log(log_path, tail_bytes=0)
    assert summary.is_error is False
    assert any("math_utils.py" in f for f in summary.files_edited)
