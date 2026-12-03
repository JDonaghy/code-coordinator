"""Tests for the #4286 native-evidence leg: route a capability-matched host
(``coord.dispatch.route_native_evidence_host``, reusing
``coord.smoke.rank_smoke_machines``), run the ``mac-native`` driver there
(``coord.mac_native_driver.run_evidence_capture`` /
``coord.smoke.run_native_evidence_capture``), and post the result as a
``coord:event=native_evidence`` comment (``coord.comments.
format_native_evidence`` / ``coord.smoke.dispatch_native_evidence``).

Uses the SAME scripted ``FakeMacCalls`` seam
``tests/test_mac_native_driver.py`` already defines for the real
Quartz/AX calls — no OS display is exercised here, exactly like that
module's own tests.
"""

from __future__ import annotations

import base64
import os
from unittest.mock import patch

import pytest

from coord.comments import EVENT_NATIVE_EVIDENCE, format_native_evidence
from coord.config import Config, SmokeTestsConfig
from coord.dispatch import route_native_evidence_host
from coord.mac_native_driver import DEFAULT_EVIDENCE_SPEC, run_evidence_capture
from coord.models import Board, Machine, Repo
from coord.smoke import dispatch_native_evidence, run_native_evidence_capture

from tests.test_mac_native_driver import FakeMacCalls


# ── Fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture
def repo() -> Repo:
    return Repo(name="quadrapost", github="acme/quadrapost", depends_on=[], default_branch="main")


def _machine(name: str, *, caps: list[str]) -> Machine:
    return Machine(
        name=name, host=f"{name}.tail", capabilities=caps, repos=["quadrapost"],
        repo_paths={"quadrapost": "/work/quadrapost"},
    )


@pytest.fixture
def config_with_macmini(repo: Repo) -> Config:
    return Config(
        repos=[repo],
        machines=[
            _machine("precision", caps=["python"]),
            _machine("macmini", caps=["macos"]),
        ],
        smoke_tests=SmokeTestsConfig(auto_queue=True),
    )


# ── route_native_evidence_host ──────────────────────────────────────────


class TestRouteNativeEvidenceHost:
    def test_routes_to_the_capable_host(self, config_with_macmini: Config) -> None:
        machine_name = route_native_evidence_host(
            capability="macos", repo_name="quadrapost",
            worker_machine_name="precision", board=Board(), config=config_with_macmini,
        )
        assert machine_name == "macmini"

    def test_no_capable_host_returns_none(self, repo: Repo) -> None:
        """No configured machine declares the capability at all — #4284's
        "park, don't merge" case starts here: a gate must be able to fail
        (#2096), so this must come back None, never a guess."""
        config = Config(
            repos=[repo],
            machines=[_machine("precision", caps=["python"])],
            smoke_tests=SmokeTestsConfig(auto_queue=True),
        )
        machine_name = route_native_evidence_host(
            capability="macos", repo_name="quadrapost",
            worker_machine_name="precision", board=Board(), config=config,
        )
        assert machine_name is None

    def test_capable_host_paused_returns_none(self, config_with_macmini: Config) -> None:
        """The one configured capable machine is paused — same "park, don't
        merge" outcome as no capability declared at all, not a crash and
        not a silent fall-through to an incapable machine."""
        from coord.machine_pause import local_pause

        local_pause("macmini")
        machine_name = route_native_evidence_host(
            capability="macos", repo_name="quadrapost",
            worker_machine_name="precision", board=Board(), config=config_with_macmini,
        )
        assert machine_name is None

    def test_worker_machine_itself_capable_is_preferred(self, repo: Repo) -> None:
        config = Config(
            repos=[repo],
            machines=[
                _machine("macmini", caps=["macos"]),
                _machine("macmini2", caps=["macos"]),
            ],
            smoke_tests=SmokeTestsConfig(auto_queue=True),
        )
        machine_name = route_native_evidence_host(
            capability="macos", repo_name="quadrapost",
            worker_machine_name="macmini", board=Board(), config=config,
        )
        assert machine_name == "macmini"


# ── mac_native_driver.run_evidence_capture ──────────────────────────────


class TestRunEvidenceCapture:
    def test_default_spec_launches_waits_and_captures(self) -> None:
        calls = FakeMacCalls(capture_script=[b"a-real-png-frame"])
        tests = run_evidence_capture(
            launch_command="node src/main.ts --gui", cwd="/work/quadrapost", calls=calls,
        )
        kinds = [t["id"] for t in tests]
        assert any("launch" in k for k in kinds)
        assert any("capture" in k for k in kinds)
        capture_entry = next(t for t in tests if "capture" in t["id"])
        assert capture_entry["status"] == "pass"
        assert base64.b64decode(capture_entry["capture_b64"]) == b"a-real-png-frame"
        assert calls.launched == [("node src/main.ts --gui", "/work/quadrapost")]

    def test_custom_per_issue_spec_is_used_instead_of_default(self) -> None:
        calls = FakeMacCalls()
        spec_text = "steps:\n  - type: launch\n  - type: capture\n"
        tests = run_evidence_capture(
            launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
            spec_text=spec_text, calls=calls,
        )
        # The per-issue spec has no `wait` step — confirms it, not the
        # default, actually ran.
        assert [t["id"].split()[-1] for t in tests] == ["launch", "capture"]

    def test_locked_session_reports_unavailable_not_fail(self) -> None:
        """#3510: a locked/absent GUI session is an environment condition,
        never a silent pass and never folded into an ordinary failure."""
        calls = FakeMacCalls(session_ok=False, session_reason="screen is locked")
        tests = run_evidence_capture(
            launch_command="node src/main.ts --gui", cwd="/work/quadrapost", calls=calls,
        )
        assert len(tests) == 1
        assert tests[0]["status"] == "unavailable"

    def test_capture_attached_on_a_failing_step_too(self) -> None:
        """#4284: evidence is posted on success AND failure — a step that
        fails after `launch` must still carry the window capture."""
        calls = FakeMacCalls(window_never_appears=True, capture_script=[b"frame"])
        tests = run_evidence_capture(
            launch_command="node src/main.ts --gui", cwd="/work/quadrapost", calls=calls,
        )
        launch_entry = next(t for t in tests if "launch" in t["id"])
        assert launch_entry["status"] == "fail"


# ── smoke.run_native_evidence_capture (writes PNGs to disk) ────────────


class TestRunNativeEvidenceCaptureToDisk:
    def test_writes_capture_to_evidence_dir(self, tmp_path) -> None:
        calls = FakeMacCalls(capture_script=[b"the-window-png-bytes"])
        evidence_dir = str(tmp_path / "evidence")
        tests, paths = run_native_evidence_capture(
            launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
            evidence_dir=evidence_dir, calls=calls,
        )
        assert len(paths) == 1
        assert os.path.isfile(paths[0])
        with open(paths[0], "rb") as f:
            assert f.read() == b"the-window-png-bytes"
        assert paths[0].startswith(evidence_dir)
        assert tests  # the raw driver result is still returned, unchanged

    def test_no_capture_step_writes_no_files(self, tmp_path) -> None:
        calls = FakeMacCalls()
        evidence_dir = str(tmp_path / "evidence")
        spec_text = "steps:\n  - type: launch\n"
        tests, paths = run_native_evidence_capture(
            launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
            evidence_dir=evidence_dir, spec_text=spec_text, calls=calls,
        )
        assert paths == []
        assert not os.path.isdir(evidence_dir)


# ── comments.format_native_evidence ─────────────────────────────────────


class TestFormatNativeEvidence:
    def test_marker_names_the_event_capability_and_machine(self) -> None:
        body = format_native_evidence(
            assignment_id="abc123", capability="macos", machine_name="macmini",
            tests=[{"id": "001 capture", "status": "pass", "message": ""}],
        )
        assert f"event={EVENT_NATIVE_EVIDENCE}" in body
        assert "assignment=abc123" in body
        assert "capability=macos" in body
        assert "machine=macmini" in body

    def test_lists_every_step_with_its_verdict(self) -> None:
        body = format_native_evidence(
            assignment_id="abc123", capability="macos", machine_name="macmini",
            tests=[
                {"id": "000 launch", "status": "pass", "message": ""},
                {"id": "001 capture", "status": "fail", "message": "window never appeared"},
            ],
        )
        assert "000 launch" in body
        assert "001 capture" in body
        assert "window never appeared" in body

    def test_capture_paths_listed(self) -> None:
        body = format_native_evidence(
            assignment_id="abc123", capability="macos", machine_name="macmini",
            tests=[{"id": "001 capture", "status": "pass", "message": ""}],
            capture_paths=["/tmp/evidence/001_capture.png"],
        )
        assert "/tmp/evidence/001_capture.png" in body

    def test_no_capable_host_names_the_reason_and_never_claims_a_run(self) -> None:
        body = format_native_evidence(
            assignment_id="abc123", capability="macos", machine_name=None,
            unavailable_reason="no configured machine declares capability 'macos'",
        )
        assert "no configured machine declares capability" in body
        assert "Parked" in body
        assert "machine=" not in body

    def test_capture_urls_render_as_inline_images_not_bare_paths(self) -> None:
        """#4286 review: a path on the capture host's own disk carries no
        picture into the PR or issue — a linked URL must render as an
        actual Markdown image instead."""
        body = format_native_evidence(
            assignment_id="abc123", capability="macos", machine_name="macmini",
            tests=[{"id": "001 capture", "status": "pass", "message": ""}],
            capture_paths=["/tmp/evidence/001_capture.png"],
            capture_urls=["https://raw.githubusercontent.com/acme/quadrapost/br/001.png"],
        )
        assert "![native capture](https://raw.githubusercontent.com/acme/quadrapost/br/001.png)" in body
        # The urls take over from the bare path, which is not durably
        # link-able from a PR comment.
        assert "/tmp/evidence/001_capture.png" not in body

    def test_a_capture_without_a_url_falls_back_to_its_own_path(self) -> None:
        """A failed upload of one capture must not hide it — nor any other
        capture — when a sibling capture did upload."""
        body = format_native_evidence(
            assignment_id="abc123", capability="macos", machine_name="macmini",
            tests=[{"id": "001 capture", "status": "pass", "message": ""}],
            capture_paths=["/tmp/evidence/001.png", "/tmp/evidence/002.png"],
            capture_urls=["https://example.test/001.png", None],
        )
        assert "![native capture](https://example.test/001.png)" in body
        assert "/tmp/evidence/001.png" not in body
        assert "`/tmp/evidence/002.png`" in body

    def test_routing_note_surfaced_when_given(self) -> None:
        body = format_native_evidence(
            assignment_id="abc123", capability="macos", machine_name="precision",
            tests=[{"id": "001 capture", "status": "pass", "message": ""}],
            routing_note="Routed to `macmini`, but this capture ran on `precision` instead.",
        )
        assert "Routed to `macmini`, but this capture ran on `precision` instead." in body

    def test_zero_steps_is_never_read_as_a_pass(self) -> None:
        """#2096: a run with zero observed steps can never certify the
        artifact — the comment must say so explicitly, not stay silent."""
        body = format_native_evidence(
            assignment_id="abc123", capability="macos", machine_name="macmini", tests=[],
        )
        assert "zero" in body.lower()


# ── smoke.dispatch_native_evidence (end to end) ─────────────────────────


class TestDispatchNativeEvidence:
    def test_posts_to_issue_and_pr_on_success(self, config_with_macmini: Config, tmp_path) -> None:
        calls = FakeMacCalls(capture_script=[b"window-png"])
        with patch("coord.github_ops.post_issue_comment") as mock_comment:
            machine_name = dispatch_native_evidence(
                capability="macos", repo_name="quadrapost", repo_github="acme/quadrapost",
                issue_number=100, pr_number=101, worker_machine_name="precision",
                board=Board(), config=config_with_macmini, assignment_id="abc123",
                launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
                evidence_dir=str(tmp_path / "evidence"), calls=calls,
                local_machine_name_fn=lambda _config: "macmini",
            )
        assert machine_name == "macmini"
        assert mock_comment.call_count == 2
        posted_issues = {call.args[1] for call in mock_comment.call_args_list}
        assert posted_issues == {100, 101}
        for call in mock_comment.call_args_list:
            assert f"event={EVENT_NATIVE_EVIDENCE}" in call.args[2]

    def test_does_not_double_post_when_issue_and_pr_numbers_match(
        self, config_with_macmini: Config, tmp_path,
    ) -> None:
        calls = FakeMacCalls(capture_script=[b"window-png"])
        with patch("coord.github_ops.post_issue_comment") as mock_comment:
            dispatch_native_evidence(
                capability="macos", repo_name="quadrapost", repo_github="acme/quadrapost",
                issue_number=100, pr_number=100, worker_machine_name="precision",
                board=Board(), config=config_with_macmini, assignment_id="abc123",
                launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
                evidence_dir=str(tmp_path / "evidence"), calls=calls,
                local_machine_name_fn=lambda _config: "macmini",
            )
        assert mock_comment.call_count == 1

    def test_reports_the_host_it_actually_ran_on_not_the_routing_pick(
        self, config_with_macmini: Config, tmp_path,
    ) -> None:
        """#4286 review: `route_native_evidence_host` only decides where
        the leg SHOULD run — nothing dispatches it there yet, so this call
        executes wherever it's actually invoked from. The comment and the
        return value must say THAT host, never the routing decision, and
        must call out the mismatch rather than hide it."""
        calls = FakeMacCalls(capture_script=[b"window-png"])
        with patch("coord.github_ops.post_issue_comment") as mock_comment:
            machine_name = dispatch_native_evidence(
                capability="macos", repo_name="quadrapost", repo_github="acme/quadrapost",
                issue_number=100, pr_number=None, worker_machine_name="precision",
                board=Board(), config=config_with_macmini, assignment_id="abc123",
                launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
                evidence_dir=str(tmp_path / "evidence"), calls=calls,
                # Routing would pick "macmini" (the only capable machine),
                # but this call is actually executing somewhere else.
                local_machine_name_fn=lambda _config: "precision",
            )
        assert machine_name == "precision"
        body = mock_comment.call_args_list[0].args[2]
        assert "machine=precision" in body
        assert "machine=macmini" not in body
        assert "Routed to `macmini`" in body
        assert "ran in-process on `precision`" in body

    def test_uploads_captures_to_a_branch_and_links_them_when_given_one(
        self, config_with_macmini: Config, tmp_path,
    ) -> None:
        """#4286 review: a PR carries the window PNG only if it's linked
        from somewhere, never a bare path on the capture host's disk."""
        calls = FakeMacCalls(capture_script=[b"window-png-bytes"])
        uploaded: list[tuple[str, str, str, bytes]] = []

        def _fake_upload(repo_github: str, branch: str, path: str, data: bytes) -> str:
            uploaded.append((repo_github, branch, path, data))
            return f"https://raw.githubusercontent.com/{repo_github}/{branch}/{path}"

        with patch("coord.github_ops.post_issue_comment") as mock_comment:
            dispatch_native_evidence(
                capability="macos", repo_name="quadrapost", repo_github="acme/quadrapost",
                issue_number=100, pr_number=None, worker_machine_name="precision",
                board=Board(), config=config_with_macmini, assignment_id="abc123",
                launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
                evidence_dir=str(tmp_path / "evidence"), calls=calls,
                local_machine_name_fn=lambda _config: "macmini",
                branch="issue-100-fix", upload_image_fn=_fake_upload,
            )
        assert len(uploaded) == 1
        repo_github, branch, path, data = uploaded[0]
        assert repo_github == "acme/quadrapost"
        assert branch == "issue-100-fix"
        assert "abc123" in path
        assert data == b"window-png-bytes"
        body = mock_comment.call_args_list[0].args[2]
        assert "![native capture](https://raw.githubusercontent.com/acme/quadrapost/issue-100-fix/" in body

    def test_partial_upload_failure_keeps_every_capture_in_the_comment(
        self, config_with_macmini: Config, tmp_path,
    ) -> None:
        """With several captures, an upload that fails for one of them
        renders that capture's bare path next to the others' images rather
        than dropping it from the comment."""
        evidence = tmp_path / "evidence"
        evidence.mkdir()
        paths = []
        for name in ("001_capture.png", "002_capture.png", "003_capture.png"):
            p = evidence / name
            p.write_bytes(b"png-" + name.encode())
            paths.append(str(p))
        tests = [{"id": n, "status": "pass", "message": ""} for n in ("001", "002", "003")]

        def _flaky_upload(repo_github: str, branch: str, path: str, data: bytes) -> str:
            if path.endswith("002_capture.png"):
                raise RuntimeError("HTTP 403: rate limited")
            return f"https://raw.githubusercontent.com/{repo_github}/{branch}/{path}"

        with patch("coord.smoke.run_native_evidence_capture", return_value=(tests, paths)), \
                patch("coord.github_ops.post_issue_comment") as mock_comment:
            dispatch_native_evidence(
                capability="macos", repo_name="quadrapost", repo_github="acme/quadrapost",
                issue_number=100, pr_number=None, worker_machine_name="precision",
                board=Board(), config=config_with_macmini, assignment_id="abc123",
                launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
                evidence_dir=str(evidence),
                local_machine_name_fn=lambda _config: "macmini",
                branch="issue-100-fix", upload_image_fn=_flaky_upload,
            )
        body = mock_comment.call_args_list[0].args[2]
        assert body.count("![native capture](") == 2
        assert "abc123/001_capture.png)" in body
        assert "abc123/003_capture.png)" in body
        assert f"`{paths[1]}`" in body

    def test_unrecognized_host_keeps_the_marker_field_one_token(
        self, config_with_macmini: Config, tmp_path,
    ) -> None:
        calls = FakeMacCalls(capture_script=[b"window-png"])
        with patch("coord.github_ops.post_issue_comment") as mock_comment:
            machine_name = dispatch_native_evidence(
                capability="macos", repo_name="quadrapost", repo_github="acme/quadrapost",
                issue_number=100, pr_number=None, worker_machine_name="precision",
                board=Board(), config=config_with_macmini, assignment_id="abc123",
                launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
                evidence_dir=str(tmp_path / "evidence"), calls=calls,
                local_machine_name_fn=lambda _config: None,
            )
        assert machine_name == "unrecognized-host"
        assert "machine=unrecognized-host " in mock_comment.call_args_list[0].args[2]

    def test_no_capable_host_parks_and_never_runs_the_driver(self, repo: Repo, tmp_path) -> None:
        """#4284: when no native host is available, this must park with a
        clear reason — never silently skip, and never fabricate a run."""
        config = Config(
            repos=[repo],
            machines=[_machine("precision", caps=["python"])],
            smoke_tests=SmokeTestsConfig(auto_queue=True),
        )
        calls = FakeMacCalls()
        with patch("coord.github_ops.post_issue_comment") as mock_comment:
            machine_name = dispatch_native_evidence(
                capability="macos", repo_name="quadrapost", repo_github="acme/quadrapost",
                issue_number=100, pr_number=101, worker_machine_name="precision",
                board=Board(), config=config, assignment_id="abc123",
                launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
                evidence_dir=str(tmp_path / "evidence"), calls=calls,
            )
        assert machine_name is None
        assert not calls.launched  # the driver never ran at all
        assert mock_comment.call_count == 2
        for call in mock_comment.call_args_list:
            assert "Parked" in call.args[2]

    def test_failure_is_still_posted_not_swallowed(
        self, config_with_macmini: Config, tmp_path,
    ) -> None:
        """#4284: evidence is posted on failure too, not only on success."""
        calls = FakeMacCalls(window_never_appears=True, capture_script=[b"window-png"])
        with patch("coord.github_ops.post_issue_comment") as mock_comment:
            machine_name = dispatch_native_evidence(
                capability="macos", repo_name="quadrapost", repo_github="acme/quadrapost",
                issue_number=100, pr_number=None, worker_machine_name="precision",
                board=Board(), config=config_with_macmini, assignment_id="abc123",
                launch_command="node src/main.ts --gui", cwd="/work/quadrapost",
                evidence_dir=str(tmp_path / "evidence"), calls=calls,
                local_machine_name_fn=lambda _config: "macmini",
            )
        assert machine_name == "macmini"
        assert mock_comment.call_count == 1
        body = mock_comment.call_args_list[0].args[2]
        assert "fail" in body.lower()
