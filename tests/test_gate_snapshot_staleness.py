"""#1525: a published GateSnapshot must not gate CI on stale-green data.

`GateSnapshotRefresher.refresh` publishes a `GateSnapshot` stamped with
`refreshed_at`. Before this, `list_checks_for_pr` served whatever the last
refresh recorded no matter how old it was — indistinguishable, to any
consumer, from a genuinely fresh "no failing checks" read. These tests pin
the fail-closed contract added in `coord.gate_snapshot`: once a CI backend is
configured, a snapshot older than `STALE_AFTER_SECONDS` (or one that was
never refreshed at all) must read as a hard failure, not as silence.
"""

from __future__ import annotations

import time

from coord.ci_store import CheckRun, failed_checks
from coord.gate_snapshot import STALE_AFTER_SECONDS, GateSnapshot


def _passing_check() -> CheckRun:
    return CheckRun(
        name="pytest", status="completed", conclusion="success",
        url="", run_id="1", started_at=None, completed_at=None,
    )


class TestGateSnapshotStaleness:
    def test_fresh_snapshot_serves_real_checks(self) -> None:
        snap = GateSnapshot(
            checks={("acme/api", 7): [_passing_check()]},
            ci_available=True,
            refreshed_at=time.time(),
        )
        checks = snap.list_checks_for_pr("acme/api", 7)
        assert [c.name for c in checks] == ["pytest"]
        assert failed_checks(checks) == []

    def test_stale_snapshot_fails_closed(self) -> None:
        """A snapshot older than STALE_AFTER_SECONDS must not serve its
        last-known (possibly long out of date) green data."""
        snap = GateSnapshot(
            checks={("acme/api", 7): [_passing_check()]},
            ci_available=True,
            refreshed_at=time.time() - (STALE_AFTER_SECONDS + 1),
        )
        checks = snap.list_checks_for_pr("acme/api", 7)
        assert failed_checks(checks) == checks
        assert len(checks) == 1
        assert checks[0].conclusion == "unknown"

    def test_just_within_bound_serves_real_checks(self) -> None:
        snap = GateSnapshot(
            checks={("acme/api", 7): [_passing_check()]},
            ci_available=True,
            refreshed_at=time.time() - (STALE_AFTER_SECONDS - 5),
        )
        checks = snap.list_checks_for_pr("acme/api", 7)
        assert [c.name for c in checks] == ["pytest"]

    def test_never_refreshed_but_ci_available_fails_closed(self) -> None:
        """Shouldn't be reachable via the real refresh() flow (ci_available
        and refreshed_at are always set together), but the read path must
        not silently serve `[]` for this combination either."""
        snap = GateSnapshot(checks={}, ci_available=True, refreshed_at=None)
        checks = snap.list_checks_for_pr("acme/api", 7)
        assert failed_checks(checks) == checks
        assert len(checks) == 1

    def test_no_backend_configured_stays_fail_open(self) -> None:
        """ci_available=False (no CI backend, or type: none) has nothing to
        be stale about — untouched fail-open, matching NoOpCi."""
        snap = GateSnapshot()
        assert snap.list_checks_for_pr("acme/api", 7) == []
        assert snap.is_available is False


class TestGateSnapshotExpectsChecks:
    """#1904: `GateSnapshot.expects_checks` — the per-repo cache `refresh()`
    populates from the inner `CiStore` so the board/`--plan` read path can
    tell "no CI configured" apart from "CI exists but never triggered" the
    same way the live merge gate does."""

    def test_true_when_repo_cached_as_declaring_ci(self) -> None:
        snap = GateSnapshot(
            workflows_declared={"acme/api": True}, ci_available=True,
        )
        assert snap.expects_checks("acme/api", 7) is True

    def test_false_when_repo_cached_as_not_declaring_ci(self) -> None:
        snap = GateSnapshot(
            workflows_declared={"acme/api": False}, ci_available=True,
        )
        assert snap.expects_checks("acme/api", 7) is False

    def test_uncached_repo_fails_open(self) -> None:
        """Unlike `list_checks_for_pr`'s "unknown reads as failing" (#1525)
        posture, a repo this snapshot hasn't cached an answer for yet —
        never refreshed, or a fresh daemon boot before the first tick —
        reads as `False` (not `checks_absent`). This mirrors the module's
        documented "fail-open by construction" tradeoff: a fresh daemon
        serves an unannotated board instantly rather than reading every
        pending entry as untested-and-blocked before any I/O has happened."""
        snap = GateSnapshot(workflows_declared={}, ci_available=True)
        assert snap.expects_checks("acme/api", 7) is False

    def test_no_backend_configured_fails_open(self) -> None:
        snap = GateSnapshot()
        assert snap.expects_checks("acme/api", 7) is False


def _seed_pending_merge() -> None:
    from coord.merge_queue import PENDING, QueuedMerge, save_queue

    save_queue([QueuedMerge(
        assignment_id="work1", repo_name="api", repo_github="acme/api",
        branch="issue-42-fix", target_branch="main", issue_number=42,
        issue_title="A work issue", state=PENDING, pr_number=7,
    )])


class TestGateSnapshotDisjointBaseMove:
    """#4518: `GateSnapshotRefresher.refresh` must resolve the same
    disjoint-base-move escape hatch `merge_queue._ci_stale_base_move_spared`
    asks of a live ``gh_ops`` — but ONLY for an entry the cached timestamp
    comparison already calls stale — so ``coord merge --plan`` (served from
    this snapshot) and a live ``coord merge --dry-run``/``--only`` (real
    ``github_ops``) reach the identical READY/``checks_stale`` verdict for
    the same base move."""

    @staticmethod
    def _stale_check(started_at: float = 500.0) -> CheckRun:
        return CheckRun(
            name="build", status="completed", conclusion="success",
            url="", run_id="1", started_at=started_at, completed_at=None,
        )

    class _FakeCi:
        def __init__(self, checks: list[CheckRun]) -> None:
            self._checks = checks
        is_available = True
        def list_checks_for_pr(self, repo: str, number: int) -> list[CheckRun]:
            return self._checks
        def expects_checks(self, repo: str, number: int) -> bool:
            return True

    def _patch_anchors(
        self, monkeypatch, *, base_sha: str = "newbase", head_sha: str = "headsha",
        historical_sha: str | None = "histsha", base_files=None, branch_files=None,
        sha_as_of_calls: list | None = None, compare_calls: list | None = None,
    ):
        import coord.github_ops as github_ops

        monkeypatch.setattr(github_ops, "get_pr_commit_messages", lambda r, n: [])
        monkeypatch.setattr(github_ops, "get_branch_patch_id", lambda r, b, h: None)
        monkeypatch.setattr(
            github_ops, "get_branch_commit_timestamp", lambda r, b: 1000.0,
        )

        def _sha(repo: str, branch: str) -> str:
            return base_sha if branch == "main" else head_sha
        monkeypatch.setattr(github_ops, "get_branch_sha", _sha)

        def _sha_as_of(repo: str, branch: str, until_ts: float) -> str | None:
            if sha_as_of_calls is not None:
                sha_as_of_calls.append((repo, branch, until_ts))
            return historical_sha
        monkeypatch.setattr(github_ops, "get_branch_sha_as_of", _sha_as_of)

        def _compare(repo: str, base: str, head: str) -> list[str] | None:
            if compare_calls is not None:
                compare_calls.append((repo, base, head))
            return (base_files or []) if head == base_sha else (branch_files or [])
        monkeypatch.setattr(github_ops, "get_compare_files", _compare)

    def test_refresh_resolves_a_disjoint_base_move_and_spares_the_check(
        self, monkeypatch,
    ) -> None:
        from coord.config import Config
        from coord.merge_queue import _ci_checks_are_stale, load_queue

        _seed_pending_merge()
        import coord.gate_snapshot as gs

        sha_as_of_calls: list = []
        compare_calls: list = []
        self._patch_anchors(
            monkeypatch,
            base_files=["unrelated.py"], branch_files=["app.py"],
            sha_as_of_calls=sha_as_of_calls, compare_calls=compare_calls,
        )
        monkeypatch.setattr(
            gs, "build_ci_store",
            lambda t, **_kw: self._FakeCi([self._stale_check(500.0)]),
        )

        snap = gs.GateSnapshotRefresher().refresh(Config(repos=[], machines=[]))

        assert sha_as_of_calls == [("acme/api", "main", 500.0)]
        assert snap.get_branch_sha_as_of("acme/api", "main", 500.0) == "histsha"
        assert snap.get_compare_files("acme/api", "histsha", "newbase") == ["unrelated.py"]
        assert snap.get_compare_files("acme/api", "histsha", "headsha") == ["app.py"]

        entry = load_queue()[0]
        checks = snap.list_checks_for_pr("acme/api", 7)
        assert _ci_checks_are_stale(
            checks, snap, "acme/api", "main", None, entry=entry,
        ) is False

    def test_refresh_leaves_an_overlapping_base_move_stale(
        self, monkeypatch,
    ) -> None:
        from coord.config import Config
        from coord.merge_queue import _ci_checks_are_stale, load_queue

        _seed_pending_merge()
        import coord.gate_snapshot as gs

        self._patch_anchors(
            monkeypatch, base_files=["app.py"], branch_files=["app.py"],
        )
        monkeypatch.setattr(
            gs, "build_ci_store",
            lambda t, **_kw: self._FakeCi([self._stale_check(500.0)]),
        )

        snap = gs.GateSnapshotRefresher().refresh(Config(repos=[], machines=[]))

        entry = load_queue()[0]
        checks = snap.list_checks_for_pr("acme/api", 7)
        assert _ci_checks_are_stale(
            checks, snap, "acme/api", "main", None, entry=entry,
        ) is True

    def test_refresh_skips_the_compare_sweep_when_checks_are_not_stale(
        self, monkeypatch,
    ) -> None:
        """Cost discipline (#4518, mirroring #1826's #1851 note): the extra
        historical-SHA resolve and file compares are paid only for an entry
        the cached timestamp comparison already calls stale — the common,
        checks-are-fresh case costs nothing beyond what #1640/#1998 already
        pay."""
        from coord.config import Config

        _seed_pending_merge()
        import coord.gate_snapshot as gs

        sha_as_of_calls: list = []
        compare_calls: list = []
        self._patch_anchors(
            monkeypatch, sha_as_of_calls=sha_as_of_calls, compare_calls=compare_calls,
        )
        monkeypatch.setattr(
            gs, "build_ci_store",
            # started_at postdates the (mocked) base commit timestamp of
            # 1000.0 — fresh, not stale.
            lambda t, **_kw: self._FakeCi([self._stale_check(1500.0)]),
        )

        snap = gs.GateSnapshotRefresher().refresh(Config(repos=[], machines=[]))

        assert sha_as_of_calls == []
        assert compare_calls == []
        assert snap.get_branch_sha_as_of("acme/api", "main", 1500.0) is None

    def test_refresh_fail_open_caching_when_sha_as_of_is_unresolvable(
        self, monkeypatch,
    ) -> None:
        """An unresolvable historical SHA caches `None` rather than raising
        or crashing the whole refresh pass — the consumer
        (`_ci_stale_base_move_spared`) is what turns that into "stays
        stale"."""
        from coord.config import Config
        from coord.merge_queue import _ci_checks_are_stale, load_queue

        _seed_pending_merge()
        import coord.gate_snapshot as gs

        self._patch_anchors(monkeypatch, historical_sha=None)
        monkeypatch.setattr(
            gs, "build_ci_store",
            lambda t, **_kw: self._FakeCi([self._stale_check(500.0)]),
        )

        snap = gs.GateSnapshotRefresher().refresh(Config(repos=[], machines=[]))

        assert snap.get_branch_sha_as_of("acme/api", "main", 500.0) is None
        entry = load_queue()[0]
        checks = snap.list_checks_for_pr("acme/api", 7)
        assert _ci_checks_are_stale(
            checks, snap, "acme/api", "main", None, entry=entry,
        ) is True
