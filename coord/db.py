"""Connection management and schema for coordinator state.

Single database — SQLite at ``~/.coord/coord.db`` with WAL mode by default,
or Postgres when ``coordinator.yml``'s ``store:`` block opts in (#827; see
:class:`coord.config.StoreConfig`). All coordinator state lives here:
assignments, proposals, merge queue, sessions, etc. Every connection this
module opens goes through :func:`coord.sql.connect`, the one dialect-aware
factory (#827) — this module names no driver's ``.connect()`` directly.

Usage
-----
- Production code: ``get_connection()`` returns this process's connection.
- Tests: call ``override_connection(sqlite3.connect(":memory:"))`` then
  ``close()`` in teardown (the ``coord_db`` fixture in conftest.py does this).

Connection-sharing model (#827)
--------------------------------
SQLite (today's default, and the only backend most deployments will ever
configure): one connection for the whole process, opened with
``check_same_thread=False`` — unchanged from before this issue. SQLite (with
WAL mode + the ``busy_timeout`` this module sets via
``sql.apply_connection_setup``) tolerates being handed directly to multiple
threads.

Postgres: a driver connection is not safe to use concurrently from multiple
threads the same way, so instead of one process-wide singleton, each THREAD
gets its own lazily-opened connection, cached in thread-local storage (see
``_pg_thread_local`` below) — ``coord serve``'s worker-thread-per-request
model then never hands one live connection to two threads at once. This is
the "explicit per-thread" option #827 names as an alternative to a pool: no
new dependency (``psycopg_pool`` is a separate package from ``psycopg``
itself), and every existing ``get_connection()`` caller is unaffected by the
choice — they get *a* connection back either way and never inspect its
identity. A true multi-connection pool is deferred until #829's cutover
measures whether the daemon's threading actually needs one under real load;
today this module is "mergeable and inert with no Postgres anywhere in the
deployment" (#827's own framing), so there is no live traffic to measure yet.
``override_connection()`` always wins, on every thread, regardless of
backend — this is what lets ``tests/conftest.py``'s autouse ``coord_db``
fixture keep injecting one in-memory SQLite connection without any test
needing to know this function branches on the configured backend at all.

Neither cache had an invalidation path before #3082: once a connection was
cached, ``get_connection()`` returned it unconditionally forever, so a
Postgres session the server (or a schema-per-test teardown) had already
closed kept being handed back dead, surfacing as ``psycopg.OperationalError:
the connection is closed`` on whatever statement ran next. Both caches now
go through :func:`_connection_is_closed` before being returned — see that
function's docstring — so a closed cached connection is discarded and
reopened instead.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from coord import __version__ as _coord_version
from coord import sql
from coord.platform_paths import default_coord_dir

_conn: Any | None = None

# #827: per-thread cache of this process's Postgres connection, when the
# configured backend is postgres — see the module docstring's
# "Connection-sharing model" section. Unused (empty) for the SQLite-only
# fleet this ships into; only ever populated by get_connection() below.
_pg_thread_local = threading.local()


def _connection_is_closed(conn: Any) -> bool:
    """True when *conn* is a driver connection that is already closed (#3082).

    :func:`get_connection` calls this on every cached connection it is about
    to hand back — the ``_conn`` singleton/override slot and the per-thread
    Postgres cache alike — so a connection the server or driver already
    closed out from under this process is never handed back a second time.
    Before #3082 neither cache had any invalidation path at all: once
    populated, both were returned unconditionally until something called
    :func:`close`, so a dropped Postgres session (schema-per-test teardown
    in ``tests/backends.py``, or — the shape this must also cover — a
    production daemon's connection dropped by the server) wedged every
    later ``get_connection()`` call on that thread onto the same dead
    object, surfacing as ``psycopg.OperationalError: the connection is
    closed`` on whatever statement ran next.

    Checked via ``getattr(conn, "closed", False)`` rather than importing
    psycopg — an optional dependency, see ``coord/sql.py``'s module
    docstring for why nothing in this seam imports a driver directly:
    psycopg3 exposes a bool ``.closed``, psycopg2 an int (``0`` open,
    non-zero closed) — either way, truthy means closed.
    ``sqlite3.Connection`` has no ``.closed`` attribute at all, so this
    always reads False for it: the SQLite singleton path (and any test's
    ``sqlite3.connect`` override) is byte-identical to before #3082, exactly
    matching the module docstring's "unchanged from before this issue"
    promise for that backend.
    """
    return bool(getattr(conn, "closed", False))


def __getattr__(name: str) -> Path:
    """PEP 562 lazy fallback for ``COORD_DIR``/``DB_PATH`` (#2781).

    Pre-#2781 these were bound eagerly at import time, so ``$COORD_DIR`` set
    *after* this module was first imported -- e.g. by a pytest fixture --
    never reached them, unlike :func:`default_coord_dir` itself which is
    "computed fresh on every call" by design (see its docstring). Not binding
    them eagerly here means any access -- ``coord.db.COORD_DIR``, or the
    internal ``sys.modules[__name__].COORD_DIR`` lookups below -- re-resolves
    against the current environment.

    This only engages when the name hasn't been bound directly in this
    module's namespace, so ``monkeypatch.setattr(coord.db, "DB_PATH", ...)``
    (used throughout tests/test_db.py) still takes priority exactly as
    before: Python calls ``__getattr__`` only when normal attribute lookup
    fails.
    """
    if name == "COORD_DIR":
        return default_coord_dir()
    if name == "DB_PATH":
        return sys.modules[__name__].COORD_DIR / "coord.db"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ProductionDatabaseGuardError(RuntimeError):
    """Raised when unreleased or test code tries to write to the live
    ``~/.coord/coord.db`` (#1960, #2752).

    Two independent triggers share this class because they share a root
    cause -- code that isn't the released binary reaching the one live
    database -- and a caller catching one should catch the other the same
    way:

    1. **Under pytest** (#1960). The autouse ``coord_db`` fixture in
       ``tests/conftest.py`` overrides the module-level singleton with an
       isolated ``:memory:`` connection before every test body runs, so
       ``get_connection()`` normally never reaches ``_open()`` at all during
       a test. This guard exists for the paths that fixture can't reach:
       code that calls ``_open(DB_PATH)`` directly, a subprocess the test
       spawned that re-imports ``coord.db`` fresh (pytest's
       ``PYTEST_CURRENT_TEST`` env var is inherited by child processes by
       default), or a test that closes the override and lets the singleton
       fall back to the real path.

    2. **From a non-release build, for schema writes only** (#2752).
       ``COORD_DIR`` defaults to ``~/.coord/`` regardless of cwd, so a
       worktree checkout, an editable install, or any process running code
       that was never tagged/released can still reach the live database with
       no pytest involved. Reads are unaffected -- an already-caught-up
       database opens exactly as before -- but stamping ``schema_version``
       forward from unreleased code permanently skips any migration the
       *released* code later adds under that same version number (the
       mechanism behind #2675/#2709). See :func:`_is_release_build`.
    """


@dataclass(frozen=True)
class _StoreTarget:
    """Which backend/DSN :func:`get_connection` should open (#827)."""

    backend: str
    dsn: str | None = None


def _resolve_store_target() -> _StoreTarget:
    """Resolve ``coordinator.yml``'s ``store:`` block (#827).

    Two different failure shapes get two deliberately different outcomes
    (#827 review, blocking finding 2 — see that finding for the full
    incident this replaced):

    - **No config resolvable at all**, or a config that exists but fails for
      a reason that has nothing to do with an explicit ``store:`` block
      (bad YAML, a bad ``repos:``/``machines:`` entry, ...) fails OPEN to
      SQLite — a fresh worktree, a bare test invocation, or an agent that
      hasn't been handed a ``coordinator.yml`` yet must never be unable to
      open its local database. This mirrors ``coord.audit._cached_config``'s
      fail-open shape for the same reason.
    - **An explicit ``store:`` block that fails to validate** (a typo'd
      ``backend``, ``backend: postgres`` with no ``dsn``, ...) fails LOUD —
      whatever :func:`coord.config._parse_store` raises propagates
      unchanged. A deployment that intentionally opted into Postgres and
      then typo'd or broke that block must find out immediately; silently
      falling back to an empty local SQLite file with no error is exactly
      the split-brain this config seam exists to prevent — a broken/missing
      config must never be how a caller discovers it's talking to the wrong
      database, in *either* direction.

    Deliberately does NOT run the full :func:`coord.config.load` /
    :func:`coord.config.parse_mapping` validation pipeline — it reads only
    the raw ``store:`` mapping out of the YAML directly, so a config problem
    completely unrelated to storage can never masquerade as, or suppress, a
    storage-backend decision; only ``store:``'s own shape is ever
    load-bearing here.

    Called at most once per process: only from :func:`get_connection`'s
    first-open path (for SQLite) or its first-open-on-this-thread path (for
    Postgres) — never on every call, since ``_conn``/the thread-local cache
    short-circuits every call after that. A YAML read+parse is real I/O, but
    "once per process" (or "once per thread", under Postgres) is not the
    hot-loop cost ``coord.audit``'s own caching comment warns about (~2,900
    writes/hour) — so unlike that module, this intentionally does not cache
    across calls; there is nothing to amortize.
    """
    import yaml  # noqa: PLC0415

    from coord.config import resolve_config_path  # noqa: PLC0415

    try:
        path = resolve_config_path()
        raw = yaml.safe_load(path.read_text()) if path.exists() else None
    except Exception:
        return _StoreTarget(backend=sql.DIALECT_SQLITE)

    if not isinstance(raw, dict) or "store" not in raw:
        return _StoreTarget(backend=sql.DIALECT_SQLITE)

    from coord.config import _parse_store  # noqa: PLC0415

    # A malformed `store:` block raises ConfigError here -- deliberately NOT
    # caught. See the docstring above: this is the one config problem that
    # must fail loud rather than fail open.
    store = _parse_store(raw["store"])
    if store.backend != sql.DIALECT_POSTGRES:
        return _StoreTarget(backend=sql.DIALECT_SQLITE)
    return _StoreTarget(backend=sql.DIALECT_POSTGRES, dsn=store.dsn)


def resolve_store_backend() -> tuple[str, str | None]:
    """Public, DSN-redacting view of which backend :func:`get_connection`
    will open (#3084) — the one accessor every operator-facing surface (the
    ``coord serve`` banner, ``GET /healthz``, ``coord doctor``) goes through
    to answer "which store am I on?" without ever having a chance to print a
    raw DSN. Wraps :func:`_resolve_store_target`, the same resolution
    ``get_connection()`` itself uses, so this can never drift from the
    backend a connection actually opens against.

    Returns ``(backend, redacted_target)``. *redacted_target* is ``None``
    for SQLite -- there is no DSN, and a caller that wants to name the
    on-disk file uses :data:`DB_PATH` itself, same as always -- or
    :func:`coord.sql.redact_dsn`'s host/dbname-only rendering of the
    configured Postgres DSN when the resolved backend is
    :data:`coord.sql.DIALECT_POSTGRES`. There is no code path here that can
    return the raw DSN.

    Like :func:`_resolve_store_target`, a config problem unrelated to an
    explicit ``store:`` block fails open to SQLite; an explicit, broken
    ``store:`` block still raises (see that function's docstring) -- this
    wrapper changes nothing about that contract, it only adds redaction on
    top of the resolved target.
    """
    target = _resolve_store_target()
    if target.backend == sql.DIALECT_POSTGRES:
        return target.backend, sql.redact_dsn(target.dsn or "")
    return target.backend, None


def get_connection() -> Any:
    """Return this process's connection, opening it on first call.

    See the module docstring's "Connection-sharing model" section: SQLite
    returns the process-wide singleton (unchanged); Postgres returns this
    THREAD's lazily-opened connection. ``override_connection()`` always wins
    over either, regardless of which thread calls this.

    #3082: neither cache is trusted blindly — :func:`_connection_is_closed`
    is checked first, and a connection that already closed underneath this
    process is discarded and reopened rather than handed back dead. See that
    function's docstring for the incident this closes.
    """
    global _conn
    if _conn is not None:
        if not _connection_is_closed(_conn):
            return _conn
        _conn = None
    target = _resolve_store_target()
    if target.backend == sql.DIALECT_POSTGRES:
        conn = getattr(_pg_thread_local, "conn", None)
        if conn is not None and _connection_is_closed(conn):
            conn = None
            _pg_thread_local.conn = None
        if conn is None:
            conn = _open_postgres(target.dsn)
            _pg_thread_local.conn = conn
        return conn
    _conn = _open(sys.modules[__name__].DB_PATH)
    return _conn


def _migrate_if_needed(conn: Any, *, is_production: bool, target_desc: str) -> None:
    """Shared by :func:`_open` (SQLite) and :func:`_open_postgres` (#827):
    the schema-version gate, the #2752 non-release-build guard, and — when a
    write is actually needed — the migration functions themselves.

    Every one of those functions (``_ensure_schema`` down to
    ``_backfill_orphaned_review_verdicts``) already routes through
    ``coord.sql``'s dialect seam (#1948/#2724/#2782/#2784), so nothing here
    is SQLite-specific — this is #827 problem 3's "does Postgres get the
    same migration path" answered by construction rather than by comment:
    there is only one migration implementation, used by both backends.

    *target_desc* is a human-readable phrase for the guard's error message
    (e.g. ``"the production coordinator database at /path/to/coord.db"``) —
    deliberately never the raw DSN for a Postgres target, since a DSN can
    carry a password and this exception's message can end up in a log or a
    GitHub comment (agent failure reports post their stdout/stderr).

    #2598: this whole block is gated on a cheap read-only version check — a
    database already at ``_DB_SCHEMA_VERSION`` does none of this work, so a
    read-only command (``coord status``) issues no write at all just to open
    a connection it only ever intended to read from.
    """
    if _read_schema_version(conn) < _DB_SCHEMA_VERSION:
        # #2752: this is the schema *write* path (_ensure_schema and, inside
        # it, _set_schema_version) — the only place a process permanently
        # stamps how caught-up the database is. A non-release build reaching
        # here would advance schema_version to whatever _DB_SCHEMA_VERSION
        # *that branch* declares, and every later open by the actually-
        # released code (same or lower version number) reads
        # `_read_schema_version(conn) < _DB_SCHEMA_VERSION` as False and
        # skips this block forever -- permanently missing any migration the
        # release adds under that version number. Reads are unaffected: an
        # already-caught-up database never reaches this branch at all.
        if is_production and not _is_release_build(_coord_version):
            raise ProductionDatabaseGuardError(
                f"Refusing to write schema changes to {target_desc} from a "
                f"non-release build (coord.__version__={_coord_version!r} is "
                "not a clean X.Y.Z release tag). Stamping schema_version "
                "forward from unreleased code -- a worktree, an editable "
                "install, a branch that bumped _DB_SCHEMA_VERSION -- "
                "permanently skips any migration the released code later "
                "adds under that same version number; see #2752 (and the "
                "incidents it names, #2675/#2709). Fix: point COORD_DIR at a "
                "scratch directory (e.g. `COORD_DIR=/tmp/coord-dev coord "
                "...`) instead of touching the live production database "
                "from unreleased code."
            )
        _ensure_schema(conn)
        _maybe_migrate_json(conn)
        _migrate_gate_order(conn)
        _backfill_orphaned_review_verdicts(conn)
        _migrate_board_doctor_log_table(conn)


def _open(path: Path) -> sqlite3.Connection:
    db_path = sys.modules[__name__].DB_PATH
    is_production = path == db_path
    if is_production and os.environ.get("PYTEST_CURRENT_TEST"):
        raise ProductionDatabaseGuardError(
            f"Refusing to open the production coordinator database at "
            f"{path} while running under pytest "
            f"(PYTEST_CURRENT_TEST={os.environ['PYTEST_CURRENT_TEST']!r}). "
            "A test (or a subprocess it spawned) resolved the real "
            "~/.coord/coord.db instead of an isolated one -- see #1960. "
            "Fix: rely on the autouse `coord_db` fixture (already active for "
            "every test and overrides this singleton with an in-memory DB), "
            "or pass an explicit isolated path instead of coord.db.DB_PATH."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sql.connect(backend=sql.DIALECT_SQLITE, sqlite_path=path, check_same_thread=False)
    sql.apply_connection_setup(conn)
    sql.apply_row_factory(conn)
    _migrate_if_needed(
        conn,
        is_production=is_production,
        target_desc=f"the production coordinator database at {path}",
    )
    return conn


def refuse_postgres_under_pytest(target_desc: str) -> None:
    """Raise :class:`ProductionDatabaseGuardError` if called during a pytest
    run (#1960's SQLite analogue, widened to Postgres by #827).

    Shared by :func:`_open_postgres` (this module's write-path opener) and
    ``coord.dao.SqliteStore._connect`` (the daemon's read path) — both are
    "the one place a real Postgres connection gets opened" for their
    respective sides, and neither should ever reach a live Postgres server
    from a test: no test's ``coordinator.yml`` should set
    ``store.backend: postgres``, but if one somehow does (a leaked ambient
    config, a copy-pasted fixture), this fails loud instead of a test suite
    silently trying to open a real socket -- or hanging on one.
    """
    marker = os.environ.get("PYTEST_CURRENT_TEST")
    if not marker:
        return
    raise ProductionDatabaseGuardError(
        f"Refusing to open {target_desc} while running under pytest "
        f"(PYTEST_CURRENT_TEST={marker!r}). No test should ever resolve "
        "`store.backend: postgres` from coordinator.yml -- see #1960, the "
        "SQLite analogue of this guard. Fix: rely on the autouse `coord_db` "
        "fixture (it overrides the connection before this is ever reached "
        "for the write path), or don't set store.backend in a test "
        "environment's config."
    )


def _open_postgres(dsn: str) -> Any:
    """Open (and, if needed, migrate) the configured Postgres connection —
    the Postgres analogue of :func:`_open` (#827).

    There is exactly one configured DSN (``coordinator.yml``'s
    ``store.dsn``), so opening it always means opening THE production store
    -- unlike ``_open``, there is no "arbitrary path a test/caller passed in"
    case to distinguish, hence no *is_production* parameter here.

    #827 review, non-blocking concern: the per-THREAD connection cache
    :func:`get_connection` builds this into means ``_migrate_if_needed``
    (below) can run concurrently from more than one thread on first connect
    against a fresh Postgres database -- the old process-wide SQLite
    singleton naturally serialized this, a per-thread cache does not. Two
    request-handler threads racing to open the first connection could both
    observe ``schema_version < _DB_SCHEMA_VERSION`` and both attempt the
    migration DDL at once. Not exercised today (no Postgres is live
    anywhere per this issue's own "mergeable and inert" scope), and the
    migration functions themselves are written to be idempotent/order-
    tolerant on SQLite already, but this has never been proven safe under
    genuine Postgres concurrency -- left as a flagged gap for #829's
    cutover to either measure (maybe never actually races in practice) or
    close (e.g. a Postgres advisory lock around this call) before real
    traffic depends on it.
    """
    refuse_postgres_under_pytest("the configured production Postgres store")
    conn = sql.connect(backend=sql.DIALECT_POSTGRES, dsn=dsn)
    sql.apply_connection_setup(conn)
    sql.apply_row_factory(conn)
    _migrate_if_needed(
        conn,
        is_production=True,
        target_desc="the configured production Postgres store (coordinator.yml's store.dsn)",
    )
    return conn


def open_postgres_connection(dsn: str) -> Any:
    """Public entry point onto :func:`_open_postgres` for tooling that needs
    a fully-migrated Postgres connection outside the ``get_connection()``
    singleton -- today, only ``coord.store_migrate``'s importer (#828), which
    opens a target that may not (yet) be the DSN this process's own
    ``coordinator.yml`` names, so it calls this directly with whatever DSN
    the operator gave it rather than going through :func:`get_connection`'s
    config-resolution path. Same guarantees as every other caller of
    :func:`_open_postgres`: refuses under pytest, and runs the same schema
    creation/migration path SQLite gets (#827 item 3).
    """
    return _open_postgres(dsn)


# #2752: a clean, tagged release is always exactly "X.Y.Z" -- setuptools_scm
# only emits anything else (a ".devN+g<sha>" local/dev suffix, a bare
# "0+unknown" when no distribution resolves at all, or git-describe's
# hyphenated "X.Y.Z-N-g<sha>[-dirty]" fallback from coord/__init__.py's
# _live_scm_version) when HEAD is not exactly at a release tag -- a
# worktree, an editable checkout, or a build with no install at all. See
# coord/__init__.py's _resolve_version for how __version__ is computed.
_RELEASE_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")


def _is_release_build(version: str) -> bool:
    """True when *version* is shaped like a clean ``X.Y.Z`` release tag,
    with no dev/local-version suffix (#2752). See :data:`_RELEASE_VERSION_RE`
    for why any other shape means "not built from a release tag"."""
    return _RELEASE_VERSION_RE.fullmatch(version) is not None


class _NoActiveTestConnectionSentinel:
    """Installed as the ``_conn`` singleton whenever pytest is running but no
    test's ``coord_db`` fixture currently holds an active override (#3385).

    ``tests/conftest.py``'s autouse ``coord_db`` fixture is function-scoped:
    it only guarantees an isolated in-memory connection while ONE test's
    setup/call/teardown phases are running. Before this sentinel existed,
    that fixture's teardown called :func:`close`, which resets the module
    singleton to plain ``None`` -- reopening the exact gap #1960's guard was
    built to close, just one layer up: ANY caller of :func:`get_connection`
    during that gap (between one test's teardown finishing and the next
    test's setup starting, or before the very first test's setup has run at
    all) fell through :func:`get_connection` into :func:`_open`, which
    resolves the REAL ``~/.coord/coord.db`` (#1960, #3385). #1960's own guard
    inside :func:`_open` only fires while ``PYTEST_CURRENT_TEST`` happens to
    be set, which is not guaranteed across that specific gap -- exactly the
    seam #3385 was filed to close after #3380's daemon-lifespan-shutdown fix
    left the reported failure count unchanged.

    Installed once at ``pytest_configure`` (before collection even starts,
    closing the pre-first-test window) and reinstalled by ``coord_db``'s own
    teardown after every test (closing the inter-test window), so ``_conn``
    is never plain ``None`` for the life of a pytest process:
    :func:`get_connection` always hands back either a real per-test override
    or this sentinel -- it can no longer fall through to :func:`_open` while
    pytest is running, regardless of what races ahead of the next test's
    setup or what runs before the first one.

    Any attempt to use it -- ``.execute()``, ``.cursor()``, ``.commit()``,
    even the ``.closed`` probe :func:`_connection_is_closed` runs on every
    cached connection -- raises :class:`ProductionDatabaseGuardError`
    immediately via ``__getattr__``, so a caller that reaches this gets a
    clear, correctly-attributed error instead of a real database file
    quietly being opened (or silently reused) underneath it.

    **Scope, stated plainly (#3385 review).** This closes exactly one seam:
    the ``coord.db._conn`` singleton that :func:`get_connection` reads. It
    is a real, previously-unguarded gap, but it is not asserted here to be
    the sole or even primary source of the ~3700
    ``ProductionDatabaseGuardError`` failures the issue reports on ``main``
    -- that would require the actual CI failure log, which this fix was not
    verified against (see the commit message for what evidence is, and is
    not, available). One other unguarded route was found by inspection
    while investigating this and is flagged rather than silently left for
    someone else to rediscover: ``coord.dao.SqliteStore._connect()``'s
    SQLite branch opens ``self._path`` (``DB_PATH`` by default,
    resolved once at ``__init__``) with no pytest/non-release guard at all
    -- unlike its Postgres branch, which calls
    ``refuse_postgres_under_pytest`` first. ``SqliteStore()`` with no
    explicit ``db_path`` (e.g. ``coord/reports.py``'s
    ``_default_usage_rows``) would reach that unguarded path. Left
    unmodified here: it is outside this fix's file scope
    (``tests/conftest.py`` / ``coord/db.py``) and there is no confirmed
    evidence it contributes to the reported count -- but if a post-merge
    ``main`` ``Tests`` run still shows a nonzero
    ``ProductionDatabaseGuardError`` count after this change, that is the
    next place to look.
    """

    def __getattr__(self, name: str) -> Any:
        raise ProductionDatabaseGuardError(
            "coord.db.get_connection() was reached while no test's `coord_db` "
            "fixture held an active override (#3385) -- this is the gap "
            "between one test's teardown and the next test's setup, or "
            "before the very first test's setup has run at all. A caller "
            f"tried to access {name!r} on the connection singleton in that "
            "gap. Likely causes: a background thread a prior test spawned "
            "and never joined, or a fixture that reaches coord.db before "
            "the autouse `coord_db` fixture has installed its override. See "
            "#1960 (the guard this generalizes) and #3385 (this sentinel)."
        )


def _pytest_gap_sentinel() -> Any:
    """Factory for :class:`_NoActiveTestConnectionSentinel` (#3385).

    A function rather than a bare module-level instance so every install
    site (``tests/conftest.py``'s ``pytest_configure`` and ``coord_db``
    teardown) gets its own object -- cheap, and it means a traceback's
    ``id()`` never accidentally suggests two installs shared state they
    don't (the sentinel is stateless, but nothing here should rely on that
    by sharing one instance).
    """
    return _NoActiveTestConnectionSentinel()


def override_connection(conn: Any) -> None:
    """Replace the singleton connection.  Used in tests to inject :memory: DBs.

    Wins over both connection-sharing models #827 introduced: once set,
    :func:`get_connection` returns *conn* unconditionally, on every thread,
    whether the configured backend is SQLite or Postgres — the per-thread
    Postgres cache is never even consulted while an override is active.
    """
    global _conn
    _conn = conn


def close() -> None:
    """Close this process's connection(s) and reset the singleton(s) to None.

    SQLite: closes and clears the process-wide ``_conn`` singleton (or
    whatever :func:`override_connection` last injected), exactly as before
    #827. Postgres: additionally closes and clears THIS THREAD's connection
    out of the per-thread cache :func:`get_connection` populates — the only
    one this call has any business touching; a multi-threaded Postgres
    deployment closing every thread's connection is each thread's own
    responsibility (or the OS reclaiming the socket on process exit either
    way). This function has only ever promised to reset the connection(s)
    *this* call can see.
    """
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None
    pg_conn = getattr(_pg_thread_local, "conn", None)
    if pg_conn is not None:
        pg_conn.close()
        _pg_thread_local.conn = None


_T = TypeVar("_T")


# ── Recovering a connection after a swallowed driver error (#2983) ──────────


def _board_connection_if_open() -> Any | None:
    """This process's already-open board connection, or ``None`` (#2983).

    Deliberately NOT :func:`get_connection`: this is called from inside a
    driver-error handler, where *opening* a connection that wasn't open
    before would be a surprising side effect (and, on the SQLite path,
    would create the database file). It only ever hands back a connection
    something else already opened — the ``override_connection()``/SQLite
    singleton, else THIS thread's Postgres connection, mirroring
    :func:`get_connection`'s own precedence order.
    """
    if _conn is not None:
        return _conn
    return getattr(_pg_thread_local, "conn", None)


def rollback_after_driver_error(conn: Any | None, exc: BaseException) -> None:
    """Clear the aborted transaction *exc* left behind on *conn*, so a
    handler that swallowed *exc* and keeps using the same connection still
    has a usable one (#2983).

    **The rule this implements.** After catching a driver error through the
    dialect seam (``except sql.driver_error(conn):`` /
    ``except sql.driver_errors():``), a handler that intends to CONTINUE on
    the same connection must roll back first. A handler that re-raises need
    not. Postgres aborts the *whole* transaction on any failed statement,
    so without this every statement issued afterwards on that connection —
    for the rest of the process, since ``coord.db``'s connection is a
    process-/thread-lived singleton — raises
    ``psycopg.errors.InFailedSqlTransaction``. That is what made the whole
    #2597/#2689/#2784 degrade-gracefully layer inert or actively harmful on
    the second backend: guards written to *prevent* a crash caused one.
    SQLite has no such concept — a failed statement there leaves the
    connection perfectly usable — which is exactly why every one of these
    21 handler sites read as correct for years.

    **Gated on the exception, not on the connection's dialect.** *exc* is a
    Postgres driver error iff it carries a SQLSTATE (``psycopg3``'s
    ``.sqlstate``, ``psycopg2``'s ``.pgcode`` — the same pair
    :func:`is_lock_contention_error` dispatches on, for the same #2719
    reason: no config flag, no driver import). Keying off that rather than
    ``sql.detect_dialect(conn)`` makes "SQLite behaviour is byte-identical
    to before #2983" true *by construction* rather than by argument: a
    ``sqlite3.Error`` has no SQLSTATE, so this returns without touching the
    connection and no SQLite caller can lose uncommitted work it expected
    to survive into the next statement (``retry_on_locked``'s multi-
    statement writers being the case where that would actually be
    observable). #2982's sibling fix in ``_migrate_add_columns`` predates
    this helper and rolls back unconditionally; it is correct there (the
    only uncommitted statement at that point is the one that just failed)
    and is deliberately left as-is.

    A ``None`` *conn* is a no-op — see :func:`_board_connection_if_open`,
    which may legitimately have nothing to hand over. A failure of the
    rollback itself is suppressed: this runs inside an ``except`` block
    whose original exception is the interesting one, and masking it with a
    secondary error from the recovery attempt would be strictly worse than
    leaving the connection unrecovered.
    """
    if conn is None:
        return
    if getattr(exc, "sqlstate", None) is None and getattr(exc, "pgcode", None) is None:
        return  # not a Postgres driver error — nothing was aborted
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 — never mask the caught driver error
        pass


def undo_pending_write(conn: Any | None, exc: BaseException, *, undo: Callable[[], Any]) -> None:
    """Run *undo* — a compensating statement touching only THIS write's own
    row — after *exc*, the #3382 sibling of
    :func:`rollback_after_driver_error` for a writer whose own
    ``conn.commit()`` call, not just the statement before it, can raise.

    :func:`rollback_after_driver_error` deliberately no-ops for a plain
    SQLite error (see its docstring): that is correct when the failure is a
    STATEMENT that never got to write anything — SQLite's ``SQLITE_BUSY``,
    hit while acquiring the lock a write needs, leaves nothing applied, so
    simply re-running the whole write closure from scratch (what
    :func:`retry_on_locked` does) is exactly as good as a rollback.

    That reasoning does not hold when it is ``conn.commit()`` itself that
    raises. WAL-checkpoint contention can make ``COMMIT`` hit
    ``SQLITE_BUSY`` *after* the statement(s) before it already applied
    inside the still-open transaction — the write is neither committed nor
    undone, so it sits there, genuinely pending, on ``coord.db``'s shared
    process-wide connection, ready for a completely unrelated handler's next
    unrelated ``commit()`` to durably persist it later. #3382: this is
    exactly how a ``review_claims`` row survived two callers who each saw
    their own ``/review-claim`` POST fail with a 503 — neither call's own
    retry-free write had anything guarding its ``commit()``, so the pending
    insert outlived both failed calls and was swept up by a later,
    completely unrelated write on the same shared connection.

    A bare retry of the closure does not fix this the way it fixes a failed
    statement, either: an ``INSERT OR IGNORE`` re-run against its own
    still-pending prior insert reads back as a conflict (``rowcount == 0``),
    so the retry silently misreports "someone else already holds this
    claim" about a claim only this process's own earlier, abandoned attempt
    took.

    **Why a compensating statement, and not a transaction-level undo of any
    kind (#3382 review rounds 1 and 2).** Two earlier shapes of this
    function were both rejected, for the same underlying reason:

    * ``conn.rollback()`` (round 1). On ``coord.db``'s shared, process-wide
      SQLite singleton (see this module's own docstring), that discards
      *every* other thread's not-yet-committed statement too — this process
      dispatches other ``_*_local`` writers through ``run_in_threadpool`` on
      real OS worker threads (the daemon's periodic tick, the ``/board``
      build, ``/assignment/*`` handlers), and Python's ``sqlite3`` joins ANY
      thread's statement issued on this one connection between commits into
      the SAME open transaction. An unrelated writer that already got
      ``sql.execute``/``sql.insert_ignore``'s success back (nothing in this
      tree commits internally — see ``coord/sql.py``) then silently loses it
      when its own later ``conn.commit()`` no-ops or raises ``cannot commit
      - no transaction is active`` — this issue's own second logged symptom.

    * ``SAVEPOINT`` + ``ROLLBACK TO SAVEPOINT`` (round 2), whether the
      savepoint name is a shared literal or made unique per call. Unique
      names fix only the narrower half of the problem (two concurrent calls
      resolving each other's marker, since SQLite binds a name to the most
      recently established savepoint of that name). They do **not** fix the
      half that matters: ``ROLLBACK TO SAVEPOINT`` reverts the database to
      its state *just after that savepoint was established*, so it undoes
      every statement issued since — including another thread's, which this
      writer has no business undoing — and destroys that thread's own
      savepoints along the way. Verified against a real ``sqlite3``
      connection (Python 3.12, SQLite 3.45): with two distinctly-named
      savepoints opened back to back and one row inserted after each,
      ``ROLLBACK TO`` the OUTER (uniquely-named) savepoint removes BOTH
      rows. A transaction-scoped undo simply cannot express "mine only" on a
      connection several threads write through.

    So the undo is row-scoped instead: *undo* issues one statement that
    names this write's own row and nothing else (delete the row this call
    inserted, identified by its own ``claimed_at`` stamp; re-insert the row
    this call deleted, with the ``claimed_at`` it read back first). It is
    exact regardless of how other threads' statements interleave with this
    one — before the failure or after it — because it never refers to their
    rows.

    It also degrades better than a transaction-level undo when an unrelated
    thread's ``commit()`` lands *between* this write's statement and this
    recovery: a savepoint would already have been destroyed by that commit
    (``COMMIT`` releases all savepoints), leaving ``ROLLBACK TO`` to fail
    and this write's row durably committed and leaked — precisely the
    incident. The compensating statement instead stays pending and is
    flushed by whichever ``commit()`` reaches it next (this closure's own
    retry, or another writer's), so the net effect on this row is still
    nothing.

    Call this from the ``except sql.driver_errors():`` block of a write
    closure that both executes a statement *and* calls ``conn.commit()``
    itself, and **only when that closure's own statement actually applied**
    (``cursor.rowcount``) — a statement that failed applied nothing, so
    there is nothing to compensate, the same "a failed STATEMENT applies
    nothing" reasoning :func:`rollback_after_driver_error` already
    documents. Today's callers are the ``review_claims``/``smoke_claims``
    claim and release writes in ``coord/state.py`` (#3113/#3333), the two
    sites where "did this claim land" is an exclusive-ownership decision the
    rest of the system relies on, unlike most of this module's writers where
    a duplicate-on-retry UPDATE/DELETE is harmless.

    Unlike :func:`rollback_after_driver_error`, this does not inspect *exc*
    for a SQLSTATE: the plain-SQLite case above is exactly what it exists to
    cover. On Postgres it is a harmless no-op in practice — a failed
    ``COMMIT`` there aborts the whole transaction (so *undo* raises
    ``InFailedSqlTransaction``, suppressed below) and
    :func:`retry_on_locked`'s own :func:`rollback_after_driver_error` call
    has already undone this write for real; ``get_connection()`` also hands
    each THREAD its own connection there (see this module's docstring), so
    no other thread's statement was ever at risk.

    Same suppression rule as :func:`rollback_after_driver_error`: a ``None``
    *conn* is a no-op, and a failure of *undo* itself is swallowed so it
    never masks *exc*, the exception actually worth seeing. If the
    compensating statement cannot run either (sustained contention
    outlasting even this), this write's own row is left pending for the next
    writer's eventual commit/rollback to resolve — the same residual,
    already-accepted risk :func:`rollback_after_driver_error`'s own
    suppressed-failure path carries today, not a new one.
    """
    if conn is None:
        return
    try:
        undo()
    except Exception:  # noqa: BLE001 — never mask the caught driver error
        pass


# #2538: a handful of consecutive short retries — long enough to ride out a
# concurrent writer (the daemon's own passive tick, another `coord merge`/
# `coord notify` invocation) that only holds the DB for a moment, short
# enough that a genuinely stuck lock still fails fast rather than hanging
# `coord merge` for a long time.
_LOCK_RETRY_ATTEMPTS = 5
_LOCK_RETRY_BASE_DELAY_S = 0.1


# #2784: Postgres SQLSTATEs that are contention-shaped the same way SQLite's
# SQLITE_BUSY is -- a concurrent transaction is in the way right now, and a
# short retry is very likely to let it clear.
#   55P03 lock_not_available   -- NOWAIT/lock-timeout equivalent of SQLITE_BUSY
#   40001 serialization_failure -- SERIALIZABLE isolation lost a write race
#   40P01 deadlock_detected     -- Postgres's deadlock detector picked this
#                                  transaction as the victim to abort
# 57014 query_canceled (statement_timeout) is deliberately NOT included: it
# fires when a statement runs too long, which is just as often a genuinely
# slow/wrong query as it is contention -- retrying a query that will always
# time out the same way is wrong, unlike the three codes above where the
# *same* statement retried a moment later commonly just succeeds.
_POSTGRES_LOCK_CONTENTION_SQLSTATES = frozenset({"55P03", "40001", "40P01"})


class LockContentionExhaustedError(RuntimeError):
    """Raised when sustained DB lock contention outlasts
    :func:`retry_on_locked`'s whole retry budget and a caller has decided
    the failure must surface loudly rather than degrade silently (#2784).

    Dialect-agnostic and coord-owned rather than re-raising (or
    synthesizing) a driver-specific exception: unlike the 18 sites this
    issue widens to ``except sql.driver_errors():``, ``coord/commands/
    merge.py``'s auto-enqueue scan doesn't have a real driver error it is
    forwarding from a live connection in scope — it collects
    ``(assignment_id, exc)`` pairs across a whole batch and, once the batch
    finishes, raises once to fail the ``coord merge`` invocation loudly.
    Before #2784, that final raise fabricated a bare ``sqlite3.
    OperationalError(...)`` — a lie about the exception's actual driver
    origin once a Postgres deployment exists, and exactly the kind of
    driver-named exception outside ``coord/sql.py`` the #2768 ratchet now
    forbids. This type says what actually happened (retries exhausted, not
    "SQLite raised an OperationalError") regardless of which dialect is
    live; the *original* per-assignment driver error is still preserved as
    ``__cause__`` (``raise ... from lock_contention_failures[-1][1]``) for
    anyone inspecting the traceback.
    """


# #3668: result codes that are never a real failure of the statement that
# raised them. SQLITE_ROW (100, "another row available"), SQLITE_DONE (101,
# "no more rows available") and SQLITE_OK (0, "not an error") are *success*
# codes of `sqlite3_step`; a raised exception carrying one means the
# connection's single error slot (`sqlite3_errcode`/`sqlite3_errmsg`) was
# overwritten by ANOTHER thread's statement between this thread's failing
# call and Python's read of that slot. That happens on this module's
# process-wide SQLite connection (`check_same_thread=False`, shared by the
# daemon's `run_in_threadpool` workers): the real cause underneath is almost
# always `SQLITE_BUSY` contention, but it surfaces as e.g.
# `sqlite3.DatabaseError: another row available` — not an
# `OperationalError`, so before #3668 it was never retried and the
# `/review-claim` endpoint turned it straight into a 503 (vimcode#1877: the
# daemon logged `record_audit: best-effort write failed: another row
# available` at the same instant). Reproduced with several threads writing
# through one shared connection while a second connection holds
# `BEGIN IMMEDIATE`.
_MISATTRIBUTED_SQLITE_CODES = frozenset({0, 100, 101})
_MISATTRIBUTED_SQLITE_MESSAGES = (
    "another row available",
    "no more rows available",
    "not an error",
)


def _is_misattributed_sqlite_error(exc: BaseException) -> bool:
    """True when *exc* carries a SQLite *success* code/message, i.e. its real
    cause was clobbered by a concurrent statement on the same shared
    connection (#3668). See :data:`_MISATTRIBUTED_SQLITE_CODES`."""
    if getattr(exc, "sqlite_errorcode", None) in _MISATTRIBUTED_SQLITE_CODES:
        return True
    return str(exc).strip().lower() in _MISATTRIBUTED_SQLITE_MESSAGES


def is_lock_contention_error(exc: BaseException) -> bool:
    """True when *exc* is transient lock/busy contention rather than a real
    bug (#2597, widened to Postgres by #2784).

    Centralizes a check that used to be duplicated — and drifting — between
    this module's own :func:`retry_on_locked` and ``coord.auto_loop``'s
    ``except`` block: only the ``"database is locked"`` substring was
    matched anywhere, missing both SQLite's other lock-collision message
    (``"database table is locked"``, raised for a table-level lock rather
    than the whole-database one) and the underlying ``SQLITE_BUSY`` result
    code, which a driver could in principle surface through a differently
    worded message. Checking the code as well as the text means a future
    SQLite/driver wording change can't silently turn this back into a
    "raise instead of retry" bug the way the single-substring version could.

    Dispatches on the exception itself -- no connection, no config flag, per
    #2719's whole seam posture (see ``coord/sql.py``'s module docstring): a
    ``psycopg.OperationalError`` carries a ``sqlstate`` attribute (psycopg3)
    or a ``.pgcode`` (psycopg2/error subclasses) that plays the same role
    SQLite's ``sqlite_errorcode`` does, so the Postgres arm below checks
    that instead of a message substring -- Postgres's error text is not a
    stable API the way its SQLSTATE codes are.
    """
    if isinstance(exc, sqlite3.Error) and _is_misattributed_sqlite_error(exc):
        # #3668: see `_MISATTRIBUTED_SQLITE_CODES` — the real cause was
        # clobbered by a concurrent statement on the shared connection, and
        # is almost always the SQLITE_BUSY this function exists to retry.
        return True
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        if "database is locked" in message or "database table is locked" in message:
            return True
        return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
    # Not sqlite3 -- check for a Postgres driver error without importing
    # psycopg (it's an optional dependency, see coord/sql.py's
    # row_factory_for): psycopg3 exposes `.sqlstate`, psycopg2 exposes
    # `.pgcode` on the same class hierarchy -- either attribute, if present,
    # is the SQLSTATE 5-char code.
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    return sqlstate in _POSTGRES_LOCK_CONTENTION_SQLSTATES


def retry_on_locked(
    write: Callable[[], _T],
    *,
    conn: Any | None = None,
    attempts: int = _LOCK_RETRY_ATTEMPTS,
    base_delay: float = _LOCK_RETRY_BASE_DELAY_S,
) -> _T:
    """Run *write* (a zero-arg callable performing one or more database
    writes), retrying with exponential backoff when the active driver raises
    lock/busy contention (:func:`is_lock_contention_error`, #2538/#2597,
    widened to Postgres by #2784).

    That error is transient contention — a concurrent writer holding the DB
    at the exact moment this call tries to write, not a real failure — and a
    short wait is very likely to let it clear.  ``PRAGMA busy_timeout``
    (set on every SQLite connection in :func:`_open`) already makes SQLite
    itself wait before raising, but under sustained contention (several
    writers in a tight loop) that single wait can still be exhausted; this
    adds a few more short, backed-off attempts on top rather than failing on
    the first collision.

    Any other driver error (schema drift, a malformed statement, …) is
    re-raised immediately without retrying — those are not transient, and
    retrying would only delay surfacing a real bug. Caught via
    ``sql.driver_errors()`` — every installed driver's ``Error`` base,
    **not** a hardcoded ``sqlite3.OperationalError`` — so this still retries
    under Postgres instead of letting a psycopg exception, which is never an
    instance of ``sqlite3.OperationalError``, sail straight past the
    ``except`` and crash (#2784). After *attempts* consecutive
    lock-contention collisions, re-raises the last driver error so the
    caller can decide how to degrade (see
    ``coord.state._record_dispatched_assignment_local``, whose caller —
    ``coord.auto_loop._dispatch_fix`` — treats it as a declined dispatch
    rather than letting it crash the whole run).

    Transaction recovery, and whether "retry" means anything on Postgres
    (#2983)
    ------------------------------------------------------------------
    SQLite's ``SQLITE_BUSY`` retry model is "the statement never ran; the
    lock is held elsewhere; the transaction is untouched" — so re-running
    *write* verbatim is exactly the right move, and has been since #2538.
    Postgres's three contention SQLSTATEs
    (:data:`_POSTGRES_LOCK_CONTENTION_SQLSTATES`) are contention-shaped in
    the same way, but they ALSO abort the whole transaction. That makes the
    retry loop *worse than useless* on Postgres without recovery: attempt 2
    onwards raises ``InFailedSqlTransaction`` instead of re-attempting the
    write, ``is_lock_contention_error`` reads False for it, and the loop
    bails out on attempt 2 re-raising the wrong error — the #2597/#2689
    retry budget silently reduced to a single attempt.

    So the answer to "does SQLite's retry model have a Postgres analogue at
    all, or should the retry just be a no-op there?" is: it has one, and it
    is the standard Postgres idiom — **roll back, then re-run the whole
    transaction.** Every *write* callable in this tree is already a
    self-contained transaction (its own statements followed by its own
    ``conn.commit()``), which is precisely what makes re-running it after a
    rollback correct rather than a partial replay. Hence
    :func:`rollback_after_driver_error` before both the retry and the final
    re-raise: after the re-raise the connection must still be usable too,
    because ~13 of this tree's callers catch that exception and *swallow*
    it (a cache mirror whose upstream GitHub write already landed must not
    turn into a 503), then keep using the same singleton connection.
    Recovering here rather than in each of those handlers is what keeps the
    guarantee in one place: **when this function returns OR raises, it has
    not left an aborted transaction behind.**

    *conn* is the connection *write* writes through, needed only for that
    rollback. It defaults to :func:`_board_connection_if_open` because
    every call site in this tree writes through ``get_connection()``
    (``coord.state``, ``coord.merge_queue``, ``coord.audit``,
    ``coord.commands.merge``), so the default is correct for all of them
    and none had to be churned; pass it explicitly if you ever write
    through a different connection. Rolling back an innocent already-
    committed connection would be a no-op anyway — every writer here
    commits immediately — and the rollback is skipped entirely unless the
    caught exception carries a Postgres SQLSTATE, so the SQLite path is
    byte-identical to before #2983.
    """
    delay = base_delay
    for attempt in range(1, attempts + 1):
        try:
            return write()
        except sql.driver_errors() as exc:
            rollback_after_driver_error(
                conn if conn is not None else _board_connection_if_open(), exc
            )
            if not is_lock_contention_error(exc) or attempt >= attempts:
                raise
            time.sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")  # loop above always returns or raises


# ── Schema ────────────────────────────────────────────────────────────────────

# #2598: bumped from the original unversioned "1" written by every process
# forever. Read by _read_schema_version()/_open() as the target a database
# must reach before _open() can skip its write path entirely. Bump this for
# ANY addition that a database already at the current version would
# otherwise never receive — a new one-shot _migrate_*/_backfill_* function,
# **or a new entry appended to the `_migrate_add_columns` list** (#2675:
# #2604 and #2589 each appended an `ALTER TABLE ... ADD COLUMN` there
# without bumping this, so every database already at version 2 read
# `_read_schema_version(conn) < _DB_SCHEMA_VERSION` as False and skipped
# `_ensure_schema` — and therefore `_migrate_add_columns` — entirely,
# permanently missing both columns. `_migrate_add_columns` itself is safe to
# call repeatedly (idempotent, swallows the "column already exists" error),
# but that only matters if `_open()` actually calls it — an already-
# caught-up database (version == _DB_SCHEMA_VERSION) never will, because the
# whole write path is gated on this compare. There is no exemption: if you
# touched `_migrate_add_columns`, bump this.
#
# #2709: that comment alone did not stop a THIRD occurrence — #2687
# appended `uat_state`/`uat_reason` without bumping this, one day after
# #2675 added the comment above. A comment is not a gate. There is now a
# structural one: `_MIGRATE_ADD_COLUMNS` (below `_migrate_add_columns`) is
# a module-level list precisely so
# `tests/test_db.py::TestMigrateAddColumnsVersionGuard` can pin its length
# next to this version number — append an entry without updating both and
# that test fails red. If you touched `_migrate_add_columns`, bump this
# AND update the pinned count in that test, in the same commit.
#
# #2786: bumped 5 -> 6 for the `assignments.num_turns` column appended to
# `_migrate_add_columns` below.
#
# #2987: bumped 6 -> 7 for the two `portal_sync_state.relayed_answer_
# watermark_*` columns appended to `_migrate_add_columns` below.
#
# #3011: bumped 7 -> 8 for the two `merge_queue.ci_fix_head_sha`/
# `ci_fix_noop_streak` columns appended to `_migrate_add_columns` below.
#
# #3114 review fix: bumped 8 -> 9 for the two `merge_queue.ci_fix_detail_sha`/
# `ci_fix_detail_json` columns appended to `_migrate_add_columns` below.
#
# #3113: bumped 9 -> 10 for the new `review_claims` TABLE above (not a column —
# `_migrate_add_columns` below is unchanged; `CREATE TABLE IF NOT EXISTS` in
# `_SCHEMA_SQL` is what actually creates it on an existing database, and that
# only runs when `_ensure_schema` runs, which is gated on this version bump).
# Rebase note: #3113 and #3114 both originally bumped 8 -> 9 in parallel; #3114
# landed on main first, so this branch's bump stacks on top of it as 10 rather
# than colliding at 9. Both bumps are still required — they create different
# schema objects.
#
# #3148: bumped 10 -> 11 for the two `issue_context.resolved_at`/
# `resolved_note` columns appended to `_migrate_add_columns` below.
#
# #3158: bumped 11 -> 12 for the new `assignments.cost_capture_state` column
# appended to `_migrate_add_columns` below.
#
# #3188: bumped 12 -> 13 for `assignments.uat_actor`, `assignments.
# uat_prior`, and the two `portal_sync_state.preview_verdict_watermark_*`
# columns appended to `_migrate_add_columns` below.
#
# #3236: bumped 13 -> 14 for the four `drive_queue.plan_destructive`/
# `apply_verdict`/`apply_verdict_reason`/`apply_verdict_at` columns appended
# to `_migrate_add_columns` below.
#
# #3263: bumped 14 -> 15 for the two `merge_queue.ci_seen_checks_sha`/
# `ci_seen_check_names_json` columns appended to `_migrate_add_columns` below.
#
# #3333: bumped 15 -> 16 for the new `smoke_claims` TABLE above (not a
# column — same shape as #3113's bump for `review_claims`: `_migrate_add_
# columns` below is unchanged, `CREATE TABLE IF NOT EXISTS` in `_SCHEMA_SQL`
# is what actually creates it on an existing database, and that only runs
# when `_ensure_schema` runs, which is gated on this version bump).
#
# #3339: bumped 16 -> 17 for the two `assignments.premise_rechecked_at`/
# `premise_rechecked_reason` columns appended to `_migrate_add_columns`
# below.
#
# #3357: bumped 17 -> 18 for the new `assignments.test_confirmation` column
# appended to `_migrate_add_columns` below — machine-readable provenance
# ("confirmed"/"unconfirmed"/"refuted"/"baseline_red") for a `test_state`
# write, alongside `coord.state._record_test_verdict_local`. See
# coord.models.Assignment.test_confirmation.
#
# #3384: bumped 18 -> 19 for the new `issues.state_reason` column appended
# to `_migrate_add_columns` below — carries GitHub's own `stateReason`
# (`"reopened"` when a human explicitly reopened a closed issue) so
# `coord.drive_queue.IssueFacts.reopened`/`.landed` can tell "this issue was
# reopened for incomplete work" apart from "this issue never closed in the
# first place" (a quadraui-style merge into a non-default branch) — both
# read identically as `merged=True, issue_state="open"` otherwise. See
# `coord.drive_queue.IssueFacts.landed`'s docstring.
#
# #3463: bumped 19 -> 20 for the new `drive_queue.legs_at_enqueue` column
# appended to `_MIGRATE_ADD_COLUMNS` below — the all-time WORK_LIKE leg
# count a row saw at `enqueue_drive_queue` time, so `remaining_fix_rounds`
# can measure a row's own spend from ITS baseline rather than every
# predecessor row's lifetime total. See `coord.drive_queue.QueueEntry.
# legs_at_enqueue`.
#
# #3470: bumped 20 -> 21 for the two new indexes appended to `_SCHEMA_SQL`
# below — not a column, same shape as #3113/#3333's table-only bumps (
# `_MIGRATE_ADD_COLUMNS`'s length is unchanged): `idx_assignments_repo_issue`
# on `(repo_name, issue_number)` and `idx_assignments_dispatched_at` on
# `dispatched_at`, for the `issue-cost` report's full-history scan of
# `assignments` + `assignments_archive` (`coord.reports.
# _default_issue_cost_source`). `CREATE INDEX IF NOT EXISTS` in `_SCHEMA_SQL`
# is what actually creates them on an existing database, and that only runs
# when `_ensure_schema` runs, which is gated on this version bump.
#
# `assignments_archive`'s own two matching indexes are NOT here:
# `_ensure_schema`/`_SCHEMA_SQL` only ever runs against tables that exist at
# schema-init time, and `assignments_archive` is created lazily by `coord
# housekeeping` (`coord.housekeeping._ensure_archive_mirror`) — a database
# that reaches this version before its first housekeeping sweep has no such
# table yet, so a schema-version-gated `CREATE INDEX ... ON
# assignments_archive(...)` here could never reliably retrofit onto every
# database. They're created instead at the one chokepoint that actually
# knows the table exists: `_ensure_archive_mirror` itself, unconditionally
# and idempotently (`CREATE INDEX IF NOT EXISTS`) on every housekeeping
# sweep — see that function's own comment in coord/housekeeping.py.
#
# #2468: bumped 21 -> 22 for the new `review_post_claims` TABLE above (not a
# column — same shape as #3113/#3333's table-only bumps: `_migrate_add_
# columns` below is unchanged, `CREATE TABLE IF NOT EXISTS` in `_SCHEMA_SQL`
# is what actually creates it on an existing database). `_try_parse_and_
# post_review` (the live completion path) and `post_orphaned_review_findings`
# (the orphan sweep) both query "done reviews with `review_posted_at IS
# NULL`" and only set `review_posted_at` AFTER successfully posting to
# GitHub — two coordinator passes racing each other (one on the live path,
# one on the orphan sweep, or two concurrent `coord notify` invocations) can
# both see NULL and both post, producing the byte-identical duplicate-comment
# incident on #2288 round 4 this closes. `coord.state.claim_review_post`
# does the same conditional `INSERT ... OR IGNORE` + `rowcount` check
# `claim_review_dispatch` already does for *dispatching* a review; the loser
# of THIS claim skips *posting* it instead. Released
# (`coord.state.release_review_post_claim`) only when the post attempt
# itself fails, so a legitimate retry of a transient `gh`/GitHub failure
# isn't permanently stranded — a successful post leaves the claim in place
# forever, which is harmless since `review_posted_at` being set already
# excludes the row from both callers' candidate queries.
#
# #3681: bumped 23 -> 24 for the new `assignments.mode` column appended to
# `_MIGRATE_ADD_COLUMNS` below — `"single"` or `"workflow"`, set once at
# dispatch time from whether the dispatched issue carried the
# `coord.agent.WORKFLOW_LEG_LABEL` label (`coord.state._record_dispatched_
# local`). Lets `coord gates`/cost reporting compare review-round and
# request-changes rates between workflow and single legs over a sample of
# issues BEFORE anyone considers relaxing Test/Review for workflow legs —
# a separate, later decision this column only supplies the data for.
#
# #3754: bumped 24 -> 25 for the new `merge_queue.ci_rerun_budget_sha` column
# appended to `_MIGRATE_ADD_COLUMNS` below — the `branch_head_sha` that
# `ci_infra_reruns`/`ci_flaky_reruns`/`ci_unreadable_reruns`/`ci_flaky_pending`
# were last accrued against, same pairing shape as #3263's `ci_seen_checks_
# sha`. Lets a new commit landing while CI is still red (a ci-fix leg's own
# push, most commonly) re-arm those budgets for its own fair rerun-once
# chance instead of inheriting an already-exhausted count from an unrelated
# prior commit. See `coord.merge_queue.QueuedMerge.ci_rerun_budget_sha`.
#
# #3889: bumped 25 -> 26 for the new `board_doctor_log` TABLE (not a column —
# same shape as #3113/#3333/#2468's table-only bumps: `_MIGRATE_ADD_COLUMNS`
# below is unchanged, `CREATE TABLE IF NOT EXISTS` in `_SCHEMA_SQL` is what
# actually creates it on an existing database). `_migrate_board_doctor_log_
# table` then moves every entry out of the old `board_meta` JSON-blob log
# into it, losslessly, the first time this runs.
#
# #3992: bumped 26 -> 27 for the new `idx_merge_queue_assignment_id` UNIQUE
# index appended to `_SCHEMA_SQL` (not a column — `_MIGRATE_ADD_COLUMNS`
# below is unchanged, same table-only shape as #3470/#2468/#3889 above).
# `coord.merge_queue.save_queue` upserts by `assignment_id` via `sql.
# upsert()`'s `ON CONFLICT (assignment_id)`, which needs a real UNIQUE
# constraint to target rather than a hand-rolled UPDATE-then-INSERT decided
# by `cursor.rowcount` — untrustworthy on the shared, multi-threaded SQLite
# connection (see `coord.state.claim_review_post`'s #3668 comment for why).
# `_dedupe_merge_queue_assignment_ids` runs immediately before this index is
# created so an upgrading database that already carries duplicate
# `assignment_id` rows doesn't fail the `CREATE UNIQUE INDEX` outright.
# #4071: bumped 28 -> 29 for the new `merge_queue.ci_stuck_reruns` column
# appended to `_MIGRATE_ADD_COLUMNS` below — the bounded auto-heal budget
# for a parked row whose only non-green checks are a checks/jobs desync
# (#4070, `CI_STUCK_PREFIX`), capped at `coord.merge_queue.
# MAX_CI_STUCK_RERUNS`. Independent of `ci_infra_reruns`/`ci_flaky_reruns`/
# `ci_unreadable_reruns` for the same reason those three are kept apart from
# each other: a stuck reading answers a different question ("is GitHub's
# checks surface itself wedged?") than any of the other three. 0 for every
# row predating this migration.
# #4077: bumped 29 -> 30 for the new `needs_decomposition_split_claims`
# TABLE below (not a column — same table-only shape as #3113/#3333/#2468/
# #3889/#3992 above). `coord.state.claim_needs_decomposition_split` does
# the same conditional `INSERT ... OR IGNORE` + `rowcount` check
# `claim_review_post` already does for posting a review; the loser of THIS
# claim skips filing a second split entirely instead of also spending a
# duplicate tracker + child-issue set on GitHub. See that table's own
# comment below for the incident this closes.
# #4147: bumped 30 -> 31 for the new `assignments.unsatisfied_capabilities`
# column (see the CREATE TABLE comment above).
# #4199: bumped 31 -> 32 for the new `tranche_rows`/`tranche_children`
# TABLES below (not a column -- same table-only shape as #3113/#3333/
# #2468/#3889/#3992/#4077 above).
# #4216: bumped 32 -> 33 for the new `drive_queue.intervention_json`
# column (see the CREATE TABLE comment above).
# #4233: bumped 33 -> 34 for the new `assignments.mode_degraded_reason` /
# `assignments.phases_json` columns (see the CREATE TABLE comment above).
# #4245: bumped 34 -> 35 for the new `ride_along_members` TABLE below (not a
# column -- same table-only shape as #3113/#3333/#2468/#3889/#3992/#4077/
# #4199 above).
# #4496: bumped 36 -> 37 for the new `drive_queue.stacked_on` /
# `assignments.stacked_on` columns (see both CREATE TABLE comments above).
_DB_SCHEMA_VERSION = 37


def _read_schema_version(conn: sqlite3.Connection) -> int:
    """Cheap, read-only probe of how caught-up *conn*'s database is (#2598).

    A plain ``SELECT`` — never begins a write transaction, so calling this
    to decide whether _open() needs to do any write work cannot itself take
    the write lock.

    Returns 0 when ``schema_version`` doesn't exist yet (brand-new database)
    or is empty. Otherwise returns the highest stored value, which reads
    correctly against *either* table shape: the pre-#2598 unconstrained
    table (every row holds the same value, so MAX is that value — junk rows
    don't change the answer) or the post-#2598 constrained table (exactly
    one row). A pre-#2598 database therefore reads as version 1, which is
    ``< _DB_SCHEMA_VERSION`` — so it takes the write path exactly once more,
    which is what collapses its schema_version duplicates and applies the
    PRIMARY KEY (see _fix_schema_version_table). Every open after that reads
    the current ``_DB_SCHEMA_VERSION`` and skips the write path entirely —
    until the next bump (#2675: that skip is exactly what silently dropped
    two `_migrate_add_columns` entries when they landed without one).

    #2983: the "table doesn't exist yet" swallow below needs its own
    rollback — #2982's fix is one layer downstream and does not cover this.
    On a fresh Postgres database this is the FIRST statement `_open_postgres`
    -> `_migrate_if_needed` runs, it errors (`UndefinedTable`), and that
    aborts the transaction; the caller then continues on the same connection
    straight into `_fix_schema_version_table`'s `CREATE TABLE IF NOT
    EXISTS`, which raises `InFailedSqlTransaction`. So on Postgres the
    brand-new-database path — the one case this guard exists for — could
    never get past its own first statement.
    """
    try:
        row = sql.execute(conn, "SELECT MAX(version) FROM schema_version").fetchone()
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        rollback_after_driver_error(conn, exc)  # #2983: caller keeps using `conn`
        return 0  # table doesn't exist yet
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def _fix_schema_version_table(conn: sqlite3.Connection) -> None:
    """Collapse the pre-#2598 unconstrained ``schema_version`` table.

    The original table declared no ``PRIMARY KEY``/``UNIQUE`` constraint, so
    ``INSERT OR IGNORE INTO schema_version VALUES (1)`` — meant to be a
    once-per-database no-op — actually succeeded on every single process
    open, leaving one junk row per open (45,708 observed in the field).
    This rebuilds the table with a real ``PRIMARY KEY`` on ``version`` so
    that no longer happens, collapsing any existing duplicate rows down to
    their distinct values in the process.

    Safe to call against any existing shape: the old broken table (any
    number of duplicate rows, no constraint), the new constrained table
    (already migrated — a no-op), or no table at all (fresh database).

    The duplicate-row shape is SQLite-only legacy debt (#2724): it can only
    exist on a database that lived through the pre-#2598 unconstrained
    ``INSERT OR IGNORE`` era, which no Postgres deployment ever did. A
    Postgres connection therefore skips straight to ensuring the
    constrained table exists, with none of the collapse dance.
    """
    dialect = sql.detect_dialect(conn)
    if dialect != sql.DIALECT_SQLITE:
        sql.executescript(
            conn, "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)"
        )
        conn.commit()
        return
    row = sql.execute(
        conn, "SELECT sql FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if row is not None and "PRIMARY KEY" in (row[0] or ""):
        return  # already the constrained post-#2598 shape
    sql.executescript(
        conn,
        """
        CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
        CREATE TABLE schema_version_new (version INTEGER PRIMARY KEY);
        """,
    )
    sql.insert_ignore_select(
        conn, "schema_version_new", "SELECT DISTINCT version FROM schema_version"
    )
    sql.executescript(
        conn,
        """
        DROP TABLE schema_version;
        ALTER TABLE schema_version_new RENAME TO schema_version;
        """,
    )
    conn.commit()


def _dedupe_merge_queue_assignment_ids(conn: sqlite3.Connection) -> None:
    """Collapse duplicate ``merge_queue.assignment_id`` rows, keeping the
    highest ``id`` (the most recently written row) for each key.

    Runs immediately ahead of ``_SCHEMA_SQL``'s ``CREATE UNIQUE INDEX
    idx_merge_queue_assignment_id`` (#3992) — that statement fails outright
    on a database that still carries a duplicate, which a database that
    predates this index could, in principle, already have.

    A no-op (one cheap ``DELETE`` matching zero rows) on a database with no
    duplicates, and on a fresh database that has no ``merge_queue`` table
    yet at all — the missing-table driver error is swallowed the same way
    :func:`_read_schema_version` swallows it.
    """
    try:
        sql.execute(
            conn,
            "DELETE FROM merge_queue WHERE id NOT IN "
            "(SELECT MAX(id) FROM merge_queue GROUP BY assignment_id)",
        )
        conn.commit()
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        rollback_after_driver_error(conn, exc)  # table doesn't exist yet


def _set_schema_version(conn: sqlite3.Connection, version: int) -> None:
    """Overwrite ``schema_version`` with a single row holding *version*.

    ``schema_version`` holds exactly one fact — how caught-up this database
    is — so a version bump DELETEs the old row rather than accumulating one
    row per version ever seen (which ``INSERT OR IGNORE``/``INSERT OR
    REPLACE`` would do here, since they only dedupe on a *matching* primary
    key, and a version bump's whole point is that the key changes).
    """
    sql.execute(conn, "DELETE FROM schema_version")
    sql.execute(conn, "INSERT INTO schema_version (version) VALUES (?)", (version,))
    conn.commit()


# Every ``__AUTOPK_DDL__`` sentinel below is substituted at schema-creation
# time (see :func:`_ensure_schema`) with the dialect-appropriate
# auto-incrementing-integer-primary-key DDL from
# :func:`coord.sql.autoincrement_pk_ddl` -- this file names no backend's
# schema syntax directly (#2724).
_SCHEMA_SQL = """
        CREATE TABLE IF NOT EXISTS assignments (
            assignment_id TEXT PRIMARY KEY,
            machine_name TEXT NOT NULL,
            repo_name TEXT NOT NULL,
            repo_github TEXT,
            issue_number INTEGER NOT NULL,
            issue_title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            type TEXT NOT NULL DEFAULT 'work',
            branch TEXT,
            pr_url TEXT,
            briefing TEXT DEFAULT '',
            files_allowed TEXT DEFAULT '[]',
            files_forbidden TEXT DEFAULT '[]',
            model TEXT,
            dispatched_at REAL,
            finished_at REAL,
            smoke_test TEXT,
            smoke_test_reason TEXT,
            review_state TEXT,
            review_of_assignment_id TEXT,
            review_target TEXT,
            required_gates TEXT DEFAULT '[]',
            plan TEXT,
            unreachable_count INTEGER DEFAULT 0,
            exit_code INTEGER,
            review_iteration INTEGER DEFAULT 0,
            review_posted_at REAL,
            test_state TEXT,
            test_reason TEXT,
            uat_state TEXT,
            uat_reason TEXT,
            -- #3188: WHO recorded uat_state/uat_reason -- "customer" (a
            -- portal preview sign-off, coord.portal_sync.
            -- _consume_preview_verdicts) or "operator" (`coord uat <id>
            -- --passed|--failed`). NULL for rows predating this column,
            -- treated identically to "operator" (the only source that
            -- existed before). See coord.models.Assignment.uat_actor.
            uat_actor TEXT,
            -- #3188: the ONE verdict this row's uat_state/uat_reason/
            -- uat_actor just replaced, JSON-encoded ({"state", "reason",
            -- "actor"}) -- see coord.state._record_uat_verdict_local. NULL
            -- until the first override; not a full history (the audit log
            -- is), just enough for the board to show a customer's verdict
            -- was not silently dropped when an operator's call landed on
            -- top of it (or vice versa).
            uat_prior TEXT,
            cost_usd REAL,
            smoke_tests TEXT,
            review_findings TEXT,
            test_plan TEXT,
            -- #1649 review: WHY `provider_name`/`model` were overridden from
            -- what plan/label/pin resolution would otherwise have chosen —
            -- today only the usage-gate reroute writes this (`coord
            -- approve`'s per-proposal loop, `describe_model_choice`'s
            -- reason string), so NULL means "no override reason recorded"
            -- (including every row predating this column, and every normal
            -- dispatch that was never rerouted). See
            -- coord.models.Assignment.model_reason.
            model_reason TEXT,
            -- #3681, re-derived by #4233: "single", "workflow", or
            -- "workflow-degraded" -- see coord.models.derive_leg_mode and
            -- coord.models.Assignment.mode's docstring for the rule and why
            -- this is no longer set once at dispatch time. NULL for every
            -- row predating this column.
            mode TEXT,
            -- #4233: why a workflow-mode leg's phase dispatch fell back
            -- (the leg still ran, just degraded to "workflow-degraded"
            -- rather than silently "single") -- see
            -- coord.state.record_mode_degraded and
            -- coord.models.Assignment.mode_degraded_reason. NULL for every
            -- row predating this column and for every leg with no recorded
            -- fallback.
            mode_degraded_reason TEXT,
            -- #4233: one JSON-encoded coord.models.PhaseRecord per phase
            -- (implement / review / fix) the leg's own orchestration
            -- actually ran, appended by coord.state.record_workflow_phase
            -- -- see coord.models.Assignment.phases. '[]' for every row
            -- predating this column and for every ordinary single-agent
            -- leg.
            phases_json TEXT DEFAULT '[]',
            -- #4147: capabilities `route_work_by_capability` could not
            -- satisfy on ANY configured machine for this `type="work"`
            -- dispatch -- the leg still dispatched to the best-covering
            -- machine, this just names what it can't verify, so the
            -- dashboard/stats readers see the gap instead of only a
            -- dispatch-time log line. JSON list, '[]' for every row
            -- predating this column and for the common case (every
            -- machine, or the chosen one, already covers the diff).
            unsatisfied_capabilities TEXT DEFAULT '[]',
            -- #4496: ``<repo>#<issue>@<sha>`` naming the in-flight hard
            -- pre-req (or inferred overlap edge) this Work leg actually
            -- branched from, instead of the repo's base branch -- see
            -- coord.models.Assignment.stacked_on and the matching
            -- drive_queue.stacked_on column below. NULL for every row
            -- predating this column and for every leg that branched from
            -- the base branch as usual (today's behaviour for every repo,
            -- since nothing sets this column yet).
            stacked_on TEXT
        );

        CREATE TABLE IF NOT EXISTS notifications (
            assignment_id TEXT PRIMARY KEY,
            event TEXT NOT NULL,
            branch TEXT,
            posted_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS proposals (
            id INTEGER PRIMARY KEY,
            machine_name TEXT NOT NULL,
            repo_name TEXT NOT NULL,
            issue_number INTEGER NOT NULL,
            issue_title TEXT NOT NULL,
            rationale TEXT DEFAULT '',
            files_likely TEXT DEFAULT '[]',
            briefing TEXT DEFAULT '',
            model TEXT,
            type TEXT DEFAULT 'work',
            required_gates TEXT DEFAULT '[]'
        );

        CREATE TABLE IF NOT EXISTS split_proposals (
            id INTEGER PRIMARY KEY,
            repo_name TEXT NOT NULL,
            issue_number INTEGER NOT NULL,
            issue_title TEXT NOT NULL,
            rationale TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS split_chunks (
            id __AUTOPK_DDL__,
            split_proposal_id INTEGER NOT NULL REFERENCES split_proposals(id),
            title TEXT NOT NULL,
            scope TEXT NOT NULL,
            files_likely TEXT DEFAULT '[]'
        );

        -- #4129/#4199: `tranche_rows` -- the native tranche row kind, Phase
        -- 1 of #4129. One row per parent tranche issue that decomposed into
        -- parallel children sharing a single `base_sha` (see
        -- `coord.models.TrancheRow`'s docstring for the full shape and
        -- lifecycle). This slice only persists the row; nothing yet reads
        -- it to dispatch/merge/test/review -- that's the sibling slices
        -- #4129 names (#4200/#4201/#4202).
        CREATE TABLE IF NOT EXISTS tranche_rows (
            id __AUTOPK_DDL__,
            repo_name TEXT NOT NULL,
            issue_number INTEGER NOT NULL,
            issue_title TEXT NOT NULL DEFAULT '',
            base_sha TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'pending',
            created_at REAL
        );

        -- `tranche_children`: one row per child of a `tranche_rows` row.
        -- `result` is a placeholder JSON blob for the structured per-child
        -- result contract the #4200 sibling slice still has to define --
        -- NULL until that slice writes it.
        CREATE TABLE IF NOT EXISTS tranche_children (
            id __AUTOPK_DDL__,
            tranche_row_id INTEGER NOT NULL REFERENCES tranche_rows(id),
            issue_number INTEGER NOT NULL,
            repo_name TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'pending',
            result TEXT
        );

        -- #4243 part 7: `ride_along_members` -- one row per sibling bundled
        -- onto an anchor's workflow-mode leg (`coord.preflight_size.
        -- propose_ride_along`). There is no separate "bundle row" table the
        -- way `tranche_rows` has one -- the bundle's own identity is the
        -- anchor's drive-queue row, keyed on `anchor_repo`/`anchor_issue`
        -- (see `coord.models.RideAlongMember`'s docstring for the full
        -- shape and lifecycle). `original_after`/`original_position` are
        -- NULL for a member that had no drive-queue row of its own before
        -- it was bundled.
        CREATE TABLE IF NOT EXISTS ride_along_members (
            id __AUTOPK_DDL__,
            anchor_repo TEXT NOT NULL,
            anchor_issue INTEGER NOT NULL,
            member_issue INTEGER NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'riding',
            reason TEXT NOT NULL DEFAULT '',
            created_at REAL,
            original_after TEXT,
            original_position INTEGER
        );

        CREATE TABLE IF NOT EXISTS merge_queue (
            id __AUTOPK_DDL__,
            assignment_id TEXT NOT NULL,
            repo_name TEXT NOT NULL,
            repo_github TEXT NOT NULL,
            branch TEXT NOT NULL,
            target_branch TEXT NOT NULL,
            issue_number INTEGER NOT NULL,
            issue_title TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            pr_number INTEGER,
            pr_url TEXT,
            size INTEGER,
            last_attempt REAL,
            error TEXT,
            enqueued_at REAL,
            assignment_type TEXT DEFAULT 'work',
            required_gates TEXT,
            ci_infra_reruns INTEGER NOT NULL DEFAULT 0,
            ci_stale_reruns INTEGER NOT NULL DEFAULT 0,
            ci_flaky_reruns INTEGER NOT NULL DEFAULT 0,
            ci_flaky_pending TEXT NOT NULL DEFAULT '',
            ci_unreadable_reruns INTEGER NOT NULL DEFAULT 0,
            ci_fix_dispatches INTEGER NOT NULL DEFAULT 0,
            ci_fix_head_sha TEXT NOT NULL DEFAULT '',
            ci_fix_noop_streak INTEGER NOT NULL DEFAULT 0,
            ci_fix_detail_sha TEXT NOT NULL DEFAULT '',
            ci_fix_detail_json TEXT,
            ci_seen_checks_sha TEXT NOT NULL DEFAULT '',
            ci_seen_check_names_json TEXT,
            ci_rerun_budget_sha TEXT NOT NULL DEFAULT '',
            ci_stuck_reruns INTEGER NOT NULL DEFAULT 0,
            ci_stuck_pending_token TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS plans (
            assignment_id TEXT PRIMARY KEY,
            plan_data TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sessions (
            id __AUTOPK_DDL__,
            started_at TEXT,
            ended_at TEXT,
            clean_shutdown INTEGER DEFAULT 0,
            completed_this_session TEXT,
            issues_closed TEXT,
            total_cost_usd REAL
        );

        CREATE TABLE IF NOT EXISTS machines (
            name TEXT PRIMARY KEY,
            host TEXT NOT NULL,
            capabilities TEXT DEFAULT '[]',
            repos TEXT DEFAULT '[]'
        );

        CREATE TABLE IF NOT EXISTS board_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS issues (
            repo_name  TEXT    NOT NULL,
            number     INTEGER NOT NULL,
            title      TEXT    NOT NULL DEFAULT '',
            body       TEXT    NOT NULL DEFAULT '',
            state      TEXT    NOT NULL DEFAULT 'open',
            labels     TEXT    NOT NULL DEFAULT '[]',
            synced_at  REAL,
            PRIMARY KEY (repo_name, number)
        );

        -- #603: per-issue rolling context digest.  Short-lived curated notes
        -- (cross-repo deps, failed approaches, hard constraints) that every
        -- agent reads at the top of its briefing.  Structured entries rendered
        -- to markdown at read time; pinned rows stay on top, newest-first
        -- below, oldest non-pinned aged out by a budget; dropped on close.
        CREATE TABLE IF NOT EXISTS issue_context (
            id           INTEGER PRIMARY KEY,
            repo_name    TEXT    NOT NULL,
            issue_number INTEGER NOT NULL,
            pinned       INTEGER NOT NULL DEFAULT 0,
            source       TEXT,
            body         TEXT    NOT NULL,
            created_at   REAL    NOT NULL,
            -- #3148: NULL until a later review explicitly resolves/waives this
            -- entry (e.g. an approve carrying a worker-unfixable blocking
            -- finding forward as settled rather than re-blocking on it
            -- forever). Marked, never deleted — the audit value of "raised,
            -- then waived, by whom and when" is the point. See
            -- coord.state.resolve_issue_context_by_source.
            resolved_at   REAL,
            resolved_note TEXT
        );

        -- #1036: durable, append-only audit trail.  One row per real
        -- state-changing transition, captured at the state._*_local /
        -- issue_store write choke points (never at the ~30 CLI call
        -- sites) so the log is topology-agnostic (thin-client vs daemon).
        -- Modeled on issue_context above: additive, no UPDATE/DELETE
        -- except the opportunistic audit.max_rows trim in coord/audit.py.
        CREATE TABLE IF NOT EXISTS audit_log (
            id            __AUTOPK_DDL__,
            ts            REAL    NOT NULL,
            tier          TEXT    NOT NULL,
            category      TEXT    NOT NULL,
            event_type    TEXT    NOT NULL,
            actor         TEXT    NOT NULL,
            repo          TEXT,
            issue         INTEGER,
            assignment_id TEXT,
            machine       TEXT,
            summary       TEXT    NOT NULL DEFAULT '',
            details_json  TEXT
        );

        -- #873: durable, queryable mirror of GitHub issue comments — the
        -- prose message bus (completion summaries, review bodies, failure
        -- reports) today lives only on GitHub. Populated two ways: (1)
        -- capture-at-write, instrumented at the single choke point
        -- coord.github_ops.post_issue_comment (which close_issue/close_pr
        -- also funnel through), so a coord-authored comment is durable the
        -- instant it posts, regardless of which machine posted it; (2) the
        -- backfill sync (coord.state.sync_issue_comments), which upserts
        -- human + out-of-band comments idempotently keyed on gh_comment_id.
        -- Retained INDEFINITELY — never pruned on close, unlike the
        -- short-lived issue_context digest above.
        --
        -- repo_name here holds whatever identifier the write site had —
        -- in practice the GitHub "owner/repo" slug (github_ops functions
        -- only ever see the slug, never the coordinator's config repo
        -- key) — which differs from the issues/issue_context tables above
        -- where repo_name is the coordinator.yml repo key. Documented here
        -- since it's a real inconsistency a future reader could trip on.
        --
        -- created_at/updated_at are epoch seconds (REAL), matching the
        -- rest of this schema's timestamp columns. body_ref is reserved,
        -- unused for now — the future Azure-blob offload seam.
        CREATE TABLE IF NOT EXISTS issue_comments (
            id                  __AUTOPK_DDL__,
            gh_comment_id       INTEGER UNIQUE,
            repo_name           TEXT    NOT NULL,
            issue_number        INTEGER NOT NULL,
            author              TEXT,
            created_at          REAL,
            updated_at          REAL,
            body                TEXT    NOT NULL DEFAULT '',
            body_ref            TEXT,
            coord_event         TEXT,
            coord_assignment_id TEXT,
            machine             TEXT,
            verdict             TEXT
        );

        -- #1505: board-visible "driver stuck" record.  Written by `coord
        -- drive`'s merge stage the moment it hits a status no amount of
        -- retrying can fix (NEEDS_ATTENTION / an unrecognised status) instead
        -- of silently burning the merge-attempt budget on it (see
        -- coord/drive.py's `_decide_merge`).  One row per (repo_name,
        -- issue_number) — a fresh escalation replaces the previous one
        -- (`ON CONFLICT ... DO UPDATE`, coord/state.py
        -- `_record_drive_escalation_local`); `coord escalate dismiss` (or the
        -- TUI's "Dismiss" menu item) deletes it outright. `gate_readings` is
        -- a human-readable "key=value | key=value" summary, not JSON — the
        -- whole record exists to be read by a human via the Pipeline row's
        -- right-click menu, not machine-parsed.
        CREATE TABLE IF NOT EXISTS drive_escalations (
            id               __AUTOPK_DDL__,
            repo_name        TEXT    NOT NULL,
            issue_number     INTEGER NOT NULL,
            stage            TEXT    NOT NULL DEFAULT 'merge',
            assignment_id    TEXT,
            reason           TEXT    NOT NULL,
            gate_readings    TEXT    NOT NULL DEFAULT '',
            proposed_command TEXT    NOT NULL DEFAULT '',
            created_at       REAL    NOT NULL,
            UNIQUE(repo_name, issue_number)
        );

        -- #3889: the board-doctor sweep's append-only decision/action log —
        -- one row per (queue, key) classified by `coord.board_doctor.sweep`,
        -- replacing the single JSON blob previously held under the
        -- `board_meta` key `"board_doctor_log"` (capped at a fixed entry
        -- count). A real table gets a real retention prune
        -- (`coord.state.prune_board_doctor_log`, age-based via
        -- `recorded_at_ts`) instead of a blob rewritten-and-truncated on
        -- every single write. `coord.db._migrate_board_doctor_log_table`
        -- moves every entry already in the old blob here, losslessly, the
        -- first time a database at a pre-#3889 schema version is opened.
        --
        -- `recorded_at` is kept as the ISO string every pre-existing caller
        -- already renders (`coord.commands.drive_queue._doctor_log_line`);
        -- `recorded_at_ts` is the SAME instant as a POSIX float, computed
        -- once at insert time, so retention/`--since` queries compare
        -- numbers in SQL rather than parsing ISO text per row. `key` is a
        -- `"repo#issue"` string, matching `coord.drive_queue.entry_key` —
        -- not a SQL keyword conflict in SQLite, which allows plain
        -- identifiers named `key`.
        CREATE TABLE IF NOT EXISTS board_doctor_log (
            id             __AUTOPK_DDL__,
            sweep_id       TEXT    NOT NULL,
            queue          TEXT    NOT NULL,
            key            TEXT    NOT NULL,
            cause          TEXT    NOT NULL,
            tier           TEXT    NOT NULL DEFAULT '',
            action         TEXT    NOT NULL,
            count          INTEGER NOT NULL DEFAULT 0,
            escalated      INTEGER NOT NULL DEFAULT 0,
            confidence     TEXT    NOT NULL DEFAULT '',
            evidence_json  TEXT    NOT NULL DEFAULT '[]',
            outcome        TEXT,
            recorded_at    TEXT    NOT NULL,
            recorded_at_ts REAL    NOT NULL
        );

        -- #1753 (DQ-1): the operator-declared `coord drive` work queue.  One
        -- row per (repo_name, issue_number) — enqueueing an issue that is
        -- already queued updates it in place (`ON CONFLICT ... DO UPDATE`,
        -- coord/state.py `_enqueue_drive_queue_local`) rather than creating a
        -- second row, so the queue can never hold the same issue twice.
        -- Written by `coord drive-queue` (DQ-2) and by the tick processor that
        -- launches entries; cleared by `coord drive-queue remove` (dequeue) —
        -- terminal rows (`done`/`failed`) stay put until an operator removes
        -- them, so the list doubles as a short run history.
        --
        -- `position` is DENSE and 0-BASED: enqueue-without-a-position appends
        -- at max(position)+1 and `move` renumbers the affected span in one
        -- transaction (no fractional positions — the queue is short by nature
        -- and `coord drive-queue list` prints a dense integer order).
        -- `machine` NULL means "let `coord drive` route it".  `after_json` is
        -- a JSON list of FULLY QUALIFIED pre-req keys (`["repo#N", ...]`) so a
        -- cross-repo queue needs no second column; it is decoded to a real
        -- list on the wire via its `list[str]` field on
        -- coord/board_schema.py's BoardDriveQueueEntry.  This table
        -- only STORES `after_json` — interpreting it (pre-req satisfaction) is
        -- the tick processor's job, not the schema's.
        --
        -- #1757 (deploy gates) added the five `hold_*`/`resume_when` columns
        -- below.  They are declared here so a FRESH database gets them from
        -- the CREATE, and repeated in `_migrate_add_columns` so an EXISTING
        -- ~/.coord/coord.db (DQ-1 shipped before this) gains them in place —
        -- SQLite has no "ADD COLUMN IF NOT EXISTS", hence both.  See
        -- coord/drive_queue.py for the lifecycle those columns encode.
        --
        -- #1870: `launch_host` is the SHORT HOSTNAME of the machine whose tick
        -- actually ran `coord drive --tmux` for this entry — set alongside
        -- `session_name`/`launched_at` when the launch succeeds, '' for a row
        -- that predates this column or was hand-flipped to `running`.
        -- Liveness (`coord.drive.list_drive_sessions`) is always a LOCAL tmux
        -- read; without this column a tick running on a DIFFERENT host than
        -- the one that launched the drive has no way to know that, sees no
        -- session, and reaps a healthy drive out from under another machine
        -- (the 2026-08-06 incident: a drive 47 minutes into Test on
        -- `elitebook` was declared dead and relaunched by the timer on
        -- `dellserver`).  `_reconcile_running` treats a mismatch as UNKNOWN,
        -- never as dead — see coord/drive_queue.py.
        CREATE TABLE IF NOT EXISTS drive_queue (
            id            __AUTOPK_DDL__,
            repo_name     TEXT    NOT NULL,
            issue_number  INTEGER NOT NULL,
            position      INTEGER NOT NULL,
            machine       TEXT,
            after_json    TEXT    NOT NULL DEFAULT '[]',
            state         TEXT    NOT NULL DEFAULT 'waiting',
            attempts      INTEGER NOT NULL DEFAULT 0,
            deferrals     INTEGER NOT NULL DEFAULT 0,
            last_reason   TEXT    NOT NULL DEFAULT '',
            -- #2133: wall-clock time `last_reason` was last WRITTEN, stamped
            -- by `coord.state._update_drive_queue_entry_local` every time a
            -- `last_reason` update lands (never by a caller — it is not in
            -- `_DRIVE_QUEUE_UPDATABLE`). `last_reason` is a point-in-time
            -- observation, not a live probe; without this a `blocked` entry's
            -- displayed text ages silently and a stale-but-plausible reason
            -- reads as current state (2026-08-11's #2104 incident: a 3-hour-
            -- stale `checks_failed` outlived the CI failure it named while
            -- the real, later blocker — a request-changes review — went
            -- unmentioned). NULL for a row written before this migration or
            -- for a fresh row whose `last_reason` is still the '' default.
            reason_at     REAL,
            session_name  TEXT,
            launched_at   REAL,
            enqueued_at   REAL    NOT NULL,
            hold_after    INTEGER NOT NULL DEFAULT 0,
            hold_reason   TEXT    NOT NULL DEFAULT '',
            resume_when   TEXT    NOT NULL DEFAULT '',
            hold_state    TEXT    NOT NULL DEFAULT '',
            hold_probes   INTEGER NOT NULL DEFAULT 0,
            launch_host   TEXT    NOT NULL DEFAULT '',
            -- #2186: how far a FIRED gate reaches. 'entry' (the default) holds
            -- only entries whose own after_json names this row's key; 'fleet'
            -- is the pre-#2186 whole-queue stop, kept for an explicit
            -- --scope=fleet. NOT NULL DEFAULT 'entry' so a row written before
            -- this column existed reads as the narrower scope, never a silent
            -- fleet-wide one — see coord.drive_queue.QueueEntry.hold_scope.
            hold_scope    TEXT    NOT NULL DEFAULT 'entry',
            -- #2230: count of times the tick's blocked-reconciliation sweep
            -- has auto-resumed THIS row from 'blocked' back to 'waiting' —
            -- see coord.drive_queue.MAX_BLOCKED_RESUMES / _reconcile_blocked.
            -- `blocked` used to be genuinely terminal (nothing ever asked
            -- again whether the gate that blocked an entry had since
            -- cleared); this bounds how many times the sweep will requeue
            -- the SAME entry before it stops and leaves it blocked for an
            -- operator, so a gate that itself flaps cannot oscillate the
            -- entry forever. 0 for every row predating this column, same as
            -- a freshly-enqueued entry that has never been auto-resumed.
            resumes       INTEGER NOT NULL DEFAULT 0,
            -- #2273 (post-review): the wall-clock moment a `retry` reconcile
            -- recorded a death, and ONLY that — see coord.drive_queue's
            -- `_retry_backoff_reason` docstring. Deliberately a SEPARATE
            -- column from `reason_at` above: `reason_at` is re-stamped by
            -- EVERY `last_reason` write, including the backoff-deferral's
            -- own per-tick status refresh (`deferrals`/`last_reason`,
            -- written every tick an entry is still backing off) — keying the
            -- backoff window off a field the backoff mechanism itself
            -- rewrites made the window's own clock reset every tick it was
            -- checked, so an entry whose backoff exceeded the tick interval
            -- could never finish waiting (the "moving target" bug: age
            -- computed at any later tick was always ~one tick interval, never
            -- the true elapsed time). `retry_backoff_at` is written ONLY by
            -- the `retry` reconcile in `_reconcile_running` and never
            -- touched by the deferral write, so it stays fixed for the whole
            -- backoff window, the same way `launched_at` stays fixed for
            -- #1794's grace window. NULL for every row predating this column
            -- and for any entry that has never died — `_retry_backoff_reason`
            -- treats that identically to `attempts <= 0` (no backoff yet).
            retry_backoff_at REAL,
            -- #2604: operator override of `coord drive`'s `--max-fix-rounds`
            -- for THIS entry's tick-launched drive — see
            -- coord.drive_queue.effective_max_fix_rounds for the resolution
            -- order (this column, then pipeline.max_fix_rounds, then
            -- coord.drive_queue.DEFAULT_TICK_MAX_FIX_ROUNDS). NULL means "no
            -- per-entry override" — every row predating this column, and any
            -- entry enqueued without `--max-fix-rounds`, reads that way and
            -- falls through to the config/tick default exactly as if the
            -- column did not exist.
            max_fix_rounds INTEGER,
            -- #2589: operator override — this entry's tick-launched drive
            -- gets `coord drive --no-acceptance` (skip #1453's oracle-loop
            -- JIT slice authoring), same per-entry-passthrough shape as
            -- max_fix_rounds above. 0 for every row predating this column
            -- and for any entry enqueued without --no-acceptance, read
            -- identically to "no passthrough" by _launch_argv.
            no_acceptance INTEGER NOT NULL DEFAULT 0,
            -- #3236: operator-declared (or `--terraform-plan-json`-derived)
            -- flag that THIS entry's terraform plan carries a destroy or
            -- replace action — see coord.drive_queue.plan_is_destructive.
            -- Makes `resume_when` unconditionally ineligible to auto-release
            -- the gate (coord.drive_queue._resolve_holds /
            -- pending_probe_targets), no exceptions. 0 for every row
            -- predating this column and for any entry not declared
            -- destructive — unchanged pre-#3236 behaviour.
            plan_destructive INTEGER NOT NULL DEFAULT 0,
            -- #3236: the OBSERVED outcome of a `terraform apply` against
            -- this entry's fired gate — '' (unset) / 'applied' /
            -- 'apply_failed'. Written only by `coord drive-queue
            -- apply-verdict`, never inferred from hold_state — see
            -- coord.drive_queue.apply_gate_status for why collapsing
            -- hold_state=='released' into "applied" would be an
            -- unconfirmed-success bug (#2096). '' for every row predating
            -- this column.
            apply_verdict TEXT NOT NULL DEFAULT '',
            apply_verdict_reason TEXT NOT NULL DEFAULT '',
            -- Wall-clock capture time of apply_verdict, same "stamp a
            -- point-in-time observation" discipline #2133's reason_at
            -- established for last_reason. NULL until a verdict is recorded.
            apply_verdict_at REAL,
            -- #3463: the all-time WORK_LIKE leg count (coord.state.
            -- leg_counts()'s per-issue figure) THIS ROW saw at the moment it
            -- was declared by `enqueue_drive_queue` — the baseline
            -- `coord.drive_queue.remaining_fix_rounds` subtracts off before
            -- comparing against `max_fix_rounds`, so a row's own spend is
            -- "legs since THIS row was enqueued", not "legs this issue has
            -- ever had across every predecessor row". Re-stamped on every
            -- `enqueue_drive_queue` call (insert OR update-in-place), which
            -- is what makes an explicit `remove` + `add` actually hand out a
            -- fresh budget as the #3454 ceiling message promises, while
            -- leaving the #2972 "no fresh budget from a bare relaunch"
            -- guarantee untouched — a relaunch never calls
            -- `enqueue_drive_queue` at all, only `update_drive_queue_entry`.
            -- 0 (NOT NULL) for every row predating this column: subtracting
            -- 0 reproduces the pre-#3463 `work_leg_count - 1` formula
            -- exactly, so an existing row's already-computed remaining
            -- budget does not change under this migration.
            legs_at_enqueue INTEGER NOT NULL DEFAULT 0,
            -- #4216: a human/agent's own record of an out-of-band rescue
            -- (a hand push, a fix to a red base, a CI rerun) — JSON object
            -- `{"by", "did", "next", "sha", "at", "stale_after"}`, or ''
            -- (unset). Written only by `coord drive-queue note`
            -- (coord.state.set_drive_queue_intervention /
            -- clear_drive_queue_intervention) and cleared automatically the
            -- moment this row reconciles to `done` — see
            -- coord.state._update_drive_queue_entry_local. See
            -- coord.drive_queue.format_intervention_reason for how this
            -- overrides the row's displayed reason while active. '' for
            -- every row predating this column.
            intervention_json TEXT NOT NULL DEFAULT '',
            -- #4496: `<repo>#<issue>@<sha>` naming the in-flight hard
            -- pre-req (or inferred overlap edge, #2247) this row's Work leg
            -- actually dispatched from, instead of the repo's base branch --
            -- see coord.drive_queue.QueueEntry.stacked_on. '' (unset) for
            -- every row predating this column and for every row that still
            -- dispatches from the base branch as usual (today's behaviour
            -- for every row, since nothing sets this column yet).
            stacked_on TEXT NOT NULL DEFAULT '',
            UNIQUE(repo_name, issue_number)
        );

        -- #1630: daemon's aggregated view of each agent's /health payload
        -- (H-1's check-registry results, when the agent reports them) plus
        -- the poll's own reachability verdict.  One row per machine, always
        -- overwritten in place (`ON CONFLICT ... DO UPDATE`,
        -- coord/state.py `save_machine_health`) — this is a live snapshot,
        -- not a history. `received_at` is THIS daemon's clock at poll time,
        -- not anything the agent claims, so staleness detection (an agent
        -- that stops reporting must read `unknown`, never "still green")
        -- can never be fooled by a stopped agent's stale self-reported
        -- timestamp. `health_json` is NULL for an unreachable machine or an
        -- agent too old to report a health block — advisory only, never
        -- consulted by dispatch/routing/merge-queue code (see
        -- tests/test_health_advisory_only.py).
        CREATE TABLE IF NOT EXISTS machine_health (
            machine_name TEXT PRIMARY KEY,
            state        TEXT    NOT NULL,
            reason       TEXT    NOT NULL DEFAULT '',
            latency_ms   REAL,
            health_json  TEXT,
            received_at  REAL    NOT NULL
        );

        -- #2048: per-assignment tracking state for the cheap per-turn
        -- liveness auditor (coord/liveness_auditor.py). One row per
        -- assignment ever audited; consecutive_blocked is the running
        -- streak of BLOCKED verdicts (reset to 0 by any continue/done),
        -- and `raised` flips to 1 the one time the streak first reaches
        -- the configured strike count, so a stall is reported once rather
        -- than on every subsequent poll while the worker stays blocked.
        -- Read/written ONLY by coord.notify.detect_liveness_stall and
        -- coord.state's accessors below — never by anything that also
        -- touches Assignment.status/review_state/test_state (the auditor
        -- is a tripwire, not a gate).
        CREATE TABLE IF NOT EXISTS liveness_audits (
            assignment_id       TEXT PRIMARY KEY,
            consecutive_blocked INTEGER NOT NULL DEFAULT 0,
            last_audit_at       REAL,
            last_verdict        TEXT,
            raised              INTEGER NOT NULL DEFAULT 0
        );

        -- #1982 (epic #836): the coord-side half of the portal sync bridge —
        -- see coord/portal_sync.py for the loop that reads/writes these three
        -- tables and docs/CUSTOMER_PORTAL.md ("The sync bridge") for why the
        -- bridge is outbound-only.
        --
        -- OWNERSHIP, which is the whole reason there are two tables and not
        -- one: the portal is the SOLE WRITER of customer-authored facts
        -- (intake text, sign-off verdicts, answers) and coord is the SOLE
        -- WRITER of engineer-authored facts (status, design rounds,
        -- questions).  `portal_events` below is a read-only MIRROR of the
        -- former — nothing in coord ever pushes a row of it back — and
        -- `portal_outbox` is the queue of the latter.  Nothing is co-written,
        -- so there is no merge problem and no split-brain.

        -- Inbound mirror: one row per event pulled from
        -- `GET /api/bridge/pull`, keyed on the portal's own stable event id
        -- so a replay from a stale cursor is a no-op (`INSERT OR IGNORE`,
        -- coord/portal_store.py `record_events`).  The cursor only advances
        -- AFTER the page's rows commit, so a crash mid-page replays the page
        -- rather than skipping it — a submission made while the daemon was
        -- down queues, it does not vanish.  `payload_json` is the raw event
        -- verbatim: this table is an inbox, and parsing an event into
        -- coord-side work is a separate (downstream) concern that must be
        -- able to re-read the original.  `handled_at` is NULL until
        -- something downstream consumes the event.
        CREATE TABLE IF NOT EXISTS portal_events (
            event_id      TEXT    PRIMARY KEY,
            submission_id TEXT    NOT NULL DEFAULT '',
            kind          TEXT    NOT NULL DEFAULT '',
            occurred_at   TEXT    NOT NULL DEFAULT '',
            payload_json  TEXT    NOT NULL DEFAULT '{}',
            received_at   REAL    NOT NULL,
            handled_at    REAL
        );

        -- Outbound queue: one row per coord-owned fact waiting to be pushed.
        --
        -- `seq` is a DENSE per-submission FIFO order and `revision` the
        -- monotonic counter the portal dedupes on (its `applyUpdate`
        -- watermark ignores anything at or below what it already stored, so
        -- re-pushing an unconfirmed row is safe).  Both are allocated at
        -- ENQUEUE time and never rewritten, which is what makes a retry
        -- idempotent rather than a second write at a new revision.
        --
        -- `announces` is the ordering safety belt and the reason this is a
        -- queue instead of a direct call.  A status like `awaiting-signoff`
        -- does not merely display — the portal EMAILS the customer "your
        -- design is ready, go look at it".  Pushing it before the design
        -- round it announces lands the customer on an empty screen (measured
        -- in production on 2026-08-14, dogfood #835).  status and
        -- design_round are separate coord-owned fields and the portal
        -- enforces no ordering between them because it cannot — both are
        -- ours.  So an announcing row names the `requires_kind` row that
        -- must be CONFIRMED applied first, and coord/portal_sync.py refuses
        -- to send it until that is true.  '' for a row that announces
        -- nothing.
        CREATE TABLE IF NOT EXISTS portal_outbox (
            id            __AUTOPK_DDL__,
            submission_id TEXT    NOT NULL,
            seq           INTEGER NOT NULL,
            revision      INTEGER NOT NULL,
            kind          TEXT    NOT NULL,
            fields_json   TEXT    NOT NULL DEFAULT '{}',
            announces     TEXT    NOT NULL DEFAULT '',
            requires_kind TEXT    NOT NULL DEFAULT '',
            state         TEXT    NOT NULL DEFAULT 'pending',
            reason        TEXT    NOT NULL DEFAULT '',
            attempts      INTEGER NOT NULL DEFAULT 0,
            enqueued_at   REAL    NOT NULL,
            sent_at       REAL,
            UNIQUE(submission_id, seq)
        );

        -- Per-submission bookkeeping: the revision/seq allocators, plus what
        -- coord has CONFIRMED the portal applied (not what it hoped to
        -- send).  `design_round` is the highest round number confirmed
        -- applied, which is exactly what the `awaiting-signoff` guard above
        -- consults.  `customer_json` is the mirrored, read-only customer
        -- half — written only from pulled events, never pushed back.
        CREATE TABLE IF NOT EXISTS portal_submissions (
            submission_id TEXT    PRIMARY KEY,
            last_revision INTEGER NOT NULL DEFAULT 0,
            last_seq      INTEGER NOT NULL DEFAULT 0,
            last_status   TEXT    NOT NULL DEFAULT '',
            design_round  INTEGER NOT NULL DEFAULT 0,
            open_question TEXT    NOT NULL DEFAULT '',
            preview_url   TEXT    NOT NULL DEFAULT '',
            customer_json TEXT    NOT NULL DEFAULT '{}',
            first_seen_at REAL    NOT NULL,
            updated_at    REAL    NOT NULL
        );

        -- Single-row cursor + liveness bookkeeping for the bridge (the
        -- CHECK pins it to one row so "which cursor?" can never be a
        -- question).  `pull_cursor` is opaque to coord — it is whatever the
        -- portal handed back — and is the replay point on daemon restart.
        --
        -- `verdict_watermark_at` / `verdict_watermark_rowid` (#2509 review
        -- fix): the verdict consumer's OWN read position into
        -- `portal_events`, independent of the shared `handled_at` column.
        -- `unhandled_events()`/`mark_event_handled()` are shared plumbing —
        -- this consumer only stamps `handled_at` for a `changes_requested`
        -- event it actually dispatched, leaving every other kind (a new
        -- submission, an `approved` verdict, a Q&A answer) NULL by design so
        -- a future consumer can still read it.  Scanning by `handled_at IS
        -- NULL` therefore re-returns that growing, never-marked backlog
        -- ahead of anything newer forever once it exceeds one page — a real
        -- `changes-requested` event behind it would never surface.  A
        -- private watermark sidesteps that: it advances past every event
        -- this consumer has looked at, acted on or not, so a pile of
        -- non-actionable events cannot block the ones behind it.
        -- `(received_at, event_id)` mirrors `unhandled_events`'s own
        -- tiebreaker ordering. `verdict_watermark_rowid` held a SQLite
        -- `rowid` before #2723 (Phase C slice 5/7 of #1948); Postgres has no
        -- `rowid`, so coord/portal_store.py now stores `portal_events`' own
        -- primary key (`event_id`, TEXT) here instead — column name kept
        -- as-is, a rename is a separate schema migration this slice did not
        -- take on.
        -- Both NULL until the first tick with this column runs (an empty
        -- `~/.coord/coord.db` or one predating this migration), read as
        -- `(0.0, "")` — before every real event's `received_at`/`event_id`.
        CREATE TABLE IF NOT EXISTS portal_sync_state (
            id                    INTEGER PRIMARY KEY CHECK (id = 1),
            pull_cursor           TEXT,
            last_pull_at          REAL,
            last_push_at          REAL,
            last_heartbeat_at     REAL,
            last_error            TEXT NOT NULL DEFAULT '',
            verdict_watermark_at    REAL,
            verdict_watermark_rowid TEXT,
            question_watermark_at    REAL,
            question_watermark_rowid TEXT,
            -- #2987: the relayed-answer CONFIRMATION consumer's own read
            -- position — same shape and same reason as
            -- `question_watermark_at`/`question_watermark_rowid` just above
            -- (a private watermark, independent of `handled_at`, so the
            -- never-marked backlog every OTHER event kind leaves behind
            -- cannot starve this consumer of a `relayed_answer.confirmed`
            -- event newer than it). See
            -- `coord.portal_sync._consume_relayed_answer_confirmations`.
            relayed_answer_watermark_at    REAL,
            relayed_answer_watermark_rowid TEXT,
            -- #3188: the preview-verdict consumer's own read position into
            -- `portal_events` -- same reason and same shape as
            -- `question_watermark_at`/`question_watermark_rowid` above (a
            -- private watermark, independent of `handled_at`, so the
            -- never-marked backlog every OTHER event kind leaves behind
            -- cannot starve this consumer of a `preview.approved`/
            -- `preview.changes_requested` event newer than it). See
            -- `coord.portal_sync._consume_preview_verdicts`.
            preview_verdict_watermark_at    REAL,
            preview_verdict_watermark_rowid TEXT
        );

        -- #2749 (IL-3, epic #2746): the running-context ledger — the record
        -- half of the four-layer store issue #2749's design section
        -- describes ("Ledger / Decisions / Narrative / Briefing"; not yet
        -- folded into `docs/CUSTOMER_PORTAL.md`). Three tables, one per
        -- durable layer (the fourth, Briefing, is
        -- rendered on demand from the other three — `coord portal ledger`
        -- — and owns no storage of its own).
        --
        -- `portal_ledger`: append-only, immutable, VERBATIM — everything
        -- coord observes without asking an agent: a question exactly as it
        -- was actually pushed, an answer exactly as it was actually
        -- received. Never edited after insert; a correction is a new row,
        -- not an UPDATE. `kind` is open-ended (only `question_pushed` /
        -- `question_answered` are written as of this migration —
        -- `coord.portal_store.mark_applied`'s `kind == "question"` branch
        -- and `coord.portal_sync._consume_questions` respectively) so a
        -- later consumer (a dispatch record, a verdict) can extend it
        -- without a schema change. `seq` is a dense per-submission sequence
        -- (mirrors `portal_outbox.seq`) so a ledger read is stably ordered
        -- without depending on `id`/`rowid`, which #2723 established is not
        -- portable. `question_revision` pairs an answer back to the
        -- `portal_outbox` row (by its `revision`) that asked it — NULL for
        -- a kind that isn't part of a Q&A pair. `source_event_id` is the
        -- originating `portal_events.event_id` for a row derived from a
        -- pulled event (`question_answered`) — NULL (not '') for a row
        -- that isn't, e.g. `question_pushed`, so `UNIQUE(submission_id,
        -- kind, source_event_id)` only actually dedupes the rows that need
        -- it: SQL's NULL != NULL means any number of NULL-source rows for
        -- the same submission/kind coexist freely, while a genuine replay
        -- of the same pulled event (a crash between this insert and
        -- `mark_event_handled`, #2749) is a harmless no-op via
        -- `INSERT OR IGNORE` against that same constraint. `payload_json`
        -- keeps the full observed record for anything the typed columns
        -- above don't capture.
        CREATE TABLE IF NOT EXISTS portal_ledger (
            id                __AUTOPK_DDL__,
            submission_id     TEXT    NOT NULL,
            seq               INTEGER NOT NULL,
            kind              TEXT    NOT NULL,
            question_revision INTEGER,
            text              TEXT    NOT NULL DEFAULT '',
            actor             TEXT    NOT NULL DEFAULT '',
            source_event_id   TEXT,
            payload_json      TEXT    NOT NULL DEFAULT '{}',
            recorded_at       REAL    NOT NULL,
            UNIQUE(submission_id, seq),
            UNIQUE(submission_id, kind, source_event_id)
        );

        -- `portal_decisions`: append-only ROWS with a mutable `state` —
        -- unlike the ledger above, a decision's `state` legitimately
        -- transitions in place (`proposed` -> `confirmed`, or ->
        -- `superseded` / `rejected`) via UPDATE; what never happens is a
        -- row being deleted or its `text` rewritten, so the history of
        -- what was ever proposed is never lost even once superseded or
        -- rejected. `reason` is required (enforced in
        -- `coord.portal_store`, not here) when `state = 'rejected'` — a
        -- rejection with no reason is exactly the "re-litigated in a later
        -- iteration" failure mode #2749 exists to close.
        -- `superseded_by_seq` names the replacement decision's own `seq`
        -- once this row is superseded; NULL otherwise. `actor` is who
        -- proposed/transitioned it (an agent session id, or an operator's
        -- username for a hand-run `coord portal decision`).
        CREATE TABLE IF NOT EXISTS portal_decisions (
            id                 __AUTOPK_DDL__,
            submission_id      TEXT    NOT NULL,
            seq                INTEGER NOT NULL,
            text               TEXT    NOT NULL,
            state              TEXT    NOT NULL DEFAULT 'proposed',
            reason             TEXT    NOT NULL DEFAULT '',
            superseded_by_seq  INTEGER,
            actor              TEXT    NOT NULL DEFAULT '',
            recorded_at        REAL    NOT NULL,
            updated_at         REAL    NOT NULL,
            UNIQUE(submission_id, seq)
        );

        -- `portal_narrative`: the regenerable, disposable layer — one row
        -- per submission, always OVERWRITTEN wholesale, never appended to
        -- and never read back as an input to its own next generation (that
        -- is the property that makes a wrong narrative merely regenerable
        -- rather than, like a bad ledger row, unrecoverable). No history is
        -- kept on purpose.
        CREATE TABLE IF NOT EXISTS portal_narrative (
            submission_id TEXT    PRIMARY KEY,
            text          TEXT    NOT NULL DEFAULT '',
            actor         TEXT    NOT NULL DEFAULT '',
            recorded_at   REAL    NOT NULL
        );

        -- #3113: atomic review-dispatch claim. `dispatch_review`'s dedupe used
        -- to be a read of an in-memory `Board` snapshot (`has_active_followup`)
        -- followed, much later, by the actual dispatch — a classic
        -- check-then-act gap. Two coordinator passes racing each other (the
        -- vimcode#804 incident: two reviews dispatched 3 seconds apart, both
        -- to the same machine, for $4.41 combined) each read "no review in
        -- flight" from their own snapshot and both dispatched. One row per
        -- `of_assignment_id` (the completed WORK assignment being reviewed) —
        -- `coord.state.claim_review_dispatch` does a conditional
        -- `INSERT ... OR IGNORE` and checks `rowcount` to learn atomically
        -- whether THIS call is the one that gets to dispatch; the loser
        -- refuses instead of also spending a metered review. Released
        -- (`coord.state.release_review_dispatch_claim`) the moment the
        -- review's own assignment row leaves the active state (done/failed/
        -- advisory — see `coord.issue_store._update_local_state`), mirroring
        -- exactly what made `has_active_followup` stop treating it as "in
        -- flight" before this table existed, so a legitimate later re-review
        -- of the same work assignment (the `coord review <id>` escape hatch)
        -- is never permanently stranded.
        CREATE TABLE IF NOT EXISTS review_claims (
            of_assignment_id TEXT    PRIMARY KEY,
            claimed_at       REAL    NOT NULL
        );

        -- #3333: atomic Test-stage fan-out dispatch claim — mirrors #3113's
        -- `review_claims` above but keyed on `(work_assignment_id,
        -- capability_partition)` rather than one id alone, because a fan-out
        -- legitimately dispatches several legs for ONE parent (one per
        -- capability partition, #3182) — never two for the SAME partition.
        -- `coord.state.claim_smoke_dispatch` does the same conditional
        -- `INSERT ... OR IGNORE` + `rowcount` check `claim_review_dispatch`
        -- does; the loser of the race skips dispatching that partition
        -- entirely THIS tick instead of also spending a metered Test-stage
        -- leg. This is the DB-level fix for the quadraui#952 incident:
        -- `coord-notify.timer` and `coord-drive-queue.timer` ticks 8 seconds
        -- apart both dispatched the same `[smoke:macos]` partition to a
        -- `max_workers=1` host, and the SECOND leg silently overwrote the
        -- `[[smoke-fanout:...]]` manifest entry the FIRST leg had just
        -- written — an operator who then `coord stop`ped the leg the
        -- corrupted manifest pointed at watched a still-passing work row get
        -- recorded as a Test FAILURE. Released the moment the claimed leg's
        -- own assignment row reaches a terminal status
        -- (`coord.state.release_smoke_claim_if_row_is_smoke_leg`, called
        -- from the same two terminal-write chokepoints
        -- `release_review_claim_if_row_is_review` already is) so a
        -- legitimate retry of the same partition (an environmental death, or
        -- an operator `coord stop`) is never permanently stranded.
        CREATE TABLE IF NOT EXISTS smoke_claims (
            work_assignment_id   TEXT    NOT NULL,
            capability_partition TEXT    NOT NULL,
            claimed_at           REAL    NOT NULL,
            PRIMARY KEY (work_assignment_id, capability_partition)
        );

        -- #2468: atomic review-POSTING claim — a sibling to `review_claims`
        -- above, but for the act of posting a review's findings to GitHub
        -- rather than dispatching the review worker. `_try_parse_and_post_
        -- review` (the live completion path, in `coord.notify`) and
        -- `post_orphaned_review_findings` (the orphan sweep, same module)
        -- both query "done review assignments with `review_posted_at IS
        -- NULL`" as their candidate set and only set `review_posted_at`
        -- AFTER the GitHub post succeeds — a classic check-then-act gap.
        -- Two coordinator passes racing each other (the #2468 incident: the
        -- identical "Review Complete" comment posted twice, 4 seconds apart,
        -- on #2288's round-4 review) each saw `review_posted_at IS NULL`
        -- and both posted. `coord.state.claim_review_post` does a
        -- conditional `INSERT ... OR IGNORE` keyed on `assignment_id` and
        -- checks `rowcount` to learn atomically whether THIS call gets to
        -- post; the loser skips instead of also posting a duplicate
        -- comment. Released (`coord.state.release_review_post_claim`) only
        -- when the post attempt itself fails, so a transient GitHub/`gh`
        -- failure doesn't permanently strand the row unposted — a
        -- successful post never releases the claim, which is harmless
        -- because `review_posted_at` being set already excludes the row
        -- from both callers' candidate queries from then on.
        CREATE TABLE IF NOT EXISTS review_post_claims (
            assignment_id TEXT    PRIMARY KEY,
            claimed_at    REAL    NOT NULL
        );

        -- #4077: atomic needs-decomposition split-FILING claim — a sibling
        -- to `review_post_claims` above, keyed on the work assignment id a
        -- `needs_decomposition` work leg ended under, for the act of
        -- filing that leg's proposed split (an epic + child issues) rather
        -- than posting a review. `coord.notify._capture_needs_decomposition_
        -- split` is reachable twice for the SAME assignment — the observed
        -- incident (quadraui#2905) was the identical `needs_decomposition`
        -- event comment posted twice, 7 seconds apart, by two overlapping
        -- coordinator passes, each of which read the original issue as
        -- still open and both filed a full split (two trackers, two full
        -- sets of children, all queued) before either attempt had closed
        -- it. `coord.state.claim_needs_decomposition_split` does the same
        -- conditional `INSERT ... OR IGNORE` + `rowcount` check
        -- `claim_review_post` already does; the loser of THIS claim skips
        -- calling the filer at all instead of also spending a duplicate
        -- tracker + child-issue set. `epic_number` is set by
        -- `coord.state.record_needs_decomposition_split_epic` once the
        -- winner's filing succeeds, so a loser that queries the row (via
        -- the same claim call) learns which epic already exists rather
        -- than just "someone else has this". Released
        -- (`coord.state.release_needs_decomposition_split_claim`) only
        -- when the claimed attempt filed nothing (no split block, an
        -- unverifiable proposal, or the filer itself raised), so a
        -- legitimate retry for the same assignment id is never
        -- permanently stranded — a successful filing never releases the
        -- claim, which is correct (not just harmless): there is nothing
        -- left to retry once `epic_number` is set.
        CREATE TABLE IF NOT EXISTS needs_decomposition_split_claims (
            assignment_id TEXT    PRIMARY KEY,
            claimed_at    REAL    NOT NULL,
            epic_number   INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_assignments_status ON assignments(status);
        CREATE INDEX IF NOT EXISTS idx_assignments_machine ON assignments(machine_name);
        -- #3470: the `issue-cost` report's full-history scan groups every
        -- leg by (repo_name, issue_number) and orders by dispatched_at —
        -- see coord.reports._default_issue_cost_source /
        -- coord.usage_rollup.rollup's IssueKey grouping. `assignments_archive`
        -- gets the same two indexes via `_migrate_archive_indexes` below,
        -- since that table is created dynamically by `coord housekeeping`
        -- (coord.housekeeping._ensure_archive_mirror) rather than by this
        -- script, and may not exist yet on a fresh database.
        CREATE INDEX IF NOT EXISTS idx_assignments_repo_issue
            ON assignments(repo_name, issue_number);
        CREATE INDEX IF NOT EXISTS idx_assignments_dispatched_at
            ON assignments(dispatched_at);
        CREATE INDEX IF NOT EXISTS idx_merge_queue_state ON merge_queue(state);
        -- #3992: backs `save_queue`'s `sql.upsert(..., conflict_columns=
        -- ["assignment_id"])` — `ON CONFLICT (assignment_id)` needs a real
        -- UNIQUE constraint to target. `_dedupe_merge_queue_assignment_ids`
        -- runs ahead of this in `_ensure_schema` so an upgrading database
        -- already carrying a duplicate `assignment_id` doesn't fail this
        -- statement outright.
        CREATE UNIQUE INDEX IF NOT EXISTS idx_merge_queue_assignment_id
            ON merge_queue(assignment_id);
        CREATE INDEX IF NOT EXISTS idx_issue_context_issue
            ON issue_context(repo_name, issue_number);
        CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON audit_log(ts);
        CREATE INDEX IF NOT EXISTS idx_audit_log_assignment ON audit_log(assignment_id);
        CREATE INDEX IF NOT EXISTS idx_issue_comments_issue
            ON issue_comments(repo_name, issue_number);
        CREATE INDEX IF NOT EXISTS idx_drive_escalations_issue
            ON drive_escalations(repo_name, issue_number);
        -- #3889: `coord.state.board_doctor_decisions`' hot read is "entries
        -- at/after a `--since` cutoff" and `coord.state.prune_board_doctor_
        -- log`'s is "entries before the retention cutoff" — both scan on
        -- `recorded_at_ts` alone. The `(queue, key)` index backs
        -- `coord.state.pending_board_doctor_outcomes`'/`evaluate_board_
        -- doctor_outcome`'s per-row lookups.
        CREATE INDEX IF NOT EXISTS idx_board_doctor_log_ts
            ON board_doctor_log(recorded_at_ts);
        CREATE INDEX IF NOT EXISTS idx_board_doctor_log_key
            ON board_doctor_log(queue, key);
        CREATE INDEX IF NOT EXISTS idx_drive_queue_state
            ON drive_queue(state, position);
        -- #1982: the push loop's hot read is "pending rows, oldest first,
        -- grouped by submission" — see coord.portal_store.pending_outbox.
        CREATE INDEX IF NOT EXISTS idx_portal_outbox_pending
            ON portal_outbox(state, submission_id, seq);
        CREATE INDEX IF NOT EXISTS idx_portal_events_submission
            ON portal_events(submission_id);
        -- #2749: `coord portal ledger`'s hot read is "every row for one
        -- submission, in seq order" — see coord.portal_store.ledger_for_submission
        -- / decisions_for_submission.
        CREATE INDEX IF NOT EXISTS idx_portal_ledger_submission
            ON portal_ledger(submission_id, seq);
        CREATE INDEX IF NOT EXISTS idx_portal_decisions_submission
            ON portal_decisions(submission_id, seq);
        -- #4199: `coord.state.load_tranche_rows_for_issue`'s hot read is
        -- "every tranche row for one parent issue".
        CREATE INDEX IF NOT EXISTS idx_tranche_rows_issue
            ON tranche_rows(repo_name, issue_number);
        CREATE INDEX IF NOT EXISTS idx_tranche_children_row
            ON tranche_children(tranche_row_id);
        -- #4243 part 7: `coord.state.load_ride_along_for_anchor`'s hot read
        -- is "every member row for one anchor".
        CREATE INDEX IF NOT EXISTS idx_ride_along_members_anchor
            ON ride_along_members(anchor_repo, anchor_issue);
"""


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create all tables and indexes if they don't already exist.

    ``_SCHEMA_SQL``'s 8 auto-incrementing primary key columns are written
    as the dialect-neutral sentinel ``__AUTOPK_DDL__`` rather than literal
    ``INTEGER PRIMARY KEY AUTOINCREMENT`` text (#2724) -- the actual DDL
    fragment for *conn*'s dialect comes from
    :func:`coord.sql.autoincrement_pk_ddl`, so this module names no
    backend-specific schema syntax itself.
    """
    _fix_schema_version_table(conn)
    _dedupe_merge_queue_assignment_ids(conn)
    dialect = sql.detect_dialect(conn)
    pk_ddl = sql.autoincrement_pk_ddl(dialect)
    schema_sql = _SCHEMA_SQL.replace("__AUTOPK_DDL__", pk_ddl)
    sql.executescript(conn, schema_sql)
    conn.commit()
    # Column-level migrations for existing databases.  SQLite does not support
    # "ADD COLUMN IF NOT EXISTS", so we catch OperationalError instead.
    _migrate_add_columns(conn)
    _set_schema_version(conn, _DB_SCHEMA_VERSION)


# #2709: module-level (not a local inside _migrate_add_columns below) so
# tests/test_db.py's TestMigrateAddColumnsVersionGuard can inspect its
# length without executing any SQL. `len(_MIGRATE_ADD_COLUMNS)` is pinned
# there alongside `_DB_SCHEMA_VERSION` — appending an entry here changes
# the pinned count and fails that test red, forcing this list and the
# version bump above to be edited in the same commit. See that test's
# docstring, and the _DB_SCHEMA_VERSION comment above, for why a plain
# code comment already failed to stop this three times (#2604, #2589,
# #2687).
_MIGRATE_ADD_COLUMNS: list[str] = [
    "ALTER TABLE assignments ADD COLUMN review_iteration INTEGER DEFAULT 0",
    "ALTER TABLE assignments ADD COLUMN review_posted_at REAL",
    # #200: human-driven Test gate between Work and Review.
    "ALTER TABLE assignments ADD COLUMN test_state TEXT",
    "ALTER TABLE assignments ADD COLUMN test_reason TEXT",
    # #253: persisted adversarial-review verdict so the merge gate can
    # check approval without re-parsing logs after restart.
    "ALTER TABLE assignments ADD COLUMN review_verdict TEXT",
    # #208: worker cost captured from the final stream-json result event.
    "ALTER TABLE assignments ADD COLUMN cost_usd REAL",
    # #252: worker-emitted smoke-test list (JSON array of strings;
    # NULL = not emitted, '[]' = explicit "(none — internal)").
    "ALTER TABLE assignments ADD COLUMN smoke_tests TEXT",
    # #bounce: cached review-findings body (markdown text) so coord
    # bounce + the upcoming per-stage display don't have to re-fetch
    # the review log from the agent.  Populated by notify.py when
    # the review is first parsed.  NULL = not yet parsed; populated
    # = full findings.body text.
    "ALTER TABLE assignments ADD COLUMN review_findings TEXT",
    # #315: claude session ID captured from the worker's `system.init`
    # event.  Set by notify.py after the agent reports completion.  Used
    # by `coord chat-continue` to pass `--resume <id>` to the next
    # worker so it loads the prior conversation and continues it.
    "ALTER TABLE assignments ADD COLUMN claude_session_id TEXT",
    # #342 Phase A: AI-generated smoke test plan (JSON-encoded).
    # NULL = not yet generated.  Set by `coord test-plan` and read back
    # by the CLI (cache hit) and eventually by the TUI (Phase B).
    "ALTER TABLE assignments ADD COLUMN test_plan TEXT",
    # #349 Phase B: branch HEAD SHA at the time `coord test-plan` last ran.
    # Used by the TUI to detect staleness: if the branch has advanced
    # since the plan was generated, it re-runs `coord test-plan --refresh`
    # automatically.  NULL = plan not yet generated, or generated without
    # branch tracking (legacy).  Always reset to NULL when set_test_plan
    # is called with branch_head=None so no stale SHA persists.
    "ALTER TABLE assignments ADD COLUMN test_plan_branch_head TEXT",
    # #406 Phase A: milestone columns on the issues table.
    # milestone_number is the GitHub milestone number (integer id); NULL for
    # unassigned.  milestone_title is the human-readable name (e.g. "v0.5");
    # NULL when no milestone is assigned.  Idempotent — SQLite raises
    # OperationalError when the column already exists, which is swallowed
    # below.
    "ALTER TABLE issues ADD COLUMN milestone_number INTEGER",
    "ALTER TABLE issues ADD COLUMN milestone_title TEXT",
    # #324: resolved provider name recorded at dispatch time so the TUI
    # can surface it in the assignment detail panel (#327).  NULL for rows
    # dispatched before #324 landed; the TUI shows "claude" as the
    # implicit default when the column is NULL.
    "ALTER TABLE assignments ADD COLUMN provider_name TEXT",
    # #546: token counts for automated (claude -p) assignments, parsed from
    # the final stream-json result event alongside cost_usd.  All default
    # 0 so the TUI can sum them without NULLs.  Interactive (Max/OAuth)
    # sessions do not bill per-token; those rows stay at 0 and the TUI
    # labels them "Max (subscription)" rather than showing a dollar figure.
    "ALTER TABLE assignments ADD COLUMN input_tokens INTEGER DEFAULT 0",
    "ALTER TABLE assignments ADD COLUMN output_tokens INTEGER DEFAULT 0",
    "ALTER TABLE assignments ADD COLUMN cache_creation_tokens INTEGER DEFAULT 0",
    "ALTER TABLE assignments ADD COLUMN cache_read_tokens INTEGER DEFAULT 0",
    # #546: track whether an assignment ran as a human-attended interactive
    # session (Max/Pro subscription).  Used by the TUI to show
    # "Max (subscription)" accurately without misidentifying old automated
    # rows that also lack cost_usd + token data.
    "ALTER TABLE assignments ADD COLUMN is_interactive INTEGER DEFAULT 0",
    # #618: short human-readable reason for a launch failure (e.g.
    # "branch already checked out at ~/.coord/worktrees/<old-aid>").
    # Written by the CLI immediately when an interactive session can't
    # start so the TUI can explain the red box without any log file.
    # NULL for assignments that launched successfully.
    "ALTER TABLE assignments ADD COLUMN failure_reason TEXT",
    # #776 (Merge Queue v2-A): track when an entry was added to the queue
    # so the merge plan can display age and sort stably.  NULL for entries
    # created before this migration ran.
    "ALTER TABLE merge_queue ADD COLUMN enqueued_at REAL",
    # #821: commit-bound review gate — SHA of the branch HEAD at the time
    # the review assignment ran.  When both this column and the merge-queue
    # entry's branch_head_sha are populated and differ, `has_approved_review`
    # treats the approval as stale (new commits since the review → re-review
    # required).  NULL for rows predating this feature.
    "ALTER TABLE assignments ADD COLUMN review_head_sha TEXT",
    # #944: the Acceptance-gate verdict (oracle loop, docs/ORACLE_LOOP.md)
    # — set by `coord acceptance record --issue N --sha <sha>`, the
    # coordinator's external re-run of the sealed suite against the
    # pushed SHA. NULL until a record has run. acceptance_reason carries
    # a short failing-test summary (mirrors test_reason); acceptance_sha
    # is the exact commit the verdict was recorded against, so staleness
    # (new commits since the last record) is detectable the same way
    # review_head_sha detects a stale review approval.
    "ALTER TABLE assignments ADD COLUMN acceptance_state TEXT",
    "ALTER TABLE assignments ADD COLUMN acceptance_reason TEXT",
    "ALTER TABLE assignments ADD COLUMN acceptance_sha TEXT",
    # #932: per-test counts alongside acceptance_state, so the Acceptance
    # box can render "3/7 acceptance green" instead of a bare verdict.
    "ALTER TABLE assignments ADD COLUMN acceptance_total INTEGER",
    "ALTER TABLE assignments ADD COLUMN acceptance_passed INTEGER",
    # #874: persist the worker's ### Summary prose block so the TUI's
    # Summary tab has a durable, board-sourced field.  NULL when the
    # worker emitted no summary (best-effort; never blocks completion).
    "ALTER TABLE assignments ADD COLUMN completion_summary TEXT",
    # #886 Phase 2: structured Milestone Outcome Audit verdict. Written by
    # issue_store._persist_audit_result for type="audit" assignments only
    # (the epic's issue_number doubles as the audit's issue_number — see
    # #885's _dispatch_audit_of). audit_goals_json is a JSON array of
    # {goal, metric_before, metric_after, verdict (met|partial|gap),
    # evidence} — kept as a raw JSON string on the wire, same convention
    # as review_findings above. audit_run_number increments once per
    # `--audit-of <epic>` run against the same (repo_name, issue_number)
    # so later runs can diff against earlier ones. NULL for every row
    # predating this feature and for non-audit assignment types.
    "ALTER TABLE assignments ADD COLUMN audit_goals_json TEXT",
    "ALTER TABLE assignments ADD COLUMN audit_bottom_line TEXT",
    "ALTER TABLE assignments ADD COLUMN audit_run_number INTEGER",
    # #1077: the originating assignment's `type` (e.g. "work",
    # "mock-author"), so the merge processor can tell whether merging
    # this entry's PR should deterministically close `issue_number` —
    # see coord.models.CLOSES_ISSUE_TYPES. Existing rows default to
    # 'work', preserving the prior always-close behavior for entries
    # enqueued before this column existed.
    "ALTER TABLE merge_queue ADD COLUMN assignment_type TEXT DEFAULT 'work'",
    # #1084: for type="test-author" JIT-mode assignments, the work-order
    # member issue this dispatch is extending the acceptance suite for —
    # see coord.models.Assignment.for_issue_number. NULL for milestone-
    # mode (Gate A) authoring, every other assignment type, and rows
    # predating this column.
    "ALTER TABLE assignments ADD COLUMN for_issue_number INTEGER",
    # #1213: snapshot of the originating assignment's resolved
    # required_gates (JSON array; NULL/'[]' = no per-issue override —
    # callers fall back to config.pipeline.default_gates), captured at
    # enqueue time so the review/smoke merge gates are commit-bound
    # rather than re-resolved from the live board at merge time. NULL
    # for rows predating this column, which fall back the same way.
    "ALTER TABLE merge_queue ADD COLUMN required_gates TEXT",
    # #1456: audit trail for a coordinator override of a reviewer's verdict
    # (the #476 approve-with-nits gate).  `review_verdict_original` holds
    # the reviewer's own verdict and `review_verdict_override_reason` the
    # parsed counts that justified the override; `review_verdict` keeps the
    # effective value the merge gate reads.  NULL for every row where the
    # coordinator never overrode anything, and for rows predating this
    # column — see coord.models.Assignment.review_verdict_original.
    "ALTER TABLE assignments ADD COLUMN review_verdict_original TEXT",
    "ALTER TABLE assignments ADD COLUMN review_verdict_override_reason TEXT",
    # #1475: content-addressed fingerprint of the diff a review approved
    # (`git patch-id --stable`), captured alongside `review_head_sha`. A
    # rebase that changes no content produces the same patch-id even
    # though the branch's HEAD SHA moved, so `has_approved_review` can
    # carry the approval forward instead of re-blocking on the #821 SHA
    # check. NULL for rows predating this column or where the patch-id
    # could not be computed — those fall back to today's SHA-only
    # staleness behaviour (fail closed).
    "ALTER TABLE assignments ADD COLUMN review_patch_id TEXT",
    # #1479: Test-gate staleness anchor, captured (best-effort) alongside
    # a terminal test_state write in
    # `coord.state._record_test_verdict_local`. `test_head_sha` /
    # `test_patch_id` mirror `review_head_sha` / `review_patch_id`
    # (#821/#1475) for the branch's own content; `test_base_sha` is the
    # NEW piece — the target/merge branch's HEAD SHA at test time, so
    # `coord.merge_queue.has_smoke_verdict` can detect a base that moved
    # out from under an otherwise content-identical branch (a rebase can
    # break tests without changing the branch's own diff). NULL for rows
    # predating this column or where the anchor couldn't be computed —
    # those fall back to today's no-staleness-check behavior (fail open).
    "ALTER TABLE assignments ADD COLUMN test_head_sha TEXT",
    "ALTER TABLE assignments ADD COLUMN test_patch_id TEXT",
    "ALTER TABLE assignments ADD COLUMN test_base_sha TEXT",
    # #1476: audit trail for a SCOPED re-review — dispatched when a
    # conflict-fix rebase changed content under an already-approved
    # review (patch-id mismatch) but no other work/fix commit
    # intervened. `review_scoped` marks the review row as scoped (vs. a
    # full re-review of the whole PR); `review_scope_base_sha` records
    # the prior review's `review_head_sha` — the commit the resolution
    # delta was computed from — so a later audit can distinguish
    # "reviewed the 15-line resolution" from "reviewed the whole PR".
    # 0/NULL for every row predating this column and for ordinary
    # (non-scoped) reviews.
    "ALTER TABLE assignments ADD COLUMN review_scoped INTEGER DEFAULT 0",
    "ALTER TABLE assignments ADD COLUMN review_scope_base_sha TEXT",
    # #1499: durable provenance — `f"drive:{repo}#{issue}"` when this
    # assignment was dispatched by `coord drive` (via `coord assign
    # --driven-by`), NULL for a hand `coord assign` and for every row
    # predating this column. This is the piece that survives the
    # driver process exiting — see coord.models.Assignment.driven_by.
    "ALTER TABLE assignments ADD COLUMN driven_by TEXT",
    # #1629 (H-2): the toolchain string that produced a Test-gate
    # verdict — e.g. "rustc 1.95.0" or "python 3.12.4, node 20.11.0" —
    # captured (best-effort) alongside `test_state` in
    # `coord.state._record_test_verdict_local`. Annotation only: nothing
    # reads this to gate dispatch/review/merge (see
    # coord.health.checks.toolchain's fleet_toolchain_skew, which is the
    # thing that actually judges skew). NULL for every row predating
    # this column and for any verdict recorded without a resolvable
    # toolchain — a historical/unknown value, never treated as a mismatch.
    "ALTER TABLE assignments ADD COLUMN test_toolchain TEXT",
    # #1757 (deploy gates): mark a queue entry so that when it completes,
    # the tick STOPS launching and waits for a human deploy step —
    # `merged != live` is this repo's most-repeated operational lesson and
    # a queue that models merge but not deploy sequences work straight into
    # it, unattended.  DQ-1 shipped before this, so an existing
    # ~/.coord/coord.db is upgraded in place here (the same columns are in
    # `_ensure_schema`'s CREATE for fresh databases; the duplicate-column
    # OperationalError is swallowed below).
    #
    #   hold_after   0/1 — this entry ends with a deploy gate
    #   hold_reason  shown to the operator when the gate fires
    #   resume_when  optional probe command; '' = manual resume only
    #   hold_state   ''|armed|fired|released (coord/drive_queue.py)
    #   hold_probes  consecutive failed `resume_when` runs since the gate
    #                fired — a TYPED count, so the alert's rising attempt
    #                number never has to be parsed back out of prose
    #                (#1523 §2: typed state, never CLI prose).
    "ALTER TABLE drive_queue ADD COLUMN hold_after INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE drive_queue ADD COLUMN hold_reason TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE drive_queue ADD COLUMN resume_when TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE drive_queue ADD COLUMN hold_state TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE drive_queue ADD COLUMN hold_probes INTEGER NOT NULL DEFAULT 0",
    # #1870: the short hostname of the machine that actually launched this
    # entry's `coord drive --tmux` — see the CREATE TABLE comment above.
    # '' for every row written before this migration; `_reconcile_running`
    # treats that exactly like "launched here" (today's behaviour).
    "ALTER TABLE drive_queue ADD COLUMN launch_host TEXT NOT NULL DEFAULT ''",
    # #1892: count of automatic `CiStore.rerun_for_pr` calls `merge_queue
    # .process()` has issued for this entry's current verdictless-CI-
    # failure streak — see `coord.merge_queue.MAX_CI_INFRA_RERUNS` and
    # `QueuedMerge.ci_infra_reruns`'s docstring. 0 for every row
    # predating this column (no auto-reruns spent yet), same as the
    # column's own default for freshly-enqueued entries.
    "ALTER TABLE merge_queue ADD COLUMN ci_infra_reruns INTEGER NOT NULL DEFAULT 0",
    # #2197: the CI-staleness auto-rerun's OWN counter — see
    # `coord.merge_queue.MAX_CI_STALE_RERUNS` and
    # `QueuedMerge.ci_stale_reruns`'s docstring for why it is kept
    # separate from `ci_infra_reruns` rather than sharing it. 0 for
    # every row predating this column, same as a freshly-enqueued entry.
    "ALTER TABLE merge_queue ADD COLUMN ci_stale_reruns INTEGER NOT NULL DEFAULT 0",
    # #1956: verdict provenance — WHO recorded `review_verdict` and HOW
    # (see coord.models.Assignment.verdict_source for the three values
    # and why conflating them was the second half of #1956). NULL for
    # every row predating this column and for the common case (the
    # reviewer's own log was parsed) — callers treat NULL identically to
    # "agent".
    "ALTER TABLE assignments ADD COLUMN verdict_source TEXT",
    "ALTER TABLE assignments ADD COLUMN verdict_source_reason TEXT",
    # #2133: see the CREATE TABLE comment above — capture time of
    # `drive_queue.last_reason`, so a `blocked` entry's displayed reason
    # carries its age instead of rendering a stale snapshot as current
    # state. NULL for every row predating this migration.
    "ALTER TABLE drive_queue ADD COLUMN reason_at REAL",
    # #2186: deploy-gate SCOPE — see the CREATE TABLE comment above and
    # coord/drive_queue.py's HOLD_SCOPE_ENTRY/HOLD_SCOPE_FLEET. Every row
    # predating this migration (and every armed-but-not-yet-fired gate)
    # defaults to 'entry', the narrower reading — a fired gate on such a
    # row holds only its own dependents rather than the whole queue, which
    # is the #2186 fix itself, not just a schema detail.
    "ALTER TABLE drive_queue ADD COLUMN hold_scope TEXT NOT NULL DEFAULT 'entry'",
    # #2230: see the CREATE TABLE comment above — count of times the
    # blocked-reconciliation sweep has auto-resumed a row from 'blocked'.
    # 0 for every row predating this migration, same as the column's own
    # default for a freshly-enqueued entry.
    "ALTER TABLE drive_queue ADD COLUMN resumes INTEGER NOT NULL DEFAULT 0",
    # #2252: the flake-recheck auto-rerun's OWN counter/pending-state —
    # see `coord.merge_queue.MAX_CI_FLAKY_RERUNS` and
    # `QueuedMerge.ci_flaky_reruns`/`ci_flaky_pending`'s docstrings for
    # why they're kept separate from `ci_infra_reruns`/`ci_stale_reruns`
    # above rather than sharing either. 0/'' for every row predating
    # this migration — no flake re-run ever spent/pending — same as the
    # columns' own defaults for a freshly-enqueued entry.
    "ALTER TABLE merge_queue ADD COLUMN ci_flaky_reruns INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE merge_queue ADD COLUMN ci_flaky_pending TEXT NOT NULL DEFAULT ''",
    # #2273 (post-review): see the CREATE TABLE comment above — a
    # backoff-window anchor the deferral's own per-tick status write
    # never touches, fixing the "moving target" bug where re-stamping
    # `reason_at` every backing-off tick reset the very clock it fed.
    # NULL for every row predating this migration, same as the column's
    # own default and identical in effect to `attempts <= 0` (no backoff
    # window active).
    "ALTER TABLE drive_queue ADD COLUMN retry_backoff_at REAL",
    # #2316: the worker's own terminal `stop_reason` (e.g. `"end_turn"`,
    # opencode's `"length"`, claude's `"max_tokens"`) — see
    # `coord.agent.AgentServer._reap`'s `/status` `completed` entry
    # (already sent by every agent build) and `coord.reconcile._capture_
    # stop_reason_best_effort`, which persists it here for EVERY terminal
    # assignment, not just failed ones. Previously this value reached the
    # agent's own `/status` response and nothing else — `coord gates`,
    # `coord status` and the dashboard had no column to read it from and
    # a truncated (`stop_reason == "length"`/`"max_tokens"`), 0-commit
    # run was recorded `advisory` with no trace of WHY. NULL for every
    # row predating this migration and for a non-stream-json / PTY
    # worker whose log carries no such field.
    "ALTER TABLE assignments ADD COLUMN stop_reason TEXT",
    # #2347: count of automatic checks `merge_queue.process()` has made
    # against this entry's CURRENT streak of bare check-list FETCH
    # failures (GitHub unreachable, not a real CI verdict) — see
    # `coord.merge_queue.MAX_CI_UNREADABLE_RERUNS` and
    # `QueuedMerge.ci_unreadable_reruns`'s docstring. 0 for every row
    # predating this column, same as the column's own default for a
    # freshly-enqueued entry.
    "ALTER TABLE merge_queue ADD COLUMN ci_unreadable_reruns INTEGER NOT NULL DEFAULT 0",
    # #2359: the preview-approval gate's coord-owned preview URL, mirroring
    # `design_round` — the highest-confirmed preview build's URL, written
    # only by `coord.portal_store.mark_applied`'s `kind == "preview"`
    # branch. '' for every row predating this migration and for a
    # submission with no preview queued yet, same as `open_question`'s
    # own default.
    "ALTER TABLE portal_submissions ADD COLUMN preview_url TEXT NOT NULL DEFAULT ''",
    # #2417: the CALLING assignment's id when this row was dispatched by
    # a `coord` subcommand run from INSIDE another worker's own turn
    # (e.g. `coord acceptance author`/`coord fix` shelled out to from a
    # `type="work"` session's own bash tool) rather than typed by a
    # human — see `coord.models.Assignment.dispatched_by_assignment_id`.
    # NULL for a hand dispatch, a coordinator/brain-proposed dispatch,
    # and every row predating this column.
    "ALTER TABLE assignments ADD COLUMN dispatched_by_assignment_id TEXT",
    # #2510: count of `coord.ci_fix.dispatch_ci_fix` fix-worker dispatches
    # issued for this entry's CURRENT confirmed (non-infra, non-first-
    # flake) `checks_failed` streak — see `QueuedMerge.ci_fix_dispatches`'s
    # docstring and `coord.ci_fix.MAX_CI_FIX_DISPATCHES`. 0 for every row
    # predating this migration, same as the column's own default for a
    # freshly-enqueued entry.
    "ALTER TABLE merge_queue ADD COLUMN ci_fix_dispatches INTEGER NOT NULL DEFAULT 0",
    # #3011: durable snapshot of `QueuedMerge.branch_head_sha` taken at the
    # moment `coord.ci_fix.dispatch_ci_fix` last dispatched a fix worker —
    # unlike `branch_head_sha` itself (recomputed from GitHub every tick,
    # never persisted), this survives to the NEXT tick so
    # `coord.ci_fix.dispatch_was_noop` can tell whether that leg actually
    # moved the branch. '' for every row predating this migration and for
    # an entry with no ci-fix dispatch currently unaccounted-for.
    "ALTER TABLE merge_queue ADD COLUMN ci_fix_head_sha TEXT NOT NULL DEFAULT ''",
    # #3011: count of CONSECUTIVE ci-fix legs that completed with the branch
    # HEAD unchanged (a worker correctly declined and pushed no commit) —
    # kept separate from `ci_fix_dispatches` so a no-op leg can be refunded
    # (doesn't count toward `MAX_CI_FIX_DISPATCHES`) while still bounding
    # how many times that can happen before escalating to HUMAN_REQUIRED
    # with a distinct "not attributable to this branch" reason — see
    # `coord.ci_fix.MAX_CI_FIX_NOOP_STREAK`. 0 for every row predating this
    # migration and for an entry that has never had a no-op ci-fix leg.
    "ALTER TABLE merge_queue ADD COLUMN ci_fix_noop_streak INTEGER NOT NULL DEFAULT 0",
    # #2509 review fix: the verdict consumer's own read position into
    # `portal_events` — see the CREATE TABLE comment above for why it
    # cannot reuse the shared `handled_at` column. NULL (read as
    # `(0.0, "")`, before every real event) for every database predating
    # this migration, which replays the full existing inbox exactly once
    # on upgrade — safe: re-scanning a non-actionable event is a no-op,
    # and `_consume_verdicts` skips (never re-dispatches) any event
    # whose `handled_at` is already set, so an already-consumed
    # `changes_requested` event from before this migration is walked
    # past, not re-sent — see `coord.portal_sync._consume_verdicts`.
    # `verdict_watermark_rowid` is TEXT (not INTEGER) despite the name:
    # #2723 (Phase C slice 5/7 of #1948) repointed it at
    # `portal_events.event_id`, a TEXT primary key that is frequently
    # non-numeric (`_synthetic_event_id` mints `sha256:<hash>` ids) — an
    # INTEGER column would reject those outright under Postgres.
    "ALTER TABLE portal_sync_state ADD COLUMN verdict_watermark_at REAL",
    "ALTER TABLE portal_sync_state ADD COLUMN verdict_watermark_rowid TEXT",
    # #2604: see the CREATE TABLE comment above — a per-entry
    # `--max-fix-rounds` override for the tick's `coord drive --tmux`
    # launch. NULL for every row predating this migration, read
    # identically to "no override" by `coord.drive_queue.
    # effective_max_fix_rounds`.
    "ALTER TABLE drive_queue ADD COLUMN max_fix_rounds INTEGER",
    # #2589: see the CREATE TABLE comment above — a per-entry
    # `--no-acceptance` passthrough for the tick's `coord drive --tmux`
    # launch. 0 (no passthrough) for every row predating this migration.
    "ALTER TABLE drive_queue ADD COLUMN no_acceptance INTEGER NOT NULL DEFAULT 0",
    # #2687: the pre-merge UAT (User Acceptance Test) gate's human
    # verdict — see coord.models.Assignment.uat_state/uat_reason and
    # `coord uat <id> --passed|--failed`. NULL for every row predating
    # this column and for every repo that hasn't opted in via
    # `Repo.uat_preview` (`coord.merge_queue.requires_uat` no-ops on a
    # NULL `uat_preview` regardless of this column).
    "ALTER TABLE assignments ADD COLUMN uat_state TEXT",
    "ALTER TABLE assignments ADD COLUMN uat_reason TEXT",
    # #2749 (IL-3): the `question.answered` consumer's own read position
    # into `portal_events` — same reason and same shape as
    # `verdict_watermark_at`/`verdict_watermark_rowid` above (a private
    # watermark independent of `handled_at`, so the never-marked backlog
    # every OTHER event kind leaves behind cannot starve this consumer of
    # events newer than it — see `coord.portal_sync._consume_questions`).
    # NULL (read as `(0.0, "")`, before every real event) for every
    # database predating this migration, which replays the full existing
    # inbox exactly once on upgrade — safe, for the same reason replaying
    # it is safe for the verdict consumer: `append_ledger_entry`'s
    # `(submission_id, kind, source_event_id)` dedupe makes a re-observed
    # `question_answered` event a no-op rather than a duplicate ledger row.
    "ALTER TABLE portal_sync_state ADD COLUMN question_watermark_at REAL",
    "ALTER TABLE portal_sync_state ADD COLUMN question_watermark_rowid TEXT",
    # #2987: the relayed-answer confirmation consumer's own read position
    # into `portal_events` — same reason and same shape as
    # `question_watermark_at`/`question_watermark_rowid` above. NULL (read
    # as `(0.0, "")`, before every real event) for every database predating
    # this migration, which replays the full existing inbox exactly once on
    # upgrade — safe for the same reason replaying it is safe for the
    # question consumer: `append_ledger_entry`'s `(submission_id, kind,
    # source_event_id)` dedupe makes a re-observed event a no-op rather than
    # a duplicate ledger row. See
    # `coord.portal_sync._consume_relayed_answer_confirmations`.
    "ALTER TABLE portal_sync_state ADD COLUMN relayed_answer_watermark_at REAL",
    "ALTER TABLE portal_sync_state ADD COLUMN relayed_answer_watermark_rowid TEXT",
    # #2786: worker-reported turn count, parsed off the final stream-json
    # `result` event into `WorkerSummary.num_turns` (coord/worker_events.py)
    # alongside the four token columns above, but never persisted until now.
    # Cache-read cost is context-size × turns-per-leg — without this column
    # there is no way to tell "long context" from "many turns" apart, which
    # is exactly what made ~66% of `work`-leg spend unmeasurable. Default 0,
    # same convention as the token columns: an interactive/Max session or a
    # row predating this migration reads as 0, not NULL, so `coord usage`
    # can sum it without a None-check.
    "ALTER TABLE assignments ADD COLUMN num_turns INTEGER DEFAULT 0",
    # #3114 review fix: caches the `branch_head_sha` that
    # `coord.ci_github.build_ci_failure_detail` was last invoked for on this
    # merge-queue entry — see `QueuedMerge.ci_fix_detail_sha`'s docstring.
    # Without this, a ci-fix dispatch declined for a reason unrelated to the
    # CI detail (no capable machine, agent unreachable, #2538 DB-lock
    # contention) left the entry PENDING and re-fetched the SAME
    # still-failing SHA's log on every subsequent `coord merge` tick — the
    # exact per-tick GitHub probing #2989/#2988 warn against. '' for every
    # row predating this migration and for an entry with no cached fetch.
    "ALTER TABLE merge_queue ADD COLUMN ci_fix_detail_sha TEXT NOT NULL DEFAULT ''",
    # #3114 review fix: paired with ci_fix_detail_sha above — the
    # JSON-serialized `CIFailureDetail` (`coord.ci_store.
    # ci_failure_detail_to_json`), or the JSON literal "null" when a fetch
    # was attempted but found nothing. NULL for every row predating this
    # migration and for an entry with no cached fetch, read identically by
    # `coord.ci_store.ci_failure_detail_from_json`.
    "ALTER TABLE merge_queue ADD COLUMN ci_fix_detail_json TEXT",
    # #3148: see the CREATE TABLE comment above — resolve-in-place marker for
    # a #603 issue-context entry (e.g. a blocking finding an `approve`
    # explicitly waives), so the carry-forward ledger stops being write-only
    # for `request-changes`. NULL for every row predating this migration and
    # for any entry never explicitly resolved — read identically to "still
    # outstanding" by coord.state.render_issue_context_entries.
    "ALTER TABLE issue_context ADD COLUMN resolved_at REAL",
    "ALTER TABLE issue_context ADD COLUMN resolved_note TEXT",
    # #3158: a third state alongside `cost_usd`, so "genuinely un-measured"
    # (a full-log parse found no `total_cost_usd` at all — e.g. the reap-
    # truncated #3156 population, or a provider that never reports cost) is
    # distinguishable from "uncaptured" (cost_usd IS NULL AND this column is
    # ALSO NULL — nobody has yet re-parsed the log to know either way).
    # Written only by `coord.state.update_assignment_cost` ('captured', in
    # the SAME UPDATE as cost_usd) and `coord.state.mark_cost_unmeasured`
    # ('unmeasured') — see both docstrings. NULL for every row predating
    # this migration and for any terminal row nobody has re-examined yet;
    # per #1763 ("never silently priced at $0") this is what lets a backfill
    # tell a row worth re-trying apart from one already confirmed to have
    # nothing to give.
    "ALTER TABLE assignments ADD COLUMN cost_capture_state TEXT",
    # #3188: WHO recorded uat_state/uat_reason -- see the CREATE TABLE
    # comment above and coord.models.Assignment.uat_actor. NULL for every
    # row predating this column, treated identically to "operator" (the
    # only source that existed before the portal's preview sign-off started
    # feeding this gate too).
    "ALTER TABLE assignments ADD COLUMN uat_actor TEXT",
    # #3188: see the CREATE TABLE comment above -- the one verdict an
    # override just replaced. NULL for every row predating this column and
    # for any row that has never had its verdict overridden.
    "ALTER TABLE assignments ADD COLUMN uat_prior TEXT",
    # #3188: the preview-verdict consumer's own read position into
    # `portal_events` -- same reason and same shape as
    # `question_watermark_at`/`question_watermark_rowid` above. NULL (read
    # as `(0.0, "")`, before every real event) for every database predating
    # this migration, which replays the full existing inbox exactly once on
    # upgrade -- safe for the same reason replaying it is safe for the
    # other verdict consumers: recording a UAT verdict is a plain UPDATE,
    # not an append, so a re-observed `preview.approved`/`preview.
    # changes_requested` event is idempotent (same verdict written again),
    # never a duplicate. See
    # `coord.portal_sync._consume_preview_verdicts`.
    "ALTER TABLE portal_sync_state ADD COLUMN preview_verdict_watermark_at REAL",
    "ALTER TABLE portal_sync_state ADD COLUMN preview_verdict_watermark_rowid TEXT",
    # #3236: see the CREATE TABLE comment above — the apply-verdict gate
    # extension of #1757's --hold-after deploy gate. 0/'' for every row
    # predating this migration, read identically to "not a destructive
    # entry" / "no verdict recorded yet" by coord.drive_queue.
    "ALTER TABLE drive_queue ADD COLUMN plan_destructive INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE drive_queue ADD COLUMN apply_verdict TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE drive_queue ADD COLUMN apply_verdict_reason TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE drive_queue ADD COLUMN apply_verdict_at REAL",
    # #3263: the persisted half of the check-set shrinkage guard — see
    # `coord.merge_queue.QueuedMerge.ci_seen_checks_sha`'s docstring and
    # `coord.ci_store.shrunk_check_names`. ''/NULL for every row predating
    # this migration, read identically to "nothing observed yet for this
    # commit" by `coord.merge_queue._ci_seen_check_names`.
    "ALTER TABLE merge_queue ADD COLUMN ci_seen_checks_sha TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE merge_queue ADD COLUMN ci_seen_check_names_json TEXT",
    # #3754: the `branch_head_sha` that `ci_infra_reruns`/`ci_flaky_reruns`/
    # `ci_unreadable_reruns`/`ci_flaky_pending` were last accrued against --
    # see `coord.merge_queue.QueuedMerge.ci_rerun_budget_sha`'s docstring.
    # Lets a new commit landing while CI is still red (a ci-fix leg's own
    # push, most commonly) re-arm those rerun budgets for its own fair
    # rerun-once chance instead of inheriting an already-exhausted count
    # from an unrelated prior commit. '' for every row predating this
    # migration, read identically to "no live CI-failure read yet" by
    # `coord.merge_queue.MergeQueue.process`.
    "ALTER TABLE merge_queue ADD COLUMN ci_rerun_budget_sha TEXT NOT NULL DEFAULT ''",
    # #3339: the explicit operator assertion that clears a terminal
    # `refused_premise` row — see `coord.state.mark_premise_rechecked` and
    # `coord drive-queue clear-refusal`. Unlike `refused_policy`, a premise
    # refusal has no mechanical staleness check (a title rewrite cannot make
    # a missing prerequisite exist — see the #3164 comment in
    # `coord/drive.py`'s `decide()`), so the ONLY way `decide()`'s
    # `refused_premise` branch bypasses its `_die()` is a human recording,
    # on THIS assignment id, that they rechecked the premise and it now
    # holds. NULL/'' for every row predating this migration and for every
    # row an operator has not (yet) asserted against — read identically to
    # "still blocking".
    "ALTER TABLE assignments ADD COLUMN premise_rechecked_at REAL",
    "ALTER TABLE assignments ADD COLUMN premise_rechecked_reason TEXT",
    # #3357: machine-readable provenance for a `test_state` write — was it
    # actually backed by coord.confirm_test's out-of-band re-run, or just
    # carried forward from the worker's own claim? Written in the SAME
    # statement as `test_state`/`test_toolchain` by
    # `coord.state._record_test_verdict_local`, so it never survives a later
    # verdict that didn't supply one. NULL for every row predating this
    # column and for any write that never asked the confirmation question
    # (a headless smoke failure, a mute-leg park, ...) — read as "no
    # confirmation attempted", never as either "confirmed" or "unconfirmed".
    # See coord.models.Assignment.test_confirmation and
    # coord.confirm_test.TEST_CONFIRMATION_VALUES for the exhaustive set.
    "ALTER TABLE assignments ADD COLUMN test_confirmation TEXT",
    # #3384: GitHub's own `stateReason` for this issue — `''`/NULL for every
    # row predating this migration and for an issue that has never closed,
    # `"reopened"` (lowercased on write — see
    # `coord.state._upsert_open_issues_local`) when a human explicitly
    # reopened a previously-closed issue via `gh issue reopen`. This is the
    # ONLY witness that lets `coord.drive_queue.IssueFacts.landed` tell a
    # genuine reopen (the work is NOT done, no matter what an earlier PR
    # merge recorded) apart from a quadraui-style repo whose merged PRs never
    # auto-close the linked issue at all — both look identical as
    # `merged=True, issue_state="open"` without it.
    "ALTER TABLE issues ADD COLUMN state_reason TEXT NOT NULL DEFAULT ''",
    # #3463: see the CREATE TABLE comment above — the all-time WORK_LIKE leg
    # count a row saw at `enqueue_drive_queue` time, so a re-added row's fix
    # budget is measured from ITS OWN baseline rather than every
    # predecessor's lifetime spend. 0 for every row predating this
    # migration, which reproduces the pre-#3463 `work_leg_count - 1` formula
    # unchanged for that row.
    "ALTER TABLE drive_queue ADD COLUMN legs_at_enqueue INTEGER NOT NULL DEFAULT 0",
    # #1649 review: see the CREATE TABLE comment above — NULL for every row
    # predating this column and for every dispatch that wasn't rerouted.
    "ALTER TABLE assignments ADD COLUMN model_reason TEXT",
    # #3681: "single" or "workflow" — see the CREATE TABLE comment above.
    # NULL for every row predating this migration.
    "ALTER TABLE assignments ADD COLUMN mode TEXT",
    # #4029: the work-like assignment a SCOPED re-review actually reviewed,
    # captured deterministically at dispatch time (see
    # coord.models.Assignment.review_scoped_work_id) rather than
    # reconstructed later from cross-machine clock comparisons. NULL for
    # every row predating this column and for every non-scoped review.
    "ALTER TABLE assignments ADD COLUMN review_scoped_work_id TEXT",
    # #4071: the bounded auto-heal budget for a parked row whose only
    # non-green checks are a checks/jobs desync — see the CREATE TABLE
    # comment above and `coord.merge_queue.QueuedMerge.ci_stuck_reruns`'s
    # docstring. 0 for every row predating this migration, which reads
    # identically to "no auto-heal rerun spent yet" for a fresh entry.
    "ALTER TABLE merge_queue ADD COLUMN ci_stuck_reruns INTEGER NOT NULL DEFAULT 0",
    # #4147: see the CREATE TABLE comment above. '[]' for every row
    # predating this migration.
    "ALTER TABLE assignments ADD COLUMN unsatisfied_capabilities TEXT DEFAULT '[]'",
    # #4216: see the CREATE TABLE comment above. '' for every row predating
    # this migration — reads identically to "no intervention recorded".
    "ALTER TABLE drive_queue ADD COLUMN intervention_json TEXT NOT NULL DEFAULT ''",
    # #4233: see the CREATE TABLE comment above. NULL/'[]' for every row
    # predating this migration -- read identically to "no fallback
    # recorded"/"no phases recorded" by coord.models.derive_leg_mode.
    "ALTER TABLE assignments ADD COLUMN mode_degraded_reason TEXT",
    "ALTER TABLE assignments ADD COLUMN phases_json TEXT DEFAULT '[]'",
    # #4254: the `branch_head_sha` a checks/jobs desync (#4070) was first
    # OBSERVED on, for the current streak — see
    # `coord.merge_queue.QueuedMerge.ci_stuck_pending_token`'s docstring. A
    # single live read is no longer enough to spend the `ci_stuck_reruns`
    # budget; this is what the next read is compared against to confirm the
    # desync actually persists rather than being GitHub's Checks API lagging
    # a few seconds behind its own Jobs API. '' for every row predating this
    # migration, which reads identically to "nothing observed yet".
    "ALTER TABLE merge_queue ADD COLUMN ci_stuck_pending_token TEXT NOT NULL DEFAULT ''",
    # #4496: see both CREATE TABLE comments above. '' for every row
    # predating this migration -- reads identically to "dispatched from the
    # base branch as usual" (today's behaviour for every row, since nothing
    # sets this column yet).
    "ALTER TABLE drive_queue ADD COLUMN stacked_on TEXT NOT NULL DEFAULT ''",
    # NULL for every row predating this migration -- same "no stacking"
    # default as the drive_queue column above.
    "ALTER TABLE assignments ADD COLUMN stacked_on TEXT",
]


def _migrate_add_columns(conn: sqlite3.Connection) -> None:
    """Add new columns to existing databases via ALTER TABLE.

    Safe to call on databases that already have the columns — the driver
    error raised for a duplicate column (SQLite's ``OperationalError``;
    Postgres's equivalent under ``sql.driver_errors()``, #2784) is silently
    swallowed.

    #2982: Postgres aborts the whole transaction on a failed statement, so
    without a ``conn.rollback()`` here the *first* duplicate ALTER (every
    entry in ``_MIGRATE_ADD_COLUMNS`` is one, against a freshly-created
    schema) leaves the connection unusable -- every statement after it,
    including the remaining ALTERs and ``_set_schema_version``'s own
    ``DELETE FROM schema_version``, fails with
    ``psycopg.errors.InFailedSqlTransaction``. SQLite has no such concept
    (a failed statement there doesn't touch the transaction), so the
    rollback is a no-op on that backend -- and by this point in
    ``_ensure_schema`` there is nothing uncommitted to lose on either
    backend: the schema script already committed, and each successful ALTER
    in this loop commits immediately, so a rollback can only ever discard
    the one statement that just failed.
    """
    for ddl in _MIGRATE_ADD_COLUMNS:
        try:
            sql.execute(conn, ddl)
            conn.commit()
        except sql.driver_errors():
            conn.rollback()  # Column already exists; Postgres needs the tx cleared


# ── JSON migration ─────────────────────────────────────────────────────────────

def _maybe_migrate_json(conn: sqlite3.Connection) -> None:
    """Migrate old JSON files to SQLite if dispatched.json exists and DB is empty.

    The ``json_migrated`` marker in board_meta is checked first.  Once set it
    persists forever, so migration never re-runs even if JSON files reappear
    (e.g. from stale code, test fixtures, or an agent writing legacy state).
    """
    # Marker check must come first — bail out immediately if migration already ran.
    cursor = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key='json_migrated'"
    )
    if cursor.fetchone() is not None:
        return
    coord_dir = sys.modules[__name__].COORD_DIR
    dispatched_json = coord_dir / "dispatched.json"
    if not dispatched_json.exists():
        return
    cursor = sql.execute(conn, "SELECT COUNT(*) FROM assignments")
    if cursor.fetchone()[0] > 0:
        return
    try:
        _migrate_json(conn)
    except Exception as exc:  # noqa: BLE001 — migration is best-effort
        print(f"coord: warning: JSON→SQLite migration failed: {exc}", file=sys.stderr)


def _migrate_json(conn: sqlite3.Connection) -> None:  # noqa: C901 — acceptable complexity
    """One-shot migration from JSON files to SQLite.  Renames JSON files to .bak."""
    import time as _time

    coord_dir = sys.modules[__name__].COORD_DIR
    dispatched_json = coord_dir / "dispatched.json"
    notified_json = coord_dir / "notified.json"
    board_json = coord_dir / "board.json"
    proposals_json = coord_dir / "pending_proposals.json"
    splits_json = coord_dir / "pending_splits.json"
    plans_json = coord_dir / "plans.json"
    session_json = coord_dir / "session.json"
    merge_queue_json = coord_dir / "merge_queue.json"

    with conn:  # single transaction
        # 1. dispatched.json → assignments (initial insert, status='running')
        dispatched_data: list[dict] = []
        if dispatched_json.exists():
            try:
                dispatched_data = json.loads(dispatched_json.read_text())
            except Exception:  # noqa: BLE001
                pass
        for rec in dispatched_data:
            sql.insert_ignore(
                conn,
                "assignments",
                [
                    "assignment_id", "machine_name", "repo_name", "repo_github",
                    "issue_number", "issue_title", "status", "type", "briefing",
                    "files_allowed", "model", "dispatched_at",
                    "review_of_assignment_id", "required_gates",
                ],
                (
                    rec.get("assignment_id", ""),
                    rec.get("machine_name", ""),
                    rec.get("repo_name", ""),
                    rec.get("repo_github"),
                    rec.get("issue_number", 0),
                    rec.get("issue_title", ""),
                    "running",
                    rec.get("type", "work"),
                    rec.get("briefing", ""),
                    json.dumps(rec.get("files_likely", [])),
                    rec.get("model"),
                    rec.get("dispatched_at"),
                    rec.get("review_of_assignment_id"),
                    json.dumps(rec.get("required_gates", [])),
                ),
            )

        # 2. notified.json → notifications
        if notified_json.exists():
            try:
                notified: dict[str, dict] = json.loads(notified_json.read_text())
                for aid, info in notified.items():
                    sql.upsert(
                        conn,
                        "notifications",
                        ["assignment_id", "event", "branch", "posted_at"],
                        (aid, info.get("event", ""), info.get("branch"),
                         info.get("posted_at", _time.time())),
                        conflict_columns=["assignment_id"],
                    )
            except Exception:  # noqa: BLE001
                pass

        # 3. board.json → assignments (richer status fields via REPLACE)
        if board_json.exists():
            try:
                board_data = json.loads(board_json.read_text())
                all_entries = (
                    board_data.get("active", []) + board_data.get("completed", [])
                )
                for a in all_entries:
                    aid = a.get("assignment_id")
                    if not aid:
                        continue
                    sql.upsert(
                        conn,
                        "assignments",
                        [
                            "assignment_id", "machine_name", "repo_name", "repo_github",
                            "issue_number", "issue_title", "status", "type", "branch",
                            "pr_url", "briefing", "files_allowed", "files_forbidden",
                            "model", "dispatched_at", "finished_at", "smoke_test",
                            "smoke_test_reason", "review_state", "review_of_assignment_id",
                            "review_target", "required_gates", "plan",
                            "unreachable_count", "exit_code",
                        ],
                        (
                            aid,
                            a.get("machine_name", ""),
                            a.get("repo_name", ""),
                            None,  # repo_github not in board JSON
                            a.get("issue_number", 0),
                            a.get("issue_title", ""),
                            a.get("status", "running"),
                            a.get("type", "work"),
                            a.get("branch"),
                            a.get("pr_url"),
                            a.get("briefing", ""),
                            json.dumps(a.get("files_allowed", [])),
                            json.dumps(a.get("files_forbidden", [])),
                            a.get("model"),
                            a.get("dispatched_at"),
                            a.get("finished_at"),
                            a.get("smoke_test"),
                            a.get("smoke_test_reason"),
                            a.get("review_state"),
                            a.get("review_of_assignment_id"),
                            a.get("review_target"),
                            json.dumps(a.get("required_gates", [])),
                            json.dumps(a.get("plan")) if a.get("plan") else None,
                            a.get("unreachable_count", 0),
                            a.get("exit_code"),
                        ),
                        conflict_columns=["assignment_id"],
                    )
                round_number = board_data.get("round_number", 0)
                sql.upsert(
                    conn, "board_meta", ["key", "value"],
                    ("round_number", str(round_number)),
                    conflict_columns=["key"],
                )
                sql.upsert(
                    conn, "board_meta", ["key", "value"],
                    ("board_initialized", "1"),
                    conflict_columns=["key"],
                )
            except Exception:  # noqa: BLE001
                pass

        # 4. proposals
        if proposals_json.exists():
            try:
                for p in json.loads(proposals_json.read_text()):
                    sql.insert_ignore(
                        conn,
                        "proposals",
                        [
                            "id", "machine_name", "repo_name", "issue_number",
                            "issue_title", "rationale", "files_likely", "briefing",
                            "model", "type", "required_gates",
                        ],
                        (
                            p.get("id"), p.get("machine_name", ""), p.get("repo_name", ""),
                            p.get("issue_number", 0), p.get("issue_title", ""),
                            p.get("rationale", ""), json.dumps(p.get("files_likely", [])),
                            p.get("briefing", ""), p.get("model"),
                            p.get("type", "work"), json.dumps(p.get("required_gates", [])),
                        ),
                    )
            except Exception:  # noqa: BLE001
                pass

        # 5. split proposals + chunks
        if splits_json.exists():
            try:
                for s in json.loads(splits_json.read_text()):
                    sql.insert_ignore(
                        conn,
                        "split_proposals",
                        ["id", "repo_name", "issue_number", "issue_title", "rationale"],
                        (s.get("id"), s.get("repo_name", ""), s.get("issue_number", 0),
                         s.get("issue_title", ""), s.get("rationale", "")),
                    )
                    for chunk in s.get("chunks", []):
                        sql.execute(
                            conn,
                            """INSERT INTO split_chunks
                               (split_proposal_id, title, scope, files_likely)
                               VALUES (?, ?, ?, ?)""",
                            (s.get("id"), chunk.get("title", ""), chunk.get("scope", ""),
                             json.dumps(chunk.get("files_likely", []))),
                        )
            except Exception:  # noqa: BLE001
                pass

        # 6. plans
        if plans_json.exists():
            try:
                for aid, plan_dict in json.loads(plans_json.read_text()).items():
                    sql.insert_ignore(
                        conn,
                        "plans",
                        ["assignment_id", "plan_data"],
                        (aid, json.dumps(plan_dict)),
                    )
            except Exception:  # noqa: BLE001
                pass

        # 7. session
        if session_json.exists():
            try:
                sess = json.loads(session_json.read_text())
                sql.execute(
                    conn,
                    """INSERT INTO sessions
                       (started_at, ended_at, clean_shutdown,
                        completed_this_session, issues_closed, total_cost_usd)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        sess.get("started_at"),
                        sess.get("ended_at"),
                        1 if sess.get("clean_shutdown") else 0,
                        json.dumps(sess.get("completed_this_session", [])),
                        json.dumps(sess.get("issues_closed", [])),
                        sess.get("total_cost_usd"),
                    ),
                )
            except Exception:  # noqa: BLE001
                pass

        # 8. merge queue
        if merge_queue_json.exists():
            try:
                for entry in json.loads(merge_queue_json.read_text()):
                    sql.execute(
                        conn,
                        """INSERT INTO merge_queue (
                            assignment_id, repo_name, repo_github, branch,
                            target_branch, issue_number, issue_title, state,
                            pr_number, pr_url, size, last_attempt, error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            entry.get("assignment_id"), entry.get("repo_name"),
                            entry.get("repo_github"), entry.get("branch"),
                            entry.get("target_branch"), entry.get("issue_number"),
                            entry.get("issue_title"), entry.get("state", "pending"),
                            entry.get("pr_number"), entry.get("pr_url"),
                            entry.get("size"), entry.get("last_attempt"),
                            entry.get("error"),
                        ),
                    )
            except Exception:  # noqa: BLE001
                pass

        # Persist migration marker — this is the canonical "already migrated" signal.
        # Checked at the top of _maybe_migrate_json(), so JSON files reappearing
        # later (stale code, test fixtures, agent writing legacy state) won't
        # re-trigger the migration.
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            ("json_migrated", str(_time.time())),
            conflict_columns=["key"],
        )

        # Rename JSON files to .bak so migration doesn't re-run
        for f in [
            dispatched_json, notified_json, board_json, proposals_json,
            splits_json, plans_json, session_json, merge_queue_json,
        ]:
            if f.exists():
                try:
                    f.rename(f.with_suffix(f.suffix + ".bak"))
                except Exception:  # noqa: BLE001
                    pass


# ── Gate-order migration (Test-before-Review reorder) ─────────────────────────

def _migrate_gate_order(conn: sqlite3.Connection) -> None:
    """Rewrite the stale default gate order in stored rows.

    The default gate order moved Test ahead of Review — from the #520-era
    ``["review", "test", "merge"]`` to ``["test", "review", "merge"]`` — now
    that the agent-assisted Testing stage is smooth enough to run as a smoke
    test *before* the PR/review (the natural order), reversing #520's "get the
    review over with first" workaround.  Any assignment, proposal, or
    ``board_meta`` row still carrying the previous implicit default is updated
    so the pipeline display and the headless review gate
    (:meth:`PipelineConfig.test_precedes_review`) agree.  Only the exact
    previous-default JSON string is touched — user-customised gate lists
    (anything else) are left unchanged.

    The target string (``["test", "review", "merge"]``) is also the pre-#520
    original, so a DB that never migrated forward is already in the desired
    state and untouched.

    This function is idempotent: if the previous-default string is absent, no
    rows change.
    """
    _OLD = '["review", "test", "merge"]'
    _NEW = '["test", "review", "merge"]'
    sql.execute(
        conn,
        "UPDATE assignments SET required_gates = ? WHERE required_gates = ?",
        (_NEW, _OLD),
    )
    sql.execute(
        conn,
        "UPDATE proposals SET required_gates = ? WHERE required_gates = ?",
        (_NEW, _OLD),
    )
    sql.execute(
        conn,
        "UPDATE board_meta SET value = ? "
        "WHERE key = 'pipeline_default_gates' AND value = ?",
        (_NEW, _OLD),
    )
    conn.commit()


# ── #3889: board-doctor log, JSON blob -> dedicated table ──────────────────

_BOARD_DOCTOR_LOG_BLOB_KEY = "board_doctor_log"


def _migrate_board_doctor_log_table(conn: sqlite3.Connection) -> int:
    """One-shot, lossless move of every entry under the ``board_meta`` key
    ``"board_doctor_log"`` into the dedicated ``board_doctor_log`` table
    (#3889).

    Idempotent by construction, same shape as :func:`_migrate_gate_order`:
    the blob row is DELETED once its entries land in the table, so a second
    call (every later connection open routes through here) finds nothing to
    migrate and is a cheap no-op. A blob that fails to decode (corrupt JSON,
    not a list) is dropped without raising — a decision log is diagnostic
    history, not a merge gate, and a startup migration must never be able to
    block every other table this function runs alongside.

    Each entry's ``recorded_at`` (an ISO string every pre-#3889 writer
    already set) is preserved verbatim; ``recorded_at_ts`` is derived from
    it once here so later retention/``--since`` queries never re-parse ISO
    text. An entry with a missing/unparseable ``recorded_at`` is still
    migrated (never dropped — see :func:`_trim_board_doctor_log`'s own
    fail-open convention this mirrors) with ``recorded_at_ts`` set to this
    migration's own run time, so it sorts as "as old as this migration"
    rather than vanishing.

    Returns the number of entries migrated (0 on the steady state, once the
    blob key is gone).
    """
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_BOARD_DOCTOR_LOG_BLOB_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return 0
    try:
        entries = json.loads(row["value"])
    except ValueError:
        entries = None
    if not isinstance(entries, list):
        sql.execute(
            conn, "DELETE FROM board_meta WHERE key = ?",
            (_BOARD_DOCTOR_LOG_BLOB_KEY,),
        )
        conn.commit()
        return 0

    now = time.time()
    migrated = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        recorded_at = entry.get("recorded_at")
        recorded_at_ts = now
        if isinstance(recorded_at, str) and recorded_at:
            try:
                recorded_at_ts = datetime.fromisoformat(recorded_at).timestamp()
            except ValueError:
                pass
        else:
            recorded_at = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
        evidence = entry.get("evidence")
        sql.execute(
            conn,
            """INSERT INTO board_doctor_log (
                sweep_id, queue, key, cause, tier, action, count, escalated,
                confidence, evidence_json, outcome, recorded_at, recorded_at_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(entry.get("sweep_id") or ""),
                str(entry.get("queue") or ""),
                str(entry.get("key") or ""),
                str(entry.get("cause") or ""),
                str(entry.get("tier") or ""),
                str(entry.get("action") or ""),
                int(entry.get("count") or 0),
                1 if entry.get("escalated") else 0,
                str(entry.get("confidence") or ""),
                json.dumps(evidence if isinstance(evidence, list) else []),
                entry.get("outcome"),
                recorded_at,
                recorded_at_ts,
            ),
        )
        migrated += 1
    sql.execute(
        conn, "DELETE FROM board_meta WHERE key = ?",
        (_BOARD_DOCTOR_LOG_BLOB_KEY,),
    )
    conn.commit()
    return migrated


def _backfill_orphaned_review_verdicts(conn: sqlite3.Connection) -> int:
    """#1663: copy a captured review verdict onto its parent WORK row.

    ``run_drain`` (#1616) captured the verdict onto the ``type='review'`` row
    and never propagated it to the parent, because the only path to that write
    ran through ``auto_loop.process_review_completion`` — which also dispatches
    fix workers, so the daemon's clock refused to enter it at all.  Every
    verdict the drain consumed instead of a human's ``coord notify`` therefore
    left its work row at ``review_state='dispatched'`` / ``review_verdict``
    NULL.  The code fix is in ``coord.notify._run_drain_locked`` +
    ``coord.auto_loop.propagate_review_verdict``; this repairs the rows already
    stranded when it landed (the 2026-08-01 batch — #1527 #1624 #1658 #1633
    #1353 — plus #544, #1078 and #1122), so none of them needs a re-review at
    $1-3 a head.

    **Copies only.**  The verdict is read from the existing review row via
    ``review_of_assignment_id``; nothing is synthesised, re-derived from a
    findings body, or inferred from pipeline state.  A work row whose review
    row never captured a verdict (#1122's ``188ae219aca3``, lost to #1636/#1658
    and recovered by hand onto PR #1656) has nothing to copy and is left
    exactly as it is — a fabricated verdict there would overwrite hand-recovered
    findings with a guess.

    Scoped to work rows that are actually stranded: a work-like ``type``, a NULL
    ``review_verdict`` of their own, and a review stage that demonstrably ran
    (``review_state`` in ``dispatched``/``done``).  Rows at ``pending`` /
    ``advisory`` / NULL are untouched — their review hasn't run or was waived.

    Idempotent, and runs on every connection open like
    :func:`_migrate_gate_order`: after the first pass every candidate has a
    non-NULL ``review_verdict``, so the ``UPDATE`` matches nothing.  Returns the
    number of rows repaired (0 on the steady state) for logging/tests.
    """
    # Latest verdict-carrying review for this work row.  `dispatched_at DESC`
    # picks the most recent round when a work row was reviewed more than once.
    # Deliberately NOT filtered on `r.status='done'`: #1122's review row is
    # `failed`, and a verdict recovered onto a failed row by hand (#617's
    # transcript recovery, `coord diagnose --stage review`) was still earned by
    # a real review and is exactly what we want to preserve.
    _LATEST_VERDICT = """
        SELECT r.review_verdict FROM assignments r
         WHERE r.review_of_assignment_id = assignments.assignment_id
           AND r.type = 'review'
           AND r.review_verdict IS NOT NULL
           AND r.review_verdict != ''
         ORDER BY r.dispatched_at DESC
         LIMIT 1
    """
    cur = sql.execute(
        conn,
        f"""
        UPDATE assignments
           SET review_verdict = ({_LATEST_VERDICT}),
               review_state = 'done'
         WHERE type IN ('work', 'mock-author', 'test-author')
           AND review_verdict IS NULL
           AND review_state IN ('dispatched', 'done')
           AND ({_LATEST_VERDICT}) IS NOT NULL
        """
    )
    conn.commit()
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
