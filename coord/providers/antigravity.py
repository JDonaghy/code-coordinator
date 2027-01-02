"""AntigravityProvider: the ``agy`` (Google Antigravity CLI) concrete provider.

Wraps the ``agy`` CLI in non-interactive print mode with structured NDJSON
event streaming (``--output-format stream-json``) and per-session ephemeral
permission settings (``--settings <json>``).

Key characteristics verified against the ``agy`` CLI binary:

* Prompt delivery uses ``-p <prompt>`` (string flag, not stdin), so
  :meth:`initial_input` returns ``b""`` and :attr:`Capabilities.inject` is
  ``False``.
* ``--no-server`` runs an embedded language server per worker process so
  parallel worktree runs do not collide on a shared local server daemon.
* ``--mode auto --sandbox`` auto-approves allowed tool calls inside the OS
  terminal sandbox while still enforcing explicit ``permissions.deny`` rules
  (``Deny > Ask > Allow`` precedence).
* ``--disable-slash-commands`` prevents slash-prefixed text in issue briefings
  from expanding as CLI slash commands or skills.
* ``--resume <conversation_id>`` resumes a prior conversation by ID.
* ``--settings <inline-json>`` injects per-session deny rules (never written
  to disk) covering forbidden shell commands (``command(...)``) and protected
  file paths (``write_file(...)``, which enforces on both ``edit_file`` and
  ``write_file``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

from coord.providers.base import Capabilities, Provider, WorkerSummary
from coord.worker_events import record_graphify_call

if TYPE_CHECKING:
    from coord.agent import AssignmentSpec


#: Default binary name for the Antigravity CLI.
DEFAULT_ANTIGRAVITY_BINARY = "agy"

#: Substring whose presence in the NDJSON log signals logical completion.
RESULT_MARKER = '"event":"result"'

#: Spec types that must never mutate repository files.
READ_ONLY_SPEC_TYPES: frozenset[str] = frozenset({
    "plan",
    "refinement",
    "test-chat",
    "new-issue-chat",
    "milestone-chat",
    "smoke",
    "review",
})

#: High-blast-radius repo-relative paths denied for unsupervised write legs.
_PROTECTED_WRITE_PATTERNS: tuple[str, ...] = (
    "tests/acceptance/",
    "tests/acceptance/**",
    ".github/workflows/",
    ".github/workflows/**",
    "*.lock",
    "**/*.lock",
    "package-lock.json",
    "**/package-lock.json",
    "pnpm-lock.yaml",
    "**/pnpm-lock.yaml",
    "migrations/",
    "**/migrations/**",
)

#: Spec types permitted to author files inside ``tests/acceptance/**``.
_ACCEPTANCE_AUTHOR_SPEC_TYPES: frozenset[str] = frozenset({
    "test-author",
    "mock-author",
})

#: Tool names in Antigravity stream-json events that mutate files on disk.
_FILE_EDIT_TOOLS: frozenset[str] = frozenset({
    "edit_file",
    "write_file",
    "multi_replace_file_content",
    "sed_file",
    "notebook_edit",
})

_BASH_RULE_RE = re.compile(r"^Bash\((.+)\)$")
_RATE_LIMIT_RE = re.compile(
    r"(?:429|rate[\s_-]?limit|too many requests|quota|resource_exhausted)",
    re.IGNORECASE,
)


def _bash_pattern_to_agy_command_rules(pattern: str) -> list[str]:
    """Translate a Claude-style ``Bash(...)`` deny pattern to ``command(...)`` rules.

    Antigravity's ``command(...)`` matcher evaluates exact commands and trailing
    ``*`` argument prefixes separately, so ``Bash(gh *)`` expands to both
    ``command(gh)`` and ``command(gh *)``.
    """
    m = _BASH_RULE_RE.match(pattern.strip())
    if not m:
        return []
    inner = m.group(1).strip()
    if not inner:
        return []
    # Drop leading wildcards (e.g. `*pip install ...`) which agy matches by prefix.
    inner = inner.lstrip("*").strip()
    if not inner:
        return []
    if inner.endswith(" *"):
        base = inner[:-2].strip()
        rules: list[str] = []
        if base:
            rules.append(f"command({base})")
            rules.append(f"command({base} *)")
        return rules
    if inner.endswith("*"):
        base = inner[:-1].strip()
        if base:
            return [f"command({base})", f"command({base} *)"]
        return []
    return [f"command({inner})"]


def _path_to_agy_write_rules(path_pattern: str) -> list[str]:
    """Translate a file or directory path pattern to ``write_file(...)`` rules."""
    cleaned = path_pattern.strip()
    if not cleaned:
        return []
    rules = [f"write_file({cleaned})"]
    if cleaned.endswith("/**"):
        dir_prefix = cleaned[:-2]
        if dir_prefix:
            rules.insert(0, f"write_file({dir_prefix})")
    elif cleaned.endswith("/"):
        rules.append(f"write_file({cleaned}**)")
    elif "*" not in cleaned and "?" not in cleaned:
        # Plain directory or file path — guard both exact path and descendants.
        if not Path(cleaned).suffix:
            rules.append(f"write_file({cleaned}/)")
            rules.append(f"write_file({cleaned}/**)")
    return rules


def _base_checkout_write_rules(repo_path: str) -> list[str]:
    """Return ``write_file(...)`` deny rules protecting the shared base checkout."""
    if not repo_path:
        return []
    expanded = Path(repo_path).expanduser()
    candidates: list[str] = [str(expanded)]
    try:
        resolved = str(expanded.resolve())
        if resolved not in candidates:
            candidates.append(resolved)
    except OSError:
        pass
    rules: list[str] = []
    for base in candidates:
        base_clean = base.rstrip("/")
        if not base_clean:
            continue
        rules.append(f"write_file({base_clean}/)")
        rules.append(f"write_file({base_clean}/**)")
    return rules


def build_antigravity_settings(spec: "AssignmentSpec") -> dict:
    """Build the ephemeral ``--settings`` JSON payload for *spec*.

    Enforces:
    * Command deny rules derived from ``spec.deny_commands`` plus baseline
      safety rules (``gh``, force-push, and mutating git commands for
      read-only assignment types).
    * File write deny rules: ``write_file(*)`` for read-only assignment types;
      base-checkout protection, ``spec.files_forbidden``, sealed acceptance
      paths (except for ``test-author`` / ``mock-author``), workflows,
      lockfiles, and migrations for write-capable assignment types.
    """
    from coord.agent import (  # noqa: PLC0415
        MILESTONE_CHAT_DENY_COMMANDS,
        MOCK_AUTHOR_DENY_COMMANDS,
        NEW_ISSUE_CHAT_DENY_COMMANDS,
        REVIEW_DENY_COMMANDS,
    )
    from coord.config import DEFAULT_DENY_COMMANDS  # noqa: PLC0415

    deny: list[str] = []

    def _add(rule: str) -> None:
        if rule and rule not in deny:
            deny.append(rule)

    # Always block gh CLI access; the coordinator owns all GitHub interactions.
    _add("command(gh)")
    _add("command(gh *)")

    # Select the effective command deny list for this spec type.
    if spec.type == "review":
        cmd_patterns = list(REVIEW_DENY_COMMANDS)
    elif spec.type == "new-issue-chat":
        cmd_patterns = list(NEW_ISSUE_CHAT_DENY_COMMANDS)
    elif spec.type == "milestone-chat":
        cmd_patterns = list(MILESTONE_CHAT_DENY_COMMANDS)
    elif spec.type == "mock-author":
        cmd_patterns = list(MOCK_AUTHOR_DENY_COMMANDS)
    elif spec.deny_commands:
        cmd_patterns = list(spec.deny_commands)
    else:
        cmd_patterns = list(DEFAULT_DENY_COMMANDS)

    for pattern in cmd_patterns:
        for rule in _bash_pattern_to_agy_command_rules(pattern):
            _add(rule)

    # Always deny destructive force pushes on non-conflict-fix legs.
    if spec.type != "conflict-fix":
        for rule in (
            "command(git push -f)",
            "command(git push -f *)",
            "command(git push --force)",
            "command(git push --force *)",
            "command(git push --force-with-lease)",
            "command(git push --force-with-lease *)",
        ):
            _add(rule)

    if spec.type in READ_ONLY_SPEC_TYPES:
        _add("write_file(*)")
        for pattern in REVIEW_DENY_COMMANDS:
            for rule in _bash_pattern_to_agy_command_rules(pattern):
                _add(rule)
    else:
        # Protect the shared base checkout from direct worker edits.
        for rule in _base_checkout_write_rules(spec.repo_path):
            _add(rule)
        # Protect any files explicitly forbidden in the assignment spec.
        for forbidden in spec.files_forbidden:
            for rule in _path_to_agy_write_rules(forbidden):
                _add(rule)
        # Protect sealed acceptance paths and high-blast-radius repo files.
        for protected in _PROTECTED_WRITE_PATTERNS:
            if (
                spec.type in _ACCEPTANCE_AUTHOR_SPEC_TYPES
                and protected.startswith("tests/acceptance/")
            ):
                continue
            _add(f"write_file({protected})")

    return {"permissions": {"deny": deny}}


def _resolve_system_prompt(
    spec: "AssignmentSpec",
    override: str | None = None,
) -> str:
    """Compute the coordinator system instructions for *spec*."""
    if override is not None:
        return override

    from coord.agent import (  # noqa: PLC0415
        MILESTONE_CHAT_DENY_COMMANDS,
        MILESTONE_CHAT_SYSTEM_PROMPT,
        MOCK_AUTHOR_DENY_COMMANDS,
        MOCK_AUTHOR_INTERACTIVE_CARVEOUT,
        MOCK_AUTHOR_INTERACTIVE_CARVEOUT_DISABLED,
        MOCK_AUTHOR_SYSTEM_PROMPT,
        NEW_ISSUE_CHAT_DENY_COMMANDS,
        NEW_ISSUE_CHAT_SYSTEM_PROMPT,
        REFINEMENT_SYSTEM_PROMPT,
        REVIEW_DENY_COMMANDS,
        TEST_CHAT_SYSTEM_PROMPT,
        WORKER_PLAN_PROMPT,
        WORKER_SYSTEM_PROMPT,
        _claude_md_system_prompt_suffix,
        build_deny_prompt,
    )
    from coord.review import REVIEWER_SYSTEM_PROMPT  # noqa: PLC0415
    from coord.smoke import SMOKE_SYSTEM_PROMPT  # noqa: PLC0415

    if spec.type == "plan":
        sp = spec.system_prompt if spec.system_prompt else WORKER_PLAN_PROMPT
        sp += _claude_md_system_prompt_suffix(spec.repo_path)
        return sp
    if spec.type == "refinement":
        return spec.system_prompt if spec.system_prompt else REFINEMENT_SYSTEM_PROMPT
    if spec.type == "test-chat":
        sp = spec.system_prompt if spec.system_prompt else TEST_CHAT_SYSTEM_PROMPT
        return sp + build_deny_prompt(spec.deny_commands)
    if spec.type == "new-issue-chat":
        sp = spec.system_prompt if spec.system_prompt else NEW_ISSUE_CHAT_SYSTEM_PROMPT
        sp += build_deny_prompt(NEW_ISSUE_CHAT_DENY_COMMANDS)
        if spec.new_issue_guidance:
            sp += (
                "\n\nThe user's repo has the following guidance for "
                "new-issue drafts. Follow it: ask focused questions "
                "matched to the required sections, then produce a "
                "finalised issue body using the same structure.\n\n"
                + spec.new_issue_guidance
            )
        return sp
    if spec.type == "milestone-chat":
        sp = spec.system_prompt if spec.system_prompt else MILESTONE_CHAT_SYSTEM_PROMPT
        return sp + build_deny_prompt(MILESTONE_CHAT_DENY_COMMANDS)
    if spec.type == "mock-author":
        if spec.system_prompt:
            sp = spec.system_prompt
        else:
            from coord import mock_author  # noqa: PLC0415

            carveout = (
                MOCK_AUTHOR_INTERACTIVE_CARVEOUT
                if mock_author.INTERACTIVE_MOCK_WALKTHROUGHS_ENABLED
                else MOCK_AUTHOR_INTERACTIVE_CARVEOUT_DISABLED
            )
            sp = MOCK_AUTHOR_SYSTEM_PROMPT.replace("‹INTERACTIVE_CARVEOUT›", carveout)
        sp += build_deny_prompt(MOCK_AUTHOR_DENY_COMMANDS)
        sp += _claude_md_system_prompt_suffix(spec.repo_path)
        return sp
    if spec.type == "smoke":
        sp = spec.system_prompt if spec.system_prompt else SMOKE_SYSTEM_PROMPT
        return sp + build_deny_prompt(spec.deny_commands)
    if spec.type == "review":
        sp = spec.system_prompt if spec.system_prompt else REVIEWER_SYSTEM_PROMPT
        return sp + build_deny_prompt(REVIEW_DENY_COMMANDS)

    sp = spec.system_prompt if spec.system_prompt else WORKER_SYSTEM_PROMPT
    sp += build_deny_prompt(spec.deny_commands)
    sp += _claude_md_system_prompt_suffix(spec.repo_path)
    return sp


def _compose_prompt(spec: "AssignmentSpec", system_prompt: str | None) -> str:
    """Combine system instructions and assignment briefing for ``agy -p``."""
    if spec.resume_session_id:
        return spec.briefing
    sp = _resolve_system_prompt(spec, override=system_prompt).strip()
    if not sp:
        return spec.briefing
    return f"# Instructions\n\n{sp}\n\n# Assignment Briefing\n\n{spec.briefing}"


class AntigravityProvider(Provider):
    """Concrete provider for ``agy`` (Google Antigravity CLI workers).

    Args:
        binary: Override the worker binary name/path.  ``None`` falls back to
            :data:`DEFAULT_ANTIGRAVITY_BINARY` (``"agy"``).
        model: Fallback model id from the provider definition
            (``ProviderDef.model``), e.g. ``"gemini-4-neon-high"`` or
            ``"gemini-helium-high"``.  Used when neither an explicit
            ``resolved_model`` nor ``spec.model`` is set.
        env: Extra environment variables from ``ProviderDef.env``.
        extra_args: Additional argv flags from ``ProviderDef.extra_args``,
            inserted before ``-p <prompt>``.
    """

    def __init__(
        self,
        binary: str | None = None,
        *,
        model: str | None = None,
        env: dict[str, str] | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        self._binary = binary
        self._model = model
        self._env = dict(env) if env else {}
        self._extra_args = list(extra_args) if extra_args else []

    # ── Capabilities ──────────────────────────────────────────────────────────

    def capabilities(self) -> Capabilities:
        """Report verified Antigravity CLI capabilities.

        * ``resume=True``: ``--resume <conversation_id>`` restores prior turns.
        * ``inject=False``: prompt is delivered via ``-p``; stdin is closed
          immediately after spawn.
        * ``cost_reporting=False``: ``agy`` emits exact token counts in
          ``result.usage`` rather than a USD cost figure; coordinator usage
          rollups estimate spend from ``pricing.models``.
        * ``true_system_prompt=False``: ``agy`` has no ``--system-prompt``
          CLI flag; instructions are prepended to the initial prompt.
        * ``enforces_deny_list=True``: ``--settings`` injects
          ``permissions.deny`` rules enforced by the CLI (verified end-to-end
          against real ``agy`` runs for ``gh``, ``git push --force``, sealed
          ``tests/acceptance/**``, ``.github/workflows/**``, and base-checkout
          writes).
        * ``billing_mode="metered"``: supports Google Cloud ADC / Pay As You Go
          and plan quota billing outside Anthropic's metering pool.
        * ``human_attended_only=False``: supports unattended headless print
          execution.
        """
        return Capabilities(
            resume=True,
            inject=False,
            cost_reporting=False,
            true_system_prompt=False,
            enforces_deny_list=True,
            billing_mode="metered",
            human_attended_only=False,
        )

    # ── Core methods ──────────────────────────────────────────────────────────

    def build_command(
        self,
        spec: "AssignmentSpec",
        *,
        resolved_model: str | None = None,
        system_prompt: str | None = None,
        allowed_tools: str | None = None,
        permission_mode: str = "acceptEdits",
    ) -> list[str]:
        """Build the ``agy`` subprocess argv for *spec*.

        Produces::

            agy --output-format stream-json --no-server --mode auto --sandbox
                --disable-slash-commands --settings <json>
                [--model MODEL] [--resume SESSION_ID] [extra_args...]
                -p PROMPT
        """
        binary = (
            self._binary if self._binary is not None else DEFAULT_ANTIGRAVITY_BINARY
        )

        if resolved_model is not None:
            effective_model = resolved_model
        elif spec.model is not None:
            effective_model = spec.model
        else:
            effective_model = self._model

        settings = build_antigravity_settings(spec)
        settings_json = json.dumps(settings, separators=(",", ":"))

        argv: list[str] = [
            binary,
            "--output-format", "stream-json",
            "--no-server",
            "--mode", "auto",
            "--sandbox",
            "--disable-slash-commands",
            "--settings", settings_json,
        ]
        if effective_model:
            argv.extend(["--model", effective_model])
        if spec.resume_session_id:
            argv.extend(["--resume", spec.resume_session_id])
        if self._extra_args:
            argv.extend(self._extra_args)

        prompt = _compose_prompt(spec, system_prompt)
        argv.extend(["-p", prompt])
        return argv

    def oneshot_command(
        self,
        *,
        system_prompt: str,
        output_format: str | None = "json",
    ) -> list[str]:
        """Build a best-effort one-shot argv for ``agy``.

        Note that ``agy -p`` takes its prompt on argv rather than stdin, so
        callers that pipe a separate user message on stdin (such as
        :mod:`coord.brain`) will only send *system_prompt* through this
        signature.
        """
        binary = (
            self._binary if self._binary is not None else DEFAULT_ANTIGRAVITY_BINARY
        )
        argv: list[str] = [
            binary,
            "--no-server",
            "--mode", "plan",
            "--disable-slash-commands",
        ]
        if output_format is not None:
            argv.extend(["--output-format", output_format])
        argv.extend(["-p", system_prompt])
        return argv

    def initial_input(self, spec: "AssignmentSpec") -> bytes:
        """Return empty bytes because the prompt is passed via ``-p``."""
        return b""

    def result_marker(self) -> str:
        """Return the completion sentinel for Antigravity NDJSON logs."""
        return RESULT_MARKER

    def env(self) -> dict[str, str]:
        """Return a fresh copy of extra environment variables."""
        return dict(self._env)

    def parse_log(
        self, log_path: str | Path, tail_bytes: int = 65536
    ) -> WorkerSummary:
        """Parse an Antigravity NDJSON log file into a :class:`WorkerSummary`.

        Permissive by design: skips blank lines, agent header comments,
        truncated lines from tail reads, and unrecognised events without
        raising.
        """
        summary = WorkerSummary()
        p = Path(log_path)
        if not p.exists():
            return summary

        try:
            size = p.stat().st_size
            with open(p, "rb") as fh:
                if tail_bytes > 0 and size > tail_bytes:
                    fh.seek(size - tail_bytes)
                    # Discard partial leading line after seeking mid-file.
                    fh.readline()
                raw_bytes = fh.read()
        except OSError:
            return summary

        seen_agent_steps: set[int] = set()
        step_input_tokens = 0
        step_output_tokens = 0
        step_cache_read_tokens = 0
        saw_result_usage = False

        for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or not stripped.startswith("{"):
                continue
            try:
                data = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue

            event_kind = data.get("event")
            if not isinstance(event_kind, str):
                continue

            if event_kind == "init":
                cid = data.get("conversation_id")
                if isinstance(cid, str) and cid and summary.session_id is None:
                    summary.session_id = cid
                init_obj = data.get("init")
                if isinstance(init_obj, dict):
                    model = init_obj.get("model")
                    if isinstance(model, str) and model:
                        summary.model_used = model
                continue

            if event_kind == "step_update":
                su = data.get("step_update")
                if not isinstance(su, dict):
                    continue
                cid = su.get("conversation_id")
                if isinstance(cid, str) and cid and summary.session_id is None:
                    summary.session_id = cid

                step_type = su.get("step_type")
                state = su.get("state")

                if step_type == "agent_response" and state == "DONE":
                    step_idx = su.get("step_index")
                    if isinstance(step_idx, int):
                        if step_idx not in seen_agent_steps:
                            seen_agent_steps.add(step_idx)
                            summary.num_turns += 1
                            usage = su.get("usage")
                            if isinstance(usage, dict):
                                step_input_tokens += _int_or_zero(
                                    usage.get("input_tokens")
                                )
                                step_output_tokens += _int_or_zero(
                                    usage.get("output_tokens")
                                )
                                step_cache_read_tokens += _int_or_zero(
                                    usage.get("cache_read_tokens")
                                )
                    else:
                        summary.num_turns += 1
                    continue

                if step_type == "tool" and state in ("DONE", "ERROR"):
                    tool_info = su.get("tool_info")
                    tool_info = tool_info if isinstance(tool_info, dict) else {}
                    tool_name = su.get("tool_name") or tool_info.get("name")
                    if isinstance(tool_name, str) and tool_name:
                        summary.tools_used.append(tool_name)
                        summary.last_tool = tool_name

                    params = tool_info.get("parameters")
                    params = params if isinstance(params, dict) else {}

                    if tool_name == "run_command":
                        cmd = params.get("CommandLine") or params.get("command")
                        if isinstance(cmd, str) and cmd:
                            summary.bash_commands.append(cmd)
                            output = tool_info.get("output")
                            record_graphify_call(
                                summary,
                                cmd,
                                output=output if isinstance(output, str) else None,
                                is_error=(state == "ERROR"),
                            )
                    elif tool_name in _FILE_EDIT_TOOLS:
                        fp = (
                            params.get("Path")
                            or params.get("TargetFile")
                            or params.get("FilePath")
                            or params.get("path")
                        )
                        if (
                            isinstance(fp, str)
                            and fp
                            and fp not in summary.files_edited
                        ):
                            summary.files_edited.append(fp)

                    if state == "ERROR":
                        err_obj = tool_info.get("error")
                        err_msg = ""
                        if isinstance(err_obj, dict):
                            err_msg = str(err_obj.get("message") or "")
                        elif isinstance(err_obj, str):
                            err_msg = err_obj
                        if "permission" in err_msg.lower():
                            label = f"{tool_name}: {err_msg}" if tool_name else err_msg
                            if label not in summary.permission_denials:
                                summary.permission_denials.append(label)
                continue

            if event_kind == "result":
                res = data.get("result")
                if not isinstance(res, dict):
                    continue
                cid = res.get("conversation_id") or data.get("conversation_id")
                if isinstance(cid, str) and cid:
                    summary.session_id = cid

                dur_s = res.get("duration_seconds")
                if isinstance(dur_s, (int, float)):
                    summary.duration_ms = int(round(float(dur_s) * 1000))

                usage = res.get("usage")
                if isinstance(usage, dict):
                    summary.input_tokens = _int_or_zero(usage.get("input_tokens"))
                    summary.output_tokens = _int_or_zero(usage.get("output_tokens"))
                    summary.cache_read_tokens = _int_or_zero(
                        usage.get("cache_read_tokens")
                    )
                    saw_result_usage = True

                res_turns = res.get("num_turns")
                if summary.num_turns == 0 and isinstance(res_turns, int) and res_turns > 0:
                    summary.num_turns = res_turns

                status = res.get("status")
                finished_reason = res.get("finished_reason")
                err_text = res.get("error")
                resp_text = res.get("response")

                if isinstance(status, str) and status.upper() in ("ERROR", "CANCELED"):
                    summary.is_error = True
                    reason = (
                        finished_reason
                        if isinstance(finished_reason, str) and finished_reason
                        else status.lower()
                    )
                    summary.stop_reason = reason
                    summary.terminal_reason = reason
                    if isinstance(err_text, str) and err_text:
                        summary.result_text = err_text
                        if _RATE_LIMIT_RE.search(err_text):
                            summary.rate_limited = True
                else:
                    summary.is_error = False
                    summary.stop_reason = (
                        finished_reason
                        if isinstance(finished_reason, str) and finished_reason
                        else "stop"
                    )
                    if isinstance(resp_text, str) and resp_text:
                        summary.result_text = resp_text

                denied_actions = res.get("denied_actions")
                if isinstance(denied_actions, list) and not summary.permission_denials:
                    for item in denied_actions:
                        if isinstance(item, dict):
                            name = item.get("display_name") or item.get("action")
                            if isinstance(name, str) and name:
                                summary.permission_denials.append(name)
                        elif isinstance(item, str) and item:
                            summary.permission_denials.append(item)

        if not saw_result_usage:
            summary.input_tokens = step_input_tokens
            summary.output_tokens = step_output_tokens
            summary.cache_read_tokens = step_cache_read_tokens

        return summary


def _int_or_zero(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
