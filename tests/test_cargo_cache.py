"""#1402: shared per-machine cargo target dir + its bounded GC.

Covers the three acceptance criteria from the issue:

* two consecutive assignments on the same machine get the *same* target dir,
  and it lives outside the worktree base so cleanup can't destroy it;
* worktree cleanup no longer takes the build output with it;
* the cache's disk usage is bounded, and the bound is exercised here.
"""

from __future__ import annotations

import errno
import os
import time
from pathlib import Path

import pytest

from coord import cargo_cache
from coord.agent import stash_artifacts_for_branch

from tests.test_agent import _init_repo, _server, _spec, _write_config


class _FakeFcntlHeld:
    """Stand-in for the pieces of ``fcntl`` that ``cargo_cache._build_lock_held``
    uses, always reporting the probed lock as already held by someone else.

    #2729: the two tests below used to ``import fcntl`` directly and take a
    *real* OS-level advisory lock to simulate an external ``cargo`` process
    mid-build -- ``fcntl`` doesn't exist on Windows at all, so a bare
    ``import fcntl`` raised ``ModuleNotFoundError`` there before the test body
    even ran.  ``cargo_cache.py`` itself already degrades cleanly when
    ``fcntl`` is unavailable (``_build_lock_held`` returns ``False``), so the
    real gap was the test reaching past that guard for a module the platform
    may not have.  Patching ``cargo_cache.fcntl`` to this fake — same pattern
    ``tests/test_filelock.py`` uses for its ``_FakeMsvcrt`` -- exercises the
    *decision logic* (an ``OSError`` from ``flock`` means "a build is in
    flight", which must block pruning) without depending on a real OS lock
    primitive being available on the host running the test.
    """

    LOCK_EX = 1
    LOCK_NB = 2
    LOCK_UN = 4

    def flock(self, fd: int, op: int) -> None:
        if op & self.LOCK_UN:
            return
        raise OSError(errno.EAGAIN, "Resource temporarily unavailable")


def _fill(path: Path, nbytes: int, name: str = "blob.bin") -> Path:
    """Create *path* with a single file of exactly *nbytes*."""
    path.mkdir(parents=True, exist_ok=True)
    f = path / name
    f.write_bytes(b"x" * nbytes)
    return f


def _age(path: Path, seconds_ago: float) -> None:
    ts = time.time() - seconds_ago
    for p in sorted(path.rglob("*"), reverse=True):
        os.utime(p, (ts, ts))
    os.utime(path, (ts, ts))


# ── #1773: isolate this module from an ambient CARGO_TARGET_DIR ────────────
#
# Every coord worker subprocess already has CARGO_TARGET_DIR exported into
# its own environment before it ever runs pytest (coord/agent.py, #1402).
# This module's tests assert cargo_env()'s target-dir *resolution*, which
# only holds for a clean environment — cargo_env() correctly no-ops when the
# caller's env already carries CARGO_TARGET_DIR (an operator's explicit
# choice always wins, coord/cargo_cache.py:97, and that precedence is not
# touched here). The fixture below strips whatever is ambient before each
# test body runs.
#
# The module-scoped fixture that follows it *unconditionally* injects a
# fake ambient value for the whole module, regardless of what the host
# running pytest happens to have set. That makes the exposure reproducible
# on every machine, not just inside a worker, and is what makes
# ``test_module_is_isolated_from_ambient_cargo_target_dir`` below a real
# regression guard: delete or narrow the stripping fixture and that test
# (and the real-subprocess test further down) fails on any host.


@pytest.fixture(scope="module", autouse=True)
def _simulated_worker_ambient_cargo_target_dir():
    """Reproduce a coord worker's ambient CARGO_TARGET_DIR unconditionally,
    so the isolation fixture below is exercised on every test run."""
    sentinel = "/nonexistent/ambient-cargo-target-dir-from-a-worker-shell"
    previous = os.environ.get(cargo_cache.CARGO_ENV)
    os.environ[cargo_cache.CARGO_ENV] = sentinel
    try:
        yield sentinel
    finally:
        if previous is None:
            os.environ.pop(cargo_cache.CARGO_ENV, None)
        else:
            os.environ[cargo_cache.CARGO_ENV] = previous


@pytest.fixture(autouse=True)
def _strip_ambient_cargo_target_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """The actual #1773 fix: strip any ambient CARGO_TARGET_DIR (real, from
    a coord worker, or simulated by the fixture above) before each test body
    runs, so this module's tests don't depend on who — or what — invokes
    pytest. ``cargo_env()``'s operator-wins precedence is unchanged; this
    only isolates the test process's own environment."""
    monkeypatch.delenv(cargo_cache.CARGO_ENV, raising=False)


@pytest.fixture(autouse=True)
def _disable_free_disk_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate this module from the host's real free-disk state (#2316).

    ``AgentServer._gc_cargo_cache`` passes ``free_floor_bytes()`` — read from
    the real environment — into ``sweep()``, and the floor is compared against
    the *actual* free space of the filesystem holding the pytest ``tmp_path``.
    On a host whose disk has less than ``DEFAULT_FREE_FLOOR_GB`` (10 GiB)
    free, every ``clean_worktrees()`` call in this module would reclaim the
    tiny test caches to chase an unreachable shortfall, failing e.g.
    ``test_two_assignments_share_one_target_dir_that_survives_cleanup`` on
    any branch.  Turning the floor off (``0`` = disabled, see
    ``free_floor_bytes``) keeps these tests about the code, not the host.
    Tests that exercise the floor itself pass an explicit ``free_floor=`` or
    an explicit env dict, so they are unaffected."""
    monkeypatch.setenv(cargo_cache.FREE_FLOOR_ENV, "0")


def test_module_is_isolated_from_ambient_cargo_target_dir() -> None:
    """Regression for #1773. The module fixture above always exports an
    ambient CARGO_TARGET_DIR before this test body runs. If
    ``_strip_ambient_cargo_target_dir`` were deleted or narrowed to a single
    test, this assertion — and ``test_worker_spawn_exports_shared_cargo_target_dir``
    below — would fail on every host, not just inside a coord worker."""
    assert cargo_cache.CARGO_ENV not in os.environ


# ── target dir resolution ───────────────────────────────────────────────────


def test_target_dir_is_per_repo_under_state_dir(tmp_path: Path) -> None:
    d = cargo_cache.target_dir_for_repo("claude-coordinator", tmp_path)
    assert d == tmp_path / "cargo-target" / "claude-coordinator"


@pytest.mark.parametrize(
    "bad", ["", ".", "..", "a/b", "../escape", "with space", "tab\tname"]
)
def test_target_dir_rejects_unsafe_repo_names(bad: str, tmp_path: Path) -> None:
    """An unusable repo name opts that repo out rather than writing outside
    the cache root."""
    assert cargo_cache.target_dir_for_repo(bad, tmp_path) is None
    assert cargo_cache.cargo_env(bad, tmp_path, {}) == {}


def test_cargo_env_sets_shared_target_dir(tmp_path: Path) -> None:
    env = cargo_cache.cargo_env("api", tmp_path, {"PATH": "/usr/bin"})
    assert env == {"CARGO_TARGET_DIR": str(tmp_path / "cargo-target" / "api")}


def test_cargo_env_does_not_create_the_directory(tmp_path: Path) -> None:
    """cargo does its own mkdir -p, so a repo that never builds leaves no
    empty dir behind."""
    cargo_cache.cargo_env("api", tmp_path, {})
    assert not (tmp_path / "cargo-target").exists()


def test_cargo_env_respects_an_explicit_operator_override(tmp_path: Path) -> None:
    env = cargo_cache.cargo_env("api", tmp_path, {"CARGO_TARGET_DIR": "/mine"})
    assert env == {}


def test_cargo_env_disabled_by_env_var(tmp_path: Path) -> None:
    for falsey in ("0", "false", "no", "OFF", ""):
        assert (
            cargo_cache.cargo_env("api", tmp_path, {cargo_cache.ENABLE_ENV: falsey})
            == {}
        ), falsey
    assert cargo_cache.cargo_env("api", tmp_path, {cargo_cache.ENABLE_ENV: "1"})


# ── #3912: per-#3182-fan-out-leg target dir isolation ───────────────────────


def test_leg_suffix_none_is_unaffected(tmp_path: Path) -> None:
    """The common case — no `leg_suffix` — is byte-for-byte the pre-#3912
    bare per-repo target dir."""
    assert (
        cargo_cache.target_dir_for_repo("api", tmp_path, None)
        == tmp_path / "cargo-target" / "api"
    )
    assert cargo_cache.cargo_env("api", tmp_path, {}, leg_suffix=None) == {
        "CARGO_TARGET_DIR": str(tmp_path / "cargo-target" / "api"),
    }


def test_leg_suffix_nests_under_a_distinct_subdirectory(tmp_path: Path) -> None:
    """Two sibling #3182 fan-out legs get DISTINCT target dirs, nested under
    the same repo's cache root (so the existing repo-keyed GC protection
    still covers both)."""
    gtk = cargo_cache.target_dir_for_repo("api", tmp_path, "gtk")
    windows = cargo_cache.target_dir_for_repo("api", tmp_path, "windows")
    assert gtk != windows
    assert gtk == tmp_path / "cargo-target" / "api" / "fanout-leg" / "gtk"
    assert windows == tmp_path / "cargo-target" / "api" / "fanout-leg" / "windows"
    repo_root = tmp_path / "cargo-target" / "api"
    assert gtk.is_relative_to(repo_root)
    assert windows.is_relative_to(repo_root)


def test_leg_suffix_is_stable_across_retries_of_the_same_partition(
    tmp_path: Path,
) -> None:
    """A RETRY of the same capability partition on the same machine still
    warms the SAME leg-scoped cache — only concurrent DIFFERENT partitions
    must never share a directory."""
    first = cargo_cache.target_dir_for_repo("api", tmp_path, "gtk+windows")
    second = cargo_cache.target_dir_for_repo("api", tmp_path, "gtk+windows")
    assert first == second


def test_leg_suffix_plus_joined_capabilities_sanitized_to_a_safe_path(
    tmp_path: Path,
) -> None:
    """A multi-capability tag (`+`-joined, per `smoke_leg_issue_title`) is
    remapped to a single safe path component rather than rejected."""
    d = cargo_cache.target_dir_for_repo("api", tmp_path, "gtk+windows")
    assert d == tmp_path / "cargo-target" / "api" / "fanout-leg" / "gtk-windows"


def test_leg_suffix_unusable_falls_back_to_the_bare_repo_root(tmp_path: Path) -> None:
    """An unusable suffix must never be WORSE than having none — it falls
    back to the shared per-repo cache rather than opting the repo out."""
    d = cargo_cache.target_dir_for_repo("api", tmp_path, "../escape")
    assert d == tmp_path / "cargo-target" / "api"


def test_cargo_env_forwards_leg_suffix(tmp_path: Path) -> None:
    env = cargo_cache.cargo_env("api", tmp_path, {}, leg_suffix="gtk")
    assert env == {
        "CARGO_TARGET_DIR": str(
            tmp_path / "cargo-target" / "api" / "fanout-leg" / "gtk"
        ),
    }


def test_fanout_leg_profile_and_incremental_dirs_reachable(tmp_path: Path) -> None:
    """#3912 review: a fan-out leg's cache nests two levels deeper than an
    ordinary repo's (``<repo>/fanout-leg/<tag>/debug`` vs ``<repo>/debug``)
    — ``_MAX_PROFILE_DEPTH`` must reach it, or ``profile_dirs``/
    ``incremental_dirs`` silently stop seeing a leg's cache at all, and tier
    1/2 GC can never reclaim a single byte of it."""
    root = tmp_path / "cargo-target"
    repo = root / "api"
    leg_profile = repo / "fanout-leg" / "gtk-a1b2c3d4" / "debug"
    (leg_profile / ".fingerprint").mkdir(parents=True, exist_ok=True)
    _fill(leg_profile / "incremental", 300, name="chunk.bin")

    assert leg_profile in cargo_cache.profile_dirs(repo)
    assert (leg_profile / "incremental") in cargo_cache.incremental_dirs(repo)


def test_fanout_leg_build_lock_detected_at_nested_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3912 review: ``_build_lock_held`` (via ``build_active``) — "the most
    reliable 'is something compiling in here right now' signal" — must see
    a fan-out leg's own ``.cargo-lock``, not just an ordinary repo's."""
    monkeypatch.setattr(cargo_cache, "fcntl", _FakeFcntlHeld())
    root = tmp_path / "cargo-target"
    repo = root / "api"
    leg_profile = repo / "fanout-leg" / "gtk-a1b2c3d4" / "debug"
    leg_profile.mkdir(parents=True, exist_ok=True)
    (leg_profile / cargo_cache.BUILD_LOCK_NAME).write_text("")

    assert cargo_cache.build_active(repo) is True


# ── the cap ─────────────────────────────────────────────────────────────────


def test_cap_bytes_default_and_override() -> None:
    assert cargo_cache.cap_bytes({}) == int(
        cargo_cache.DEFAULT_CACHE_CAP_GB * 1024**3
    )
    assert cargo_cache.cap_bytes({cargo_cache.CAP_ENV: "2"}) == 2 * 1024**3
    # Non-numeric garbage falls back to the default rather than crashing the
    # sweep that calls it.
    assert cargo_cache.cap_bytes({cargo_cache.CAP_ENV: "banana"}) == int(
        cargo_cache.DEFAULT_CACHE_CAP_GB * 1024**3
    )
    # <= 0 disables the GC entirely.
    assert cargo_cache.cap_bytes({cargo_cache.CAP_ENV: "0"}) is None
    assert cargo_cache.cap_bytes({cargo_cache.CAP_ENV: "-1"}) is None


# ── the GC ──────────────────────────────────────────────────────────────────


def test_sweep_noop_when_no_cache_root(tmp_path: Path) -> None:
    r = cargo_cache.sweep(tmp_path, cap=100)
    assert r["cargo_cache_bytes"] == 0
    assert r["cargo_caches_evicted"] == 0


def test_sweep_keeps_everything_under_the_cap(tmp_path: Path) -> None:
    root = tmp_path / "cargo-target"
    _fill(root / "api", 500)
    _fill(root / "web", 500)
    r = cargo_cache.sweep(tmp_path, cap=10_000)
    assert r["cargo_cache_bytes"] == 1000
    assert r["cargo_caches_evicted"] == 0
    assert (root / "api").exists() and (root / "web").exists()


def test_sweep_bounds_disk_usage_by_evicting_lru_caches(tmp_path: Path) -> None:
    """The acceptance bound: over the cap, whole repo caches are evicted
    oldest-used-first until the total fits."""
    root = tmp_path / "cargo-target"
    _fill(root / "oldest", 1000)
    _fill(root / "middle", 1000)
    _fill(root / "newest", 1000)
    _age(root / "oldest", 3000)
    _age(root / "middle", 2000)
    _age(root / "newest", 10)

    r = cargo_cache.sweep(tmp_path, cap=2500)

    assert r["cargo_evicted_repos"] == ["oldest"]
    assert r["cargo_caches_evicted"] == 1
    assert r["cargo_cache_bytes"] == 2000
    assert r["cargo_over_cap"] is False
    assert not (root / "oldest").exists()
    assert (root / "middle").exists() and (root / "newest").exists()


def test_sweep_evicts_as_many_as_needed(tmp_path: Path) -> None:
    root = tmp_path / "cargo-target"
    for i, name in enumerate(["a", "b", "c"]):
        _fill(root / name, 1000)
        _age(root / name, 3000 - i * 1000)

    r = cargo_cache.sweep(tmp_path, cap=1000)

    assert r["cargo_evicted_repos"] == ["a", "b"]
    assert r["cargo_cache_bytes"] == 1000
    assert (root / "c").exists()


def test_sweep_never_evicts_a_cache_with_a_live_build(tmp_path: Path) -> None:
    """A protected repo (pending/running assignment) is skipped even when it
    is the LRU candidate — the GC must not delete a target dir out from under
    a running cargo build."""
    root = tmp_path / "cargo-target"
    _fill(root / "busy", 1000)
    _fill(root / "idle", 1000)
    _age(root / "busy", 5000)  # oldest → would be evicted first
    _age(root / "idle", 10)

    r = cargo_cache.sweep(tmp_path, cap=1500, protect_repos={"busy"})

    assert (root / "busy").exists()
    assert not (root / "idle").exists()
    assert r["cargo_evicted_repos"] == ["idle"]


def test_sweep_reports_over_cap_when_only_protected_caches_remain(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cargo-target"
    _fill(root / "busy", 5000)

    r = cargo_cache.sweep(tmp_path, cap=1000, protect_repos={"busy"})

    assert (root / "busy").exists()
    assert r["cargo_caches_evicted"] == 0
    assert r["cargo_over_cap"] is True


def test_sweep_dry_run_deletes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "cargo-target"
    _fill(root / "api", 5000)
    r = cargo_cache.sweep(tmp_path, cap=1000, dry_run=True)
    assert r["cargo_evicted_repos"] == ["api"]
    assert (root / "api").exists()


def test_sweep_disabled_cap_only_reports(tmp_path: Path) -> None:
    root = tmp_path / "cargo-target"
    _fill(root / "api", 5000)
    r = cargo_cache.sweep(tmp_path, cap=None)
    assert r["cargo_cache_bytes"] == 5000
    assert r["cargo_caches_evicted"] == 0
    assert (root / "api").exists()


def test_sweep_ignores_symlinks_in_the_cache_root(tmp_path: Path) -> None:
    """We never chase a symlink out of the cache root and delete something
    else on disk."""
    root = tmp_path / "cargo-target"
    root.mkdir(parents=True)
    outside = tmp_path / "precious"
    _fill(outside, 9000)
    (root / "link").symlink_to(outside)
    _fill(root / "api", 5000)

    r = cargo_cache.sweep(tmp_path, cap=1)

    assert outside.exists() and (outside / "blob.bin").exists()
    assert r["cargo_evicted_repos"] == ["api"]


# ── #2137: graduated intra-repo pruning ─────────────────────────────────────
#
# The all-or-nothing eviction these tests replace could not shrink a cache
# root holding a single oversized repo: evict the whole 38G tree, or (because
# a live worker protected it) evict nothing.  quadraui was the repo under
# heaviest churn, so it was protected most often, so it was the one that
# filled /home twice.


def _repo_cache(
    root: Path,
    name: str,
    *,
    warm: int = 0,
    incremental: int = 0,
    profile: str = "debug",
) -> Path:
    """A realistic per-repo cache: a profile dir with ``.fingerprint``/``deps``
    (what makes it a *profile* dir to the pruner), warm artifacts, and an
    optional ``incremental/`` tier-1 cache."""
    repo = root / name
    prof = repo / profile
    (prof / ".fingerprint").mkdir(parents=True, exist_ok=True)
    if warm:
        _fill(prof / "deps", warm, name="libwarm.rlib")
    if incremental:
        _fill(prof / "incremental", incremental, name="chunk.bin")
    return repo


def test_single_oversized_repo_is_pruned_not_evicted(tmp_path: Path) -> None:
    """Acceptance: a repo that exceeds the cap *on its own* comes back under
    it without an rmtree, and the warm artifacts outside the pruned tiers
    survive."""
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000, incremental=3000)

    r = cargo_cache.sweep(tmp_path, cap=2000)

    assert r["cargo_over_cap"] is False
    assert r["cargo_evicted_repos"] == []  # nothing was destroyed wholesale
    assert r["cargo_pruned_repos"] == ["quadraui"]
    assert r["cargo_pruned_bytes"] == 3000
    assert r["cargo_cache_bytes"] == 1000
    assert [p["tier"] for p in r["cargo_pruned"]] == ["incremental"]
    # The cache still exists and is still warm.
    assert repo.exists()
    assert (repo / "debug" / "deps" / "libwarm.rlib").exists()
    assert not (repo / "debug" / "incremental").exists()


def test_stale_profile_dirs_are_the_second_tier(tmp_path: Path) -> None:
    """Tier 2 only runs when tier 1 wasn't enough, and takes whole profile
    dirs (never individual files inside one)."""
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000, incremental=500)
    _repo_cache(root, "quadraui", warm=4000, profile="release")
    _age(repo / "release", 30 * 86400)

    r = cargo_cache.sweep(tmp_path, cap=2000, stale_after_secs=7 * 86400)

    tiers = [p["tier"] for p in r["cargo_pruned"]]
    assert tiers == ["incremental", "stale"]
    assert r["cargo_cache_bytes"] == 1000
    assert r["cargo_over_cap"] is False
    assert not (repo / "release").exists()
    assert (repo / "debug" / "deps" / "libwarm.rlib").exists()
    assert repo.exists() and r["cargo_evicted_repos"] == []


def test_recent_profile_dirs_are_not_stale(tmp_path: Path) -> None:
    """A profile dir in active use is not a tier-2 candidate — the sweep falls
    through to whole-directory eviction instead of pruning something warm."""
    root = tmp_path / "cargo-target"
    _repo_cache(root, "quadraui", warm=4000)

    r = cargo_cache.sweep(tmp_path, cap=1000, stale_after_secs=7 * 86400)

    assert [p["tier"] for p in r["cargo_pruned"]] == []
    assert r["cargo_evicted_repos"] == ["quadraui"]


def test_pruning_never_takes_a_subdirectory_of_a_profile(tmp_path: Path) -> None:
    """``debug/deps`` is not a prunable unit: removing it while leaving
    ``debug/.fingerprint`` behind is how a cold rebuild becomes a failed one."""
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=4000)
    _age(repo, 30 * 86400)

    stale = cargo_cache.stale_profile_dirs(repo, 7 * 86400, time.time())

    assert stale == [repo / "debug"]


def test_protected_repo_is_pruned_when_nothing_is_compiling(tmp_path: Path) -> None:
    """Protection exists to stop deleting a target dir out from under rustc —
    which is much narrower than "this repo has an assignment"."""
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000, incremental=3000)

    r = cargo_cache.sweep(tmp_path, cap=2000, protect_repos={"quadraui"})

    assert r["cargo_pruned_repos"] == ["quadraui"]
    assert r["cargo_prune_blocked"] == []
    assert r["cargo_over_cap"] is False
    assert repo.exists()
    assert (repo / "debug" / "deps" / "libwarm.rlib").exists()


def test_protected_repo_with_a_live_build_is_left_alone_and_escalates(
    tmp_path: Path, monkeypatch
) -> None:
    """cargo holds an exclusive flock on ``<target>/<profile>/.cargo-lock``
    for the duration of a build, so a held lock means "do not touch this
    tree" — and the sweep must then *report* the overage rather than
    returning quietly the way it did while 38G piled up.

    #2729: the held lock is simulated via a fake ``fcntl`` (see
    ``_FakeFcntlHeld`` above) rather than a real OS-level flock — ``fcntl``
    doesn't exist on Windows, and this test cares about the decision logic
    ("a build is in flight" blocks pruning), not the OS lock primitive
    itself.
    """
    monkeypatch.setattr(cargo_cache, "fcntl", _FakeFcntlHeld())

    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000, incremental=3000)
    lock = repo / "debug" / cargo_cache.BUILD_LOCK_NAME
    lock.write_text("")

    r = cargo_cache.sweep(tmp_path, cap=2000, protect_repos={"quadraui"})

    assert r["cargo_pruned"] == []
    assert r["cargo_prune_blocked"] == ["quadraui"]
    assert r["cargo_over_cap"] is True
    assert "live build" in r["cargo_over_cap_reason"]
    assert (repo / "debug" / "incremental").exists()


def test_an_unprotected_repo_with_a_live_build_is_left_alone_too(
    tmp_path: Path, monkeypatch
) -> None:
    """An operator's own ``cargo build`` against the shared cache holds no
    coord assignment.  Refusing to reclaim costs disk (and says so); rmtree-ing
    39G out from under their rustc costs them the build.

    #2729: same fake-``fcntl`` seam as the test above.
    """
    monkeypatch.setattr(cargo_cache, "fcntl", _FakeFcntlHeld())

    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=4000, incremental=1000)
    lock = repo / "debug" / cargo_cache.BUILD_LOCK_NAME
    lock.write_text("")

    r = cargo_cache.sweep(tmp_path, cap=100)

    assert r["cargo_evicted_repos"] == []
    assert r["cargo_pruned"] == []
    assert r["cargo_prune_blocked"] == ["quadraui"]
    assert r["cargo_over_cap"] is True
    assert repo.exists()


def test_build_active_is_false_for_an_idle_cache(tmp_path: Path) -> None:
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=10)
    (repo / "debug" / cargo_cache.BUILD_LOCK_NAME).write_text("")
    assert cargo_cache.build_active(repo) is False


def test_build_active_fails_safe_when_a_probe_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusing to prune costs disk; pruning mid-rustc costs a build."""
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=10)

    def _boom(_path):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(cargo_cache, "_build_lock_held", _boom)
    assert cargo_cache.build_active(repo) is True


def test_prune_then_still_over_cap_reports_the_overage(tmp_path: Path) -> None:
    """Pruning helps but isn't enough, and the repo is protected so it can't
    be evicted: `cargo_over_cap` must say so with a reason."""
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=4000, incremental=500)

    r = cargo_cache.sweep(tmp_path, cap=1000, protect_repos={"quadraui"})

    assert r["cargo_pruned_bytes"] == 500
    assert r["cargo_cache_bytes"] == 4000
    assert r["cargo_over_cap"] is True
    assert "protected" in r["cargo_over_cap_reason"]
    assert "quadraui" in r["cargo_over_cap_reason"]
    assert (repo / "debug" / "deps" / "libwarm.rlib").exists()


def test_prune_falls_back_to_eviction_when_unprotected(tmp_path: Path) -> None:
    """Tier 3 is still there: pruning first, whole-directory eviction only if
    the cheaper tiers left us over the cap."""
    root = tmp_path / "cargo-target"
    _repo_cache(root, "quadraui", warm=4000, incremental=500)

    r = cargo_cache.sweep(tmp_path, cap=1000)

    assert r["cargo_pruned_bytes"] == 500
    assert r["cargo_evicted_repos"] == ["quadraui"]
    assert r["cargo_cache_bytes"] == 0
    assert r["cargo_over_cap"] is False


def test_prune_dry_run_mutates_nothing_on_disk(tmp_path: Path) -> None:
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000, incremental=3000)
    before = sorted(str(p) for p in repo.rglob("*"))

    r = cargo_cache.sweep(tmp_path, cap=2000, dry_run=True)

    assert r["cargo_pruned_bytes"] == 3000
    assert r["cargo_cache_bytes"] == 1000  # what it *would* be
    assert sorted(str(p) for p in repo.rglob("*")) == before


def test_free_disk_floor_reclaims_even_under_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2137 item 4: what actually bit was 0 bytes free, not "over cap" — the
    per-checkout target/ dirs the cap cannot see are what filled the disk."""
    from types import SimpleNamespace

    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000, incremental=3000)
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=99_000, free=1000),
    )

    r = cargo_cache.sweep(tmp_path, cap=1_000_000, free_floor=3000)

    assert r["cargo_disk_low"] is True
    assert r["cargo_disk_free_bytes"] == 1000
    assert r["cargo_pruned_bytes"] == 3000  # the 2000-byte shortfall, tier 1
    # The configured cap is reported unchanged; only the effective limit moved.
    assert r["cargo_cap_bytes"] == 1_000_000
    assert r["cargo_limit_bytes"] == 2000
    assert (repo / "debug" / "deps" / "libwarm.rlib").exists()


def test_free_disk_floor_is_quiet_when_there_is_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    root = tmp_path / "cargo-target"
    _repo_cache(root, "quadraui", warm=1000, incremental=3000)
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=1_000, free=99_000),
    )

    r = cargo_cache.sweep(tmp_path, cap=1_000_000, free_floor=3000)

    assert r["cargo_disk_low"] is False
    assert r["cargo_pruned"] == []


def test_free_floor_and_stale_env_overrides() -> None:
    assert cargo_cache.free_floor_bytes({}) == int(
        cargo_cache.DEFAULT_FREE_FLOOR_GB * 1024**3
    )
    assert cargo_cache.free_floor_bytes({cargo_cache.FREE_FLOOR_ENV: "2"}) == 2 * 1024**3
    assert cargo_cache.free_floor_bytes({cargo_cache.FREE_FLOOR_ENV: "0"}) is None
    assert cargo_cache.free_floor_bytes({cargo_cache.FREE_FLOOR_ENV: "banana"}) == int(
        cargo_cache.DEFAULT_FREE_FLOOR_GB * 1024**3
    )
    assert cargo_cache.stale_secs({cargo_cache.STALE_DAYS_ENV: "2"}) == 2 * 86400
    assert cargo_cache.stale_secs({cargo_cache.STALE_DAYS_ENV: "0"}) is None


def test_is_low_disk_hold_reason() -> None:
    """The marker `AgentServer.assign`'s low-disk refusal embeds, and
    `coord.dispatch`/`coord.drive_queue` recognise, to tell a transient,
    self-clearing disk hold apart from any other dispatch refusal."""
    assert cargo_cache.is_low_disk_hold_reason(
        f"refusing: disk is low. {cargo_cache.LOW_DISK_HOLD_MARKER}"
    )
    assert not cargo_cache.is_low_disk_hold_reason("refusing: repo path missing")
    assert not cargo_cache.is_low_disk_hold_reason(None)
    assert not cargo_cache.is_low_disk_hold_reason("")


# ── #2919: per-checkout target/ dirs, outside the cache root ───────────────
#
# The free-space floor could previously only ever reclaim from the shared
# cache — but the 2026-08-28 incident found 14G sitting untouched for 63
# days in a per-checkout ``target/`` two directories away, while the sweep
# evicted the *entire* shared cache (which grew back within the hour) to
# compensate for bytes it structurally could not see.


def test_checkout_stale_env_override() -> None:
    assert cargo_cache.checkout_stale_secs({}) == int(
        cargo_cache.DEFAULT_CHECKOUT_STALE_DAYS * 86400
    )
    assert (
        cargo_cache.checkout_stale_secs({cargo_cache.CHECKOUT_STALE_DAYS_ENV: "5"})
        == 5 * 86400
    )
    assert (
        cargo_cache.checkout_stale_secs({cargo_cache.CHECKOUT_STALE_DAYS_ENV: "0"})
        is None
    )


def test_stale_checkout_targets_filters_by_age(tmp_path: Path) -> None:
    old = tmp_path / "old" / "target"
    _fill(old, 10)
    _age(old, 40 * 86400)
    new = tmp_path / "new" / "target"
    _fill(new, 10)

    result = cargo_cache.stale_checkout_targets([old, new], 30 * 86400, time.time())

    assert result == [old]


def test_free_floor_reclaims_stale_checkout_target_before_touching_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cheapest thing on the disk — a stale, idle per-checkout target/ —
    is reclaimed before the shared cache's own limit is ever tightened."""
    from types import SimpleNamespace

    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=5000)
    checkout_target = tmp_path / "src" / "quadraui" / "target"
    _fill(checkout_target, 4000)
    _age(checkout_target, 60 * 86400)
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=97_000, free=3000),
    )

    r = cargo_cache.sweep(
        tmp_path,
        cap=1_000_000,
        free_floor=5000,
        checkout_target_dirs=[checkout_target],
    )

    assert r["cargo_checkout_pruned_bytes"] == 4000
    assert r["cargo_checkout_pruned"] == [{"path": str(checkout_target), "bytes": 4000}]
    assert not checkout_target.exists()
    # The gap (2000) was fully closed by the checkout tier alone.
    assert r["cargo_disk_low"] is False
    assert r["cargo_pruned"] == []  # the cache itself was never touched
    assert (repo / "debug" / "deps" / "libwarm.rlib").exists()


def test_free_floor_checkout_reclaim_dry_run_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    root = tmp_path / "cargo-target"
    _repo_cache(root, "quadraui", warm=5000)
    checkout_target = tmp_path / "src" / "quadraui" / "target"
    _fill(checkout_target, 4000)
    _age(checkout_target, 60 * 86400)
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=97_000, free=3000),
    )

    r = cargo_cache.sweep(
        tmp_path,
        cap=1_000_000,
        free_floor=5000,
        dry_run=True,
        checkout_target_dirs=[checkout_target],
    )

    assert r["cargo_checkout_pruned_bytes"] == 4000  # what it *would* free
    assert checkout_target.exists()


def test_free_floor_checkout_target_with_live_build_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``build_active`` gates the new tier exactly the way it gates the
    shared cache's own tiers: a live build lock means "do not touch this",
    even though the dir is otherwise stale and would qualify."""
    from types import SimpleNamespace

    monkeypatch.setattr(cargo_cache, "fcntl", _FakeFcntlHeld())

    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000, incremental=3000)
    checkout_target = tmp_path / "src" / "quadraui" / "target"
    _fill(checkout_target, 4000)
    (checkout_target / cargo_cache.BUILD_LOCK_NAME).write_text("")
    _age(checkout_target, 60 * 86400)
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=99_000, free=1000),
    )

    r = cargo_cache.sweep(
        tmp_path,
        cap=1_000_000,
        free_floor=3000,
        checkout_target_dirs=[checkout_target],
    )

    assert checkout_target.exists()
    assert r["cargo_checkout_pruned"] == []
    assert r["cargo_checkout_prune_blocked"] == [str(checkout_target)]
    # Falls through to the cache's own tiers for the shortfall instead.
    assert r["cargo_pruned_bytes"] == 3000
    assert (repo / "debug" / "deps" / "libwarm.rlib").exists()


def test_free_floor_unreachable_skips_eviction_and_reports_top_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2919 item 3: when even zeroing the entire cache could not close the
    shortfall, tier-3 whole-cache eviction buys nothing and is skipped — the
    cheap tiers still run, and the reason names the top non-cache dirs."""
    from types import SimpleNamespace

    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000, incremental=500)
    # Not stale (freshly created) -- too recent to reclaim, but still the
    # biggest thing on the disk and worth naming.
    checkout_target = tmp_path / "src" / "quadraui" / "target"
    _fill(checkout_target, 9000)
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=98_000, free=2000),
    )

    r = cargo_cache.sweep(
        tmp_path,
        cap=1_000_000,
        free_floor=20_000,
        checkout_target_dirs=[checkout_target],
    )

    assert r["cargo_floor_unreachable"] is True
    assert r["cargo_evicted_repos"] == []  # tier 3 skipped: it couldn't help
    assert repo.exists()
    # Tiers 1-2 (the cheap ones) still ran.
    assert r["cargo_pruned_bytes"] == 500
    assert r["cargo_cache_bytes"] == 1000
    assert "top non-cache consumers" in r["cargo_over_cap_reason"]
    assert str(checkout_target) in r["cargo_over_cap_reason"]


def test_free_floor_reachable_still_evicts_when_cache_is_the_dominant_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance: existing #2137 floor behaviour is unchanged when the
    shortfall *can* be closed by the cache alone."""
    from types import SimpleNamespace

    root = tmp_path / "cargo-target"
    _repo_cache(root, "quadraui", warm=4000)
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=99_500, free=500),
    )

    r = cargo_cache.sweep(tmp_path, cap=1_000_000, free_floor=3000)

    assert r["cargo_floor_unreachable"] is False
    assert r["cargo_evicted_repos"] == ["quadraui"]
    assert r["cargo_cache_bytes"] == 0


def test_free_floor_unreachable_reason_set_even_when_cache_already_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression (#2919 review): when the cache is already at/near 0 bytes —
    e.g. right after a prior tier-3 eviction, which is exactly the state the
    2026-08-28 incident left the cache in (``cargo_cache_bytes: 0``) — and the
    free-space floor is still breached, the ``total <= limit`` early return
    must not swallow the floor-unreachable verdict.  ``total`` and ``limit``
    are both ``0`` in that state, so the guard fires before the reclaim tiers
    even run; ``cargo_over_cap_reason`` and the WARN log still have to land,
    the same as when there was cache left to try tiers 1-2 against."""
    from types import SimpleNamespace

    root = tmp_path / "cargo-target"
    root.mkdir(parents=True)  # cache root exists but already empty
    checkout_target = tmp_path / "src" / "quadraui" / "target"
    _fill(checkout_target, 500)  # too small (and not stale) to close the gap
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=99_800, free=200),
    )

    with caplog.at_level("WARNING", logger=cargo_cache._log.name):
        r = cargo_cache.sweep(
            tmp_path,
            cap=1_000_000,
            free_floor=10_000,
            checkout_target_dirs=[checkout_target],
        )

    assert r["cargo_cache_bytes"] == 0
    assert r["cargo_floor_unreachable"] is True
    assert r["cargo_over_cap_reason"] is not None
    assert "top non-cache consumers" in r["cargo_over_cap_reason"]
    assert any("floor unreachable" in rec.message for rec in caplog.records)


def test_pruning_never_follows_a_symlink_out_of_the_cache(tmp_path: Path) -> None:
    """The #1402 guard, re-asserted against the new tiers: an ``incremental``
    symlink pointing outside the cache is not a prune candidate."""
    root = tmp_path / "cargo-target"
    repo = _repo_cache(root, "quadraui", warm=1000)
    outside = tmp_path / "precious"
    _fill(outside, 9000)
    (repo / "debug" / "incremental").symlink_to(outside, target_is_directory=True)

    r = cargo_cache.sweep(tmp_path, cap=100, protect_repos={"quadraui"})

    assert cargo_cache.incremental_dirs(repo) == []
    assert r["cargo_pruned"] == []
    assert outside.exists() and (outside / "blob.bin").exists()


# ── #2137: the GC's verdict reaches a reader ────────────────────────────────


def test_gc_status_roundtrip(tmp_path: Path) -> None:
    result = {"cargo_over_cap": True, "cargo_over_cap_reason": "38.0G of 20.0G cap"}
    cargo_cache.write_gc_status(tmp_path, result, now=1234.0)

    status = cargo_cache.read_gc_status(tmp_path)
    assert status["cargo_over_cap"] is True
    assert status["checked_at"] == 1234.0
    assert status["cargo_over_cap_reason"] == "38.0G of 20.0G cap"


def test_gc_status_absent_or_corrupt_is_none(tmp_path: Path) -> None:
    assert cargo_cache.read_gc_status(tmp_path) is None
    cargo_cache.gc_status_path(tmp_path).write_text("{not json")
    assert cargo_cache.read_gc_status(tmp_path) is None


def test_agent_gc_publishes_the_over_cap_verdict(tmp_path: Path) -> None:
    """``cargo_over_cap`` used to be set by ``sweep`` and read by nothing at
    all.  The agent now parks it where the health check finds it."""
    server = _server(tmp_path)
    root = server.state_dir / "cargo-target"
    _repo_cache(root, "api", warm=5000)
    try:
        result = server._gc_cargo_cache()
    finally:
        server.shutdown()

    status = cargo_cache.read_gc_status(server.state_dir)
    assert status is not None
    assert status["cargo_cache_bytes"] == result["cargo_cache_bytes"]
    assert "checked_at" in status


def test_gc_cargo_cache_wires_local_checkout_target_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2919 review: ``AgentServer._gc_cargo_cache`` — the automatic sweep run
    after every worktree clean, the exact code path that produced the
    2026-08-28 incident — must feed real per-checkout ``target/`` paths into
    ``sweep()``'s ``checkout_target_dirs``.  Before this fix that parameter
    was always left at its default (``None``) in production, so the whole
    non-cache reclaim tier was dead code outside ``cargo_cache.sweep()``'s own
    unit tests: a stale ``~/src/<repo>/target`` would never actually be
    reclaimed, no matter how far the free-space floor was breached.
    """
    from types import SimpleNamespace

    from coord.config import load as load_config

    repo = _init_repo(tmp_path / "repo")
    checkout_target = repo / "target"
    _fill(checkout_target, 9000)
    _age(checkout_target, 60 * 86400)

    cfg_path = _write_config(
        tmp_path / "coordinator.yml", repos=["api"], repo_paths={"api": str(repo)}
    )
    cfg = load_config(cfg_path)

    server = _server(tmp_path, repo_path=repo, health_config=cfg)
    root = server.state_dir / "cargo-target"
    _repo_cache(root, "api", warm=1000)

    monkeypatch.setenv(cargo_cache.FREE_FLOOR_ENV, "1")
    monkeypatch.setattr(
        cargo_cache.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=99_000, free=1000),
    )
    try:
        result = server._gc_cargo_cache()
    finally:
        server.shutdown()

    # Reclaimed — not just scanned — which only happens if the checkout's
    # real `target/` path reached `sweep()` at all.
    assert result["cargo_checkout_pruned_bytes"] == 9000
    assert result["cargo_checkout_pruned"] == [
        {"path": str(checkout_target), "bytes": 9000}
    ]
    assert not checkout_target.exists()


# ── agent wiring ────────────────────────────────────────────────────────────


def test_worker_spawn_exports_shared_cargo_target_dir(tmp_path: Path) -> None:
    """The worker subprocess gets CARGO_TARGET_DIR pointing at the shared
    per-repo cache — not at anything inside its ephemeral worktree."""
    import coord.agent as agent_mod

    repo = _init_repo(tmp_path / "repo")
    server = _server(tmp_path, argv=["/bin/sh", "-c", "true"], repo_path=repo)
    captured: list[dict] = []
    real_popen = agent_mod.subprocess.Popen

    def recording_popen(argv, *args, **kwargs):
        if kwargs.get("start_new_session"):
            captured.append(dict(kwargs.get("env") or {}))
        return real_popen(argv, *args, **kwargs)

    agent_mod.subprocess.Popen = recording_popen  # type: ignore[assignment]
    try:
        a = server.assign(_spec(repo))
        server.wait_for(a.id)
    finally:
        agent_mod.subprocess.Popen = real_popen  # type: ignore[assignment]
        server.shutdown()

    assert captured, "worker Popen was not called"
    target = captured[0].get("CARGO_TARGET_DIR")
    assert target == str(server.state_dir / "cargo-target" / "api")
    # The whole point: it is NOT inside the worktree that cleanup removes.
    assert not target.startswith(str(server.state_dir / "worktrees"))


def test_two_assignments_share_one_target_dir_that_survives_cleanup(
    tmp_path: Path,
) -> None:
    """Acceptance: consecutive assignments on the same machine resolve to the
    same warm cache, and ``clean_worktrees`` does not destroy it."""
    server = _server(tmp_path)
    first = cargo_cache.cargo_env("api", server.state_dir, {})
    second = cargo_cache.cargo_env("api", server.state_dir, {})
    assert first == second and first

    cache = Path(first["CARGO_TARGET_DIR"])
    _fill(cache / "debug", 4096, name="coord-tui")

    # Simulate a finished worker's worktree and sweep it away.
    wt = server.state_dir / "worktrees" / "old-assignment"
    wt.mkdir(parents=True)
    (wt / "data.txt").write_text("x")
    old = time.time() - 3600
    os.utime(wt, (old, old))
    result = server.clean_worktrees(recent_secs=0)

    assert result["cleaned"] == 1
    assert not wt.exists()
    assert (cache / "debug" / "coord-tui").exists()  # build output survives
    assert result["cargo_cache_bytes"] == 4096


def test_clean_worktrees_protects_caches_of_running_assignments(
    tmp_path: Path,
) -> None:
    """``AgentServer._gc_cargo_cache`` feeds the live repo set through to the
    sweep, so an in-flight build's cache is never evicted."""
    import coord.agent as agent_mod

    repo = _init_repo(tmp_path / "repo")
    server = _server(tmp_path, argv=["/bin/sh", "-c", "sleep 30"], repo_path=repo)
    root = server.state_dir / "cargo-target"
    _fill(root / "api", 5000)
    _age(root / "api", 9999)
    try:
        server.assign(_spec(repo))
        # Wait for the assignment to be registered as running.
        for _ in range(200):
            if any(
                a.status == agent_mod.RUNNING for a in server._assignments.values()
            ):
                break
            time.sleep(0.02)
        r = cargo_cache.sweep(
            server.state_dir,
            cap=100,
            protect_repos={
                a.spec.repo_name
                for a in server._assignments.values()
                if a.status in (agent_mod.PENDING, agent_mod.RUNNING)
            },
        )
        assert r["cargo_caches_evicted"] == 0
        assert (root / "api").exists()
    finally:
        server.shutdown()


# ── artifact stashing against the shared cache (#1357 guard) ────────────────


@pytest.mark.parametrize(
    "pattern,expected",
    [
        ("tui/target/debug/coord-tui", "debug/coord-tui"),
        ("target/release/app", "release/app"),
        ("a/b/target/debug/*.so", "debug/*.so"),
        ("dist/app", None),
        ("target", None),
        ("../target/debug/x", None),
    ],
)
def test_cargo_relative_pattern(pattern: str, expected: str | None) -> None:
    from coord.agent import cargo_relative_pattern

    assert cargo_relative_pattern(pattern) == expected


def test_stash_falls_back_to_shared_cargo_target_dir(tmp_path: Path) -> None:
    """#1402 + #1357: with CARGO_TARGET_DIR redirected, an ``artifact_paths``
    glob like ``tui/target/debug/coord-tui`` no longer resolves inside the
    worktree — it must resolve against the shared cache instead of silently
    stashing zero files."""
    state = tmp_path / "state"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _fill(state / "cargo-target" / "api" / "debug", 4096, name="coord-tui")

    unmatched: list[str] = []
    copied = stash_artifacts_for_branch(
        worktree,
        "issue-1-x",
        "api",
        ["tui/target/debug/coord-tui"],
        state,
        unmatched_out=unmatched,
    )

    assert copied == 1
    assert unmatched == []
    assert (state / "artifacts" / "api" / "issue-1-x" / "coord-tui").exists()


def test_stash_falls_back_to_the_fanout_leg_cargo_target_dir(tmp_path: Path) -> None:
    """#3912 review: a #3182 fan-out leg builds into its OWN nested target
    dir (``<cache>/<repo>/fanout-leg/<tag>/...``), not the bare per-repo
    cache — the stash fallback must look in the SAME place the build
    actually used, via the same ``leg_suffix`` the build itself passed to
    ``cargo_env``, or a fan-out leg's artifacts silently miss."""
    state = tmp_path / "state"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _fill(
        state / "cargo-target" / "api" / "fanout-leg" / "gtk-abcd1234" / "debug",
        4096, name="coord-tui",
    )

    unmatched: list[str] = []
    copied = stash_artifacts_for_branch(
        worktree,
        "issue-1-x",
        "api",
        ["tui/target/debug/coord-tui"],
        state,
        unmatched_out=unmatched,
        leg_suffix="gtk-abcd1234",
    )

    assert copied == 1
    assert unmatched == []
    assert (state / "artifacts" / "api" / "issue-1-x" / "coord-tui").exists()


def test_stash_without_leg_suffix_misses_a_fanout_leg_build(tmp_path: Path) -> None:
    """The flip side: with no ``leg_suffix`` (the pre-#3912 call shape), a
    fan-out leg's nested build is NOT where the fallback looks — pinning
    that this parameter is load-bearing, not cosmetic."""
    state = tmp_path / "state"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _fill(
        state / "cargo-target" / "api" / "fanout-leg" / "gtk-abcd1234" / "debug",
        4096, name="coord-tui",
    )

    unmatched: list[str] = []
    copied = stash_artifacts_for_branch(
        worktree,
        "issue-1-x",
        "api",
        ["tui/target/debug/coord-tui"],
        state,
        unmatched_out=unmatched,
    )

    assert copied == 0
    assert unmatched == ["tui/target/debug/coord-tui"]


def test_stash_prefers_the_worktree_copy_when_present(tmp_path: Path) -> None:
    """The fallback is only a fallback — an in-worktree build (no shared
    cache, or a repo that ignores CARGO_TARGET_DIR) still wins."""
    state = tmp_path / "state"
    worktree = tmp_path / "wt"
    _fill(worktree / "tui" / "target" / "debug", 4096, name="coord-tui")
    _fill(state / "cargo-target" / "api" / "debug", 8192, name="coord-tui")

    copied = stash_artifacts_for_branch(
        worktree, "issue-1-x", "api", ["tui/target/debug/coord-tui"], state
    )

    assert copied == 1
    stashed = state / "artifacts" / "api" / "issue-1-x" / "coord-tui"
    assert stashed.stat().st_size == 4096


def test_stash_still_reports_a_real_miss(tmp_path: Path) -> None:
    """A pattern that matches neither the worktree nor the cache is still
    reported as unmatched — the fallback must not mask #1323's signal."""
    state = tmp_path / "state"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (state / "cargo-target" / "api").mkdir(parents=True)

    unmatched: list[str] = []
    copied = stash_artifacts_for_branch(
        worktree,
        "issue-1-x",
        "api",
        ["tui/target/debug/coord-tui"],
        state,
        unmatched_out=unmatched,
    )

    assert copied == 0
    assert unmatched == ["tui/target/debug/coord-tui"]


# ── superseded-artifact tier + fanout-leg pruning ───────────────────────────

HOUR = 3600.0


def _hx(n: int) -> str:
    """A 16-hex cargo metadata hash."""
    return f"{n:016x}"


def _art(
    d: Path, stem: str, h: int, hours_ago: float, nbytes: int = 100, ext: str = ""
) -> Path:
    """One hashed cargo output ``<stem>-<hash><ext>`` with a controlled mtime."""
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{stem}-{_hx(h)}{ext}"
    p.write_bytes(b"x" * nbytes)
    ts = time.time() - hours_ago * HOUR
    os.utime(p, (ts, ts))
    return p


def _fp(profile: Path, name: str, h: int) -> Path:
    fp = profile / ".fingerprint" / f"{name}-{_hx(h)}"
    fp.mkdir(parents=True, exist_ok=True)
    (fp / "invoked.timestamp").write_text("")
    return fp


def _profile(repo: Path, name: str = "debug") -> Path:
    prof = repo / name
    (prof / ".fingerprint").mkdir(parents=True, exist_ok=True)
    (prof / "deps").mkdir(parents=True, exist_ok=True)
    return prof


def _sweep(tmp_path: Path, **kw):
    kw.setdefault("cap", 1)
    kw.setdefault("stale_after_secs", None)
    # Protected, so a cap this small cannot fall through to whole-repo
    # eviction and hide what the tier under test did.
    kw.setdefault("protect_repos", {"r", "quadraui"})
    return cargo_cache.sweep(tmp_path, **kw)


def test_superseded_keeps_newest_and_in_grace_copies(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "quadraui"
    deps = _profile(repo) / "deps"
    hours = [0.2, 0.8, 10, 20, 30]
    copies = [_art(deps, "conformance", i + 1, h) for i, h in enumerate(hours)]

    r = _sweep(tmp_path, protect_repos={"quadraui"})

    assert [p.exists() for p in copies] == [True, True, False, False, False]
    assert [p["tier"] for p in r["cargo_pruned"]] == ["superseded"]
    assert r["cargo_pruned_bytes"] == 300
    assert r["cargo_cache_bytes"] == 200


def test_superseded_keeps_newest_even_when_outside_grace(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "quadraui"
    deps = _profile(repo) / "deps"
    copies = [_art(deps, "conformance", i + 1, h) for i, h in enumerate([8, 12, 40])]

    _sweep(tmp_path)

    assert [p.exists() for p in copies] == [True, False, False]


def test_superseded_newest_is_kept_per_kind(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    deps = _profile(repo) / "deps"
    keep = [
        _art(deps, "libfoo", 1, 20, ext=".rlib"),
        _art(deps, "libfoo", 1, 20, ext=".rmeta"),
        _art(deps, "foo", 1, 20, ext=".d"),
        _art(deps, "foo", 1, 20),
        _art(deps, "foo", 1, 20, ext=".o"),
    ]
    drop = [
        _art(deps, "libfoo", 2, 30, ext=".rlib"),
        _art(deps, "libfoo", 2, 30, ext=".rmeta"),
        _art(deps, "foo", 2, 30, ext=".d"),
        _art(deps, "foo", 2, 30),
        _art(deps, "foo", 2, 30, ext=".o"),
    ]

    _sweep(tmp_path)

    assert all(p.exists() for p in keep)
    assert not any(p.exists() for p in drop)


def test_superseded_names_do_not_cross_groups(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    deps = _profile(repo) / "deps"
    a = _art(deps, "alpha", 1, 50)
    b = _art(deps, "beta", 2, 50)
    # Not a hashed artifact name: never grouped, never touched.
    other = deps / "libwarm.rlib"
    other.write_bytes(b"x" * 10)
    os.utime(other, (time.time() - 500 * HOUR,) * 2)

    _sweep(tmp_path)

    assert a.exists() and b.exists() and other.exists()


def test_superseded_covers_examples_dir(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    ex = _profile(repo) / "examples"
    old = _art(ex, "gallery", 1, 40)
    new = _art(ex, "gallery", 2, 20)

    _sweep(tmp_path)

    assert new.exists() and not old.exists()


def test_superseded_deletes_oldest_first_and_stops_under_cap(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    deps = _profile(repo) / "deps"
    newest = _art(deps, "t", 1, 10)
    mid = _art(deps, "t", 2, 20)
    oldest = _art(deps, "t", 3, 30)

    r = _sweep(tmp_path, cap=200)

    assert newest.exists() and mid.exists() and not oldest.exists()
    assert r["cargo_over_cap"] is False


def test_superseded_runs_before_stale_profile_tier(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    prof = _profile(repo)
    _art(prof / "deps", "t", 1, 10)
    _art(prof / "deps", "t", 2, 30)

    r = cargo_cache.sweep(tmp_path, cap=100, stale_after_secs=3600.0)

    assert [p["tier"] for p in r["cargo_pruned"]] == ["superseded"]
    assert prof.exists()


def test_superseded_grace_env_knob(monkeypatch: pytest.MonkeyPatch) -> None:
    assert cargo_cache.superseded_grace_secs({}) == 1 * HOUR
    env = {cargo_cache.SUPERSEDED_GRACE_ENV: "12"}
    assert cargo_cache.superseded_grace_secs(env) == 12 * HOUR
    assert cargo_cache.superseded_grace_secs({cargo_cache.SUPERSEDED_GRACE_ENV: "0"}) is None
    assert cargo_cache.superseded_grace_secs({cargo_cache.SUPERSEDED_GRACE_ENV: "junk"}) == 1 * HOUR


def test_superseded_grace_is_read_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(cargo_cache.SUPERSEDED_GRACE_ENV, "24")
    repo = tmp_path / "cargo-target" / "r"
    deps = _profile(repo) / "deps"
    a = _art(deps, "t", 1, 1)
    b = _art(deps, "t", 2, 20)
    c = _art(deps, "t", 3, 30)

    _sweep(tmp_path)

    assert a.exists() and b.exists() and not c.exists()


def test_superseded_disabled_with_nonpositive_grace(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    deps = _profile(repo) / "deps"
    _art(deps, "t", 1, 10)
    old = _art(deps, "t", 2, 30)

    _sweep(tmp_path, superseded_grace=None)

    assert old.exists()


def test_superseded_never_prunes_while_a_build_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cargo_cache, "fcntl", _FakeFcntlHeld())
    repo = tmp_path / "cargo-target" / "quadraui"
    prof = _profile(repo)
    (prof / cargo_cache.BUILD_LOCK_NAME).write_text("")
    deps = prof / "deps"
    _art(deps, "t", 1, 10)
    old = _art(deps, "t", 2, 30)
    fp = _fp(prof, "t", 2)

    r = _sweep(tmp_path, protect_repos={"quadraui"})

    assert old.exists() and fp.exists()
    assert r["cargo_pruned"] == []
    assert r["cargo_prune_blocked"] == ["quadraui"]
    assert r["cargo_over_cap"] is True


def test_superseded_never_prunes_while_a_compiler_targets_the_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cargo_cache, "_compiler_process_against", lambda _p: True)
    repo = tmp_path / "cargo-target" / "quadraui"
    deps = _profile(repo) / "deps"
    _art(deps, "t", 1, 10)
    old = _art(deps, "t", 2, 30)

    r = _sweep(tmp_path)

    assert old.exists()
    assert r["cargo_prune_blocked"] == ["quadraui"]


def test_superseded_prunes_a_protected_repo_with_no_compiler(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "quadraui"
    deps = _profile(repo) / "deps"
    _art(deps, "t", 1, 10)
    old = _art(deps, "t", 2, 30)

    r = _sweep(tmp_path, protect_repos={"quadraui"})

    assert not old.exists()
    assert r["cargo_prune_blocked"] == []
    assert r["cargo_evicted_repos"] == []
    assert repo.exists()


def test_superseded_removes_fingerprint_with_its_outputs(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    prof = _profile(repo)
    deps = prof / "deps"
    _art(deps, "t", 1, 10)
    _art(deps, "t", 1, 10, ext=".d")
    _art(deps, "libt", 1, 10, ext=".rlib")
    _art(deps, "t", 2, 30)
    _art(deps, "t", 2, 30, ext=".d")
    _art(deps, "libt", 2, 30, ext=".rlib")
    keep_fp = _fp(prof, "t", 1)
    gone_fp = _fp(prof, "t", 2)
    untouched_fp = _fp(prof, "other", 9)

    _sweep(tmp_path)

    assert keep_fp.exists() and untouched_fp.exists()
    assert not gone_fp.exists()


def test_superseded_keeps_fingerprint_while_an_output_survives(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    prof = _profile(repo)
    deps = prof / "deps"
    _art(deps, "t", 1, 10)
    _art(deps, "t", 2, 30)
    # The only .rmeta of hash 2 is the newest of its kind, so it survives.
    _art(deps, "libt", 2, 30, ext=".rmeta")
    fp = _fp(prof, "t", 2)

    _sweep(tmp_path)

    assert fp.exists()


def test_superseded_unit_is_pruned_atomically_across_kinds(tmp_path: Path) -> None:
    """Regression for #4464: grouping by ``(name, kind)`` let one kind of a
    hash's output (here the ``.rmeta``, trivially "newest" of its own
    one-member kind-group) survive while another kind of the SAME hash (the
    ``.rlib``, which lost to a different hash's newer ``.rlib``) was deleted
    — leaving a fingerprint pointing at a missing ``.rlib`` (E0463). The unit
    must be dropped whole (every kind) or not at all, and its fingerprint
    must go with it only once ALL of its outputs are gone."""
    repo = tmp_path / "cargo-target" / "r"
    prof = _profile(repo)
    deps = prof / "deps"
    # Hash A: an old .rlib, plus a newer (but still outside grace) .rmeta of
    # the same hash — the newer file must not let the OTHER kind of the same
    # unit escape pruning.
    a_rlib = _art(deps, "libfoo", 1, 20, ext=".rlib")
    a_rmeta = _art(deps, "libfoo", 1, 15, ext=".rmeta")
    # Hash B: the newest unit overall (its .rlib is more recent than A's
    # representative age), with no .rmeta of its own.
    b_rlib = _art(deps, "libfoo", 2, 0.1, ext=".rlib")
    a_fp = _fp(prof, "libfoo", 1)
    b_fp = _fp(prof, "libfoo", 2)

    r = _sweep(tmp_path, cap=1, superseded_grace=1 * HOUR)

    # Hash A is gone WHOLE — both kinds — never left half-present.
    assert not a_rlib.exists()
    assert not a_rmeta.exists()
    assert not a_fp.exists()
    # Hash B (the newest unit) survives untouched.
    assert b_rlib.exists()
    assert b_fp.exists()
    assert [p["tier"] for p in r["cargo_pruned"]] == ["superseded"]


def test_prune_superseded_need_bytes_never_splits_a_unit(tmp_path: Path) -> None:
    """A byte budget that would cover only PART of the oldest superseded
    unit's outputs must still take that whole unit, not stop mid-unit and
    leave one of its kinds behind (#4464)."""
    repo = tmp_path / "cargo-target" / "r"
    prof = _profile(repo)
    deps = prof / "deps"
    old_rlib = _art(deps, "libfoo", 1, 20, ext=".rlib", nbytes=100)
    old_rmeta = _art(deps, "libfoo", 1, 20, ext=".rmeta", nbytes=100)
    newest = _art(deps, "libfoo", 2, 0.1, ext=".rlib", nbytes=100)
    old_fp = _fp(prof, "libfoo", 1)

    # need_bytes=1 is covered by the FIRST file of the old unit alone — a
    # per-file cutoff would stop right there and leave the second file (and
    # its fingerprint) behind.
    freed, files = cargo_cache.prune_superseded(
        prof, grace_secs=1 * HOUR, now=time.time(), need_bytes=1
    )

    assert freed == 200
    assert files == 2
    assert not old_rlib.exists() and not old_rmeta.exists()
    assert not old_fp.exists()
    assert newest.exists()


def test_superseded_dry_run_reports_but_deletes_nothing(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    prof = _profile(repo)
    _art(prof / "deps", "t", 1, 10)
    old = _art(prof / "deps", "t", 2, 30)
    fp = _fp(prof, "t", 2)

    r = _sweep(tmp_path, dry_run=True, cap=150)

    assert old.exists() and fp.exists()
    assert r["cargo_dry_run"] is True
    assert [p["tier"] for p in r["cargo_pruned"]] == ["superseded"]
    assert r["cargo_pruned_bytes"] == 100
    assert r["cargo_over_cap"] is False


def _leg(repo: Path, tag: str) -> Path:
    return repo / "fanout-leg" / tag


def test_fanout_leg_stale_and_idle_is_reclaimed_whole(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "quadraui"
    stale = _leg(repo, "gtk-aaaa")
    fresh = _leg(repo, "gtk-bbbb")
    for leg, hours in ((stale, 24 * 10), (fresh, 1)):
        _art(_profile(leg) / "deps", "t", 1, hours)
    _age(stale, 10 * 86400)

    r = cargo_cache.sweep(
        tmp_path, cap=50, stale_after_secs=7 * 86400.0, protect_repos={"quadraui"}
    )

    assert not stale.exists()
    assert fresh.exists()
    assert [(p["tier"], p["path"]) for p in r["cargo_pruned"]] == [
        ("fanout-leg", str(stale))
    ]


def test_fanout_leg_stale_but_building_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "cargo-target" / "quadraui"
    leg = _leg(repo, "gtk-aaaa")
    _art(_profile(leg) / "deps", "t", 1, 24 * 10)
    _age(leg, 10 * 86400)
    real = cargo_cache.build_active
    monkeypatch.setattr(
        cargo_cache, "build_active", lambda p: Path(p) == leg or real(p)
    )

    r = cargo_cache.sweep(tmp_path, cap=1, stale_after_secs=7 * 86400.0)

    assert leg.exists()
    assert str(leg) not in [p["path"] for p in r["cargo_pruned"]]
    assert any("gtk-aaaa" in b for b in r["cargo_prune_blocked"])


def test_fanout_leg_not_stale_gets_superseded_pruning_inside(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "quadraui"
    leg = _leg(repo, "gtk-aaaa")
    deps = _profile(leg) / "deps"
    new = _art(deps, "t", 1, 10)
    old = _art(deps, "t", 2, 30)

    r = cargo_cache.sweep(tmp_path, cap=100, stale_after_secs=7 * 86400.0)

    assert new.exists() and not old.exists()
    assert [p["tier"] for p in r["cargo_pruned"]] == ["superseded"]


def test_fanout_leg_building_does_not_block_pruning_a_sibling_leg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "cargo-target" / "quadraui"
    busy = _leg(repo, "gtk-aaaa")
    idle = _leg(repo, "gtk-bbbb")
    _art(_profile(busy) / "deps", "t", 2, 30)
    _art(_profile(busy) / "deps", "t", 1, 10)
    _art(_profile(idle) / "deps", "t", 1, 10)
    old_idle = _art(_profile(idle) / "deps", "t", 2, 30)
    monkeypatch.setattr(cargo_cache, "build_active", lambda p: Path(p) == busy)

    _sweep(tmp_path)

    assert not old_idle.exists()
    assert (busy / "debug" / "deps" / f"t-{_hx(2)}").exists()


def test_superseded_tier_reaches_status_file_with_bytes(tmp_path: Path) -> None:
    repo = tmp_path / "cargo-target" / "r"
    _art(_profile(repo) / "deps", "t", 1, 10)
    _art(_profile(repo) / "deps", "t", 2, 30, nbytes=400)

    r = _sweep(tmp_path)
    cargo_cache.write_gc_status(tmp_path, r)

    status = cargo_cache.read_gc_status(tmp_path)
    assert status["cargo_pruned"][0]["tier"] == "superseded"
    assert status["cargo_pruned"][0]["bytes"] == 400
    assert status["cargo_pruned_by_tier"] == {"superseded": 400}


def test_freshly_regrown_cache_is_pruned_with_the_default_grace(tmp_path: Path) -> None:
    """A hot repo regrows its whole cache within hours, so every copy is
    recent; the default grace must still let the non-newest ones go."""
    repo = tmp_path / "cargo-target" / "quadraui"
    deps = _profile(repo) / "deps"
    ages = [1.5, 1.8, 2.2, 2.6, 3.0]
    names = ["conformance", "form_demo_pins"]
    copies = {
        n: [_art(deps, n, 100 * k + i + 1, h) for i, h in enumerate(ages)]
        for k, n in enumerate(names)
    }

    r = cargo_cache.sweep(
        tmp_path, cap=200, stale_after_secs=7 * 86400.0, protect_repos={"quadraui"}
    )

    for n in names:
        assert [p.exists() for p in copies[n]] == [True, False, False, False, False]
    assert r["cargo_prune_blocked"] == []
    assert r["cargo_over_cap"] is False
    assert {p["tier"] for p in r["cargo_pruned"]} == {"superseded"}
