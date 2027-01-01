"""Tests for coord.notify — polling agents and posting GH comments."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from coord.config import Config
from coord.models import Machine, Proposal, Repo
from coord import notify as notify_mod
from coord import state as state_mod


@pytest.fixture
def config() -> Config:
    return Config(
        repos=[Repo(name="api", github="acme/api")],
        machines=[Machine(name="laptop", host="laptop.tailnet", repos=["api"])],
    )


@pytest.fixture
def coord_dir(tmp_path: Path, coord_db):
    """Provide an isolated in-memory DB for state."""
    return tmp_path


def _record(assignment_id: str) -> None:
    proposal = Proposal(
        id=1, machine_name="laptop", repo_name="api",
        issue_number=42, issue_title="t", rationale="r",
        files_likely=["src/a.py"], briefing="b",
    )
    state_mod.record_dispatched(
        assignment_id=assignment_id,
        proposal=proposal,
        repo_github="acme/api",
    )


def _agent_completed(assignment_id: str, status: str, **overrides) -> dict:
    base = {
        "id": assignment_id,
        "status": status,
        "exit_code": 0 if status == "done" else 1,
        "started_at": 1000.0,
        "finished_at": 1004.0,
        "log_path": f"/var/log/{assignment_id}.log",
        "error": None,
    }
    base.update(overrides)
    return base


class TestDetectTransitions:
    def test_no_dispatched_returns_empty(self, coord_dir: Path, config: Config) -> None:
        assert notify_mod.detect_transitions(config) == []

    def test_done_transition_detected(self, coord_dir: Path, config: Config) -> None:
        _record("abc123")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("abc123", "done")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status):
            transitions = notify_mod.detect_transitions(config)
        assert len(transitions) == 1
        t, _, _ = transitions[0]
        assert t.event == "completion"
        assert t.assignment_id == "abc123"

    def test_failed_transition_detected(self, coord_dir: Path, config: Config) -> None:
        _record("xyz789")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("xyz789", "failed", error="boom")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status):
            transitions = notify_mod.detect_transitions(config)
        assert transitions[0][0].event == "failure"

    def test_already_notified_skipped(self, coord_dir: Path, config: Config) -> None:
        _record("abc")
        state_mod.mark_notified("abc", "completion")
        agent_status = {"active": [], "completed": [_agent_completed("abc", "done")]}
        with patch.object(notify_mod, "_agent_status", return_value=agent_status):
            assert notify_mod.detect_transitions(config) == []

    def test_offline_machine_yields_no_transitions(self, coord_dir: Path, config: Config) -> None:
        _record("abc")
        with patch.object(notify_mod, "_agent_status", return_value=None):
            assert notify_mod.detect_transitions(config) == []

    def test_advisory_transition_detected(self, coord_dir: Path, config: Config) -> None:
        """An advisory agent entry must produce a Transition with event='advisory'.

        Bug 1 (pre-fix): advisory fell through to the else/continue branch and
        was silently dropped — no GitHub comment was ever posted.
        """
        _record("adv1")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("adv1", "advisory")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status):
            transitions = notify_mod.detect_transitions(config)
        assert len(transitions) == 1, "advisory must produce exactly one Transition"
        t, _, _ = transitions[0]
        assert t.event == "advisory"
        assert t.assignment_id == "adv1"

    def test_advisory_transition_not_failure(self, coord_dir: Path, config: Config) -> None:
        """Advisory must NOT produce an event='failure' transition."""
        _record("adv2")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("adv2", "advisory")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status):
            transitions = notify_mod.detect_transitions(config)
        assert transitions, "expected at least one transition"
        t, _, _ = transitions[0]
        assert t.event != "failure", "advisory must not be treated as failure"


class TestRun:
    def test_posts_completion_and_marks_notified(self, coord_dir: Path, config: Config) -> None:
        _record("abc")
        agent_status = {"active": [], "completed": [_agent_completed("abc", "done")]}
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert len(posted) == 1
        mock_post.assert_called_once()
        # Comment body includes the completion marker
        body = mock_post.call_args.args[2]
        assert "Coordinator: Assignment Complete" in body
        # Notified ledger persisted
        assert "abc" in state_mod.load_notified()

    def test_idempotent_second_run_posts_nothing(self, coord_dir: Path, config: Config) -> None:
        _record("abc")
        agent_status = {"active": [], "completed": [_agent_completed("abc", "done")]}
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
            posted_again, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        # Comment posted exactly once across both runs
        assert mock_post.call_count == 1
        assert posted_again == []

    def test_failure_posts_failure_comment(self, coord_dir: Path, config: Config) -> None:
        _record("xyz")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("xyz", "failed", error="bad config")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Coordinator: Assignment Failed" in body
        assert "bad config" in body

    def test_push_failure_reason_surfaces_in_failure_comment(
        self, coord_dir: Path, config: Config
    ) -> None:
        """#1797: a `type="work"` assignment killed by an auth-shaped
        reap-time push failure hits the generic FAILED branch (none of the
        type-specific `elif`s — plan/review/conflict-fix/smoke — match
        "work"). Before this fix that branch only folded
        `usage_limit_reason`/`api_error_reason` into `failure_reason`/
        `error`, so `push_failure_reason` never reached the posted GitHub
        comment and it read as a blank, unexplained failure. Both the
        persisted `failure_reason` (via the notified ledger) and the
        comment body itself must carry the auth-failure text."""
        _record("push-fail-1")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "push-fail-1",
                    "failed",
                    error=None,
                    push_failure_reason="remote: Invalid username or token.",
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Coordinator: Assignment Failed" in body
        assert "Invalid username or token" in body
        # `mark_notified`'s `failure_reason=` write lands on the assignments
        # table, not the notified ledger `load_notified()` returns — check
        # the persisted column directly, matching the pattern used elsewhere
        # in this suite (e.g. TestSmokeCompletion's `test_state` checks).
        row = state_mod.get_connection().execute(
            "SELECT failure_reason FROM assignments WHERE assignment_id=?",
            ("push-fail-1",),
        ).fetchone()
        assert row is not None, "assignment row must exist"
        assert row["failure_reason"] == "remote: Invalid username or token."

    def test_runtime_ceiling_reason_surfaces_in_failure_comment(
        self, coord_dir: Path, config: Config
    ) -> None:
        """#2638: a `type="work"` assignment killed by the wall-clock runtime
        ceiling hits the same generic FAILED branch as the push-failure case
        above. Before this fix that branch's `or` chain didn't know about
        `runtime_ceiling_reason`, so the kill reached GitHub as a blank,
        unexplained failure instead of naming the ceiling — exactly the
        "nothing said the word asleep" gap #2638 exists to close."""
        _record("ceiling-1")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "ceiling-1",
                    "failed",
                    error=None,
                    runtime_ceiling_reason=(
                        "runtime ceiling — ran 6.02h, past the 6.00h ceiling (#2638)"
                    ),
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Coordinator: Assignment Failed" in body
        assert "runtime ceiling" in body
        row = state_mod.get_connection().execute(
            "SELECT failure_reason FROM assignments WHERE assignment_id=?",
            ("ceiling-1",),
        ).fetchone()
        assert row is not None, "assignment row must exist"
        assert row["failure_reason"] == (
            "runtime ceiling — ran 6.02h, past the 6.00h ceiling (#2638)"
        )

    def test_host_sleep_reason_surfaces_in_failure_comment(
        self, coord_dir: Path, config: Config
    ) -> None:
        """#2638: same generic FAILED branch, for a host-sleep-detection kill
        instead of a runtime-ceiling one — see
        `test_runtime_ceiling_reason_surfaces_in_failure_comment` above."""
        _record("sleep-1")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "sleep-1",
                    "failed",
                    error=None,
                    host_sleep_reason=(
                        "host sleep detected — wall clock advanced 37800s "
                        "while only 5s of monotonic time elapsed; the host "
                        "likely suspended mid-leg (#2638)"
                    ),
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Coordinator: Assignment Failed" in body
        assert "host sleep detected" in body
        row = state_mod.get_connection().execute(
            "SELECT failure_reason FROM assignments WHERE assignment_id=?",
            ("sleep-1",),
        ).fetchone()
        assert row is not None, "assignment row must exist"
        assert "host sleep detected" in row["failure_reason"]

    def test_analysis_deliverable_completion_posts_final_message(
        self, coord_dir: Path, config: Config
    ) -> None:
        """#2188: a `deliverable:analysis` issue's 0-commit completion has no
        diff to point at — the deliverable IS the worker's own final message
        (`AgentAssignment.result_text`). It must be posted automatically as
        the completion comment's summary, since the worker itself has no
        `gh` access to post it."""
        _record("an1")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "an1",
                    "done",
                    analysis_deliverable=True,
                    result_text=(
                        "Diagnosis: 74% of blocking review findings were "
                        "real defects; zero were false positives or style "
                        "nits."
                    ),
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert len(posted) == 1
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        assert "Coordinator: Assignment Complete" in body
        assert "### Summary" in body
        assert "74% of blocking review findings were real defects" in body

    def test_ordinary_completion_has_no_summary_section(
        self, coord_dir: Path, config: Config
    ) -> None:
        """#2188 acceptance: an ordinary (non-analysis) completion must be
        unaffected — `result_text` is only ever folded into the posted
        comment when `analysis_deliverable` is set on the same entry."""
        _record("ord1")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "ord1",
                    "done",
                    analysis_deliverable=False,
                    result_text="some unrelated final message",
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Coordinator: Assignment Complete" in body
        assert "### Summary" not in body
        assert "some unrelated final message" not in body


# ── #2536: fleet-wide phantom-row self-heal sweep glue ──────────────────────


class TestPhantomRowHealSweep:
    """`coord.notify._sweep_phantom_rows` is thin glue around
    `coord.diagnose.sweep_dead_running_rows`: read the board, run the sweep,
    post one comment per row it healed. The sweep's own liveness/aged-out
    logic is covered in tests/test_diagnose.py; these tests only cover the
    notify-side wiring (the flag gate, the comment, the audit trail, and
    `run()`'s new return element)."""

    def _fake_heal(self, **overrides):
        from coord.diagnose import PhantomRowHeal

        base = dict(
            assignment_id="w1",
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            stage="work",
            detail="work row running 60m (past its 45m needs-attention "
            "threshold + 10m buffer) — session confirmed dead on machine 'laptop'",
            action="finalized phantom session (advisory)",
        )
        base.update(overrides)
        return PhantomRowHeal(**base)

    def test_disabled_flag_skips_sweep_entirely(self, coord_dir: Path, config: Config) -> None:
        config.pipeline.auto_heal_phantom_rows = False
        with patch("coord.diagnose.sweep_dead_running_rows") as mock_sweep:
            result = notify_mod._sweep_phantom_rows(config)
        assert result == []
        mock_sweep.assert_not_called()

    def test_enabled_by_default_posts_one_comment_per_heal(
        self, coord_dir: Path, config: Config
    ) -> None:
        heal = self._fake_heal()
        with patch("coord.diagnose.sweep_dead_running_rows", return_value=[heal]), \
             patch("coord.notify.github_ops.post_issue_comment") as mock_post:
            result = notify_mod._sweep_phantom_rows(config)

        assert result == [heal]
        mock_post.assert_called_once()
        repo_github, issue_number, body = mock_post.call_args.args
        assert repo_github == "acme/api"
        assert issue_number == 42
        assert "coord:event=phantom_row_healed" in body
        assert "w1" in body
        assert heal.detail in body
        assert heal.action in body

    def test_comment_failure_is_swallowed_and_row_excluded(
        self, coord_dir: Path, config: Config
    ) -> None:
        """A GitHub-post failure must not crash the sweep — matches every
        other best-effort sweep in this module."""
        heal = self._fake_heal()
        with patch("coord.diagnose.sweep_dead_running_rows", return_value=[heal]), \
             patch(
                 "coord.notify.github_ops.post_issue_comment",
                 side_effect=RuntimeError("gh unavailable"),
             ):
            result = notify_mod._sweep_phantom_rows(config)
        assert result == []

    def test_run_returns_phantom_healed_as_sixth_element(
        self, coord_dir: Path, config: Config
    ) -> None:
        heal = self._fake_heal()
        with patch.object(notify_mod, "_agent_status", return_value=None), \
             patch("coord.diagnose.sweep_dead_running_rows", return_value=[heal]), \
             patch("coord.notify.github_ops.post_issue_comment"):
            result = notify_mod.run(config)

        assert len(result) == 7
        (
            posted, stuck, needs_attention, stalled, liveness, phantom_healed,
            stuck_test_state_healed,
        ) = result
        assert phantom_healed == [heal]
        assert stuck_test_state_healed == []


# ── #448: advisory (0-commit clean exit) notify ─────────────────────────────


class TestAdvisoryNotify:
    """Advisory (0-commit clean exit) must post a GitHub comment, not be dropped."""

    def test_advisory_posts_comment(self, coord_dir: Path, config: Config) -> None:
        """run() posts an advisory comment for advisory entries."""
        _record("adv-run1")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("adv-run1", "advisory")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert len(posted) == 1, "advisory transition must appear in posted list"
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        assert "Advisory" in body, "comment must be clearly labelled as advisory"
        assert "0 Commits" in body or "0 commits" in body or "no commits" in body.lower()

    def test_advisory_not_failure_comment(self, coord_dir: Path, config: Config) -> None:
        """The advisory comment must NOT say 'Assignment Failed' or use ❌."""
        _record("adv-run2")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("adv-run2", "advisory")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Assignment Failed" not in body
        assert "❌" not in body

    def test_advisory_marked_notified(self, coord_dir: Path, config: Config) -> None:
        """After advisory notify, the assignment is in the notified ledger."""
        _record("adv-run3")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("adv-run3", "advisory")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        assert "adv-run3" in state_mod.load_notified()

    def test_advisory_idempotent(self, coord_dir: Path, config: Config) -> None:
        """Running notify twice for the same advisory only posts once."""
        _record("adv-run4")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("adv-run4", "advisory")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
            posted_again, _, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert mock_post.call_count == 1, "advisory comment must be posted exactly once"
        assert posted_again == []

    def test_advisory_includes_zero_commit_reason(
        self, coord_dir: Path, config: Config
    ) -> None:
        """When zero_commit_reason is set, it appears in the advisory comment."""
        _record("adv-run5")
        reason = "Feature was already implemented in coord/agent.py"
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "adv-run5", "advisory", zero_commit_reason=reason
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert reason in body, "zero_commit_reason must appear in advisory comment"


# ── #2234: refused_policy (0-commit clean exit citing a repo-rule) notify ──


class TestRefusedPolicyNotify:
    """A policy refusal must post a distinctive GitHub comment, not be dropped.

    Before this fix, `refused_policy` matched none of the `entry_status`
    branches in `_collect_transitions`'s loop and fell into the final
    `else: continue` — no comment was ever posted, unlike every other
    terminal status (including the `advisory` case this status is modeled
    on).
    """

    def test_refused_policy_posts_comment(self, coord_dir: Path, config: Config) -> None:
        _record("rp-run1")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rp-run1", "refused_policy", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert len(posted) == 1, "refused_policy transition must appear in posted list"
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        assert "Refused" in body, "comment must be clearly labelled as a refusal"
        assert "coordinator" in body.lower()

    def test_refused_policy_not_failure_comment(
        self, coord_dir: Path, config: Config
    ) -> None:
        """The refused_policy comment must NOT say 'Assignment Failed' or use ❌."""
        _record("rp-run2")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rp-run2", "refused_policy", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Assignment Failed" not in body
        assert "❌" not in body

    def test_refused_policy_marked_notified(
        self, coord_dir: Path, config: Config
    ) -> None:
        _record("rp-run3")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rp-run3", "refused_policy", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        assert "rp-run3" in state_mod.load_notified()

    def test_refused_policy_persists_status_column(
        self, coord_dir: Path, config: Config
    ) -> None:
        """The `assignments.status` column must end up `refused_policy`, not
        `failed`.

        Before this fix, `_mark_notified_local` had no `EVENT_REFUSED_POLICY`
        branch, so this write fell into the bare `else` (meant for
        `EVENT_FAILURE` and anything unrecognized) and stamped
        `status='failed'` right after `post_transition` posted the "Refused"
        comment — silently reverting the correct classification one layer
        below the notified ledger checked by
        `test_refused_policy_marked_notified` above.
        """
        _record("rp-run6")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rp-run6", "refused_policy", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        row = state_mod.get_connection().execute(
            "SELECT status FROM assignments WHERE assignment_id=?",
            ("rp-run6",),
        ).fetchone()
        assert row is not None, "assignment row must exist"
        assert row["status"] == "refused_policy"

    def test_refused_policy_idempotent(self, coord_dir: Path, config: Config) -> None:
        _record("rp-run4")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rp-run4", "refused_policy", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
            posted_again, _, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert mock_post.call_count == 1, "refused_policy comment must post exactly once"
        assert posted_again == []

    def test_refused_policy_includes_policy_refusal_reason(
        self, coord_dir: Path, config: Config
    ) -> None:
        """When policy_refusal_reason is set, it appears in the comment."""
        _record("rp-run5")
        reason = "CLAUDE.md line 156: only the coordinator writes docs"
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "rp-run5",
                    "refused_policy",
                    exit_code=0,
                    policy_refusal_reason=reason,
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert reason in body, (
            "policy_refusal_reason must appear in the refused_policy comment"
        )


# ── #3164: refused_premise (0-commit clean exit refuting the issue's own
# premise) notify — sibling of TestRefusedPolicyNotify above ────────────────


class TestRefusedPremiseNotify:
    """A premise refusal must post a distinctive GitHub comment, not be
    dropped and not be conflated with a policy refusal.

    Before this fix, `refused_premise` matched none of the `entry_status`
    branches in `_collect_transitions`'s loop and fell into the final
    `else: continue` — no comment was ever posted, unlike every other
    terminal status (including the `refused_policy` case this status is
    modeled on).
    """

    def test_refused_premise_posts_comment(self, coord_dir: Path, config: Config) -> None:
        _record("rpr-run1")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rpr-run1", "refused_premise", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert len(posted) == 1, "refused_premise transition must appear in posted list"
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        assert "Refused" in body, "comment must be clearly labelled as a refusal"
        assert "premise" in body.lower()

    def test_refused_premise_not_failure_comment(
        self, coord_dir: Path, config: Config
    ) -> None:
        """The refused_premise comment must NOT say 'Assignment Failed' or use ❌."""
        _record("rpr-run2")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rpr-run2", "refused_premise", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Assignment Failed" not in body
        assert "❌" not in body

    def test_refused_premise_not_retarget_advice(
        self, coord_dir: Path, config: Config
    ) -> None:
        """#3164's whole point: unlike refused_policy, this comment must NOT
        advise a title retarget — no title rewrite fixes a missing
        prerequisite or a false premise."""
        _record("rpr-run7")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rpr-run7", "refused_premise", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "retarget" not in body.lower()
        assert "rewrite its title" not in body.lower()

    def test_refused_premise_marked_notified(
        self, coord_dir: Path, config: Config
    ) -> None:
        _record("rpr-run3")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rpr-run3", "refused_premise", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        assert "rpr-run3" in state_mod.load_notified()

    def test_refused_premise_persists_status_column(
        self, coord_dir: Path, config: Config
    ) -> None:
        """The `assignments.status` column must end up `refused_premise`,
        not `failed`.

        Before this fix, `_mark_notified_local` had no `EVENT_REFUSED_
        PREMISE` branch, so this write fell into the bare `else` (meant for
        `EVENT_FAILURE` and anything unrecognized) and stamped
        `status='failed'` right after `post_transition` posted the
        "Refused" comment — silently reverting the correct classification
        one layer below the notified ledger checked by
        `test_refused_premise_marked_notified` above.
        """
        _record("rpr-run6")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rpr-run6", "refused_premise", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        row = state_mod.get_connection().execute(
            "SELECT status FROM assignments WHERE assignment_id=?",
            ("rpr-run6",),
        ).fetchone()
        assert row is not None, "assignment row must exist"
        assert row["status"] == "refused_premise"

    def test_refused_premise_idempotent(self, coord_dir: Path, config: Config) -> None:
        _record("rpr-run4")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("rpr-run4", "refused_premise", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
            posted_again, _, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert mock_post.call_count == 1, "refused_premise comment must post exactly once"
        assert posted_again == []

    def test_refused_premise_includes_premise_refusal_reason(
        self, coord_dir: Path, config: Config
    ) -> None:
        """When premise_refusal_reason is set, it appears in the comment."""
        _record("rpr-run5")
        reason = "Phase 2 is ~8% complete; the dependency this issue assumes doesn't exist yet"
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "rpr-run5",
                    "refused_premise",
                    exit_code=0,
                    premise_refusal_reason=reason,
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert reason in body, (
            "premise_refusal_reason must appear in the refused_premise comment"
        )


class TestNeedsDecompositionNotify:
    """A needs-decomposition leg must post a distinctive GitHub comment with
    the worker's proposed split, not be dropped and not be conflated with a
    premise refusal.

    Before this fix, `needs_decomposition` matched none of the
    `entry_status` branches in `_collect_transitions`'s loop and fell into
    the final `else: continue` — no comment was ever posted, exactly the
    #2234-style regression the `refused_premise`/`refused_policy` arms this
    status is modeled on were themselves added to fix.
    """

    def test_needs_decomposition_posts_comment(
        self, coord_dir: Path, config: Config
    ) -> None:
        _record("ndc-run1")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("ndc-run1", "needs_decomposition", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert len(posted) == 1, "needs_decomposition transition must appear in posted list"
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        assert "Decomposition" in body
        assert "decompose" in body.lower()

    def test_needs_decomposition_not_failure_comment(
        self, coord_dir: Path, config: Config
    ) -> None:
        _record("ndc-run2")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("ndc-run2", "needs_decomposition", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert "Assignment Failed" not in body
        assert "❌" not in body

    def test_needs_decomposition_marked_notified(
        self, coord_dir: Path, config: Config
    ) -> None:
        _record("ndc-run3")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("ndc-run3", "needs_decomposition", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        assert "ndc-run3" in state_mod.load_notified()

    def test_needs_decomposition_persists_status_column(
        self, coord_dir: Path, config: Config
    ) -> None:
        """The `assignments.status` column must end up `needs_decomposition`,
        not `failed` — mirrors `test_refused_premise_persists_status_column`
        for the same `_mark_notified_local` gap."""
        _record("ndc-run4")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("ndc-run4", "needs_decomposition", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        row = state_mod.get_connection().execute(
            "SELECT status FROM assignments WHERE assignment_id=?",
            ("ndc-run4",),
        ).fetchone()
        assert row is not None, "assignment row must exist"
        assert row["status"] == "needs_decomposition"

    def test_needs_decomposition_idempotent(
        self, coord_dir: Path, config: Config
    ) -> None:
        _record("ndc-run5")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("ndc-run5", "needs_decomposition", exit_code=0)
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
            posted_again, _, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)
        assert mock_post.call_count == 1, "needs_decomposition comment must post exactly once"
        assert posted_again == []

    def test_needs_decomposition_includes_needs_decomposition_reason(
        self, coord_dir: Path, config: Config
    ) -> None:
        """When needs_decomposition_reason is set (the worker's proposed
        split), it appears in the comment — Expected item 3's "the proposed
        split is posted to the issue"."""
        _record("ndc-run6")
        reason = "Split into: (1) auth, (2) billing, (3) notifications, (4) UI, (5) docs"
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "ndc-run6",
                    "needs_decomposition",
                    exit_code=0,
                    needs_decomposition_reason=reason,
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)
        body = mock_post.call_args.args[2]
        assert reason in body, (
            "needs_decomposition_reason must appear in the "
            "needs_decomposition comment"
        )

    def test_structured_split_block_is_auto_filed(
        self, coord_dir: Path, config: Config
    ) -> None:
        """A final message carrying a complete size-triage split block is
        handed to the auto-split filer with the row's repo and issue."""
        _record("ndc-run7")
        reason = (
            "WORK_OUTCOME: needs-decomposition — split in two\n\n"
            "SIZE_TRIAGE_VERDICT: split\n"
            "## Child 1: Part one\nscope one\n\n## Files\n- coord/a.py\n\n"
            "## Child 2: Part two\nscope two\n\n## Files\n- coord/b.py\n\n"
            "END_SIZE_TRIAGE\n"
        )
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "ndc-run7",
                    "needs_decomposition",
                    exit_code=0,
                    needs_decomposition_reason=reason,
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"), \
             patch("coord.config.load", return_value=config), \
             patch(
                 "coord.decomposition_chat.auto_split_needs_decomposition",
                 return_value=777,
             ) as mock_split:
            notify_mod.run(config)
        mock_split.assert_called_once()
        assert mock_split.call_args.args[0] == reason
        assert mock_split.call_args.kwargs["repo_name"] == "api"
        assert mock_split.call_args.kwargs["issue_number"] == 42
        assert "ndc-run7" in state_mod.load_notified()

    def test_prose_only_proposal_is_not_auto_filed(
        self, coord_dir: Path, config: Config
    ) -> None:
        _record("ndc-run8")
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "ndc-run8",
                    "needs_decomposition",
                    exit_code=0,
                    needs_decomposition_reason="Split into auth and billing",
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch.object(notify_mod, "_worker_log_text", return_value=""), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post, \
             patch(
                 "coord.decomposition_chat.auto_split_needs_decomposition",
             ) as mock_split:
            notify_mod.run(config)
        mock_split.assert_not_called()
        mock_post.assert_called_once()

    def test_auto_split_failure_still_notifies(
        self, coord_dir: Path, config: Config
    ) -> None:
        _record("ndc-run9")
        reason = (
            "SIZE_TRIAGE_VERDICT: split\n## Child 1: A\nx\n\n## Files\n- a.py\n"
            "END_SIZE_TRIAGE\n"
        )
        agent_status = {
            "active": [],
            "completed": [
                _agent_completed(
                    "ndc-run9",
                    "needs_decomposition",
                    exit_code=0,
                    needs_decomposition_reason=reason,
                )
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post, \
             patch("coord.config.load", return_value=config), \
             patch(
                 "coord.decomposition_chat.auto_split_needs_decomposition",
                 side_effect=RuntimeError("gh exploded"),
             ) as mock_split:
            notify_mod.run(config)
        mock_split.assert_called_once()
        mock_post.assert_called_once()
        assert "ndc-run9" in state_mod.load_notified()

    def test_capture_split_twice_for_same_assignment_files_exactly_once(
        self, coord_dir: Path, config: Config
    ) -> None:
        """#4077: a duplicate transition for the SAME assignment — the
        observed shape was the same `needs_decomposition` event comment
        posted twice a few seconds apart, by two overlapping coordinator
        passes — must not double the split. The second call never even
        reaches `auto_split_needs_decomposition`/`create_issue`: it loses
        `coord.state.claim_needs_decomposition_split`'s atomic claim and
        returns straight away. `create_issue`'s side effect is unbounded
        (never raises) so this proves the gate by `call_count`, not by an
        `IndexError` a real double-split would also trigger."""
        reason = (
            "WORK_OUTCOME: needs-decomposition — two independent halves\n\n"
            "SIZE_TRIAGE_VERDICT: split\n"
            "## Child 1: Parser half\nAdd the parser.\n\n"
            "## Files\n- coord/parser_part.py\n\n"
            "## Child 2: Wiring half\nWire it in.\n\n"
            "## Files\n- coord/wiring_part.py\n\n"
            "END_SIZE_TRIAGE\n"
        )
        transition = notify_mod.Transition(
            assignment_id="ndc-dup1", machine_name="laptop", repo_name="api",
            issue_number=42, event="needs_decomposition", exit_code=0,
        )
        entry = {"needs_decomposition_reason": reason}
        record = {"type": "work", "repo_github": "acme/api"}

        created: list[dict] = []
        open_issues: list[dict] = []

        def _create_issue(repo, **kwargs):
            issue = {"number": 500 + len(created), "url": f"https://x/{500 + len(created)}"}
            created.append(issue)
            open_issues.append({"number": issue["number"], "body": kwargs.get("body") or ""})
            return issue

        with patch("coord.config.load", return_value=config), \
             patch("coord.github_ops.get_issue",
                   return_value={"state": "OPEN", "title": "Big issue"}), \
             patch("coord.github_ops.get_open_issues",
                   side_effect=lambda repo: list(open_issues)), \
             patch("coord.github_ops.get_issue_comments", return_value=[]), \
             patch("coord.github_ops.create_issue", side_effect=_create_issue) as mock_create, \
             patch("coord.github_ops.update_issue_body"), \
             patch("coord.github_ops.close_issue"), \
             patch("coord.github_ops.get_issue_state", return_value="closed"), \
             patch("coord.state.get_drive_queue_entry", return_value={"after_json": []}), \
             patch("coord.state.enqueue_drive_queue"), \
             patch("coord.state.dequeue_drive_queue") as mock_dequeue:
            notify_mod._capture_needs_decomposition_split(transition, entry, record)
            notify_mod._capture_needs_decomposition_split(transition, entry, record)

        # Exactly one tracker + one set of children were ever created —
        # an unbounded side effect means a regression would show up as
        # `call_count == 6`, not a swallowed `IndexError`.
        assert mock_create.call_count == 3
        mock_dequeue.assert_called_once_with("api", 42, operator=False)

    def test_rejected_split_is_warned_parked_and_commented(
        self, coord_dir: Path, config: Config, caplog,
    ) -> None:
        """#4474: a structurally rejected (not merely unparseable) split
        proposal must surface everywhere an operator looks — WARNING-level
        log, appended to the drive-queue row's park reason, and posted as
        a GitHub comment — instead of vanishing at INFO with no trace an
        attempt was ever made."""
        from coord.preflight_size import SplitVerification

        state_mod.enqueue_drive_queue("api", 99, machine="laptop")
        transition = notify_mod.Transition(
            assignment_id="ndc-rej1", machine_name="laptop", repo_name="api",
            issue_number=99, event="needs_decomposition", exit_code=0,
        )
        reason = (
            "SIZE_TRIAGE_VERDICT: split\n## Child 1: A\nx\n\n## Files\n- a.py\n"
            "END_SIZE_TRIAGE\n"
        )
        entry = {"needs_decomposition_reason": reason}
        record = {"type": "work", "repo_github": "acme/api"}

        with patch("coord.config.load", return_value=config), \
             patch("coord.github_ops.get_issue",
                   return_value={"state": "OPEN", "title": "Big issue"}), \
             patch("coord.github_ops.get_open_issues", return_value=[]), \
             patch(
                 "coord.preflight_size.verify_split_proposal",
                 return_value=SplitVerification(ok=False, reason="overlap"),
             ), \
             patch("coord.github_ops.post_issue_comment") as mock_post, \
             caplog.at_level("WARNING", logger="coord.notify"):
            notify_mod._capture_needs_decomposition_split(transition, entry, record)

        assert any(
            "auto-split attempted and rejected" in rec.message
            and "overlap" in rec.message
            for rec in caplog.records
        ), caplog.records

        row = state_mod.get_drive_queue_entry("api", 99)
        assert row is not None
        assert "auto-split attempted and rejected: overlap" in (
            row.get("last_reason") or ""
        )

        mock_post.assert_called_once()
        assert "rejected" in mock_post.call_args.args[2]
        assert "overlap" in mock_post.call_args.args[2]


class TestBranchCapture:
    def test_branch_stored_in_notified_ledger(self, coord_dir: Path, config: Config) -> None:
        _record("abc")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("abc", "done", branch="issue-42-fix")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        notified = state_mod.load_notified()
        assert notified["abc"]["branch"] == "issue-42-fix"

    def test_branch_propagates_to_build_board(self, coord_dir: Path, config: Config) -> None:
        _record("abc")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("abc", "done", branch="issue-42-fix")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        board = state_mod.build_board()
        assert len(board.completed) == 1
        assert board.completed[0].branch == "issue-42-fix"

    def test_no_branch_still_works(self, coord_dir: Path, config: Config) -> None:
        _record("abc")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("abc", "done")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
        board = state_mod.build_board()
        assert len(board.completed) == 1
        # #706: branch is now recorded at dispatch time, so the row carries the
        # derived name even when the agent completion didn't report one explicitly.
        # _record() uses issue_number=42, issue_title="t" → "issue-42-t".
        assert board.completed[0].branch == "issue-42-t"


class TestDispatchedLedger:
    def test_record_and_load_roundtrip(self, coord_dir: Path) -> None:
        _record("abc")
        records = state_mod.load_dispatched()
        assert len(records) == 1
        assert records[0]["assignment_id"] == "abc"
        assert records[0]["repo_github"] == "acme/api"
        assert records[0]["files_likely"] == ["src/a.py"]


# ── Review assignment notifications ────────────────────────────────────────


def _record_review_assignment(
    assignment_id: str,
    review_target: str,
    *,
    repo_github: str = "acme/api",
    issue_number: int = 42,
) -> None:
    """Insert a review assignment directly into the DB as if it were dispatched."""
    from coord.models import Assignment
    from coord.state import record_dispatched_assignment

    assignment = Assignment(
        assignment_id=assignment_id,
        machine_name="laptop",
        repo_name="api",
        issue_number=issue_number,
        issue_title="[review] Fix the thing",
        briefing="review briefing",
        type="review",
        review_target=review_target,
        dispatched_at=1000.0,
    )
    record_dispatched_assignment(assignment=assignment, repo_github=repo_github)


def _make_log_with_review(tmp_path: Path, verdict: str, body: str) -> str:
    """Write a plain-text log with a structured review block and return the path."""
    log = tmp_path / "review.log"
    log.write_text(
        f"REVIEW_VERDICT: {verdict}\nREVIEW_BODY:\n{body}\nEND_REVIEW\n",
        encoding="utf-8",
    )
    return str(log)


def _make_log_with_review_and_cost(
    tmp_path: Path,
    verdict: str,
    body: str,
    cost: float,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> str:
    """Write a stream-json log carrying BOTH a structured review verdict (in
    an assistant turn) and a final `result` event with `total_cost_usd` —
    the real shape a reviewer's log has (#2476): `parse_review_from_log`
    picks the verdict off the assistant text, `parse_usage_from_log` picks
    the cost off the terminal `result` event, both from the same file.
    """
    import json as _json

    log = tmp_path / "review_with_cost.log"
    lines = [
        _json.dumps({
            "type": "assistant",
            "message": {"content": [{
                "type": "text",
                "text": f"REVIEW_VERDICT: {verdict}\nREVIEW_BODY:\n{body}\nEND_REVIEW",
            }]},
        }),
        _json.dumps({
            "type": "result",
            "subtype": "success",
            "result": "done",
            "total_cost_usd": cost,
            "num_turns": 3,
            "duration_ms": 12345,
            "session_id": "test-session",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }),
    ]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(log)


class TestReviewNotify:
    def test_review_approve_posts_pr_review(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """A completed review with 'approve' verdict calls gh pr review --approve."""
        _record_review_assignment("rev1", review_target="99")
        log_path = _make_log_with_review(tmp_path, "approve", "LGTM — all good.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev1", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert len(posted) == 1
        # #248: the body is now prefixed with a machine-readable header.
        mock_review.assert_called_once()
        repo_arg, pr_arg, verdict_arg, body_arg = mock_review.call_args.args
        assert (repo_arg, pr_arg, verdict_arg) == ("acme/api", 99, "approve")
        assert body_arg.startswith("<!-- coord:review verdict=approve")
        assert "LGTM — all good." in body_arg
        assert "rev1" in state_mod.load_notified()

    def test_review_request_changes_posts_pr_review(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """A completed review with 'request-changes' verdict calls gh pr review --request-changes."""
        _record_review_assignment("rev2", review_target="77")
        log_path = _make_log_with_review(tmp_path, "request-changes", "Bug at line 42.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev2", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert len(posted) == 1
        # #248: header is prefixed; verdict + prose preserved.
        mock_review.assert_called_once()
        _, _, verdict_arg, body_arg = mock_review.call_args.args
        assert verdict_arg == "request-changes"
        assert body_arg.startswith("<!-- coord:review verdict=request-changes")
        assert "Bug at line 42." in body_arg

    def test_review_header_counts_use_authoritative_marker_not_raw_prose(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """#3833 (Finding 3): the posted header's counts must come from the
        same authoritative, marker-first read the #476 override gate uses
        — not a raw re-parse of the prose — so the header never disagrees
        with the gate's own decision about the same body ("one question,
        one answer")."""
        body = (
            "<!-- coord:review verdict=request-changes blocking=0 "
            "nonblocking=1 nits=0 assignment=rev4 -->\n"
            "\n"
            "## Blocking findings\n"
            "- This would have parsed as one blocking bullet without the marker\n"
        )
        _record_review_assignment("rev4", review_target="88")
        log_path = _make_log_with_review(tmp_path, "request-changes", body)
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev4", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        mock_review.assert_called_once()
        _, _, _, body_arg = mock_review.call_args.args
        assert body_arg.startswith(
            "<!-- coord:review verdict=request-changes blocking=0",
        )

    def test_review_header_carries_reuse_count(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """#4174: a posted review's header carries a `reuse=` count derived
        from `count_reuse_findings`, so `coord fleet stats` can track the
        reuse-check finding rate over time — the header isn't just
        `format_review_header`'s own default of omitting it."""
        body = (
            "## Blocking findings\n"
            "- This duplicates the existing helper at coord/review.py:42; "
            "reuse or extend it.\n"
        )
        _record_review_assignment("rev5", review_target="101")
        log_path = _make_log_with_review(tmp_path, "request-changes", body)
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev5", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        mock_review.assert_called_once()
        _, _, _, body_arg = mock_review.call_args.args
        header_line = body_arg.splitlines()[0]
        assert "reuse=1" in header_line

    def test_review_fallback_when_log_parse_fails(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """When the log has no structured output, a fallback completion comment is posted."""
        _record_review_assignment("rev3", review_target="55")
        log = tmp_path / "no_verdict.log"
        log.write_text("I read the diff. It looks fine.\n", encoding="utf-8")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev3", "done", log_path=str(log))],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert len(posted) == 1
        mock_review.assert_not_called()
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        assert "could not be extracted" in body
        assert "REVIEW_VERDICT" in body

    def test_size_triage_completion_posts_no_review_comment(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """#3971: `coord.decomposition_chat.dispatch_size_triage_review`
        dispatches a size-triage leg as `type="review"` only to reuse
        `coord.agent`'s read-only deny-list for that type — it is never a
        real code review and emits `SIZE_TRIAGE_VERDICT:`, not
        `REVIEW_VERDICT:`. Before this, that mismatch fell into the generic
        review-completion branch and posted a "Review assignment completed
        but findings could not be extracted" comment to the issue
        (quadraui#2304) — this pins that NEITHER `post_pr_review` nor a
        fallback `post_issue_comment` fires for a `review_target` this
        module recognises as a size-triage sentinel."""
        _record_review_assignment(
            "triage1", review_target="size-triage-99", issue_number=99,
        )
        log = tmp_path / "triage.log"
        log.write_text(
            "SIZE_TRIAGE_VERDICT: proceed\nEND_SIZE_TRIAGE\n", encoding="utf-8",
        )
        agent_status = {
            "active": [],
            "completed": [_agent_completed("triage1", "done", log_path=str(log))],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert len(posted) == 1
        mock_review.assert_not_called()
        mock_post.assert_not_called()
        assert "triage1" in state_mod.load_notified()

    def test_review_fallback_end_review_without_verdict_is_not_silent(
        self, coord_dir: Path, config: Config, tmp_path: Path, caplog
    ) -> None:
        """#1956: a reviewer that writes a full body + END_REVIEW but NEVER
        emits REVIEW_VERDICT: (quadraui#533's live shape — grepping the raw
        log found the string exactly once, inside the briefing template, not
        in any assistant message) must NOT fall back to the same generic
        "could not be extracted" message as a genuinely empty/crashed log.
        This is a distinct, more actionable signature: the verdict is very
        likely recoverable from the transcript.
        """
        import logging

        _record_review_assignment("rev5", review_target="88")
        log = tmp_path / "no_header.log"
        log.write_text(
            "## Review: PR #536\n\n"
            "I read the whole diff carefully.\n\n"
            "## Blocking findings\n\nNone.\n\n"
            "## Non-blocking concerns\n\nNone.\n\n"
            "## Nits\n\nNone.\n\n"
            "This looks good to merge.\n"
            "END_REVIEW\n",
            encoding="utf-8",
        )
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev5", "done", log_path=str(log))],
        }
        with caplog.at_level(logging.WARNING, logger="coord.notify"), \
             patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert len(posted) == 1
        mock_review.assert_not_called()
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        # Distinct from the generic "could not be extracted" message.
        assert "could not be extracted" not in body
        assert "1956" in body
        assert "coord report-result" in body
        assert "--verdict-source recovered" in body
        # Loud in the log too, not just on GitHub.
        assert any("1956" in r.message for r in caplog.records)
        assert any("END_REVIEW" in r.message for r in caplog.records)
        # The row still lands terminal (this fix does not invent a new
        # status) — but coord.gates (tested separately) now reports this
        # distinctly instead of identically to "not yet reviewed".
        board = state_mod.build_board()
        row = next(a for a in board.completed if a.assignment_id == "rev5")
        assert row.status == "done"
        assert row.review_verdict is None

    def test_review_fallback_when_no_log_path(
        self, coord_dir: Path, config: Config
    ) -> None:
        """When the agent entry has no log_path, a fallback completion comment is posted."""
        _record_review_assignment("rev4", review_target="33")
        agent_status = {
            "active": [],
            # No log_path in the entry
            "completed": [_agent_completed("rev4", "done", log_path=None)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert len(posted) == 1
        mock_review.assert_not_called()
        # Falls back to a completion comment
        mock_post.assert_called_once()

    def test_review_branch_target_posts_issue_comment(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """When review_target is a branch (no PR), findings are posted as an issue comment."""
        _record_review_assignment("rev5", review_target="issue-42-feature")
        log_path = _make_log_with_review(tmp_path, "approve", "Branch looks clean.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev5", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.notify.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert len(posted) == 1
        mock_review.assert_not_called()
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        assert "Branch looks clean." in body
        assert "Approved" in body

    def test_review_idempotent(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """Running notify twice for the same review only posts once."""
        _record_review_assignment("rev6", review_target="10")
        log_path = _make_log_with_review(tmp_path, "approve", "Clean.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev6", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)
            posted_again, _, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert posted_again == []
        assert mock_review.call_count == 1

    def test_review_fallback_to_issue_comment_when_pr_review_raises(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """When gh pr review raises (e.g. self-review rejected), findings are
        posted as an issue comment — never silently dropped."""
        _record_review_assignment("rev7", review_target="173")
        log_path = _make_log_with_review(tmp_path, "request-changes", "Bug at line 42.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev7", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch(
                 "coord.notify.github_ops.post_pr_review",
                 side_effect=RuntimeError("GraphQL: Can't request changes on your own pull request"),
             ) as mock_pr_review, \
             patch("coord.notify.github_ops.post_issue_comment") as mock_post:
            posted, _stuck, _attn, _stalled, _liveness, _phantom, _stuck_test = notify_mod.run(config)

        assert len(posted) == 1
        # PR review was attempted then failed.  #248: body carries the header.
        mock_pr_review.assert_called_once()
        _, _, verdict_arg, pr_body = mock_pr_review.call_args.args
        assert verdict_arg == "request-changes"
        assert pr_body.startswith("<!-- coord:review verdict=request-changes")
        assert "Bug at line 42." in pr_body
        # Findings posted to the issue as a comment instead.
        mock_post.assert_called_once()
        body = mock_post.call_args.args[2]
        assert "Bug at line 42." in body
        assert "Changes Requested" in body
        # The fallback issue comment also carries the header so coord/TUI
        # can surface the verdict without re-ingesting prose.
        assert "<!-- coord:review verdict=request-changes" in body
        # Fallback message should reference the PR number so the reader knows context.
        assert "173" in body

    def test_review_posted_at_set_on_success(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """review_posted_at is set on the assignment when findings are successfully posted."""
        _record_review_assignment("rev8", review_target="10")
        log_path = _make_log_with_review(tmp_path, "approve", "Looks good.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev8", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review"), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        # Assignment should have review_posted_at set
        from coord.state import build_board
        board = build_board()
        rev = next((a for a in board.completed if a.assignment_id == "rev8"), None)
        assert rev is not None
        assert rev.review_posted_at is not None

    def test_review_posted_at_not_set_on_fallback(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """review_posted_at stays None when only a fallback comment (no findings) is posted."""
        _record_review_assignment("rev9", review_target="20")
        log = tmp_path / "no_verdict.log"
        log.write_text("I looked at the diff. Seems fine.\n", encoding="utf-8")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev9", "done", log_path=str(log))],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review"), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.state import build_board
        board = build_board()
        rev = next((a for a in board.completed if a.assignment_id == "rev9"), None)
        assert rev is not None
        assert rev.review_posted_at is None


# ── Orphaned review findings ────────────────────────────────────────────────


class TestPostOrphanedReviewFindings:
    def test_posts_orphaned_review_findings(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """post_orphaned_review_findings posts findings when the agent has the log."""
        _record_review_assignment("orphan1", review_target="50")
        # Mark done in DB without going through notify (simulates manual mark or missed transition).
        state_mod.mark_notified.__module__  # ensure module loaded
        from coord.db import get_connection
        conn = get_connection()
        conn.execute("UPDATE assignments SET status='done', finished_at=1234.0 WHERE assignment_id='orphan1'")
        conn.commit()

        log_path = _make_log_with_review(tmp_path, "approve", "Orphaned LGTM.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan1", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.notify.github_ops.post_issue_comment"):
            posted = notify_mod.post_orphaned_review_findings(config)

        assert "orphan1" in posted
        # #248: header prefixed onto the orphan-path body as well.
        mock_review.assert_called_once()
        _, _, verdict_arg, body_arg = mock_review.call_args.args
        assert verdict_arg == "approve"
        assert body_arg.startswith("<!-- coord:review verdict=approve")
        assert "Orphaned LGTM." in body_arg

        # review_posted_at should now be set
        from coord.state import load_done_reviews_needing_post
        still_pending = load_done_reviews_needing_post()
        assert not any(r["assignment_id"] == "orphan1" for r in still_pending)

    def test_skips_when_agent_offline(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """post_orphaned_review_findings silently skips when agent is offline."""
        _record_review_assignment("orphan2", review_target="55")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute("UPDATE assignments SET status='done', finished_at=1234.0 WHERE assignment_id='orphan2'")
        conn.commit()

        with patch.object(notify_mod, "_agent_status", return_value=None):
            posted = notify_mod.post_orphaned_review_findings(config)

        assert posted == []
        from coord.state import load_done_reviews_needing_post
        still_pending = load_done_reviews_needing_post()
        assert any(r["assignment_id"] == "orphan2" for r in still_pending)

    def test_skips_when_no_structured_findings(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """post_orphaned_review_findings skips when log has no structured output."""
        _record_review_assignment("orphan3", review_target="60")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute("UPDATE assignments SET status='done', finished_at=1234.0 WHERE assignment_id='orphan3'")
        conn.commit()

        log = tmp_path / "no_verdict.log"
        log.write_text("Just looking at the diff.\n", encoding="utf-8")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan3", "done", log_path=str(log))],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review:
            posted = notify_mod.post_orphaned_review_findings(config)

        assert posted == []
        mock_review.assert_not_called()

    def test_idempotent_after_posting(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """post_orphaned_review_findings is idempotent — once review_posted_at is set, skips."""
        _record_review_assignment("orphan4", review_target="70")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute("UPDATE assignments SET status='done', finished_at=1234.0 WHERE assignment_id='orphan4'")
        conn.commit()

        log_path = _make_log_with_review(tmp_path, "approve", "Good.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan4", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.notify.github_ops.post_issue_comment"):
            notify_mod.post_orphaned_review_findings(config)
            posted_again = notify_mod.post_orphaned_review_findings(config)

        assert posted_again == []
        assert mock_review.call_count == 1

    def test_adds_notification_record_for_truly_orphaned(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """Assignments with no notification record get one added after orphan posting."""
        _record_review_assignment("orphan5", review_target="80")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute("UPDATE assignments SET status='done', finished_at=1234.0 WHERE assignment_id='orphan5'")
        conn.commit()

        # Confirm no notification record yet
        assert "orphan5" not in state_mod.load_notified()

        log_path = _make_log_with_review(tmp_path, "request-changes", "Has a bug.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan5", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review"), \
             patch("coord.notify.github_ops.post_issue_comment"):
            notify_mod.post_orphaned_review_findings(config)

        assert "orphan5" in state_mod.load_notified()

    def test_blank_repo_github_resolved_from_config(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """A row with a blank `repo_github` column (an older/migrated row)
        still posts — the repo is re-resolved from `coordinator.yml` via
        `repo_name`, instead of handing `gh` an empty `--repo`."""
        _record_review_assignment("orphan7", review_target="91", repo_github="")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=1234.0, "
            "repo_github=NULL WHERE assignment_id='orphan7'"
        )
        conn.commit()

        log_path = _make_log_with_review(tmp_path, "approve", "Fine.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan7", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review:
            posted = notify_mod.post_orphaned_review_findings(config)

        assert "orphan7" in posted
        mock_review.assert_called_once()
        repo_arg = mock_review.call_args.args[0]
        assert repo_arg == "acme/api"  # resolved from config's `api` repo, not left blank

    def test_blank_repo_github_and_unknown_repo_name_skips(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """When neither the stored `repo_github` nor a config lookup by
        `repo_name` can resolve a repo, skip (never post with an empty
        `--repo`) and release the post claim so a later retry isn't
        permanently blocked."""
        _record_review_assignment("orphan8", review_target="92", repo_github="")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=1234.0, "
            "repo_github=NULL, repo_name='no-such-repo' WHERE assignment_id='orphan8'"
        )
        conn.commit()

        log_path = _make_log_with_review(tmp_path, "approve", "Fine.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan8", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.notify.github_ops.post_issue_comment") as mock_comment:
            posted = notify_mod.post_orphaned_review_findings(config)

        assert posted == []
        mock_review.assert_not_called()
        mock_comment.assert_not_called()

        # Claim was released, not left stuck — a later pass can retry.
        from coord.state import claim_review_post, release_review_post_claim
        assert claim_review_post("orphan8")
        release_review_post_claim("orphan8")

    def test_run_calls_orphaned_posting(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """notify.run() also invokes orphaned-findings posting, not just direct transitions."""
        _record_review_assignment("orphan6", review_target="90")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute("UPDATE assignments SET status='done', finished_at=1234.0 WHERE assignment_id='orphan6'")
        conn.commit()

        log_path = _make_log_with_review(tmp_path, "approve", "All clear.")
        # Agent says nothing new (no direct transitions for orphan6)
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan6", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        # Findings should have been posted via the orphaned path inside run()
        # #248: header is prefixed; preserve original prose.
        mock_review.assert_called_once()
        _, _, verdict_arg, body_arg = mock_review.call_args.args
        assert verdict_arg == "approve"
        assert body_arg.startswith("<!-- coord:review verdict=approve")
        assert "All clear." in body_arg


class TestSweepMissingReviewCost:
    """#4140: ``sweep_missing_review_cost`` — the automatic counterpart to
    ``coord backfill-review-cost``, so a terminal review row with no cost
    ever captured (never reached status='done', so the orphaned-findings
    sweep's filter never saw it; or did, but the log had nothing to capture
    at that moment) gets recovered on `coord notify`'s own cadence, not only
    on operator demand."""

    def _record_review(self, assignment_id: str, *, status: str = "failed") -> None:
        from coord.models import Assignment
        from coord.state import get_connection, record_dispatched_assignment

        assignment = Assignment(
            assignment_id=assignment_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title="[review] Fix the thing",
            briefing="review briefing",
            type="review",
            review_target="99",
            dispatched_at=1000.0,
        )
        record_dispatched_assignment(assignment=assignment, repo_github="acme/api")
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status=?, finished_at=1234.0 WHERE assignment_id=?",
            (status, assignment_id),
        )
        conn.commit()

    def test_recovers_cost_for_a_review_that_never_reached_done(
        self, coord_dir: Path, config: Config, tmp_path: Path, monkeypatch,
    ) -> None:
        """A review that failed/was cancelled (never status='done') is
        outside `post_orphaned_review_findings`'s own candidate filter —
        this sweep is the only thing that ever revisits its cost."""
        import json

        self._record_review("sw1", status="failed")
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        monkeypatch.setattr("coord.usage.LOGS_DIR", logs_dir)
        (logs_dir / "sw1.log").write_text(
            json.dumps({
                "type": "result", "subtype": "success", "result": "done",
                "total_cost_usd": 1.75, "num_turns": 2, "duration_ms": 4321,
                "session_id": "s", "input_tokens": 5, "output_tokens": 7,
            }) + "\n",
            encoding="utf-8",
        )

        captured = notify_mod.sweep_missing_review_cost(config)

        assert captured == ["sw1"]
        from coord.state import get_connection
        row = get_connection().execute(
            "SELECT cost_usd FROM assignments WHERE assignment_id='sw1'"
        ).fetchone()
        assert row["cost_usd"] == 1.75

    def test_row_already_costed_is_not_a_candidate(
        self, coord_dir: Path, config: Config,
    ) -> None:
        self._record_review("sw2", status="done")
        from coord.state import get_connection
        conn = get_connection()
        conn.execute("UPDATE assignments SET cost_usd=3.0 WHERE assignment_id='sw2'")
        conn.commit()

        captured = notify_mod.sweep_missing_review_cost(config)

        assert captured == []

    def test_log_unavailable_is_best_effort_and_non_fatal(
        self, coord_dir: Path, config: Config, tmp_path: Path, monkeypatch,
    ) -> None:
        """A row whose log is gone (no local file, agent unreachable) stays
        a candidate for the next pass rather than raising."""
        self._record_review("sw3", status="failed")
        monkeypatch.setattr("coord.usage.LOGS_DIR", tmp_path / "no-such-logs-dir")

        captured = notify_mod.sweep_missing_review_cost(config)

        assert captured == []

    def test_run_invokes_the_sweep(
        self, coord_dir: Path, config: Config, tmp_path: Path, monkeypatch,
    ) -> None:
        """`notify.run()` calls the sweep automatically, not just on
        operator demand."""
        calls: list[Config] = []
        monkeypatch.setattr(
            notify_mod, "sweep_missing_review_cost",
            lambda cfg: calls.append(cfg) or [],
        )
        with patch.object(notify_mod, "_agent_status", return_value={"active": [], "completed": []}):
            notify_mod.run(config)

        assert calls == [config]


class TestReviewPostClaimRace:
    """#2468: the identical "Review Complete" comment posted twice, 4 seconds
    apart, on #2288's round-4 review. `_try_parse_and_post_review` (the live
    completion path) and `post_orphaned_review_findings` (the orphan sweep)
    both query "done review, `review_posted_at IS NULL`" and only set
    `review_posted_at` AFTER posting — a classic check-then-act gap when two
    coordinator passes race each other. These tests simulate the race by
    having one caller win `claim_review_post` out-of-band (standing in for a
    concurrent process) immediately before the other caller runs, and assert
    the loser never posts."""

    def test_orphan_sweep_skips_when_live_path_already_claimed(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """Live-path's claim wins first (simulating `_try_parse_and_post_
        review` mid-flight on another process, `review_posted_at` not yet
        set) — the orphan sweep must see the row as a candidate
        (`review_posted_at IS NULL`) but skip posting rather than writing a
        second, byte-identical comment."""
        _record_review_assignment("orphan-race1", review_target="50")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=1234.0 "
            "WHERE assignment_id='orphan-race1'"
        )
        conn.commit()

        # Simulates the live completion path having already won the claim
        # on a concurrent process, before this sweep runs.
        assert state_mod.claim_review_post("orphan-race1") is True

        log_path = _make_log_with_review(tmp_path, "request-changes", "Blocking finding.")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan-race1", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.notify.github_ops.post_issue_comment") as mock_comment:
            posted = notify_mod.post_orphaned_review_findings(config)

        assert posted == []
        mock_review.assert_not_called()
        mock_comment.assert_not_called()

    def test_live_path_treats_lost_claim_as_handled_not_a_parse_failure(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """Orphan sweep's claim wins first (simulating a concurrent
        `post_orphaned_review_findings` pass) — `_try_parse_and_post_review`
        must return True (handled elsewhere) rather than False, which the
        caller in `post_transition` would read as a parse failure and post
        yet another, differently-worded fallback comment."""
        _record_review_assignment("rev-race2", review_target="99")
        log_path = _make_log_with_review(tmp_path, "request-changes", "Blocking finding.")

        # Simulates a concurrent orphan-sweep pass having already won the
        # claim for this same assignment.
        assert state_mod.claim_review_post("rev-race2") is True

        transition = notify_mod.Transition(
            assignment_id="rev-race2",
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            event="completion",
            exit_code=0,
        )
        record = {"review_target": "99", "repo_github": "acme/api"}
        entry = {"log_path": log_path}
        with patch("coord.notify.github_ops.post_pr_review") as mock_review, \
             patch("coord.notify.github_ops.post_issue_comment") as mock_comment:
            result = notify_mod._try_parse_and_post_review(
                transition, record, entry, 1.0,
            )

        assert result is True
        mock_review.assert_not_called()
        mock_comment.assert_not_called()

    def test_duplicate_direct_calls_post_exactly_once(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """Two back-to-back calls to `_try_parse_and_post_review` for the
        SAME assignment — standing in for two coordinator passes racing each
        other on the live completion path itself — must post exactly once."""
        _record_review_assignment("rev-race3", review_target="101")
        log_path = _make_log_with_review(tmp_path, "approve", "LGTM.")

        transition = notify_mod.Transition(
            assignment_id="rev-race3",
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            event="completion",
            exit_code=0,
        )
        record = {"review_target": "101", "repo_github": "acme/api"}
        entry = {"log_path": log_path}
        with patch("coord.notify.github_ops.post_pr_review") as mock_review:
            first = notify_mod._try_parse_and_post_review(
                transition, record, entry, 1.0,
            )
            second = notify_mod._try_parse_and_post_review(
                transition, record, entry, 1.0,
            )

        assert first is True
        assert second is True  # loser: treated as handled, not re-posted
        mock_review.assert_called_once()

    # ── #2476: cost/token capture on the orphaned-findings path ────────────
    #
    # Root cause: `post_orphaned_review_findings` (run_drain's step 4, which
    # runs on EVERY ~60s drain tick, not just as manual cleanup) is where the
    # large majority of review completions actually get their GitHub comment
    # posted — the direct `detect_transitions` → `post_transition` path
    # (which DOES call `_capture_cost`) frequently misses the window. Until
    # now `post_orphaned_review_findings` recovered the verdict from the
    # SAME log but never captured cost/tokens — and once the row is marked
    # `notified`/`review_posted_at`, nothing else ever revisits it, so
    # `cost_usd` stayed NULL forever. These tests exercise the row shape
    # this bug actually produces: a review already `status='done'` (the
    # "finalizing"-tick promotion already happened) with `review_posted_at
    # IS NULL` — exactly what `load_done_reviews_needing_post` selects.

    def test_captures_cost_for_orphaned_review(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """A review recovered via the orphaned-findings path still ends up
        with cost_usd/tokens populated, at the same reliability as the
        direct post_transition path (#2476)."""
        _record_review_assignment("orphan-cost1", review_target="91")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=1234.0 "
            "WHERE assignment_id='orphan-cost1'"
        )
        conn.commit()

        log_path = _make_log_with_review_and_cost(
            tmp_path, "approve", "Orphaned + costed.", 1.23,
            input_tokens=100, output_tokens=50,
        )
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan-cost1", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review"), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            posted = notify_mod.post_orphaned_review_findings(config)

        assert "orphan-cost1" in posted

        row = get_connection().execute(
            "SELECT cost_usd, input_tokens, output_tokens "
            "FROM assignments WHERE assignment_id='orphan-cost1'"
        ).fetchone()
        assert row is not None
        assert row["cost_usd"] == 1.23
        assert row["input_tokens"] == 100
        assert row["output_tokens"] == 50

    def test_captures_cost_even_when_findings_unparseable(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """Cost/token capture on the orphaned path is independent of whether
        the review verdict itself can be parsed — a row whose body can't be
        recovered should still have its cost recovered from the same log."""
        _record_review_assignment("orphan-cost2", review_target="92")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=1234.0 "
            "WHERE assignment_id='orphan-cost2'"
        )
        conn.commit()

        log_path = _make_log_with_cost(tmp_path, 0.42)
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan-cost2", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review") as mock_review:
            posted = notify_mod.post_orphaned_review_findings(config)

        # No structured findings in this log → nothing posted...
        assert posted == []
        mock_review.assert_not_called()

        # ...but cost was still captured from the same log.
        row = get_connection().execute(
            "SELECT cost_usd FROM assignments WHERE assignment_id='orphan-cost2'"
        ).fetchone()
        assert row is not None
        assert row["cost_usd"] == 0.42

    def test_captures_cost_via_full_notify_run(
        self, coord_dir: Path, config: Config, tmp_path: Path
    ) -> None:
        """End-to-end: `notify.run()` (the entry point the daemon's drain
        tick and `coord notify` both actually call) reaches cost capture via
        its internal call to `post_orphaned_review_findings`, exactly the
        same as it does for a `work` completion through `post_transition`
        (see `TestCostCapture` above) — mirrors #2476's acceptance bar of
        matching `work`/`smoke`/`conflict-fix`'s reliability."""
        _record_review_assignment("orphan-cost3", review_target="93")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=1234.0 "
            "WHERE assignment_id='orphan-cost3'"
        )
        conn.commit()

        log_path = _make_log_with_review_and_cost(
            tmp_path, "approve", "Looks fine.", 3.14, input_tokens=42, output_tokens=7,
        )
        agent_status = {
            "active": [],
            "completed": [_agent_completed("orphan-cost3", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.notify.github_ops.post_pr_review"), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        row = get_connection().execute(
            "SELECT cost_usd, input_tokens, output_tokens, review_posted_at "
            "FROM assignments WHERE assignment_id='orphan-cost3'"
        ).fetchone()
        assert row is not None
        assert row["review_posted_at"] is not None  # verdict was posted too
        assert row["cost_usd"] == 3.14
        assert row["input_tokens"] == 42
        assert row["output_tokens"] == 7

    def test_load_done_reviews_needing_post_filters_by_repo(
        self, coord_dir: Path, config: Config
    ) -> None:
        """load_done_reviews_needing_post respects the optional repo_name filter."""
        _record_review_assignment("rp1", review_target="1", repo_github="acme/api")
        _record_review_assignment(
            "rp2", review_target="2",
            repo_github="acme/other",
            issue_number=43,
        )
        # Override repo_name for rp2
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET repo_name='other', repo_github='acme/other', "
            "status='done', finished_at=1234.0 WHERE assignment_id='rp2'"
        )
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=1234.0 WHERE assignment_id='rp1'"
        )
        conn.commit()

        from coord.state import load_done_reviews_needing_post
        api_only = load_done_reviews_needing_post(repo_name="api")
        all_repos = load_done_reviews_needing_post()

        assert all(r["assignment_id"] == "rp1" for r in api_only)
        assert len(all_repos) == 2


# ── #208: cost capture on completion ────────────────────────────────────────


def _make_log_with_cost(
    tmp_path: Path,
    cost: float,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> str:
    """Write a minimal stream-json log whose final `result` event carries
    *cost* and optional token counts.  Mirrors the format
    `claude -p --output-format stream-json` emits — coord.usage.parse_usage_from_log
    knows how to pick out the `total_cost_usd` and token fields.
    """
    log = tmp_path / "cost.log"
    # Header line is non-JSON (coord.worker_events.is_stream_json starts
    # reading from the first `{` line, so a comment is fine).  The result
    # event is the canonical place workers report final usage.
    import json
    payload: dict = {
        "type": "result",
        "subtype": "success",
        "result": "done",
        "total_cost_usd": cost,
        "num_turns": 3,
        "duration_ms": 12345,
        "session_id": "test-session",
    }
    if input_tokens or output_tokens or cache_creation_tokens or cache_read_tokens:
        payload["input_tokens"] = input_tokens
        payload["output_tokens"] = output_tokens
        payload["cache_creation_tokens"] = cache_creation_tokens
        payload["cache_read_tokens"] = cache_read_tokens
    log.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return str(log)


class TestCostCapture:
    def test_cost_persists_to_assignment_row(
        self, coord_dir: Path, config: Config, tmp_path: Path,
    ) -> None:
        """When a worker completes and its log carries `total_cost_usd`,
        the value lands in assignments.cost_usd alongside the standard
        completion notify path."""
        _record("cost1")
        log_path = _make_log_with_cost(tmp_path, 0.34)
        agent_status = {
            "active": [],
            "completed": [_agent_completed("cost1", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT cost_usd FROM assignments WHERE assignment_id='cost1'"
        ).fetchone()
        assert row is not None
        assert row["cost_usd"] == 0.34

    def test_no_cost_when_log_lacks_field(
        self, coord_dir: Path, config: Config, tmp_path: Path,
    ) -> None:
        """When the log has no usable cost data, cost_usd stays NULL —
        the notify path still completes normally."""
        _record("cost2")
        log = tmp_path / "no-cost.log"
        log.write_text("not a stream-json log\n", encoding="utf-8")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("cost2", "done", log_path=str(log))],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT cost_usd FROM assignments WHERE assignment_id='cost2'"
        ).fetchone()
        assert row is not None
        assert row["cost_usd"] is None

    def test_cost_falls_back_to_agent_status_total(
        self, coord_dir: Path, config: Config, tmp_path: Path,
    ) -> None:
        """When the local log is unavailable (worker ran on a remote
        agent and the coordinator can't reach the log file), the
        coordinator falls back to the live cost the agent reported in
        its status entry."""
        _record("cost3")
        # log_path points to a file that doesn't exist on this machine;
        # the agent status carries the live value.
        agent_status = {
            "active": [],
            "completed": [_agent_completed(
                "cost3", "done",
                log_path="/var/log/does-not-exist.log",
                total_cost_usd=1.50,
            )],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT cost_usd FROM assignments WHERE assignment_id='cost3'"
        ).fetchone()
        assert row is not None
        assert row["cost_usd"] == 1.50

    def test_tokens_persist_to_assignment_row(
        self, coord_dir: Path, config: Config, tmp_path: Path,
    ) -> None:
        """When a worker log carries token counts, they land in the four
        token columns alongside cost_usd on the same assignment row."""
        _record("cost4")
        log_path = _make_log_with_cost(
            tmp_path, 0.55,
            input_tokens=1000, output_tokens=200,
            cache_creation_tokens=50, cache_read_tokens=300,
        )
        agent_status = {
            "active": [],
            "completed": [_agent_completed("cost4", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT cost_usd, input_tokens, output_tokens, "
            "cache_creation_tokens, cache_read_tokens "
            "FROM assignments WHERE assignment_id='cost4'"
        ).fetchone()
        assert row is not None
        assert row["cost_usd"] == 0.55
        assert row["input_tokens"] == 1000
        assert row["output_tokens"] == 200
        assert row["cache_creation_tokens"] == 50
        assert row["cache_read_tokens"] == 300

    def test_tokens_fall_back_to_agent_status_entry(
        self, coord_dir: Path, config: Config,
    ) -> None:
        """#667: when the local log is unavailable (worker ran on a remote
        machine), token counts embedded in the agent /status completed entry
        are persisted instead.  The log_path points to a file that doesn't
        exist on this coordinator machine."""
        _record("cost5")
        agent_status = {
            "active": [],
            "completed": [_agent_completed(
                "cost5", "done",
                log_path="/var/log/remote-does-not-exist.log",
                total_cost_usd=0.75,
                input_tokens=2000,
                output_tokens=400,
                cache_creation_tokens=100,
                cache_read_tokens=600,
            )],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT cost_usd, input_tokens, output_tokens, "
            "cache_creation_tokens, cache_read_tokens "
            "FROM assignments WHERE assignment_id='cost5'"
        ).fetchone()
        assert row is not None
        assert row["cost_usd"] == 0.75
        assert row["input_tokens"] == 2000
        assert row["output_tokens"] == 400
        assert row["cache_creation_tokens"] == 100
        assert row["cache_read_tokens"] == 600


class TestWorkflowPhaseCapture:
    """#4234 fix round: a workflow-mode leg's phase records / fallback
    reason are carried on the agent's `/status` entry (`workflow_phases`/
    `mode_degraded_reason`) — exactly like `claude_session_id` — and
    persisted to the board DB from the COORDINATOR process, never written
    by the agent itself."""

    def test_phases_and_mode_persist_to_assignment_row(
        self, coord_dir: Path, config: Config,
    ) -> None:
        _record("wf1")
        agent_status = {
            "active": [],
            "completed": [_agent_completed(
                "wf1", "advisory",
                workflow_phases=[
                    {"type": "implement", "cost_usd": 0.1, "duration_seconds": 1.0, "verdict": None},
                    {"type": "review", "cost_usd": 0.2, "duration_seconds": 2.0, "verdict": "approve"},
                ],
            )],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT phases_json, mode, mode_degraded_reason "
            "FROM assignments WHERE assignment_id='wf1'"
        ).fetchone()
        assert row is not None
        phases = json.loads(row["phases_json"])
        assert [p["type"] for p in phases] == ["implement", "review"]
        assert phases[1]["verdict"] == "approve"
        assert row["mode"] == "workflow"
        assert row["mode_degraded_reason"] is None

    def test_degraded_reason_persists_to_assignment_row(
        self, coord_dir: Path, config: Config,
    ) -> None:
        _record("wf2")
        agent_status = {
            "active": [],
            "completed": [_agent_completed(
                "wf2", "done",
                mode_degraded_reason="implement phase dispatch failed: no capable machine",
            )],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT mode, mode_degraded_reason FROM assignments WHERE assignment_id='wf2'"
        ).fetchone()
        assert row is not None
        assert row["mode"] == "workflow-degraded"
        assert row["mode_degraded_reason"] == "implement phase dispatch failed: no capable machine"

    def test_absent_workflow_fields_leave_row_untouched(
        self, coord_dir: Path, config: Config,
    ) -> None:
        """An ordinary (non-workflow) leg's `/status` entry carries neither
        field — the capture must be a true no-op, never raise or write a
        row for a leg that never ran any phase."""
        _record("wf3")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("wf3", "done")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT mode, mode_degraded_reason, phases_json "
            "FROM assignments WHERE assignment_id='wf3'"
        ).fetchone()
        assert row is not None
        assert row["mode"] == "single"
        assert row["mode_degraded_reason"] is None


# ── #3314: claude_session_id retry sweep ──────────────────────────────────────


class TestClaudeSessionIdMissingQuery:
    """Unit tests for the state.py query backing the #3314 retry sweep."""

    def test_finds_terminal_row_with_null_session_id(
        self, coord_dir: Path, config: Config,
    ) -> None:
        _record("miss1")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=? "
            "WHERE assignment_id='miss1'",
            (time.time(),),
        )
        conn.commit()

        pending = state_mod.list_assignments_missing_claude_session_id(
            max_age_seconds=3600,
        )
        assert [p["assignment_id"] for p in pending] == ["miss1"]
        assert pending[0]["machine_name"] == "laptop"

    def test_excludes_rows_that_already_have_a_session_id(
        self, coord_dir: Path, config: Config,
    ) -> None:
        _record("have1")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=?, "
            "claude_session_id='sess-1' WHERE assignment_id='have1'",
            (time.time(),),
        )
        conn.commit()

        assert state_mod.list_assignments_missing_claude_session_id(
            max_age_seconds=3600,
        ) == []

    def test_excludes_rows_older_than_the_retry_window(
        self, coord_dir: Path, config: Config,
    ) -> None:
        _record("old1")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=? "
            "WHERE assignment_id='old1'",
            (time.time() - 7200,),
        )
        conn.commit()

        assert state_mod.list_assignments_missing_claude_session_id(
            max_age_seconds=3600,
        ) == []

    def test_excludes_rows_still_running(
        self, coord_dir: Path, config: Config,
    ) -> None:
        # `_record` leaves status at its 'running' default — never
        # transitioned, so it must never be a retry candidate.
        _record("running1")
        assert state_mod.list_assignments_missing_claude_session_id(
            max_age_seconds=3600,
        ) == []

    def test_includes_every_terminal_status_mark_notified_writes(
        self, coord_dir: Path, config: Config,
    ) -> None:
        """Mirrors the exact status literals `_mark_notified_local` writes
        (see that function) — a status this query doesn't recognize would
        silently drop that whole class of row from ever being retried."""
        from coord.db import get_connection
        conn = get_connection()
        for i, status in enumerate(
            (
                "done", "failed", "advisory", "refused_policy",
                "refused_premise", "needs_decomposition",
            ),
        ):
            aid = f"term{i}"
            _record(aid)
            conn.execute(
                "UPDATE assignments SET status=?, finished_at=? WHERE assignment_id=?",
                (status, time.time(), aid),
            )
        conn.commit()

        pending_ids = {
            p["assignment_id"]
            for p in state_mod.list_assignments_missing_claude_session_id(
                max_age_seconds=3600,
            )
        }
        assert pending_ids == {
            "term0", "term1", "term2", "term3", "term4", "term5",
        }


class TestClaudeSessionIdRetrySweep:
    """#3314: `_capture_claude_session_id` gets exactly one look at the
    agent's status entry, at the instant `detect_transitions` first sees a
    completion — after that the assignment is marked notified and never
    polled for this purpose again. `retry_pending_claude_session_id_captures`
    is the coordinator-side recovery: give a still-missing row another
    look at the agent's live `/status`, exactly like `coord chat-continue`'s
    own fallback in `coord/commands/dispatch.py`."""

    def test_captures_session_id_now_present_on_agent(
        self, coord_dir: Path, config: Config,
    ) -> None:
        _record("race1")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=? "
            "WHERE assignment_id='race1'",
            (time.time(),),
        )
        conn.commit()

        agent_status = {
            "active": [],
            "completed": [
                _agent_completed("race1", "done", claude_session_id="sess-race-1"),
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status):
            captured = notify_mod.retry_pending_claude_session_id_captures(config)

        assert captured == ["race1"]
        row = get_connection().execute(
            "SELECT claude_session_id FROM assignments WHERE assignment_id='race1'"
        ).fetchone()
        assert row["claude_session_id"] == "sess-race-1"

    def test_no_op_when_agent_still_has_no_session_id(
        self, coord_dir: Path, config: Config,
    ) -> None:
        _record("race2")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=? "
            "WHERE assignment_id='race2'",
            (time.time(),),
        )
        conn.commit()

        agent_status = {"active": [], "completed": [_agent_completed("race2", "done")]}
        with patch.object(notify_mod, "_agent_status", return_value=agent_status):
            captured = notify_mod.retry_pending_claude_session_id_captures(config)

        assert captured == []
        row = get_connection().execute(
            "SELECT claude_session_id FROM assignments WHERE assignment_id='race2'"
        ).fetchone()
        assert row["claude_session_id"] is None

    def test_offline_machine_is_skipped_without_error(
        self, coord_dir: Path, config: Config,
    ) -> None:
        _record("race3")
        from coord.db import get_connection
        conn = get_connection()
        conn.execute(
            "UPDATE assignments SET status='done', finished_at=? "
            "WHERE assignment_id='race3'",
            (time.time(),),
        )
        conn.commit()

        with patch.object(notify_mod, "_agent_status", return_value=None):
            captured = notify_mod.retry_pending_claude_session_id_captures(config)
        assert captured == []

    def test_no_pending_rows_short_circuits_without_polling_agents(
        self, coord_dir: Path, config: Config,
    ) -> None:
        with patch.object(notify_mod, "_agent_status") as mock_status:
            captured = notify_mod.retry_pending_claude_session_id_captures(config)
        assert captured == []
        mock_status.assert_not_called()

    def test_wired_into_full_run_recovers_a_missed_capture(
        self, coord_dir: Path, config: Config,
    ) -> None:
        """End-to-end reproduction of #3314's actual race: pass 1 detects
        the completion and posts it while the agent's entry still has no
        claude_session_id (the DB row is left NULL, exactly as the bug
        report describes); pass 2's agent poll now reports it, and the
        retry sweep folded into `notify.run()` must capture it — without
        re-posting the already-notified completion comment."""
        _record("race4")
        agent_status_first = {
            "active": [], "completed": [_agent_completed("race4", "done")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status_first), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT claude_session_id, status FROM assignments WHERE assignment_id='race4'"
        ).fetchone()
        assert row["status"] == "done"
        assert row["claude_session_id"] is None

        agent_status_second = {
            "active": [],
            "completed": [
                _agent_completed("race4", "done", claude_session_id="sess-race-4"),
            ],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status_second), \
             patch("coord.dispatch.github_ops.post_issue_comment") as mock_post:
            notify_mod.run(config)

        mock_post.assert_not_called()
        row2 = get_connection().execute(
            "SELECT claude_session_id FROM assignments WHERE assignment_id='race4'"
        ).fetchone()
        assert row2["claude_session_id"] == "sess-race-4"


# ── #252: smoke-test list capture on completion ──────────────────────────────


def _make_log_with_smoke_tests(tmp_path: Path, tests: list[str]) -> str:
    """Write a plain-text log carrying a SMOKE_TESTS block."""
    log = tmp_path / "smoke.log"
    bullets = "\n".join(f"- {t}" for t in tests)
    log.write_text(
        "STATUS: built\n"
        "STATUS: tests passing\n"
        f"SMOKE_TESTS:\n{bullets}\nEND_SMOKE_TESTS\n",
        encoding="utf-8",
    )
    return str(log)


class TestSmokeTestsCapture:
    def test_list_persists_to_assignment_row(
        self, coord_dir: Path, config: Config, tmp_path: Path,
    ) -> None:
        """A SMOKE_TESTS block in the log → JSON list in the row."""
        _record("sm-cap1")
        log_path = _make_log_with_smoke_tests(
            tmp_path,
            ["GTK build — cargo test --features gtk — passes",
             "Theme switch — set_theme(dark)/light — render reflects both"],
        )
        agent_status = {
            "active": [],
            "completed": [_agent_completed("sm-cap1", "done", log_path=log_path)],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        import json as _json
        row = get_connection().execute(
            "SELECT smoke_tests FROM assignments WHERE assignment_id='sm-cap1'"
        ).fetchone()
        assert row is not None
        tests = _json.loads(row["smoke_tests"])
        assert len(tests) == 2
        assert "GTK build" in tests[0]
        assert "Theme switch" in tests[1]

    def test_missing_block_leaves_null(
        self, coord_dir: Path, config: Config, tmp_path: Path,
    ) -> None:
        """No SMOKE_TESTS block → smoke_tests stays NULL (graceful
        degradation for the TUI placeholder)."""
        _record("sm-cap2")
        log = tmp_path / "no-smoke.log"
        log.write_text("STATUS: built\nSTATUS: done\n", encoding="utf-8")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("sm-cap2", "done", log_path=str(log))],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        row = get_connection().execute(
            "SELECT smoke_tests FROM assignments WHERE assignment_id='sm-cap2'"
        ).fetchone()
        assert row is not None
        assert row["smoke_tests"] is None

    def test_internal_form_persists_as_empty_list(
        self, coord_dir: Path, config: Config, tmp_path: Path,
    ) -> None:
        """Explicit "(none — change is internal)" → JSON "[]" so the
        TUI shows "change is internal" rather than the inspect-the-diff
        placeholder."""
        _record("sm-cap3")
        log = tmp_path / "internal.log"
        log.write_text(
            "SMOKE_TESTS: (none — change is internal)\n"
            "END_SMOKE_TESTS\n",
            encoding="utf-8",
        )
        agent_status = {
            "active": [],
            "completed": [_agent_completed("sm-cap3", "done", log_path=str(log))],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"):
            notify_mod.run(config)

        from coord.db import get_connection
        import json as _json
        row = get_connection().execute(
            "SELECT smoke_tests FROM assignments WHERE assignment_id='sm-cap3'"
        ).fetchone()
        assert row is not None
        assert _json.loads(row["smoke_tests"]) == []


# ── #465: review dispatch fires without a smoke verdict ──────────────────────


class TestDispatchBoardPendingReviewsNoSmokeGate:
    """#465: _dispatch_board_pending_reviews must fire review dispatch even when
    test_state is None or 'failed' — the smoke gate was moved to coord merge."""

    @staticmethod
    def _config_with_test_gate() -> Config:
        """Config whose pipeline.default_gates includes 'test' — formerly
        blocked review dispatch; must now be irrelevant to review."""
        cfg = Config(
            repos=[Repo(name="api", github="acme/api")],
            machines=[Machine(name="laptop", host="laptop.tailnet", repos=["api"])],
        )
        # default_gates includes "test" by default (#520 reordered to review-first) — be explicit.
        cfg.pipeline.default_gates = ["review", "test", "merge"]
        return cfg

    @staticmethod
    def _done_work(aid: str, *, test_state: str | None) -> "Assignment":
        from coord.models import Assignment
        return Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=11, issue_title="t",
            assignment_id=aid, type="work",
            status="done", review_state="pending",
            test_state=test_state,
        )

    def test_review_dispatches_without_test_state(
        self, coord_dir: Path
    ) -> None:
        """review fires when test_state is None (no smoke verdict yet)."""
        from coord.models import Board
        from coord import state as state_mod

        work = self._done_work("no-smoke-work", test_state=None)
        state_mod.save_board(Board(completed=[work]))

        cfg = self._config_with_test_gate()

        dispatch_calls: list[str] = []

        def _fake_dispatch(completed, board, config, **kwargs):
            dispatch_calls.append(completed.assignment_id)
            return None

        with patch("coord.review.dispatch_review", _fake_dispatch):
            notify_mod._dispatch_board_pending_reviews(cfg)

        assert "no-smoke-work" in dispatch_calls, (
            "_dispatch_board_pending_reviews must call dispatch_review even "
            "when test_state is NULL (#465: smoke gate moved to merge)"
        )

    def test_review_dispatches_when_smoke_failed(
        self, coord_dir: Path
    ) -> None:
        """review fires even when test_state is 'failed'."""
        from coord.models import Board
        from coord import state as state_mod

        work = self._done_work("failed-smoke-work", test_state="failed")
        state_mod.save_board(Board(completed=[work]))

        cfg = self._config_with_test_gate()

        dispatch_calls: list[str] = []

        def _fake_dispatch(completed, board, config, **kwargs):
            dispatch_calls.append(completed.assignment_id)
            return None

        with patch("coord.review.dispatch_review", _fake_dispatch):
            notify_mod._dispatch_board_pending_reviews(cfg)

        assert "failed-smoke-work" in dispatch_calls, (
            "_dispatch_board_pending_reviews must call dispatch_review even "
            "when test_state='failed' (#465)"
        )


class TestDispatchBoardPendingSmoke:
    """#1426: `_dispatch_board_pending_smoke` must call `dispatch_smoke` for a
    completed work row with no test verdict yet. Before this, the ONLY
    caller of `dispatch_smoke` was `reconcile()`'s per-item loop over that
    pass's newly-done rows, and the ONLY sanctioned caller of `reconcile()`
    is the human-invoked `coord resume` — so a thin-client setup driven
    purely by `coord-notify.timer` never dispatched the Test stage at all,
    the gap `scripts/drive-issue.sh` had to paper over with a local
    `coord-test-runner.sh` subprocess (#1395)."""

    @staticmethod
    def _config() -> Config:
        from coord.config import SmokeTestsConfig

        cfg = Config(
            repos=[Repo(name="api", github="acme/api", test_command="make test")],
            machines=[Machine(name="laptop", host="laptop.tailnet", repos=["api"])],
        )
        cfg.smoke_tests = SmokeTestsConfig(auto_queue=True)
        return cfg

    def test_dispatches_smoke_for_untested_completed_work(
        self, coord_dir: Path
    ) -> None:
        from coord.models import Assignment, Board

        work = Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=11, issue_title="t",
            assignment_id="untested-work", type="work",
            status="done", branch="issue-11-fix",
        )
        state_mod.save_board(Board(completed=[work]))

        dispatch_calls: list[str] = []

        def _fake_dispatch(completed, board, config, **kwargs):
            dispatch_calls.append(completed.assignment_id)
            return []

        # #3182: `dispatch_pending_smoke` (called by `_dispatch_board_pending_
        # smoke`) now calls the full-list `_dispatch_smoke_legs` rather than
        # the compat-wrapping `dispatch_smoke` — patch the seam it actually
        # calls.
        with patch("coord.smoke._dispatch_smoke_legs", _fake_dispatch), \
             patch("coord.state.get_issue_test_mode", return_value=None):
            notify_mod._dispatch_board_pending_smoke(self._config())

        assert "untested-work" in dispatch_calls, (
            "_dispatch_board_pending_smoke must call the smoke dispatcher "
            "for a completed work row with no test verdict (#1426)"
        )

    def test_skips_when_auto_queue_off(self, coord_dir: Path) -> None:
        from dataclasses import replace as _replace

        from coord.models import Assignment, Board

        work = Assignment(
            machine_name="laptop", repo_name="api",
            issue_number=12, issue_title="t",
            assignment_id="off-work", type="work",
            status="done", branch="issue-12-fix",
        )
        state_mod.save_board(Board(completed=[work]))

        cfg = self._config()
        cfg.smoke_tests = _replace(cfg.smoke_tests, auto_queue=False)

        with patch("coord.smoke.dispatch_smoke") as mock_dispatch:
            notify_mod._dispatch_board_pending_smoke(cfg)

        assert not mock_dispatch.called


class TestMilestoneChatNotifySuppression:
    """#770: milestone-chat completion must NOT post a GitHub comment.

    Each conversational turn dispatches a new `-p` invocation against the
    SAME tracking issue (real issue number, unlike refinement's board-chat
    sentinel) — a generic "assignment completed" comment on every turn
    would spam the live planning document. Mirrors refinement's existing
    suppression (#315)."""

    def test_milestone_chat_completion_skips_post_completion(self) -> None:
        from coord.notify import post_transition, Transition, EVENT_COMPLETION

        transition = Transition(
            assignment_id="mc-1",
            machine_name="laptop",
            repo_name="api",
            issue_number=100,
            event=EVENT_COMPLETION,
            exit_code=0,
        )
        record = {"repo_github": "acme/api", "type": "milestone-chat"}
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": None,
            "log_path": None,
        }
        with (
            patch("coord.notify.post_completion") as mock_post_completion,
            patch("coord.notify.mark_notified") as mock_mark_notified,
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        mock_post_completion.assert_not_called()
        mock_mark_notified.assert_called_once_with(
            "mc-1", EVENT_COMPLETION, branch=None
        )


class TestNoIssueSentinelNotifySuppression:
    """#3039: issue_number=0 is the established "no GitHub issue" sentinel
    (coord/milestone_chat.py, coord/refine_chat.py, coord/new_issue_chat.py)
    for board-level chats — decomposition-chat against a portal submission,
    a brand-new milestone/issue draft, board-level refinement. Posting a
    completion/failure/advisory comment against "issue 0" always fails
    (`gh issue comment 0` → GraphQL "Could not resolve to an issue or pull
    request with the number of 0"), and — because the old code called the
    raising `github_ops.post_issue_comment` wrapper *before* `mark_notified`
    — the row was never marked notified, so the same doomed post retried on
    every subsequent drain. The drain must skip the GitHub post entirely for
    issue_number==0 and record the notification locally, regardless of
    assignment type."""

    def test_decomposition_chat_completion_skips_post_completion(self) -> None:
        from coord.notify import post_transition, Transition, EVENT_COMPLETION

        transition = Transition(
            assignment_id="dc-1",
            machine_name="laptop",
            repo_name="grocery-list",
            issue_number=0,
            event=EVENT_COMPLETION,
            exit_code=0,
        )
        record = {"repo_github": "acme/grocery-list", "type": "decomposition-chat"}
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": None,
            "log_path": None,
        }
        with (
            patch("coord.notify.post_completion") as mock_post_completion,
            patch("coord.notify.mark_notified") as mock_mark_notified,
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        mock_post_completion.assert_not_called()
        mock_mark_notified.assert_called_once_with(
            "dc-1", EVENT_COMPLETION, branch=None, failure_reason=None, exit_code=0,
        )

    def test_decomposition_chat_failure_skips_post_failure(self) -> None:
        """Same sentinel guard on the failure leg — the #3039 journal showed
        both `done` and `failed` terminal rows with issue_number=0."""
        from coord.notify import post_transition, Transition, EVENT_FAILURE

        transition = Transition(
            assignment_id="dc-2",
            machine_name="laptop",
            repo_name="grocery-list",
            issue_number=0,
            event=EVENT_FAILURE,
            exit_code=1,
        )
        record = {"repo_github": "acme/grocery-list", "type": "decomposition-chat"}
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": None,
            "log_path": None,
        }
        with (
            patch("coord.notify.post_failure") as mock_post_failure,
            patch("coord.notify.mark_notified") as mock_mark_notified,
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        mock_post_failure.assert_not_called()
        mock_mark_notified.assert_called_once_with(
            "dc-2", EVENT_FAILURE, branch=None, failure_reason=None, exit_code=1,
        )

    def test_decomposition_chat_failure_threads_failure_reason(self) -> None:
        """Non-blocking #3039 follow-up: the sentinel branch must thread
        `failure_reason`/`exit_code` through to `mark_notified` exactly like
        every other EVENT_FAILURE branch in `post_transition` — otherwise a
        `status='failed'` sentinel row is left with both columns null even
        though the worker's own diagnostic (e.g. a usage-limit kill) was
        available on `entry`."""
        from coord.notify import post_transition, Transition, EVENT_FAILURE

        transition = Transition(
            assignment_id="dc-3",
            machine_name="laptop",
            repo_name="grocery-list",
            issue_number=0,
            event=EVENT_FAILURE,
            exit_code=1,
        )
        record = {"repo_github": "acme/grocery-list", "type": "decomposition-chat"}
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": None,
            "log_path": None,
            "usage_limit_reason": "usage limit — resets 3pm",
        }
        with (
            patch("coord.notify.post_failure") as mock_post_failure,
            patch("coord.notify.mark_notified") as mock_mark_notified,
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        mock_post_failure.assert_not_called()
        mock_mark_notified.assert_called_once_with(
            "dc-3",
            EVENT_FAILURE,
            branch=None,
            failure_reason="usage limit — resets 3pm",
            exit_code=1,
        )

    def test_decomposition_chat_advisory_skips_post_advisory(self) -> None:
        """The sentinel guard fires unconditionally on `issue_number == 0`,
        before the event if/elif chain — cover EVENT_ADVISORY too, not just
        EVENT_COMPLETION/EVENT_FAILURE, so the guard's own "regardless of
        event" comment is verified rather than inferred."""
        from coord.notify import post_transition, Transition, EVENT_ADVISORY

        transition = Transition(
            assignment_id="dc-4",
            machine_name="laptop",
            repo_name="grocery-list",
            issue_number=0,
            event=EVENT_ADVISORY,
            exit_code=0,
        )
        record = {"repo_github": "acme/grocery-list", "type": "decomposition-chat"}
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": None,
            "log_path": None,
        }
        with (
            patch("coord.notify.post_advisory") as mock_post_advisory,
            patch("coord.notify.mark_notified") as mock_mark_notified,
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        mock_post_advisory.assert_not_called()
        mock_mark_notified.assert_called_once_with(
            "dc-4", EVENT_ADVISORY, branch=None, failure_reason=None, exit_code=0,
        )

    def test_decomposition_chat_refused_policy_skips_post_refused_policy(
        self,
    ) -> None:
        """Same guard, EVENT_REFUSED_POLICY leg."""
        from coord.notify import post_transition, Transition, EVENT_REFUSED_POLICY

        transition = Transition(
            assignment_id="dc-5",
            machine_name="laptop",
            repo_name="grocery-list",
            issue_number=0,
            event=EVENT_REFUSED_POLICY,
            exit_code=0,
        )
        record = {"repo_github": "acme/grocery-list", "type": "decomposition-chat"}
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": None,
            "log_path": None,
        }
        with (
            patch("coord.notify.post_refused_policy") as mock_post_refused_policy,
            patch("coord.notify.mark_notified") as mock_mark_notified,
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        mock_post_refused_policy.assert_not_called()
        mock_mark_notified.assert_called_once_with(
            "dc-5", EVENT_REFUSED_POLICY, branch=None, failure_reason=None, exit_code=0,
        )

    def test_decomposition_chat_refused_premise_skips_post_refused_premise(
        self,
    ) -> None:
        """#3164: same guard, EVENT_REFUSED_PREMISE leg."""
        from coord.notify import post_transition, Transition, EVENT_REFUSED_PREMISE

        transition = Transition(
            assignment_id="dc-6",
            machine_name="laptop",
            repo_name="grocery-list",
            issue_number=0,
            event=EVENT_REFUSED_PREMISE,
            exit_code=0,
        )
        record = {"repo_github": "acme/grocery-list", "type": "decomposition-chat"}
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": None,
            "log_path": None,
        }
        with (
            patch("coord.notify.post_refused_premise") as mock_post_refused_premise,
            patch("coord.notify.mark_notified") as mock_mark_notified,
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        mock_post_refused_premise.assert_not_called()
        mock_mark_notified.assert_called_once_with(
            "dc-6", EVENT_REFUSED_PREMISE, branch=None, failure_reason=None, exit_code=0,
        )


# ── #1021: headless smoke exit code → parent work row Test verdict ────────────


class TestSmokeCompletionVerdict:
    """#1021: when a type='smoke' assignment completes, its exit code must be
    propagated to the parent work assignment's test_state via record_test_verdict.
    """

    def _record_work(self, assignment_id: str) -> None:
        """Insert a minimal work assignment into the DB."""
        from coord.models import Assignment
        from coord.state import _record_dispatched_assignment_local  # noqa: PLC0415

        work = Assignment(
            assignment_id=assignment_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title="Fix thing",
            type="work",
            status="done",
            branch="issue-42-fix-thing",
        )
        _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    def _record_smoke(
        self, smoke_id: str, *, parent_id: str
    ) -> None:
        """Insert a smoke assignment that links back to a work assignment."""
        from coord.models import Assignment
        from coord.state import _record_dispatched_assignment_local  # noqa: PLC0415

        smoke = Assignment(
            assignment_id=smoke_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title="[smoke] Fix thing",
            type="smoke",
            status="running",
            review_of_assignment_id=parent_id,
            branch="issue-42-fix-thing",
        )
        _record_dispatched_assignment_local(assignment=smoke, repo_github="acme/api")

    def _make_transition_and_entry(
        self, smoke_id: str, exit_code: int
    ) -> tuple:
        from coord.notify import Transition, EVENT_COMPLETION  # noqa: PLC0415

        transition = Transition(
            assignment_id=smoke_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            event=EVENT_COMPLETION,
            exit_code=exit_code,
        )
        record = {
            "repo_github": "acme/api",
            "type": "smoke",
            "review_of_assignment_id": "work-1",
        }
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": "issue-42-fix-thing",
            "log_path": None,
        }
        return transition, record, entry

    def test_passing_smoke_sets_parent_test_state_passed(
        self, coord_db, tmp_path
    ) -> None:
        """`SMOKE: pass` → parent work row test_state='passed'.

        #2244: the marker is what certifies, not the exit code — see
        :meth:`TestSmokeVerdictFailsClosed
        .test_clean_exit_without_verdict_records_no_verdict` for the other
        half of that contract.
        """
        from coord.notify import post_transition  # noqa: PLC0415
        from coord.state import get_connection  # noqa: PLC0415

        self._record_work("work-1")
        self._record_smoke("smoke-1", parent_id="work-1")
        transition, record, entry = self._make_transition_and_entry(
            "smoke-1", exit_code=0
        )
        log_path = tmp_path / "smoke-1.log"
        log_path.write_text(
            "9911 passed, 18 skipped in 662.70s\nSMOKE: pass\n", encoding="utf-8",
        )
        entry = dict(entry)
        entry["log_path"] = str(log_path)

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, smoke_test FROM assignments WHERE assignment_id=?",
            ("work-1",),
        ).fetchone()
        assert row is not None, "work assignment must exist in DB"
        assert row["test_state"] == "passed", (
            "expected test_state='passed' for a `SMOKE: pass` marker, got "
            f"{row['test_state']!r}"
        )
        # #1384: the legacy smoke_test mirror is derived by the writer.
        assert row["smoke_test"] == "pass", (
            f"expected smoke_test='pass' mirror, got {row['smoke_test']!r}"
        )

    def test_failing_smoke_sets_parent_test_state_failed(
        self, coord_db
    ) -> None:
        """Non-zero exit code → parent work row test_state='failed'."""
        from coord.notify import post_transition  # noqa: PLC0415
        from coord.state import get_connection  # noqa: PLC0415

        self._record_work("work-2")
        self._record_smoke("smoke-2", parent_id="work-2")
        transition, record, entry = self._make_transition_and_entry(
            "smoke-2", exit_code=1
        )
        record = dict(record)
        record["review_of_assignment_id"] = "work-2"

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, smoke_test FROM assignments WHERE assignment_id=?",
            ("work-2",),
        ).fetchone()
        assert row is not None, "work assignment must exist in DB"
        assert row["test_state"] == "failed", (
            f"expected test_state='failed' for non-zero exit_code, got {row['test_state']!r}"
        )
        # #1384: without this mirror `coord fix <work-2>` exits 1 with
        # "smoke_test is None, expected 'fail'" — the headless fail→fix path
        # is a dead end.  The writer derives it from test_state.
        assert row["smoke_test"] == "fail", (
            f"expected smoke_test='fail' mirror, got {row['smoke_test']!r}"
        )

    def _record_fanout_leg(
        self, leg_id: str, *, parent_id: str, capabilities: tuple[str, ...],
    ) -> None:
        """Insert a #3182 capability-partition leg — tagged `issue_title`,
        same as `_dispatch_smoke_fanout` stamps it."""
        from coord.models import Assignment  # noqa: PLC0415
        from coord.smoke import smoke_leg_issue_title  # noqa: PLC0415
        from coord.state import _record_dispatched_assignment_local  # noqa: PLC0415

        leg = Assignment(
            assignment_id=leg_id, machine_name="dell64", repo_name="api",
            issue_number=42,
            issue_title=smoke_leg_issue_title("Fix thing", capabilities),
            type="smoke", status="running",
            review_of_assignment_id=parent_id, branch="issue-42-fix-thing",
        )
        _record_dispatched_assignment_local(assignment=leg, repo_github="acme/api")

    def test_fanout_leg_verdicts_fold_into_the_parent_and_a_red_leg_wins(
        self, coord_db, tmp_path,
    ) -> None:
        """#3182 end-to-end: two capability-partition legs of the SAME work
        row go through `post_transition` exactly as two real smoke workers
        would — each records onto ITS OWN row (never racing the other for
        the shared parent, #1797's shape), and the parent's aggregate only
        resolves once both are in, going `failed` and naming the failing
        capability set the moment the second (red) leg reports."""
        from coord.notify import EVENT_COMPLETION, Transition, post_transition  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            get_connection,
            load_assignment_test_state,
            record_test_verdict,
        )

        self._record_work("work-fanout")
        self._record_fanout_leg("leg-gtk", parent_id="work-fanout", capabilities=("gtk",))
        self._record_fanout_leg(
            "leg-win", parent_id="work-fanout", capabilities=("windows",),
        )
        record_test_verdict(
            assignment_id="work-fanout", test_state="running",
            test_reason=(
                "[[smoke-fanout:leg-gtk=gtk,leg-win=windows]]\n"
                "Test stage running across 2 capability-partition leg(s) "
                "(#3182): [gtk]; [windows]."
            ),
        )

        def _transition(smoke_id: str, exit_code: int, issue_title: str) -> tuple:
            transition = Transition(
                assignment_id=smoke_id, machine_name="dell64", repo_name="api",
                issue_number=42, event=EVENT_COMPLETION, exit_code=exit_code,
            )
            record = {
                "repo_github": "acme/api", "type": "smoke",
                "review_of_assignment_id": "work-fanout",
                "issue_title": issue_title,
            }
            entry = {
                "started_at": 1000.0, "finished_at": 1010.0,
                "branch": "issue-42-fix-thing", "log_path": None,
            }
            return transition, record, entry

        patches = (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        )

        # The gtk leg passes (a `SMOKE: pass` marker in its own log).
        log_path = tmp_path / "leg-gtk.log"
        log_path.write_text("SMOKE: pass\n", encoding="utf-8")
        t, record, entry = _transition("leg-gtk", 0, "[smoke:gtk] Fix thing")
        entry["log_path"] = str(log_path)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            post_transition(t, record, entry)

        # Only one of two legs has reported — the parent must stay `running`,
        # never resolve early on the leg that happened to finish first.
        assert load_assignment_test_state("work-fanout") == "running"
        assert load_assignment_test_state("leg-gtk") == "passed"

        # The windows leg fails (no marker — falls back to the exit code).
        t, record, entry = _transition("leg-win", 1, "[smoke:windows] Fix thing")
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            post_transition(t, record, entry)

        assert load_assignment_test_state("leg-win") == "failed"
        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
            ("work-fanout",),
        ).fetchone()
        assert row["test_state"] == "failed", (
            "AND across legs: one red leg must fail the aggregate even "
            "though the other passed"
        )
        assert "[windows] failed" in (row["test_reason"] or ""), (
            "the reason must name the FAILING capability set, not a bare "
            f"failure — got {row['test_reason']!r}"
        )

    def test_fanout_leg_crash_folds_into_the_parent_via_event_failure(
        self, coord_db, tmp_path,
    ) -> None:
        """#3182 review (non-blocking): the `EVENT_FAILURE` branch in
        `post_transition` mirrors the `EVENT_COMPLETION` one above — a
        capability-partition leg whose WORKER died resolves onto its OWN row
        via `propagate_smoke_terminal_failure`, never straight onto the
        shared parent, then folds through `finalize_smoke_fanout` exactly
        like a leg that reports a real `SMOKE: fail`.

        This leg exited NON-ZERO (#3705): it actually ran and returned an
        error, so it is a genuine work failure and must fold into the
        aggregate as `failed` — the silent #1605 retry path is only for a leg
        that left no exit status at all (covered by the next test)."""
        from coord.notify import (  # noqa: PLC0415
            EVENT_COMPLETION,
            EVENT_FAILURE,
            Transition,
            post_transition,
        )
        from coord.state import (  # noqa: PLC0415
            get_connection,
            load_assignment_test_state,
            record_test_verdict,
        )

        self._record_work("work-fanout2")
        self._record_fanout_leg(
            "leg-gtk2", parent_id="work-fanout2", capabilities=("gtk",),
        )
        self._record_fanout_leg(
            "leg-win2", parent_id="work-fanout2", capabilities=("windows",),
        )
        record_test_verdict(
            assignment_id="work-fanout2", test_state="running",
            test_reason=(
                "[[smoke-fanout:leg-gtk2=gtk,leg-win2=windows]]\n"
                "Test stage running across 2 capability-partition leg(s) "
                "(#3182): [gtk]; [windows]."
            ),
        )

        patches = (
            patch("coord.notify.post_completion"),
            patch("coord.notify.post_failure"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        )

        # The gtk leg passes normally (EVENT_COMPLETION, same as the sibling
        # test above).
        completion = Transition(
            assignment_id="leg-gtk2", machine_name="dell64", repo_name="api",
            issue_number=42, event=EVENT_COMPLETION, exit_code=0,
        )
        completion_record = {
            "repo_github": "acme/api", "type": "smoke",
            "review_of_assignment_id": "work-fanout2",
            "issue_title": "[smoke:gtk] Fix thing",
        }
        log_path = tmp_path / "leg-gtk2.log"
        log_path.write_text("SMOKE: pass\n", encoding="utf-8")
        completion_entry = {
            "started_at": 1000.0, "finished_at": 1010.0,
            "branch": "issue-42-fix-thing", "log_path": str(log_path),
        }
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            post_transition(completion, completion_record, completion_entry)

        assert load_assignment_test_state("leg-gtk2") == "passed"
        assert load_assignment_test_state("work-fanout2") == "running"

        # The windows leg's WORKER dies mid-task — EVENT_FAILURE, no
        # `SMOKE:` verdict was ever printed.
        failure = Transition(
            assignment_id="leg-win2", machine_name="dell64", repo_name="api",
            issue_number=42, event=EVENT_FAILURE, exit_code=1,
        )
        failure_record = {
            "repo_github": "acme/api", "type": "smoke",
            "review_of_assignment_id": "work-fanout2",
            "issue_title": "[smoke:windows] Fix thing",
        }
        failure_entry = {
            "started_at": 1000.0, "finished_at": 1010.0,
            "branch": "issue-42-fix-thing", "log_path": None,
            "error": "worker crashed unexpectedly (no classifiable reason)",
        }
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            post_transition(failure, failure_record, failure_entry)

        # The leg's OWN row carries the terminal verdict — never a straight
        # write onto the shared parent (#1797's shape).
        assert load_assignment_test_state("leg-win2") == "failed", (
            "a leg that ran and exited non-zero is a genuine work failure "
            "even with no classified reason text — got "
            f"{load_assignment_test_state('leg-win2')!r}"
        )

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
            ("work-fanout2",),
        ).fetchone()
        assert row["test_state"] == "failed", (
            "a crashed leg must fail the aggregate exactly like a real "
            f"SMOKE: fail verdict would — got {row['test_state']!r}"
        )
        assert "[windows] failed" in (row["test_reason"] or ""), (
            "the reason must name the FAILING capability set — got "
            f"{row['test_reason']!r}"
        )

    def test_silent_fanout_leg_death_clears_the_leg_for_a_bounded_retry(
        self, coord_db, tmp_path,
    ) -> None:
        """#3705 on the live, event-driven path: a fan-out leg whose worker
        died leaving NO exit status and NO classifiable reason (a reaped
        agent, a lost process group — the #1605 class) must be cleared for a
        bounded automatic retry of its partition, never recorded as a work
        failure with a synthetic placeholder reason behind it. That synthetic
        verdict is what used to dispatch a full blind Work→Test→Review
        smoke-fix cycle for zero actionable content.

        `coord.notify`'s `_failure_reason` is built only from a fixed set of
        coordinator-authored structured fields (usage-limit, API error, …) —
        a worker's own free-text `entry["error"]` never feeds it, by design
        (`classify_failure`'s vocabulary is restricted to named wire tokens,
        never arbitrary worker prose) — so this shape reaches
        `propagate_smoke_terminal_failure` with an empty `failure_reason`."""
        from coord.notify import EVENT_FAILURE, Transition, post_transition  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            get_connection,
            load_assignment_test_reason,
            load_assignment_test_state,
            record_test_verdict,
        )

        self._record_work("work-silent")
        self._record_fanout_leg(
            "leg-gtk-silent", parent_id="work-silent", capabilities=("gtk",),
        )
        self._record_fanout_leg(
            "leg-win-silent", parent_id="work-silent", capabilities=("windows",),
        )
        record_test_verdict(
            assignment_id="work-silent", test_state="running",
            test_reason=(
                "[[smoke-fanout:leg-gtk-silent=gtk,leg-win-silent=windows]]\n"
                "Test stage running across 2 capability-partition leg(s) "
                "(#3182): [gtk]; [windows]."
            ),
        )

        failure = Transition(
            assignment_id="leg-win-silent", machine_name="dell64",
            repo_name="api", issue_number=42, event=EVENT_FAILURE,
            exit_code=None,
        )
        failure_record = {
            "repo_github": "acme/api", "type": "smoke",
            "review_of_assignment_id": "work-silent",
            "issue_title": "[smoke:windows] Fix thing",
        }
        failure_entry = {
            "started_at": 1000.0, "finished_at": 1010.0,
            "branch": "issue-42-fix-thing", "log_path": None,
        }
        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.post_failure"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(failure, failure_record, failure_entry)

        assert load_assignment_test_state("leg-win-silent") is None, (
            "a leg that died with no exit status and no reason must clear "
            "for automatic retry, never fail the leg outright — got "
            f"{load_assignment_test_state('leg-win-silent')!r}"
        )
        assert "#1605" in (load_assignment_test_reason("leg-win-silent") or "")

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
            ("work-silent",),
        ).fetchone()
        assert row["test_state"] == "running", (
            "a silent #1605 leg death must hold the fan-out's aggregate at "
            "'running' — not everyone has reported in yet — rather than "
            f"fold a synthetic failure into it — got {row['test_state']!r}"
        )
        assert "environmental" in (row["test_reason"] or "").lower(), (
            f"expected the #3315 environmental tally — got {row['test_reason']!r}"
        )

    def test_worktree_collision_losers_own_error_text_does_not_clobber_sibling_pass(
        self, coord_db,
    ) -> None:
        """#4537 review: the collision-loser's `entry["error"]` carries
        `AgentServer.assign`'s #4536 wrapper around the #3912 liveness
        refusal ("worktree collision: blocked by still-live assignment
        '<holder>' ... : ...is still live (RUNNING/PENDING or an active
        tmux session)..."). `coord.notify`'s `_failure_reason` now forwards
        `entry["error"]` (via `resolve_terminal_failure_reason`) specifically
        so `classify_failure` CAN see this text — without the forward, a
        collision-refused leg reads as a silent #1605 death instead of the
        named collision (claude-coordinator#4513 incident 1). The #4536
        wrapper's own anchored prefix is what keeps this from clobbering the
        sibling's genuine pass: `classify_failure` recognizes it as
        `KIND_WORKTREE_COLLISION` (never generic `WORK`), so the loser still
        clears for a bounded automatic retry of its own partition rather
        than recording a `failed` verdict."""
        from coord.notify import (  # noqa: PLC0415
            EVENT_COMPLETION,
            EVENT_FAILURE,
            Transition,
            post_transition,
        )
        from coord.state import (  # noqa: PLC0415
            get_connection,
            load_assignment_test_state,
            record_test_verdict,
        )

        self._record_work("work-collision")
        self._record_fanout_leg(
            "leg-gtk-collision", parent_id="work-collision", capabilities=("gtk",),
        )
        self._record_fanout_leg(
            "leg-win-collision", parent_id="work-collision",
            capabilities=("windows",),
        )
        record_test_verdict(
            assignment_id="work-collision", test_state="running",
            test_reason=(
                "[[smoke-fanout:leg-gtk-collision=gtk,"
                "leg-win-collision=windows]]\n"
                "Test stage running across 2 capability-partition leg(s) "
                "(#3182): [gtk]; [windows]."
            ),
        )

        patches = (
            patch("coord.notify.post_completion"),
            patch("coord.notify.post_failure"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        )

        completion = Transition(
            assignment_id="leg-gtk-collision", machine_name="dell64",
            repo_name="api", issue_number=42, event=EVENT_COMPLETION,
            exit_code=0,
        )
        completion_record = {
            "repo_github": "acme/api", "type": "smoke",
            "review_of_assignment_id": "work-collision",
            "issue_title": "[smoke:gtk] Fix thing",
        }
        completion_entry = {
            "started_at": 1000.0, "finished_at": 1010.0,
            "branch": "issue-42-fix-thing", "log_path": None,
        }
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            post_transition(completion, completion_record, completion_entry)
            # Simulate the worker printing a real `SMOKE: pass` — the
            # shared `_record_smoke_verdict` path reads it from the log in
            # production; here, record it directly for the same effect.
        record_test_verdict(assignment_id="leg-gtk-collision", test_state="passed")

        # The windows leg LOST the worktree race: `_git_worktree_add`
        # refused the collision with the #3912 liveness error,
        # `AgentServer.assign`'s except-clause wraps it per #4536, and the
        # agent reports EVENT_FAILURE carrying the wrapped text verbatim.
        failure = Transition(
            assignment_id="leg-win-collision", machine_name="dell64",
            repo_name="api", issue_number=42, event=EVENT_FAILURE,
            exit_code=None,
        )
        failure_record = {
            "repo_github": "acme/api", "type": "smoke",
            "review_of_assignment_id": "work-collision",
            "issue_title": "[smoke:windows] Fix thing",
        }
        _raw_git_error = (
            "cannot create a worktree for branch 'issue-42-fix-thing': "
            "the conflicting worktree '/state/worktrees/leg-gtk-"
            "collision' belongs to assignment 'leg-gtk-collision', "
            "which is still live (RUNNING/PENDING or an active tmux "
            "session). Refusing to remove it (#3912) — re-dispatch "
            "once that assignment finishes."
        )
        failure_entry = {
            "started_at": 1000.0, "finished_at": 1010.0,
            "branch": "issue-42-fix-thing", "log_path": None,
            "error": (
                "worktree collision: blocked by still-live assignment "
                "'leg-gtk-collision', which holds this branch's worktree "
                f"(#3670/#3912): {_raw_git_error}"
            ),
        }
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            post_transition(failure, failure_record, failure_entry)

        assert load_assignment_test_state("leg-win-collision") is None, (
            "the collision loser must clear for a bounded automatic retry "
            "of its own partition, never record a genuine `failed` verdict "
            f"— got {load_assignment_test_state('leg-win-collision')!r}"
        )

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
            ("work-collision",),
        ).fetchone()
        assert row["test_state"] == "running", (
            "the sibling's genuine pass must survive the collision loser "
            f"— got {row['test_state']!r}"
        )
        assert load_assignment_test_state("leg-gtk-collision") == "passed"

    def test_collision_refused_leg_via_status_entry_is_not_tallied_or_parked(
        self, coord_db,
    ) -> None:
        """claude-coordinator#4537 incident 1 (claude-coordinator#4513), fed
        through the actual `coord.notify` EVENT_FAILURE path rather than
        calling `propagate_smoke_terminal_failure` directly: three solo
        (non-fan-out) Test legs in a row are each refused before a worker
        ever spawns, by the SAME still-live holder, exactly the `/status`
        FAILED entry shape `AgentServer.assign` produces (`error`/
        `worktree_collision_reason` set, no `_reap`-stamped reason, no
        `exit_code`). Before the #4537 review fix, `coord.notify`'s
        `_failure_reason` never saw `entry["error"]`, so each refusal read
        as a silent #1605 death and burned `ENVIRONMENTAL_SMOKE_RETRY_
        BUDGET` — well past the budget here would have parked the row at
        `TEST_STATE_BLOCKED`."""
        from coord.notify import (  # noqa: PLC0415
            EVENT_FAILURE,
            Transition,
            post_transition,
        )
        from coord.smoke import (  # noqa: PLC0415
            ENVIRONMENTAL_SMOKE_RETRY_BUDGET,
            TEST_STATE_BLOCKED,
            WORKTREE_COLLISION_SMOKE_MARKER,
            environmental_smoke_legs,
        )
        from coord.state import get_connection  # noqa: PLC0415

        self._record_work("work-4513")

        for i in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET + 2):
            smoke_id = f"smoke-4513-{i}"
            self._record_smoke(smoke_id, parent_id="work-4513")
            transition = Transition(
                assignment_id=smoke_id, machine_name="precision",
                repo_name="api", issue_number=42, event=EVENT_FAILURE,
                exit_code=None,
            )
            record = {
                "repo_github": "acme/api", "type": "smoke",
                "review_of_assignment_id": "work-4513",
            }
            # The exact `/status` shape `AgentServer.assign`'s except-clause
            # persists (#4536): no `_reap`-stamped reason was ever set
            # (the worker never spawned), only `error`/
            # `worktree_collision_reason`, both carrying the wrapped
            # collision text.
            collision_text = (
                "worktree collision: blocked by still-live assignment "
                "'310c1441cfb6', which holds this branch's worktree "
                "(#3670/#3912): cannot create a worktree for branch "
                "'issue-4513-x'"
            )
            entry = {
                "started_at": 1000.0, "finished_at": 1001.0,
                "branch": "issue-4513-x", "log_path": None,
                "error": collision_text,
                "worktree_collision_reason": collision_text,
            }
            with (
                patch("coord.notify.post_failure"),
                patch("coord.notify.mark_notified"),
                patch("coord.notify._capture_cost"),
                patch("coord.notify._capture_smoke_tests"),
                patch("coord.notify._capture_completion_summary"),
                patch("coord.notify._capture_claude_session_id"),
            ):
                post_transition(transition, record, entry)

            row = get_connection().execute(
                "SELECT test_state, test_reason FROM assignments WHERE "
                "assignment_id=?",
                ("work-4513",),
            ).fetchone()
            assert row["test_state"] is None, (
                "a worktree-collision refusal observed via the notify "
                "EVENT_FAILURE path must clear for deferred re-dispatch, "
                f"never fail or park — got {row['test_state']!r}"
            )
            assert row["test_state"] != TEST_STATE_BLOCKED
            assert environmental_smoke_legs(row["test_reason"]) == 0, (
                "a worktree-collision refusal must never be counted "
                "against the shared environmental-retry budget — "
                f"test_reason={row['test_reason']!r}"
            )
            assert WORKTREE_COLLISION_SMOKE_MARKER in row["test_reason"]
            assert "310c1441cfb6" in row["test_reason"]

    def test_operator_cancelled_leg_does_not_fail_the_parent_while_sibling_runs(
        self, coord_db,
    ) -> None:
        """#3333 regression (quadraui#952): an operator `coord stop` on ONE
        fan-out leg reports EVENT_FAILURE with the agent's own `status ==
        "cancelled"` marker — never evidence the CODE under test is broken.
        While a sibling partition is still running, the parent's aggregate
        must stay `running` (never fold this leg's cancellation in as a
        `failed` verdict) — before this fix, `coord stop`ping the leg the
        (already-corrupted) manifest happened to point at flipped a
        still-healthy work row's verdict straight to `failed`."""
        from coord.notify import EVENT_FAILURE, Transition, post_transition  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            get_connection,
            load_assignment_test_state,
            record_test_verdict,
        )

        self._record_work("work-cancel")
        self._record_fanout_leg(
            "leg-macos-a", parent_id="work-cancel", capabilities=("macos",),
        )
        self._record_fanout_leg(
            "leg-gtk", parent_id="work-cancel", capabilities=("gtk", "windows"),
        )
        record_test_verdict(
            assignment_id="work-cancel", test_state="running",
            test_reason=(
                "[[smoke-fanout:leg-macos-a=macos,leg-gtk=gtk+windows]]\n"
                "Test stage running across 2 capability-partition leg(s) "
                "(#3182): [macos]; [gtk+windows]."
            ),
        )

        cancel = Transition(
            assignment_id="leg-macos-a", machine_name="macmini", repo_name="api",
            issue_number=42, event=EVENT_FAILURE, exit_code=None,
        )
        cancel_record = {
            "repo_github": "acme/api", "type": "smoke",
            "review_of_assignment_id": "work-cancel",
            "issue_title": "[smoke:macos] Fix thing",
        }
        cancel_entry = {
            "started_at": 1000.0, "finished_at": 1010.0,
            "branch": "issue-42-fix-thing", "log_path": None,
            "status": "cancelled",
        }
        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.post_failure"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(cancel, cancel_record, cancel_entry)

        # The cancelled leg's own verdict is cleared, not "failed" — so
        # `_find_leg_for_partition` treats it as retryable on the next
        # dispatch tick rather than a genuine terminal failure.
        assert load_assignment_test_state("leg-macos-a") is None

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
            ("work-cancel",),
        ).fetchone()
        assert row["test_state"] == "running", (
            "an operator cancellation must not fail the aggregate while a "
            f"sibling leg is still running — got {row['test_state']!r}"
        )

        # The still-running sibling leg is unaffected and, once it later
        # passes, the aggregate must resolve on ITS verdict — never see the
        # cancellation again.
        from coord.smoke import finalize_smoke_fanout  # noqa: PLC0415

        record_test_verdict(assignment_id="leg-gtk", test_state="passed")
        finalize_smoke_fanout("work-cancel")
        row = conn.execute(
            "SELECT test_state FROM assignments WHERE assignment_id=?",
            ("work-cancel",),
        ).fetchone()
        assert row["test_state"] == "running", (
            "finalize must keep waiting — the cancelled leg is still "
            "cleared (None), i.e. 'not everyone has reported in yet', not "
            f"folded in as a verdict; got {row['test_state']!r}"
        )

    def test_operator_cancelled_leg_clears_for_retry_when_no_sibling_survives(
        self, coord_db,
    ) -> None:
        """The sibling guard only protects a LIVE/passed sibling. When every
        other leg is already a non-verdict terminal row too (nothing left to
        protect), an operator cancellation falls through to the ordinary
        classification — where #3705 still treats it as silent: a `coord
        stop` leaves no `failure_reason` text for `classify_failure` to scan,
        and the non-zero exit status it leaves behind is the OPERATOR'S kill
        signal (a SIGTERM'd process group), never a verdict on the code under
        test. So the partition is cleared for a bounded automatic retry
        exactly like the sibling-protection branch does, rather than recorded
        as a work failure with nothing actionable behind it."""
        from coord.notify import EVENT_FAILURE, Transition, post_transition  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            get_connection,
            load_assignment_test_state,
            record_test_verdict,
        )

        self._record_work("work-cancel-solo")
        self._record_fanout_leg(
            "leg-macos-solo", parent_id="work-cancel-solo", capabilities=("macos",),
        )
        record_test_verdict(
            assignment_id="work-cancel-solo", test_state="running",
            test_reason=(
                "[[smoke-fanout:leg-macos-solo=macos]]\n"
                "Test stage running across 1 capability-partition leg(s) "
                "(#3182): [macos]."
            ),
        )

        cancel = Transition(
            assignment_id="leg-macos-solo", machine_name="macmini", repo_name="api",
            issue_number=42, event=EVENT_FAILURE, exit_code=-15,
        )
        cancel_record = {
            "repo_github": "acme/api", "type": "smoke",
            "review_of_assignment_id": "work-cancel-solo",
            "issue_title": "[smoke:macos] Fix thing",
        }
        cancel_entry = {
            "started_at": 1000.0, "finished_at": 1010.0,
            "branch": "issue-42-fix-thing", "log_path": None,
            "status": "cancelled",
        }
        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.post_failure"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(cancel, cancel_record, cancel_entry)

        # No structured or free-text reason survives a `coord stop` cancel,
        # and its SIGTERM exit status says nothing about the code, so the
        # fall-through classification treats this exactly like any other
        # silent #1605 death: clear the leg for a bounded automatic retry
        # rather than fail it outright with nothing actionable.
        assert load_assignment_test_state("leg-macos-solo") is None
        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
            ("work-cancel-solo",),
        ).fetchone()
        assert row["test_state"] == "running", (
            "the fan-out aggregate must stay 'running' while the solo leg "
            f"is retried — got {row['test_state']!r}"
        )
        assert "environmental" in (row["test_reason"] or "").lower()

    def test_interactive_smoke_mode_not_auto_certified(
        self, coord_db
    ) -> None:
        """test-mode:smoke → auto-certification is suppressed; test_state stays None."""
        from coord.notify import post_transition  # noqa: PLC0415
        from coord.state import get_connection  # noqa: PLC0415

        self._record_work("work-3")
        self._record_smoke("smoke-3", parent_id="work-3")
        transition, record, entry = self._make_transition_and_entry(
            "smoke-3", exit_code=0
        )
        record = dict(record)
        record["review_of_assignment_id"] = "work-3"

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            # Simulate test-mode:smoke label on the issue.
            patch(
                "coord.state.get_issue_test_mode",
                return_value="smoke",
            ),
        ):
            post_transition(transition, record, entry)

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state FROM assignments WHERE assignment_id=?", ("work-3",)
        ).fetchone()
        assert row is not None, "work assignment must exist in DB"
        assert row["test_state"] is None, (
            "test-mode:smoke must suppress auto-certification; "
            f"test_state should be None but got {row['test_state']!r}"
        )


class TestSmokeCompletionBaselineRedVerdict(TestSmokeCompletionVerdict):
    """#2170: a non-zero smoke exit whose worker printed `SMOKE:
    baseline-red <reason>` (SMOKE_SYSTEM_PROMPT step 4 — every failure
    reproduces identically on the merge-base) must record test_state=
    'skipped', not 'failed' — so the merge gate treats it as satisfied and
    neither `coord fix` nor `coord drive` burns an attempt on breakage the
    branch did not cause. Subclasses TestSmokeCompletionVerdict to reuse its
    `_record_work`/`_record_smoke`/`_make_transition_and_entry` helpers."""

    def test_baseline_red_verdict_sets_parent_test_state_skipped(
        self, coord_db, tmp_path
    ) -> None:
        from coord.notify import post_transition  # noqa: PLC0415
        from coord.state import get_connection  # noqa: PLC0415

        self._record_work("work-4")
        self._record_smoke("smoke-4", parent_id="work-4")
        transition, record, entry = self._make_transition_and_entry(
            "smoke-4", exit_code=4
        )
        record = dict(record)
        record["review_of_assignment_id"] = "work-4"

        log_path = tmp_path / "smoke-4.log"
        log_path.write_text(
            "Running tests: scripts/coord-test-runner.sh . --base-ref origin/main\n"
            "RESULT: BASELINE-RED (python) — every failure reproduces on "
            "origin/main in this environment\n"
            "SMOKE: baseline-red all 6 failures reproduce on origin/main\n",
            encoding="utf-8",
        )
        entry = dict(entry)
        entry["log_path"] = str(log_path)

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, smoke_test, test_reason, test_confirmation "
            "FROM assignments WHERE assignment_id=?",
            ("work-4",),
        ).fetchone()
        assert row is not None, "work assignment must exist in DB"
        assert row["test_state"] == "skipped", (
            "a baseline-red smoke exit must record test_state='skipped' "
            f"(not a branch 'failed'), got {row['test_state']!r}"
        )
        # `skipped` leaves the legacy smoke_test mirror untouched (matches
        # `coord test --skipped`'s own convention — see
        # `_record_test_verdict_local`), so it must NOT be 'fail': that
        # mirror is what `coord fix` gates on, and gating a fix attempt on
        # breakage this branch did not cause is exactly what #2170 is about.
        assert row["smoke_test"] != "fail"
        assert "baseline-red" in (row["test_reason"] or "").lower()
        assert "all 6 failures reproduce on origin/main" in row["test_reason"]
        # #3378: before this fix, this write recorded a bare
        # test_state='skipped' with NO `test_confirmation` — so `coord
        # gates`'s renderer (`_row_test_confirmation`, #3357) had nothing to
        # key its "(baseline-red — branch not at fault, #2170)" annotation
        # off, and the merge gate rendered this exactly like an ordinary
        # validated "test : passed". This is THE defect claude-coordinator
        # issue #3378 reports live on #3376's gate output.
        assert row["test_confirmation"] == "baseline_red"

    def test_nonzero_exit_without_baseline_red_line_still_fails(
        self, coord_db, tmp_path
    ) -> None:
        """A generic non-zero exit (or a baseline comparison that never ran
        — e.g. no log to parse) must still land on 'failed', exactly as
        before #2170 — the skip path requires the agent to have actually
        said so."""
        from coord.notify import post_transition  # noqa: PLC0415
        from coord.state import get_connection  # noqa: PLC0415

        self._record_work("work-5")
        self._record_smoke("smoke-5", parent_id="work-5")
        transition, record, entry = self._make_transition_and_entry(
            "smoke-5", exit_code=1
        )
        record = dict(record)
        record["review_of_assignment_id"] = "work-5"

        log_path = tmp_path / "smoke-5.log"
        log_path.write_text(
            "Running tests: pytest\n"
            "FAILED tests/test_x.py::test_y\n"
            "SMOKE: fail 1 test failed\n",
            encoding="utf-8",
        )
        entry = dict(entry)
        entry["log_path"] = str(log_path)

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, smoke_test FROM assignments WHERE assignment_id=?",
            ("work-5",),
        ).fetchone()
        assert row is not None, "work assignment must exist in DB"
        assert row["test_state"] == "failed"
        assert row["smoke_test"] == "fail"


class TestSmokeCompletionHarnessCrashVerdict(TestSmokeCompletionVerdict):
    """A plain-runner smoke command that runs, exits non-zero, and produces
    no output at all (``coord.agent.run_plain_runner_command``'s
    ``harness_crash`` classification) prints `SMOKE: harness-crash
    exit=N`. There is no assertion signal to grade in that shape, so this
    must never be dispatched as an ordinary product failure: the write is
    routed through the same infra-outage reclassifier
    (`coord.state._reclassify_infra_test_failure`) every other
    environmental Test-stage death already uses, which clears the row for
    bounded automatic re-dispatch rather than recording a work failure. A
    genuine assertion failure (`SMOKE: fail`) must still land on 'failed'
    and stays reachable from `coord fix`, exactly as
    `test_nonzero_exit_without_baseline_red_line_still_fails` above already
    covers."""

    def test_harness_crash_verdict_clears_for_retry_not_failed(
        self, coord_db, tmp_path
    ) -> None:
        from coord.notify import post_transition  # noqa: PLC0415
        from coord.state import get_connection  # noqa: PLC0415

        self._record_work("work-6")
        self._record_smoke("smoke-6", parent_id="work-6")
        transition, record, entry = self._make_transition_and_entry(
            "smoke-6", exit_code=1
        )
        record = dict(record)
        record["review_of_assignment_id"] = "work-6"

        log_path = tmp_path / "smoke-6.log"
        log_path.write_text(
            "# agent=laptop repo=api issue=#42 plain-runner (#3673), timeout=600s\n"
            "SMOKE: harness-crash exit=1\n",
            encoding="utf-8",
        )
        entry = dict(entry)
        entry["log_path"] = str(log_path)

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state, smoke_test, test_reason, test_confirmation "
            "FROM assignments WHERE assignment_id=?",
            ("work-6",),
        ).fetchone()
        assert row is not None, "work assignment must exist in DB"
        # Cleared to NULL for automatic bounded re-dispatch — never
        # recorded 'failed' (that is exactly what dispatches a fix leg off
        # an infra flake and voids an existing review approval) and never
        # an unqualified 'skipped' either (that would satisfy the merge
        # gate's structural-claim bucket with no bound at all).
        assert row["test_state"] is None, (
            "a harness-crash smoke exit must clear test_state for bounded "
            f"automatic re-dispatch, got {row['test_state']!r}"
        )
        assert row["smoke_test"] is None
        assert "infra" in (row["test_reason"] or "").lower()
        assert "reclassified as infrastructure" in (row["test_reason"] or "")

    def test_harness_crash_verdict_parks_once_retry_budget_exhausted(
        self, coord_db, tmp_path
    ) -> None:
        from coord.notify import post_transition  # noqa: PLC0415
        from coord.smoke import ENVIRONMENTAL_SMOKE_RETRY_BUDGET  # noqa: PLC0415
        from coord.state import get_connection  # noqa: PLC0415

        self._record_work("work-7")
        self._record_smoke("smoke-7", parent_id="work-7")
        transition, record, entry = self._make_transition_and_entry(
            "smoke-7", exit_code=1
        )
        record = dict(record)
        record["review_of_assignment_id"] = "work-7"

        log_path = tmp_path / "smoke-7.log"
        log_path.write_text(
            "# agent=laptop repo=api issue=#42 plain-runner (#3673), timeout=600s\n"
            "SMOKE: harness-crash exit=1\n",
            encoding="utf-8",
        )
        entry = dict(entry)
        entry["log_path"] = str(log_path)

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            for _ in range(ENVIRONMENTAL_SMOKE_RETRY_BUDGET):
                post_transition(transition, record, entry)

        conn = get_connection()
        row = conn.execute(
            "SELECT test_state FROM assignments WHERE assignment_id=?",
            ("work-7",),
        ).fetchone()
        assert row is not None, "work assignment must exist in DB"
        assert row["test_state"] == "blocked", (
            "a chronically flaky harness must park, not retry forever, "
            f"once the shared budget is exhausted — got {row['test_state']!r}"
        )


class TestSmokeVerdictFailsClosed(TestSmokeCompletionVerdict):
    """#2244: the headless smoke verdict comes from the worker's `SMOKE:`
    marker and FAILS CLOSED — a `claude -p` session exits 0 whatever the
    suite did, so `exit_code == 0` must never mean "the suite passed".

    Subclasses ``TestSmokeCompletionVerdict`` for its
    ``_record_work``/``_record_smoke``/``_make_transition_and_entry``
    helpers, like the #2170 class above.
    """

    #: The shape of assignment 8de33c80fcd0's transcript (2026-08-14,
    #: claude-coordinator#2230): the full suite ran, five tests really failed,
    #: the worker echoed `SMOKE: fail` from a Bash tool call and "exited 1" —
    #: and the session still ended `end_turn`, so `claude -p` exited 0 and the
    #: parent was recorded `test_state=passed`. CI then found the identical
    #: five failures and blocked the merge.
    _REAL_FAILURE_LOG = (
        '# agent=elitebook argv=claude -p\n'
        '{"type":"assistant","message":{"content":[{"type":"text",'
        '"text":"Running the full suite now."}]}}\n'
        '{"type":"assistant","message":{"content":[{"type":"tool_use",'
        '"name":"Bash","input":{"command":"pytest -q -n auto"}}]}}\n'
        '{"type":"user","message":{"content":[{"type":"tool_result",'
        '"content":"FAILED tests/test_board_fixture.py::test_board_sample'
        '_fixture_is_up_to_date\\nFAILED tests/test_openapi.py::test_serve'
        '_openapi_board_schema_validates_golden_fixture\\n5 failed, 9911 '
        'passed, 18 skipped, 3 errors in 662.70s\\nRESULT: FAIL (python)"}]}}\n'
        '{"type":"assistant","message":{"content":[{"type":"tool_use",'
        '"name":"Bash","input":{"command":"echo \\"SMOKE: fail 5 failed + 3 '
        'errors in the full suite\\" >&2; exit 1"}}]}}\n'
        '{"type":"user","message":{"content":[{"type":"tool_result",'
        '"content":"SMOKE: fail 5 failed + 3 errors in the full suite",'
        '"is_error":true}]}}\n'
        '{"type":"result","subtype":"success","result":"The suite failed."}\n'
    )

    @pytest.fixture(autouse=True)
    def _isolated_coord_dir(self, tmp_path, monkeypatch):
        """A `fail` verdict with non-empty preceding context writes it to
        `COORD_DIR/test_output/<assignment_id>.txt`
        (`coord.confirm_test.write_test_output_file`) — point `COORD_DIR` at
        this test's own `tmp_path` rather than a real one."""
        monkeypatch.setattr("coord.state.COORD_DIR", tmp_path / "coord-dir")

    def _reap(self, transition, record, entry) -> None:
        from coord.notify import post_transition  # noqa: PLC0415

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
        ):
            post_transition(transition, record, entry)

    def _setup(self, work_id: str, smoke_id: str, *, exit_code: int, log: str | None,
               tmp_path=None) -> tuple:
        self._record_work(work_id)
        self._record_smoke(smoke_id, parent_id=work_id)
        transition, record, entry = self._make_transition_and_entry(
            smoke_id, exit_code=exit_code
        )
        record = dict(record)
        record["review_of_assignment_id"] = work_id
        entry = dict(entry)
        if log is not None:
            log_path = tmp_path / f"{smoke_id}.log"
            log_path.write_text(log, encoding="utf-8")
            entry["log_path"] = str(log_path)
        return transition, record, entry

    @staticmethod
    def _row(work_id: str):
        from coord.state import get_connection  # noqa: PLC0415

        return get_connection().execute(
            "SELECT test_state, smoke_test, test_reason, test_confirmation "
            "FROM assignments WHERE assignment_id=?",
            (work_id,),
        ).fetchone()

    def test_replayed_2230_log_records_failed_despite_zero_exit(
        self, coord_db, tmp_path
    ) -> None:
        """THE regression: a real full-suite failure whose session exited 0.

        End-to-end through the reap path, not a unit test of the parser.
        """
        transition, record, entry = self._setup(
            "work-2244a", "smoke-2244a", exit_code=0,
            log=self._REAL_FAILURE_LOG, tmp_path=tmp_path,
        )
        self._reap(transition, record, entry)

        row = self._row("work-2244a")
        assert row is not None
        assert row["test_state"] == "failed", (
            "a smoke worker that printed `SMOKE: fail` must record "
            f"test_state='failed' even on session exit 0, got {row['test_state']!r}"
        )
        # #1384: `coord fix` gates on this mirror — without it the fail→fix
        # path is a dead end.
        assert row["smoke_test"] == "fail"
        assert "5 failed" in (row["test_reason"] or "")

    def test_plain_runner_failure_threads_log_context_into_test_output_file(
        self, coord_db, tmp_path,
    ) -> None:
        """A plain-runner log has NOTHING but `exit=N` on the `SMOKE: fail`
        line itself — the failing test name and rerun hint are only in the
        captured output that precedes it. That context must reach a fix
        worker via `COORD_DIR/test_output/<assignment_id>.txt`
        (`coord.commands.plan_followup.fix` reads this file ahead of
        `test_reason`), not via `test_reason` itself — `test_reason` stays a
        short, coordinator-authored headline because several readers
        (`coord.state.classify_failure`, `coord.smoke`'s budget tallies)
        scan it with unanchored regexes that must never see raw log text."""
        plain_runner_log = (
            "FAILED tests/readme_truth.rs::version_matches\n"
            "error: test failed, to rerun pass -p vimcode --test readme_truth\n"
            "SMOKE: fail exit=1\n"
        )
        transition, record, entry = self._setup(
            "work-3741", "smoke-3741", exit_code=1,
            log=plain_runner_log, tmp_path=tmp_path,
        )
        self._reap(transition, record, entry)

        row = self._row("work-3741")
        assert row is not None
        assert row["test_state"] == "failed"
        reason = row["test_reason"] or ""
        assert "exit=1" in reason
        assert "FAILED tests/readme_truth.rs::version_matches" not in reason, (
            "raw log text must not land in test_reason — it is scanned "
            f"unanchored by several readers; got {reason!r}"
        )

        from coord.state import COORD_DIR  # noqa: PLC0415

        stored = COORD_DIR / "test_output" / "work-3741.txt"
        assert stored.exists(), (
            f"expected the captured context at {stored} for `coord fix` to read"
        )
        context = stored.read_text()
        assert "FAILED tests/readme_truth.rs::version_matches" in context, (
            "a bare 'headless smoke: exit=1' tells a fix worker nothing — "
            f"the failing test name must survive into the file; got {context!r}"
        )
        assert "to rerun pass -p vimcode --test readme_truth" in context

    def test_clean_exit_without_verdict_records_no_verdict(
        self, coord_db, tmp_path
    ) -> None:
        """No parseable marker + exit 0 → NO verdict. Never 'passed'."""
        transition, record, entry = self._setup(
            "work-2244b", "smoke-2244b", exit_code=0,
            log='{"type":"assistant","message":{"content":[{"type":"text",'
                '"text":"I ran the suite and it looked fine."}]}}\n',
            tmp_path=tmp_path,
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)

        row = self._row("work-2244b")
        assert row is not None
        assert row["test_state"] is None, (
            "a mute smoke run must leave the gate unsatisfied, got "
            f"{row['test_state']!r}"
        )
        assert row["smoke_test"] is None
        assert "no-verdict (#2244)" in (row["test_reason"] or "")

    def test_missing_log_records_no_verdict(self, coord_db) -> None:
        """No transcript to read at all is also NOT a pass — the pre-#2244
        default (`exit_code == 0` → passed) fired hardest exactly here."""
        transition, record, entry = self._setup(
            "work-2244c", "smoke-2244c", exit_code=0, log=None,
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)

        row = self._row("work-2244c")
        assert row is not None
        assert row["test_state"] is None
        assert "no-verdict (#2244)" in (row["test_reason"] or "")

    def test_second_mute_smoke_parks_the_row(self, coord_db, tmp_path) -> None:
        """One mute run clears for a re-dispatch; a second parks 'blocked' so
        the auto-queue can't re-dispatch forever."""
        transition, record, entry = self._setup(
            "work-2244d", "smoke-2244d", exit_code=0, log=None,
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)
            assert self._row("work-2244d")["test_state"] is None

            # A second Test stage on the same work row, equally mute.
            self._record_smoke("smoke-2244d2", parent_id="work-2244d")
            transition2, record2, entry2 = self._make_transition_and_entry(
                "smoke-2244d2", exit_code=0
            )
            record2 = dict(record2)
            record2["review_of_assignment_id"] = "work-2244d"
            self._reap(transition2, record2, entry2)

        row = self._row("work-2244d")
        assert row["test_state"] == "blocked", (
            "a second consecutive mute Test stage must park the row, got "
            f"{row['test_state']!r}"
        )
        assert row["smoke_test"] is None

    def test_exhausted_budget_names_the_count_and_the_cause(
        self, coord_db, tmp_path
    ) -> None:
        """#2272: the terminal state must NAME "N smoke legs produced no
        verdict".

        The five-lap incident presented as "the branch is slow" because
        nothing on the row ever said how many legs had gone mute, or that the
        legs were mute at all — `coord gates` read the same
        "BLOCKED — smoke test required but no verdict recorded" throughout.
        """
        from coord.smoke import MUTE_SMOKE_LEG_BUDGET  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-2272a", "smoke-2272a", exit_code=0, log=None,
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)
            for lap in range(2, MUTE_SMOKE_LEG_BUDGET + 1):
                self._record_smoke(f"smoke-2272a{lap}", parent_id="work-2272a")
                t2, r2, e2 = self._make_transition_and_entry(
                    f"smoke-2272a{lap}", exit_code=0
                )
                r2 = dict(r2)
                r2["review_of_assignment_id"] = "work-2272a"
                self._reap(t2, r2, e2)

        row = self._row("work-2272a")
        reason = row["test_reason"] or ""
        assert row["test_state"] == "blocked"
        assert f"{MUTE_SMOKE_LEG_BUDGET} smoke legs produced no verdict" in reason, (
            f"the terminal reason must name the count and the cause, got {reason!r}"
        )
        assert "retry budget" in reason
        # And it must not read as a statement about the branch — a mute leg
        # found no fault, so no fix round should be provoked by it.
        assert row["smoke_test"] is None
        assert "600s Bash ceiling" in reason, (
            "name the commonest cause so the operator doesn't blame the diff"
        )

    def test_baseline_red_marker_with_zero_exit_still_skips(
        self, coord_db, tmp_path
    ) -> None:
        """#2170 keeps working on the exit-0 path too — before #2244 the
        baseline-red marker was only consulted for a NON-zero exit, which a
        `claude -p` worker can never produce."""
        transition, record, entry = self._setup(
            "work-2244e", "smoke-2244e", exit_code=0,
            log="RESULT: BASELINE-RED (python)\n"
                "SMOKE: baseline-red all 6 failures reproduce on origin/main\n",
            tmp_path=tmp_path,
        )
        self._reap(transition, record, entry)

        row = self._row("work-2244e")
        assert row["test_state"] == "skipped"
        assert row["smoke_test"] != "fail"
        assert "baseline-red" in (row["test_reason"] or "").lower()
        # #3378: this write must carry machine-readable provenance too, not
        # just a skipped state with a hopeful reason string — `coord gates`'
        # renderer only annotates a baseline-red bypass distinctly from a
        # real "passed" when this column says so (see
        # `test_baseline_red_verdict_sets_parent_test_state_skipped` above
        # for the full incident this closes).
        assert row["test_confirmation"] == "baseline_red"

    def test_worker_recorded_verdict_is_not_clobbered(
        self, coord_db, tmp_path
    ) -> None:
        """#2217 belt: the worker's own `coord test --fail <parent>` write is
        authoritative — a mute transcript must not overwrite (or clear) it."""
        from coord.state import record_test_verdict  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-2244f", "smoke-2244f", exit_code=0, log=None,
        )
        record_test_verdict(
            assignment_id="work-2244f",
            test_state="failed",
            test_reason="worker: 5 failed",
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)

        row = self._row("work-2244f")
        assert row["test_state"] == "failed"
        assert row["test_reason"] == "worker: 5 failed"


class TestPersistedPlainRunnerEvidence4473(TestSmokeVerdictFailsClosed):
    """#4473: the plain-runner's own structured evidence
    (`coord.agent.PlainRunnerVerdict.failure_evidence`, extracted from the
    FULL pre-truncation log on the worker machine and exposed on the
    agent's `/status` wire as `entry["failure_evidence"]`) must reach the
    `test_output` store even when `verdict.context` — the log tail
    `coord.notify` re-parsed off the log a SECOND time, independently of
    the worker's own truncation — carries nothing useful. Daemon-side
    persistence, so this never depends on a later reader reaching back
    into the worker machine's own log."""

    #: Deliberately a SHORT log: the text preceding the `SMOKE:` marker is
    #: just the plain-runner header line, nothing that explains WHY it
    #: failed — the shape `verdict.context` has when the real diagnosis
    #: landed in the part of the log that two independent truncations both
    #: dropped (quadraui#3637).
    _BARE_LOG = (
        "# agent=mac repo=api issue=#42 plain-runner (#3673), timeout=600s\n"
        "SMOKE: fail exit=1\n"
    )

    def test_structured_evidence_reaches_test_output_despite_bare_context(
        self, coord_db, tmp_path
    ) -> None:
        from coord.failure_evidence import extract_failure_evidence  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-4473a", "smoke-4473a", exit_code=1,
            log=self._BARE_LOG, tmp_path=tmp_path,
        )
        entry["failure_evidence"] = extract_failure_evidence(
            "FAILED STAGES (stage order, first is likely root): "
            "9-backend-loc-ratchet\n"
            "quadraui-binding-core/src 16165 16003 16003 OVER\n"
        ).to_dict()

        self._reap(transition, record, entry)

        row = self._row("work-4473a")
        assert row["test_state"] == "failed"

        persisted = (
            tmp_path / "coord-dir" / "test_output" / "work-4473a.txt"
        ).read_text()
        assert "9-backend-loc-ratchet" in persisted
        assert "signals: ratchet" in persisted
        # The bare context this function re-parsed off the log is still
        # there too — the structured evidence is spliced AHEAD of it, not
        # a replacement for it.
        assert "plain-runner (#3673), timeout=600s" in persisted

    def test_no_failure_evidence_on_entry_leaves_context_unchanged(
        self, coord_db, tmp_path
    ) -> None:
        """No `failure_evidence` key at all on *entry* (a non-plain-runner
        smoke lane, or a worker predating #4092) — the persisted
        `test_output` is exactly `verdict.context`, unchanged from before
        this issue."""
        transition, record, entry = self._setup(
            "work-4473b", "smoke-4473b", exit_code=1,
            log=self._BARE_LOG, tmp_path=tmp_path,
        )
        assert "failure_evidence" not in entry

        self._reap(transition, record, entry)

        persisted = (
            tmp_path / "coord-dir" / "test_output" / "work-4473b.txt"
        ).read_text()
        assert persisted.strip() == (
            "# agent=mac repo=api issue=#42 plain-runner (#3673), timeout=600s"
        )


class TestAbandonedBackgroundSmokeLeg3737(TestSmokeVerdictFailsClosed):
    """#3737: a Test-stage leg that ends its one-shot turn with the smoke
    command still running in the background — no `SMOKE:` marker, because
    the worker never came back to print one — is an infra abort, not a
    genuine no-verdict, and must not eat the #2272 mute-leg retry budget.

    Reuses ``TestSmokeVerdictFailsClosed``'s ``_setup``/``_reap``/``_row``
    helpers; only the transcript content (an abandoned hand-off instead of a
    silent-but-clean one) and the asserted marker/budget differ.
    """

    #: The quadraui#1616 (2026-10-19) hand-off text verbatim — legs
    #: dc91c2843872 and 93996e6b56d3 both ended their turn with exactly this,
    #: no `SMOKE:` marker, and the row parked `test_stage_blocked` though the
    #: branch was one clippy fix from green.
    _ABANDONED_LOG = (
        "Kicked off the smoke suite.\n\n"
        "Smoke suite is running in the background; I'll continue once the "
        "background watcher notifies me.\n"
    )

    def test_single_abandoned_leg_is_cleared_not_counted_as_mute(
        self, coord_db, tmp_path
    ) -> None:
        from coord.notify import NO_SMOKE_VERDICT_MARKER  # noqa: PLC0415
        from coord.smoke import ABANDONED_BACKGROUND_SMOKE_MARKER  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-3737a", "smoke-3737a", exit_code=0, log=self._ABANDONED_LOG,
            tmp_path=tmp_path,
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)

        row = self._row("work-3737a")
        assert row["test_state"] is None, (
            "an abandoned-background leg must clear for an automatic "
            f"re-dispatch, not park — got {row['test_state']!r}"
        )
        reason = row["test_reason"] or ""
        assert ABANDONED_BACKGROUND_SMOKE_MARKER in reason
        assert NO_SMOKE_VERDICT_MARKER not in reason, (
            "must be tallied as its own #3737 cause, not folded into the "
            "#2272 mute-leg tally it is explicitly meant not to share"
        )

    def test_two_consecutive_abandoned_legs_do_not_park_the_row(
        self, coord_db, tmp_path
    ) -> None:
        """Acceptance: two legs in a row that both end with a live
        background task and no `SMOKE:` marker must NOT park the row — the
        #3737 budget (3) is wider than the #2272 mute-leg one (2) precisely
        so this case self-heals instead."""
        transition, record, entry = self._setup(
            "work-3737b", "smoke-3737b", exit_code=0, log=self._ABANDONED_LOG,
            tmp_path=tmp_path,
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)
            assert self._row("work-3737b")["test_state"] is None

            transition2, record2, entry2 = self._setup(
                "work-3737b", "smoke-3737b2", exit_code=0,
                log=self._ABANDONED_LOG, tmp_path=tmp_path,
            )
            self._reap(transition2, record2, entry2)

        row = self._row("work-3737b")
        assert row["test_state"] is None, (
            "two abandoned-background legs must still be cleared for "
            f"re-dispatch, not parked — got {row['test_state']!r}"
        )

    def test_exhausted_abandoned_background_budget_parks_the_row(
        self, coord_db, tmp_path
    ) -> None:
        from coord.notify import ABANDONED_BACKGROUND_SMOKE_BUDGET  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-3737c", "smoke-3737c", exit_code=0, log=self._ABANDONED_LOG,
            tmp_path=tmp_path,
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)
            for lap in range(2, ABANDONED_BACKGROUND_SMOKE_BUDGET + 1):
                smoke_id = f"smoke-3737c{lap}"
                t2, r2, e2 = self._setup(
                    "work-3737c", smoke_id, exit_code=0,
                    log=self._ABANDONED_LOG, tmp_path=tmp_path,
                )
                self._reap(t2, r2, e2)

        row = self._row("work-3737c")
        reason = row["test_reason"] or ""
        assert row["test_state"] == "blocked", (
            "the #3737 budget must still be finite — exhausting it must "
            f"park the row, got {row['test_state']!r}"
        )
        assert "#3737" in reason
        assert "running in the background" in reason
        assert "retry budget" in reason

    def test_genuinely_mute_leg_is_unaffected_and_still_exhausts_its_budget(
        self, coord_db, tmp_path
    ) -> None:
        """Regression: a genuinely mute suite (clean exit, no marker, no
        mention of backgrounding) must still exhaust the #2272 budget and
        park exactly as before — this change must never mask a real
        no-verdict as an infra abort."""
        from coord.notify import NO_SMOKE_VERDICT_MARKER  # noqa: PLC0415
        from coord.smoke import (  # noqa: PLC0415
            ABANDONED_BACKGROUND_SMOKE_MARKER,
            MUTE_SMOKE_LEG_BUDGET,
        )

        transition, record, entry = self._setup(
            "work-3737d", "smoke-3737d", exit_code=0, log=None,
        )
        with patch("coord.notify._agent_host", return_value=None):
            self._reap(transition, record, entry)
            for lap in range(2, MUTE_SMOKE_LEG_BUDGET + 1):
                smoke_id = f"smoke-3737d{lap}"
                self._record_smoke(smoke_id, parent_id="work-3737d")
                t2, r2, e2 = self._make_transition_and_entry(
                    smoke_id, exit_code=0,
                )
                r2 = dict(r2)
                r2["review_of_assignment_id"] = "work-3737d"
                self._reap(t2, r2, e2)

        row = self._row("work-3737d")
        reason = row["test_reason"] or ""
        assert row["test_state"] == "blocked"
        assert NO_SMOKE_VERDICT_MARKER in reason
        assert ABANDONED_BACKGROUND_SMOKE_MARKER not in reason, (
            "a genuinely mute leg must never be misclassified as the #3737 "
            "abandoned-background case"
        )


class TestMuteLegMechanicalFallback(TestSmokeVerdictFailsClosed):
    """#3415: a MUTE Test-stage leg (no `SMOKE:` marker, clean exit) must
    try the mechanical fallback (`coord.confirm_test.confirm_branch`, no LLM,
    no waiting) BEFORE falling into the mute-leg retry/park tally — sampling
    every #3376 alarm found 7/7 mute legs backgrounded the suite, stated the
    polling rule correctly, and ended their turn anyway, which is a
    structural property of a one-shot session no prompt wording fixes.

    Reuses ``TestSmokeVerdictFailsClosed``'s ``_setup``/``_reap``/``_row``
    helpers — the scenario (mute leg: ``exit_code=0``, ``log=None``) is
    identical; only what the stubbed mechanical run reports differs.
    """

    def test_decisive_confirmed_result_records_passed_with_no_retry(
        self, coord_db, tmp_path
    ) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-3415a", "smoke-3415a", exit_code=0, log=None,
        )
        confirmed = ct.ConfirmationResult(
            kind=ct.KIND_OK,
            reason="independently re-ran `pytest -q` at origin/x and it passed",
            command="pytest -q",
            returncode=0,
        )
        with (
            patch("coord.notify._agent_host", return_value=None),
            patch("coord.notify._run_pass_confirmation", return_value=confirmed),
        ):
            self._reap(transition, record, entry)

        row = self._row("work-3415a")
        assert row["test_state"] == "passed", (
            "a mute leg with a decisive mechanical PASS must record 'passed' "
            f"directly, no retry — got {row['test_state']!r}"
        )
        assert row["test_confirmation"] == ct.TEST_CONFIRMATION_CONFIRMED
        assert "mechanical fallback" in (row["test_reason"] or "")
        assert "no-verdict" not in (row["test_reason"] or "").lower(), (
            "a decisive mechanical result must not read like the old "
            "unresolved mute-leg tally text"
        )

    def test_decisive_refuted_result_records_failed_with_no_retry(
        self, coord_db, tmp_path
    ) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-3415b", "smoke-3415b", exit_code=0, log=None,
        )
        refuted = ct.ConfirmationResult(
            kind=ct.KIND_SUITE,
            reason="`pytest -q` exited 1 at origin/x",
            output="FAILED tests/test_thing.py::test_it",
            command="pytest -q",
            returncode=1,
        )
        with (
            patch("coord.notify._agent_host", return_value=None),
            patch("coord.notify._run_pass_confirmation", return_value=refuted),
        ):
            self._reap(transition, record, entry)

        row = self._row("work-3415b")
        assert row["test_state"] == "failed", (
            "a mute leg with a decisive mechanical FAILURE must record "
            f"'failed' directly, no retry — got {row['test_state']!r}"
        )
        assert row["test_confirmation"] == ct.TEST_CONFIRMATION_REFUTED
        # #1384: the legacy `smoke_test` mirror is derived from `test_state`
        # by the writer regardless of provenance — same as every other
        # 'failed' write in this module.
        assert row["smoke_test"] == "fail"

    def test_decisive_baseline_red_result_records_skipped_with_no_retry(
        self, coord_db, tmp_path
    ) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-3415c", "smoke-3415c", exit_code=0, log=None,
        )
        baseline_red = ct.ConfirmationResult(
            kind=ct.KIND_BASELINE_RED,
            reason="every failure reproduces identically on the merge-base",
            command="pytest -q",
            returncode=1,
        )
        with (
            patch("coord.notify._agent_host", return_value=None),
            patch("coord.notify._run_pass_confirmation", return_value=baseline_red),
        ):
            self._reap(transition, record, entry)

        row = self._row("work-3415c")
        assert row["test_state"] == "skipped"
        assert row["test_confirmation"] == ct.TEST_CONFIRMATION_BASELINE_RED

    def test_inconclusive_mechanical_result_falls_back_to_mute_tally(
        self, coord_db, tmp_path
    ) -> None:
        """The safety property: an inconclusive mechanical run (no checkout,
        no test_command, a timeout, ...) must never invent an answer — it
        falls back to exactly today's mute-leg tally/retry behaviour."""
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.smoke import mute_smoke_legs  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-3415d", "smoke-3415d", exit_code=0, log=None,
        )
        inconclusive = ct.ConfirmationResult(
            kind=ct.KIND_SETUP,
            reason="no local checkout of 'api' on this machine",
        )
        with (
            patch("coord.notify._agent_host", return_value=None),
            patch("coord.notify._run_pass_confirmation", return_value=inconclusive),
        ):
            self._reap(transition, record, entry)

        row = self._row("work-3415d")
        assert row["test_state"] is None, (
            "an inconclusive mechanical run must fall back to the mute-leg "
            f"tally (NO verdict, cleared for retry), got {row['test_state']!r}"
        )
        assert mute_smoke_legs(row["test_reason"]) == 1

    def test_no_confirmation_available_falls_back_to_mute_tally(
        self, coord_db, tmp_path
    ) -> None:
        """`_run_pass_confirmation` returning `None` (disabled, config
        unloadable, budget exhausted) is exactly the pre-#3415 shape and must
        degrade to the existing mute-leg tally, unchanged."""
        from coord.smoke import mute_smoke_legs  # noqa: PLC0415

        transition, record, entry = self._setup(
            "work-3415e", "smoke-3415e", exit_code=0, log=None,
        )
        with (
            patch("coord.notify._agent_host", return_value=None),
            patch("coord.notify._run_pass_confirmation", return_value=None),
        ):
            self._reap(transition, record, entry)

        row = self._row("work-3415e")
        assert row["test_state"] is None
        assert mute_smoke_legs(row["test_reason"]) == 1


# ── #1176 review: fix-completion → re-review handoff type coverage ─────────


class TestFixCompletionDispatchTypes:
    """``notify.run()``'s fix-completion detector must recognize every
    assignment ``type`` that ``auto_loop._dispatch_fix`` can emit
    (``coord.auto_loop.FIX_DISPATCH_TYPES``), not a hardcoded ``"work"`` —
    otherwise a completed fix of a different type never reaches
    ``run_for_fix_transition`` and the ``max_review_iterations``
    terminal-iteration stop is skipped for it. Same bug shape as #1141
    ("test-author was never added to WORK_LIKE_TYPES")."""

    def _record_fix_assignment(
        self, assignment_id: str, *, fix_type: str, parent_id: str = "review-parent-1",
        issue_title: str = "[fix-1] Fix the thing",
    ) -> None:
        """Insert a completed-bounce-fix assignment directly into the DB, as
        ``auto_loop._dispatch_fix`` would have recorded it: review_of_assignment_id
        set, issue_title starting with "[fix-"."""
        from coord.models import Assignment
        from coord.state import record_dispatched_assignment

        assignment = Assignment(
            assignment_id=assignment_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title=issue_title,
            briefing="fix briefing",
            type=fix_type,
            review_of_assignment_id=parent_id,
            dispatched_at=1000.0,
        )
        record_dispatched_assignment(assignment=assignment, repo_github="acme/api")

    def test_test_author_fix_completion_triggers_fix_transition(
        self, coord_dir: Path, config: Config
    ) -> None:
        """Regression guard for the review finding: a completed type="test-author"
        fix (the new type this PR introduced) must reach run_for_fix_transition,
        not silently fall through to the generic bulk review sweep only."""
        self._record_fix_assignment("fix-ta-1", fix_type="test-author")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("fix-ta-1", "done")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"), \
             patch(
                 "coord.auto_loop.run_for_fix_transition", return_value=[]
             ) as mock_fix:
            notify_mod.run(config)

        mock_fix.assert_called_once()
        assert mock_fix.call_args.args[0] == "fix-ta-1"

    def test_work_fix_completion_still_triggers_fix_transition(
        self, coord_dir: Path, config: Config
    ) -> None:
        """Regression guard: the long-standing type="work" fix path is unchanged
        by switching the check to FIX_DISPATCH_TYPES."""
        self._record_fix_assignment("fix-w-1", fix_type="work")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("fix-w-1", "done")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"), \
             patch(
                 "coord.auto_loop.run_for_fix_transition", return_value=[]
             ) as mock_fix:
            notify_mod.run(config)

        mock_fix.assert_called_once()
        assert mock_fix.call_args.args[0] == "fix-w-1"

    def test_review_type_completion_does_not_trigger_fix_transition(
        self, coord_dir: Path, config: Config
    ) -> None:
        """A completed type="review" assignment (not a fix bounce) must never
        be treated as a fix completion, even if it happens to carry
        review_of_assignment_id / a "[fix-" title."""
        self._record_fix_assignment("rev-not-fix", fix_type="review")
        agent_status = {
            "active": [],
            "completed": [_agent_completed("rev-not-fix", "done")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"), \
             patch("coord.notify._try_parse_and_post_review", return_value=True), \
             patch(
                 "coord.auto_loop.run_for_fix_transition", return_value=[]
             ) as mock_fix:
            notify_mod.run(config)

        mock_fix.assert_not_called()

    def test_round_3_normalized_title_still_triggers_fix_transition(
        self, coord_dir: Path, config: Config
    ) -> None:
        """#3323: the detector's ``.startswith("[fix-")`` check must still
        recognize a round-3 title produced by
        :func:`coord.auto_loop.fix_round_title` — a single, un-stacked
        ``"[fix-3] <title>"`` — the shape every fix round now carries after
        the #3323 normalization, not just the round-1 shape the other tests
        in this class use."""
        from coord.auto_loop import fix_round_title

        self._record_fix_assignment(
            "fix-w-3",
            fix_type="work",
            issue_title=fix_round_title("Fix the thing", 3),
        )
        agent_status = {
            "active": [],
            "completed": [_agent_completed("fix-w-3", "done")],
        }
        with patch.object(notify_mod, "_agent_status", return_value=agent_status), \
             patch("coord.dispatch.github_ops.post_issue_comment"), \
             patch(
                 "coord.auto_loop.run_for_fix_transition", return_value=[]
             ) as mock_fix:
            notify_mod.run(config)

        mock_fix.assert_called_once()
        assert mock_fix.call_args.args[0] == "fix-w-3"


# ── #2272: the dispatch↔reap loop must terminate ────────────────────────────


class TestMuteSmokeLegLoopTerminates:
    """Black-box: drive the REAL dispatch→reap→dispatch cycle and assert it
    stops paying.

    Every component of #2272 was individually "correct" — `_record_smoke_
    verdict` refused to invent a pass (#2244), `dispatch_pending_smoke`
    re-dispatched a row with no verdict (#1605), and the intended bound was
    already written down ("a SECOND mute run parks the row"). The defect only
    exists BETWEEN them: `dispatch_smoke`'s `running` stamp overwrote the
    `test_reason` that carried the counter, so the bound never fired and the
    Test stage re-dispatched forever. Five legs against work row
    ``68b67685532f`` on 2026-08-15, ~$0.12 and ~10 minutes each, stopped by
    hand.

    A unit test of either half passes with the bug present. Only running the
    two against each other, repeatedly, catches it — so that is what this
    does, with a hard iteration cap standing in for the operator who
    eventually noticed.
    """

    #: The observed shape (assignment ``9214dcb25204``, turns 10 and 13): the
    #: agent starts the suite, the harness backgrounds it for exceeding the
    #: 600s ceiling, and the agent narrates that it kicked the suite off and
    #: ends its turn. Exit 0, status done, no `SMOKE:` marker anywhere.
    CEILING_TRANSCRIPT = (
        '# agent=dellserver argv=claude -p\n'
        '{"type":"assistant","message":{"content":[{"type":"tool_use",'
        '"name":"Bash","input":{"command":"scripts/coord-test-runner.sh . '
        '--base-ref origin/main"}}]}}\n'
        '{"type":"user","message":{"content":[{"type":"tool_result",'
        '"content":"Command running in background (ID: bpcwo3773)"}]}}\n'
        '{"type":"assistant","message":{"content":[{"type":"text",'
        '"text":"The task was already moved to background by the harness "'
        '"(ID: bpcwo3773) since it exceeded 600s. I\'ve kicked off the smoke '
        'test suite."}]}}\n'
        '{"type":"result","subtype":"success",'
        '"result":"Smoke test suite started."}\n'
    )

    @staticmethod
    def _config() -> Config:
        from coord.config import SmokeTestsConfig  # noqa: PLC0415
        from coord.models import Machine, Repo  # noqa: PLC0415

        return Config(
            repos=[Repo(
                name="api", github="acme/api", depends_on=[],
                default_branch="main", test_command="make test",
            )],
            machines=[Machine(
                name="laptop", host="laptop.tail", capabilities=["python"],
                repos=["api"], repo_paths={"api": "/w/api"},
            )],
            smoke_tests=SmokeTestsConfig(auto_queue=True, capability_rules=[]),
        )

    @staticmethod
    def _work_row():
        from coord.models import Assignment  # noqa: PLC0415

        return Assignment(
            machine_name="laptop", repo_name="api", issue_number=2269,
            issue_title="Branch whose suite outruns the ceiling",
            briefing="b", assignment_id="68b67685532f", status="done",
            branch="issue-2269-fix", dispatched_at=0.0, finished_at=1.0,
            type="work",
        )

    def test_ceiling_shaped_mute_legs_stop_within_the_budget(
        self, coord_db, tmp_path
    ) -> None:
        from coord.models import Board  # noqa: PLC0415
        from coord.smoke import (  # noqa: PLC0415
            MUTE_SMOKE_LEG_BUDGET,
            TEST_STATE_BLOCKED,
            dispatch_smoke,
            mute_smoke_legs,
        )
        from coord.state import (  # noqa: PLC0415
            _record_dispatched_assignment_local,
            get_connection,
        )

        reaper = TestSmokeVerdictFailsClosed()
        config = self._config()
        work = self._work_row()
        _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")
        board = Board(completed=[work])

        log_path = tmp_path / "ceiling.log"
        log_path.write_text(self.CEILING_TRANSCRIPT, encoding="utf-8")

        # Stands in for the operator who eventually killed it by hand. Set
        # well above the budget so an unbounded loop is a FAILURE here, not a
        # hang: with the bug present this runs the cap out every time.
        HARD_CAP = MUTE_SMOKE_LEG_BUDGET + 6
        legs_dispatched = 0

        with patch("coord.notify._agent_host", return_value=None):
            for lap in range(HARD_CAP):
                smoke = dispatch_smoke(
                    work, board, config,
                    http_client=_FakeAssignClient(f"smoke-lap{lap}"),
                    diff_lookup=lambda repo, branch: ["coord/agent.py"],
                )
                if smoke is None:
                    break
                legs_dispatched += 1

                # The leg runs, hits the ceiling, and ends mute.
                _record_dispatched_assignment_local(
                    assignment=smoke, repo_github="acme/api"
                )
                transition, record, entry = reaper._make_transition_and_entry(
                    smoke.assignment_id, exit_code=0
                )
                record = dict(record)
                record["review_of_assignment_id"] = work.assignment_id
                entry = dict(entry)
                entry["log_path"] = str(log_path)
                reaper._reap(transition, record, entry)

                # The daemon re-reads the board between ticks; mirror that,
                # and retire the finished leg so the in-flight dedupe
                # (`has_active_followup`) doesn't do the bounding for us —
                # this test must exercise the BUDGET, not the dedupe.
                board.active.remove(smoke)
                smoke.status = "done"
                board.completed.append(smoke)
                row = get_connection().execute(
                    "SELECT test_state, test_reason FROM assignments "
                    "WHERE assignment_id=?",
                    (work.assignment_id,),
                ).fetchone()
                work.test_state = row["test_state"]
                work.test_reason = row["test_reason"]

        assert legs_dispatched <= MUTE_SMOKE_LEG_BUDGET, (
            f"the Test stage dispatched {legs_dispatched} mute legs against "
            f"one work row — the retry budget is {MUTE_SMOKE_LEG_BUDGET}. "
            "This is #2272: a deterministic cause (the 600s Bash ceiling) "
            "re-dispatched indefinitely, billing every lap."
        )
        assert work.test_state == TEST_STATE_BLOCKED, (
            "the loop must end in an explicit terminal state, not merely stop "
            f"— got {work.test_state!r}"
        )
        reason = work.test_reason or ""
        assert mute_smoke_legs(reason) == MUTE_SMOKE_LEG_BUDGET
        assert "smoke legs produced no verdict" in reason
        # It must never resolve as a pass, and never as a statement about the
        # branch: nothing here found fault with the diff.
        assert work.test_state not in ("passed", "failed")

    def test_a_leg_that_does_report_clears_the_tally(
        self, coord_db, tmp_path
    ) -> None:
        """The budget must not leak into healthy rows: one mute leg followed
        by a real verdict resolves normally, with no trace of the tally."""
        from coord.models import Board  # noqa: PLC0415
        from coord.smoke import dispatch_smoke, mute_smoke_legs  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            _record_dispatched_assignment_local,
            get_connection,
        )

        reaper = TestSmokeVerdictFailsClosed()
        config = self._config()
        work = self._work_row()
        _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")
        board = Board(completed=[work])

        mute_log = tmp_path / "mute.log"
        mute_log.write_text(self.CEILING_TRANSCRIPT, encoding="utf-8")
        pass_log = tmp_path / "pass.log"
        pass_log.write_text(
            '{"type":"assistant","message":{"content":[{"type":"text",'
            '"text":"SMOKE: pass"}]}}\n',
            encoding="utf-8",
        )

        with patch("coord.notify._agent_host", return_value=None):
            for lap, log_file in enumerate((mute_log, pass_log)):
                smoke = dispatch_smoke(
                    work, board, config,
                    http_client=_FakeAssignClient(f"smoke-ok{lap}"),
                    diff_lookup=lambda repo, branch: ["coord/agent.py"],
                )
                assert smoke is not None, f"lap {lap} must dispatch"
                _record_dispatched_assignment_local(
                    assignment=smoke, repo_github="acme/api"
                )
                transition, record, entry = reaper._make_transition_and_entry(
                    smoke.assignment_id, exit_code=0
                )
                record = dict(record)
                record["review_of_assignment_id"] = work.assignment_id
                entry = dict(entry)
                entry["log_path"] = str(log_file)
                reaper._reap(transition, record, entry)

                board.active.remove(smoke)
                smoke.status = "done"
                board.completed.append(smoke)
                row = get_connection().execute(
                    "SELECT test_state, test_reason FROM assignments "
                    "WHERE assignment_id=?",
                    (work.assignment_id,),
                ).fetchone()
                work.test_state = row["test_state"]
                work.test_reason = row["test_reason"]

        assert work.test_state == "passed"
        assert mute_smoke_legs(work.test_reason) == 0, (
            "a real verdict must clear the tally, or the next mute leg on a "
            f"later re-test starts with a used budget — got {work.test_reason!r}"
        )


class TestSmokeDispatchClaimReleasedByTerminalTransition:
    """#3920: the `smoke_claims` row a Test-stage leg takes at dispatch is
    released by the leg's own TERMINAL TRANSITION — not merely as a side
    effect of the notification-ledger write (`mark_notified`), which routes
    over HTTP to the board daemon and is stubbed out by several callers.

    `coord.smoke._dispatch_smoke_single_leg` claims ONE fixed partition tag
    per work row, so a claim that outlives its leg silently blocks every
    future Test dispatch for that row: no leg, no verdict, and a `test_state`
    no gate ever resolves.
    """

    @staticmethod
    def _record(assignment_id: str, *, atype: str, title: str,
                parent_id: str | None = None) -> None:
        from coord.models import Assignment  # noqa: PLC0415
        from coord.state import _record_dispatched_assignment_local  # noqa: PLC0415

        _record_dispatched_assignment_local(
            assignment=Assignment(
                assignment_id=assignment_id,
                machine_name="laptop",
                repo_name="api",
                issue_number=42,
                issue_title=title,
                type=atype,
                status="running",
                review_of_assignment_id=parent_id,
                branch="issue-42-fix-thing",
            ),
            repo_github="acme/api",
        )

    @staticmethod
    def _held(work_assignment_id: str, tag: str) -> bool:
        from coord.state import get_connection  # noqa: PLC0415

        return get_connection().execute(
            "SELECT 1 FROM smoke_claims WHERE work_assignment_id=? "
            "AND capability_partition=?",
            (work_assignment_id, tag),
        ).fetchone() is not None

    @staticmethod
    def _transition(assignment_id: str, event: str):
        from coord.notify import Transition  # noqa: PLC0415

        return Transition(
            assignment_id=assignment_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            event=event,
            exit_code=0,
        )

    def _post(self, transition, record, entry) -> None:
        """Drive the real `post_transition` with every GitHub-touching and
        ledger-writing seam stubbed — `mark_notified` included, so only a
        release derived from the transition itself can clear the claim."""
        from coord.notify import post_transition  # noqa: PLC0415

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.post_failure"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.notify._agent_host", return_value=None),
        ):
            post_transition(transition, record, entry)

    def test_single_leg_completion_releases_its_claim(self, coord_db, tmp_path) -> None:
        from coord.notify import EVENT_COMPLETION  # noqa: PLC0415
        from coord.smoke import SINGLE_LEG_SMOKE_PARTITION_TAG  # noqa: PLC0415
        from coord.state import claim_smoke_dispatch  # noqa: PLC0415

        self._record("work-1", atype="work", title="Fix thing")
        self._record(
            "leg-1", atype="smoke", title="[smoke] Fix thing", parent_id="work-1",
        )
        assert claim_smoke_dispatch("work-1", SINGLE_LEG_SMOKE_PARTITION_TAG) is True

        log = tmp_path / "leg-1.log"
        log.write_text(
            '{"type":"assistant","message":{"content":[{"type":"text",'
            '"text":"SMOKE: pass"}]}}\n',
            encoding="utf-8",
        )
        self._post(
            self._transition("leg-1", EVENT_COMPLETION),
            {"repo_github": "acme/api", "type": "smoke",
             "issue_title": "[smoke] Fix thing",
             "review_of_assignment_id": "work-1"},
            {"started_at": 1000.0, "finished_at": 1010.0,
             "branch": "issue-42-fix-thing", "log_path": str(log)},
        )

        assert not self._held("work-1", SINGLE_LEG_SMOKE_PARTITION_TAG), (
            "a completed single-leg Test dispatch left its claim held — the "
            "work row can never be re-tested"
        )

    def test_single_leg_failure_releases_its_claim(self, coord_db) -> None:
        from coord.notify import EVENT_FAILURE  # noqa: PLC0415
        from coord.smoke import SINGLE_LEG_SMOKE_PARTITION_TAG  # noqa: PLC0415
        from coord.state import claim_smoke_dispatch  # noqa: PLC0415

        self._record("work-1", atype="work", title="Fix thing")
        self._record(
            "leg-1", atype="smoke", title="[smoke] Fix thing", parent_id="work-1",
        )
        assert claim_smoke_dispatch("work-1", SINGLE_LEG_SMOKE_PARTITION_TAG) is True

        self._post(
            self._transition("leg-1", EVENT_FAILURE),
            {"repo_github": "acme/api", "type": "smoke",
             "issue_title": "[smoke] Fix thing",
             "review_of_assignment_id": "work-1"},
            {"started_at": 1000.0, "finished_at": 1010.0,
             "branch": "issue-42-fix-thing", "log_path": None,
             "error": "the agent died"},
        )

        assert not self._held("work-1", SINGLE_LEG_SMOKE_PARTITION_TAG), (
            "a leg that died without a verdict left its claim held — #1605's "
            "bounded re-dispatch can never fire"
        )

    def test_fanout_leg_releases_only_its_own_partition(
        self, coord_db, tmp_path
    ) -> None:
        """The release is per-partition: a sibling partition still in flight
        keeps its claim, or one finishing leg would re-open the dispatch race
        for every other partition of the same fan-out."""
        from coord.notify import EVENT_COMPLETION  # noqa: PLC0415
        from coord.smoke import smoke_leg_issue_title  # noqa: PLC0415
        from coord.state import claim_smoke_dispatch  # noqa: PLC0415

        title = smoke_leg_issue_title("Fix thing", ("macos",))
        self._record("work-1", atype="work", title="Fix thing")
        self._record("leg-mac", atype="smoke", title=title, parent_id="work-1")
        assert claim_smoke_dispatch("work-1", "macos") is True
        assert claim_smoke_dispatch("work-1", "gtk") is True

        log = tmp_path / "leg-mac.log"
        log.write_text(
            '{"type":"assistant","message":{"content":[{"type":"text",'
            '"text":"SMOKE: pass"}]}}\n',
            encoding="utf-8",
        )
        self._post(
            self._transition("leg-mac", EVENT_COMPLETION),
            {"repo_github": "acme/api", "type": "smoke",
             "issue_title": title, "review_of_assignment_id": "work-1"},
            {"started_at": 1000.0, "finished_at": 1010.0,
             "branch": "issue-42-fix-thing", "log_path": str(log)},
        )

        assert not self._held("work-1", "macos")
        assert self._held("work-1", "gtk"), (
            "a finishing leg released a SIBLING partition's claim — that "
            "partition's own in-flight dispatch is no longer serialized"
        )

    def test_non_smoke_terminal_transition_releases_nothing(
        self, coord_db, tmp_path
    ) -> None:
        """The gate can fail: a WORK row's own completion must leave the
        smoke claim keyed on it alone. A leg is still in flight — only the
        leg's terminal transition proves otherwise."""
        from coord.notify import EVENT_COMPLETION  # noqa: PLC0415
        from coord.smoke import SINGLE_LEG_SMOKE_PARTITION_TAG  # noqa: PLC0415
        from coord.state import claim_smoke_dispatch  # noqa: PLC0415

        self._record("work-1", atype="work", title="Fix thing")
        assert claim_smoke_dispatch("work-1", SINGLE_LEG_SMOKE_PARTITION_TAG) is True

        log = tmp_path / "work-1.log"
        log.write_text("done\n", encoding="utf-8")
        self._post(
            self._transition("work-1", EVENT_COMPLETION),
            {"repo_github": "acme/api", "type": "work", "issue_title": "Fix thing"},
            {"started_at": 1000.0, "finished_at": 1010.0,
             "branch": "issue-42-fix-thing", "log_path": str(log)},
        )

        assert self._held("work-1", SINGLE_LEG_SMOKE_PARTITION_TAG), (
            "a non-smoke row's terminal transition released a smoke-dispatch "
            "claim — the dedupe window is open while the leg still runs"
        )


class TestConfirmedPassVerdictSignalKill:
    """#2527: a confirmation subprocess killed by an external signal (a
    `coord-agent`/`coord-serve` restart landing mid-run, a manual `kill`, ...)
    must be treated as inconclusive, exactly like `subprocess.TimeoutExpired`
    already is — never as a refutation.

    `_confirmed_pass_verdict` branches purely on `ConfirmationResult`'s
    `.refuted` / `.baseline_red` / `.confirmed` / `.inconclusive` properties,
    so a stubbed `_run_pass_confirmation` returning a `KIND_SIGNAL` result
    (coord/confirm_test.py's new classification for a negative returncode) is
    enough to pin the notify-side outcome without spinning up a real
    subprocess.
    """

    def _transition(self):
        from coord.notify import Transition, EVENT_COMPLETION  # noqa: PLC0415

        return Transition(
            assignment_id="work-1",
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            event=EVENT_COMPLETION,
            exit_code=0,
        )

    def test_signal_killed_confirmation_is_unconfirmed_not_failed(self) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415

        killed = ct.ConfirmationResult(
            kind=ct.KIND_SIGNAL,
            reason=(
                "confirmation suite command was killed by signal 15 (exit "
                "-15) rather than running to completion — like a timeout, a "
                "command that never finished says nothing about the branch, "
                "so this is not a refutation (#2527)"
            ),
            returncode=-15,
        )
        entry = {"branch": "issue-42-fix-thing"}

        with patch(
            "coord.notify._run_pass_confirmation", return_value=killed,
        ):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), entry, "work-1", claim_reason="SMOKE: pass",
            )

        assert state == "passed", (
            "a signal-killed confirmation subprocess never ran to completion "
            f"— it must fall back to the worker's own claim, not fail closed "
            f"(got state={state!r}, reason={reason!r})"
        )
        assert "REFUTED" not in reason
        assert "UNCONFIRMED" in reason
        assert confirmation == ct.TEST_CONFIRMATION_UNCONFIRMED, (
            "#3357: the machine-readable field must agree with the prose — "
            f"got {confirmation!r}"
        )

    def test_exit_127_confirmation_is_also_unconfirmed_not_failed(self) -> None:
        """#2596's acceptance explicitly names exit 127 alongside SIGTERM: a
        missing toolchain (`command not found`) is `KIND_INFRA`, and
        `_confirmed_pass_verdict` must treat it exactly like `KIND_SIGNAL` —
        fall back to the worker's claim, never flip the gate to `failed`."""
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415

        missing_toolchain = ct.ConfirmationResult(
            kind=ct.KIND_INFRA,
            reason=(
                "confirmation could not run the suite command (exit 127): "
                "the toolchain is missing on this machine, so the suite "
                "never executed and NOTHING was learned about the branch — "
                "falling back to the worker's own claim (#1814)"
            ),
            returncode=127,
        )
        entry = {"branch": "issue-42-fix-thing"}

        with patch(
            "coord.notify._run_pass_confirmation", return_value=missing_toolchain,
        ):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), entry, "work-1", claim_reason="SMOKE: pass",
            )

        assert state == "passed", (
            f"exit 127 never ran the suite — it must fall back to the "
            f"worker's own claim, not fail closed (got state={state!r}, "
            f"reason={reason!r})"
        )
        assert "REFUTED" not in reason
        assert "UNCONFIRMED" in reason
        assert confirmation == ct.TEST_CONFIRMATION_UNCONFIRMED


class TestConfirmedPassVerdictPostApprovalReconcile:
    """#2579: a #2464 confirmation that REFUTES a pass claim on a work row
    whose review has *already* rendered a terminal ``"approve"`` verdict must
    not be recorded as a plain ``"failed"`` — every automatic fix-dispatch
    door (`coord/drive.py`'s ``_decide_test``, `coord/commands/
    plan_followup.py`'s `fix` gate) keys off that literal string, so a plain
    ``"failed"`` here is indistinguishable from an ordinary Test-stage
    failure and gets silently bounced to a fix worker as if a human reviewer
    hadn't already signed off on the exact code being refuted (the #2528
    race: review dispatch is gated on `test_state`, not on this out-of-band
    confirmation, so approval can land before the confirmation does).

    A row with no review verdict yet, or a non-terminal / `request-changes`
    verdict, must keep exactly today's behaviour — plain `"failed"` — so
    this must not widen into a general suppression of refutations.
    """

    def _transition(self):
        from coord.notify import Transition, EVENT_COMPLETION  # noqa: PLC0415

        return Transition(
            assignment_id="smoke-1",
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            event=EVENT_COMPLETION,
            exit_code=0,
        )

    def _record_work(self, assignment_id: str) -> None:
        from coord.models import Assignment
        from coord.state import _record_dispatched_assignment_local  # noqa: PLC0415

        work = Assignment(
            assignment_id=assignment_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title="Fix thing",
            type="work",
            status="done",
            branch="issue-42-fix-thing",
        )
        _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

    def _refuted_result(self):
        from coord import confirm_test as ct  # noqa: PLC0415

        return ct.ConfirmationResult(
            kind=ct.KIND_SUITE,
            reason="the independently-run suite command FAILED (exit 1)",
            returncode=1,
        )

    def test_refutation_after_an_approved_review_is_not_recorded_failed(
        self, coord_db,
    ) -> None:
        from coord.notify import (  # noqa: PLC0415
            TEST_STATE_CONTESTED,
            _confirmed_pass_verdict,
        )
        from coord.state import record_work_review_verdict  # noqa: PLC0415

        self._record_work("work-1")
        record_work_review_verdict("work-1", "approve")

        with patch(
            "coord.notify._run_pass_confirmation",
            return_value=self._refuted_result(),
        ):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), {"branch": "issue-42-fix-thing"}, "work-1",
                claim_reason="worker self-recorded via `coord test` (#2217)",
            )

        assert state == TEST_STATE_CONTESTED, (
            "a refutation contradicting an ALREADY-APPROVED review must not "
            f"be recorded as a plain 'failed' — got {state!r}"
        )
        assert state != "failed"
        assert state not in ("passed", "skipped"), (
            "the merge gate must still refuse this row — only "
            "test_state in ('passed', 'skipped') satisfies it"
        )
        assert "#2579" in reason
        assert "approve" in reason.lower()
        assert "the independently-run suite command FAILED" in reason, (
            "the confirmation's own reason must still be quoted, not "
            f"replaced: {reason!r}"
        )
        from coord import confirm_test as ct  # noqa: PLC0415

        assert confirmation == ct.TEST_CONFIRMATION_REFUTED, (
            "#3357: a REAL run refuted this claim, whether the resulting "
            f"test_state is 'failed' or CONTESTED — got {confirmation!r}"
        )

    def test_refutation_with_no_review_yet_keeps_todays_failed_behaviour(
        self, coord_db,
    ) -> None:
        """No `record_work_review_verdict` call at all — the common case,
        completely unaffected by #2579."""
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415

        self._record_work("work-2")

        with patch(
            "coord.notify._run_pass_confirmation",
            return_value=self._refuted_result(),
        ):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), {"branch": "issue-42-fix-thing"}, "work-2",
                claim_reason="worker self-recorded via `coord test` (#2217)",
            )

        assert state == "failed"
        assert "REFUTED" in reason

        from coord import confirm_test as ct  # noqa: PLC0415

        assert confirmation == ct.TEST_CONFIRMATION_REFUTED

    def test_refutation_with_a_request_changes_review_keeps_todays_failed_behaviour(
        self, coord_db,
    ) -> None:
        """A non-terminal-approved verdict (`request-changes`) must not
        widen the #2579 reconciliation into a general suppression of
        refutations — only a terminal APPROVE does."""
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415
        from coord.state import record_work_review_verdict  # noqa: PLC0415

        self._record_work("work-3")
        record_work_review_verdict("work-3", "request-changes")

        with patch(
            "coord.notify._run_pass_confirmation",
            return_value=self._refuted_result(),
        ):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), {"branch": "issue-42-fix-thing"}, "work-3",
                claim_reason="worker self-recorded via `coord test` (#2217)",
            )

        assert state == "failed"
        assert "REFUTED" in reason

        from coord import confirm_test as ct  # noqa: PLC0415

        assert confirmation == ct.TEST_CONFIRMATION_REFUTED


class TestConfirmedPassVerdictConfirmationField:
    """#3357: `_confirmed_pass_verdict`'s THIRD return value —
    ``test_confirmation`` — must carry, as a machine-readable field, the exact
    distinction that used to live only as English prose inside
    ``test_reason``: "passed, independently confirmed" vs. "passed, because
    nobody could check" are both recorded as ``test_state="passed"`` (#2464's
    fallback direction is deliberately unchanged), but grocery-list#36 is
    what happens when nothing besides free text tells them apart downstream.
    """

    def _transition(self):
        from coord.notify import Transition, EVENT_COMPLETION  # noqa: PLC0415

        return Transition(
            assignment_id="work-1",
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            event=EVENT_COMPLETION,
            exit_code=0,
        )

    def test_a_real_confirmed_pass_is_marked_confirmed(self) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415

        confirmed = ct.ConfirmationResult(
            kind=ct.KIND_OK,
            reason="independently re-ran `pytest` at origin/issue-42-fix and it passed",
            returncode=0,
        )
        entry = {"branch": "issue-42-fix-thing"}

        with patch("coord.notify._run_pass_confirmation", return_value=confirmed):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), entry, "work-1", claim_reason="SMOKE: pass",
            )

        assert state == "passed"
        assert "independently confirmed" in reason
        assert confirmation == ct.TEST_CONFIRMATION_CONFIRMED, (
            f"a real, completed, green run must record CONFIRMED provenance "
            f"— got {confirmation!r}"
        )

    def test_baseline_red_confirmation_is_marked_baseline_red_not_confirmed(
        self,
    ) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415

        baseline_red = ct.ConfirmationResult(
            kind=ct.KIND_BASELINE_RED,
            reason=(
                "confirmation ran the suite command and it failed (exit 1), "
                "but every failure reproduces on the merge-base (#2170)"
            ),
            returncode=1,
        )
        entry = {"branch": "issue-42-fix-thing"}

        with patch(
            "coord.notify._run_pass_confirmation", return_value=baseline_red,
        ):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), entry, "work-1", claim_reason="SMOKE: pass",
            )

        assert state == "skipped"
        assert confirmation == ct.TEST_CONFIRMATION_BASELINE_RED, (
            "a real run that only proved the BASE is red, not the branch, "
            f"must not be conflated with a confirmed pass — got {confirmation!r}"
        )

    def test_confirmed_provenance_actually_lands_on_the_board_row(
        self, coord_db,
    ) -> None:
        """End-to-end: the `record_test_verdict` call `_record_smoke_verdict`
        makes must persist `test_confirmation`, not just compute it — a
        caller reading `coord.state.load_assignment_test_confirmation` (or
        `coord gates`) after the fact must see the real value, not None."""
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.models import Assignment
        from coord.state import (  # noqa: PLC0415
            _record_dispatched_assignment_local,
            load_assignment_test_confirmation,
            record_test_verdict,
        )

        work = Assignment(
            assignment_id="work-9",
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            issue_title="Fix thing",
            type="work",
            status="done",
            branch="issue-42-fix-thing",
        )
        _record_dispatched_assignment_local(assignment=work, repo_github="acme/api")

        record_test_verdict(
            assignment_id="work-9",
            test_state="passed",
            test_reason="SMOKE: pass — UNCONFIRMED: no independent re-run was possible",
            test_confirmation=ct.TEST_CONFIRMATION_UNCONFIRMED,
        )

        assert (
            load_assignment_test_confirmation("work-9")
            == ct.TEST_CONFIRMATION_UNCONFIRMED
        )


class TestPlainRunnerPassIsConfirmedNotUnconfirmed3693:
    """#3693: a #3673 plain-runner leg's `SMOKE: pass` is the agent's own
    direct observation of the exit code, not a `claude -p` session's
    self-report — so it must never be stamped `UNCONFIRMED` (that text
    claims "this verdict rests on the worker's own report", which is false
    here: there is no worker self-report to rest on at all).
    """

    def _transition(self):
        from coord.notify import Transition, EVENT_COMPLETION  # noqa: PLC0415

        return Transition(
            assignment_id="work-1",
            machine_name="laptop",
            repo_name="api",
            issue_number=42,
            event=EVENT_COMPLETION,
            exit_code=0,
        )

    def test_plain_runner_pass_records_confirmed_with_no_unconfirmed_text(
        self,
    ) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415

        entry = {
            "branch": "issue-42-fix-thing",
            "spec": {"plain_runner": True},
        }

        with patch(
            "coord.notify._run_pass_confirmation",
        ) as mock_confirm:
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), entry, "work-1", claim_reason="SMOKE: pass",
            )

        assert state == "passed"
        assert confirmation == ct.TEST_CONFIRMATION_CONFIRMED, (
            "a plain-runner exit code is a direct observation, not a "
            f"self-report — it must never be recorded UNCONFIRMED, got "
            f"{confirmation!r}"
        )
        assert "UNCONFIRMED" not in reason, (
            f"the plain-runner outcome must not read like 'nobody checked' "
            f"— got {reason!r}"
        )
        mock_confirm.assert_not_called(), (
            "there is no worker self-report to confirm for a plain-runner "
            "leg — the #2464 re-run must be skipped entirely, not merely "
            "overridden after running"
        )

    def test_entry_missing_spec_is_not_treated_as_plain_runner(self) -> None:
        """An entry predating #3673 (no `spec` key at all) must fall back
        to exactly today's (pre-#3693) behaviour — "can't tell" reads as
        "not a plain-runner leg", never a crash."""
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415

        entry = {"branch": "issue-42-fix-thing"}

        with patch("coord.notify._run_pass_confirmation", return_value=None):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), entry, "work-1", claim_reason="SMOKE: pass",
            )

        assert state == "passed"
        assert confirmation == ct.TEST_CONFIRMATION_UNCONFIRMED
        assert "UNCONFIRMED" in reason


class TestUnconfirmedReasonNamesConfirmingHost3693:
    """#3693: when a real `claude -p` leg's pass genuinely cannot be
    confirmed, the reason must name the HOST THAT TRIED the re-run — never
    the ambiguous "this machine", which a human reading only the board row
    cannot tell apart from the Test-stage machine the leg ran on (the
    quadraui#1494/#1495 misread: a healthy `macmini` leg read UNCONFIRMED
    and was mistaken for a `macmini` fault, when the real story was that
    `dellserver` — the confirming host — couldn't build the repo at all).
    """

    def _transition(self):
        from coord.notify import Transition, EVENT_COMPLETION  # noqa: PLC0415

        return Transition(
            assignment_id="work-1",
            machine_name="macmini",
            repo_name="api",
            issue_number=42,
            event=EVENT_COMPLETION,
            exit_code=0,
        )

    def test_unconfirmed_reason_names_the_confirming_host_not_this_machine(
        self,
    ) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _confirmed_pass_verdict  # noqa: PLC0415

        entry = {"branch": "issue-42-fix-thing"}

        with (
            patch("coord.notify._run_pass_confirmation", return_value=None),
            patch(
                "coord.notify._confirming_host_label",
                return_value="dellserver",
            ),
        ):
            state, reason, confirmation = _confirmed_pass_verdict(
                self._transition(), entry, "work-1", claim_reason="SMOKE: pass",
            )

        assert state == "passed"
        assert confirmation == ct.TEST_CONFIRMATION_UNCONFIRMED, (
            "an LLM-leg pass with no confirmation available must still "
            f"record unconfirmed — got {confirmation!r}"
        )
        assert "UNCONFIRMED" in reason
        assert "dellserver" in reason, (
            "the reason must name the confirming host so it can't be "
            f"misread as a fault in the Test-stage machine — got {reason!r}"
        )
        assert "on this machine" not in reason, (
            "the ambiguous 'this machine' phrasing conflates the "
            "confirming host with the Test-stage machine (quadraui#1494/"
            f"#1495) — got {reason!r}"
        )


class TestNativeUnverifiedDowngrade3455:
    """#3455 review: the whole prior fix was advisory-only — it never
    changed the recorded verdict, only the briefing text the worker was
    asked (but not required) to echo back. `_downgrade_for_native_
    unverified` and `_native_unverified_capabilities` are what actually
    close that gap: a PASS claim on a machine that only declares the bare
    side of a required native-only capability must record a genuinely
    distinct, machine-readable `test_confirmation`
    (`TEST_CONFIRMATION_NATIVE_UNVERIFIED`) regardless of the worker's own
    marker text.
    """

    def test_downgrade_overrides_a_confirmed_pass(self) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _downgrade_for_native_unverified  # noqa: PLC0415

        state, reason, confirmation = _downgrade_for_native_unverified(
            "passed", "independently confirmed", ct.TEST_CONFIRMATION_CONFIRMED,
            ["windows"],
        )
        assert state == "passed"
        assert confirmation == ct.TEST_CONFIRMATION_NATIVE_UNVERIFIED
        assert "NOT NATIVELY VERIFIED" in reason
        assert "windows" in reason
        # #2464's own story must not be silently discarded — it's appended,
        # not replaced.
        assert "independently confirmed" in reason

    def test_downgrade_is_a_noop_without_native_unverified_caps(self) -> None:
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _downgrade_for_native_unverified  # noqa: PLC0415

        result = _downgrade_for_native_unverified(
            "passed", "confirmed", ct.TEST_CONFIRMATION_CONFIRMED, [],
        )
        assert result == ("passed", "confirmed", ct.TEST_CONFIRMATION_CONFIRMED)

        result_none = _downgrade_for_native_unverified(
            "passed", "confirmed", ct.TEST_CONFIRMATION_CONFIRMED, None,
        )
        assert result_none == ("passed", "confirmed", ct.TEST_CONFIRMATION_CONFIRMED)

    def test_downgrade_never_touches_a_non_passed_state(self) -> None:
        """A real failure/contest/baseline-red already carries more urgent,
        more specific information — this must never overwrite it."""
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.notify import _downgrade_for_native_unverified  # noqa: PLC0415

        for state, confirmation in (
            ("failed", ct.TEST_CONFIRMATION_REFUTED),
            (notify_mod.TEST_STATE_CONTESTED, ct.TEST_CONFIRMATION_REFUTED),
            ("skipped", ct.TEST_CONFIRMATION_BASELINE_RED),
        ):
            result = _downgrade_for_native_unverified(
                state, "some reason", confirmation, ["windows"],
            )
            assert result == (state, "some reason", confirmation)

    def test_native_unverified_capabilities_fails_open_without_config(self) -> None:
        """No loadable `coordinator.yml` (the default test environment) must
        never invent a downgrade — see every other diagnostic in this
        module's fail-open convention."""
        from coord.notify import (  # noqa: PLC0415
            Transition, EVENT_COMPLETION, _native_unverified_capabilities,
        )

        transition = Transition(
            assignment_id="smoke-1", machine_name="dell64", repo_name="quadraui",
            issue_number=1, event=EVENT_COMPLETION, exit_code=0,
        )
        with patch(
            "coord.config.load",
            side_effect=FileNotFoundError("no coordinator.yml"),
        ):
            assert _native_unverified_capabilities(
                transition, {"branch": "issue-1-fix"},
            ) == []

    def test_native_unverified_capabilities_flags_a_wsl_windows_machine(
        self,
    ) -> None:
        from coord.config import SmokeTestsConfig  # noqa: PLC0415
        from coord.notify import (  # noqa: PLC0415
            Transition, EVENT_COMPLETION, _native_unverified_capabilities,
        )

        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", requires=["windows"])],
            machines=[
                Machine(
                    name="dell64", host="dell64.tail", repos=["quadraui"],
                    capabilities=["gtk", "windows"],
                ),
            ],
            smoke_tests=SmokeTestsConfig(native_execution_capabilities=["windows"]),
        )
        transition = Transition(
            assignment_id="smoke-1", machine_name="dell64", repo_name="quadraui",
            issue_number=1, event=EVENT_COMPLETION, exit_code=0,
        )
        with (
            patch("coord.config.load", return_value=cfg),
            patch("coord.smoke._fetch_touched_files", return_value=["src/x.rs"]),
        ):
            assert _native_unverified_capabilities(
                transition, {"branch": "issue-1-fix"},
            ) == ["windows"]

    def test_native_unverified_capabilities_empty_for_a_native_machine(
        self,
    ) -> None:
        from coord.config import SmokeTestsConfig  # noqa: PLC0415
        from coord.notify import (  # noqa: PLC0415
            Transition, EVENT_COMPLETION, _native_unverified_capabilities,
        )

        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", requires=["windows"])],
            machines=[
                Machine(
                    name="realwin", host="realwin.tail", repos=["quadraui"],
                    capabilities=["gtk", "windows", "windows-native"],
                ),
            ],
            smoke_tests=SmokeTestsConfig(native_execution_capabilities=["windows"]),
        )
        transition = Transition(
            assignment_id="smoke-1", machine_name="realwin", repo_name="quadraui",
            issue_number=1, event=EVENT_COMPLETION, exit_code=0,
        )
        with (
            patch("coord.config.load", return_value=cfg),
            patch("coord.smoke._fetch_touched_files", return_value=["src/x.rs"]),
        ):
            assert _native_unverified_capabilities(
                transition, {"branch": "issue-1-fix"},
            ) == []

    def test_smoke_pass_marker_on_wsl_windows_machine_records_native_unverified(
        self, coord_db,
    ) -> None:
        """End-to-end (#3455 review's own bar: "exercise the actual recorded
        outcome, not just the briefing text"): a `SMOKE: pass` marker from a
        machine that is native-unverified for a required capability must
        land on the board as `test_confirmation=native_unverified`, NOT a
        plain `confirmed`/`unconfirmed` — even though the worker here prints
        a bare `SMOKE: pass` with no caveat at all, proving the fix does not
        depend on worker cooperation."""
        from coord import confirm_test as ct  # noqa: PLC0415
        from coord.config import SmokeTestsConfig  # noqa: PLC0415
        from coord.models import Assignment
        from coord.notify import post_transition  # noqa: PLC0415
        from coord.state import (  # noqa: PLC0415
            _record_dispatched_assignment_local,
            load_assignment_test_confirmation,
            load_assignment_test_state,
        )

        work = Assignment(
            assignment_id="work-3455",
            machine_name="dell64",
            repo_name="quadraui",
            issue_number=1077,
            issue_title="win dialog fix",
            type="work",
            status="done",
            branch="issue-1077-fix",
        )
        _record_dispatched_assignment_local(assignment=work, repo_github="acme/quadraui")
        smoke = Assignment(
            assignment_id="smoke-3455",
            machine_name="dell64",
            repo_name="quadraui",
            issue_number=1077,
            issue_title="[smoke] win dialog fix",
            type="smoke",
            status="running",
            review_of_assignment_id="work-3455",
            branch="issue-1077-fix",
        )
        _record_dispatched_assignment_local(assignment=smoke, repo_github="acme/quadraui")

        from coord.notify import Transition, EVENT_COMPLETION  # noqa: PLC0415

        transition = Transition(
            assignment_id="smoke-3455",
            machine_name="dell64",
            repo_name="quadraui",
            issue_number=1077,
            event=EVENT_COMPLETION,
            exit_code=0,
        )
        record = {
            "repo_github": "acme/quadraui",
            "type": "smoke",
            "review_of_assignment_id": "work-3455",
        }
        entry = {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": "issue-1077-fix",
            "log_path": None,
        }

        from coord.progress import SmokeVerdict  # noqa: PLC0415

        cfg = Config(
            repos=[Repo(name="quadraui", github="acme/quadraui", requires=["windows"])],
            machines=[
                Machine(
                    name="dell64", host="dell64.tail", repos=["quadraui"],
                    capabilities=["gtk", "windows"],
                ),
            ],
            smoke_tests=SmokeTestsConfig(native_execution_capabilities=["windows"]),
        )

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch(
                "coord.notify._smoke_worker_verdict",
                return_value=SmokeVerdict(kind="pass", reason=""),
            ),
            patch("coord.config.load", return_value=cfg),
            patch("coord.smoke._fetch_touched_files", return_value=["src/win.rs"]),
            # #2464's own out-of-band re-run is irrelevant to what THIS test
            # checks (the #3455 native-verification downgrade) — force the
            # "no confirmation possible" arm so the base test_confirmation
            # would otherwise be UNCONFIRMED, making the downgrade
            # unambiguous in the assertion below.
            patch("coord.notify._run_pass_confirmation", return_value=None),
        ):
            post_transition(transition, record, entry)

        assert load_assignment_test_state("work-3455") == "passed"
        assert (
            load_assignment_test_confirmation("work-3455")
            == ct.TEST_CONFIRMATION_NATIVE_UNVERIFIED
        ), (
            "a SMOKE: pass from a WSL-hosted `windows` machine must never "
            "record as a plain confirmed/unconfirmed pass (#3455)"
        )


class _FakeAssignClient:
    """Minimal agent stand-in for `dispatch_smoke`: /health has no
    `tool_versions` (the #1570 D probe fails open) and /assign returns an id."""

    def __init__(self, assignment_id: str) -> None:
        self._id = assignment_id
        self.calls: list[str] = []

    class _Resp:
        def __init__(self, payload: dict) -> None:
            self._p = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self._p

    def post(self, url, *, json, timeout):
        self.calls.append(url)
        return self._Resp({"id": self._id})

    def get(self, url, *, timeout):
        return self._Resp({})


# ── #3349 review: `post_transition`'s conflict-fix completion arm must ──────
# read the stale-rebase-mismatch marker, mirroring the SEMANTIC marker ──────


class TestConflictFixCompletionStaleRebaseMismatch:
    """`coord notify` is the routinely-scheduled path for a conflict-fix
    completion (unlike the full `reconcile()`, which only `coord resume`
    calls) — see the identical #2565 rationale on the SEMANTIC-marker check
    a few lines above this one in `coord/notify.py`. Before this fix, the
    conflict-fix completion arm here only checked for the SEMANTIC marker;
    a stale-rebase worker (dispatched for `merge_gate_checks_stale`, #3349)
    that correctly refused to push and left a `STALE_REBASE_MISMATCH_MARKER`
    STUCK line instead was misread as a resolved rebase and the merge entry
    was silently reset to PENDING via `on_conflict_fix_done(succeeded=True)`."""

    def _transition(self, assignment_id: str = "fix-1") -> "notify_mod.Transition":
        from coord.notify import EVENT_COMPLETION, Transition
        return Transition(
            assignment_id=assignment_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=7,
            event=EVENT_COMPLETION,
            exit_code=0,
        )

    def _record(self) -> dict:
        return {
            "repo_github": "acme/api",
            "type": "conflict-fix",
            "review_of_assignment_id": "merge-1",
        }

    def _entry(self, log_path: str) -> dict:
        return {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": "issue-7-thing",
            "log_path": log_path,
        }

    def test_stale_rebase_marker_downgrades_succeeded_and_flags_mismatch(
        self, tmp_path: Path,
    ) -> None:
        from coord.conflict_fix import STALE_REBASE_MISMATCH_MARKER
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before abc123, "
            "after def456 differ\n"
        )

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["parent_assignment_id"] == "merge-1"
        assert kwargs["succeeded"] is False
        assert kwargs["semantic"] is False
        assert kwargs["stale_rebase_mismatch"] is True
        assert "patch-id before abc123, after def456 differ" in (
            kwargs["stuck_summary"] or ""
        )

    def test_no_marker_still_reports_succeeded(self, tmp_path: Path) -> None:
        """The overwhelming common case — a real rebase-and-push, no marker
        in the log — is unaffected: the entry still re-enqueues as before."""
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebase started\nSTATUS: pushed\n")

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["succeeded"] is True
        assert kwargs["semantic"] is False
        assert kwargs["stale_rebase_mismatch"] is False

    def test_now_loads_board_and_config_for_the_ordinary_escalation(
        self, tmp_path: Path,
    ) -> None:
        """#3444: a `stale-rebase-mismatch` verdict now escalates to the
        ORDINARY conflict-fix path inside `on_conflict_fix_done`
        (`_try_ordinary_escalation_after_stale_mismatch`), which needs
        `board`/`config` to dispatch. Before this fix this arm passed
        `board=None, config=None` unconditionally (comment: "no board/
        config needed here... goes straight to HUMAN_REQUIRED") — on
        `coord notify`'s post_transition path (the "operationally
        dominant" path per the #2565 comment above), that alone would have
        reproduced #3444's exact bug even after `reconcile.py` was fixed."""
        from coord.conflict_fix import STALE_REBASE_MISMATCH_MARKER
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before abc123, "
            "after def456 differ\n"
        )

        sentinel_board = object()
        sentinel_config = object()
        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.board_service.read_board", return_value=sentinel_board),
            patch("coord.config.load", return_value=sentinel_config),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["stale_rebase_mismatch"] is True
        assert kwargs["board"] is sentinel_board
        assert kwargs["config"] is sentinel_config

    def test_swallows_board_load_failure_for_the_ordinary_escalation(
        self, tmp_path: Path,
    ) -> None:
        """A board/config load failure here must not crash `coord notify` —
        it falls back to `None`/`None`, which makes the escalation attempt
        inside `on_conflict_fix_done` a no-op and the entry still lands on
        HUMAN_REQUIRED, exactly like before #3444."""
        from coord.conflict_fix import STALE_REBASE_MISMATCH_MARKER
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {STALE_REBASE_MISMATCH_MARKER} patch-id before abc123, "
            "after def456 differ\n"
        )

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.board_service.read_board", side_effect=Exception("no board")),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["stale_rebase_mismatch"] is True
        assert kwargs["board"] is None
        assert kwargs["config"] is None

    def test_semantic_marker_takes_precedence_and_skips_stale_rebase_check(
        self, tmp_path: Path,
    ) -> None:
        """The two markers are mutually exclusive per real dispatch, but the
        detection code checks stale-rebase only `if not semantic` — pin that
        short-circuit so a semantic verdict is never also reported as a
        stale-rebase mismatch."""
        from coord.conflict_fix import SEMANTIC_STUCK_MARKER
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text(
            f"STUCK: {SEMANTIC_STUCK_MARKER} src/foo.py:1-9 — both sides "
            "rewrote parse_args() differently\n"
        )

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.board_service.read_board", side_effect=Exception("no board")),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["succeeded"] is False
        assert kwargs["semantic"] is True
        assert kwargs["stale_rebase_mismatch"] is False

    def test_forwards_the_log_location_for_the_head_unmoved_explanation(
        self, tmp_path: Path,
    ) -> None:
        """#3870: on the no-marker path — the one that reaches the
        head-unmoved check — `on_conflict_fix_done` needs the finished
        leg's transcript location to say WHY a leg that never pushed ended
        anyway. `coord notify` is the routinely-scheduled path, so it must
        hand both over, not just `reconcile()`."""
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text("STATUS: rebase started\nWaiting for the gate.\n")

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.notify._agent_host", return_value="laptop-host"),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["succeeded"] is True
        assert kwargs["fix_log_path"] == str(log)
        assert kwargs["fix_agent_host"] == "laptop-host"


# ── #3462: the conflict-fix completion arm must read the already-upstream ───
# marker BEFORE the stale-rebase-mismatch marker, and must never frame it ────
# as a genuine content conflict ──────────────────────────────────────────────


class TestConflictFixCompletionAlreadyUpstream:
    """Mirrors `TestConflictFixCompletionStaleRebaseMismatch` above, but for
    the case where a stale-rebase worker finds the branch's content already
    fully present on the target (#3462) — landed via another change, maybe
    with extra tests. That is NOT a conflict of any kind, so it must be
    reported distinctly from a plain mismatch and never escalate to the
    ordinary conflict-fix path."""

    def _transition(self, assignment_id: str = "fix-1") -> "notify_mod.Transition":
        from coord.notify import EVENT_COMPLETION, Transition
        return Transition(
            assignment_id=assignment_id,
            machine_name="laptop",
            repo_name="api",
            issue_number=7,
            event=EVENT_COMPLETION,
            exit_code=0,
        )

    def _record(self) -> dict:
        return {
            "repo_github": "acme/api",
            "type": "conflict-fix",
            "review_of_assignment_id": "merge-1",
        }

    def _entry(self, log_path: str) -> dict:
        return {
            "started_at": 1000.0,
            "finished_at": 1010.0,
            "branch": "issue-7-thing",
            "log_path": log_path,
        }

    def test_already_upstream_marker_downgrades_succeeded_and_skips_mismatch(
        self, tmp_path: Path,
    ) -> None:
        from coord.conflict_fix import ALREADY_UPSTREAM_MARKER
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {ALREADY_UPSTREAM_MARKER} — merge-tree matches target, "
            "branch adds nothing\n"
        )

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["parent_assignment_id"] == "merge-1"
        assert kwargs["succeeded"] is False
        assert kwargs["semantic"] is False
        assert kwargs["already_upstream"] is True
        assert kwargs["stale_rebase_mismatch"] is False
        assert "merge-tree matches target, branch adds nothing" in (
            kwargs["stuck_summary"] or ""
        )

    def test_semantic_marker_takes_precedence_and_skips_already_upstream_check(
        self, tmp_path: Path,
    ) -> None:
        """Mirrors the semantic-precedence test for the plain mismatch
        marker: the already-upstream check only runs `if not semantic`."""
        from coord.conflict_fix import SEMANTIC_STUCK_MARKER
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text(
            f"STUCK: {SEMANTIC_STUCK_MARKER} src/foo.py:1-9 — both sides "
            "rewrote parse_args() differently\n"
        )

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.board_service.read_board", side_effect=Exception("no board")),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["succeeded"] is False
        assert kwargs["semantic"] is True
        assert kwargs["already_upstream"] is False
        assert kwargs["stale_rebase_mismatch"] is False

    def test_already_upstream_takes_precedence_over_mismatch_marker(
        self, tmp_path: Path,
    ) -> None:
        """A log carrying both markers (shouldn't happen per the briefing,
        but detection order must be defensive) resolves to already-upstream,
        not the plain mismatch — #3462 fix mandates checking
        `ALREADY_UPSTREAM_MARKER` first."""
        from coord.conflict_fix import (
            ALREADY_UPSTREAM_MARKER,
            STALE_REBASE_MISMATCH_MARKER,
        )
        from coord.notify import post_transition

        log = tmp_path / "worker.log"
        log.write_text(
            "STATUS: rebase started\n"
            f"STUCK: {ALREADY_UPSTREAM_MARKER} then also mentions "
            f"{STALE_REBASE_MISMATCH_MARKER} defensively\n"
        )

        with (
            patch("coord.notify.post_completion"),
            patch("coord.notify.mark_notified"),
            patch("coord.notify._capture_cost"),
            patch("coord.notify._capture_smoke_tests"),
            patch("coord.notify._capture_completion_summary"),
            patch("coord.notify._capture_claude_session_id"),
            patch("coord.reconcile.on_conflict_fix_done") as mock_done,
        ):
            post_transition(self._transition(), self._record(), self._entry(str(log)))

        mock_done.assert_called_once()
        kwargs = mock_done.call_args.kwargs
        assert kwargs["already_upstream"] is True
        assert kwargs["stale_rebase_mismatch"] is False


class TestEnsureStalledRootPush:
    """#4264: :func:`coord.notify.ensure_stalled_root_push` — the
    delivery half of the stalled-root guarantee, driven with a fake
    notifier so no real ntfy/network is ever involved."""

    def _row(self, key: str = "quadraui#2695", cause: str = "premise-refusal"):
        from coord.board_doctor import StuckRow

        return StuckRow(
            queue="drive-queue", key=key, state="blocked", cause=cause,
            confidence="high", evidence=("blocked for 8h",),
        )

    def test_an_undelivered_root_produces_one_push(self) -> None:
        calls: list[tuple[str, str]] = []

        result = notify_mod.ensure_stalled_root_push(
            self._row(),
            blocked_dependents=3,
            proposed_command="coord drive-queue list --repo quadraui",
            now=1_000.0,
            notifier=lambda title, body: calls.append((title, body)) or True,
        )

        assert result is True
        assert len(calls) == 1
        title, body = calls[0]
        assert "quadraui#2695" in title
        assert "3" in title
        assert "premise-refusal" in body
        assert "coord drive-queue list --repo quadraui" in body

        escalation = state_mod.get_drive_escalation("(stalled-root:quadraui)", 2695)
        assert escalation is not None
        assert escalation["stage"] == "board-doctor:stalled-root"
        assert "blocks 3 row(s)" in escalation["reason"]

    def test_does_not_collide_with_the_roots_own_escalation_slot(self) -> None:
        state_mod.record_drive_escalation(
            "quadraui", 2695, stage="board-doctor:drive-queue",
            reason="board-doctor: drive-queue row stuck", gate_readings="",
            proposed_command="coord status",
        )

        result = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=1, now=1_000.0,
            notifier=lambda title, body: True,
        )

        assert result is True
        own_row = state_mod.get_drive_escalation("quadraui", 2695)
        assert own_row is not None
        assert own_row["stage"] == "board-doctor:drive-queue"
        root_alert = state_mod.get_drive_escalation("(stalled-root:quadraui)", 2695)
        assert root_alert is not None
        assert root_alert["stage"] == "board-doctor:stalled-root"

    def test_a_covering_escalation_delivered_within_the_interval_suppresses_the_push(
        self,
    ) -> None:
        """Dedup is by ROOT, never by stage: this function has never fired
        for this root before (no own record at all), but the covering
        escalation's OWN real ntfy delivery 2h ago already told the
        operator about it within the 6h interval — no second push."""
        calls: list[tuple[str, str]] = []

        result = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=3, now=1_000.0 + 2 * 3600.0,
            other_delivered_at=1_000.0,
            notifier=lambda title, body: calls.append((title, body)) or True,
            redeliver_interval_hours=6.0,
        )

        assert result is False
        assert calls == []

    def test_a_covering_escalation_delivered_past_the_interval_still_pushes(
        self,
    ) -> None:
        calls: list[tuple[str, str]] = []

        result = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=3, now=1_000.0 + 7 * 3600.0,
            other_delivered_at=1_000.0,
            notifier=lambda title, body: calls.append((title, body)) or True,
            redeliver_interval_hours=6.0,
        )

        assert result is True
        assert len(calls) == 1

    def test_a_root_delivered_within_the_interval_produces_no_second_push(self) -> None:
        calls: list[tuple[str, str]] = []
        notifier = lambda title, body: calls.append((title, body)) or True

        first = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=3, now=1_000.0, notifier=notifier,
            redeliver_interval_hours=6.0,
        )
        second = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=3,
            now=1_000.0 + 5 * 3600.0, notifier=notifier,
            redeliver_interval_hours=6.0,
        )

        assert first is True
        assert second is False
        assert len(calls) == 1

    def test_re_notifies_after_the_interval_elapses(self) -> None:
        calls: list[tuple[str, str]] = []
        notifier = lambda title, body: calls.append((title, body)) or True

        first = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=3, now=1_000.0, notifier=notifier,
            redeliver_interval_hours=6.0,
        )
        second = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=3,
            now=1_000.0 + 7 * 3600.0, notifier=notifier,
            redeliver_interval_hours=6.0,
        )

        assert first is True
        assert second is True
        assert len(calls) == 2

    def test_two_dependents_behind_one_root_still_produce_one_push(self) -> None:
        """The dedupe key is the root's own ``(repo, issue)`` — passing a
        larger `blocked_dependents` count (as `escalation_alert_dispatcher`
        would for a root chaining two dependents behind it) never fans out
        into more than one call to the notifier."""
        calls: list[tuple[str, str]] = []
        notifier = lambda title, body: calls.append((title, body)) or True

        result = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=2, now=1_000.0, notifier=notifier,
        )

        assert result is True
        assert len(calls) == 1
        assert "2" in calls[0][0]

    def test_an_unparseable_key_returns_false_without_calling_the_notifier(self) -> None:
        calls: list[tuple[str, str]] = []

        result = notify_mod.ensure_stalled_root_push(
            self._row(key="not-a-repo-issue-key"),
            blocked_dependents=1, now=1_000.0,
            notifier=lambda title, body: calls.append((title, body)) or True,
        )

        assert result is False
        assert calls == []

    def test_a_failed_send_is_reported_as_not_delivered(self) -> None:
        result = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=1, now=1_000.0,
            notifier=lambda title, body: False,
        )

        assert result is False
        assert state_mod.get_drive_escalation("(stalled-root:quadraui)", 2695) is None

    def test_a_raising_notifier_is_reported_as_not_delivered(self) -> None:
        def _boom(title: str, body: str) -> bool:
            raise RuntimeError("ntfy unreachable")

        result = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=1, now=1_000.0, notifier=_boom,
        )

        assert result is False

    def test_the_default_notifier_is_not_delivered_when_notifications_are_disabled(
        self, monkeypatch: pytest.MonkeyPatch, config: Config,
    ) -> None:
        """No ``notifications:`` block (or an explicit `enabled: false`) —
        today's default — must behave exactly as before this guarantee
        existed: never a push, never an exception.

        Stubs `resolve_and_load_config` with the `config` fixture (defaults
        to no `notifications:` block) rather than calling through to the
        real one, which reads `$COORD_CONFIG`/``~/.coord/coordinator.yml``
        and would send a REAL ntfy push — and then fail this assertion —
        on any machine whose live config has notifications enabled."""
        import coord.commands._common as common_mod

        monkeypatch.setattr(common_mod, "resolve_and_load_config", lambda path: config)

        result = notify_mod.ensure_stalled_root_push(
            self._row(), blocked_dependents=1, now=1_000.0,
        )

        assert result is False


class TestAgentConnectTimeout4398:
    """#4398: a coord-agent call's connect leg is bounded independently of
    its read budget, and a connect failure is swallowed the same way any
    other per-machine reachability failure is.

    A bare float ``timeout=`` applies the SAME budget to connect AND
    read/write/pool, so a call that needs a generous read budget (a big
    ``/logs`` tail) also tolerates a slow-to-respond connect for just as
    long. ``_agent_timeout`` decouples the two: a short, fixed connect
    budget regardless of how long the read leg is allowed to run.
    """

    def test_agent_timeout_connect_is_short_and_independent_of_read(self) -> None:
        t = notify_mod._agent_timeout(15.0)

        assert t.connect == notify_mod.AGENT_CONNECT_TIMEOUT_SECS
        assert t.connect < 15.0
        assert t.read == 15.0

    def test_agent_status_passes_a_short_connect_timeout(self) -> None:
        """``_agent_status`` must hand httpx a `Timeout` whose connect leg
        is `AGENT_CONNECT_TIMEOUT_SECS`, not the same value as its read
        budget."""
        captured = {}

        def _get(url, timeout=None):
            captured["timeout"] = timeout
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {}
            return resp

        with patch.object(notify_mod.httpx, "get", _get):
            notify_mod._agent_status("dell64.tailnet", timeout=30.0)

        assert captured["timeout"].connect == notify_mod.AGENT_CONNECT_TIMEOUT_SECS
        assert captured["timeout"].read == 30.0

    def test_agent_status_a_stuck_connect_returns_none_not_a_hang(self) -> None:
        """A `ConnectTimeout` must be swallowed and reported as
        unreachable — exactly like any other per-machine reachability
        failure — never raised up into the `coord notify` loop."""
        import httpx

        def _get(url, timeout=None):
            raise httpx.ConnectTimeout("timed out")

        with patch.object(notify_mod.httpx, "get", _get):
            assert notify_mod._agent_status("dell64.tailnet") is None

    def test_fetch_raw_log_text_by_id_a_stuck_connect_returns_none(self) -> None:
        import httpx

        def _get(url, timeout=None):
            raise httpx.ConnectError("connection refused")

        with patch.object(notify_mod.httpx, "get", _get):
            result = notify_mod._fetch_raw_log_text_by_id(
                "abc123", None, "dell64.tailnet",
            )

        assert result is None

    def test_agent_status_a_real_unresponsive_host_is_bounded(self) -> None:
        """No mocking of httpx/exceptions: exercises the REAL connect path
        against ``192.0.2.1`` (RFC 5737 TEST-NET-1 — reserved for
        documentation/testing, never routable) so the actual
        httpx/httpcore connect-timeout machinery has to fire, not a stand-
        in for it. Runs the call on a thread with a bounded ``Event.wait``
        so a regression (e.g. a future caller passing ``timeout=None``,
        which httpx treats as "block forever") fails this test promptly
        instead of hanging the suite. The assertion window is generous
        (connect budget + 10s) to absorb CI network variance; a genuinely
        unbounded connect would still exceed it by many minutes."""
        result: dict = {}
        done = threading.Event()

        def _call() -> None:
            result["value"] = notify_mod._agent_status("192.0.2.1")
            done.set()

        thread = threading.Thread(target=_call, daemon=True)
        start = time.monotonic()
        thread.start()
        finished = done.wait(timeout=notify_mod.AGENT_CONNECT_TIMEOUT_SECS + 10.0)
        elapsed = time.monotonic() - start

        assert finished, (
            "agent status call to an unresponsive host did not return "
            "within a bounded connect window — the connect leg is no "
            "longer timed out"
        )
        assert elapsed < notify_mod.AGENT_CONNECT_TIMEOUT_SECS + 10.0
        assert result["value"] is None
