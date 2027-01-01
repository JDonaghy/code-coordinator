"""Persistence for coordinator state (proposals, board, dispatched assignments,
notifications).

All I/O goes through SQLite via :mod:`coord.db`.  The JSON file constants are
kept as module attributes so that legacy ``monkeypatch.setattr`` calls in tests
don't raise ``AttributeError``, but none of the functions use them for I/O any
more.  Use the ``coord_db`` pytest fixture (defined in tests/conftest.py) to
isolate tests with an in-memory database.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import random
import sqlite3
import sys
import threading
import time
import warnings
from collections.abc import Iterable, Sequence
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from coord.liveness_auditor import AuditState

_log = logging.getLogger(__name__)

from coord._board_mapping import (
    assemble_board as _assemble_board,
    decode_smoke_tests as _decode_smoke_tests,
    infer_review_state as _infer_review_state_core,
    json_loads as _json_loads,
    row_to_assignment as _row_to_assignment,
)
from coord.audit import record_audit as _record_audit
from coord.board_service import resolve as _board_service_resolve
# #1946: the resource-shaped routes (#1944) are now the client's first choice;
# `_route_write` stays for the ~30 RPC endpoints that have no resource
# counterpart, and is what the three `_route_*` helpers fall back to when the
# daemon on the other end predates #1944.
from coord.board_service import route_assignment_patch as _route_assignment_patch
from coord.board_service import route_issue_comment as _route_issue_comment
from coord.board_service import route_issue_patch as _route_issue_patch
from coord.board_service import route_write as _route_write
from coord.db import (
    get_connection,
    is_lock_contention_error,
    retry_on_locked,
    rollback_after_driver_error,
    undo_pending_write,
)
from coord.models import (
    WORK_LIKE_TYPES,
    Assignment,
    Board,
    PhaseRecord,
    Proposal,
    RideAlongMember,
    SplitChunk,
    SplitProposal,
    TrancheChild,
    TrancheRow,
    derive_leg_mode,
    test_mode_from_labels,
)
from coord.platform_paths import default_coord_dir
from coord import sql

# Re-exported for backward compatibility (these moved to coord._board_mapping in
# #584 so the daemon/client can share the one mapping):
#   _json_loads, _decode_smoke_tests, _row_to_assignment
__all__ = ["_json_loads", "_decode_smoke_tests", "_row_to_assignment"]

# ── Directory for logs and other non-DB state ─────────────────────────────────
# COORD_DIR and the legacy file-path constants below are resolved lazily via
# __getattr__ (#2781) rather than bound here at import time -- see the
# function's docstring.

# Legacy file-path constants — kept so that existing monkeypatch.setattr calls
# don't blow up with AttributeError.  None of the functions read/write these.
_LEGACY_FILE_NAMES = {
    "PROPOSALS_FILE": "pending_proposals.json",
    "SPLITS_FILE": "pending_splits.json",
    "DISPATCHED_FILE": "dispatched.json",
    "NOTIFIED_FILE": "notified.json",
    "BOARD_FILE": "board.json",
    "SESSION_FILE": "session.json",
    "PLANS_FILE": "plans.json",
}


def __getattr__(name: str) -> Path:
    """PEP 562 lazy fallback for ``COORD_DIR`` and the legacy file-path
    constants above (#2781).

    Pre-#2781 these were bound eagerly at import time, so ``$COORD_DIR`` set
    *after* this module was first imported -- e.g. by a pytest fixture --
    never reached them, unlike :func:`default_coord_dir` itself which is
    "computed fresh on every call" by design. This only engages when the
    name hasn't been bound directly in this module's namespace, so
    ``monkeypatch.setattr(coord.state, "COORD_DIR", ...)`` (used throughout
    the test suite) still takes priority exactly as before: Python calls
    ``__getattr__`` only when normal attribute lookup fails.
    """
    if name == "COORD_DIR":
        return default_coord_dir()
    if name in _LEGACY_FILE_NAMES:
        return sys.modules[__name__].COORD_DIR / _LEGACY_FILE_NAMES[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ── Helpers ───────────────────────────────────────────────────────────────────
# _json_loads, _decode_smoke_tests and _row_to_assignment now live in
# coord._board_mapping (#584) so the daemon/client share the one mapping; they
# are imported above under their original private names.


def _assignment_upsert_params(a: Assignment) -> tuple:
    """Return the tuple of values for an assignment upsert SQL statement."""
    return (
        a.assignment_id or "",
        a.machine_name,
        a.repo_name,
        a.issue_number,
        a.issue_title,
        a.status,
        a.type,
        a.branch,
        a.pr_url,
        a.briefing or "",
        json.dumps(a.files_allowed),
        json.dumps(a.files_forbidden),
        a.model,
        a.dispatched_at,
        a.finished_at,
        a.smoke_test,
        a.smoke_test_reason,
        a.review_state,
        a.review_of_assignment_id,
        a.review_target,
        json.dumps(a.required_gates),
        json.dumps(a.plan) if a.plan is not None else None,
        a.unreachable_count,
        a.review_iteration,
        a.review_posted_at,
        a.test_state,
        a.test_reason,
        # #2687: same seam-writer-owned exclusion as test_state/test_reason
        # above — record_uat_verdict is the single-row writer; see the
        # _UPSERT_SQL comment for why these are absent from ON CONFLICT.
        a.uat_state,
        a.uat_reason,
        # #3188: same seam-writer-owned exclusion as uat_state/uat_reason
        # above — record_uat_verdict is the single-row writer for these too.
        a.uat_actor,
        a.uat_prior,
        a.review_verdict,
        # #1456: audit trail when the coordinator overrode the reviewer.
        a.review_verdict_original,
        a.review_verdict_override_reason,
        # #821: commit-bound SHA for review assignments.
        a.review_head_sha,
        # #1475: content-addressed patch-id alongside the SHA above.
        a.review_patch_id,
        # #1476: scoped-re-review audit trail.
        int(a.review_scoped),
        a.review_scope_base_sha,
        # #4029: the work-like assignment a scoped re-review actually
        # reviewed, captured at dispatch time — see the field's docstring
        # in coord.models.Assignment.
        a.review_scoped_work_id,
        a.cost_usd,
        # #252: encode list as JSON; None → NULL.
        (json.dumps(a.smoke_tests) if a.smoke_tests is not None else None),
        # #324: resolved provider name; None → NULL.
        a.provider_name,
        # #1956: verdict provenance; None → NULL (treated as "agent").
        a.verdict_source,
        a.verdict_source_reason,
        # #1649 review: why provider_name/model were overridden; None → NULL.
        a.model_reason,
    )


_UPSERT_SQL = """
    INSERT INTO assignments (
        assignment_id, machine_name, repo_name, issue_number, issue_title,
        status, type, branch, pr_url, briefing,
        files_allowed, files_forbidden, model, dispatched_at, finished_at,
        smoke_test, smoke_test_reason, review_state, review_of_assignment_id,
        review_target, required_gates, plan, unreachable_count, review_iteration,
        review_posted_at, test_state, test_reason, uat_state, uat_reason,
        uat_actor, uat_prior, review_verdict,
        review_verdict_original, review_verdict_override_reason, review_head_sha,
        review_patch_id, review_scoped, review_scope_base_sha,
        review_scoped_work_id,
        cost_usd, smoke_tests, provider_name, verdict_source, verdict_source_reason,
        model_reason
    ) VALUES (
        ?, ?, ?, ?, ?,
        ?, ?, ?, ?, ?,
        ?, ?, ?, ?, ?,
        ?, ?, ?, ?,
        ?, ?, ?, ?, ?,
        ?, ?, ?, ?, ?,
        ?, ?, ?,
        ?, ?, ?,
        ?, ?, ?,
        ?,
        ?, ?, ?, ?, ?,
        ?
    )
    ON CONFLICT(assignment_id) DO UPDATE SET
        -- #1451: `status`/`finished_at` are guarded by a finished_at-CAS, not
        -- blindly overwritten like the other columns below. A whole-board
        -- `save_board()` call carries an in-memory snapshot that can be
        -- arbitrarily stale by the time it actually writes (reconcile_board_
        -- merges alone can spend seconds per repo hitting GitHub in between
        -- the `build_board()` read and this write) — long enough for a
        -- concurrent, more-authoritative single-row seam write (`coord
        -- report-result`, `finalize_interactive_exit`'s git-floor/merge-verify
        -- gate) to land in between and then get silently clobbered back to
        -- the stale snapshot's value (#1451: a human-corrected `done` reverted
        -- to `failed` seconds later with no logged writer). The existing
        -- per-issue `coord diagnose` avoids this by never calling save_board
        -- after a seam write (see commands/status.py); this closes the same
        -- hole at the root so every OTHER whole-board save_board() caller
        -- (the periodic reconcile ticks chief among them) is covered too,
        -- without having to audit every call site.
        --
        -- Rule: once a row has a recorded `finished_at` (i.e. it's already
        -- terminal), only accept an incoming write whose own `finished_at` is
        -- present and >= the stored one — a same-or-newer terminal write is a
        -- real transition (or a harmless re-save of the same state); a NULL
        -- or older incoming `finished_at` means this board snapshot was read
        -- before (or raced) the row's real terminal write and must not undo
        -- it. A row with no stored `finished_at` yet (still running/pending)
        -- is unaffected — every first-time transition proceeds exactly as
        -- before.
        --
        -- #3083: every reference to a *stored* (pre-UPDATE) column below is
        -- qualified `assignments.<col>`, never bare. Inside an `ON CONFLICT
        -- ... DO UPDATE`, both the target table and the `excluded`
        -- pseudo-table are in scope and `excluded` carries every column of
        -- the target — so a bare `finished_at` on the right-hand side is
        -- genuinely ambiguous. SQLite resolves it to the target row anyway;
        -- Postgres refuses the whole statement with `AmbiguousColumn:
        -- column reference "finished_at" is ambiguous` (352 test failures,
        -- the second-largest signature in the Postgres lane). The SET
        -- *targets* (left of each `=`) stay unqualified — that half is
        -- unambiguous by construction and Postgres rejects a qualified one.
        status = CASE
            WHEN assignments.finished_at IS NULL THEN excluded.status
            WHEN excluded.finished_at IS NOT NULL
                 AND excluded.finished_at >= assignments.finished_at THEN excluded.status
            ELSE assignments.status
        END,
        branch             = excluded.branch,
        pr_url             = excluded.pr_url,
        finished_at = CASE
            WHEN assignments.finished_at IS NULL THEN excluded.finished_at
            WHEN excluded.finished_at IS NOT NULL
                 AND excluded.finished_at >= assignments.finished_at
                 THEN excluded.finished_at
            ELSE assignments.finished_at
        END,
        -- #1337: the unbounded free-text columns (smoke_test_reason,
        -- test_reason, briefing) are EXCLUDED from this whole-board upsert.
        -- The /board wire serves bounded previews of them (coord.board_wire)
        -- and thin-client commands read-modify-write the whole board through
        -- POST /board — updating them here would round-trip a preview (or,
        -- for briefing, the mapper's "" default: the wire has never carried
        -- it) over the full stored text.  Dedicated single-row writers own
        -- them instead: record_test_verdict (test_reason/smoke_test_reason)
        -- and the dispatch-time INSERT (briefing) — the insert column list
        -- above still stores them for NEW rows.
        --
        -- #1482: `smoke_test` and `test_state` join that exclusion. They
        -- are companions of `test_reason`/`smoke_test_reason` above — set
        -- together, in the same UPDATE, by the single-row seam writer
        -- `record_test_verdict` (and cleared together by
        -- `reset_work_test_state`) — so a stale whole-board snapshot must
        -- not blindly overwrite them any more than it may overwrite the
        -- reason text. Before this fix, `test_reason` survived a stale
        -- `save_board()` (already excluded) while `test_state`/`smoke_test`
        -- did not, producing an impossible combination on disk: a `passed`
        -- reason string paired with a reverted `test_state='running'` and
        -- `smoke_test=NULL` (#1482, observed live on #1472). `COALESCE` is
        -- NOT a fix here — a stale snapshot's `test_state='running'` is
        -- non-NULL and would still clobber a recorded `'passed'`/`'failed'`.
        -- The INSERT column list above is unaffected and still stores both
        -- for NEW rows (dispatch time, before any seam write exists).
        --
        -- #1565: same clobber shape as #1482, one column over. A completed
        -- review's verdict is supposed to flip the parent work row's
        -- review_state to a terminal value ('done', 'advisory', ...), but a
        -- whole-board save_board() carries an in-memory snapshot that can be
        -- stale by the time it writes (the same staleness window #1451's
        -- status CAS exists to close). A stale snapshot's review_state is
        -- almost always 'pending'/NULL (that's the row's state before the
        -- review landed), so blindly taking `excluded.review_state` here
        -- silently reverts a just-recorded terminal verdict back to
        -- 'pending' — which makes the row eligible again and re-dispatches
        -- a metered review (the #1565 incident: 4 reviews / $5.36 re-
        -- deriving the same approval). Once a row holds a non-NULL,
        -- non-'pending' review_state, only accept an incoming write that is
        -- ALSO non-NULL/non-'pending' (a real forward transition); an
        -- incoming NULL/'pending' is exactly the stale-snapshot shape and is
        -- discarded. Deliberate resets back to 'pending' (#1180's wedged-
        -- review repair, `coord bounce`'s review reset) go through their own
        -- scoped single-row UPDATEs, not this whole-board upsert, so they are
        -- unaffected by this guard.
        review_state = CASE
            WHEN assignments.review_state IS NOT NULL
                 AND assignments.review_state != 'pending'
                 AND (excluded.review_state IS NULL OR excluded.review_state = 'pending')
            THEN assignments.review_state
            ELSE excluded.review_state
        END,
        review_of_assignment_id = excluded.review_of_assignment_id,
        review_target      = excluded.review_target,
        unreachable_count  = excluded.unreachable_count,
        plan               = excluded.plan,
        model              = excluded.model,
        files_allowed      = excluded.files_allowed,
        files_forbidden    = excluded.files_forbidden,
        required_gates     = excluded.required_gates,
        review_iteration   = excluded.review_iteration,
        review_posted_at   = COALESCE(
            excluded.review_posted_at, assignments.review_posted_at),
        review_verdict     = COALESCE(excluded.review_verdict, assignments.review_verdict),
        -- #1456: once an override is recorded, preserve it.  A later upsert
        -- from a path that doesn't know about the override (agent reload, thin
        -- client round-trip) must never erase the reviewer's original verdict —
        -- that would restore exactly the silent-rewrite behaviour #1456 fixed.
        review_verdict_original = COALESCE(
            excluded.review_verdict_original, assignments.review_verdict_original),
        review_verdict_override_reason = COALESCE(
            excluded.review_verdict_override_reason,
            assignments.review_verdict_override_reason),
        -- #821: once a review_head_sha is recorded, preserve it; a later
        -- upsert without the SHA (e.g. from an older code path) must not
        -- erase a captured value.
        review_head_sha    = COALESCE(
            excluded.review_head_sha, assignments.review_head_sha),
        -- #1475: same COALESCE-preserve pattern as review_head_sha above —
        -- a later upsert without the patch-id (older code path, agent
        -- reload) must not erase a captured value.
        review_patch_id    = COALESCE(
            excluded.review_patch_id, assignments.review_patch_id),
        -- #1476: scoped-re-review audit trail. review_scoped defaults to 0,
        -- not NULL, so plain COALESCE (which only fires on NULL) can't be
        -- used to "preserve once set" the way it is for the NULL-default
        -- text columns above — a legitimate incoming 0 would COALESCE right
        -- through. The CASE spells out the actual intent instead: once a row
        -- is marked scoped, a later upsert (older code path, agent reload)
        -- can never un-mark it. review_scope_base_sha IS NULL-default text,
        -- so it keeps the ordinary COALESCE-preserve pattern.
        review_scoped      = CASE
            WHEN assignments.review_scoped = 1 THEN 1 ELSE excluded.review_scoped END,
        review_scope_base_sha = COALESCE(
            excluded.review_scope_base_sha, assignments.review_scope_base_sha),
        -- #4029: same COALESCE-preserve pattern as review_scope_base_sha
        -- above — set once at dispatch, never changed again; a later
        -- upsert without it (older code path, agent reload) must not
        -- erase it.
        review_scoped_work_id = COALESCE(
            excluded.review_scoped_work_id, assignments.review_scoped_work_id),
        -- #208: cost_usd is set once at completion.  COALESCE so a re-load
        -- of the same row from an agent that doesn't know the cost
        -- doesn't blow away a previously-captured value.
        cost_usd           = COALESCE(excluded.cost_usd, assignments.cost_usd),
        -- #252: same pattern — once a worker has emitted a smoke-test
        -- list, a later upsert without one (e.g. agent reload) can't
        -- erase it.
        smoke_tests        = COALESCE(excluded.smoke_tests, assignments.smoke_tests),
        -- #324: once a provider_name is recorded at dispatch, a later
        -- upsert without one (e.g. agent reload) must not clear it.
        provider_name      = COALESCE(excluded.provider_name, assignments.provider_name),
        -- #1956: once verdict provenance is recorded (a single-row seam
        -- write — issue_store._persist_verdict_source, never this whole-
        -- board upsert itself), a later upsert from a path that doesn't
        -- know about it (agent reload, thin-client round-trip) must not
        -- erase it — same COALESCE-preserve pattern as review_verdict_
        -- original/review_verdict_override_reason above, for the same
        -- reason: a provenance-bearing column is written once and audited,
        -- never silently reverted.
        verdict_source        = COALESCE(
            excluded.verdict_source, assignments.verdict_source),
        verdict_source_reason = COALESCE(
            excluded.verdict_source_reason, assignments.verdict_source_reason),
        -- #1649 review: same COALESCE-preserve pattern as provider_name
        -- above — a later whole-board upsert from a path that doesn't know
        -- about the reroute reason (agent reload, thin-client round-trip)
        -- must not erase a value `record_dispatched`/`record_dispatched_
        -- assignment` already recorded for this row.
        model_reason          = COALESCE(excluded.model_reason, assignments.model_reason)
"""


#: The dispatch upsert (#3083: hoisted out of
#: :func:`_record_dispatched_assignment_local`'s inner ``_write()`` so
#: ``tests/test_sql_dialect.py`` can assert on the statement text itself --
#: this is the statement whose 21 parameters reached psycopg as 17
#: placeholders, and the one whose ``DO UPDATE SET`` Postgres refused as
#: ambiguous. A constant is testable; a literal three frames deep inside a
#: closure is not.)
_DISPATCHED_UPSERT_SQL = """INSERT INTO assignments (
            assignment_id, machine_name, repo_name, repo_github,
            issue_number, issue_title, status, type, briefing,
            files_allowed, model, dispatched_at, review_of_assignment_id,
            review_target, required_gates, review_iteration,
            provider_name, branch, for_issue_number, driven_by,
            dispatched_by_assignment_id, model_reason
        ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            -- #1553: a follow-up dispatched off another assignment (review,
            -- smoke, [fix-N], retry, pr-helper) inherits that parent's
            -- oracle-loop slice attribution when it didn't set one itself.
            -- Without this, only the originating `test-author` row knows
            -- which CHILD issue the work is for and every derived row falls
            -- back to the milestone's tracking issue — which is exactly the
            -- "child's Pipeline row shows no activity while 6 sessions run"
            -- bug. Done as a correlated subquery rather than a Python lookup
            -- so it costs no extra round trip and covers BOTH write paths
            -- (the daemon's `/dispatched` handler calls this same function
            -- server-side). NULL parent / no parent row / non-slice parent
            -- all resolve to NULL, so ordinary work is untouched.
            COALESCE(?, (
                SELECT p.for_issue_number FROM assignments p
                WHERE p.assignment_id = ?
            )),
            ?, ?, ?)
        ON CONFLICT(assignment_id) DO UPDATE SET
            status = 'running',
            machine_name = excluded.machine_name,
            repo_github = excluded.repo_github,
            type = excluded.type,
            briefing = excluded.briefing,
            model = excluded.model,
            dispatched_at = excluded.dispatched_at,
            review_of_assignment_id = excluded.review_of_assignment_id,
            review_target = excluded.review_target,
            required_gates = excluded.required_gates,
            review_iteration = excluded.review_iteration,
            -- #3083: the stored-value half of every COALESCE below is
            -- qualified `assignments.<col>` -- see _UPSERT_SQL's matching
            -- note. A bare column name inside `DO UPDATE SET` is ambiguous
            -- between the target row and `excluded`; Postgres refuses the
            -- statement, SQLite silently picks the target.
            --
            -- #324: COALESCE so a retry/re-dispatch doesn't clear a
            -- previously-recorded provider_name from the original dispatch.
            provider_name = COALESCE(excluded.provider_name, assignments.provider_name),
            -- #557: COALESCE so a re-dispatch doesn't clear a branch that
            -- finalize already wrote (mark_notified sets branch on completion).
            branch = COALESCE(excluded.branch, assignments.branch),
            -- #1084: COALESCE so a re-dispatch/reload doesn't clear the JIT
            -- per-issue correlation already recorded for this assignment.
            for_issue_number = COALESCE(
                excluded.for_issue_number, assignments.for_issue_number),
            -- #1499: COALESCE so a re-dispatch/reload doesn't clear the
            -- drive provenance already recorded for this assignment.
            driven_by = COALESCE(excluded.driven_by, assignments.driven_by),
            -- #2417: COALESCE so a re-dispatch/reload doesn't clear the
            -- calling-worker provenance already recorded for this
            -- assignment.
            dispatched_by_assignment_id = COALESCE(
                excluded.dispatched_by_assignment_id,
                assignments.dispatched_by_assignment_id
            ),
            -- #1649 review: COALESCE so a retry/re-dispatch doesn't clear a
            -- previously-recorded reroute reason from the original dispatch
            -- — same pattern as provider_name above.
            model_reason = COALESCE(excluded.model_reason, assignments.model_reason)"""


# ── Session ───────────────────────────────────────────────────────────────────

def write_session_start() -> None:
    """Record session start with clean_shutdown=False."""
    conn = get_connection()
    started_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    sql.execute(conn,
        """INSERT INTO sessions (started_at, clean_shutdown)
           VALUES (?, 0)""",
        (started_at,),
    )
    conn.commit()


def write_session_end(
    *,
    completed_ids: list[str],
    issues_closed: list[int],
    total_cost_usd: float,
) -> None:
    """Record session end with clean_shutdown=True and summary stats."""
    conn = get_connection()
    ended_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    # Find the latest session row; update it or insert if none
    row = sql.execute(conn,
        "SELECT id, started_at FROM sessions ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row:
        sql.execute(conn,
            """UPDATE sessions SET
               ended_at = ?, clean_shutdown = 1,
               completed_this_session = ?, issues_closed = ?,
               total_cost_usd = ?
               WHERE id = ?""",
            (
                ended_at,
                json.dumps(completed_ids),
                json.dumps(issues_closed),
                total_cost_usd,
                row["id"],
            ),
        )
    else:
        sql.execute(conn,
            """INSERT INTO sessions
               (ended_at, clean_shutdown, completed_this_session,
                issues_closed, total_cost_usd)
               VALUES (?, 1, ?, ?, ?)""",
            (ended_at, json.dumps(completed_ids), json.dumps(issues_closed),
             total_cost_usd),
        )
    conn.commit()


def load_session() -> dict | None:
    """Load the latest session record.  Returns None if no session exists."""
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT * FROM sessions ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    result: dict = {
        "started_at": d.get("started_at"),
        "clean_shutdown": bool(d.get("clean_shutdown")),
    }
    if d.get("ended_at"):
        result["ended_at"] = d["ended_at"]
    if d.get("completed_this_session") is not None:
        result["completed_this_session"] = json.loads(d["completed_this_session"])
    if d.get("issues_closed") is not None:
        result["issues_closed"] = json.loads(d["issues_closed"])
    if d.get("total_cost_usd") is not None:
        result["total_cost_usd"] = d["total_cost_usd"]
    return result


# ── Proposals ─────────────────────────────────────────────────────────────────

def save_proposals(proposals: list[Proposal]) -> Path:
    """Persist the current proposal list (replaces previous list)."""
    conn = get_connection()
    with conn:
        sql.execute(conn, "DELETE FROM proposals")
        for p in proposals:
            sql.execute(conn,
                """INSERT INTO proposals
                   (id, machine_name, repo_name, issue_number, issue_title,
                    rationale, files_likely, briefing, model, type, required_gates)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    p.id, p.machine_name, p.repo_name, p.issue_number,
                    p.issue_title, p.rationale,
                    json.dumps(list(p.files_likely)),
                    p.briefing, p.model, p.type,
                    json.dumps(list(p.required_gates)),
                ),
            )
    return sys.modules[__name__].PROPOSALS_FILE  # Return legacy path for callers that check it


def load_proposals() -> list[Proposal]:
    """Return all pending proposals."""
    conn = get_connection()
    rows = sql.execute(conn, "SELECT * FROM proposals ORDER BY id").fetchall()
    return [
        Proposal(
            id=row["id"],
            machine_name=row["machine_name"],
            repo_name=row["repo_name"],
            issue_number=row["issue_number"],
            issue_title=row["issue_title"],
            rationale=row["rationale"] or "",
            files_likely=_json_loads(row["files_likely"]) or [],
            briefing=row["briefing"] or "",
            model=row["model"],
            type=row["type"] or "work",
            required_gates=_json_loads(row["required_gates"]) or [],
        )
        for row in rows
    ]


def clear_proposals() -> None:
    """Delete all pending proposals."""
    conn = get_connection()
    sql.execute(conn, "DELETE FROM proposals")
    conn.commit()


# ── Split proposals ───────────────────────────────────────────────────────────

def save_split_proposals(splits: list[SplitProposal]) -> Path:
    """Persist the current split-proposal list (replaces previous list)."""
    conn = get_connection()
    with conn:
        sql.execute(conn, "DELETE FROM split_chunks")
        sql.execute(conn, "DELETE FROM split_proposals")
        for s in splits:
            sql.execute(conn,
                """INSERT INTO split_proposals
                   (id, repo_name, issue_number, issue_title, rationale)
                   VALUES (?, ?, ?, ?, ?)""",
                (s.id, s.repo_name, s.issue_number, s.issue_title, s.rationale),
            )
            for chunk in s.chunks:
                sql.execute(conn,
                    """INSERT INTO split_chunks
                       (split_proposal_id, title, scope, files_likely)
                       VALUES (?, ?, ?, ?)""",
                    (s.id, chunk.title, chunk.scope, json.dumps(list(chunk.files_likely))),
                )
    return sys.modules[__name__].SPLITS_FILE


def load_split_proposals() -> list[SplitProposal]:
    """Return all pending split proposals."""
    conn = get_connection()
    rows = sql.execute(conn, "SELECT * FROM split_proposals ORDER BY id").fetchall()
    result = []
    for row in rows:
        chunks = sql.execute(conn,
            "SELECT * FROM split_chunks WHERE split_proposal_id = ? ORDER BY id",
            (row["id"],),
        ).fetchall()
        result.append(
            SplitProposal(
                id=row["id"],
                repo_name=row["repo_name"],
                issue_number=row["issue_number"],
                issue_title=row["issue_title"],
                rationale=row["rationale"] or "",
                chunks=[
                    SplitChunk(
                        title=c["title"],
                        scope=c["scope"],
                        files_likely=_json_loads(c["files_likely"]) or [],
                    )
                    for c in chunks
                ],
            )
        )
    return result


def clear_split_proposals() -> None:
    """Delete all split proposals and their chunks."""
    conn = get_connection()
    with conn:
        sql.execute(conn, "DELETE FROM split_chunks")
        sql.execute(conn, "DELETE FROM split_proposals")


# ── Native tranche rows (#4129/#4199) ─────────────────────────────────────────
#
# Persistence only -- nothing here dispatches, merges, tests or reviews
# anything. See `coord.models.TrancheRow`'s docstring for the row shape the
# sibling slices (#4200/#4201/#4202) will build against.


def save_tranche_row(row: TrancheRow) -> int:
    """Insert or update a native tranche row and return its id.

    ``row.id is None`` inserts a new row; any other value updates the
    existing row at that id in place. Either way, ``row.children`` is
    written wholesale -- existing children for this row are deleted and
    reinserted, the same delete-all/reinsert posture
    :func:`save_split_proposals` already uses for ``split_chunks`` -- since
    there is no stable per-child identity yet for a partial update to key
    on.

    Wrapped in :func:`coord.db.retry_on_locked` like every other write in
    this module: a transient SQLite lock from a concurrent writer resolves
    instead of raising.
    """

    def _write() -> int:
        conn = get_connection()
        with conn:
            if row.id is None:
                row_id = int(
                    sql.insert_returning_id(
                        conn,
                        "INSERT INTO tranche_rows "
                        "(repo_name, issue_number, issue_title, base_sha, state, "
                        " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            row.repo_name,
                            row.issue_number,
                            row.issue_title,
                            row.base_sha,
                            row.state,
                            row.created_at if row.created_at is not None else time.time(),
                        ),
                        pk_column="id",
                    )
                )
            else:
                row_id = int(row.id)
                sql.execute(conn,
                    "UPDATE tranche_rows SET repo_name = ?, issue_number = ?, "
                    "issue_title = ?, base_sha = ?, state = ?, created_at = ? "
                    "WHERE id = ?",
                    (
                        row.repo_name,
                        row.issue_number,
                        row.issue_title,
                        row.base_sha,
                        row.state,
                        row.created_at,
                        row_id,
                    ),
                )
            sql.execute(
                conn, "DELETE FROM tranche_children WHERE tranche_row_id = ?", (row_id,)
            )
            for child in row.children:
                sql.execute(conn,
                    "INSERT INTO tranche_children "
                    "(tranche_row_id, issue_number, repo_name, title, state, result) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        row_id,
                        child.issue_number,
                        child.repo_name,
                        child.title,
                        child.state,
                        json.dumps(child.result) if child.result is not None else None,
                    ),
                )
        return row_id

    return retry_on_locked(_write)


def _tranche_row_from_sql_row(conn: Any, sql_row: Any) -> TrancheRow:
    """Build a :class:`TrancheRow` (with its children) from one
    ``tranche_rows`` row -- shared by every load function below so there is
    exactly one place that maps the SQL shape onto the dataclass."""
    child_rows = sql.execute(conn,
        "SELECT * FROM tranche_children WHERE tranche_row_id = ? ORDER BY id",
        (sql_row["id"],),
    ).fetchall()
    return TrancheRow(
        id=sql_row["id"],
        repo_name=sql_row["repo_name"],
        issue_number=sql_row["issue_number"],
        issue_title=sql_row["issue_title"] or "",
        base_sha=sql_row["base_sha"] or "",
        state=sql_row["state"] or "pending",
        created_at=sql_row["created_at"],
        children=[
            TrancheChild(
                issue_number=c["issue_number"],
                repo_name=c["repo_name"],
                title=c["title"] or "",
                state=c["state"] or "pending",
                result=_json_loads(c["result"]),
            )
            for c in child_rows
        ],
    )


def load_tranche_row(row_id: int) -> TrancheRow | None:
    """Return the tranche row with id *row_id*, or ``None`` if it doesn't
    exist."""
    conn = get_connection()
    sql_row = sql.execute(
        conn, "SELECT * FROM tranche_rows WHERE id = ?", (row_id,)
    ).fetchone()
    if sql_row is None:
        return None
    return _tranche_row_from_sql_row(conn, sql_row)


def load_tranche_rows_for_issue(repo_name: str, issue_number: int) -> list[TrancheRow]:
    """Return every tranche row filed for one parent issue, oldest first."""
    conn = get_connection()
    rows = sql.execute(conn,
        "SELECT * FROM tranche_rows WHERE repo_name = ? AND issue_number = ? "
        "ORDER BY id",
        (repo_name, issue_number),
    ).fetchall()
    return [_tranche_row_from_sql_row(conn, r) for r in rows]


def load_tranche_rows_in_states(states: Sequence[str]) -> list[TrancheRow]:
    """Return every tranche row whose ``state`` is one of *states*, oldest
    id first.

    The read a periodic tick needs: "which rows still have a step left to
    take" (see :func:`coord.drive_queue.tranche_rows_ready_to_advance` for
    which states those are). Returns ``[]`` for an empty *states* rather
    than every row -- an empty filter means "nothing selected", never
    "select all".
    """
    if not states:
        return []
    conn = get_connection()
    placeholders = ", ".join("?" for _ in states)
    rows = sql.execute(conn,
        f"SELECT * FROM tranche_rows WHERE state IN ({placeholders}) ORDER BY id",
        tuple(states),
    ).fetchall()
    return [_tranche_row_from_sql_row(conn, r) for r in rows]


def delete_tranche_row(row_id: int) -> None:
    """Delete a tranche row and its children. A no-op if *row_id* doesn't
    exist."""
    conn = get_connection()
    with conn:
        sql.execute(conn, "DELETE FROM tranche_children WHERE tranche_row_id = ?", (row_id,))
        sql.execute(conn, "DELETE FROM tranche_rows WHERE id = ?", (row_id,))


# ── Ride-along members (#4243 part 7) ──────────────────────────────────────
#
# Persistence only -- see `coord.models.RideAlongMember`'s docstring for the
# member shape and lifecycle, and `coord.commands.drive_queue`'s pre-start
# hook for what actually proposes/saves/settles a bundle. Unlike
# `tranche_rows`/`tranche_children`, there is no separate "bundle row" --
# the bundle's own identity is the anchor's drive-queue row, keyed on
# `anchor_repo`/`anchor_issue`, so every function here is keyed on that pair
# directly rather than on a row id.


def save_ride_along(
    anchor_repo: str, anchor_issue: int, members: Sequence[RideAlongMember]
) -> None:
    """Replace every `ride_along_members` row for (*anchor_repo*,
    *anchor_issue*) with *members* -- delete-all/reinsert, the same posture
    :func:`save_tranche_row` takes for `tranche_children`, since there is no
    stable per-member identity yet for a partial update to key on.

    Wrapped in :func:`coord.db.retry_on_locked` like every other write in
    this module: a transient SQLite lock from a concurrent writer resolves
    instead of raising.
    """

    def _write() -> None:
        conn = get_connection()
        with conn:
            sql.execute(
                conn,
                "DELETE FROM ride_along_members WHERE anchor_repo = ? AND anchor_issue = ?",
                (anchor_repo, anchor_issue),
            )
            for member in members:
                sql.execute(
                    conn,
                    "INSERT INTO ride_along_members "
                    "(anchor_repo, anchor_issue, member_issue, title, position, "
                    " state, reason, created_at, original_after, original_position) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        anchor_repo,
                        anchor_issue,
                        member.member_issue,
                        member.title,
                        member.position,
                        member.state,
                        member.reason,
                        member.created_at if member.created_at is not None else time.time(),
                        json.dumps(list(member.original_after))
                        if member.original_after is not None
                        else None,
                        member.original_position,
                    ),
                )

    retry_on_locked(_write)


def _ride_along_member_from_sql_row(sql_row: Any) -> RideAlongMember:
    """Build a :class:`RideAlongMember` from one ``ride_along_members`` row
    -- shared by every load function below so there is exactly one place
    that maps the SQL shape onto the dataclass."""
    original_after = _json_loads(sql_row["original_after"])
    return RideAlongMember(
        id=sql_row["id"],
        anchor_repo=sql_row["anchor_repo"],
        anchor_issue=sql_row["anchor_issue"],
        member_issue=sql_row["member_issue"],
        title=sql_row["title"] or "",
        position=sql_row["position"] or 0,
        state=sql_row["state"] or "riding",
        reason=sql_row["reason"] or "",
        created_at=sql_row["created_at"],
        original_after=tuple(original_after) if original_after is not None else None,
        original_position=sql_row["original_position"],
    )


def load_ride_along_for_anchor(repo_name: str, issue_number: int) -> list[RideAlongMember]:
    """Every member bundled onto (*repo_name*, *issue_number*)'s own
    ride-along, oldest id first -- `[]` when nothing was ever bundled onto
    it."""
    conn = get_connection()
    rows = sql.execute(
        conn,
        "SELECT * FROM ride_along_members WHERE anchor_repo = ? AND anchor_issue = ? "
        "ORDER BY id",
        (repo_name, issue_number),
    ).fetchall()
    return [_ride_along_member_from_sql_row(r) for r in rows]


def riding_members_for_anchor(repo_name: str, issue_number: int) -> list[RideAlongMember]:
    """(*repo_name*, *issue_number*)'s own ride-along members that are still
    actively bundled onto this leg -- ``state="riding"`` only, ordered by
    `position` (the member's index in `RideAlongProposal.ordered_issue_numbers`,
    the dependency order the anchor's leg is meant to work through them in)
    rather than :func:`load_ride_along_for_anchor`'s raw ``ORDER BY id``.

    #4246 review: the ONE place "which members is this leg carrying" is
    answered, shared by `coord.dispatch`'s Work-briefing ``## Riding
    along`` section and `coord.review`'s PR-body closing-keyword lines --
    a `"released"` member (one whose bundle never landed, see
    `RideAlongMember`'s docstring) is excluded from both, so a transient
    `gh` failure that leaves a member released before a retried PR-open can
    no longer make the PR close an issue nobody implemented.
    """
    return sorted(
        (m for m in load_ride_along_for_anchor(repo_name, issue_number) if m.state == "riding"),
        key=lambda m: m.position,
    )


def load_riding_members(states: Sequence[str]) -> list[RideAlongMember]:
    """Every `ride_along_members` row whose ``state`` is one of *states*,
    oldest id first, across every anchor -- the read a periodic tick needs
    to settle/release a bundle or render `coord drive-queue status`'s
    ride-along block. Returns `[]` for an empty *states* rather than every
    row, the same "empty filter means nothing selected" rule
    :func:`load_tranche_rows_in_states` uses.
    """
    if not states:
        return []
    conn = get_connection()
    placeholders = ", ".join("?" for _ in states)
    rows = sql.execute(
        conn,
        f"SELECT * FROM ride_along_members WHERE state IN ({placeholders}) ORDER BY id",
        tuple(states),
    ).fetchall()
    return [_ride_along_member_from_sql_row(r) for r in rows]


def set_ride_along_state(repo_name: str, anchor_issue: int, state: str) -> None:
    """Transition every member of (*repo_name*, *anchor_issue*)'s own
    ride-along bundle to *state* in one write -- the whole bundle settles
    or releases together, never member-by-member (see `coord.models.
    RideAlongMember`'s docstring for the three states).

    Wrapped in :func:`coord.db.retry_on_locked`, same posture as every
    other write in this section.
    """

    def _write() -> None:
        conn = get_connection()
        with conn:
            sql.execute(
                conn,
                "UPDATE ride_along_members SET state = ? WHERE anchor_repo = ? "
                "AND anchor_issue = ?",
                (state, repo_name, anchor_issue),
            )

    retry_on_locked(_write)


# ── Dispatched-assignment ledger ──────────────────────────────────────────────

def load_dispatched() -> list[dict]:
    """Return dispatched assignments as dicts matching the old JSON ledger format.

    Only returns rows that were explicitly dispatched (``dispatched_at IS NOT
    NULL``).  Assignments inserted solely via :func:`save_board` (e.g. created
    directly in tests without going through the dispatch path) are excluded.

    **Daemon-aware (#1493):** when a ``board_service`` is configured the local
    SQLite is empty/stale — the canonical assignments live on the daemon.
    Reads them from the ``GET /board`` payload (mirrors
    :func:`load_done_reviews_needing_post`'s #905 remote path) so thin-client
    callers (``coord log``/``reattach``/``wait``, ``coord sessions``,
    ``coord status``, the dashboard) see the real dispatched set instead of an
    empty list. Falls back to the local DB on the daemon host (no
    ``board_service``) or on fetch failure.
    """
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_board_payload  # noqa: PLC0415

            payload = fetch_board_payload(svc)
            results = [
                _dispatched_dict_from_payload(a)
                for a in payload.get("assignments", [])
                if a.get("dispatched_at")
            ]
            results.sort(key=lambda d: d.get("dispatched_at") or 0)
            return results
        except Exception:  # noqa: BLE001 — daemon unreachable → local fallback
            pass
    return _load_dispatched_local()


def _dispatched_dict_from_payload(a: dict) -> dict:
    """Build a :func:`load_dispatched`-shaped dict from a ``/board`` payload row.

    Mirrors :func:`_row_to_dispatched_dict`'s field set exactly (including the
    #846/#1137 ``review_iteration``/``provider_name`` fields downstream
    consumers such as ``coord.notify.detect_needs_attention`` and
    ``attention_signal`` rely on) so the remote and local paths are
    indistinguishable to callers.
    """
    return {
        "assignment_id": a.get("assignment_id"),
        "machine_name": a.get("machine_name", ""),
        "repo_name": a.get("repo_name", ""),
        "repo_github": a.get("repo_github"),
        "issue_number": a.get("issue_number", 0),
        "issue_title": a.get("issue_title", ""),
        "files_likely": a.get("files_allowed") or [],
        "briefing": a.get("briefing") or "",
        "model": a.get("model"),
        "type": a.get("type", "work"),
        "required_gates": a.get("required_gates") or [],
        "dispatched_at": a.get("dispatched_at"),
        "review_of_assignment_id": a.get("review_of_assignment_id"),
        "review_target": a.get("review_target"),
        "status": a.get("status"),
        "review_iteration": a.get("review_iteration", 0) or 0,
        "provider_name": a.get("provider_name"),
        # #1499: durable drive provenance; None for a hand `coord assign`.
        "driven_by": a.get("driven_by"),
        # #2417: the calling worker's own assignment id, when this row was
        # dispatched from INSIDE another worker's turn. None for a hand or
        # coordinator/brain dispatch.
        "dispatched_by_assignment_id": a.get("dispatched_by_assignment_id"),
    }


def _load_dispatched_local() -> list[dict]:
    """Local-DB read for :func:`load_dispatched`.

    Used on the daemon host (local DB is canonical) or as the offline
    fallback.
    """
    conn = get_connection()
    rows = sql.execute(conn,
        "SELECT * FROM assignments WHERE dispatched_at IS NOT NULL ORDER BY dispatched_at"
    ).fetchall()
    return [_row_to_dispatched_dict(row) for row in rows]


def _row_to_dispatched_dict(row: object) -> dict:
    d = dict(row)
    return {
        "assignment_id": d.get("assignment_id"),
        "machine_name": d.get("machine_name", ""),
        "repo_name": d.get("repo_name", ""),
        "repo_github": d.get("repo_github"),
        "issue_number": d.get("issue_number", 0),
        "issue_title": d.get("issue_title", ""),
        "files_likely": _json_loads(d.get("files_allowed")) or [],
        "briefing": d.get("briefing") or "",
        "model": d.get("model"),
        "type": d.get("type", "work"),
        "required_gates": _json_loads(d.get("required_gates")) or [],
        "dispatched_at": d.get("dispatched_at"),
        "review_of_assignment_id": d.get("review_of_assignment_id"),
        "review_target": d.get("review_target"),
        "status": d.get("status"),
        # #846: needed by coord.notify.detect_needs_attention's non-convergence
        # check (>= pipeline.convergence_rounds fix/review rounds).
        "review_iteration": d.get("review_iteration", 0) or 0,
        # #1137: needed by attention_signal's interactive-fix-session
        # discriminator (type="work" + provider_name="claude-pty" +
        # review_of_assignment_id set) — was previously absent from this
        # dict even though the column is populated at dispatch time.
        "provider_name": d.get("provider_name"),
        # #1499: durable drive provenance; None for a hand `coord assign`.
        "driven_by": d.get("driven_by"),
        # #2417: the calling worker's own assignment id, when this row was
        # dispatched from INSIDE another worker's turn. None for a hand or
        # coordinator/brain dispatch.
        "dispatched_by_assignment_id": d.get("dispatched_by_assignment_id"),
    }


# ── Dispatch-target validation (#2087) ───────────────────────────────────────
#
# 2026-08-10: a scratch reproduction script called `record_dispatched` /
# `record_dispatched_assignment` directly against the DEFAULT state path
# (`~/.coord/coord.db`, the daemon host's canonical DB) with test-fixture
# values (`machine=laptop`, `repo=api`/`acme/api`) that name no real machine
# or repo. Nothing at the write layer objected: the CLI's own `coord assign`
# validates machine/repo against `coordinator.yml` (coord/commands/dispatch.py),
# but that is only ONE of many callers of these functions (mock_author.py,
# milestone_dispatch.py, dispatch_workers.py, the daemon's own
# `/dispatched-work` and `/dispatched` HTTP handlers below, ...) — a
# validated call site is not a validated system. The phantom `running` row
# then silently disabled `coord retry` for its (nonexistent) machine, read as
# a live busy signal blocking `coord release propagate`, and corrupted
# spend/time aggregates with fabricated token counts.
#
# `_validate_dispatch_target` is the single gate every writer now passes
# through — called from `_record_dispatched_local` and
# `_record_dispatched_assignment_local` (the "state._*_local waist" #33/#1041
# already hooks for the audit trail), not duplicated at each call site.


class UnknownDispatchTargetError(ValueError):
    """Raised by :func:`_validate_dispatch_target` when an assignment names a
    ``repo_name`` or ``machine_name`` that isn't in the loaded
    ``coordinator.yml`` (#2087). A :class:`ValueError` subclass so existing
    ``except ValueError`` handlers (e.g. the daemon's dispatch endpoints,
    which already map ``ValueError`` from bad request bodies to HTTP 400)
    treat this as the client-input error it is, not a server-side write
    failure.
    """


def _dispatch_target_config():
    """Seam: the :class:`~coord.config.Config` to validate a dispatch
    write's ``repo_name``/``machine_name`` against, or ``None`` to skip
    validation entirely.

    Production (unmocked) always loads the real ``coordinator.yml`` via
    :func:`coord.config.load` — never ``None`` — so a stray reproduction
    script hitting the default state path gets the exact same refusal a real
    dispatch would.

    Tests default this to ``None`` (validation skipped) via conftest.py's
    autouse ``_no_dispatch_target_validation`` fixture: without it, every
    test in this suite that calls ``record_dispatched`` /
    ``record_dispatched_assignment`` would depend on whichever real
    ``~/.coord/coordinator.yml`` happens to exist on the machine running
    pytest, instead of the ad hoc fixture repo/machine names the suite
    actually uses — exactly the class of non-hermetic coupling
    ``_no_board_service`` / ``_no_real_agent_venv`` already exist to
    prevent. Tests exercising #2087's gate itself monkeypatch this seam
    back to a real (or fixture) ``Config``.
    """
    from coord import config as _config  # noqa: PLC0415

    return _config.load()


def _validate_dispatch_target(
    *, repo_name: str, machine_name: str, config=None
) -> None:
    """Refuse to persist an assignment naming a repo/machine that isn't in
    the loaded ``coordinator.yml`` (#2087). Raises
    :class:`UnknownDispatchTargetError` naming the unknown value; a no-op
    when the resolved config opts out (``None``).

    Deliberately checks against the loaded config rather than a hardcoded
    machine/repo list — an ephemeral worker (e.g. an Azure box mid-provision)
    is legitimate the moment it's added to ``coordinator.yml``, same as any
    other machine. There is no bypass flag: if a real need to dispatch to an
    unregistered host ever shows up, that should be a deliberate, explicit
    opt-in added then — not a silently-permissive default now.

    ``config``, when given, is used AS-IS — no reload. This lets a caller
    that already holds an authoritative, request-scoped
    :class:`~coord.config.Config` (the daemon's HTTP handlers, which
    `build_app` closes over one already-loaded `config`) pass it straight
    through instead of this function falling back to
    :func:`_dispatch_target_config`'s independent `coord.config.load()`
    (#2087 review, non-blocking finding 1). Two reasons that matters beyond
    the redundant disk I/O on every dispatch write: (1) `coordinator.yml`
    edits require a `coord-serve` restart to take effect for the rest of the
    daemon's request handling (documented deploy gotcha) — an independently
    reloaded config here would see an edited file immediately, opening a
    narrow window where the validation gate and the rest of the daemon
    momentarily disagree about what's configured; (2) it's simply the
    correct semantics — validate against the config that will actually
    govern this request, not a freshly re-read one that might differ by the
    time the read completes. Callers without a ready-loaded Config in scope
    (CLI writers, tests) omit it and fall back to
    :func:`_dispatch_target_config`'s seam, unchanged from before.
    """
    cfg = config if config is not None else _dispatch_target_config()
    if cfg is None:
        return
    if cfg.repo(repo_name) is None:
        raise UnknownDispatchTargetError(
            f"refusing to persist assignment: repo {repo_name!r} is not in "
            f"coordinator.yml (have: {sorted(r.name for r in cfg.repos)})"
        )
    if not any(m.name == machine_name for m in cfg.machines):
        raise UnknownDispatchTargetError(
            f"refusing to persist assignment: machine {machine_name!r} is "
            f"not a configured machine in coordinator.yml (have: "
            f"{sorted(m.name for m in cfg.machines)})"
        )


# ── Daemon routing (#590 Phase 2) ────────────────────────────────────────────
#
# When ``board_service`` is set (a thin client over Tailscale), an assignment
# dispatched from this box must land on the daemon's shared DB, not the client's
# local ``coord.db`` — otherwise the new row never reaches the board everyone
# else sees and the launch is invisible.  ``record_dispatched`` /
# ``record_dispatched_assignment`` / ``record_test_verdict`` become thin routing
# wrappers over ``_*_local``; the daemon endpoints call the ``_local`` form
# directly so a daemon can never recurse back out over HTTP.  ``board_service``
# unset → the ``_local`` path runs unchanged (no regression).


def _board_service():  # -> ServiceConfig | None
    # #749: delegates to coord.board_service.resolve() rather than importing
    # coord.client directly — coord.state's outward coupling now goes through
    # the one board_service facade.
    return _board_service_resolve()


def _thin_client_local_board_guard(fn_name: str) -> None:
    """Warn (or raise in strict mode) when a thin client touches the local board.

    Fires only when ``_board_service()`` is set (thin-client mode).  A no-op
    on the daemon host where the local DB is canonical.

    **Default behaviour (non-breaking):** emits a ``UserWarning`` via
    :func:`warnings.warn` *and* :func:`logging.warning`, both carrying
    the ``#615`` tag and a caller-identifying frame so the ``coord.cli``
    command that still reads/writes the local board can be pinpointed.

    **Strict mode (``COORD_STRICT_LOCAL_BOARD=1``):** raises
    :class:`RuntimeError` so CI / a deliberate audit run surfaces every
    remaining offender as a hard failure.

    This is "option B" debt instrumentation for #615: run the coordinator
    on a thin client, watch what lights up, then migrate each offending
    ``save_board`` / ``load_board`` / ``build_board`` call to a
    daemon-routed path incrementally.
    """
    if _board_service() is None:
        return  # daemon host — local DB IS canonical; guard is a no-op

    # Walk the call stack to find the most informative caller frame.
    # Prefer frames from coord.cli so the message names the subcommand.
    caller_info = "<unknown>"
    try:
        state_module = __name__  # "coord.state"
        best: inspect.FrameInfo | None = None
        for fi in inspect.stack()[2:]:  # skip this fn + the board fn that called us
            mod = fi.frame.f_globals.get("__name__", "")
            if mod == state_module:
                continue  # still inside coord.state — keep looking
            if best is None:
                best = fi  # first frame outside coord.state
            if "cli" in mod:
                best = fi  # prefer coord.cli frames; keep going in case of deeper
                break
        if best is not None:
            caller_info = (
                f"{best.frame.f_globals.get('__name__', '?')}.{best.function}"
                f" ({Path(best.filename).name}:{best.lineno})"
            )
    except Exception:  # noqa: BLE001 — introspection must never break a command
        pass

    action = "wrote" if "save" in fn_name else "read"
    msg = (
        f"#615: {fn_name}() {action} the local board on a thin client — "
        f"this command is not yet daemon-routed; its effect will NOT reach "
        f"the daemon. Caller: {caller_info}."
    )

    if os.environ.get("COORD_STRICT_LOCAL_BOARD", "").strip() == "1":
        raise RuntimeError(msg)

    # Warn via both channels: warnings (capturable in tests / -W flags) and
    # logging (shows up in log files and structured output).
    # stacklevel=3: attributes the warning to the caller of save/load/build_board.
    warnings.warn(msg, UserWarning, stacklevel=3)
    _log.warning(msg)


def _dispatched_by_from_env() -> str | None:
    """The calling worker's own assignment id, if this process is running
    INSIDE a headless worker's turn (#2417).

    `COORD_ASSIGNMENT_ID` is set on a worker subprocess's own environment by
    `coord.agent._build_worker_env` (#2217) — so a `coord` CLI invocation
    the worker shells out to (e.g. `coord acceptance author` dispatching an
    independent test-author sibling, `coord fix <other-id>` escalating an
    unrelated assignment) inherits it automatically. A human typing the same
    command in their own shell never has it set, so this correctly returns
    `None` for a hand/coordinator dispatch.
    """
    return os.environ.get("COORD_ASSIGNMENT_ID") or None


def record_dispatched(
    *,
    assignment_id: str,
    proposal: Proposal,
    repo_github: str,
    provider_name: str | None = None,
    model_reason: str | None = None,
    unsatisfied_capabilities: list[str] | None = None,
) -> None:
    """Record a newly dispatched assignment — routes to the daemon when set."""
    # #2417: stamp the calling worker's own assignment id (if any) BEFORE
    # this crosses the HTTP boundary to a possibly-remote daemon — the env
    # var only exists on the machine/process that is actually dispatching,
    # never on the daemon host. Caller-supplied values (none of today's
    # callers set one explicitly) are left alone.
    if proposal.dispatched_by_assignment_id is None:
        proposal = replace(
            proposal, dispatched_by_assignment_id=_dispatched_by_from_env()
        )
    svc = _board_service()
    resp = _route_write(
        svc,
        "/dispatched-work",
        {
            "assignment_id": assignment_id,
            "proposal": asdict(proposal),
            "repo_github": repo_github,
            "provider_name": provider_name,
            "model_reason": model_reason,
            "unsatisfied_capabilities": list(unsatisfied_capabilities or []),
        },
    )
    if resp is not None:
        return
    _record_dispatched_local(
        assignment_id=assignment_id,
        proposal=proposal,
        repo_github=repo_github,
        provider_name=provider_name,
        model_reason=model_reason,
        unsatisfied_capabilities=unsatisfied_capabilities,
    )


def _record_dispatched_local(
    *,
    assignment_id: str,
    proposal: Proposal,
    repo_github: str,
    provider_name: str | None = None,
    model_reason: str | None = None,
    unsatisfied_capabilities: list[str] | None = None,
    config=None,
) -> None:
    """Record a newly dispatched assignment in the assignments table.

    Args:
        assignment_id: The agent-assigned ID from the dispatch response.
        proposal: The proposal that was dispatched.
        repo_github: The ``owner/repo`` GitHub identifier.
        provider_name: The *resolved* provider name (after the spec > repo >
            default precedence chain).  ``None`` for callers that predate
            #324 — the TUI shows the implicit default ("claude") when NULL.
        model_reason: #1649 review — WHY `provider_name`/`model` were
            overridden from what plan/label/pin resolution would otherwise
            have chosen (today only `coord approve`'s usage-gate reroute
            sets this). ``None`` for every other dispatch — see
            :attr:`coord.models.Assignment.model_reason`.
        unsatisfied_capabilities: #4147 — capabilities `coord.dispatch.
            route_work_by_capability` could not satisfy on any configured
            machine for this dispatch. ``None``/empty for every caller that
            isn't `type="work"` routed through that gate — see
            :attr:`coord.models.Assignment.unsatisfied_capabilities`.
        config: optional already-loaded :class:`~coord.config.Config` to
            validate against — see :func:`_validate_dispatch_target`'s
            docstring. The daemon's ``/dispatched-work`` handler passes its
            own in-scope config; other callers omit it.
    """
    # #2087: refuse before any side effect — see _validate_dispatch_target's
    # docstring for the incident this closes.
    _validate_dispatch_target(
        repo_name=proposal.repo_name,
        machine_name=proposal.machine_name,
        config=config,
    )

    # #706: compute the deterministic branch name at dispatch time so the row
    # is never branch=NULL.  Mirrors agent.py:1021 exactly:
    #   branch_name = existing_branch or f"issue-{issue_number}-{_slugify(issue_title)}"
    # where proposal.target_branch maps to existing_branch.
    from coord.agent import _slugify  # noqa: PLC0415

    branch = proposal.target_branch or (
        f"issue-{proposal.issue_number}-{_slugify(proposal.issue_title)}"
    )

    # #4233: a freshly-dispatched row has run zero phases and recorded no
    # fallback, so `derive_leg_mode` always reads "single" here regardless
    # of whether the issue carries `coord:workflow`/`ultracode`/
    # `coord:tranche` — the #3681 opt-in label decides what `coord.dispatch`
    # (`is_workflow_leg`) tells the worker to attempt, not what this column
    # records. This row's `mode` only moves to "workflow" once
    # `record_workflow_phase` observes a real review turn, or to
    # "workflow-degraded" if `record_mode_degraded` fires first — see both
    # docstrings and `coord.models.Assignment.mode`.
    mode = derive_leg_mode([], None)

    conn = get_connection()
    cur = sql.execute(conn,
        """INSERT INTO assignments (
            assignment_id, machine_name, repo_name, repo_github,
            issue_number, issue_title, status, type, briefing,
            files_allowed, model, dispatched_at, required_gates,
            provider_name, branch, driven_by, dispatched_by_assignment_id,
            model_reason, mode, unsatisfied_capabilities
        ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(assignment_id) DO NOTHING""",
        (
            assignment_id,
            proposal.machine_name,
            proposal.repo_name,
            repo_github,
            proposal.issue_number,
            proposal.issue_title,
            proposal.type,
            proposal.briefing,
            json.dumps(list(proposal.files_likely)),
            proposal.model,
            time.time(),
            json.dumps(list(proposal.required_gates)),
            provider_name,
            branch,
            proposal.driven_by,
            proposal.dispatched_by_assignment_id,
            model_reason,
            mode,
            json.dumps(list(unsatisfied_capabilities or [])),
        ),
    )
    conn.commit()
    if cur.rowcount > 0:
        # #1036 fix review finding 1: the INSERT above is a no-op on a
        # duplicate assignment_id (ON CONFLICT DO NOTHING) — e.g. a caller
        # retry after an ambiguous dispatch response, or two failed
        # dispatches colliding on the "pending" id fallback
        # (milestone_dispatch.py). Only audit when a row was actually
        # inserted, matching the rowcount-guard pattern used by
        # update_assignment_branch / mark_assignment_merged below.
        _record_audit(
            tier="business",
            category="dispatch",
            event_type="dispatched",
            # #1499: this is the path `coord drive`'s work stage goes
            # through (a plain, non-`--interactive` `coord assign`) — an
            # `actor="drive"` row here is what makes a drive-dispatched
            # Work assignment distinguishable from a hand `coord assign` in
            # the audit log alone, after the driver process has exited.
            actor="drive" if proposal.driven_by else "coordinator",
            summary=f"Dispatched {proposal.type} to {proposal.machine_name}: "
            f"{proposal.repo_name}#{proposal.issue_number}"
            # #2417: make the sibling-dispatch link visible in the default
            # (non-`--json`) `coord audit` table, not just in `details` —
            # this is what let coord-portal#119's dispatch of a test-author
            # sibling go unnoticed without grepping the raw worker transcript.
            + (
                f" (dispatched by assignment {proposal.dispatched_by_assignment_id})"
                if proposal.dispatched_by_assignment_id
                else ""
            ),
            repo=proposal.repo_name,
            issue=proposal.issue_number,
            assignment_id=assignment_id,
            machine=proposal.machine_name,
            details={
                "type": proposal.type,
                "branch": branch,
                "driven_by": proposal.driven_by,
                # #2417: surfaces "this was dispatched BY a worker's own
                # turn" directly in `coord audit`, without cross-referencing
                # the raw `claude -p` transcript for the printed "Dispatched
                # ... to ..." line.
                "dispatched_by_assignment_id": proposal.dispatched_by_assignment_id,
            },
        )


def record_dispatched_assignment(
    *,
    assignment: Assignment,
    repo_github: str,
) -> None:
    """Record a dispatched assignment — routes to the daemon when set."""
    # #2417: see record_dispatched's matching comment — must be stamped here,
    # on the dispatching process's own env, before the daemon HTTP hop.
    if assignment.dispatched_by_assignment_id is None:
        assignment = replace(
            assignment, dispatched_by_assignment_id=_dispatched_by_from_env()
        )
    svc = _board_service()
    resp = _route_write(
        svc, "/dispatched", {"assignment": asdict(assignment), "repo_github": repo_github}
    )
    if resp is not None:
        return
    _record_dispatched_assignment_local(assignment=assignment, repo_github=repo_github)


def _record_dispatched_assignment_local(
    *,
    assignment: Assignment,
    repo_github: str,
    config=None,
) -> None:
    """Record a dispatched assignment (review, smoke, retry) from an Assignment object.

    ``config``: optional already-loaded :class:`~coord.config.Config` to
    validate against — see :func:`_validate_dispatch_target`'s docstring.
    The daemon's ``/dispatched`` handler passes its own in-scope config;
    other callers omit it.
    """
    # #2087: refuse before any side effect — see _validate_dispatch_target's
    # docstring for the incident this closes.
    _validate_dispatch_target(
        repo_name=assignment.repo_name,
        machine_name=assignment.machine_name,
        config=config,
    )

    conn = get_connection()

    # #2538: this INSERT/commit is the one write in this function that's
    # actually load-bearing (unlike the best-effort `_record_audit` call
    # below it) — a concurrent writer (the daemon's own passive tick,
    # another `coord merge`/`coord notify` invocation) holding the DB for a
    # moment must not crash the caller.  The statement is safe to retry
    # as-is: `assignment_id` is the primary key and the `ON CONFLICT ...
    # DO UPDATE` makes a re-attempted write idempotent.
    def _write() -> None:
        sql.execute(
            conn,
            _DISPATCHED_UPSERT_SQL,
            (
                assignment.assignment_id or "",
                assignment.machine_name,
                assignment.repo_name,
                repo_github,
                assignment.issue_number,
                assignment.issue_title,
                assignment.type,
                assignment.briefing,
                json.dumps(list(assignment.files_allowed)),
                assignment.model,
                assignment.dispatched_at or time.time(),
                assignment.review_of_assignment_id,
                assignment.review_target,
                json.dumps(list(assignment.required_gates)),
                assignment.review_iteration,
                assignment.provider_name,
                assignment.branch,
                assignment.for_issue_number,
                # #1553: parent id for the for_issue_number inheritance subquery
                # above (same value already bound for the review_of_assignment_id
                # column — bound twice because sqlite3 qmark params are
                # positional).
                assignment.review_of_assignment_id,
                assignment.driven_by,
                assignment.dispatched_by_assignment_id,
                assignment.model_reason,
            ),
        )
        conn.commit()

    retry_on_locked(_write)
    _record_audit(
        tier="business",
        category="dispatch",
        event_type="dispatched",
        # #1499: a drive-dispatched assignment carries its own actor so the
        # audit log agrees with `driven_by` rather than reading identically
        # to a human `coord assign` (the exact gap #1499 reported).
        actor="drive" if assignment.driven_by else "coordinator",
        summary=f"Dispatched {assignment.type} to {assignment.machine_name}: "
        f"{assignment.repo_name}#{assignment.issue_number}"
        # #2417: see the matching Proposal-path comment above.
        + (
            f" (dispatched by assignment {assignment.dispatched_by_assignment_id})"
            if assignment.dispatched_by_assignment_id
            else ""
        ),
        repo=assignment.repo_name,
        issue=assignment.issue_number,
        assignment_id=assignment.assignment_id,
        machine=assignment.machine_name,
        details={
            "type": assignment.type,
            "review_of_assignment_id": assignment.review_of_assignment_id,
            "review_target": assignment.review_target,
            "review_iteration": assignment.review_iteration,
            "driven_by": assignment.driven_by,
            # #2417: see record_dispatched's matching comment.
            "dispatched_by_assignment_id": assignment.dispatched_by_assignment_id,
        },
    )


def record_acceptance_verdict(
    *,
    assignment_id: str,
    acceptance_state: str,
    acceptance_reason: str | None = None,
    acceptance_sha: str | None = None,
    acceptance_total: int | None = None,
    acceptance_passed: int | None = None,
) -> None:
    """Record an Acceptance-gate verdict on one assignment (#944, the oracle
    loop's external trust gate) — routes to the daemon when set.

    The single-row analogue of ``record_test_verdict``, called by ``coord
    acceptance record --issue N --sha <sha>`` after re-running the sealed
    suite externally against the pushed SHA. ``acceptance_total`` /
    ``acceptance_passed`` (#932) are the per-test counts backing the
    Acceptance box's partial-green display (e.g. "3/7").
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/acceptance-verdict",
        {
            "assignment_id": assignment_id,
            "acceptance_state": acceptance_state,
            "acceptance_reason": acceptance_reason,
            "acceptance_sha": acceptance_sha,
            "acceptance_total": acceptance_total,
            "acceptance_passed": acceptance_passed,
        },
    )
    if resp is not None:
        return
    _record_acceptance_verdict_local(
        assignment_id=assignment_id,
        acceptance_state=acceptance_state,
        acceptance_reason=acceptance_reason,
        acceptance_sha=acceptance_sha,
        acceptance_total=acceptance_total,
        acceptance_passed=acceptance_passed,
    )


def _record_acceptance_verdict_local(
    *,
    assignment_id: str,
    acceptance_state: str,
    acceptance_reason: str | None = None,
    acceptance_sha: str | None = None,
    acceptance_total: int | None = None,
    acceptance_passed: int | None = None,
) -> None:
    """UPDATE the assignment's acceptance_state/acceptance_reason/acceptance_sha
    (+ #932's acceptance_total/acceptance_passed counts)."""
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET acceptance_state=?, acceptance_reason=?, "
        "acceptance_sha=?, acceptance_total=?, acceptance_passed=? WHERE assignment_id=?",
        (
            acceptance_state,
            acceptance_reason,
            acceptance_sha,
            acceptance_total,
            acceptance_passed,
            assignment_id,
        ),
    )
    conn.commit()

    row = sql.execute(conn,
        "SELECT repo_name, issue_number, machine_name FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is not None:
        _record_audit(
            tier="business",
            category="test",
            event_type=f"acceptance_{acceptance_state}",
            actor="coordinator",
            summary=f"Acceptance {acceptance_state}: "
            f"{row['repo_name']}#{row['issue_number']}",
            repo=row["repo_name"],
            issue=row["issue_number"],
            assignment_id=assignment_id,
            machine=row["machine_name"],
            details={
                "acceptance_reason": acceptance_reason,
                "acceptance_sha": acceptance_sha,
                "acceptance_total": acceptance_total,
                "acceptance_passed": acceptance_passed,
            },
        )

    # #603: a failed external acceptance re-run is durable context for EVERY
    # future agent on the issue — mirrors the test-failure note below. Local
    # writer (we're already daemon-side on a thin client), so use the
    # _local variant to avoid re-routing.
    if acceptance_state == "failed" and (acceptance_reason or "").strip() and row is not None:
        _add_issue_context_entry_local(
            row["repo_name"],
            row["issue_number"],
            f"Acceptance FAILED @ {acceptance_sha or '?'}: {acceptance_reason.strip()}",
            source="test",
        )


def record_test_verdict(
    *,
    assignment_id: str,
    test_state: str | None,
    test_reason: str | None = None,
    smoke_test: str | None = None,
    smoke_test_reason: str | None = None,
    test_toolchain: str | None = None,
    test_confirmation: str | None = None,
) -> None:
    """Record a Test-gate verdict on one assignment — routes to the daemon when set.

    The single-row analogue of the ``coord test`` ``save_board`` write, used so a
    thin client (and the TUI's verdict key) can record a verdict to the shared DB
    without rewriting the whole board.

    ``smoke_test``/``smoke_test_reason`` are **optional** (#1384): omit them and
    the writer derives the legacy mirror from ``test_state``
    (``passed``→``pass``, ``failed``→``fail``, ``skipped``→ untouched).  Both
    the local and the daemon ``/test-verdict`` route funnel through
    :func:`_record_test_verdict_local`, so the derivation applies either way.

    ``test_state=None`` (#1605) clears the verdict back to ``NULL`` — used to
    un-stick a Test stage whose worker died environmentally (#1590) rather
    than reporting pass/fail, so :func:`coord.smoke.dispatch_pending_smoke`'s
    ``test_state is not None`` eligibility check picks the work row back up
    for a fresh dispatch instead of leaving it wedged or wrongly `failed`.

    ``test_toolchain`` (#1629, H-2) is **optional and purely informational**:
    the toolchain string (e.g. ``"rustc 1.95.0"``) that produced this
    verdict, if the caller could resolve one (see
    ``coord.health.checks.toolchain``).  ``None`` — the default, and every
    caller predating this parameter — records no toolchain; nothing treats
    that as a failure, only as "unknown", same as every other advisory
    health signal in this codebase.

    ``test_confirmation`` (#3357) is **optional and machine-readable
    provenance** for *this* ``test_state`` write — one of
    ``coord.confirm_test.TEST_CONFIRMATION_VALUES`` (``"confirmed"`` /
    ``"unconfirmed"`` / ``"refuted"`` / ``"baseline_red"`` /
    ``"native_unverified"``, #3455), supplied by
    :func:`coord.notify._confirmed_pass_verdict` when a #2464 out-of-band
    confirmation actually ran. ``None`` — the default, and every caller that
    isn't reporting a confirmation outcome — records no provenance; nothing
    reads that as either "confirmed" or "unconfirmed", only as "the
    confirmation question was never asked about this write."
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/test-verdict",
        {
            "assignment_id": assignment_id,
            "test_state": test_state,
            "test_reason": test_reason,
            "smoke_test": smoke_test,
            "smoke_test_reason": smoke_test_reason,
            "test_toolchain": test_toolchain,
            "test_confirmation": test_confirmation,
        },
    )
    if resp is not None:
        return
    _record_test_verdict_local(
        assignment_id=assignment_id,
        test_state=test_state,
        test_reason=test_reason,
        smoke_test=smoke_test,
        smoke_test_reason=smoke_test_reason,
        test_toolchain=test_toolchain,
        test_confirmation=test_confirmation,
    )


def _reclassify_infra_test_failure(
    conn,
    assignment_id: str,
    test_reason: str | None,
    smoke_test: str | None,
    smoke_test_reason: str | None,
) -> "tuple[str | None, str | None, str | None, str | None]":
    """#3670: reclassify a ``test_state="failed"`` write whose *test_reason*
    actually describes an infrastructure outage, not a test result.

    Uses :func:`coord.failure_class.classify_failure` — the exact same
    environmental-vs-work classifier the work/review stages already trust
    for the identical question (#1590) — so this is never a second,
    independently-tuned copy of that vocabulary (the repo-wide "one
    question, one answer" rule). coord#3663/#3670: a Test leg whose
    worktree was deleted out from under it mid-run (no exit status ever
    produced) was recorded as a plain ``"failed"``, which then spent a
    real ``coord fix`` round on code that was never actually tested.

    #3670 review: gates on :data:`coord.failure_class.KIND_INFRA`
    specifically — never the broader ``classification.is_environmental``.
    ``test_reason`` here is frequently a WORKER's own ``SMOKE: fail ...``
    summary (``coord.notify``'s ``test_reason=f"headless smoke:
    {verdict.reason}"``), not coordinator-authored prose, so a genuine
    failing suite whose summary happens to contain a wire token
    (``Connection error``, ``ECONNRESET``, ``api_error``, even a
    parametrised pytest id like ``test_named_transport_tokens[ECONNRESET]``)
    would otherwise be read as ``KIND_USAGE_LIMIT``/``KIND_API_ERROR``/
    ``KIND_NETWORK`` and have its ``failed`` verdict silently erased
    forever — the exact worker-prose trap
    :func:`coord.failure_class.classify_failure`'s own module docstring
    warns against. The infra sub-kind alone is the coordinator's OWN
    diagnosis of a lost Test-stage leg (a worktree deleted mid-run, a
    runner killed before it could report), never a worker's test-output
    prose, so it alone is safe to scan unconditionally here.

    Bounded by the SAME :data:`coord.smoke.ENVIRONMENTAL_SMOKE_RETRY_BUDGET`
    :func:`coord.reconcile.propagate_smoke_terminal_failure` already
    enforces for every other environmental Test-stage death (#3315) — never
    a second, unbounded retry path. The tally is read back out of the row's
    OWN current ``test_reason`` (the one field that survives from leg to
    leg), exactly mirroring that function's non-fan-out branch, including
    carrying the #2272 mute-leg tally AND the #3737 abandoned-background
    tally forward (:func:`coord.smoke.mute_smoke_legs`/``mute_smoke_tally``,
    :func:`coord.smoke.abandoned_background_smoke_legs`/
    ``abandoned_background_smoke_tally``) so a row that alternates between
    any of "mute leg" / "infra death" / "abandoned background" keeps
    counting against every applicable budget instead of resetting one every
    time another fires.

    #3670 review: when *test_reason* is the #3182 fan-out PARENT's own
    write (:func:`coord.smoke.finalize_smoke_fanout` stamping the aggregate
    verdict, carrying the ``[[smoke-fanout:...]]`` manifest at the front),
    the manifest is preserved — never replaced wholesale — so
    :func:`coord.smoke._parse_fanout_manifest`/``finalize_smoke_fanout``
    can still find every sibling leg on a LATER re-stamp, and every named
    leg's :func:`claim_smoke_dispatch` claim is released right here
    (mirroring :func:`reset_work_test_state`, #3333) so the row this clears
    "for automatic re-dispatch" can actually BE re-dispatched instead of
    every claimed partition refusing the next attempt and the row stranding
    permanently.

    Returns the ``(test_state, test_reason, smoke_test, smoke_test_reason)``
    tuple the caller should actually write — unchanged (``"failed"``,
    original *test_reason*, ...) when *test_reason* carries no infra
    signal at all, including a genuine test failure's own summary, a
    usage-limit/API/network signal, or no reason whatsoever.
    """
    from coord.failure_class import KIND_INFRA, classify_failure  # noqa: PLC0415
    from coord.smoke import (  # noqa: PLC0415
        ENVIRONMENTAL_SMOKE_RETRY_BUDGET,
        TEST_STATE_BLOCKED,
        _encode_fanout_manifest,
        _parse_fanout_manifest,
        abandoned_background_smoke_legs,
        abandoned_background_smoke_tally,
        environmental_smoke_legs,
        environmental_smoke_tally,
        mute_smoke_legs,
        mute_smoke_tally,
    )

    classification = classify_failure(failure_reason=test_reason)
    if classification.kind != KIND_INFRA:
        return "failed", test_reason, smoke_test, smoke_test_reason

    row = sql.execute(
        conn, "SELECT test_reason FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    previous_reason = row["test_reason"] if row is not None else None
    cause = classification.reason
    original = test_reason or "<no reason recorded>"

    # #3670 review: log loudly whenever a `"failed"` write actually gets
    # rewritten here — including the case where the caller was a HUMAN's
    # explicit `coord test --fail <id> --reason "..."` (this function has
    # no way to tell that caller apart from any other, and the surrounding
    # code elsewhere goes out of its way not to clobber a human override).
    # A silent rewrite of an operator's own stated verdict is exactly the
    # kind of surprise that should be visible in the logs even though it
    # is never blocked.
    _log.warning(
        "record_test_verdict: reclassifying assignment %s's failed verdict "
        "as infrastructure (#3670) — original reason: %r",
        assignment_id, original,
    )

    # The manifest in the NEW test_reason (not the row's old one) is what
    # finalize_smoke_fanout just stamped — present only when this write is
    # the fan-out parent's aggregate verdict. Re-encoded (rather than
    # textually sliced) so the preserved prefix is always exactly what
    # `_parse_fanout_manifest` will read back, regardless of how the raw
    # text is formatted.
    manifest = _parse_fanout_manifest(test_reason) or []
    manifest_prefix = f"{_encode_fanout_manifest(manifest)}\n" if manifest else ""
    for _leg_id, caps, _cmd in manifest:
        try:
            _release_smoke_dispatch_claim_local(assignment_id, "+".join(sorted(caps)))
        except Exception:  # noqa: BLE001 — best-effort; never block the write
            pass

    carried = mute_smoke_legs(previous_reason)
    mute_prefix = f"{mute_smoke_tally(carried)} — " if carried else ""

    # #3737: carry the abandoned-background tally forward too, for the
    # identical #2272 reason the mute-leg tally is carried above — this
    # reclassify path is a second writer of `test_reason` on the SAME row a
    # #3737 budget is accruing against, and without re-stating it here it
    # would be silently erased the next time an infra death reclassifies in
    # between two abandoned-background legs.
    abandoned_carried = abandoned_background_smoke_legs(previous_reason)
    abandoned_prefix = (
        f"{abandoned_background_smoke_tally(abandoned_carried)} — "
        if abandoned_carried else ""
    )

    env_legs = environmental_smoke_legs(previous_reason) + 1

    if env_legs >= ENVIRONMENTAL_SMOKE_RETRY_BUDGET:
        return (
            TEST_STATE_BLOCKED,
            (
                f"{manifest_prefix}{mute_prefix}{abandoned_prefix}"
                f"{environmental_smoke_tally(env_legs)}: the Test-stage "
                f"environmental retry budget "
                f"({ENVIRONMENTAL_SMOKE_RETRY_BUDGET}) is exhausted after "
                f"{env_legs} consecutive environmental deaths — {cause}. "
                f"Originally reported: {original} (#3670). Recover with "
                "`coord diagnose <repo> <issue> --stage test --reset` once "
                "the infrastructure is healthy again, or record the "
                f"verdict by hand with `coord test --passed|--fail "
                f"{assignment_id}`."
            ),
            None,
            None,
        )
    return (
        None,
        (
            f"{manifest_prefix}{mute_prefix}{abandoned_prefix}"
            f"{environmental_smoke_tally(env_legs)}: Test-stage failure "
            f"reclassified as infrastructure, not a test result ({cause}) "
            "— cleared for automatic re-dispatch, not recorded as a work "
            f"failure (#3670); {ENVIRONMENTAL_SMOKE_RETRY_BUDGET - env_legs} "
            f"of the {ENVIRONMENTAL_SMOKE_RETRY_BUDGET}-leg retry budget "
            f"left before the row parks instead. Originally reported: "
            f"{original}"
        ),
        None,
        None,
    )


def is_genuine_test_pass(test_state: str | None, test_confirmation: str | None) -> bool:
    """Whether a ``(test_state, test_confirmation)`` pair is real, positive
    evidence a branch's merge base is clean (#4312: one question, one
    answer).

    The ONE predicate :func:`_record_test_verdict_local` uses to decide
    whether a verdict clears the per-repo baseline-red streak — an
    `"unconfirmed"` pass (`coord.confirm_test`'s #2464 fallback for a
    machine with no independent re-run, e.g. a missing toolchain) is zero
    evidence either way, so it does not count. Callers outside this module
    (`coord.board_doctor.host_env_baseline_red_host`) reuse this directly
    rather than re-deriving the same check, so the two can never disagree
    about what counts as a genuine pass.
    """
    return test_state == "passed" and test_confirmation != "unconfirmed"


def is_baseline_red_confirmed_skip(
    test_state: str | None, test_confirmation: str | None,
) -> bool:
    """Whether a ``(test_state, test_confirmation)`` pair is a #2170
    baseline-red bypass — a ``"skipped"`` verdict whose only support is the
    TEST MACHINE's own merge-base being red, not genuine evidence about the
    branch (#4532: one question, one answer).

    :func:`coord.merge_queue.evaluate_smoke_verdict` (the merge gate),
    :func:`coord.review.bulk_review_eligibility_blockers` (the bulk
    ``pipeline.test_precedes_review`` order gate),
    :func:`coord.review._intervening_legs_pass_test_gate` (the scoped
    merge-queue sweep's OWN, independently-scheduled copy of that order
    gate), and :func:`coord.notify.detect_stalled_pipeline`'s
    ``done_no_review`` arm (whose recovery dispatches review directly, with
    no Test gate of its own) all need to recognise this exact shape so a
    baseline-red classification can satisfy none of them by itself —
    before #4532 the merge gate alone resisted it
    (:data:`~coord.merge_queue.SMOKE_BASELINE_RED_BLOCKED`'s streak), while
    every review-dispatch path kept reading a row's bare
    ``test_state="skipped"`` and dispatched review on a branch whose Test
    stage had learned nothing.
    """
    return test_state == "skipped" and test_confirmation == "baseline_red"


def _record_test_verdict_local(
    *,
    assignment_id: str,
    test_state: str | None,
    test_reason: str | None = None,
    smoke_test: str | None = None,
    smoke_test_reason: str | None = None,
    test_toolchain: str | None = None,
    test_confirmation: str | None = None,
) -> None:
    """UPDATE the assignment's test_state/test_reason (+ smoke_test mirror).

    #1384: the legacy ``smoke_test`` mirror is **derived from ``test_state``**
    whenever the caller does not supply one, instead of being left NULL.  The
    mirror is not decoration — ``coord fix`` (and the ``--fix-of`` front door)
    gate on ``smoke_test == "fail"``, so a ``test_state='failed'`` row without
    the mirror is a dead end: the merge gate blocks correctly, the TUI shows
    Red correctly, and the one command that would dispatch a fix refuses.
    Deriving here (the single writer both the local and daemon ``/test-verdict``
    paths funnel through) fixes every present and future caller at once, rather
    than relying on each one to remember — the trap that #1021's headless smoke
    propagation in ``coord/notify.py`` fell into.

    Derivation matches ``coord test`` and the TUI's ``record_test_verdict_conn``
    (``tui/src/app/settings_ui.rs``): ``passed``→``pass``, ``failed``→``fail``
    (carrying ``test_reason`` as the smoke reason), ``skipped``→ leave the
    mirror untouched.

    #1629 (H-2): ``test_toolchain`` is written in the SAME statement as
    ``test_state`` — including when both are ``None`` — so it never goes
    stale by surviving a later verdict that didn't supply one. It describes
    THIS verdict; carrying a previous verdict's toolchain forward across a
    re-test would misattribute the new result to hardware that didn't
    produce it.

    #3357: ``test_confirmation`` gets the identical same-statement treatment
    for the identical reason — it describes whether THIS verdict was
    independently confirmed, so a later verdict that omits it (a headless
    smoke failure, a mute-leg park) must not leave a PREVIOUS confirmation's
    "confirmed"/"unconfirmed" sitting on the row looking like it describes
    the new write.
    """
    conn = get_connection()

    # #3670: before a `test_state="failed"` write lands, ask whether
    # `test_reason` actually describes an INFRASTRUCTURE outage (a
    # Test-stage worktree deleted mid-run, a runner killed before it could
    # report, no exit status ever produced — or any of the other
    # `coord.failure_class.classify_failure` environmental signals) rather
    # than a genuine test result. This is the single choke point EVERY
    # `test_state="failed"` write passes through — a worker's own
    # self-report, a human's `coord test --fail`, or
    # `coord.reconcile.propagate_smoke_terminal_failure`'s agent-reap-derived
    # path — so it catches the shape regardless of which caller produced
    # it. A reason that does not match passes straight through unchanged
    # (including a genuine test failure's own summary, or no reason at
    # all) — this never reclassifies a real failure.
    reclassified_away_from_failed = False
    if test_state == "failed":
        test_state, test_reason, smoke_test, smoke_test_reason = (
            _reclassify_infra_test_failure(
                conn, assignment_id, test_reason, smoke_test, smoke_test_reason,
            )
        )
        reclassified_away_from_failed = test_state != "failed"

    force_clear_smoke_mirror = False
    if smoke_test is None:
        # Derive the legacy mirror from the canonical verdict.
        if test_state == "passed":
            smoke_test, smoke_test_reason = "pass", None
        elif test_state == "failed":
            smoke_test, smoke_test_reason = "fail", test_reason
        elif reclassified_away_from_failed or test_state in (None, "running"):
            # #4505: `test_state` is regressing to "no verdict yet"/"in
            # flight" — either the #3670 infra reclassifier above just moved
            # it off `"failed"`, or a caller is clearing a stale verdict for
            # re-dispatch (`dispatch_pending_smoke`'s #3309 clear) or
            # stamping a fresh dispatch's "running" marker
            # (`_dispatch_smoke_single_leg`/`_dispatch_smoke_fanout`). Any
            # PRIOR terminal verdict's mirror (`smoke_test='pass'`/``'fail'``)
            # must be cleared along with it — leaving it standing makes the
            # row read `test_state='running', smoke_test='pass'`, which
            # `coord.pipeline`'s status rendering (and `coord fix`'s
            # `smoke_test == 'fail'` gate) reads as a stale, already-decided
            # verdict even though the canonical `test_state` column says
            # "no verdict recorded" — the exact board-vs-gate disagreement
            # #4505 reported ("board shows smoke_test=pass" while `coord
            # gates` blocks on "no verdict recorded").
            force_clear_smoke_mirror = True
        # "skipped" (and any other unknown, non-reclassified state) leaves
        # smoke_test NULL untouched — the same choice `coord test
        # --skipped` makes.

    def _write() -> None:
        # #3386 review: fetched INSIDE `_write` (not just in the post-write
        # SELECT below) so the repo_name needed for the streak update is
        # available in the SAME transaction/`retry_on_locked` attempt as the
        # verdict UPDATE — see the comment on that fold just below for why a
        # separate transaction was worth closing. Harmless to look up twice:
        # this one is never used for anything the post-write SELECT below
        # doesn't already redo for the staleness anchor / audit-log fields.
        streak_row = sql.execute(conn,
            "SELECT repo_name FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()

        sql.execute(conn,
            "UPDATE assignments SET test_state=?, test_reason=?, test_toolchain=?, "
            "test_confirmation=? WHERE assignment_id=?",
            (test_state, test_reason, test_toolchain, test_confirmation, assignment_id),
        )
        # Mirror to legacy smoke_test only for pass/fail, matching coord test /
        # the TUI's record_test_verdict_conn.
        if smoke_test is not None:
            sql.execute(conn,
                "UPDATE assignments SET smoke_test=?, smoke_test_reason=? "
                "WHERE assignment_id=?",
                (smoke_test, smoke_test_reason, assignment_id),
            )
        elif force_clear_smoke_mirror:
            # #3670 review (nit): explicit NULL, not just "don't touch" —
            # see the comment above where this flag is set.
            sql.execute(conn,
                "UPDATE assignments SET smoke_test=NULL, smoke_test_reason=NULL "
                "WHERE assignment_id=?",
                (assignment_id,),
            )

        # #3386 (item 3 of #3378): keep the per-repo consecutive
        # baseline-red streak in lockstep with the verdict this function is
        # the SINGLE write choke point for (#1337) — both the automatic
        # `SMOKE: baseline-red` path (`coord.notify._confirmed_pass_verdict`)
        # and the human-attended `coord test --skipped ... --reason
        # "baseline-red (#2170): ..."` remedy (`coord.commands.test_gate`)
        # funnel through here, so incrementing here (rather than at either
        # call site) means neither can silently dodge the count the way
        # each independently rendered as an indistinguishable "passed"
        # before #3378 item 2. A genuine (non-baseline-red) `passed` resets
        # the streak: real, positive evidence the CURRENT merge base is not
        # red.
        #
        # #3386 review: folded into THIS `_write` (one `retry_on_locked`
        # call, one `conn.commit()`) rather than calling the public
        # `record_baseline_red_classification`/`clear_baseline_red_streak`
        # (each its own transaction) after the fact — a crash between two
        # separate commits would leave a recorded skip whose classification
        # never got counted (or a `passed` verdict whose streak-clear never
        # landed), undercounting the streak rather than breaking
        # correctness, but there was no reason to accept even that once
        # both writes are already on the same connection.
        if streak_row is not None and streak_row["repo_name"]:
            # #4532: routed through `is_baseline_red_confirmed_skip` (defined
            # earlier in this module, so no import needed) rather than a
            # second inline copy of the two-field check, so this streak
            # increment can never drift from the gates that read the same
            # shape. Pinned against drift from `coord.confirm_test.
            # TEST_CONFIRMATION_BASELINE_RED` by `tests/test_state.py::
            # TestRecordTestVerdictBaselineRedStreak::
            # test_literal_matches_the_canonical_confirm_test_constant`.
            if is_baseline_red_confirmed_skip(test_state, test_confirmation):
                _record_baseline_red_classification_raw(conn, streak_row["repo_name"])
            elif is_genuine_test_pass(test_state, test_confirmation):
                # #3386 review: an UNCONFIRMED "passed" (`coord.confirm_test`'s
                # #2464 fallback — `coord.notify._confirmed_pass_verdict`
                # stamps this whenever no independent re-run was possible on
                # this machine, e.g. missing toolchain or a confirmation
                # timeout) is zero evidence the merge base is clean.
                # Clearing the streak on one of these would let an ordinary
                # environmental hiccup on an unrelated, later assignment
                # silently reset a repo already at the #3386 limit back to
                # 0 — reproducing the exact silent bypass this streak
                # exists to close, just gated on a flaky runner instead of
                # permanent silence. Only a genuinely confirmed (or
                # unattended-but-real, i.e. `None`/`"confirmed"`) `passed`
                # counts as real, positive evidence the CURRENT merge base
                # is not, in fact, red.
                _clear_baseline_red_streak_raw(conn, streak_row["repo_name"])

        conn.commit()

    # #2802: ride out transient `database is locked` contention the same way
    # every neighbouring write in this module does (#2597) — a bare
    # `sql.execute` here left the assignment pinned at `test_state='running'`
    # with no self-heal when the write lost a lock race, since nothing else
    # ever re-attempts a Test verdict once the caller has already run the
    # test and computed the result.
    retry_on_locked(_write)

    row = sql.execute(conn,
        "SELECT repo_name, issue_number, machine_name, branch FROM assignments "
        "WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()

    # #1479: pin a terminal verdict to the branch content and merge base it
    # was tested against, so `coord.merge_queue.has_smoke_verdict` can later
    # tell a stale verdict (base moved, or new commits pushed) from a fresh
    # one. Only terminal "good" verdicts matter to that gate — a "failed"
    # verdict already blocks the merge on its own, so skip the extra `gh`
    # round trips for it.
    if test_state in ("passed", "skipped") and row is not None and row["branch"]:
        _stamp_test_staleness_anchor(
            assignment_id=assignment_id,
            repo_name=row["repo_name"],
            issue_number=row["issue_number"],
            branch=row["branch"],
        )

    if row is not None and test_state is not None:
        # #1605: `test_state=None` (clearing a verdict for re-dispatch, not
        # recording one) isn't a verdict to audit — `f"test_{test_state}"`
        # would otherwise log a nonsensical "test_None" event type.
        _record_audit(
            tier="business",
            category="test",
            event_type=f"test_{test_state}",
            actor="user",
            summary=f"Test {test_state}: {row['repo_name']}#{row['issue_number']}",
            repo=row["repo_name"],
            issue=row["issue_number"],
            assignment_id=assignment_id,
            machine=row["machine_name"],
            details={"test_reason": test_reason, "smoke_test": smoke_test},
        )

    # #603: a test failure is durable context for EVERY future agent on the
    # issue (not just the immediate fix worker) — record it in the per-issue
    # digest.  Local writer (we're already daemon-side on a thin client), so
    # use the _local variant to avoid re-routing.
    if test_state == "failed" and (test_reason or "").strip() and row is not None:
        _add_issue_context_entry_local(
            row["repo_name"],
            row["issue_number"],
            f"Test FAILED: {test_reason.strip()}",
            source="test",
        )


# ── #3386 (item 3 of #3378): bound the baseline-red bypass ──────────────────
#
# #3378 item 2 made a `baseline-red` (#2170) skip machine-readable via
# `test_confirmation`, but a machine-readable bypass is still a bypass:
# `coord.merge_queue.evaluate_smoke_verdict` treats ANY `"skipped"` verdict
# as an unconditional merge-gate pass (#1732), so the branch merges with its
# Test stage never having actually run. #2170's bypass is defensible for as
# long as it takes to notice `main` is red and fix it — hours, not days. It
# ran 33 days live, unnoticed, merging every branch dispatched against
# `claude-coordinator` the whole time (confirmed live on #3383, 2026-09-18).
#
# The fix is a per-repo streak: every `baseline_red`-confirmed skip
# increments it (`record_baseline_red_classification`, called above from
# the single write choke point `_record_test_verdict_local` — #1337), and
# any genuine (non-baseline-red) `passed` verdict for that repo resets it to
# zero (`clear_baseline_red_streak`) — proof the CURRENT merge base is not,
# in fact, red. `coord.merge_queue.evaluate_smoke_verdict` reads the SAME
# streak (`baseline_red_merge_blocked`) before trusting a fresh
# baseline-red skip, so `coord merge` and `coord gates` can never disagree
# about whether a repo has crossed the line (#2096: one question, one
# answer).
#
# Persisted in `board_meta` (one JSON blob under one key), the same seam
# `save_milestone_gate` above uses — unlike the *advisory*, fail-soft flat
# files `coord.confirm_test`'s chronic-inconclusive-count tally uses, this
# streak directly GATES a merge, so it needs the same durability and
# same-transaction atomicity every other correctness-critical board write
# gets, not a best-effort file that degrades silently on a torn write.
# Deliberately does NOT live in `coord.confirm_test`: that module imports
# `coord.revalidate`, which imports `coord.merge_queue`, which imports THIS
# module — so `coord.merge_queue.evaluate_smoke_verdict` (the actual merge
# refusal) can import these functions directly, with no circular-import
# deferral needed.
_BASELINE_RED_STREAKS_META_KEY = "baseline_red_streaks"

#: How many CONSECUTIVE `baseline_red`-confirmed skips one repo may
#: accumulate — with no genuine `passed` verdict in between — before its
#: Test gate stops being a bypass and starts being a hard merge refusal
#: (#3386). The issue's own bound is "hours, not days"; 3 is small enough
#: that a chronic outage cannot hide behind it for weeks, and large enough
#: that one noisy, quickly-fixed CI blip doesn't halt a repo outright.
#: Pinned by test — raising it raises the outage-tolerance ceiling (and the
#: unattended-merge risk) for every repo at once, which must be a
#: deliberate act, never an accident of drift.
BASELINE_RED_STREAK_LIMIT = 3


def _load_baseline_red_streaks_raw(conn) -> dict[str, int]:
    """Best-effort decode of the persisted ``{repo: streak}`` map.

    A missing row, corrupt JSON, or an unexpected shape all read as "no
    streak yet" — a decode failure here must never itself block (or wrongly
    un-block) a merge.
    """
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_BASELINE_RED_STREAKS_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        repo: count for repo, count in data.items()
        if isinstance(repo, str) and isinstance(count, int) and count > 0
    }


def _save_baseline_red_streaks_raw(conn, streaks: dict[str, int]) -> None:
    sql.upsert(
        conn, "board_meta", ["key", "value"],
        (_BASELINE_RED_STREAKS_META_KEY, json.dumps(streaks)),
        conflict_columns=["key"],
    )


def _record_baseline_red_classification_raw(conn, repo_name: str) -> int:
    """Increment *repo_name*'s streak on *conn* — no commit, no locking retry.

    Shared by :func:`record_baseline_red_classification` (its own commit)
    and :func:`_record_test_verdict_local` (folded into the SAME commit as
    the verdict UPDATE, per the #3386 review — see that function's docstring
    for why they must not be two separate transactions).
    """
    streaks = _load_baseline_red_streaks_raw(conn)
    new_count = int(streaks.get(repo_name, 0)) + 1
    streaks[repo_name] = new_count
    _save_baseline_red_streaks_raw(conn, streaks)
    return new_count


def _clear_baseline_red_streak_raw(conn, repo_name: str) -> None:
    """Reset *repo_name*'s streak on *conn* — no commit, no locking retry.

    Shared by :func:`clear_baseline_red_streak` (its own commit) and
    :func:`_record_test_verdict_local` (folded into the SAME commit as the
    verdict UPDATE) — see :func:`_record_baseline_red_classification_raw`.
    """
    streaks = _load_baseline_red_streaks_raw(conn)
    if repo_name in streaks:
        del streaks[repo_name]
        _save_baseline_red_streaks_raw(conn, streaks)


def record_baseline_red_classification(repo_name: str | None) -> int:
    """Increment and persist *repo_name*'s consecutive baseline-red streak (#3386).

    Called exactly once per `baseline_red`-confirmed skip recorded for the
    repo — from :func:`_record_test_verdict_local`, the single write choke
    point BOTH the automatic path (a headless worker's `SMOKE: baseline-red`
    marker, via `coord.notify._confirmed_pass_verdict`) and the
    human-attended remedy (`coord test --skipped ... --reason
    "baseline-red (#2170): ..."`, via `coord.commands.test_gate`) route
    through (#1337) — so neither path can silently bypass the count the way
    each independently bypassed the merge gate before #3378 item 2.

    Returns the new streak so a caller can log/escalate inline without a
    second read. A falsy *repo_name* is a no-op returning ``0``.

    Standalone caller (e.g. a test, or a future direct call site) — not the
    one `_record_test_verdict_local` uses internally, which folds the raw
    write into its own transaction instead of calling this.
    """
    if not repo_name:
        return 0
    conn = get_connection()
    new_count = 0

    def _write() -> None:
        nonlocal new_count
        new_count = _record_baseline_red_classification_raw(conn, repo_name)
        conn.commit()

    # #2802: ride out transient `database is locked` contention the same
    # way every neighbouring write in this module does — see
    # `_record_test_verdict_local`, this function's only caller.
    retry_on_locked(_write)
    return new_count


def clear_baseline_red_streak(repo_name: str | None) -> None:
    """Reset *repo_name*'s consecutive baseline-red streak to zero (#3386).

    Called when a genuine (non-`baseline_red`) ``passed`` verdict is
    recorded for the repo — real, positive evidence that the CURRENT merge
    base is not, in fact, red, so whatever streak this repo was
    accumulating no longer describes reality. A `"failed"` verdict
    deliberately does **not** reset it: it says the branch under test is
    broken, not that the base is clean.

    Standalone caller — see the note on :func:`record_baseline_red_classification`.
    """
    if not repo_name:
        return
    conn = get_connection()

    def _write() -> None:
        _clear_baseline_red_streak_raw(conn, repo_name)
        conn.commit()

    retry_on_locked(_write)


def baseline_red_streak(repo_name: str) -> int:
    """*repo_name*'s persisted consecutive baseline-red streak (0 if none) (#3386).

    **Local-DB read only** — like :func:`has_review_claim`, this does NOT
    route to the daemon via ``board_service``: ``board_meta`` lives on the
    canonical board (the ``coord serve`` daemon's DB), so a thin client's
    local ``~/.coord/coord.db`` copy is empty/stale for it exactly like it
    is for ``build_board()`` (#615). The real merge refusal
    (:func:`baseline_red_merge_blocked`, called from
    ``coord.merge_queue.evaluate_smoke_verdict``) always runs on the
    daemon/coordinator host where the local DB IS canonical, so this
    limitation never affects an actual merge decision — only an advisory
    echo (e.g. ``coord.commands.test_gate``'s streak note) read from a thin
    client, which is why :func:`_thin_client_local_board_guard` fires here:
    it flags exactly that case instead of silently printing a stale count.
    """
    _thin_client_local_board_guard("baseline_red_streak")
    return _load_baseline_red_streaks_raw(get_connection()).get(repo_name, 0)


def baseline_red_streaks(repo_name: str | None = None) -> dict[str, int]:
    """The persisted ``{repo: streak}`` map (#3386).

    *repo_name* narrows to ``{repo_name: streak}`` (``{}`` if it has none);
    ``None`` (the default) returns the whole fleet-wide map. This is the
    seam a `coord doctor`/`coord status` repo-level alert (#3386 item 5)
    reads to surface a chronically-red merge base without an operator
    having to go looking for it one issue at a time, the way #3378 itself
    was only found (33 days late, on #3383).

    Same **local-DB read only** limitation as :func:`baseline_red_streak`
    above — see its docstring.
    """
    _thin_client_local_board_guard("baseline_red_streaks")
    streaks = _load_baseline_red_streaks_raw(get_connection())
    if repo_name is not None:
        return {repo_name: streaks[repo_name]} if repo_name in streaks else {}
    return streaks


def baseline_red_merge_blocked(repo_name: str | None) -> bool:
    """True when *repo_name* has hit the #3386 consecutive-streak limit.

    The ONE predicate both the real merge refusal
    (:func:`coord.merge_queue.evaluate_smoke_verdict`) and any repo-level
    alert surface (#3386 item 5) must call — never a second,
    independently-derived comparison against :data:`BASELINE_RED_STREAK_LIMIT`
    (#2096: one question, one answer).
    """
    if not repo_name:
        return False
    return baseline_red_streak(repo_name) >= BASELINE_RED_STREAK_LIMIT


# ── board-doctor sweep state (#3758) ────────────────────────────────────────
# The per-row convergence counters `coord.board_doctor.sweep()` reads before
# deciding whether to re-act or escalate still live in `board_meta`'s
# one-JSON-blob-per-key seam (same one `baseline_red_streaks` above uses).
# The append-only decision/action log (#1478's "every decision recorded,
# with provenance" in spirit) does NOT — #3889 moved it to its own
# `board_doctor_log` table (`coord/db.py`) with a real age-based retention
# prune (:func:`prune_board_doctor_log`), migrating every entry the old
# blob held (`coord.db._migrate_board_doctor_log_table`). The counters blob
# below is unaffected by that move; it uses the same best-effort decode and
# `retry_on_locked` write discipline, not a stronger guarantee than that.

_BOARD_DOCTOR_ROWS_META_KEY = "board_doctor_rows"

#: Cap on the decision log's row count — a hard safety ceiling, never the
#: primary retention mechanism. :func:`prune_board_doctor_log` prunes by
#: AGE first (:data:`BOARD_DOCTOR_LOG_RETENTION_DAYS`, or
#: ``coordinator.yml``'s ``board_doctor.log_retention_days`` when set);
#: this is only the backstop against unbounded growth if sweeps ever ran
#: far more often than once an hour.
BOARD_DOCTOR_LOG_LIMIT = 50000

#: How long a decision log entry survives before age-based trimming drops
#: it — the durable, outcome-tracked history an operator can ask "what has
#: the doctor fixed this week/month?" against, replacing the old fixed
#: 500-entry ring buffer (which held a few hours of one busy fleet).
BOARD_DOCTOR_LOG_RETENTION_DAYS = 90

#: The wait before a row stuck on the SAME escalated cause gets re-alerted,
#: and the cap that wait doubles towards each time it fires again. A row
#: that stays wrong does not go silent forever after its first alert — it
#: keeps getting flagged, just less often over time, instead of converging
#: to permanent silence.
BOARD_DOCTOR_BACKOFF_INITIAL_HOURS = 1.0
BOARD_DOCTOR_BACKOFF_CAP_HOURS = 24.0

#: #3907: a fresh (``outcome`` still ``None``) ``auto-dispatch``/``alert``
#: decision is held back from its FIRST grading for this many hours past
#: its own ``recorded_at`` — even once its row reappears in a later sweep
#: on the exact same cause. The action it took is very often still
#: running: a Rust work/test/review cycle routinely exceeds an hour, and
#: grading before it could possibly have landed turns the doctor's own
#: later ``alert`` escalation into "evidence" that its own dispatch
#: failed (the #3907 bug). Never gates re-grading a decision that
#: already carries a verdict — see :data:`BOARD_DOCTOR_OUTCOME_REGRADABLE`,
#: which has nothing left to protect since it is being corrected, not
#: graded for the first time. A resolved row (absent from the stuck set
#: entirely) is also never gated by this — "the leg finished" is itself
#: the signal, regardless of how little time has passed.
BOARD_DOCTOR_OUTCOME_GRACE_HOURS = 3.0

#: #3907: outcomes a LATER sweep is still allowed to overwrite. A row
#: graded ``unchanged``/``regressed`` may still reach a done-like state
#: (or simply move on to a different cause) before its log entry ages
#: out of retention, and should get credit for that when it does.
#: ``progressed``/``progressed_by_other`` are terminal — once something
#: has been confirmed to have moved the row, nothing it does afterwards
#: should un-confirm that.
BOARD_DOCTOR_OUTCOME_REGRADABLE = frozenset({"unchanged", "regressed"})


def _board_doctor_row_key(queue: str, key: str) -> str:
    """``"drive-queue:repo#123"`` — one string key per (queue, row)."""
    return f"{queue}:{key}"


def _load_board_doctor_rows_raw(conn) -> dict[str, dict]:
    """Best-effort decode of the persisted
    ``{row_key: {cause,count,escalated,last_alert_at,backoff_hours}}`` map.

    A missing row, corrupt JSON, or an unexpected shape all read as "no
    sweep history yet" — same fail-open convention as
    :func:`_load_baseline_red_streaks_raw`, for the same reason: a decode
    failure here must never crash a sweep, only make it start fresh.
    """
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_BOARD_DOCTOR_ROWS_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for row_key, value in data.items():
        if (
            isinstance(row_key, str)
            and isinstance(value, dict)
            and isinstance(value.get("cause"), str)
            and isinstance(value.get("count"), int)
        ):
            out[row_key] = {
                "cause": value["cause"],
                "count": value["count"],
                "escalated": bool(value.get("escalated", False)),
                "last_alert_at": value.get("last_alert_at"),
                "backoff_hours": value.get("backoff_hours", BOARD_DOCTOR_BACKOFF_INITIAL_HOURS),
            }
    return out


def _save_board_doctor_rows_raw(conn, rows: dict[str, dict]) -> None:
    sql.upsert(
        conn, "board_meta", ["key", "value"],
        (_BOARD_DOCTOR_ROWS_META_KEY, json.dumps(rows)),
        conflict_columns=["key"],
    )


def next_board_doctor_counter(
    prior: dict | None,
    cause: str,
    *,
    backoff_initial_hours: float = BOARD_DOCTOR_BACKOFF_INITIAL_HOURS,
) -> dict:
    """Pure transition: prior convergence counter + this sweep's cause -> next counter.

    Same cause as last sweep -> increment ``count`` (the row is STILL
    stuck on it), carrying forward ``escalated``/``last_alert_at``/
    ``backoff_hours``. A different cause (including a key seen for the
    first time, i.e. *prior* is ``None``) resets to ``count=1,
    escalated=False`` with a fresh backoff clock — a new cause is a new
    problem, not a continuation of the old one, so it gets its own chance
    to auto-act before converging, and its own backoff schedule once it
    does.

    *backoff_initial_hours* (#3889, #3875 ask C) is the fresh clock's
    starting value — the fleet's live ``board_doctor.backoff_initial_hours``
    knob when the caller threads it through, :data:`BOARD_DOCTOR_BACKOFF_INITIAL_HOURS`
    otherwise.

    Shared by the real write path (:func:`_record_board_doctor_observation_raw`)
    and :func:`coord.board_doctor.sweep`'s dry-run read path, so the two
    can never drift apart on what "same cause" vs "new cause" means.
    """
    if prior is not None and prior.get("cause") == cause:
        return {
            "cause": cause,
            "count": prior.get("count", 0) + 1,
            "escalated": bool(prior.get("escalated", False)),
            "last_alert_at": prior.get("last_alert_at"),
            "backoff_hours": prior.get("backoff_hours", backoff_initial_hours),
        }
    return {
        "cause": cause,
        "count": 1,
        "escalated": False,
        "last_alert_at": None,
        "backoff_hours": backoff_initial_hours,
    }


def board_doctor_alert_due(
    counter: dict,
    *,
    now: datetime,
    backoff_initial_hours: float = BOARD_DOCTOR_BACKOFF_INITIAL_HOURS,
) -> bool:
    """Is a row whose persisted *counter* reads ``escalated`` due for
    another alert right now?

    Pure predicate so :func:`coord.board_doctor.sweep` can call it for
    both the real write path and its own dry-run read path without either
    one re-deriving the backoff math. A row never alerted before
    (``escalated`` false, or no ``last_alert_at`` recorded yet) is always
    due. Otherwise due once ``now`` is at least ``backoff_hours`` past
    ``last_alert_at`` — the exponential-backoff re-check that replaces
    "escalate once and never again": a cause that stays wrong keeps
    getting flagged, just less often each time, instead of going
    permanently silent once its first alert fires.

    *backoff_initial_hours* is only the FALLBACK used when the counter's
    own ``backoff_hours`` is missing/invalid (an old counter predating
    this field) — same knob-sourced value :func:`next_board_doctor_counter`
    takes, so a changed config is consistent across both call sites.
    """
    if not counter.get("escalated"):
        return True
    last_alert_at = counter.get("last_alert_at")
    if not last_alert_at:
        return True
    try:
        last = datetime.fromisoformat(str(last_alert_at))
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    backoff_hours = counter.get("backoff_hours")
    try:
        backoff_hours = float(backoff_hours) if backoff_hours else backoff_initial_hours
    except (TypeError, ValueError):
        backoff_hours = backoff_initial_hours
    return (now - last).total_seconds() >= backoff_hours * 3600.0


def _record_board_doctor_observation_raw(
    conn, queue: str, key: str, cause: str,
    *, backoff_initial_hours: float = BOARD_DOCTOR_BACKOFF_INITIAL_HOURS,
) -> dict:
    """Update *queue*/*key*'s convergence counter for *cause* — no commit."""
    rows = _load_board_doctor_rows_raw(conn)
    row_key = _board_doctor_row_key(queue, key)
    updated = next_board_doctor_counter(
        rows.get(row_key), cause, backoff_initial_hours=backoff_initial_hours,
    )
    rows[row_key] = updated
    _save_board_doctor_rows_raw(conn, rows)
    return updated


def record_board_doctor_observation(
    queue: str, key: str, cause: str,
    *, backoff_initial_hours: float = BOARD_DOCTOR_BACKOFF_INITIAL_HOURS,
) -> dict:
    """Record one sweep's observation of *queue*/*key* and return its updated counter.

    Called exactly once per row per sweep, before the sweep decides tier
    and dispatch — see :func:`coord.board_doctor.sweep`, the only caller.
    """
    conn = get_connection()
    updated: dict = {}

    def _write() -> None:
        nonlocal updated
        updated = _record_board_doctor_observation_raw(
            conn, queue, key, cause, backoff_initial_hours=backoff_initial_hours,
        )
        conn.commit()

    retry_on_locked(_write)
    return updated


def mark_board_doctor_escalated(
    queue: str,
    key: str,
    *,
    now: datetime | None = None,
    backoff_initial_hours: float = BOARD_DOCTOR_BACKOFF_INITIAL_HOURS,
    backoff_cap_hours: float = BOARD_DOCTOR_BACKOFF_CAP_HOURS,
) -> None:
    """Flag *queue*/*key*'s CURRENT counter as escalated and record this
    alert's time — no-op if absent.

    Called every time an alert for this row's cause actually fires —
    the first time a row's `count` reaches the convergence limit, and
    again on every later sweep :func:`board_doctor_alert_due` says is due
    (exponential backoff, never "escalate once and go silent forever").
    The first call starts the backoff clock at *backoff_initial_hours*
    (:data:`BOARD_DOCTOR_BACKOFF_INITIAL_HOURS` unless the caller threads
    through ``coordinator.yml``'s ``board_doctor.backoff_initial_hours``);
    every call AFTER that (i.e. ``escalated`` was already ``True``) doubles
    it, capped at *backoff_cap_hours* (:data:`BOARD_DOCTOR_BACKOFF_CAP_HOURS`
    / ``board_doctor.backoff_cap_hours``) — the row gets flagged less often
    the longer it stays wrong, but never stops being flagged.
    """
    conn = get_connection()
    moment = (now or datetime.now(timezone.utc)).isoformat()

    def _write() -> None:
        rows = _load_board_doctor_rows_raw(conn)
        row_key = _board_doctor_row_key(queue, key)
        if row_key in rows:
            already_escalated = bool(rows[row_key].get("escalated"))
            rows[row_key]["escalated"] = True
            rows[row_key]["last_alert_at"] = moment
            if already_escalated:
                prior_backoff = rows[row_key].get("backoff_hours") or backoff_initial_hours
                try:
                    prior_backoff = float(prior_backoff)
                except (TypeError, ValueError):
                    prior_backoff = backoff_initial_hours
                rows[row_key]["backoff_hours"] = min(
                    backoff_cap_hours, prior_backoff * 2
                )
            else:
                rows[row_key]["backoff_hours"] = backoff_initial_hours
            _save_board_doctor_rows_raw(conn, rows)
        conn.commit()

    retry_on_locked(_write)


def board_doctor_row_state(queue: str, key: str) -> dict:
    """*queue*/*key*'s persisted convergence counter (``{}`` if none yet).

    **Local-DB read only** — ``board_meta`` is canonical on the daemon
    host, same limitation :func:`baseline_red_streak` documents, for the
    same reason.
    """
    _thin_client_local_board_guard("board_doctor_row_state")
    rows = _load_board_doctor_rows_raw(get_connection())
    return rows.get(_board_doctor_row_key(queue, key), {})


def prune_stale_head_sha_counters(
    queue: str, row_key: str, namespace: str, *, keep_sha: str,
) -> int:
    """Drop every persisted *queue*/*row_key* counter under *namespace*
    whose head-SHA suffix is not *keep_sha* (#4292).

    A per-head-SHA counter is stored as ``f"{row_key}::{namespace}:{sha}"``
    (see ``coord.board_doctor_policy._ci_infra_rerun_counter_key``) so a
    fresh commit always starts its own fresh rerun budget. But the row
    itself (*queue*/*row_key*) stays the SAME stuck row across pushes, so
    :func:`board_doctor_tracked_rows`/:func:`clear_board_doctor_row` —
    which key on the row surviving at all — never reach a superseded SHA's
    counter: the row is still present, just pointed at a newer SHA. Left
    alone, these pile up forever once a PR gets more than one
    infra-triaged push. Called every time the current head SHA is
    resolved, not just when a fresh counter is written, so a row that
    stays past its rerun cap (never writing a new counter again) still
    sheds its OLDER superseded entries on the next sweep that reads it.

    Returns the number of counters actually dropped (``0`` on a decode
    failure or when nothing matched) — best-effort like every other
    ``board_meta`` write here.
    """
    conn = get_connection()
    dropped = 0

    def _write() -> None:
        nonlocal dropped
        rows = _load_board_doctor_rows_raw(conn)
        prefix = f"{_board_doctor_row_key(queue, row_key)}::{namespace}:"
        keep_full_key = f"{prefix}{keep_sha}"
        stale = [k for k in rows if k.startswith(prefix) and k != keep_full_key]
        if stale:
            for k in stale:
                del rows[k]
            _save_board_doctor_rows_raw(conn, rows)
        conn.commit()
        dropped = len(stale)

    retry_on_locked(_write)
    return dropped


def board_doctor_tracked_rows() -> list[tuple[str, str]]:
    """Every ``(queue, key)`` with a persisted convergence counter (#3758).

    :func:`coord.board_doctor.sweep` reads this against the CURRENT
    sweep's row set to find rows that dropped out — resolved, or no longer
    classified as stuck — so it can clear their counters (see
    :func:`clear_board_doctor_row`). Without this, a row's count/escalated
    state would persist forever once written, even across a full
    resolve-then-recur cycle, which is exactly what "consecutive sweeps"
    promises NOT to do.

    **Local-DB read only** — same limitation as :func:`board_doctor_row_state`.
    """
    _thin_client_local_board_guard("board_doctor_tracked_rows")
    rows = _load_board_doctor_rows_raw(get_connection())
    out: list[tuple[str, str]] = []
    for row_key in rows:
        queue, _, key = row_key.partition(":")
        if key:
            out.append((queue, key))
    return out


def clear_board_doctor_row(queue: str, key: str) -> None:
    """Drop *queue*/*key*'s persisted convergence counter entirely (#3758).

    Called for any previously-tracked row absent from the current sweep's
    row set — the row is no longer stuck (resolved, or no longer matches
    this doctor's "stuck" criteria), so whatever count/escalation it was
    accumulating no longer describes reality. The next time this (queue,
    key) appears, it starts fresh at ``count=1, escalated=False`` exactly
    like a row seen for the first time — the sibling of
    :func:`clear_baseline_red_streak` for this counter.
    """
    conn = get_connection()

    def _write() -> None:
        rows = _load_board_doctor_rows_raw(conn)
        row_key = _board_doctor_row_key(queue, key)
        if row_key in rows:
            del rows[row_key]
            _save_board_doctor_rows_raw(conn, rows)
        conn.commit()

    retry_on_locked(_write)


# ── `coord pr merge` one-shot CI re-run budget ──────────────────────────────
#
# A hand-opened PR has no `merge_queue` row, so `coord pr merge` cannot carry
# a `ci_flaky_reruns` counter the way `coord merge`'s board path does — it
# needs its OWN persisted "have we already spent this PR's one flaky
# re-run?" marker, scoped per (repo, PR, commit) so a later push gets a
# fresh budget. This is deliberately a separate `board_meta` row, not a
# repurposing of `_BOARD_DOCTOR_ROWS_META_KEY`/`record_board_doctor_observation`
# above: `coord.board_doctor.sweep`'s `clear_absent_rows` pass
# (`coord/board_doctor.py`) deletes every tracked `(queue, key)` not present
# in its OWN current sweep's row set, regardless of which `queue` wrote it —
# a hand-opened PR is never one of board_doctor's rows, so a counter stored
# there would be wiped by the very next sweep.
#
# The map is a single JSON `board_meta` row, so it is trimmed the same way
# `record_board_doctor_decision`'s log is: a bound on the OLDEST-inserted
# keys, not a true "merged PRs get removed" prune (there is no event that
# tells this module a PR closed). Insertion order is preserved by Python's
# dict and by `json.dumps`/`json.loads` round-tripping a dict in order, so
# dropping from the front keeps the most-recently-recorded commits.
_PR_MERGE_CI_RERUN_META_KEY = "pr_merge_ci_reruns"

#: Cap on the number of (repo, PR, commit) budgets tracked at once — same
#: "never allowed to grow the `board_meta` row without bound" rationale as
#: :data:`BOARD_DOCTOR_LOG_LIMIT`.
PR_MERGE_CI_RERUN_LIMIT = 1000


def _pr_merge_ci_rerun_key(repo_slug: str, number: int, sha: str) -> str:
    """One budget per (PR, commit) — a later push starts fresh."""
    return f"{repo_slug}#{number}:{sha}"


def _load_pr_merge_ci_reruns_raw(conn) -> dict[str, bool]:
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_PR_MERGE_CI_RERUN_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def pr_merge_ci_rerun_already_attempted(repo_slug: str, number: int, sha: str) -> bool:
    """True once `coord pr merge` has already spent its one re-run for
    *repo_slug*#*number* at *sha* — the idempotency half: a second
    invocation observing the SAME still-red commit must refuse outright,
    not trigger another re-run.

    **Local-DB read only** — same limitation as :func:`board_doctor_row_state`:
    this budget lives in ``board_meta`` on the canonical board (the daemon
    host), so a thin-client `coord pr merge` invocation — the documented
    way to run this command — would otherwise read an empty/stale local
    copy and treat every PR as having a fresh budget, per-machine rather
    than fleet-wide.
    """
    _thin_client_local_board_guard("pr_merge_ci_rerun_already_attempted")
    key = _pr_merge_ci_rerun_key(repo_slug, number, sha)
    return bool(_load_pr_merge_ci_reruns_raw(get_connection()).get(key))


def record_pr_merge_ci_rerun(repo_slug: str, number: int, sha: str) -> None:
    """Mark *repo_slug*#*number*@*sha*'s one `coord pr merge` re-run as spent."""
    conn = get_connection()

    def _write() -> None:
        data = _load_pr_merge_ci_reruns_raw(conn)
        data[_pr_merge_ci_rerun_key(repo_slug, number, sha)] = True
        if len(data) > PR_MERGE_CI_RERUN_LIMIT:
            data = dict(list(data.items())[-PR_MERGE_CI_RERUN_LIMIT:])
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            (_PR_MERGE_CI_RERUN_META_KEY, json.dumps(data)),
            conflict_columns=["key"],
        )
        conn.commit()

    retry_on_locked(_write)


# ── Board-doctor smoke-requeue retries (#3810) ──────────────────────────────
#
# `coord.board_doctor_permissions.sweep_smoke_requeue` clears a work row
# parked at the #2272 mute-leg budget (`coord.smoke.MUTE_SMOKE_LEG_BUDGET`)
# so it re-enters the normal Test-stage dispatch scan, bounded by its own
# `coord.smoke.BOARD_DOCTOR_REQUEUE_BUDGET` separate budget. That budget
# cannot live in `test_reason` the way the #2272/#3315/#3737 tallies in
# `coord.smoke` do: `coord.notify._record_smoke_verdict` overwrites
# `test_reason` wholesale on every subsequent mute leg, discarding anything
# else stored there. It also cannot live in the `_BOARD_DOCTOR_ROWS_META_KEY`
# convergence counter above: `coord.board_doctor.sweep`'s `clear_absent_rows`
# pass deletes any `(queue, key)` not present in its OWN current sweep's row
# set, and clearing `test_state` makes the row stop matching
# `coord.board_doctor.smoke_no_verdict_rows`'s detection predicate on the
# very next sweep — wiping the counter at exactly the moment it needs to
# persist. So, same rationale as the PR-merge-CI-rerun budget just above:
# a separate `board_meta` row, keyed by assignment id so a later fresh
# dispatch against the same issue gets a fresh budget.
_BOARD_DOCTOR_SMOKE_REQUEUE_META_KEY = "board_doctor_smoke_requeues"

#: Cap on the number of assignment-id budgets tracked at once — same
#: "never allowed to grow the `board_meta` row without bound" rationale as
#: :data:`PR_MERGE_CI_RERUN_LIMIT`.
BOARD_DOCTOR_SMOKE_REQUEUE_LIMIT = 1000


def _load_board_doctor_smoke_requeues_raw(conn) -> dict[str, int]:
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_BOARD_DOCTOR_SMOKE_REQUEUE_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def board_doctor_smoke_requeue_count(assignment_id: str) -> int:
    """How many times board-doctor has already requeued *assignment_id* off
    a #2272 mute-leg park (0 if never).

    **Local-DB read only** — same limitation as
    :func:`pr_merge_ci_rerun_already_attempted`: this budget lives in
    ``board_meta`` on the canonical board (the daemon host), so a
    thin-client read would otherwise see an empty/stale local copy.
    """
    _thin_client_local_board_guard("board_doctor_smoke_requeue_count")
    data = _load_board_doctor_smoke_requeues_raw(get_connection())
    try:
        return int(data.get(assignment_id, 0))
    except (TypeError, ValueError):  # pragma: no cover — only ints ever written
        return 0


def record_board_doctor_smoke_requeue(assignment_id: str) -> int:
    """Increment and persist *assignment_id*'s board-doctor smoke-requeue
    count, returning the new count."""
    conn = get_connection()
    result: dict[str, int] = {}

    def _write() -> None:
        data = _load_board_doctor_smoke_requeues_raw(conn)
        try:
            current = int(data.get(assignment_id, 0))
        except (TypeError, ValueError):  # pragma: no cover
            current = 0
        new_count = current + 1
        data[assignment_id] = new_count
        if len(data) > BOARD_DOCTOR_SMOKE_REQUEUE_LIMIT:
            data = dict(list(data.items())[-BOARD_DOCTOR_SMOKE_REQUEUE_LIMIT:])
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            (_BOARD_DOCTOR_SMOKE_REQUEUE_META_KEY, json.dumps(data)),
            conflict_columns=["key"],
        )
        conn.commit()
        result["count"] = new_count

    retry_on_locked(_write)
    return result["count"]


# #3847: the fix-it tier's one-shot auto-rebudget cap. Unlike the smoke-
# requeue budget just above — deliberately keyed by assignment id so a
# fresh dispatch against the same issue gets a fresh budget — this cap must
# NOT reset on a fresh assignment: #3767's load-bearing safety property is
# "at most one auto-rebudget per issue, ever", enforced across any number of
# `remove`+`add` cycles on the live drive-queue row (#3756 only made the
# *existing* fix-round ceiling consulted fleet-wide for the SAME live row;
# it does not survive a remove+add, which stamps a brand-new row). Keying
# this by `f"{repo_name}#{issue_number}"` alone — never by assignment id or
# row key, both of which change across a remove+add — is what makes it
# survive that cycle. It is a plain boolean (spent or not), not a counter:
# there is no "budget" to exhaust past one.
_BOARD_DOCTOR_FIXIT_REBUDGET_META_KEY = "board_doctor_fixit_rebudgets"

#: Cap on the number of issue-keyed flags tracked at once — same
#: "never allowed to grow the `board_meta` row without bound" rationale as
#: :data:`BOARD_DOCTOR_SMOKE_REQUEUE_LIMIT`.
BOARD_DOCTOR_FIXIT_REBUDGET_LIMIT = 1000


def _board_doctor_fixit_rebudget_key(repo_name: str, issue_number: int) -> str:
    return f"{repo_name}#{issue_number}"


def _load_board_doctor_fixit_rebudgets_raw(conn) -> dict[str, bool]:
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_BOARD_DOCTOR_FIXIT_REBUDGET_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def board_doctor_fixit_rebudget_spent(repo_name: str, issue_number: int) -> bool:
    """Has board-doctor's fix-it tier already spent its one lifetime
    auto-rebudget leg on *repo_name*#*issue_number* (#3847)?

    **Local-DB read only** — same limitation as
    :func:`board_doctor_smoke_requeue_count`: this flag lives in
    ``board_meta`` on the canonical board (the daemon host), so a
    thin-client read would otherwise see an empty/stale local copy.
    """
    _thin_client_local_board_guard("board_doctor_fixit_rebudget_spent")
    data = _load_board_doctor_fixit_rebudgets_raw(get_connection())
    return bool(data.get(_board_doctor_fixit_rebudget_key(repo_name, issue_number), False))


def record_board_doctor_fixit_rebudget_spent(repo_name: str, issue_number: int) -> None:
    """Mark *repo_name*#*issue_number* as having spent its one lifetime
    board-doctor fix-it auto-rebudget leg (#3847).

    Idempotent — recording an already-spent issue is a no-op write, not an
    increment, since this is a boolean flag rather than a count.
    """
    conn = get_connection()

    def _write() -> None:
        data = _load_board_doctor_fixit_rebudgets_raw(conn)
        key = _board_doctor_fixit_rebudget_key(repo_name, issue_number)
        data[key] = True
        if len(data) > BOARD_DOCTOR_FIXIT_REBUDGET_LIMIT:
            data = dict(list(data.items())[-BOARD_DOCTOR_FIXIT_REBUDGET_LIMIT:])
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            (_BOARD_DOCTOR_FIXIT_REBUDGET_META_KEY, json.dumps(data)),
            conflict_columns=["key"],
        )
        conn.commit()

    retry_on_locked(_write)


# #4310: the `resume-cap-stale` cause's own one-shot auto-requeue cap — the
# identical "at most once per issue, ever, across any number of remove+add
# cycles" shape :data:`_BOARD_DOCTOR_FIXIT_REBUDGET_META_KEY` already uses,
# for the identical reason: without it, a row whose `after=` graph reads
# healthy right now but goes on to re-block and re-cap for some OTHER cause
# later would get auto-requeued again and again, forever — the exact
# unbounded loop `coord.board_doctor.resume_cap_stale_for_entry` must never
# become. A separate `board_meta` key from the fix-it rebudget's, since the
# two tiers' lifetime budgets are independent of each other.
_BOARD_DOCTOR_RESUME_CAP_STALE_META_KEY = "board_doctor_resume_cap_stale"

#: Same bound, same rationale, as :data:`BOARD_DOCTOR_FIXIT_REBUDGET_LIMIT`.
BOARD_DOCTOR_RESUME_CAP_STALE_LIMIT = 1000


def _board_doctor_resume_cap_stale_key(repo_name: str, issue_number: int) -> str:
    return f"{repo_name}#{issue_number}"


def _load_board_doctor_resume_cap_stales_raw(conn) -> dict[str, bool]:
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_BOARD_DOCTOR_RESUME_CAP_STALE_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def board_doctor_resume_cap_stale_spent(repo_name: str, issue_number: int) -> bool:
    """Has board-doctor's `resume-cap-stale` cause already spent its one
    lifetime auto-requeue leg on *repo_name*#*issue_number* (#4310)?

    **Local-DB read only** — same limitation as
    :func:`board_doctor_fixit_rebudget_spent`: this flag lives in
    ``board_meta`` on the canonical board (the daemon host), so a
    thin-client read would otherwise see an empty/stale local copy.
    """
    _thin_client_local_board_guard("board_doctor_resume_cap_stale_spent")
    data = _load_board_doctor_resume_cap_stales_raw(get_connection())
    return bool(data.get(_board_doctor_resume_cap_stale_key(repo_name, issue_number), False))


def record_board_doctor_resume_cap_stale_spent(repo_name: str, issue_number: int) -> None:
    """Mark *repo_name*#*issue_number* as having spent its one lifetime
    `resume-cap-stale` auto-requeue leg (#4310).

    Idempotent — recording an already-spent issue is a no-op write, not an
    increment, since this is a boolean flag rather than a count.
    """
    conn = get_connection()

    def _write() -> None:
        data = _load_board_doctor_resume_cap_stales_raw(conn)
        key = _board_doctor_resume_cap_stale_key(repo_name, issue_number)
        data[key] = True
        if len(data) > BOARD_DOCTOR_RESUME_CAP_STALE_LIMIT:
            data = dict(list(data.items())[-BOARD_DOCTOR_RESUME_CAP_STALE_LIMIT:])
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            (_BOARD_DOCTOR_RESUME_CAP_STALE_META_KEY, json.dumps(data)),
            conflict_columns=["key"],
        )
        conn.commit()

    retry_on_locked(_write)


# ── #3859: per-repo merge-gate reservation (checks_stale sibling races) ────
#
# Persisted in `board_meta`, the same one-JSON-blob-per-key seam
# `_BOARD_DOCTOR_FIXIT_REBUDGET_META_KEY` uses just above. Maps
# `repo_name -> {"holder": "repo#issue", "expires_at": epoch_seconds}` — one
# row reserves the merge gate for the WHOLE repo at a time: once a
# `checks_stale` sibling-merge race is recognized, the row that just
# finished a successful stale-rebase gets first claim on the gate until its
# re-run CI completes and it merges, or the reservation times out, so a
# sibling PR's CI finishing first can no longer leapfrog it indefinitely.
_MERGE_RESERVATION_META_KEY = "checks_stale_merge_reservations"

#: Cap on the number of repo-keyed reservations tracked at once — same
#: "never allowed to grow the `board_meta` row without bound" rationale as
#: :data:`BOARD_DOCTOR_FIXIT_REBUDGET_LIMIT`. A reservation is one row per
#: repo, so this is generous headroom, not a tuning knob.
MERGE_RESERVATION_LIMIT = 500


def _load_merge_reservations_raw(conn) -> dict[str, dict]:
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_MERGE_RESERVATION_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def list_merge_reservations() -> dict[str, dict]:
    """Every currently-live merge-gate reservation, keyed by repo (#3859).

    Same expiry rule as :func:`get_merge_reservation` — an entry whose
    ``expires_at`` has passed is omitted, not returned stale. Used by
    cleanup passes that need to release a reservation whose holder stopped
    being live (merged, or no longer stale) without already knowing which
    repo to ask about.
    """
    _thin_client_local_board_guard("list_merge_reservations")
    now = time.time()
    data = _load_merge_reservations_raw(get_connection())
    return {
        repo_name: dict(entry)
        for repo_name, entry in data.items()
        if isinstance(entry, dict)
        and isinstance(entry.get("expires_at"), (int, float))
        and entry["expires_at"] > now
    }


def get_merge_reservation(repo_name: str) -> dict | None:
    """The live merge-gate reservation for *repo_name*, or ``None`` if there
    isn't one or it has expired (#3859).

    **Local-DB read only** — same limitation as
    :func:`board_doctor_fixit_rebudget_spent`: this lives in ``board_meta``
    on the canonical board, so a thin-client read would otherwise see an
    empty/stale local copy.

    An expired reservation (``expires_at`` in the past) reads back as
    ``None`` with no separate cleanup sweep needed — the TTL itself is the
    one source of truth for "is this still held", never a background job
    racing the reader.
    """
    _thin_client_local_board_guard("get_merge_reservation")
    data = _load_merge_reservations_raw(get_connection())
    entry = data.get(repo_name)
    if not isinstance(entry, dict):
        return None
    expires_at = entry.get("expires_at")
    if not isinstance(expires_at, (int, float)) or expires_at <= time.time():
        return None
    return dict(entry)


def reserve_merge_slot(repo_name: str, holder_key: str, ttl_seconds: float) -> bool:
    """Claim the merge-gate reservation for *repo_name* on behalf of
    *holder_key* (a ``"repo#issue"`` row key), good for *ttl_seconds* (#3859).

    Returns ``True`` when the slot is now held by *holder_key* — either it
    was free (no reservation, or an expired one), or *holder_key* already
    held it (renewing the TTL on re-reservation is allowed; it is not a
    conflict with itself). Returns ``False`` without writing anything when a
    DIFFERENT holder's reservation is still live — the caller must defer,
    never overwrite another row's claim.

    **Local-DB write only** — same limitation as :func:`get_merge_
    reservation`'s read; see that docstring.
    """
    _thin_client_local_board_guard("reserve_merge_slot")
    conn = get_connection()
    result = {"ok": False}

    def _write() -> None:
        data = _load_merge_reservations_raw(conn)
        existing = data.get(repo_name)
        if (
            isinstance(existing, dict)
            and existing.get("holder") != holder_key
            and isinstance(existing.get("expires_at"), (int, float))
            and existing["expires_at"] > time.time()
        ):
            result["ok"] = False
            return
        data[repo_name] = {
            "holder": holder_key,
            "expires_at": time.time() + ttl_seconds,
        }
        if len(data) > MERGE_RESERVATION_LIMIT:
            # #3859 review: evict by oldest `expires_at`, not by insertion
            # order — a `dict`'s insertion order is NOT re-set when an
            # existing key is reassigned (e.g. a renewed reservation), so
            # the previous `list(data.items())[-LIMIT:]` could in principle
            # evict the entry this very write just made current. Unreachable
            # at today's ~500-repo fleet size, but evicting by actual
            # recency is the obviously-correct rule to keep regardless.
            data = dict(
                sorted(
                    data.items(), key=lambda kv: kv[1].get("expires_at", 0),
                )[-MERGE_RESERVATION_LIMIT:]
            )
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            (_MERGE_RESERVATION_META_KEY, json.dumps(data)),
            conflict_columns=["key"],
        )
        conn.commit()
        result["ok"] = True

    retry_on_locked(_write)
    return result["ok"]


def release_merge_reservation(repo_name: str, holder_key: str | None = None) -> bool:
    """Release *repo_name*'s merge-gate reservation (#3859).

    When *holder_key* is given, only releases a reservation CURRENTLY held
    by that exact key — a stale caller (e.g. a tick that lost a race to a
    later reservation on the same repo) cannot release a row it no longer
    owns. ``None`` releases unconditionally (an operator-level clear).
    Returns ``True`` only when a reservation was actually removed; ``False``
    means "nothing to release" — already absent/expired, or held by someone
    else.

    **Local-DB write only** — same limitation as :func:`get_merge_
    reservation`'s read; see that docstring.
    """
    _thin_client_local_board_guard("release_merge_reservation")
    conn = get_connection()
    result = {"ok": False}

    def _write() -> None:
        data = _load_merge_reservations_raw(conn)
        existing = data.get(repo_name)
        if not isinstance(existing, dict):
            result["ok"] = False
            return
        if holder_key is not None and existing.get("holder") != holder_key:
            result["ok"] = False
            return
        del data[repo_name]
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            (_MERGE_RESERVATION_META_KEY, json.dumps(data)),
            conflict_columns=["key"],
        )
        conn.commit()
        result["ok"] = True

    retry_on_locked(_write)
    return result["ok"]


#: Actions a decision log entry needs an eventual outcome for — the
#: sweep actually DID something to the row, as opposed to merely
#: observing it (`converged-noop`, `investigate-deferred`,
#: `suppressed-baseline-red`, `no-dispatcher`) or failing to confirm
#: anything happened (`auto-dispatch-noop`, `alert-failed`,
#: `alert-skipped`). Shared by :func:`record_board_doctor_decision` (which
#: stamps a fresh entry's ``outcome`` as ``None`` only when its action is
#: in this set — every other action is recorded with ``outcome=None``
#: that no later sweep will ever try to fill in, so a report never shows
#: a misleading "still pending" against something the doctor never
#: actually acted on) and :func:`pending_board_doctor_outcomes`.
BOARD_DOCTOR_OUTCOME_ACTIONS = frozenset({"auto-dispatch", "alert"})


#: Outcomes :func:`evaluate_board_doctor_outcome` can return. Includes
#: ``"progressed_by_other"`` (#3889) alongside the original three — a row
#: that unstuck itself via an operator action (``remove``/``add``/``merge
#: --override-human-required``), a hand merge/unrelated branch landing, or
#: the ordinary drive loop, not this doctor's own confirmed action, so
#: crediting it as plain ``"progressed"`` would let `coord drive-queue
#: doctor-log --summary` take credit for a human's fix. The evidence for
#: this is :mod:`coord.block_log`'s ``human_acted``/``resolution`` fields —
#: see :func:`coord.board_doctor._board_doctor_other_resolutions`.
BOARD_DOCTOR_OUTCOME_VALUES = frozenset(
    {"progressed", "progressed_by_other", "unchanged", "regressed"}
)


def _board_doctor_log_row_to_dict(row: Any) -> dict:
    """One ``board_doctor_log`` SQL row -> the dict shape every caller of
    :func:`board_doctor_decisions` has always received (unchanged across
    the #3889 JSON-blob -> table migration, so no caller needed to change).

    ``outcome`` is omitted entirely (not just ``None``) for a row whose
    ``action`` is outside :data:`BOARD_DOCTOR_OUTCOME_ACTIONS` — the
    column always exists in SQL, but a `converged-noop`/`no-dispatcher`/
    deferred decision was never actionable in the first place, and must
    never look like a verdict still pending (see
    :func:`record_board_doctor_decision`'s own docstring on the same
    distinction).
    """
    try:
        evidence = json.loads(row["evidence_json"] or "[]")
    except ValueError:
        evidence = []
    if not isinstance(evidence, list):
        evidence = []
    out = {
        "sweep_id": row["sweep_id"],
        "queue": row["queue"],
        "key": row["key"],
        "cause": row["cause"],
        "tier": row["tier"],
        "action": row["action"],
        "count": row["count"],
        "escalated": bool(row["escalated"]),
        "confidence": row["confidence"],
        "evidence": evidence,
        "recorded_at": row["recorded_at"],
    }
    if row["outcome"] is not None or row["action"] in BOARD_DOCTOR_OUTCOME_ACTIONS:
        out["outcome"] = row["outcome"]
    return out


def prune_board_doctor_log(
    *, retention_days: float | None = None, now: datetime | None = None
) -> int:
    """Delete ``board_doctor_log`` rows older than *retention_days*
    (:data:`BOARD_DOCTOR_LOG_RETENTION_DAYS` — 90 — when ``None`` or
    non-positive, the fallback also used when ``coordinator.yml``'s
    ``board_doctor.log_retention_days`` is unset or unreadable), then
    enforces the hard :data:`BOARD_DOCTOR_LOG_LIMIT` backstop on whatever
    remains (never the primary retention mechanism — see that constant).

    Called ONCE per sweep (``coord.board_doctor.sweep``), with the fleet's
    live config knob threaded through, rather than from inside every
    :func:`record_board_doctor_decision` call — a sweep can log dozens of
    rows in one pass and this is cheap but not free. Returns the number of
    rows the age-based prune deleted (the hard backstop's own deletions,
    when it fires, are not counted — it is a rare safety net, not a number
    an operator needs to watch).
    """
    days = retention_days if retention_days and retention_days > 0 else BOARD_DOCTOR_LOG_RETENTION_DAYS
    moment = now or datetime.now(timezone.utc)
    cutoff = moment.timestamp() - days * 86400.0
    conn = get_connection()

    def _write() -> int:
        cur = sql.execute(
            conn, "DELETE FROM board_doctor_log WHERE recorded_at_ts < ?", (cutoff,),
        )
        deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        total_row = sql.execute(conn, "SELECT COUNT(*) AS n FROM board_doctor_log").fetchone()
        total = int(total_row["n"]) if total_row else 0
        if total > BOARD_DOCTOR_LOG_LIMIT:
            sql.execute(
                conn,
                "DELETE FROM board_doctor_log WHERE id NOT IN "
                "(SELECT id FROM board_doctor_log ORDER BY id DESC LIMIT ?)",
                (BOARD_DOCTOR_LOG_LIMIT,),
            )
        conn.commit()
        return deleted

    return retry_on_locked(_write)


def record_board_doctor_decision(entry: dict) -> None:
    """Insert one row's sweep outcome into the durable ``board_doctor_log``
    table (#3889 — previously one more JSON object appended to a single
    ``board_meta`` blob).

    *entry* is caller-shaped (``coord.board_doctor.sweep`` is the only
    caller). An ``outcome`` key of ``None`` is added (never overwriting a
    caller-supplied one) for every entry whose ``action`` is in
    :data:`BOARD_DOCTOR_OUTCOME_ACTIONS` — the ones
    :func:`pending_board_doctor_outcomes` will later look for and
    :func:`record_board_doctor_outcome` will fill in — so the schema is
    consistent across every entry from the moment it is written.

    Retention (:func:`prune_board_doctor_log`) is NOT run from here — see
    that function's docstring; the caller runs it once per sweep instead.
    """
    conn = get_connection()
    stamped = dict(entry)
    if "outcome" not in stamped and entry.get("action") in BOARD_DOCTOR_OUTCOME_ACTIONS:
        stamped["outcome"] = None
    recorded_at = stamped.get("recorded_at")
    recorded_at_ts = board_doctor_decision_ts(stamped) if recorded_at else None
    if recorded_at_ts is None:
        recorded_at_ts = time.time()
        recorded_at = datetime.fromtimestamp(recorded_at_ts, tz=timezone.utc).isoformat()
    evidence = stamped.get("evidence")

    def _write() -> None:
        sql.execute(
            conn,
            """INSERT INTO board_doctor_log (
                sweep_id, queue, key, cause, tier, action, count, escalated,
                confidence, evidence_json, outcome, recorded_at, recorded_at_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(stamped.get("sweep_id") or ""),
                str(stamped.get("queue") or ""),
                str(stamped.get("key") or ""),
                str(stamped.get("cause") or ""),
                str(stamped.get("tier") or ""),
                str(stamped.get("action") or ""),
                int(stamped.get("count") or 0),
                1 if stamped.get("escalated") else 0,
                str(stamped.get("confidence") or ""),
                json.dumps(evidence if isinstance(evidence, list) else []),
                stamped.get("outcome"),
                recorded_at,
                recorded_at_ts,
            ),
        )
        conn.commit()

    retry_on_locked(_write)


def record_board_doctor_outcome(sweep_id: str, queue: str, key: str, outcome: str) -> None:
    """Fill in a PREVIOUSLY-recorded decision's ``outcome`` — the one
    the doctor fired at ``sweep_id`` for ``queue``/``key`` — so the
    durable log can answer "did this action actually work?" rather than
    just "what did the doctor try?"

    *outcome* is one of :data:`BOARD_DOCTOR_OUTCOME_VALUES` — including
    ``"progressed_by_other"`` (#3889) when the caller (``coord.
    board_doctor.sweep``) has independent evidence something other than
    this doctor's own confirmed action moved the row.

    No-op if no matching row is found (already pruned, or the caller
    passed a stale identifier) — this never inserts a new log entry, only
    updates one that already exists.

    Raises :class:`ValueError` for an *outcome* outside
    :data:`BOARD_DOCTOR_OUTCOME_VALUES` (#3889 review) — a declared
    vocabulary nothing enforced would silently drift the moment a caller
    typo'd or extended it without updating the frozenset alongside.
    """
    if outcome not in BOARD_DOCTOR_OUTCOME_VALUES:
        raise ValueError(
            f"record_board_doctor_outcome: outcome {outcome!r} not in "
            f"BOARD_DOCTOR_OUTCOME_VALUES ({sorted(BOARD_DOCTOR_OUTCOME_VALUES)})"
        )
    conn = get_connection()

    def _write() -> None:
        sql.execute(
            conn,
            "UPDATE board_doctor_log SET outcome = ? "
            "WHERE sweep_id = ? AND queue = ? AND key = ?",
            (outcome, sweep_id, queue, key),
        )
        conn.commit()

    retry_on_locked(_write)


def pending_board_doctor_outcomes() -> list[dict]:
    """Every logged decision still waiting on an :func:`record_board_doctor_outcome`
    call — ``action`` in :data:`BOARD_DOCTOR_OUTCOME_ACTIONS` and
    ``outcome`` still ``None`` — oldest first, so a caller backfilling
    outcomes processes the longest-waiting entries first.

    Filters in SQL (#3889 review) rather than pulling every row in the
    durable log and throwing most of them away in Python — a sweep on a
    fleet with months of history must not materialise the whole table on
    every single pass just to find the handful still pending a verdict.

    **Local-DB read only** — same limitation as :func:`board_doctor_row_state`.
    """
    _thin_client_local_board_guard("pending_board_doctor_outcomes")
    return board_doctor_decisions(
        actions=sorted(BOARD_DOCTOR_OUTCOME_ACTIONS), outcome_is_null=True,
    )


def regradable_board_doctor_outcomes() -> list[dict]:
    """Every logged decision whose outcome is :data:`BOARD_DOCTOR_OUTCOME_REGRADABLE`
    (``"unchanged"``/``"regressed"``, #3907) — already graded once, but not
    yet confirmed ``"progressed"``/``"progressed_by_other"``, so a LATER
    sweep whose row has since reached a done-like state (or simply moved
    on to a different cause) can still correct the verdict. Oldest first,
    same ordering contract as :func:`pending_board_doctor_outcomes`, whose
    ``None``-outcome counterpart this is.

    **Local-DB read only** — same limitation as :func:`board_doctor_row_state`.
    """
    _thin_client_local_board_guard("regradable_board_doctor_outcomes")
    return board_doctor_decisions(
        actions=sorted(BOARD_DOCTOR_OUTCOME_ACTIONS),
        outcomes=sorted(BOARD_DOCTOR_OUTCOME_REGRADABLE),
    )


def evaluate_board_doctor_outcome(
    decision: dict, current: dict | None, *, attributed_to_other: bool = False,
) -> str:
    """Pure verdict for one PAST decision, given the SAME row's counter
    state at a later sweep: one of :data:`BOARD_DOCTOR_OUTCOME_VALUES`.

    *current* is ``None`` when the row no longer appears in the current
    sweep's stuck set at all — resolved, which is unambiguously progress.
    A cause change (even to a different still-stuck cause) also reads as
    progress: the specific problem *decision* acted on stopped recurring.
    Staying on the exact same cause reads as ``"unchanged"`` by default,
    or ``"regressed"`` when it has freshly escalated — i.e. the action
    *decision* took did not keep the row from getting bad enough to need
    a human.

    *attributed_to_other* (#3889) is ``True`` when the CALLER has
    independent evidence — a ``coord.block_log`` episode showing
    ``human_acted=True`` (an operator ``remove``/``add``, a logged
    intervention, a Gate-A sign-off) resolved between *decision*'s own
    ``recorded_at`` and now, or any other signal the caller trusts — that
    something OTHER than this doctor's own confirmed action is what
    actually moved this row. Downgrades what would otherwise read as
    ``"progressed"`` to ``"progressed_by_other"`` so `coord drive-queue
    doctor-log --summary` never credits the doctor for a human's (or the
    ordinary drive loop's) fix. Never changes an ``"unchanged"``/
    ``"regressed"`` verdict — those are about the row STAYING wrong, which
    nothing excuses crediting away.

    Stays pure (no DB read) by design — exactly like the rest of this
    outcome machinery, so the attribution rule is unit-testable with a
    plain ``bool`` rather than needing a live block log in every test.
    """
    if current is None:
        return "progressed_by_other" if attributed_to_other else "progressed"
    if current.get("cause") != decision.get("cause"):
        return "progressed_by_other" if attributed_to_other else "progressed"
    if bool(current.get("escalated")) and not bool(decision.get("escalated")):
        return "regressed"
    return "unchanged"


def board_doctor_decisions(
    limit: int | None = None,
    *,
    since: float | None = None,
    repo: str | None = None,
    issue: int | None = None,
    action: str | None = None,
    actions: Sequence[str] | None = None,
    outcome_is_null: bool = False,
    outcomes: Sequence[str] | None = None,
) -> list[dict]:
    """The persisted decision log, oldest first.

    All filters are optional and AND together. *since* is a POSIX
    timestamp — only entries whose ``recorded_at`` is at or after it are
    kept. *repo*/*issue* match against ``key`` (``"repo#issue"``, the same
    `coord.drive_queue.entry_key` form every drive-queue row uses); a
    merge-queue row whose own key does not parse that way never matches
    either filter rather than raising. *limit* is applied LAST, after
    every filter, so it means "the most recent N matching entries," not
    "scan only the most recent N before filtering."

    *action* is a single exact match; *actions* (#3889 review) is its
    "one of several" counterpart — :func:`pending_board_doctor_outcomes`
    wants ``action IN (...)``, not a second Python-side filter after
    pulling every row. Passing both is redundant but not a conflict: both
    are ANDed in, same as every other filter here.

    *outcome_is_null* (#3889 review) pushes "outcome still pending" into
    SQL instead of Python — again for :func:`pending_board_doctor_outcomes`,
    so a sweep with a large durable log never materialises every row just
    to throw most of them away.

    *outcomes* (#3907) is *outcome_is_null*'s "already graded, but with
    one of these specific verdicts" counterpart — :func:`regradable_board_doctor_outcomes`
    wants ``outcome IN ('unchanged', 'regressed')``, same SQL-side
    filtering rationale. Passing both *outcome_is_null* and *outcomes* is
    redundant (mutually exclusive in SQL — a column cannot be both
    ``NULL`` and ``IN (...)``) but not a conflict: both are ANDed in,
    same as every other filter here, so the combination simply returns
    nothing.

    **Local-DB read only** — same limitation as :func:`board_doctor_row_state`.
    """
    _thin_client_local_board_guard("board_doctor_decisions")
    conn = get_connection()
    sql_text = "SELECT * FROM board_doctor_log WHERE 1=1"
    params: list[Any] = []
    if since is not None:
        sql_text += " AND recorded_at_ts >= ?"
        params.append(since)
    if action is not None:
        sql_text += " AND action = ?"
        params.append(action)
    if actions:
        placeholders = ", ".join("?" for _ in actions)
        sql_text += f" AND action IN ({placeholders})"
        params.extend(actions)
    if outcome_is_null:
        sql_text += " AND outcome IS NULL"
    if outcomes:
        placeholders = ", ".join("?" for _ in outcomes)
        sql_text += f" AND outcome IN ({placeholders})"
        params.extend(outcomes)
    sql_text += " ORDER BY id ASC"
    rows = sql.execute(conn, sql_text, tuple(params)).fetchall()
    out = [_board_doctor_log_row_to_dict(row) for row in rows]
    if repo is not None or issue is not None:
        out = [item for item in out if _board_doctor_key_matches(item, repo, issue)]
    return out if limit is None else out[-limit:]


def board_doctor_decision_ts(item: dict) -> float | None:
    """A decision dict's ``recorded_at`` as a POSIX timestamp, or ``None``
    if it is missing or unparseable (#3889 review).

    Public because :mod:`coord.board_doctor` and
    :mod:`coord.board_doctor_policy` are both legitimate consumers — they
    need the SAME ``recorded_at`` -> timestamp reading
    :func:`record_board_doctor_decision` and :func:`prune_board_doctor_log`
    already use internally, not a second guess at it. One question, one
    answer (#2085): every ``recorded_at`` parse in this module routes
    through this helper rather than re-deriving it.
    """
    recorded_at = item.get("recorded_at")
    if not isinstance(recorded_at, str):
        return None
    try:
        return datetime.fromisoformat(recorded_at).timestamp()
    except ValueError:
        return None


def _board_doctor_key_matches(item: dict, repo: str | None, issue: int | None) -> bool:
    key = str(item.get("key") or "")
    item_repo, sep, item_issue = key.rpartition("#")
    if not sep:
        return False
    if repo is not None and item_repo != repo:
        return False
    if issue is not None:
        try:
            if int(item_issue) != int(issue):
                return False
        except ValueError:
            return False
    return True


def record_uat_verdict(
    *,
    assignment_id: str,
    uat_state: str | None,
    uat_reason: str | None = None,
    actor: str = "operator",
) -> None:
    """Record a UAT-gate verdict on one assignment — routes to the daemon when set.

    #2687: the single-row analogue of :func:`record_test_verdict`, for
    ``coord uat <id> --passed|--failed [--note TEXT]``. Deliberately
    narrower than the Test gate's verdict: only ``"passed"``/``"failed"``
    (no ``"skipped"``/``"running"``) — a human either looked at the preview
    and it's fine, or it isn't; there is no "trivial, nothing to look at"
    case the way a code change can be, and no unattended driver claims a
    UAT verdict on its own.

    ``uat_state=None`` clears the verdict back to ``NULL``, mirroring
    ``record_test_verdict``'s reset case — used to un-stick a merge queue
    entry rather than force a fresh ``--passed``/``--failed``.

    *actor* (#3188) records WHO supplied this verdict: ``"operator"`` (the
    default — a human ran ``coord uat`` themselves) or ``"customer"`` (a
    portal preview sign-off, via
    :func:`coord.portal_sync._consume_preview_verdicts`) — so the board can
    say who approved, the same way :func:`coord.merge_queue.
    evaluate_uat_verdict`'s message already names the assignment. This
    function has exactly two callers (``coord uat`` and that portal
    consumer) and no automatic fold ever reaches it, so a call here is
    always a deliberate act by a human or an event the customer themselves
    triggered — never something else quietly re-deriving a verdict. When a
    call here actually *changes* a previously-recorded verdict (a different
    state, or the same state re-attributed to a different actor), the prior
    one is preserved rather than silently replaced — see
    :func:`_record_uat_verdict_local`'s ``uat_prior`` handling — so an
    operator's ``--passed`` landing on top of a customer's
    ``changes_requested`` still shows BOTH on the board, not just the
    winner.
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/uat-verdict",
        {
            "assignment_id": assignment_id,
            "uat_state": uat_state,
            "uat_reason": uat_reason,
            "actor": actor,
        },
    )
    if resp is not None:
        return
    _record_uat_verdict_local(
        assignment_id=assignment_id,
        uat_state=uat_state,
        uat_reason=uat_reason,
        actor=actor,
    )


def _record_uat_verdict_local(
    *,
    assignment_id: str,
    uat_state: str | None,
    uat_reason: str | None = None,
    actor: str = "operator",
) -> None:
    """UPDATE the assignment's uat_state/uat_reason/uat_actor.

    #2687: single-row writer, mirroring
    :func:`_record_test_verdict_local` — kept deliberately simpler: no
    legacy mirror column, no SHA/patch-id staleness anchor (a UAT verdict
    isn't a re-runnable measurement — see ``coord.models.Assignment.
    uat_state``'s docstring for why), just the verdict, an audit row, and
    (on a failure) a durable issue-context entry so the next agent on the
    issue sees WHY without re-fetching the PR.

    #3188: before overwriting, reads back whatever verdict is currently
    stored. If this write actually replaces a REAL prior verdict with a
    different one (different ``uat_state``, or the same state now
    attributed to a different ``actor``), that prior ``(state, reason,
    actor)`` is folded into ``uat_prior`` (JSON) instead of being discarded
    — a customer's ``changes_requested`` must not vanish with no trace the
    moment an operator's ``--passed`` lands on top of it (or vice versa).
    Only ever holds the ONE verdict immediately before this write, not a
    full history — the complete trail of every verdict this assignment has
    ever carried is the audit log below (``event_type=f"uat_{uat_state}"``),
    which this function ALSO writes on every terminal verdict; ``uat_prior``
    exists so the board can show the conflict without a separate audit
    query for the common one-override case.
    """
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT repo_name, issue_number, machine_name, uat_state, "
        "uat_reason, uat_actor FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()

    uat_prior_json: str | None = None
    if (
        uat_state is not None
        and row is not None
        and row["uat_state"] is not None
        and (
            row["uat_state"] != uat_state
            or (row["uat_actor"] or "operator") != actor
        )
    ):
        uat_prior_json = json.dumps({
            "state": row["uat_state"],
            "reason": row["uat_reason"],
            "actor": row["uat_actor"] or "operator",
        })

    sql.execute(conn,
        "UPDATE assignments SET uat_state=?, uat_reason=?, uat_actor=?, "
        "uat_prior=COALESCE(?, uat_prior) WHERE assignment_id=?",
        (
            uat_state,
            uat_reason,
            actor if uat_state is not None else None,
            uat_prior_json,
            assignment_id,
        ),
    )
    conn.commit()

    if row is not None and uat_state is not None:
        # Mirrors record_test_verdict's `test_state is not None` guard —
        # clearing a verdict (uat_state=None) is a reset, not an event.
        # #3188: `actor="operator"` keeps the pre-existing "user" audit
        # convention (a human ran `coord uat` themselves); any other actor
        # (currently only "customer") is recorded verbatim so the audit log
        # distinguishes a portal sign-off from an operator's own call.
        details: dict[str, Any] = {"uat_reason": uat_reason, "uat_actor": actor}
        if uat_prior_json:
            details["uat_overrode"] = json.loads(uat_prior_json)
        _record_audit(
            tier="business",
            category="test",
            event_type=f"uat_{uat_state}",
            actor="user" if actor == "operator" else actor,
            summary=f"UAT {uat_state}: {row['repo_name']}#{row['issue_number']}",
            repo=row["repo_name"],
            issue=row["issue_number"],
            assignment_id=assignment_id,
            machine=row["machine_name"],
            details=details,
        )

    # #2687: a failed UAT verdict is "actionable feedback on the PR the
    # same way a failed test verdict is" (the issue's own wording) — carry
    # it into the per-issue digest exactly like record_test_verdict's
    # "Test FAILED" entry does, so the next worker/reviewer on this issue
    # sees it without re-fetching the PR. #3188: tagged with the actor so a
    # customer's own words read as the customer's, not as an operator's
    # paraphrase of them.
    if uat_state == "failed" and (uat_reason or "").strip() and row is not None:
        label = "UAT FAILED (customer)" if actor == "customer" else "UAT FAILED"
        _add_issue_context_entry_local(
            row["repo_name"],
            row["issue_number"],
            f"{label}: {uat_reason.strip()}",
            source="uat",
        )


def record_review_reaffirm(
    *,
    review_assignment_id: str,
    new_head_sha: str,
    new_patch_id: str | None,
    reason: str,
    actor: str = "user",
    conflict_fix_only: bool | None = None,
) -> None:
    """Re-point an approved review's staleness anchors and audit it (#1488).

    The single-row analogue of :func:`record_test_verdict` for the escape
    hatch ``coord review-reaffirm`` — routes to the daemon when a
    ``board_service`` is configured, otherwise writes directly.  Never
    touches ``review_verdict`` (still ``"approve"``) — only the anchors
    :func:`coord.merge_queue.has_approved_review` compares against the
    branch's live head, so a reaffirmed row is indistinguishable from a
    review that ran fresh against the current SHA, while the audit row
    (``event_type="review_reaffirmed"``, distinct from ``review_approve``)
    keeps the "this was a human call, not a re-review" trail intact.

    *conflict_fix_only* records whether coord could attribute the delta to a
    completed conflict-fix (``True``), could not (``False`` — a hand-run
    rebase the operator vouched for personally), or didn't say (``None``).
    Audit-only; it never changes what is written to the assignment row.
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/review-reaffirm",
        {
            "review_assignment_id": review_assignment_id,
            "new_head_sha": new_head_sha,
            "new_patch_id": new_patch_id,
            "reason": reason,
            "actor": actor,
            "conflict_fix_only": conflict_fix_only,
        },
    )
    if resp is not None:
        return
    _record_review_reaffirm_local(
        review_assignment_id=review_assignment_id,
        new_head_sha=new_head_sha,
        new_patch_id=new_patch_id,
        reason=reason,
        actor=actor,
        conflict_fix_only=conflict_fix_only,
    )


def _record_review_reaffirm_local(
    *,
    review_assignment_id: str,
    new_head_sha: str,
    new_patch_id: str | None,
    reason: str,
    actor: str = "user",
    conflict_fix_only: bool | None = None,
) -> None:
    """UPDATE the review assignment's ``review_head_sha``/``review_patch_id``
    and append the audit row.  Raises :class:`ValueError` when
    *review_assignment_id* doesn't resolve to a row — the CLI caller has
    already re-read it off the board immediately before calling this, so a
    miss here means it vanished between the two reads, and silently
    no-op'ing would leave the operator believing a non-existent
    reaffirmation had happened.

    Also raises :class:`ValueError` when the row exists but isn't a
    ``type="review"`` assignment. The CLI path can't hit this (the id always
    comes from :func:`~coord.merge_queue.find_scoped_review_candidate`, which
    only ever returns review rows), but the daemon's ``POST /review-reaffirm``
    accepts an arbitrary id from any caller with daemon access — without the
    guard it would stamp ``review_head_sha``/``review_patch_id`` onto a
    ``work`` row and log a ``"Review reaffirmed: ..."`` audit entry for it.
    Defense in depth on a feature whose entire value is audit integrity.
    """
    conn = get_connection()
    prior = sql.execute(conn,
        "SELECT review_head_sha, review_patch_id, repo_name, issue_number, "
        "machine_name, type FROM assignments WHERE assignment_id=?",
        (review_assignment_id,),
    ).fetchone()
    if prior is None:
        raise ValueError(f"no assignment found for {review_assignment_id!r}")
    if prior["type"] != "review":
        raise ValueError(
            f"assignment {review_assignment_id!r} is type "
            f"{prior['type']!r}, not 'review' — refusing to reaffirm a "
            f"non-review assignment"
        )
    sql.execute(conn,
        "UPDATE assignments SET review_head_sha=?, review_patch_id=? "
        "WHERE assignment_id=?",
        (new_head_sha, new_patch_id, review_assignment_id),
    )
    conn.commit()
    _record_audit(
        tier="business",
        category="review",
        event_type="review_reaffirmed",
        actor=actor,
        summary=(
            f"Review reaffirmed: {prior['repo_name']}#{prior['issue_number']} "
            f"({review_assignment_id}) — {reason}"
        ),
        repo=prior["repo_name"],
        issue=prior["issue_number"],
        assignment_id=review_assignment_id,
        machine=prior["machine_name"],
        details={
            "reason": reason,
            "old_head_sha": prior["review_head_sha"],
            "new_head_sha": new_head_sha,
            "old_patch_id": prior["review_patch_id"],
            "new_patch_id": new_patch_id,
            "conflict_fix_only": conflict_fix_only,
        },
    )


def _stamp_test_staleness_anchor(
    *,
    assignment_id: str,
    repo_name: str,
    issue_number: int,
    branch: str,
) -> None:
    """Best-effort: capture the branch/base SHAs a Test-gate verdict covers.

    #1479: written once, right after a terminal (passed/skipped) verdict is
    recorded, so a later merge-gate check (``coord.merge_queue.
    has_smoke_verdict``) can tell whether the verdict still describes the
    branch it would actually be merged into. Three GitHub API reads:
    ``test_head_sha`` (the branch's own tip — mirrors ``review_head_sha``,
    #821), ``test_patch_id`` (content fingerprint of the branch's diff
    against its base — mirrors ``review_patch_id``, #1475), and
    ``test_base_sha`` (the base branch's OWN tip) — the piece the review gate
    doesn't need, since a rebase onto a moved base can break tests without
    the branch's own diff changing at all.

    Entirely best-effort and side-effect-free *content-wise* on failure: repo
    not found in config, ``gh`` unauthenticated/unreachable, or any other
    error leaves the three columns NULL, which the merge-queue gate already
    treats as "staleness tracking unavailable" and skips the check — the same
    fail-open convention #821/#1475 established. Never raises, so a `gh`
    hiccup can't fail the verdict write it rides along with.

    #2706: the write itself is NOT skippable, even when every probe came
    back empty. This function only ever runs for a *terminal* verdict
    (passed/skipped, gated by the caller), and on a re-test the three
    columns already hold the PREVIOUS verdict's anchors. Returning early on
    an all-``None`` capture — as this used to do — left that previous
    verdict's SHAs standing under the new one, silently misattributing it to
    a branch/base it never tested (worse than the NULL this was trying to
    avoid: NULL fails open, a stale anchor is a false positive the merge
    gate acts on). Mirrors #1629's treatment of ``test_toolchain`` in
    :func:`_record_test_verdict_local`: write unconditionally, in every
    outcome, so a fresh verdict can never inherit stale anchors from the one
    before it.
    """
    test_head_sha: str | None = None
    test_base_sha: str | None = None
    test_patch_id: str | None = None
    try:
        from coord.branch_model import resolve_base_branch_for_issue_number  # noqa: PLC0415
        from coord import config as _config  # noqa: PLC0415
        from coord import github_ops as _gho  # noqa: PLC0415

        config = _config.load()
        repo_cfg = config.repo(repo_name)
        if repo_cfg is not None:
            # Milestone-aware base (#934) — shared with
            # coord.merge_queue.enqueue_approved_work's identical resolution
            # (#1479-review) so the two can't drift apart. Only pays for the
            # extra `gh` lookup when the repo actually opted into the git
            # model.
            target_branch = resolve_base_branch_for_issue_number(
                repo_cfg, repo_cfg.github, issue_number,
            )

            test_head_sha = _gho.get_branch_sha(repo_cfg.github, branch)
            test_base_sha = _gho.get_branch_sha(repo_cfg.github, target_branch)
            test_patch_id = _gho.get_branch_patch_id(repo_cfg.github, target_branch, branch)
    except Exception:  # noqa: BLE001 — best-effort anchor; see docstring.
        test_head_sha = test_base_sha = test_patch_id = None

    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET test_head_sha=?, test_patch_id=?, test_base_sha=? "
        "WHERE assignment_id=?",
        (test_head_sha, test_patch_id, test_base_sha, assignment_id),
    )
    conn.commit()

    # #3917: a *persisted* `coord.merge_queue.QueuedMerge.error` naming the
    # smoke gate as stale ("smoke test verdict is stale: recorded against
    # branch <old>, branch is now <new>") describes the verdict THIS write
    # just superseded — nothing else clears it short of a real `coord
    # merge` attempt (#420). Retire it here, the moment a fresh terminal
    # verdict's anchors are actually confirmed live (never on the
    # all-``None`` fail-open branch above — that proves nothing moved, only
    # that the probe didn't run) so a conflict-fix push followed by a
    # re-test doesn't leave `coord drive`/board-doctor re-reading a
    # diagnostic about a branch head that no longer exists. Best-effort:
    # a failure here must never fail the verdict write it rides along
    # with, and it only ever CLEARS a stale string — it never asserts the
    # gate now passes, which only a live `evaluate_smoke_verdict` call can
    # confirm.
    if test_head_sha is not None and test_patch_id is not None:
        try:
            from coord.merge_queue import (  # noqa: PLC0415
                clear_stale_smoke_error_for_assignment,
            )

            clear_stale_smoke_error_for_assignment(assignment_id)
        except Exception:  # noqa: BLE001 — best-effort; see above.
            pass


def record_test_staleness_anchor(
    *,
    assignment_id: str,
    test_head_sha: str | None,
    test_base_sha: str | None,
    test_patch_id: str | None,
) -> None:
    """Write the #1479 freshness anchors for a verdict whose caller already
    KNOWS which commits it validated (#1769).

    :func:`_stamp_test_staleness_anchor` discovers them after the fact with
    three live ``gh`` reads, which is right for ``coord test`` (a human says
    "passed"; nobody recorded what they ran against) but wrong for
    ``coord merge --revalidate``, which composed specific commits into a
    worktree and ran the suite on exactly them. Re-reading GitHub there would
    (a) depend on ``config.load()`` resolving the same config the merge is
    using and (b) race a base that moved again between the suite finishing and
    the stamp — recording a verdict against a base it was never validated on,
    which is the one thing this whole feature must not do.

    Host-local write, deliberately: revalidation only runs where the repo is
    checked out, which is the same host that owns the canonical DB (a thin
    client's ``coord merge --revalidate`` routes to the daemon and executes
    there). Mirrors :func:`_stamp_test_staleness_anchor`'s statement exactly so
    the two can't disagree about which columns constitute "the anchor".
    """
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET test_head_sha=?, test_patch_id=?, test_base_sha=? "
        "WHERE assignment_id=?",
        (test_head_sha, test_patch_id, test_base_sha, assignment_id),
    )
    conn.commit()


# ── Notification ledger ────────────────────────────────────────────────────────

def load_notified() -> dict[str, dict]:
    """Return {assignment_id: {event, posted_at, branch?}} for all notified assignments."""
    conn = get_connection()
    rows = sql.execute(conn, "SELECT * FROM notifications").fetchall()
    result: dict[str, dict] = {}
    for row in rows:
        entry: dict = {
            "event": row["event"],
            "posted_at": row["posted_at"],
        }
        if row["branch"]:
            entry["branch"] = row["branch"]
        result[row["assignment_id"]] = entry
    return result


def mark_notified(
    assignment_id: str,
    event: str,
    *,
    branch: str | None = None,
    failure_reason: str | None = None,
    exit_code: int | None = None,
) -> None:
    """Record that a GitHub comment was posted for this assignment.

    Also updates the assignments table so that build_board() reflects the new
    status without needing a separate save_board() call.

    **Daemon-aware (#1493):** routes to ``POST /notified`` when a
    ``board_service`` is configured, mirroring :func:`mark_review_posted` /
    :func:`mark_needs_attention_notified`.  ``coord notify``'s own ~10 call
    sites (stuck/needs-attention/stalled detection, completion/failure/
    advisory) are already covered by the ``COORD_NOTIFY_ON_DAEMON``
    whole-command reroute (see ``coord.commands.lifecycle.notify``) — for
    those this routed write is a no-op passthrough to the local path, since
    ``board_service`` is unset by the time they run on the daemon.  This
    routing exists for the callers that reach ``mark_notified`` WITHOUT that
    reroute: ``coord.notify.post_orphaned_review_findings`` (#1493), invoked
    directly by ``coord post-pending-reviews`` and the dashboard's
    "post findings" action — both of which had been silently writing to a
    thin client's empty local ledger.

    ``failure_reason``/``exit_code`` (#1605) are optional and only ever
    applied on an ``EVENT_FAILURE``-flavoured write (see
    :func:`_mark_notified_local`) — omitting them leaves those columns
    untouched, exactly like every call site before this parameter existed.
    Before #1605 this was the ONE terminal-status writer that could set
    ``status='failed'`` on a board row while never recording why: a smoke/
    Test-stage worker dying on a terminal API error printed the cause to its
    own log, but nothing carried it onto the row `coord status`/`coord
    drive`/the TUI actually read.
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/notified",
        {
            "assignment_id": assignment_id,
            "event": event,
            "branch": branch,
            "failure_reason": failure_reason,
            "exit_code": exit_code,
        },
    )
    if resp is not None:
        return
    _mark_notified_local(
        assignment_id, event, branch=branch,
        failure_reason=failure_reason, exit_code=exit_code,
    )


def _mark_notified_local(
    assignment_id: str,
    event: str,
    *,
    branch: str | None = None,
    failure_reason: str | None = None,
    exit_code: int | None = None,
) -> None:
    """Local-DB write for :func:`mark_notified`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP, and by :func:`mark_notified` itself when no ``board_service`` is
    configured (the daemon host, or a plain single-machine setup).
    """
    from coord.comments import (
        EVENT_ADVISORY,
        EVENT_COMPLETION,
        EVENT_FAILURE,
        EVENT_LIVENESS_STALL,
        EVENT_NEEDS_ATTENTION,
        EVENT_NEEDS_DECOMPOSITION,
        EVENT_PLAN,
        EVENT_REFUSED_POLICY,
        EVENT_REFUSED_PREMISE,
        EVENT_STALLED,
        EVENT_STUCK,
    )

    conn = get_connection()
    now = time.time()
    # #2726: was `INSERT OR REPLACE`. Every column of `notifications` is
    # `(assignment_id PRIMARY KEY, event, branch, posted_at)` and every one
    # of them is supplied here, so DELETE+INSERT's "unmentioned columns reset
    # to defaults" hazard cannot fire — there is no unmentioned column and no
    # other table has an FK onto `notifications` for an ON DELETE cascade to
    # touch. Same reasoning as #2721's identical rewrite in
    # coord/issue_store.py._record_notification.
    sql.upsert(
        conn,
        "notifications",
        ["assignment_id", "event", "branch", "posted_at"],
        (assignment_id, event, branch, now),
        conflict_columns=["assignment_id"],
    )
    # Keep assignments table in sync so build_board() is always accurate.
    if event in (EVENT_COMPLETION, EVENT_PLAN):
        if branch is not None:
            sql.execute(conn,
                "UPDATE assignments SET status=?, finished_at=?, branch=? WHERE assignment_id=?",
                ("done", now, branch, assignment_id),
            )
        else:
            sql.execute(conn,
                "UPDATE assignments SET status=?, finished_at=? WHERE assignment_id=?",
                ("done", now, assignment_id),
            )
    elif event == EVENT_ADVISORY:
        # #1451: this used to fall into the bare `else` below and stamp
        # `status='failed'` — a headless #448 advisory (0-commit clean exit)
        # would get a distinctive "advisory" GitHub comment posted by
        # `notify.post_transition` and then, one line later, have this same
        # call unconditionally overwrite its own just-recorded state to
        # `failed`. No evidence of an actual failure (empty exit_code, no
        # failure_reason) ever backed that write — it was a straight
        # mislabel, not a real terminal failure.
        sql.execute(conn,
            "UPDATE assignments SET status='advisory', finished_at=? WHERE assignment_id=?",
            (now, assignment_id),
        )
    elif event == EVENT_REFUSED_POLICY:
        # #2234 fix-1: mirrors the EVENT_ADVISORY branch above. Without this,
        # `coord.notify.post_transition` posts the "Refused — Standing
        # Repo-Rule Prohibition" GitHub comment and then this same call
        # falls into the bare `else` below, unconditionally overwriting the
        # just-posted classification back to `status='failed'` — reproducing
        # #2234's own headline defect one layer further down the stack.
        sql.execute(conn,
            "UPDATE assignments SET status='refused_policy', finished_at=? WHERE assignment_id=?",
            (now, assignment_id),
        )
    elif event == EVENT_REFUSED_PREMISE:
        # #3164: mirrors the EVENT_REFUSED_POLICY branch immediately above,
        # for the same reason — without this, the just-posted "Refused —
        # Issue Premise False Or Unmet" GitHub comment would be followed by
        # this same call falling into the bare `else` below and overwriting
        # the classification back to `status='failed'`.
        sql.execute(conn,
            "UPDATE assignments SET status='refused_premise', finished_at=? WHERE assignment_id=?",
            (now, assignment_id),
        )
    elif event == EVENT_NEEDS_DECOMPOSITION:
        # #3931: mirrors the EVENT_REFUSED_PREMISE branch immediately above,
        # for the same reason — without this, the just-posted "Needs Epic
        # Decomposition" GitHub comment would be followed by this same call
        # falling into the bare `else` below and overwriting the
        # classification back to `status='failed'`, which would also spend
        # an attempt on the next reconcile instead of parking.
        sql.execute(conn,
            "UPDATE assignments SET status='needs_decomposition', finished_at=? WHERE assignment_id=?",
            (now, assignment_id),
        )
    else:
        # #1605: this bare `else` (EVENT_FAILURE and anything else
        # unrecognized) used to write ONLY `status='failed'` — never
        # `failure_reason`, never `exit_code` — even when the caller had
        # both in hand (`coord.notify.post_transition` reads them straight
        # off the agent's `/status` completed entry). A failed row with
        # both null is undiagnosable from the board alone; the #1598
        # incident (a smoke worker dying on a terminal API error) had to be
        # explained by reading a raw worker transcript because of exactly
        # this gap. Both remain optional/additive so every pre-#1605 caller
        # (which never passes them) is unaffected.
        fields = ["status='failed'", "finished_at=?"]
        params: list[object] = [now]
        if failure_reason is not None:
            fields.append("failure_reason=?")
            params.append(failure_reason[:512])  # cap at 512 chars — one-liner
        if exit_code is not None:
            fields.append("exit_code=?")
            params.append(exit_code)
        params.append(assignment_id)
        sql.execute(conn,
            f"UPDATE assignments SET {', '.join(fields)} WHERE assignment_id=?",
            tuple(params),
        )
    conn.commit()

    # #3206: this write can be the FIRST (and, absent a daemon reconcile
    # tick, only) place a review assignment's terminal status ever lands —
    # e.g. a headless review reaped by `AgentServer._reap`'s 7200s max-wait
    # SIGKILL, observed here via `coord notify`'s own agent poll rather than
    # the daemon's passive reconcile tick. Release its review-dispatch claim
    # the same way `coord.issue_store._update_local_state` does for every
    # other terminal-status seam — `release_review_claim_if_row_is_review`
    # is a no-op for the composite `f"{aid}:stuck"`-style keys the four
    # override events above pass (no row matches that string), so this is
    # safe to call unconditionally.
    release_review_claim_if_row_is_review(assignment_id)
    # #3333: same reasoning, for a #3182 fan-out leg's own smoke-dispatch
    # claim (coord.state.claim_smoke_dispatch) — see
    # release_smoke_claim_if_row_is_smoke_leg's docstring. Also a no-op for
    # every non-fan-out-leg row, so safe to call unconditionally here too.
    release_smoke_claim_if_row_is_smoke_leg(assignment_id)

    # #1036: this is the single funnel every notify.py call site (completion,
    # failure, advisory, stuck, needs-attention, stalled, liveness) reaches —
    # hook here rather than at each of the ~10 mark_notified() call sites.
    # Stuck/needs-attention/stalled/liveness keys are composite
    # (f"{aid}:stuck" / f"{aid}:needs-attention" / f"{aid}:stalled" /
    # f"{aid}:liveness", see notify.py's _stuck_notified_key /
    # _needs_attention_notified_key / _stalled_notified_key /
    # _liveness_notified_key) so strip the suffix to recover the real
    # assignment_id for the repo/issue lookup and for the audit row's
    # correlation key. This composite-key shape is also what keeps the
    # bare `else` branch above (line ~1551, `status='failed'`) from ever
    # touching a real assignment row for these four events: the UPDATE runs
    # against the literal composite string, which never matches an
    # `assignments.assignment_id` — a deliberate no-op, not an oversight
    # (see #2048's "auditor writes no board status" acceptance bar).
    real_assignment_id = assignment_id
    for _suffix in (":stuck", ":needs-attention", ":stalled", ":liveness"):
        if real_assignment_id.endswith(_suffix):
            real_assignment_id = real_assignment_id[: -len(_suffix)]
            break
    row = sql.execute(conn,
        "SELECT repo_name, issue_number, machine_name FROM assignments WHERE assignment_id=?",
        (real_assignment_id,),
    ).fetchone()
    _event_category = {
        EVENT_COMPLETION: "dispatch",
        EVENT_FAILURE: "dispatch",
        EVENT_ADVISORY: "dispatch",
        EVENT_PLAN: "plan",
        EVENT_STUCK: "override",
        EVENT_NEEDS_ATTENTION: "override",
        EVENT_STALLED: "override",
        EVENT_LIVENESS_STALL: "override",
    }.get(event, "dispatch")
    _event_actor = {
        EVENT_STUCK: "daemon",
        EVENT_NEEDS_ATTENTION: "daemon",
        EVENT_STALLED: "daemon",
        EVENT_LIVENESS_STALL: "daemon",
    }.get(event, "worker")
    _record_audit(
        tier="business",
        category=_event_category,
        event_type=event,
        actor=_event_actor,
        summary=f"{event} notified: "
        f"{row['repo_name']}#{row['issue_number']}" if row is not None
        else f"{event} notified: {real_assignment_id}",
        repo=row["repo_name"] if row is not None else None,
        issue=row["issue_number"] if row is not None else None,
        assignment_id=real_assignment_id,
        machine=row["machine_name"] if row is not None else None,
        details={"branch": branch} if branch is not None else None,
    )


# ── Liveness-auditor ledger (#2048) ─────────────────────────────────────────
#
# Tracks the running BLOCKED-verdict streak per assignment across separate
# `coord notify` invocations (this is polled state, not held by a
# long-lived process) — see `coord.liveness_auditor.AuditState`. Local-DB
# only for v1: `coord notify` reroutes the WHOLE command to the daemon when
# `COORD_NOTIFY_ON_DAEMON` is set (coord.commands.lifecycle.notify), so
# `coord.notify.detect_liveness_stall`'s reads/writes here already land on
# the daemon's canonical DB without needing a dedicated HTTP route — the
# same reasoning `mark_notified`'s docstring gives for its own
# `coord notify` call sites.


def load_liveness_audit_state(assignment_id: str) -> AuditState:
    """Return the persisted #2048 audit-tracking state for *assignment_id*,
    or a fresh (never-audited) state if none exists yet."""
    from coord.liveness_auditor import AuditState  # noqa: PLC0415 — avoid import cycle

    conn = get_connection()
    row = sql.execute(conn,
        "SELECT consecutive_blocked, last_audit_at, last_verdict, raised "
        "FROM liveness_audits WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return AuditState()
    return AuditState(
        consecutive_blocked=row["consecutive_blocked"] or 0,
        last_audit_at=row["last_audit_at"],
        last_verdict=row["last_verdict"],
        raised=bool(row["raised"]),
    )


def save_liveness_audit_state(assignment_id: str, state: AuditState) -> None:
    """Upsert the #2048 audit-tracking state for *assignment_id*."""
    conn = get_connection()
    with conn:
        sql.execute(conn,
            """INSERT INTO liveness_audits
                   (assignment_id, consecutive_blocked, last_audit_at, last_verdict, raised)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(assignment_id) DO UPDATE SET
                   consecutive_blocked=excluded.consecutive_blocked,
                   last_audit_at=excluded.last_audit_at,
                   last_verdict=excluded.last_verdict,
                   raised=excluded.raised""",
            (
                assignment_id,
                state.consecutive_blocked,
                state.last_audit_at,
                state.last_verdict,
                int(state.raised),
            ),
        )


def mark_needs_attention_notified(assignment_id: str) -> None:
    """Record the one-shot #846 'needs attention' ledger entry for
    *assignment_id* (the composite ``f"{assignment_id}:needs-attention"``
    key :func:`coord.notify._needs_attention_notified_key` uses).

    Daemon-aware wrapper for ``coord acceptance stall`` (#846 review fix):
    unlike ``coord notify``'s own ``mark_notified()`` call sites — which are
    covered by the ``COORD_NOTIFY_ON_DAEMON`` *whole-command* reroute — the
    ``acceptance stall`` self-report path only routes specific helper calls
    individually, so this needs its own routed write to reach the daemon's
    shared DB from a thin client (mirrors :func:`mark_review_posted`).
    Without this, a thin-client self-report would only update the client's
    local, non-canonical ledger, leaving the assignment eligible for a
    second "needs attention" comment from the coordinator's wall-clock
    backstop — the exact double-notify the ledger write exists to prevent.

    Routes to ``POST /needs-attention-notified`` when a ``board_service``
    is configured; otherwise writes the local ledger directly.
    """
    svc = _board_service()
    resp = _route_write(svc, "/needs-attention-notified", {"assignment_id": assignment_id})
    if resp is not None:
        return
    _mark_needs_attention_notified_local(assignment_id)


def _mark_needs_attention_notified_local(assignment_id: str) -> None:
    """Local-DB write for :func:`mark_needs_attention_notified`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP — calls :func:`_mark_notified_local` directly (rather than the
    public :func:`mark_notified`) for the same reason, #1493.
    """
    from coord.comments import EVENT_NEEDS_ATTENTION  # noqa: PLC0415

    _mark_notified_local(f"{assignment_id}:needs-attention", EVENT_NEEDS_ATTENTION)


# ── Atomic review-dispatch claim (#3113) ─────────────────────────────────────


def claim_review_dispatch(of_assignment_id: str) -> bool:
    """Atomically claim the right to dispatch a review for *of_assignment_id*.

    Returns ``True`` when THIS call wins the claim (no other in-flight claim
    exists for the same completed work assignment), ``False`` when another
    caller already holds it.

    ``dispatch_review``'s previous dedupe (``coord.claim.has_active_followup``)
    read an in-memory ``Board`` snapshot — two coordinator passes racing each
    other each read "no review in flight" from their own stale snapshot and
    both dispatched a metered review for the same completed assignment (the
    vimcode#804 incident: two reviews 3 seconds apart, both to the same
    machine, $4.41 combined, with the *loser's* blocking findings never
    reaching the fix worker). This is the DB-level conditional insert that
    closes the gap: a single ``INSERT ... OR IGNORE`` is atomic even across
    two separate processes/machines, so exactly one caller ever sees
    ``rowcount > 0`` for a given ``of_assignment_id``.

    Routes to the daemon when ``board_service`` is configured (the claim
    table lives on the shared canonical DB, same as ``assignments``), else
    writes the local DB directly.

    Released by :func:`release_review_dispatch_claim` — call sites are
    ``dispatch_review`` itself (every deny path after a successful claim) and
    ``coord.issue_store._update_local_state`` (the review assignment's own
    terminal-status write), so a legitimate later re-review of the same work
    assignment (the ``coord review <id>`` escape hatch) is never permanently
    stranded by a claim nothing will ever release.

    #3668: **a failed claim call never leaves the claim held.** The caller
    mints the claim's ``claimed_at`` stamp itself and sends it with the
    request, so the row a claim attempt writes is identifiable as THIS
    attempt's own. When the attempt then fails in any way — a 5xx from
    ``/review-claim``, a transport timeout (the daemon may well have
    committed the row before the response was lost), or a local write that
    raised — :func:`_release_own_review_claim` deletes the row carrying that
    exact stamp, and only that row, before the exception propagates.
    Before this, the vimcode#1877 incident: the first ``coord review`` got a
    503, the daemon's row nonetheless landed, and every retry then denied
    with "lost the atomic dispatch-claim race" until ``coord diagnose
    --stage review --reset`` released it by hand. Scoping the release to the
    stamp is what makes it safe: a claim another dispatcher legitimately
    holds carries a different stamp and is never touched.

    #4003: **a claim that outlives its dispatcher is self-healing.** When
    this call's own ``INSERT`` loses to an existing row, that row is no
    longer assumed to be a live competing claim just because it exists —
    see :func:`_reclaim_leaked_review_claim`. A claim is reclaimed (and
    this call then returns ``True``, exactly as if it had won outright)
    only once it is both older than the grace window and has no
    review/test-author/mock-author assignment in flight behind it; a
    fresher claim, or one a real dispatch is still working, still denies.
    This is what keeps a `database is locked` collision in
    ``record_dispatched_assignment`` (the caller's own next write after a
    successful claim) or in the deny-path
    :func:`release_review_dispatch_claim` from stranding the claim
    forever — see that function's own #4003 note.
    """
    if not of_assignment_id:
        return True
    claimed_at = _new_review_claim_stamp()
    svc = _board_service()
    try:
        resp = _route_write(
            svc,
            "/review-claim",
            {"of_assignment_id": of_assignment_id, "claimed_at": claimed_at},
        )
        if resp is not None:
            return bool(resp.get("claimed", False))
        return _claim_review_dispatch_local(of_assignment_id, claimed_at=claimed_at)
    except Exception:
        _release_own_review_claim(svc, of_assignment_id, claimed_at)
        raise


def _new_review_claim_stamp() -> float:
    """A ``claimed_at`` value unique to one claim attempt (#3668).

    Wall-clock seconds (``review_claim_age_secs`` and ``coord diagnose``'s
    leak grace period both read it as a timestamp) plus sub-millisecond
    jitter, so two attempts minted in the same clock tick — two threads, or
    two processes on different hosts — never share a stamp and so can never
    release each other's row.
    """
    return time.time() + random.random() * 1e-4


def _release_own_review_claim(svc, of_assignment_id: str, claimed_at: float) -> None:
    """Best-effort: delete the ``review_claims`` row THIS attempt wrote, if
    any (#3668) — keyed on ``(of_assignment_id, claimed_at)`` so a claim held
    by anyone else is left alone. Never raises: it runs while another
    exception is already propagating, which is the one worth seeing.

    Routes to ``POST /review-claim-release-own`` when a ``board_service`` is
    configured. Deliberately a NEW endpoint rather than an extra field on
    ``/review-claim-release``: a daemon that predates #3668 would ignore an
    unknown field and release the claim unconditionally — possibly a
    different dispatcher's live one — whereas an unknown endpoint answers
    404 and this degrades to a no-op.
    """
    try:
        resp = _route_write(
            svc,
            "/review-claim-release-own",
            {"of_assignment_id": of_assignment_id, "claimed_at": claimed_at},
        )
        if resp is not None:
            return
        _release_own_review_claim_local(of_assignment_id, claimed_at)
    except Exception as exc:  # noqa: BLE001 — never mask the original failure
        _log.warning(
            "review-dispatch claim for %s may still be held after a failed "
            "claim call (own-row release also failed: %s) — `coord diagnose "
            "--stage review --reset` releases it",
            of_assignment_id, exc,
        )


def _release_own_review_claim_local(of_assignment_id: str, claimed_at: float) -> int:
    """Local-DB write for :func:`_release_own_review_claim` (and the daemon's
    ``/review-claim-release-own`` endpoint). Returns rows deleted (0 or 1).
    """

    def _write() -> int:
        conn = get_connection()
        cur = sql.execute(
            conn,
            "DELETE FROM review_claims WHERE of_assignment_id=? AND claimed_at=?",
            (of_assignment_id, claimed_at),
        )
        deleted = cur.rowcount or 0
        conn.commit()
        return deleted

    return retry_on_locked(_write)


#: #4003: grace window before an unmatched ``review_claims`` row is treated
#: as leaked by :func:`_claim_review_dispatch_local` itself, rather than a
#: legitimate in-flight claim. Same value, and the same reasoning, as
#: :mod:`coord.diagnose`'s ``_REVIEW_CLAIM_LEAK_GRACE_SECS`` — this module
#: has no business importing that one (``coord.diagnose`` imports
#: ``coord.state``, not the reverse), so each side names the shared
#: constant locally rather than one deriving it from the other, but both
#: answer the SAME question ("how old before a claim with no review row
#: behind it stops being a plausible in-flight dispatch") with the SAME
#: number (#2096) — see that module's own docstring for the full accounting
#: of what has to clear (candidate-machine POSTs, GitHub API calls, ...)
#: before ``record_dispatched_assignment`` lands the review row this claim
#: is waiting on.
REVIEW_CLAIM_LEAK_GRACE_SECS = 600.0


def review_claim_is_leaked(of_assignment_id: str) -> bool:
    """#4003: True when *of_assignment_id*'s ``review_claims`` row has, in
    fact, leaked — held with nothing left to release it.

    The ONE predicate for "is this claim actually dead", answered the same
    way by every caller that needs it (#2096):
    :func:`_claim_review_dispatch_local`'s own self-heal
    (:func:`_reclaim_leaked_review_claim`, below) when a losing insert
    needs to decide whether to deny or reclaim, and
    :mod:`coord.board_doctor`'s proactive auto-tier action for a
    ``gate-blocked``/``review_required`` row whose own review auto-dispatch
    came back a no-op — never two independently-tuned judgments of the
    same question.

    ``True`` only when BOTH:

    * the claim is older than :data:`REVIEW_CLAIM_LEAK_GRACE_SECS` — long
      enough to rule out "an in-flight ``claim_review_dispatch`` call that
      has not yet reached ``record_dispatched_assignment``", the same
      false-positive window :func:`coord.diagnose.review_claim_age_secs`'s
      own docstring documents for the read-only diagnostic path (#3383);
    * nothing live is backing it — what counts as "backing it" depends on
      *of_assignment_id*'s own shape:

      * an ordinary per-assignment claim (any other string): no
        ``review``/``test-author``/``mock-author`` assignment with
        ``review_of_assignment_id`` equal to *of_assignment_id* is sitting
        in a non-terminal status — i.e. a review genuinely IS in flight,
        however slowly;
      * a #4002 per-item lease (:func:`_review_item_lease_key`'s
        ``item-lease:{repo}:{issue}`` shape, recognized via
        :func:`_parse_review_item_lease_key`): no ``assignments`` row EVER
        carries ``review_of_assignment_id`` equal to a lease key — the
        lease is claimed in ADDITION to, not instead of, a dispatcher's own
        per-assignment claim — so the FK lookup above can never find a
        live row for one and would read every lease as leaked the instant
        it clears the grace window, even though
        :func:`claim_review_item_dispatch_gate`'s own docstring says it is
        held for the dispatched review leg's entire (often much longer)
        life. Liveness for a lease is instead "does a non-terminal
        ``type='review'`` assignment exist for this same
        ``(repo_name, effective_issue_number)``" — the exact condition
        :func:`release_review_claim_if_row_is_review` releases the lease
        on, so the two sides agree on what "still in flight" means.

      Both checked against :data:`_TERMINAL_ASSIGNMENT_STATUSES`, the SAME
      terminal set every other assignment-status reader in this module
      uses, never a second, narrower terminal list just for this check.

    Local-DB read only, same documented caveat as :func:`has_review_claim`/
    :func:`review_claim_age_secs`: correct on the daemon host (where the
    local DB is canonical), undercounts on a thin client reading its own
    stale copy.
    """
    age = review_claim_age_secs(of_assignment_id)
    if age is None or age < REVIEW_CLAIM_LEAK_GRACE_SECS:
        return False
    conn = get_connection()
    lease = _parse_review_item_lease_key(of_assignment_id)
    if lease is not None:
        from coord.models import effective_issue_number  # noqa: PLC0415

        lease_repo, lease_issue = lease
        rows = sql.execute(
            conn,
            "SELECT issue_number, for_issue_number FROM assignments "
            "WHERE repo_name=? AND type='review' "
            "AND status NOT IN ({placeholders})".format(
                placeholders=",".join("?" for _ in _TERMINAL_ASSIGNMENT_STATUSES)
            ),
            (lease_repo, *_TERMINAL_ASSIGNMENT_STATUSES),
        ).fetchall()
        for row in rows:
            if hasattr(row, "keys"):
                row_issue, row_for_issue = row["issue_number"], row["for_issue_number"]
            else:
                row_issue, row_for_issue = row
            effective_issue = effective_issue_number(
                {"issue_number": row_issue, "for_issue_number": row_for_issue}
            )
            if effective_issue == lease_issue:
                return False  # a review for this item is genuinely in flight
        return True
    live = sql.execute(
        conn,
        "SELECT 1 FROM assignments WHERE review_of_assignment_id=? "
        "AND type IN ('review', 'test-author', 'mock-author') "
        "AND status NOT IN ({placeholders})".format(
            placeholders=",".join("?" for _ in _TERMINAL_ASSIGNMENT_STATUSES)
        ),
        (of_assignment_id, *_TERMINAL_ASSIGNMENT_STATUSES),
    ).fetchone()
    return live is None


def _reclaim_leaked_review_claim(conn, of_assignment_id: str, stamp: float) -> bool:
    """#4003: self-heal the chokepoint :func:`_claim_review_dispatch_local`
    hits when its own ``INSERT ... OR IGNORE`` loses to an existing
    ``review_claims`` row.

    Before #4003 a lost race was always treated as a live competing
    dispatch — correct when it is one, but a claim can also outlive the
    dispatch that took it (a `database is locked` collision in the
    caller's own ``record_dispatched_assignment`` right after the claim
    landed, or in the deny-path ``release_review_dispatch_claim`` when the
    dispatch declines further down — see this module's
    ``_release_review_dispatch_claim_local``, already wrapped in
    :func:`retry_on_locked`, but a release that exhausts even that retry
    budget still leaves the row behind). Every LATER ``dispatch_review``
    for the same work assignment then lost this exact race forever and
    denied with the misleading "lost the atomic dispatch-claim race —
    #3113" reason — the claude-coordinator#3998 incident this closes: 91
    refusals over ~8h, recovered only by a human running ``coord diagnose
    --stage review --reset``.

    Returns ``True`` (and rewrites the row to carry *stamp*, THIS caller's
    own claim) only when :func:`review_claim_is_leaked` says the existing
    row has leaked.

    A claim is reclaimable :data:`REVIEW_CLAIM_LEAK_GRACE_SECS` after it is
    taken even when the original dispatcher is merely slow (branch SHA
    fetch + PR lookup + briefing render + agent POST, all before its own
    ``record_dispatched_assignment`` lands the review row this claim is
    waiting on) rather than genuinely dead — permitting a duplicate review
    in that tail. Accepted trade-off per the issue this closes: a bounded
    chance of one extra review is far cheaper than a claim stuck for hours
    with no automatic recovery.

    Confirms the ``UPDATE`` with the SAME dialect split
    :func:`_claim_review_dispatch_local`'s sibling insert already uses, for
    the SAME two reasons, in the SAME direction on each:

    * on SQLite, re-reads the row rather than trusting ``cursor.rowcount``
      on the shared connection — a concurrent write on another thread can
      misreport it in either direction, and SQLite's ``REAL`` (an 8-byte
      IEEE double) round-trips *stamp* exactly, so the read-back compare is
      trustworthy there.
    * on Postgres, trusts ``cursor.rowcount`` instead — each thread gets
      its own connection there, so the count is accurate, and the read-back
      compare is NOT: ``review_claims.claimed_at`` is declared ``REAL``,
      which Postgres maps to a 4-byte ``float4`` that cannot round-trip a
      sub-second Unix timestamp (needs more significant digits than
      ``float4`` carries). Without this split the ``UPDATE`` would commit
      correctly but the read-back would still compare unequal, so this
      function would report "not reclaimed" on every Postgres call — the
      self-heal silently never firing on that backend, with the `claimed_at`
      reset to *stamp* already landed regardless (resetting the age clock
      on a claim this function is about to tell its caller is still denied).

    The ``WHERE ... AND claimed_at=?`` clause still protects the write
    itself either way — if some OTHER caller's own claim attempt mutated
    the row between our read and this write, the ``UPDATE`` matches zero
    rows and is confirmed as "not reclaimed" without having touched
    anything, rather than overwriting a claim that turned out to be live
    after all.
    """
    row = sql.execute(
        conn,
        "SELECT claimed_at FROM review_claims WHERE of_assignment_id=?",
        (of_assignment_id,),
    ).fetchone()
    if row is None or row[0] is None:
        return False
    held_claimed_at = row[0]
    if held_claimed_at == stamp:
        return False  # our own just-written row — nothing to reclaim
    if not review_claim_is_leaked(of_assignment_id):
        return False
    age = max(0.0, time.time() - held_claimed_at)
    cur = sql.execute(
        conn,
        "UPDATE review_claims SET claimed_at=? "
        "WHERE of_assignment_id=? AND claimed_at=?",
        (stamp, of_assignment_id, held_claimed_at),
    )
    if sql.detect_dialect(conn) == sql.DIALECT_SQLITE:
        check = sql.execute(
            conn,
            "SELECT claimed_at FROM review_claims WHERE of_assignment_id=?",
            (of_assignment_id,),
        ).fetchone()
        reclaimed = bool(check is not None and check[0] == stamp)
    else:
        reclaimed = bool((cur.rowcount or 0) > 0)
    if reclaimed:
        _log.warning(
            "review-dispatch claim for %s was leaked (held %.1fs with no "
            "live review/test-author/mock-author row) — reclaimed instead "
            "of denying with the misleading #3113 'lost the atomic "
            "dispatch-claim race' reason (#4003)",
            of_assignment_id, age,
        )
    return reclaimed


def _claim_review_dispatch_local(
    of_assignment_id: str, *, claimed_at: float | None = None
) -> bool:
    """Local-DB write for :func:`claim_review_dispatch`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP — mirrors every other ``_*_local`` write in this module. The
    ``/review-claim`` endpoint itself calls this synchronously, not via
    ``run_in_threadpool`` — the two review-claim endpoints can't race each
    other's writes — but ``coord.db.get_connection()``'s connection is the
    same process-wide SQLite singleton every OTHER ``_*_local`` writer this
    process dispatches through ``run_in_threadpool`` on a real OS worker
    thread uses too (#3382 review).

    #3382: wrapped in :func:`coord.db.retry_on_locked`, unlike this
    function's original shape which had no lock-contention handling at all
    — a `database is locked` collision raised straight out to the caller as
    a 503 with nothing retried. On top of the retry, when the `INSERT OR
    IGNORE` applied but the `conn.commit()` after it raised, the closure
    undoes its own just-inserted row via
    :func:`coord.db.undo_pending_write` before re-raising — see that
    function's docstring for why the undo is a compensating statement
    naming THIS row rather than any transaction-level rollback (neither a
    bare ``conn.rollback()`` nor ``ROLLBACK TO SAVEPOINT`` can express
    "mine only" on a connection several threads write through). Without it,
    a `conn.commit()` failure leaves a just-applied insert pending on the
    shared connection for a wholly unrelated handler's next commit to
    durably persist later — the incident this issue reports, a
    `review_claims` row held by neither of the two calls that raced for it,
    wedging vimcode#1086's review for ~13.5h.

    #4003: when the `INSERT OR IGNORE` loses, the losing attempt no longer
    assumes the existing row is a live competing claim — see
    :func:`_reclaim_leaked_review_claim`, called right here before the
    loss is accepted.
    """

    stamp = claimed_at if claimed_at is not None else _new_review_claim_stamp()

    def _write() -> int:
        conn = get_connection()
        try:
            cur = sql.insert_ignore(
                conn, "review_claims", ["of_assignment_id", "claimed_at"],
                (of_assignment_id, stamp),
            )
            inserted = cur.rowcount or 0
            if sql.detect_dialect(conn) == sql.DIALECT_SQLITE:
                # #3668: on the shared SQLite connection `cursor.rowcount`
                # is `sqlite3_changes()` — a PER-CONNECTION value another
                # thread's INSERT/UPDATE/DELETE can overwrite between this
                # statement and the read, in either direction (a lost race
                # misread as a win, or a win misread as a loss that strands
                # the row this call just wrote). Ownership is decided by
                # reading the row back instead: the claim is ours iff it
                # carries THIS attempt's stamp. That also makes a retry
                # after a failed commit correct — re-running the insert
                # against our own still-pending row reads back as ours,
                # not as "someone else holds it". Postgres hands each
                # thread its own connection, so its rowcount is trustworthy
                # (and its REAL column could not round-trip the stamp).
                row = sql.execute(
                    conn,
                    "SELECT claimed_at FROM review_claims WHERE of_assignment_id=?",
                    (of_assignment_id,),
                ).fetchone()
                inserted = int(row is not None and row[0] == stamp)
            if not inserted:
                # #4003: the insert lost — before denying with the
                # misleading #3113 "lost the atomic dispatch-claim race"
                # reason, check whether the existing row has, in fact,
                # leaked (see `_reclaim_leaked_review_claim`'s own
                # docstring for the two conditions). A claim still inside
                # the grace window, or one backed by a live review row,
                # is untouched and this still denies exactly as before.
                if _reclaim_leaked_review_claim(conn, of_assignment_id, stamp):
                    inserted = 1
            conn.commit()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            # Only this call's own row: `stamp` is unique to THIS attempt,
            # so a claim another process legitimately holds (different
            # stamp) is never touched. Run unconditionally (#3668) rather
            # than gated on `rowcount`, which is exactly the value a
            # concurrent thread can misreport — deleting a row that is not
            # there is a harmless no-op.
            undo_pending_write(
                conn, exc,
                undo=lambda: sql.execute(
                    conn,
                    "DELETE FROM review_claims "
                    "WHERE of_assignment_id=? AND claimed_at=?",
                    (of_assignment_id, stamp),
                ),
            )
            raise
        return inserted

    return retry_on_locked(_write) > 0


def has_review_claim(of_assignment_id: str) -> bool:
    """True when *of_assignment_id* still holds a live ``review_claims`` row
    (#3206) — the read side of :func:`claim_review_dispatch`/
    :func:`release_review_dispatch_claim`, used by ``coord diagnose --stage
    review`` to cross-check a review row's own terminal ``status`` against
    the claim table, so a leaked claim (one whose releasing write went
    through a seam other than :func:`release_review_claim_if_row_is_review`)
    is reported as an unhealthy, undispatchable stage instead of silently
    passing.

    **Local-DB read only** — unlike ``claim_review_dispatch``/
    ``release_review_dispatch_claim``, this does NOT route to the daemon via
    ``board_service``. ``review_claims`` lives on the canonical board (the
    ``coord serve`` daemon's DB, per this function's own module docs above);
    a thin client's local ``~/.coord/coord.db`` copy is empty/stale for this
    table exactly like it is for `build_board()` (`#615`,
    `_thin_client_local_board_guard`). Giving this its own daemon-routed GET
    endpoint is tracked separately — see the #3206 issue's closing note on
    thin-client visibility — so for now this answers correctly on the daemon
    host (where the local DB IS canonical) and undercounts on a thin client,
    same known limitation as the rest of this diagnostic path.
    """
    if not of_assignment_id:
        return False
    conn = get_connection()
    row = sql.execute(
        conn,
        "SELECT 1 FROM review_claims WHERE of_assignment_id=?",
        (of_assignment_id,),
    ).fetchone()
    return row is not None


def review_claim_age_secs(of_assignment_id: str) -> float | None:
    """Seconds since *of_assignment_id*'s ``review_claims`` row was taken, or
    ``None`` when no claim is held (#3383).

    Sibling read to :func:`has_review_claim`, used by ``coord diagnose
    --stage review`` to gate a claim release on age: a claim taken
    microseconds ago by an in-flight :func:`claim_review_dispatch` call that
    has not yet inserted its review ``assignments`` row is indistinguishable,
    from a single read, from a genuinely leaked claim — exactly the
    false-positive window already documented on the terminal-review-row path
    in ``diagnose._recover_review`` (#3206). Comparing ``claimed_at`` against
    a short grace period lets the caller tell "just claimed, dispatch still
    running" apart from "claimed a long time ago, nothing is coming".

    Same local-DB-only caveat as :func:`has_review_claim` — reads the local
    connection, not the daemon, so it undercounts on a thin client.

    Clamped to ``0.0``: ``_new_review_claim_stamp`` adds a sub-millisecond
    positive jitter to ``time.time()`` for uniqueness, so a read taken
    microseconds after the claim can land *before* that jittered stamp and
    would otherwise go slightly negative — "age since claim" can never be
    less than zero.
    """
    if not of_assignment_id:
        return None
    conn = get_connection()
    row = sql.execute(
        conn,
        "SELECT claimed_at FROM review_claims WHERE of_assignment_id=?",
        (of_assignment_id,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return max(0.0, time.time() - row[0])


def has_recorded_review_verdict(assignment_id: str) -> bool:
    """True when *assignment_id* (a WORK row) already carries a terminal
    ``review_verdict`` in the local DB (#3670).

    The DB-level counterpart to the in-memory ``completed.review_verdict is
    not None`` fast path :func:`coord.review.dispatch_review` checks right
    before it: :func:`record_work_review_verdict` stamps this column on the
    WORK row the INSTANT a review reaches ANY verdict (approve or
    request-changes, via ``coord.auto_loop.propagate_review_verdict``) —
    durable immediately, independent of whether/when the caller's own
    whole-board ``save_board()`` lands (#1565).

    That makes a direct DB read of this column the authoritative answer to
    "has this work leg already been reviewed", closing a gap
    :func:`claim_review_dispatch` alone cannot: that claim is released the
    moment the review assignment reaches a terminal ``status`` write
    (:func:`release_review_claim_if_row_is_review`), which happens
    independently of — and can race ahead of — this column being stamped.
    Once the claim is gone, nothing else stopped a LATER, unrelated
    ``dispatch_review`` call (passing its own board snapshot, possibly one
    that never observed the approval) from re-claiming and re-dispatching a
    review for a leg a prior review had already resolved — the coord#3670
    incident: an approved work leg reviewed a second time, with the second,
    contradicting verdict winning.

    Local-DB read only, same documented caveat as :func:`has_review_claim`:
    correct on the daemon host (where the local DB is canonical). On a thin
    client reading its own stale local copy, this can go wrong in EITHER
    direction, not just undercounting: a verdict recorded on the canonical
    DB after this client's last sync is invisible here (the #3670 case this
    function exists for), but the reverse also happens —
    :func:`reset_work_review_state` clears ``review_verdict`` on the
    canonical DB to make a leg re-reviewable, and a thin client still
    holding its OWN stale, pre-reset local row would then wrongly deny a
    legitimate post-reset re-review, citing the stale snapshot as if it
    were current (#3670 review). Acceptable here because this is a
    backstop behind the in-memory check at the call site, not the sole
    guard — the daemon host, where this read is actually authoritative, is
    unaffected either way.
    """
    if not assignment_id:
        return False
    conn = get_connection()
    row = sql.execute(
        conn,
        "SELECT review_verdict FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return False
    verdict = row["review_verdict"] if hasattr(row, "keys") else row[0]
    return verdict is not None


def release_review_dispatch_claim(of_assignment_id: str) -> None:
    """Release a claim taken by :func:`claim_review_dispatch`.

    Idempotent — deleting an absent row is a no-op. Routes to the daemon
    exactly like :func:`claim_review_dispatch` does: a thin client that
    claimed via the ``/review-claim`` POST above must release through the
    same seam, or the claim it took on the daemon's canonical DB would never
    actually clear (a purely-local delete on the thin client would touch a
    different, likely-empty, DB and silently no-op).

    #4003: **best-effort — never raises.** Most call sites are themselves a
    deny/failure path (``dispatch_review``'s own ``_deny``, the
    terminal-status write in ``release_review_claim_if_row_is_review``, and
    ``coord.diagnose``'s own ``--reset`` cleanups) — code already reacting
    to something having gone wrong, which must not be made worse by a
    SECOND failure (a `database is locked` collision that outlasts
    ``_release_review_dispatch_claim_local``'s own :func:`retry_on_locked`
    budget, or a daemon round trip that times out) crashing the caller
    outright and leaving whatever cleanup it was mid-way through undone.
    Before this, the claude-coordinator#3998 incident: this call raised
    `database is locked` on the deny path, and the work assignment's
    review-dispatch claim stayed held for ~8h and 91 refusals — recoverable
    only by a human running ``coord diagnose --stage review --reset``. A
    release that fails here now just logs and leaves the row behind;
    :func:`claim_review_dispatch`'s own #4003 self-heal
    (:func:`_reclaim_leaked_review_claim`) is the backstop that recovers it
    once the grace window passes, rather than this function pretending a
    failed release succeeded.

    Because this never raises AND never confirms, it tells a caller
    NOTHING about whether the release actually landed — a caller that
    needs to know (unlike the deny paths above, which are calling this
    purely for its best-effort side effect on their way to reporting
    failure anyway) must re-read with :func:`has_review_claim` itself, the
    way ``coord.diagnose``'s own ``--reset`` actions do. Every call site
    today: ``dispatch_review``'s ``_deny``,
    ``release_review_claim_if_row_is_review``,
    :func:`release_review_item_lease`, three in ``coord.diagnose`` (its
    #3383 leaked-claim reset, the superseded-leg reset, and the terminal
    review-row reset), and :mod:`coord.board_doctor_policy`'s
    ``_release_leaked_review_claim_for_row`` (which confirms with
    :func:`has_review_claim` itself, same as ``coord.diagnose``).
    """
    if not of_assignment_id:
        return
    try:
        svc = _board_service()
        resp = _route_write(
            svc, "/review-claim-release", {"of_assignment_id": of_assignment_id}
        )
        if resp is not None:
            return
        _release_review_dispatch_claim_local(of_assignment_id)
    except Exception as exc:  # noqa: BLE001 — best-effort, see docstring
        _log.warning(
            "review-dispatch claim release for %s failed (%s) — the row may "
            "still be held; a later dispatch_review reclaims it once "
            "REVIEW_CLAIM_LEAK_GRACE_SECS has passed and no review row has "
            "landed (#4003)",
            of_assignment_id, exc,
        )


def _release_review_dispatch_claim_local(of_assignment_id: str) -> None:
    """Local-DB write for :func:`release_review_dispatch_claim`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP, and by ``coord.issue_store._update_local_state`` (which always runs
    against whatever DB is local to that process — the canonical one, when
    that process is the daemon or a non-thin-client host, and which CAN run
    on a ``run_in_threadpool`` worker thread — #3382 review).

    #3382: same `retry_on_locked` + undo-this-row-on-commit-failure
    treatment as :func:`_claim_review_dispatch_local` — see that function's
    docstring and :func:`coord.db.undo_pending_write`'s for why the undo is
    a compensating statement rather than any transaction-level rollback.
    This write had neither before, and a lock collision here left a stray
    `DELETE` pending on the shared connection for the same reason the claim
    write did — so the undo here is the mirror image: put back the ONE row
    this call deleted, with the `claimed_at` it read back before deleting,
    leaving every other row (and every other thread's pending statement)
    exactly as it found them.
    """

    def _write() -> None:
        conn = get_connection()
        row = sql.execute(
            conn,
            "SELECT claimed_at FROM review_claims WHERE of_assignment_id=?",
            (of_assignment_id,),
        ).fetchone()
        claimed_at = row[0] if row is not None else None
        deleted = 0
        try:
            cur = sql.execute(
                conn, "DELETE FROM review_claims WHERE of_assignment_id=?", (of_assignment_id,)
            )
            deleted = cur.rowcount or 0
            conn.commit()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            if deleted and claimed_at is not None:
                undo_pending_write(
                    conn, exc,
                    undo=lambda: sql.insert_ignore(
                        conn, "review_claims", ["of_assignment_id", "claimed_at"],
                        (of_assignment_id, claimed_at),
                    ),
                )
            raise

    retry_on_locked(_write)


#: Prefix identifying a :func:`_review_item_lease_key` key, shared with
#: :func:`_parse_review_item_lease_key` so the two stay in lock-step.
_REVIEW_ITEM_LEASE_PREFIX = "item-lease:"


def _review_item_lease_key(repo_name: str, issue_number: int) -> str:
    """The ``review_claims`` key for the #4002 per-item lease.

    Deliberately NOT a schema change — reuses :func:`claim_review_dispatch`'s
    existing ``review_claims`` table (``of_assignment_id TEXT PRIMARY KEY``
    accepts any string) with a key shape ``of_assignment_id`` values never
    take: the ``item-lease:`` prefix is not a shape any assignment id uses
    today, whether the usual ``uuid4().hex[:12]`` or a synthetic one like
    ``claim.py``'s ``adopted-{repo}-{issue}`` — so an item-lease key can
    never collide with a real per-assignment claim's key.
    """
    return f"{_REVIEW_ITEM_LEASE_PREFIX}{repo_name}:{issue_number}"


def _parse_review_item_lease_key(of_assignment_id: str) -> tuple[str, int] | None:
    """Reverse of :func:`_review_item_lease_key` — ``None`` when
    *of_assignment_id* is not shaped like one of its keys.

    Needed by :func:`review_claim_is_leaked`: a lease's liveness can't be
    answered by looking for an ``assignments`` row whose
    ``review_of_assignment_id`` equals the lease key, because no row ever
    carries that FK value — the lease is a per-``(repo, issue)`` gate
    claimed in ADDITION to, not instead of, the per-assignment claim the FK
    tracks (see :func:`claim_review_item_lease`'s docstring). Repo names
    never contain ``:`` (GitHub disallows it), so splitting the issue number
    off the end with :meth:`str.rpartition` is unambiguous.
    """
    if not of_assignment_id.startswith(_REVIEW_ITEM_LEASE_PREFIX):
        return None
    rest = of_assignment_id[len(_REVIEW_ITEM_LEASE_PREFIX):]
    repo_name, sep, issue_str = rest.rpartition(":")
    if not sep or not repo_name or not issue_str.isdigit():
        return None
    return repo_name, int(issue_str)


def claim_review_item_lease(repo_name: str, issue_number: int) -> bool:
    """Atomically claim the ONE-per-item review-dispatch lease for
    *(repo_name, issue_number)* (#4002).

    Every review dispatcher (:func:`coord.review.dispatch_review`,
    :func:`coord.review.dispatch_scoped_review`,
    ``coord.commands.dispatch_workers._dispatch_review_of``) claims this
    through the shared :func:`coord.review.claim_review_item_dispatch_gate`
    helper before spending a metered review, in ADDITION to its own
    per-assignment claim (:func:`claim_review_dispatch`) — the two claims
    key on different things on purpose. A per-assignment claim only ever
    contends with ANOTHER dispatch of the SAME assignment id, so two
    reviews of the same commit dispatched from two DIFFERENT assignment
    ids (an original leg and its fix leg) never race against each other
    there. This is a thin wrapper over :func:`claim_review_dispatch` with a
    key shaped by :func:`_review_item_lease_key` instead of a bare assignment id — see
    that function's docstring for why the two key shapes can't collide, and
    :func:`claim_review_dispatch`'s own docstring for the atomic
    ``INSERT ... OR IGNORE`` + daemon-routing mechanics this inherits
    unchanged.

    Released by :func:`release_review_item_lease` — called from every deny
    path a caller takes after claiming (mirrors the per-assignment claim's
    ``_claim_held`` pattern) and, on a successful dispatch, from the SAME
    terminal-status chokepoint that releases the per-assignment claim
    (:func:`release_review_claim_if_row_is_review`), so it is held for
    exactly as long as the dispatched review leg is live.
    """
    return claim_review_dispatch(_review_item_lease_key(repo_name, issue_number))


def release_review_item_lease(repo_name: str, issue_number: int) -> None:
    """Release a lease taken by :func:`claim_review_item_lease`. Idempotent."""
    release_review_dispatch_claim(_review_item_lease_key(repo_name, issue_number))


def _release_review_item_lease_local(repo_name: str, issue_number: int) -> None:
    """Local-DB-only sibling of :func:`release_review_item_lease`, mirroring
    :func:`_release_review_dispatch_claim_local` — for a caller that is
    itself already a local-only write (:func:`release_review_claim_if_row_is_review`)
    and must not re-route this release back over HTTP via
    :func:`_board_service`/:func:`route_write` the way the public,
    routed :func:`release_review_item_lease` does.
    """
    _release_review_dispatch_claim_local(_review_item_lease_key(repo_name, issue_number))


def has_review_item_lease(repo_name: str, issue_number: int) -> bool:
    """True when *(repo_name, issue_number)* currently holds a #4002 item
    lease — the read side, mirroring :func:`has_review_claim`."""
    return has_review_claim(_review_item_lease_key(repo_name, issue_number))


def release_review_claim_if_row_is_review(assignment_id: str) -> None:
    """Release *assignment_id*'s own review-dispatch claim, iff that row is
    itself a ``type="review"`` assignment (#3206).

    This is the ONE "did a review assignment just reach a terminal status,
    and if so release the claim it took" check — every seam capable of
    writing a review row's terminal ``status`` must call this SAME function
    immediately after its own write, rather than re-deriving the
    ``type == "review" and review_of_assignment_id`` test independently.
    Before #3206 there were two such seams reading the row and applying that
    test on their own: :func:`coord.issue_store._update_local_state` (the
    worker self-report / git-floor-backstop path) had it; this module's own
    :func:`_mark_notified_local` (the ``coord notify`` polling path a
    reaper-killed headless review's terminal write goes through when no
    daemon reconcile tick got there first) did not. That gap is exactly how
    a review SIGKILLed by ``AgentServer._reap``'s 7200s max-wait ceiling
    left its ``review_claims`` row held forever: `_mark_notified_local`
    wrote ``status='failed'`` and stopped, so every later
    ``dispatch_review`` for the same work assignment lost
    ``claim_review_dispatch`` permanently and denied with the misleading
    "lost the atomic dispatch-claim race — #3113" reason, even though
    nothing was racing (coord-tui#49, stuck ~11h). One shared function
    closes the gap for both existing callers and any future one.

    #4002: also releases the SAME review row's per-item lease
    (:func:`_release_review_item_lease_local`, keyed on ``(repo_name,
    effective_issue_number)`` — see :func:`coord.models.effective_issue_number`)
    at the exact same terminal-status chokepoint, so the one-per-item lease
    a dispatcher took via :func:`claim_review_item_dispatch_gate` has
    exactly the lifetime the per-assignment claim already does: held for as
    long as the review leg is live, released the instant it reaches a
    terminal status, through this one shared seam rather than a second,
    independently-timed release path. Local-only, like the per-assignment
    release just above it (:func:`_release_review_dispatch_claim_local`) —
    this whole function is itself a local-DB write with no daemon routing
    of its own, so a routed release here would be a same-process self-HTTP
    round trip on any host that also has ``COORD_SERVICE_URL`` set.

    Best-effort: a lookup failure here must never turn a successful status
    write into a raised exception.
    """
    if not assignment_id:
        return
    conn = get_connection()
    try:
        row = sql.execute(
            conn,
            "SELECT type, review_of_assignment_id, repo_name, issue_number, "
            "for_issue_number FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        if row is not None:
            if hasattr(row, "keys"):
                row_type = row["type"]
                row_of_id = row["review_of_assignment_id"]
                row_repo = row["repo_name"]
                row_issue = row["issue_number"]
                row_for_issue = row["for_issue_number"]
            else:
                row_type, row_of_id, row_repo, row_issue, row_for_issue = row
            if row_type == "review" and row_of_id:
                _release_review_dispatch_claim_local(row_of_id)
            if row_type == "review" and row_repo:
                from coord.models import effective_issue_number  # noqa: PLC0415

                effective_issue = effective_issue_number(
                    {"issue_number": row_issue, "for_issue_number": row_for_issue}
                )
                if effective_issue:
                    _release_review_item_lease_local(row_repo, effective_issue)
    except Exception:  # noqa: BLE001 — best-effort; never break the status write
        pass


# ── Atomic review-POSTING claim (#2468) ──────────────────────────────────────


def claim_review_post(assignment_id: str) -> bool:
    """Atomically claim the right to POST a review's findings for
    *assignment_id* (#2468).

    Returns ``True`` when THIS call wins the claim (no other in-flight claim
    exists for the same review assignment), ``False`` when another caller
    already holds it — the caller should skip posting entirely rather than
    also writing a duplicate comment.

    ``coord.notify._try_parse_and_post_review`` (the live completion path)
    and ``coord.notify.post_orphaned_review_findings`` (the orphan sweep)
    both query "done review assignments with ``review_posted_at IS NULL``"
    as their candidate set and only set ``review_posted_at`` AFTER the
    GitHub post succeeds — a classic check-then-act gap. Two coordinator
    passes racing each other (the #2468 incident: the identical "Review
    Complete" comment posted twice, 4 seconds apart, on #2288's round-4
    review) each saw ``review_posted_at IS NULL`` and both posted. This is
    the DB-level conditional insert that closes the gap — a single
    ``INSERT ... OR IGNORE`` is atomic even across two separate
    processes/machines, mirroring :func:`claim_review_dispatch` exactly,
    but for *posting* a review rather than *dispatching* one.

    Routes to the daemon when ``board_service`` is configured (the claim
    table lives on the shared canonical DB, same as ``assignments``), else
    writes the local DB directly.

    Released by :func:`release_review_post_claim` — call sites are both
    posting functions above, ONLY on a failed post attempt, so a legitimate
    retry of a transient GitHub/``gh`` failure is never permanently
    stranded. A successful post never releases the claim: once
    ``review_posted_at`` is set, the row is excluded from both callers'
    candidate queries forever, so a lingering claim row is harmless.
    """
    if not assignment_id:
        return True
    svc = _board_service()
    resp = _route_write(svc, "/review-post-claim", {"assignment_id": assignment_id})
    if resp is not None:
        return bool(resp.get("claimed", False))
    return _claim_review_post_local(assignment_id)


def _claim_review_post_local(assignment_id: str) -> bool:
    """Local-DB write for :func:`claim_review_post`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP — mirrors :func:`_claim_review_dispatch_local` exactly, including
    its ``retry_on_locked`` + row-scoped :func:`coord.db.undo_pending_write`
    treatment: a `database is locked` collision is absorbed rather than
    raised straight out, and if the `INSERT OR IGNORE` applied but the
    following `conn.commit()` raised, the closure undoes its own
    just-inserted row before re-raising so a commit failure never leaves a
    claim nobody actually won sitting on the shared connection for an
    unrelated handler's next commit to durably persist (the vimcode#1086
    incident :func:`_claim_review_dispatch_local`'s own docstring
    describes, for the sibling table).
    """

    def _write() -> int:
        conn = get_connection()
        claimed_at = time.time()
        inserted = 0
        try:
            cur = sql.insert_ignore(
                conn, "review_post_claims", ["assignment_id", "claimed_at"],
                (assignment_id, claimed_at),
            )
            inserted = cur.rowcount or 0
            conn.commit()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            if inserted:
                undo_pending_write(
                    conn, exc,
                    undo=lambda: sql.execute(
                        conn,
                        "DELETE FROM review_post_claims "
                        "WHERE assignment_id=? AND claimed_at=?",
                        (assignment_id, claimed_at),
                    ),
                )
            raise
        return inserted

    return retry_on_locked(_write) > 0


def release_review_post_claim(assignment_id: str) -> None:
    """Release a claim taken by :func:`claim_review_post`, when posting the
    review's findings failed (#2468).

    Idempotent — deleting an absent row is a no-op. Routes to the daemon
    exactly like :func:`claim_review_post` does: a thin client that claimed
    via the ``/review-post-claim`` POST above must release through the same
    seam, or the claim it took on the daemon's canonical DB would never
    actually clear.

    Deliberately NOT called on a successful post — see
    :func:`claim_review_post`'s docstring for why a lingering claim after
    success is harmless.
    """
    if not assignment_id:
        return
    svc = _board_service()
    resp = _route_write(
        svc, "/review-post-claim-release", {"assignment_id": assignment_id}
    )
    if resp is not None:
        return
    _release_review_post_claim_local(assignment_id)


def _release_review_post_claim_local(assignment_id: str) -> None:
    """Local-DB write for :func:`release_review_post_claim`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP. Same ``retry_on_locked`` + undo-this-row-on-commit-failure
    treatment as :func:`_release_review_dispatch_claim_local` — see that
    function's docstring for why the undo is a compensating statement
    rather than any transaction-level rollback.
    """

    def _write() -> None:
        conn = get_connection()
        row = sql.execute(
            conn,
            "SELECT claimed_at FROM review_post_claims WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        claimed_at = row[0] if row is not None else None
        deleted = 0
        try:
            cur = sql.execute(
                conn,
                "DELETE FROM review_post_claims WHERE assignment_id=?",
                (assignment_id,),
            )
            deleted = cur.rowcount or 0
            conn.commit()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            if deleted and claimed_at is not None:
                undo_pending_write(
                    conn, exc,
                    undo=lambda: sql.insert_ignore(
                        conn, "review_post_claims", ["assignment_id", "claimed_at"],
                        (assignment_id, claimed_at),
                    ),
                )
            raise

    retry_on_locked(_write)


# ── Atomic needs-decomposition split claim (#4077) ───────────────────────────


def claim_needs_decomposition_split(assignment_id: str) -> tuple[bool, int | None]:
    """Atomically claim the right to file the split a ``needs_decomposition``
    work leg proposed for *assignment_id* (#4077).

    Returns ``(claimed, epic_number)``. ``claimed`` is ``True`` when THIS
    call wins the claim — ``epic_number`` is then always ``None``, since
    nothing has been filed yet. ``claimed`` is ``False`` when another call
    already claimed this assignment; ``epic_number`` is that earlier call's
    already-recorded epic (set by :func:`record_needs_decomposition_split_epic`
    once it finishes filing), or ``None`` if that earlier attempt is still
    in flight or filed nothing.

    ``coord.notify._capture_needs_decomposition_split`` is reachable twice
    for the SAME work assignment — the observed #4077 incident was the same
    ``needs_decomposition`` event comment posted twice, 7 seconds apart, by
    two overlapping coordinator passes. Both calls read the original issue
    as still open (neither attempt had closed it yet), so a read-before-
    write check alone cannot tell them apart — exactly the gap
    :func:`claim_review_post` / :func:`claim_smoke_dispatch` close for their
    own duplicate-delivery races via a single ``INSERT ... OR IGNORE``,
    atomic even across two separate processes/machines. This is the same
    shape, keyed on the work assignment id per the original fix request,
    taken BEFORE either attempt ever calls
    :func:`coord.decomposition_chat.auto_split_needs_decomposition` — the
    loser skips filing entirely rather than relying on a later, best-effort
    re-read of GitHub to catch it.

    Routes to the daemon when ``board_service`` is configured (the claim
    table lives on the shared canonical DB, same as ``assignments``), else
    writes the local DB directly.

    Released by :func:`release_needs_decomposition_split_claim` — called by
    the caller only when the claimed attempt filed nothing (no split block,
    an unverifiable proposal, or the filer itself raised), so a legitimate
    retry for the same assignment id is never permanently stranded. A
    successful filing never releases the claim: once
    :func:`record_needs_decomposition_split_epic` has set ``epic_number``,
    the row answers "already split, into #N" forever, which is correct —
    there is nothing left to retry.
    """
    if not assignment_id:
        return True, None
    svc = _board_service()
    resp = _route_write(
        svc, "/needs-decomposition-split-claim", {"assignment_id": assignment_id}
    )
    if resp is not None:
        return bool(resp.get("claimed", False)), resp.get("epic_number")
    return _claim_needs_decomposition_split_local(assignment_id)


def _claim_needs_decomposition_split_local(assignment_id: str) -> tuple[bool, int | None]:
    """Local-DB write for :func:`claim_needs_decomposition_split`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP — same ``retry_on_locked`` + row-scoped
    :func:`coord.db.undo_pending_write` treatment as
    :func:`_claim_review_post_local`: a `database is locked` collision is
    absorbed rather than raised straight out, and if the `INSERT OR IGNORE`
    applied but the following `conn.commit()` raised, the closure undoes
    its own just-inserted row before re-raising so a commit failure never
    leaves a claim nobody actually won sitting on the shared connection.
    """

    def _write() -> tuple[bool, int | None]:
        conn = get_connection()
        claimed_at = time.time()
        inserted = 0
        try:
            cur = sql.insert_ignore(
                conn, "needs_decomposition_split_claims",
                ["assignment_id", "claimed_at"],
                (assignment_id, claimed_at),
            )
            inserted = cur.rowcount or 0
            conn.commit()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            if inserted:
                undo_pending_write(
                    conn, exc,
                    undo=lambda: sql.execute(
                        conn,
                        "DELETE FROM needs_decomposition_split_claims "
                        "WHERE assignment_id=? AND claimed_at=?",
                        (assignment_id, claimed_at),
                    ),
                )
            raise
        if inserted:
            return True, None
        row = sql.execute(
            conn,
            "SELECT epic_number FROM needs_decomposition_split_claims "
            "WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        epic_number = row["epic_number"] if row is not None else None
        return False, epic_number

    return retry_on_locked(_write)


def record_needs_decomposition_split_epic(assignment_id: str, epic_number: int) -> None:
    """Record *epic_number* as the epic :func:`claim_needs_decomposition_split`'s
    winning caller filed for *assignment_id* (#4077), so a later loser call
    can report which epic already exists instead of just "someone else has
    this".

    Routes to the daemon exactly like :func:`claim_needs_decomposition_split`
    does. Only ever called by the claim's own winner, after a successful
    filing — never on a refusal/failure, which releases the claim instead
    (:func:`release_needs_decomposition_split_claim`).
    """
    if not assignment_id:
        return
    svc = _board_service()
    resp = _route_write(
        svc, "/needs-decomposition-split-epic",
        {"assignment_id": assignment_id, "epic_number": epic_number},
    )
    if resp is not None:
        return
    _record_needs_decomposition_split_epic_local(assignment_id, epic_number)


def _record_needs_decomposition_split_epic_local(
    assignment_id: str, epic_number: int
) -> None:
    """Local-DB write for :func:`record_needs_decomposition_split_epic`."""

    def _write() -> None:
        conn = get_connection()
        sql.execute(
            conn,
            "UPDATE needs_decomposition_split_claims SET epic_number=? "
            "WHERE assignment_id=?",
            (epic_number, assignment_id),
        )
        conn.commit()

    retry_on_locked(_write)


def release_needs_decomposition_split_claim(assignment_id: str) -> None:
    """Release a claim taken by :func:`claim_needs_decomposition_split`, when
    the claimed attempt filed nothing (#4077).

    Idempotent — deleting an absent row is a no-op. Routes to the daemon
    exactly like :func:`claim_needs_decomposition_split` does: a thin
    client that claimed via the ``/needs-decomposition-split-claim`` POST
    above must release through the same seam, or the claim it took on the
    daemon's canonical DB would never actually clear.

    Deliberately NOT called after :func:`record_needs_decomposition_split_epic`
    has run — see that function's own docstring for why a lingering claim
    after a successful filing is correct, not just harmless.
    """
    if not assignment_id:
        return
    svc = _board_service()
    resp = _route_write(
        svc, "/needs-decomposition-split-claim-release", {"assignment_id": assignment_id}
    )
    if resp is not None:
        return
    _release_needs_decomposition_split_claim_local(assignment_id)


def _release_needs_decomposition_split_claim_local(assignment_id: str) -> None:
    """Local-DB write for :func:`release_needs_decomposition_split_claim`."""

    def _write() -> None:
        conn = get_connection()
        sql.execute(
            conn,
            "DELETE FROM needs_decomposition_split_claims WHERE assignment_id=?",
            (assignment_id,),
        )
        conn.commit()

    retry_on_locked(_write)


# ── Atomic smoke fan-out dispatch claim (#3333) ──────────────────────────────


def claim_smoke_dispatch(work_assignment_id: str, capability_partition: str) -> bool:
    """Atomically claim the right to dispatch a Test-stage leg for
    *capability_partition* on *work_assignment_id* — the #3182 fan-out's peer
    of :func:`claim_review_dispatch` (#3113), keyed on the pair rather than on
    the work assignment alone because a fan-out legitimately dispatches
    several legs for ONE parent (one per capability partition), never two for
    the SAME partition.

    #3920: also called by the single-leg path
    (``coord.smoke._dispatch_smoke_single_leg``), under the fixed
    :data:`coord.smoke.SINGLE_LEG_SMOKE_PARTITION_TAG` rather than a derived
    capability set — a single-leg row has exactly one partition by
    construction, so one fixed tag is enough to make the pair unique per
    row.

    Returns ``True`` when THIS call wins the claim, ``False`` when another
    caller already holds it.

    Before this, ``dispatch_smoke``'s only per-partition dedupe was
    :func:`coord.smoke._find_leg_for_partition` for the fan-out path, and
    board reads (``coord.claim.has_active_followup`` /
    ``has_active_branch_followup``) for the single-leg path — both just
    reads of the board, so two ticks that both read before either writes
    both dispatch the same partition/row. This is the DB-level conditional
    insert that closes the gap, exactly like ``claim_review_dispatch`` does
    for reviews: a single ``INSERT ... OR IGNORE`` is atomic even across two
    separate processes/machines, so exactly one caller ever sees
    ``rowcount > 0`` for a given ``(work_assignment_id,
    capability_partition)`` pair. This is what the quadraui#952 incident
    needed for the fan-out path — two ticks 8 seconds apart both dispatched
    the same ``[smoke:macos]`` partition to a ``max_workers=1`` host, and
    the second leg's write silently overwrote the first leg's
    ``[[smoke-fanout:...]]`` manifest entry — and what claude-coordinator
    #3920 needed for the single-leg path: two ticks (``passive_reconcile``
    and a short-lived ``coord`` process) both dispatched the identical
    single-leg Test stage for one work row 6 seconds apart, and the first
    one's environment-setup failure recorded a ``test_state="failed"``
    verdict before the second one's genuine, full-suite pass could land.

    Routes to the daemon when ``board_service`` is configured (the claim
    table lives on the shared canonical DB, same as ``assignments``), else
    writes the local DB directly.

    Released by :func:`release_smoke_dispatch_claim` — call sites are
    ``coord.smoke._dispatch_smoke_fanout``/``_dispatch_smoke_single_leg``
    themselves (a partition/row whose claim they won but then failed to
    dispatch on, e.g. no reachable machine this tick) and
    :func:`release_smoke_claim_if_row_is_smoke_leg` (the leg's own terminal
    transition and terminal-status write), so a legitimate later retry of
    the same partition/row (an environmental death, or an operator ``coord
    stop``) is never permanently stranded by a claim nothing will ever
    release.
    """
    if not work_assignment_id or not capability_partition:
        return True
    svc = _board_service()
    resp = _route_write(
        svc,
        "/smoke-claim",
        {
            "work_assignment_id": work_assignment_id,
            "capability_partition": capability_partition,
        },
    )
    if resp is not None:
        return bool(resp.get("claimed", False))
    return _claim_smoke_dispatch_local(work_assignment_id, capability_partition)


def _claim_smoke_dispatch_local(work_assignment_id: str, capability_partition: str) -> bool:
    """Local-DB write for :func:`claim_smoke_dispatch`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP — mirrors :func:`_claim_review_dispatch_local`, including its
    #3382 `retry_on_locked` + row-scoped
    :func:`coord.db.undo_pending_write` treatment: this write is the
    same "INSERT OR IGNORE, then commit" exclusive-claim shape, so it was
    exposed to the identical 503-after-successful-write class that issue
    reports for the review claim table, and to the same review-flagged risk
    of a transaction-level rollback discarding an unrelated writer's own
    pending statement on the shared connection.
    """

    def _write() -> int:
        conn = get_connection()
        claimed_at = time.time()
        inserted = 0
        try:
            cur = sql.insert_ignore(
                conn, "smoke_claims",
                ["work_assignment_id", "capability_partition", "claimed_at"],
                (work_assignment_id, capability_partition, claimed_at),
            )
            inserted = cur.rowcount or 0
            conn.commit()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            if inserted:
                undo_pending_write(
                    conn, exc,
                    undo=lambda: sql.execute(
                        conn,
                        "DELETE FROM smoke_claims WHERE work_assignment_id=? "
                        "AND capability_partition=? AND claimed_at=?",
                        (work_assignment_id, capability_partition, claimed_at),
                    ),
                )
            raise
        return inserted

    return retry_on_locked(_write) > 0


def release_smoke_dispatch_claim(work_assignment_id: str, capability_partition: str) -> None:
    """Release a claim taken by :func:`claim_smoke_dispatch`.

    Idempotent — deleting an absent row is a no-op. Routes to the daemon
    exactly like :func:`claim_smoke_dispatch` does: a thin client that
    claimed via the ``/smoke-claim`` POST above must release through the same
    seam, or the claim it took on the daemon's canonical DB would never
    actually clear.
    """
    if not work_assignment_id or not capability_partition:
        return
    svc = _board_service()
    resp = _route_write(
        svc,
        "/smoke-claim-release",
        {
            "work_assignment_id": work_assignment_id,
            "capability_partition": capability_partition,
        },
    )
    if resp is not None:
        return
    _release_smoke_dispatch_claim_local(work_assignment_id, capability_partition)


def _release_smoke_dispatch_claim_local(
    work_assignment_id: str, capability_partition: str,
) -> None:
    """Local-DB write for :func:`release_smoke_dispatch_claim`.

    Called directly by the daemon endpoint so it never re-routes back over
    HTTP, and by :func:`release_smoke_claim_if_row_is_smoke_leg` (which
    always runs against whatever DB is local to that process, and CAN run
    on a ``run_in_threadpool`` worker thread — #3382 review).

    #3382: same `retry_on_locked` + undo-this-row-on-commit-failure
    treatment as :func:`_release_review_dispatch_claim_local`.
    """

    def _write() -> None:
        conn = get_connection()
        row = sql.execute(
            conn,
            "SELECT claimed_at FROM smoke_claims "
            "WHERE work_assignment_id=? AND capability_partition=?",
            (work_assignment_id, capability_partition),
        ).fetchone()
        claimed_at = row[0] if row is not None else None
        deleted = 0
        try:
            cur = sql.execute(
                conn,
                "DELETE FROM smoke_claims WHERE work_assignment_id=? AND capability_partition=?",
                (work_assignment_id, capability_partition),
            )
            deleted = cur.rowcount or 0
            conn.commit()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            if deleted and claimed_at is not None:
                undo_pending_write(
                    conn, exc,
                    undo=lambda: sql.insert_ignore(
                        conn, "smoke_claims",
                        ["work_assignment_id", "capability_partition", "claimed_at"],
                        (work_assignment_id, capability_partition, claimed_at),
                    ),
                )
            raise

    retry_on_locked(_write)


def release_smoke_claim_if_row_is_smoke_leg(assignment_id: str) -> None:
    """Release *assignment_id*'s own smoke-dispatch claim, iff that row is
    itself a Test-stage smoke leg (``type="smoke"``) — either a #3182
    fan-out leg (a capability tag in its ``issue_title``, #3333) or a
    #3920 single-leg dispatch (no tag, claimed under the fixed
    :data:`coord.smoke.SINGLE_LEG_SMOKE_PARTITION_TAG`).

    Mirrors :func:`release_review_claim_if_row_is_review` exactly — the ONE
    "did a smoke leg just reach a terminal status, and if so release the
    claim it took" check, called from the same two chokepoints that
    function is: ``coord.issue_store._update_local_state`` (the worker
    self-report / git-floor backstop path) and this module's own
    :func:`_mark_notified_local` (the ``coord notify`` polling path a
    reaped/cancelled leg's terminal write goes through when no daemon
    reconcile tick got there first) — plus, for smoke legs only,
    ``coord.notify._release_smoke_dispatch_claim_for_leg`` on the smoke
    terminal-transition arms themselves, so the release does not hang off
    whether the notification-ledger write happened. One shared function
    closes the gap for every caller, present and future, same #2096/#3206
    reasoning.

    #3920: before this, a single-leg row's claim had no release path at all
    here — ``smoke_leg_capabilities(row_title)`` reads ``None`` for an
    untagged single-leg row's ``issue_title``, and that used to mean "never
    claimed" rather than "claimed under the fixed tag". Both shapes are a
    real claim now, so both get released.

    A no-op for every non-smoke row (a work/review row, the composite
    ``f"{aid}:stuck"``-style keys ``_mark_notified_local``'s override events
    pass) — none of those match ``type == "smoke"``, so this is safe to call
    unconditionally from either chokepoint.

    Best-effort: a lookup failure here must never turn a successful status
    write into a raised exception.
    """
    if not assignment_id:
        return
    conn = get_connection()
    try:
        row = sql.execute(
            conn,
            "SELECT type, review_of_assignment_id, issue_title FROM assignments "
            "WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        if row is None:
            return
        row_type = row["type"] if hasattr(row, "keys") else row[0]
        row_of_id = (
            row["review_of_assignment_id"] if hasattr(row, "keys") else row[1]
        )
        row_title = row["issue_title"] if hasattr(row, "keys") else row[2]
        if row_type != "smoke" or not row_of_id:
            return
        from coord.smoke import (  # noqa: PLC0415
            SINGLE_LEG_SMOKE_PARTITION_TAG,
            smoke_leg_capabilities,
        )

        caps = smoke_leg_capabilities(row_title)
        if caps is None:
            # #3920: an untagged row is a single-leg dispatch, claimed (if
            # at all) under the fixed tag rather than a derived capability
            # set — idempotent no-op if this row never actually took it
            # (e.g. a pre-#3920 row, or a type="smoke" row some other path
            # created without ever calling `claim_smoke_dispatch`).
            _release_smoke_dispatch_claim_local(
                row_of_id, SINGLE_LEG_SMOKE_PARTITION_TAG,
            )
            return
        _release_smoke_dispatch_claim_local(row_of_id, "+".join(sorted(caps)))
    except Exception:  # noqa: BLE001 — best-effort; never break the status write
        pass


# #3333 review: serializes the read-merge-write cycle in
# `_merge_smoke_fanout_manifest_local` below — the analogue of
# `serve_app._merge_lock`'s "any caller that does the same load->mutate->save
# cycle on shared state must take the same lock" rule, applied here to the
# #3182 fan-out's `[[smoke-fanout:...]]` manifest instead of the merge-queue
# table.
#
# TWO locks, because one process boundary is not enough (#3333 fix round 2).
# The first round guarded this with a bare `threading.Lock()` on the
# assumption that every caller reaches the canonical DB through the board
# daemon and therefore runs in one process. That assumption is false for the
# exact topology this issue is about: `docs/AGENT_OPERATIONS.md` requires the
# daemon host to have NO `client.toml` (so `_board_service()` there is always
# `None` and every caller runs `_merge_smoke_fanout_manifest_local` directly),
# and it runs `coord notify` and `coord drive-queue tick` on that host as two
# SEPARATE `Type=oneshot` systemd units — i.e. two sibling OS processes, each
# with its own unrelated `threading.Lock()` object in its own memory. That is
# precisely the pair of PIDs named in the original incident. A process-local
# lock cannot serialize them, and the SELECT-then-UPDATE below has no
# DB-engine-level atomicity of its own (unlike `claim_smoke_dispatch`, which
# is a single `INSERT ... OR IGNORE` statement and so is genuinely atomic
# across processes).
#
# So the read-merge-write takes `coord.filelock.FileLock` — the `flock(2)`
# advisory lock every coord process already shares for exactly this class of
# problem (`coord/confirm_test.py`, `coord/drive.py`, `coord/notify.py`) —
# and the `threading.Lock()` stays *inside* it purely so two threads of one
# process (two concurrent daemon requests) serialize on a cheap in-memory
# primitive instead of spinning on `flock`'s 0.25s retry granularity.
_SMOKE_FANOUT_MANIFEST_LOCK = threading.Lock()

# How long to wait for the cross-process lock before giving up on it. The
# critical section is two statements against a local database, so sustained
# contention past this means something is badly wrong rather than merely
# busy; see `_merge_smoke_fanout_manifest_local` for what happens then.
_SMOKE_FANOUT_MANIFEST_LOCK_TIMEOUT = 30.0


def smoke_fanout_manifest_lock_path() -> Path:
    """Path of the cross-process lock guarding the fan-out manifest (#3333).

    Lives beside the database it guards (``$COORD_DIR``), not in a fixed
    ``~/.coord``: two processes pointed at different ``COORD_DIR``s are
    working on different databases and have no reason to contend on one
    lock.

    ``$COORD_SMOKE_FANOUT_MANIFEST_LOCK`` overrides it outright — the same
    env-var seam ``coord.notifier.store``/``coord.github_throttle`` expose,
    and for the same reason: it is what lets the test suite's autouse
    ``_no_real_smoke_fanout_manifest_lock`` fixture keep a test from ever
    creating (or flock-ing) a file in the OPERATOR's real ``~/.coord`` while
    a live fleet is merging manifests through it.

    A function rather than a module constant for the same reason
    :func:`coord.filelock.notify_lock_path` is one — a constant captured at
    import would freeze whatever ``COORD_DIR`` was when this module first
    loaded, which on the daemon is process start.
    """
    override = os.environ.get("COORD_SMOKE_FANOUT_MANIFEST_LOCK")
    if override:
        return Path(override)
    return Path(sys.modules[__name__].COORD_DIR) / "smoke-fanout-manifest.lock"


def merge_smoke_fanout_manifest(
    *,
    assignment_id: str,
    new_entries: list[tuple[str, tuple[str, ...], str | None]],
    total_partitions: int,
) -> tuple[str | None, str | None]:
    """Atomically merge *new_entries* — the legs THIS call itself found
    already-existing or claimed-and-dispatched this round — into
    *assignment_id*'s ``[[smoke-fanout:...]]`` manifest, and (re)stamp the
    parent row ``running`` with the MERGED text (#3333 review).

    Closes the gap the previous plain ``record_test_verdict(test_state=
    "running", ...)`` write in ``coord.smoke._dispatch_smoke_fanout`` left
    open: two concurrent ticks racing on the SAME multi-partition work row
    can each win :func:`claim_smoke_dispatch` for a DIFFERENT capability
    partition — the claim is scoped per-partition, not per-row, precisely
    because a fan-out legitimately dispatches several legs for one parent.
    Each call's own ``leg_manifest`` then names only ITS partition; writing
    that straight to ``test_reason`` let whichever call's write landed LAST
    silently erase the other's real, live leg from the parent's manifest
    forever — nothing else ever re-derives it, so the dropped leg's eventual
    pass/fail was never folded into the aggregate at all (the exact gap
    named in the #3333 review: "today the last writer silently wins").

    This performs the read-current-manifest / merge-in-*new_entries* /
    write-back cycle as ONE step, guarded for its duration by a
    **cross-process** ``flock`` (:func:`smoke_fanout_manifest_lock_path`) —
    so two calls racing each other always serialize rather than interleaving
    their own read and write, and the LAST one to run always folds in every
    partition any earlier one has already committed. The lock is taken by
    whichever process actually touches the canonical DB, which is the point:
    a thin client routes here to the daemon via ``/smoke-fanout-merge`` and
    never runs the cycle itself, while on the daemon host — where
    ``client.toml`` is deliberately absent, so `_board_service()` is always
    ``None`` and every ``coord`` CLI invocation runs the cycle locally — the
    several sibling `coord notify` / `coord drive-queue tick` processes
    contend on the one lock FILE rather than on a process-local primitive
    none of them shares. See ``_SMOKE_FANOUT_MANIFEST_LOCK`` above for why
    the process-local lock alone was not enough.

    Returns the row's own authoritative ``(test_state, test_reason)`` AFTER
    this call — which may not be ``("running", <this call's own text>)``: a
    row that already carries a terminal verdict (a human's ``coord test``
    override, or ``finalize_smoke_fanout`` beating this call to it) is left
    untouched, and its CURRENT values are returned unchanged. Callers MUST
    mirror this return onto their own in-memory ``Assignment.test_state``/
    ``test_reason`` rather than assuming their own locally-computed text
    won — a later bulk ``write_board()`` upsert of the whole in-memory board
    would otherwise re-overwrite the merged/terminal DB row with the
    caller's own stale, partial view, reproducing this exact bug through a
    different seam. Returns ``(None, None)`` only when there is nothing to
    merge at all (no *assignment_id* or no *new_entries*) — a nonexistent
    row still yields a computed ``("running", <merged text>)`` so a caller
    (production or a unit test exercising this against a bare in-memory
    ``Assignment``) always has a value to mirror, mirroring how every other
    verdict writer in this module tolerates a no-op write against an absent
    row.
    """
    if not assignment_id or not new_entries:
        return None, None
    svc = _board_service()
    payload = {
        "assignment_id": assignment_id,
        "total_partitions": total_partitions,
        "new_entries": [
            [leg_id, list(caps), command] for leg_id, caps, command in new_entries
        ],
    }
    resp = _route_write(svc, "/smoke-fanout-merge", payload)
    if resp is not None:
        return resp.get("test_state"), resp.get("test_reason")
    return _merge_smoke_fanout_manifest_local(
        assignment_id=assignment_id,
        new_entries=new_entries,
        total_partitions=total_partitions,
    )


def _merge_smoke_fanout_manifest_local(
    *,
    assignment_id: str,
    new_entries: list[tuple[str, tuple[str, ...], str | None]],
    total_partitions: int,
) -> tuple[str | None, str | None]:
    """Local-DB read-merge-write for :func:`merge_smoke_fanout_manifest`.

    Called directly by the daemon's ``/smoke-fanout-merge`` endpoint so it
    never re-routes back over HTTP — mirrors every other ``_*_local`` write
    in this module.

    Holds BOTH locks for the full read-merge-write: the ``flock`` at
    :func:`smoke_fanout_manifest_lock_path`, so two sibling ``coord``
    *processes* on the DB-owning host (the documented `coord notify` /
    `coord drive-queue tick` timer pair) cannot interleave their own read and
    write, and ``_SMOKE_FANOUT_MANIFEST_LOCK`` inside it so two *threads* of
    one process (two concurrent daemon requests) settle it in memory without
    touching the filesystem at all.

    If the cross-process lock is still held after
    ``_SMOKE_FANOUT_MANIFEST_LOCK_TIMEOUT`` this proceeds **unlocked** rather
    than failing the dispatch — the same deliberate degradation
    ``coord/confirm_test.py`` and ``serve_app.post_notify`` already document
    for their own ``FileLock``s ("running anyway"). Refusing to write would
    leave the parent row with no manifest naming the legs that are already
    live, which is a strictly worse outcome than falling back to the
    pre-#3333 last-writer-wins behaviour on a lock that has been contended
    for 30 continuous seconds over a two-statement critical section.
    """
    from coord.filelock import FileLock, LockBusy  # noqa: PLC0415

    file_lock: FileLock | None = FileLock(smoke_fanout_manifest_lock_path())
    try:
        file_lock.acquire(timeout=_SMOKE_FANOUT_MANIFEST_LOCK_TIMEOUT)
    except LockBusy:
        _log.warning(
            "smoke fan-out manifest lock at %s still held after %.0fs; merging "
            "%s's manifest unlocked — a concurrent merge may be lost (#3333)",
            smoke_fanout_manifest_lock_path(),
            _SMOKE_FANOUT_MANIFEST_LOCK_TIMEOUT,
            assignment_id,
        )
        file_lock = None
    except OSError as exc:  # unwritable $COORD_DIR, exotic filesystem, ...
        _log.warning(
            "could not take the smoke fan-out manifest lock at %s (%s); "
            "merging %s's manifest unlocked (#3333)",
            smoke_fanout_manifest_lock_path(), exc, assignment_id,
        )
        file_lock = None

    try:
        return _merge_smoke_fanout_manifest_locked(
            assignment_id=assignment_id,
            new_entries=new_entries,
            total_partitions=total_partitions,
        )
    finally:
        if file_lock is not None:
            file_lock.release()


def _merge_smoke_fanout_manifest_locked(
    *,
    assignment_id: str,
    new_entries: list[tuple[str, tuple[str, ...], str | None]],
    total_partitions: int,
) -> tuple[str | None, str | None]:
    """The read-merge-write itself, run with the cross-process ``flock``
    already held by :func:`_merge_smoke_fanout_manifest_local` (#3333).

    Split out only so the lock acquisition above stays readable; it is not a
    separate entry point and must never be called without that lock.
    """
    from coord.smoke import (  # noqa: PLC0415
        TEST_STATE_BLOCKED,
        _build_fanout_running_reason,
        _parse_fanout_manifest,
        environmental_smoke_legs,
        smoke_timeout_retried_capability_sets,
    )

    with _SMOKE_FANOUT_MANIFEST_LOCK:
        conn = get_connection()
        row = sql.execute(
            conn,
            "SELECT test_state, test_reason FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        # A missing row (the parent work assignment was never persisted —
        # true of nothing in production, where `completed` always already
        # went through `record_dispatched_assignment` when the work itself
        # was dispatched, but true of plenty of unit tests that exercise
        # `_dispatch_smoke_fanout` against a bare in-memory `Assignment`)
        # is treated as "no prior manifest, nothing terminal" rather than a
        # reason to bail — `_record_test_verdict_local` below already
        # tolerates writing to a nonexistent assignment_id as a silent
        # no-op UPDATE (mirroring every other verdict writer in this
        # module), and the caller still needs a computed "running" value
        # back to mirror onto its own in-memory row either way.
        if row is None:
            current_state, current_reason = None, None
        else:
            current_state = row["test_state"] if hasattr(row, "keys") else row[0]
            current_reason = row["test_reason"] if hasattr(row, "keys") else row[1]

        if current_state in ("passed", "skipped", "failed", TEST_STATE_BLOCKED):
            # #1819: never clobber a terminal verdict already on the row — a
            # human's `coord test` override, or `finalize_smoke_fanout`
            # having already folded every leg (possibly including a
            # partition this very call just dispatched) into an aggregate.
            # Return it UNCHANGED so the caller mirrors the real current
            # state onto its own in-memory row rather than a stale
            # "running".
            return current_state, current_reason

        existing = _parse_fanout_manifest(current_reason) or []
        # Merge keyed on the (sorted) capability tag, never on leg id — a
        # given partition has exactly one live leg at a time (the atomic
        # `claim_smoke_dispatch` guarantees that), so this call's own entry
        # for a partition IS the authoritative one for that partition;
        # anything already in `existing` for a DIFFERENT partition came from
        # a sibling call and must survive the merge untouched.
        merged: dict[tuple[str, ...], tuple[str, tuple[str, ...], str | None]] = {
            tuple(sorted(caps)): (leg_id, caps, command)
            for leg_id, caps, command in existing
        }
        for leg_id, caps, command in new_entries:
            merged[tuple(sorted(caps))] = (leg_id, caps, command)
        leg_manifest = list(merged.values())

        running_reason = _build_fanout_running_reason(
            leg_manifest,
            total_partitions=total_partitions,
            prior_env_legs=environmental_smoke_legs(current_reason),
            # #4301 review: this write is the only rewrite of the parent's
            # `test_reason` between `finalize_smoke_fanout` stamping
            # `SMOKE_TIMEOUT_RETRY_MARKER` and the retried leg's own
            # eventual verdict — carry the already-retried capability-set
            # tags forward the same way `prior_env_legs` is, or the marker
            # is erased and a second low-load timeout is indistinguishable
            # from a first one.
            retried_tags=smoke_timeout_retried_capability_sets(current_reason),
        )
        _record_test_verdict_local(
            assignment_id=assignment_id,
            test_state="running",
            test_reason=running_reason,
        )
        return "running", running_reason


# ── Review-findings tracking ──────────────────────────────────────────────────

def update_assignment_review_findings(
    assignment_id: str,
    *,
    verdict: str,
    body: str,
    allow_overwrite: bool = False,
) -> bool:
    """#bounce / #905: persist a parsed `ReviewFindings` on the assignment row.

    Stored as JSON ({"verdict": ..., "body": ...}) so the future read
    path can recover both fields with one column.  Callers that only
    know the verdict (and not the body) should use
    `update_assignment_review_verdict` instead; this helper is for the
    place where notify already parsed the full findings.

    Idempotent: silently no-ops when the row doesn't exist (matches the
    other `update_assignment_*` helpers).

    **#650 clobber guard:** when the row already carries a non-empty,
    *different* ``review_findings`` blob, the write is refused unless
    *allow_overwrite* is ``True`` — a second capture for the same
    assignment (a re-run exit prompt, a stray reattach) must never silently
    stomp a good review with a degraded one.  Returns ``False`` when the
    guard refused the write, ``True`` otherwise (written, or a no-op
    because the incoming value already matches).

    **Daemon-aware (#905):** routes to ``POST /review-findings`` when a
    ``board_service`` is configured so the verdict lands on the shared DB
    rather than the thin client's empty local one.
    """
    if not assignment_id:
        return True
    svc = _board_service()
    resp = _route_write(
        svc,
        "/review-findings",
        {
            "assignment_id": assignment_id,
            "verdict": verdict,
            "body": body,
            "allow_overwrite": allow_overwrite,
        },
    )
    if resp is not None:
        return bool(resp.get("written", True))
    return _update_assignment_review_findings_local(
        assignment_id, verdict=verdict, body=body, allow_overwrite=allow_overwrite
    )


def _update_assignment_review_findings_local(
    assignment_id: str,
    *,
    verdict: str,
    body: str,
    allow_overwrite: bool = False,
) -> bool:
    """Local-DB write for :func:`update_assignment_review_findings`.

    Called directly by the daemon endpoint so it never re-routes back over HTTP.

    Returns ``True`` when the row was written (or the incoming value already
    matched what was stored — a harmless no-op retry), ``False`` when the
    #650 clobber guard refused an overwrite of pre-existing, different
    findings because *allow_overwrite* was not set.
    """
    payload = json.dumps({"verdict": verdict, "body": body})
    conn = get_connection()
    # #1036 fix review finding 4: capture the pre-write values so a retry
    # that re-persists an already-converged (verdict, body) pair — e.g.
    # issue_store._persist_review_verdict's retry loop, when an attempt's
    # UPDATE actually succeeded but the readback that follows it looked
    # mismatched — doesn't emit a second audit row for what is, from the
    # assignments table's perspective, a single transition.
    prior = sql.execute(conn,
        "SELECT review_verdict, review_findings FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    prior_findings = prior["review_findings"] if prior is not None else None
    same_verdict = prior is not None and prior["review_verdict"] == verdict
    already_recorded = same_verdict and prior_findings == payload
    row = sql.execute(conn,
        "SELECT repo_name, issue_number, machine_name FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    # ── #650 clobber guard ───────────────────────────────────────────────────
    # Refuse to replace already-captured, non-empty findings with a DIFFERENT
    # blob for the SAME verdict unless the caller explicitly confirms. A
    # single assignment_id backs exactly one review session, so a second
    # write carrying the identical verdict but different findings is — by
    # construction — a re-capture (finishing the exit process twice, a
    # stray reattach), never a legitimate new review. The real incident
    # (#650): a 5166-char review got clobbered to a 58-char placeholder this
    # way, with no way to recover the original. A write with a genuinely
    # DIFFERENT verdict (e.g. a real re-review reaching a new conclusion) is
    # always a real transition and is never guarded.
    if not allow_overwrite and prior_findings and same_verdict and not already_recorded:
        if row is not None:
            _record_audit(
                tier="business",
                category="review",
                event_type="review_findings_clobber_blocked",
                actor="worker",
                summary=(
                    f"Refused to overwrite existing review findings for "
                    f"{row['repo_name']}#{row['issue_number']} "
                    f"(assignment {assignment_id}) — #650 clobber guard"
                ),
                repo=row["repo_name"],
                issue=row["issue_number"],
                assignment_id=assignment_id,
                machine=row["machine_name"],
                details={
                    "prior_len": len(prior_findings),
                    "incoming_len": len(payload),
                },
            )
        return False
    sql.execute(conn,
        "UPDATE assignments SET review_findings=?, review_verdict=? "
        "WHERE assignment_id=?",
        (payload, verdict, assignment_id),
    )
    conn.commit()
    if row is not None and not already_recorded:
        _record_audit(
            tier="business",
            category="review",
            event_type=f"review_{verdict}",
            actor="worker",
            summary=f"Review {verdict}: {row['repo_name']}#{row['issue_number']}",
            repo=row["repo_name"],
            issue=row["issue_number"],
            assignment_id=assignment_id,
            machine=row["machine_name"],
            details={"body_len": len(body)},
        )
    return True


def delete_assignments_for_issue(
    repo_name: str,
    issue_number: int,
    *,
    types: tuple[str, ...],
    review_of_assignment_id: str | None = None,
    assignment_id: str | None = None,
) -> int:
    """Delete assignment rows of the given *types* for an issue.

    Used by the per-stage reset (``coord diagnose --reset``): wiping the
    ``type='review'`` rows makes the Review stage show no verdict (grey /
    Pending in the TUI) and removes the request-changes the merge gate keys on.
    Returns the number of rows deleted.  Runs against the canonical DB (the
    daemon executes diagnose), so no save_board is involved.

    #1180: ``review_of_assignment_id``, when given, additionally restricts
    ``type='review'`` rows to reviews of that *one* assignment (matched via
    the review's own ``review_of_assignment_id`` FK) instead of every review
    sharing ``(repo_name, issue_number)``. Needed because ``test-author``/
    ``mock-author`` assignments alias ``issue_number`` to the milestone's
    tracking issue (JIT-slice convention, #1142/#1150) — a milestone with
    slices for #1115/#1116/#1120 all sharing tracking issue #1117 has one
    ``type='review'`` row per slice, all with ``issue_number=1117``. Without
    this filter, resetting slice #1115's wedged review would delete slice
    #1116's already-approved review row outright — see
    :func:`reset_work_review_state`'s docstring for the sibling bug this
    mirrors. Other *types* are unaffected — only ``type='review'`` rows carry
    a meaningful ``review_of_assignment_id``.

    #4427: ``assignment_id``, when given, instead restricts to the ONE row
    whose own ``assignment_id`` matches — for a ``type='review'`` dispatch
    that carries no ``review_of_assignment_id`` FK at all because it never
    reviewed another assignment (a size-triage leg,
    :func:`coord.decomposition_chat.dispatch_size_triage_review`). Mutually
    exclusive with *review_of_assignment_id*; a caller that knows the exact
    row it means passes this instead of trying to match it via a FK that
    row was never given.
    """
    if not types:
        return 0
    conn = get_connection()
    placeholders = ",".join("?" for _ in types)
    params: list[object] = [repo_name, issue_number, *types]
    extra_sql = ""
    if assignment_id is not None:
        extra_sql = " AND assignment_id = ?"
        params.append(assignment_id)
    elif review_of_assignment_id is not None:
        extra_sql = " AND (type != 'review' OR review_of_assignment_id = ?)"
        params.append(review_of_assignment_id)
    cur = sql.execute(conn,
        f"DELETE FROM assignments WHERE repo_name=? AND issue_number=? "  # noqa: S608 — placeholders are literal '?'
        f"AND type IN ({placeholders})" + extra_sql,
        params,
    )
    conn.commit()
    return cur.rowcount


def count_review_rows_for_reset(
    repo_name: str,
    issue_number: int,
    *,
    review_of_assignment_id: str | None = None,
    assignment_id: str | None = None,
) -> int:
    """Count ``type='review'`` rows still matching
    :func:`delete_assignments_for_issue`'s own ``review_of_assignment_id``
    (or, #4427, ``assignment_id``) predicate (#3206) — used by ``coord
    diagnose --reset`` to VERIFY a review-row delete actually persisted
    before reporting success, rather than trusting the delete call's own
    rowcount.

    A ``DELETE`` statement's rowcount only proves the statement was issued
    and committed on its own connection; it is not proof the row is
    actually gone from the canonical board afterward (the coord-tui#49
    ``--reset`` run reported "deleted 1 review row(s)" while the row was
    still present, unchanged, on the daemon's board immediately after —
    exactly the "unconfirmed success" shape #2096 calls a defect: a
    reported outcome must come from a re-read taken AFTER the write, never
    from the write call's own return value alone). Re-querying with a fresh
    read against the same predicate is that re-read.

    #4427: ``assignment_id``, when given, counts by the row's own id
    instead — the size-triage reset shape, which has no
    ``review_of_assignment_id`` FK to re-check against (see
    :func:`delete_assignments_for_issue`'s matching #4427 note). Mutually
    exclusive with *review_of_assignment_id*.
    """
    if not review_of_assignment_id and not assignment_id:
        return 0
    conn = get_connection()
    if assignment_id:
        row = sql.execute(
            conn,
            "SELECT COUNT(*) AS c FROM assignments WHERE repo_name=? AND "
            "issue_number=? AND type='review' AND assignment_id=?",
            (repo_name, issue_number, assignment_id),
        ).fetchone()
    else:
        row = sql.execute(
            conn,
            "SELECT COUNT(*) AS c FROM assignments WHERE repo_name=? AND "
            "issue_number=? AND type='review' AND review_of_assignment_id=?",
            (repo_name, issue_number, review_of_assignment_id),
        ).fetchone()
    return int(row["c"] if hasattr(row, "keys") else row[0])


def mark_work_leg_review_pending(assignment_id: str) -> int:
    """Set ONE work leg's ``review_state`` → ``'pending'`` so the next
    review pass dispatches it (#3668). Returns rows updated (0 or 1).

    The single-row sibling of :func:`reset_work_review_state`, for ``coord
    diagnose --stage review --reset`` on the "latest review is for a
    superseded work leg" shape: only the NEWEST leg needs to become
    re-dispatchable, while the older legs keep the review verdicts the fix
    round answered. Guarded on ``review_verdict IS NULL`` so a leg that
    already has a terminal verdict is never made reviewable a second time
    (#3670 — one review per leg). Local-DB write, the same as
    :func:`reset_work_review_state`: ``coord diagnose`` reroutes the whole
    command to the daemon when ``board_service`` is configured.
    """
    if not assignment_id:
        return 0

    def _write() -> int:
        conn = get_connection()
        cur = sql.execute(
            conn,
            "UPDATE assignments SET review_state='pending' "
            "WHERE assignment_id=? AND review_verdict IS NULL",
            (assignment_id,),
        )
        updated = cur.rowcount or 0
        conn.commit()
        return updated

    return retry_on_locked(_write)


def reset_work_review_state(
    repo_name: str, issue_number: int, *, assignment_id: str | None = None
) -> int:
    """Make an issue's work re-reviewable: reset the work/plan/test-author/
    mock-author rows' ``review_state`` → 'pending' and clear
    ``review_verdict`` / ``review_posted_at``.  Returns rows updated.

    #1180: ``coord diagnose --stage review --reset`` routes here regardless
    of which type the stage's ``latest`` row happened to be. For ``work``/
    ``plan``, ``(repo_name, issue_number)`` uniquely identifies one issue's
    work chain, so blasting every matching row is safe and intentional —
    that part stays issue-scoped, not assignment-scoped.

    ``test-author``/``mock-author`` are different: every JIT-slice
    assignment for a milestone shares ``issue_number`` = the milestone's
    *tracking* issue (#1142/#1150), so a milestone with slices for
    #1115/#1116/#1120 (tracking #1117) has multiple ``test-author`` rows all
    carrying ``issue_number=1117``, distinguished only by
    ``for_issue_number``/``branch``/``assignment_id``. Blasting by
    ``issue_number`` alone would silently wipe a sibling slice's genuinely
    approved review (``review_verdict='approve'``) right along with the one
    wedged row the caller actually meant to fix. So for these two types the
    reset additionally requires ``assignment_id`` to match the *specific*
    row being diagnosed — passing ``assignment_id=None`` (the default)
    leaves ``test-author``/``mock-author`` rows untouched entirely rather
    than risk a multi-slice blast; callers that know which row they're
    resetting (``coord/diagnose.py``) must pass it.
    """
    conn = get_connection()
    if assignment_id is not None:
        cur = sql.execute(conn,
            "UPDATE assignments SET review_state='pending', review_verdict=NULL, "
            "review_posted_at=NULL "
            "WHERE repo_name=? AND issue_number=? AND ("
            "type IN ('work','plan') OR "
            "(type IN ('test-author','mock-author') AND assignment_id=?)"
            ")",
            (repo_name, issue_number, assignment_id),
        )
    else:
        cur = sql.execute(conn,
            "UPDATE assignments SET review_state='pending', review_verdict=NULL, "
            "review_posted_at=NULL "
            "WHERE repo_name=? AND issue_number=? AND type IN ('work','plan')",
            (repo_name, issue_number),
        )
    conn.commit()
    return cur.rowcount


def _test_reset_where(
    repo_name: str, issue_number: int, assignment_id: str | None
) -> tuple[str, tuple]:
    """The WHERE clause + params identifying the rows a Test-gate reset
    touches for ``(repo_name, issue_number, assignment_id)`` — shared by
    :func:`reset_work_test_state` and :func:`test_reset_candidates` (#3332)
    so the two can never answer "which rows would this touch" differently
    (#2096 "one question, one answer"). See :func:`reset_work_test_state`'s
    docstring for why ``test-author``/``mock-author`` additionally require
    *assignment_id* to match.
    """
    if assignment_id is not None:
        where = (
            "repo_name=? AND issue_number=? AND ("
            "type IN ('work','plan','epic-decompose') OR "
            "(type IN ('test-author','mock-author') AND assignment_id=?)"
            ")"
        )
        params: tuple = (repo_name, issue_number, assignment_id)
    else:
        where = "repo_name=? AND issue_number=? AND type IN ('work','plan','epic-decompose')"
        params = (repo_name, issue_number)
    return where, params


def test_reset_candidates(
    repo_name: str, issue_number: int, *, assignment_id: str | None = None
) -> list[tuple[str, str, str | None]]:
    """The rows :func:`reset_work_test_state` would touch for the same
    arguments, as ``(assignment_id, type, test_state)`` triples.

    #3332: lets a caller report WHICH rows a reset cleared instead of a bare
    count — ``coord diagnose --stage test --reset`` used to report e.g.
    "cleared Test verdict on 3 work row(s)" for a branch with 4 work-like
    rows with no way to tell which 3, or whether the 4th was a deliberate
    skip or a miss. Calling this again *after* the write (comparing which
    rows still carry a ``test_state``) is also the re-read #2096 asks for —
    the same pattern :func:`coord.diagnose._reset_review_stage` already uses
    (#3206's ``still_present`` check) rather than trusting the UPDATE's
    ``rowcount`` alone.
    """
    conn = get_connection()
    where, params = _test_reset_where(repo_name, issue_number, assignment_id)
    rows = sql.execute(
        conn,
        f"SELECT assignment_id, type, test_state FROM assignments WHERE {where} "
        "ORDER BY assignment_id",
        params,
    ).fetchall()
    result: list[tuple[str, str, str | None]] = []
    for row in rows:
        if hasattr(row, "keys"):
            result.append((row["assignment_id"], row["type"], row["test_state"]))
        else:
            result.append((row[0], row[1], row[2]))
    return result


def reset_work_test_state(
    repo_name: str,
    issue_number: int,
    *,
    assignment_id: str | None = None,
) -> int:
    """Clear a work-like row's Test-gate verdict (``test_state`` AND
    ``test_reason``, both wiped to ``NULL``) so the issue is re-testable.
    Returns rows updated.

    A caller that needs to bound its own retries of a row this clears
    (e.g. :func:`coord.board_doctor_permissions.sweep_smoke_requeue`'s
    #3810 requeue budget) must track that separately — persisting it in
    ``test_reason`` does not survive: this function wipes it on every
    call, and the Test-stage leg that follows a reset re-populates it via
    :func:`coord.notify._record_smoke_verdict`, which itself overwrites
    ``test_reason`` wholesale rather than appending to it.

    #3305: ``coord diagnose --stage test --reset`` must clear the row it
    diagnosed regardless of which ``WORK_LIKE_TYPES`` member it is — the
    Test-gate's #3305 zero-commit gate (``coord.smoke._gate_zero_commit_branch``)
    blocks ``mock-author``/``test-author``/``epic-decompose`` rows exactly
    like ``work`` rows, so a reset that only understood ``work``/``plan``
    silently did nothing for the other three (the exact incident type,
    ``epic-decompose``, included). Mirrors :func:`reset_work_review_state`'s
    #1180 split: ``work``/``plan``/``epic-decompose`` are safe to blast by
    ``issue_number`` alone (it uniquely identifies one issue's work chain for
    these types), but ``test-author``/``mock-author`` share ``issue_number``
    across sibling JIT-slice assignments for the same milestone tracking
    issue, so those two additionally require *assignment_id* to match — a
    caller that doesn't know which specific row it means (``assignment_id``
    left as ``None``) leaves them untouched rather than risk clobbering a
    sibling slice's genuine verdict.

    #3333: also releases any outstanding #3182 fan-out ``smoke_claims`` for
    every row this clears — read from the OLD ``test_reason`` (which carries
    the ``[[smoke-fanout:...]]`` manifest, see
    :func:`coord.smoke._encode_fanout_manifest`) BEFORE the ``UPDATE`` below
    wipes it. Without this, ``coord diagnose --stage test --reset``'s whole
    point — force a fresh Test-stage dispatch — would silently do nothing
    for a partition whose phantom fan-out leg died without ever reaching a
    terminal status write of its own (the one thing that otherwise releases
    a claim, via :func:`release_smoke_claim_if_row_is_smoke_leg`): the reset
    clears the row's verdict, but :func:`coord.state.claim_smoke_dispatch`
    still finds that partition claimed on the very next dispatch attempt and
    the row never actually re-dispatches — the exact "permanently stranded"
    failure mode :func:`claim_review_dispatch` was built to avoid for
    reviews. Best-effort: a manifest-parse failure here never blocks the
    reset itself.

    #3920: unconditionally also releases the #3920 single-leg claim (the
    fixed :data:`coord.smoke.SINGLE_LEG_SMOKE_PARTITION_TAG`) for every row
    this clears — a single-leg row carries no manifest to parse, so the
    fan-out loop above never touches it, and the identical "phantom leg
    died without ever self-reporting" stranding applies to it too. Cheap
    and safe even when the row never took that claim (an ordinary
    non-smoke work row, a fan-out row, a row whose leg already
    self-released): the underlying delete is idempotent.
    """
    conn = get_connection()
    where, params = _test_reset_where(repo_name, issue_number, assignment_id)

    try:
        from coord.smoke import (  # noqa: PLC0415
            SINGLE_LEG_SMOKE_PARTITION_TAG,
            _parse_fanout_manifest,
        )

        rows = sql.execute(
            conn,
            f"SELECT assignment_id, test_reason FROM assignments WHERE {where}",
            params,
        ).fetchall()
        for row in rows:
            aid = row["assignment_id"] if hasattr(row, "keys") else row[0]
            reason = row["test_reason"] if hasattr(row, "keys") else row[1]
            if not aid:
                continue
            _release_smoke_dispatch_claim_local(aid, SINGLE_LEG_SMOKE_PARTITION_TAG)
            if not reason:
                continue
            for _leg_id, caps, _cmd in _parse_fanout_manifest(reason) or []:
                _release_smoke_dispatch_claim_local(aid, "+".join(sorted(caps)))
    except Exception:  # noqa: BLE001 — best-effort; never block the reset itself
        pass

    cur = sql.execute(
        conn,
        f"UPDATE assignments SET test_state=NULL, test_reason=NULL WHERE {where}",
        params,
    )
    conn.commit()
    return cur.rowcount


def promote_advisory_with_commits(assignment_id: str) -> bool:
    """#3099: undo the #1357 false-positive ``advisory`` downgrade for one row.

    ``coord drive --accept-advisory`` already treats an ADVISORY row whose
    branch demonstrably carries commits as a good ``done`` that got
    mis-flagged (``coord.drive._decide_advisory``) — but the driver itself
    never dispatches the Test/Review/Merge stages (``coord.smoke.
    dispatch_pending_smoke`` / ``coord.review.dispatch_pending_reviews`` /
    ``coord.merge_queue`` do), and every one of those gates on
    ``status == 'done'`` alone. Left at ``status='advisory'`` forever, the
    row livelocks: the driver prints "proceeding per --accept-advisory"
    every poll and nothing downstream ever moves.

    Flips ``status`` ``'advisory'`` → ``'done'`` and, if ``review_state``
    was stamped ``'advisory'`` (``coord.reconcile``'s own #448 downgrade
    write, made specifically to keep the review-dispatch loop from picking
    up a genuinely empty branch), resets it to ``NULL`` — the same "make it
    re-eligible" value :func:`reset_work_review_state` already uses —  so
    ``dispatch_pending_reviews``'s ``review_state in (None, 'pending')``
    gate re-admits the row once a Test verdict lands.

    Scoped to a ``WHERE status='advisory'`` guard so calling this twice (or
    racing another writer that already resolved the row a different way,
    e.g. a human running ``coord retry``) is a no-op the second time rather
    than clobbering a status this call didn't itself decide. Returns
    whether a row was actually updated — callers use this to decide whether
    their in-memory mirror of the row also needs the same two fields
    updated.

    Deliberately a plain local write, not routed through the daemon HTTP
    seam like :func:`record_test_verdict` — mirrors
    :func:`reset_work_review_state`, whose only callers (``coord diagnose``
    here; ``coord.smoke.dispatch_pending_smoke`` for this function) already
    run on the coordinator host with direct DB access, never from a thin
    client.
    """
    conn = get_connection()
    cur = sql.execute(
        conn,
        "UPDATE assignments SET status='done', review_state = CASE "
        "WHEN review_state='advisory' THEN NULL ELSE review_state END "
        "WHERE assignment_id=? AND status='advisory'",
        (assignment_id,),
    )
    conn.commit()
    return cur.rowcount > 0


def clear_issue_context_by_source(
    repo_name: str, issue_number: int, source: str
) -> int:
    """Delete #603 context entries with a given *source* (e.g. 'review') for an
    issue — the targeted peer of :func:`clear_issue_context`.  Returns rows
    deleted."""
    conn = get_connection()
    cur = sql.execute(conn,
        "DELETE FROM issue_context WHERE repo_name=? AND issue_number=? AND source=?",
        (repo_name, issue_number, source),
    )
    conn.commit()
    return cur.rowcount


def resolve_issue_context_by_source(
    repo_name: str, issue_number: int, source: str, *, note: str
) -> int:
    """Mark #603 context entries with a given *source* (e.g. ``'review'``) as
    resolved — the non-destructive peer of :func:`clear_issue_context_by_source`
    (#3148).

    Routes to the daemon when ``board_service`` is set, else writes the local
    DB.  Returns the number of rows newly marked resolved.

    #3148: an ``approve`` verdict used to leave zero trace in the carry-forward
    ledger, so a re-review triggered later (e.g. by a ci-fix leg) re-read the
    same "blocking findings" entries an earlier approve had already waived and
    was mechanically forced to re-block on a worker-unfixable AC forever.
    This marks matching entries **resolved in place** rather than deleting
    them — the audit value of "this was raised and then waived, by whom and
    when" is the point; a blunt delete would lose it. Idempotent: only rows
    that are not already resolved are touched, so calling this twice (e.g. a
    duplicate report-result capture) is a no-op the second time.
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/issue-context",
        {
            "action": "resolve",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "source": source,
            "note": note,
        },
    )
    if resp is not None:
        return int(resp.get("resolved") or 0)
    return _resolve_issue_context_by_source_local(
        repo_name, issue_number, source, note=note
    )


def _resolve_issue_context_by_source_local(
    repo_name: str, issue_number: int, source: str, *, note: str
) -> int:
    conn = get_connection()
    cur = sql.execute(
        conn,
        "UPDATE issue_context SET resolved_at = ?, resolved_note = ? "
        "WHERE repo_name = ? AND issue_number = ? AND source = ? "
        "AND resolved_at IS NULL",
        (time.time(), note, repo_name, issue_number, source),
    )
    conn.commit()
    return cur.rowcount


def _parse_review_findings_blob(raw: object) -> tuple[str, str] | None:
    """Parse a stored ``review_findings`` blob into ``(verdict, body)``.

    Shared by the daemon and local reads so both hand callers the same shape.
    Accepts a JSON string (local DB column) or an already-decoded dict (daemon
    ``/board`` payload).  Returns ``None`` when empty, unparseable, or missing a
    string ``verdict``/``body``.
    """
    if not raw:
        return None
    if isinstance(raw, (str, bytes)):
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
    else:
        payload = raw
    verdict = payload.get("verdict") if isinstance(payload, dict) else None
    body = payload.get("body") if isinstance(payload, dict) else None
    if not isinstance(verdict, str) or not isinstance(body, str):
        return None
    return (verdict, body)


def load_assignment_review_findings(
    assignment_id: str,
) -> tuple[str, str] | None:
    """#bounce / #877: read back a cached `(verdict, body)` for an assignment.

    **Daemon-aware (#877):** when a ``board_service`` is configured (thin-client
    mode) the canonical ``review_findings`` live on the daemon, NOT in this
    host's local DB — which is empty/stale there.  A local-only read therefore
    silently misses daemon-captured findings, the exact #547 failure that made
    the verdict-relay backstop open a blank editor despite the body already
    being on the board.  So prefer the daemon board (``GET /board`` filtered by
    ``assignment_id``) and fall back to the local DB only when no
    ``board_service`` is set (daemon host, where the local DB IS canonical) or
    the fetch fails.

    Returns `None` when the row doesn't exist or the column is NULL
    (notify hasn't parsed this review yet) — callers fall back to
    parsing the log via local file or agent HTTP.
    """
    if not assignment_id:
        return None
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment, fetch_board_payload  # noqa: PLC0415

            # #1336 invariant 3: point lookups get point endpoints — one row
            # via GET /assignment/{id} (which also carries the FULL findings
            # body; the /board collection only serves a bounded preview).
            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                return _parse_review_findings_blob(row.get("review_findings"))
            # 404: unknown id — or a pre-#1336 daemon (unmatched route is also
            # a 404).  One compatibility pass through the collection payload.
            payload = fetch_board_payload(svc)
            for a in payload.get("assignments", []):
                if a.get("assignment_id") == assignment_id:
                    return _parse_review_findings_blob(a.get("review_findings"))
            # Daemon is canonical: assignment absent ⇒ genuinely no findings yet.
            return None
        except Exception:  # noqa: BLE001 — daemon unreachable → local fallback
            pass
    return _load_assignment_review_findings_local(assignment_id)


def load_assignment_test_reason(assignment_id: str) -> str | None:
    """#1337: the FULL ``test_reason`` for one assignment.

    The ``/board`` collection wire carries only a bounded preview of
    ``test_reason`` (coord.board_wire) — but the fail→fix briefing quotes it
    verbatim as the fix worker's brief, so briefing construction must read the
    full text.  Thin client → the daemon's single-assignment detail endpoint;
    daemon host / no service → the local DB.  Returns ``None`` when the row is
    absent, the column is NULL, or a remote read failed (callers fall back to
    the board-carried preview — degraded but never blocking, #1336
    invariant 4).
    """
    if not assignment_id:
        return None
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment  # noqa: PLC0415

            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                return row.get("test_reason")
            # 404: pre-#1336 daemon (no detail route) — its /board wire is
            # unbounded anyway, so the caller's in-memory value IS full text.
            return None
        except Exception:  # noqa: BLE001 — degraded fallback, never blocking
            return None
    try:
        conn = get_connection()
        row = sql.execute(conn,
            "SELECT test_reason FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    return row["test_reason"] if hasattr(row, "keys") else row[0]


def load_assignment_test_anchors(
    assignment_id: str,
) -> tuple[str | None, str | None, str | None]:
    """#4505: the #1479 freshness anchors — ``test_head_sha``,
    ``test_base_sha``, ``test_patch_id`` — for one assignment.

    ``coord.smoke.dispatch_pending_smoke`` refreshes a row's ``test_state``
    and ``test_reason`` from this same single-row store right before handing
    it to ``_test_verdict_is_stale`` (the #3343/#4505 race guard: a verdict
    that lands on this row while the tick's own scan is still running must
    not be judged against a snapshot taken before it existed). A terminal
    ``passed``/``skipped`` verdict always stamps these three anchors
    alongside ``test_state``/``test_reason`` in the same write
    (``_record_test_verdict_local``) — refreshing only the first two and
    leaving these three on the tick's stale board snapshot meant a FRESH
    verdict got checked for #1479 staleness against the PREVIOUS leg's SHAs,
    which `coord.merge_queue.evaluate_smoke_verdict` then read as stale
    against the branch's now-advanced live head, clearing the fresh pass and
    dispatching a redundant leg on the same, already-tested head (the
    quadraui#4003 three-leg incident).

    Same daemon-first, local-fallback routing as
    :func:`load_assignment_test_reason`. Returns ``(None, None, None)`` when
    the row is absent, every column is NULL, or a remote read failed — every
    one of those means "nothing to refresh", and callers must treat it that
    way (skip the overwrite, keep whatever anchor they already had), the
    same per-field discipline ``dispatch_pending_smoke`` already applies to
    ``test_state``/``test_reason``.
    """
    if not assignment_id:
        return (None, None, None)
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment  # noqa: PLC0415

            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                return (
                    row.get("test_head_sha"),
                    row.get("test_base_sha"),
                    row.get("test_patch_id"),
                )
            # 404: pre-#1336 daemon (no detail route) — its /board wire is
            # unbounded anyway, so the caller's in-memory value IS current.
            return (None, None, None)
        except Exception:  # noqa: BLE001 — degraded fallback, never blocking
            return (None, None, None)
    try:
        conn = get_connection()
        row = sql.execute(
            conn,
            "SELECT test_head_sha, test_base_sha, test_patch_id "
            "FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return (None, None, None)
    if row is None:
        return (None, None, None)
    if hasattr(row, "keys"):
        return (row["test_head_sha"], row["test_base_sha"], row["test_patch_id"])
    return (row[0], row[1], row[2])


def load_assignment_exit_code(assignment_id: str) -> int | None:
    """#3705: the recorded process ``exit_code`` for one assignment.

    The single-row read that lets a caller holding only an
    :class:`coord.models.Assignment` (whose projection carries no
    ``exit_code``) answer "did this worker actually run and return an error?"
    — the deciding evidence
    :func:`coord.reconcile.propagate_smoke_terminal_failure` needs to tell a
    genuine work failure from a silent #1605 death.

    Same daemon-first, local-fallback routing as
    :func:`load_assignment_test_reason`. Returns ``None`` when the row is
    absent, the column is NULL (the agent recorded no exit status), or a
    remote read failed — all three mean "no exit status I can see", which is
    itself the silent shape, so callers must treat it as absence of evidence
    rather than as a successful exit.
    """
    if not assignment_id:
        return None
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment  # noqa: PLC0415

            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                code = row.get("exit_code")
                return int(code) if code is not None else None
            return None
        except Exception:  # noqa: BLE001 — degraded fallback, never blocking
            return None
    try:
        conn = get_connection()
        row = sql.execute(conn,
            "SELECT exit_code FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    code = row["exit_code"] if hasattr(row, "keys") else row[0]
    return int(code) if code is not None else None


def load_assignment_test_state(assignment_id: str) -> str | None:
    """#2244: the current ``test_state`` for one assignment.

    The single-row read that lets `coord notify`'s smoke reap tell "the
    Test-stage worker already recorded its own verdict through `coord test`
    (#2217)" from "nothing has resolved this row yet" — without pulling the
    whole board (a `/board` read is the #2211 latency trap).

    Same daemon-first, local-fallback routing as
    :func:`load_assignment_test_reason`. Returns ``None`` when the row is
    absent, the column is NULL (no verdict yet), or a remote read failed — all
    three mean "no verdict I can see", and every caller must treat that as
    "not certified", never as a pass.
    """
    if not assignment_id:
        return None
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment  # noqa: PLC0415

            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                return row.get("test_state")
            return None
        except Exception:  # noqa: BLE001 — degraded fallback, never blocking
            return None
    try:
        conn = get_connection()
        row = sql.execute(conn,
            "SELECT test_state FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    return row["test_state"] if hasattr(row, "keys") else row[0]


def load_assignment_mode(assignment_id: str) -> str | None:
    """The current ``mode`` (``"single"``, ``"workflow"``, or — #4233 —
    ``"workflow-degraded"``) of a Work leg's row.

    Written at dispatch time by ``_record_dispatched_local`` (always
    ``"single"`` for a fresh row — see that function's #4233 comment) and
    recomputed by :func:`record_workflow_phase`/:func:`record_mode_degraded`
    as the leg's own phases are observed, via
    :func:`coord.models.derive_leg_mode`. ``None`` for a row predating the
    ``mode`` column, or an assignment id this board has never heard of;
    callers should treat that the same as ``"single"`` (every pre-#3681 leg
    ran single-agent).

    Same daemon-first, local-fallback routing as
    :func:`load_assignment_test_state`.
    """
    if not assignment_id:
        return None
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment  # noqa: PLC0415

            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                return row.get("mode")
            return None
        except Exception:  # noqa: BLE001 — degraded fallback, never blocking
            return None
    try:
        conn = get_connection()
        row = sql.execute(conn,
            "SELECT mode FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    return row["mode"] if hasattr(row, "keys") else row[0]


def record_workflow_phase(assignment_id: str, phase: PhaseRecord) -> None:
    """#4233 (part 1 of #4220): append one phase of a Work leg's own
    orchestration and recompute ``mode`` from what has actually run.

    The recording contract the #4220 orchestrator (part 2 — not implemented
    here) calls once per phase (``implement``/``review``/``fix``) it
    actually runs. Appends *phase* to the row's ``phases`` list and rewrites
    ``mode`` via :func:`coord.models.derive_leg_mode` against the UPDATED
    list — so the first recorded ``PHASE_TYPE_REVIEW`` phase is what flips a
    row from ``"single"`` to ``"workflow"``, never the dispatch-time label.
    A no-op when *assignment_id* is falsy or names no row.

    **Local-DB write only** — same limitation as :func:`reserve_merge_slot`:
    the #4220 orchestrator is the first caller, and it does not exist yet,
    so there is no production call site to route through the daemon today.
    Warns (or raises in strict mode) on a thin client via
    :func:`_thin_client_local_board_guard`, same as every other
    local-DB-only writer in this module.
    """
    if not assignment_id:
        return
    _thin_client_local_board_guard("record_workflow_phase")
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT phases_json, mode_degraded_reason FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return
    existing_raw = row["phases_json"] if hasattr(row, "keys") else row[0]
    degraded_reason = row["mode_degraded_reason"] if hasattr(row, "keys") else row[1]
    try:
        existing = json.loads(existing_raw) if existing_raw else []
    except (json.JSONDecodeError, TypeError):
        existing = []
    if not isinstance(existing, list):
        existing = []
    existing.append(phase.to_dict())
    new_mode = derive_leg_mode(
        [PhaseRecord.from_dict(p) for p in existing if isinstance(p, dict)],
        degraded_reason,
    )
    sql.execute(conn,
        "UPDATE assignments SET phases_json=?, mode=? WHERE assignment_id=?",
        (json.dumps(existing), new_mode, assignment_id),
    )
    conn.commit()


def record_mode_degraded(assignment_id: str, reason: str) -> None:
    """#4233: record that a workflow-mode Work leg's phase dispatch fell
    back, so ``mode`` reads ``"workflow-degraded"`` instead of silently
    ``"single"`` — unless a ``PHASE_TYPE_REVIEW`` phase is ALSO recorded for
    this row, in which case :func:`coord.models.derive_leg_mode` still
    prefers ``"workflow"`` (a review turn genuinely ran despite the earlier
    fallback). A no-op when *assignment_id*/*reason* is falsy or names no
    row.

    **Local-DB write only** — see :func:`record_workflow_phase`'s docstring;
    the same limitation and the same #4220-orchestrator caller applies here.
    """
    if not assignment_id or not reason:
        return
    _thin_client_local_board_guard("record_mode_degraded")
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT phases_json FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return
    existing_raw = row["phases_json"] if hasattr(row, "keys") else row[0]
    try:
        existing = json.loads(existing_raw) if existing_raw else []
    except (json.JSONDecodeError, TypeError):
        existing = []
    if not isinstance(existing, list):
        existing = []
    new_mode = derive_leg_mode(
        [PhaseRecord.from_dict(p) for p in existing if isinstance(p, dict)],
        reason,
    )
    sql.execute(conn,
        "UPDATE assignments SET mode_degraded_reason=?, mode=? WHERE assignment_id=?",
        (reason, new_mode, assignment_id),
    )
    conn.commit()


def load_assignment_phases(assignment_id: str) -> list[PhaseRecord]:
    """#4233: the phase records recorded so far for one assignment, in the
    order :func:`record_workflow_phase` appended them.

    ``[]`` for a row predating the ``phases_json`` column, an assignment id
    this board has never heard of, or every ordinary single-agent leg that
    never recorded one.

    **Local-DB read only** — see :func:`record_workflow_phase`'s docstring.
    """
    if not assignment_id:
        return []
    _thin_client_local_board_guard("load_assignment_phases")
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT phases_json FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return []
    raw = row["phases_json"] if hasattr(row, "keys") else row[0]
    try:
        items = json.loads(raw) if raw else []
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    return [PhaseRecord.from_dict(p) for p in items if isinstance(p, dict)]


def load_assignment_test_confirmation(assignment_id: str) -> str | None:
    """#3357: the current ``test_confirmation`` provenance for one assignment.

    One of ``coord.confirm_test.TEST_CONFIRMATION_VALUES`` (``"confirmed"`` /
    ``"unconfirmed"`` / ``"refuted"`` / ``"baseline_red"``), or ``None`` when
    no #2464 confirmation question was ever asked about the row's current
    ``test_state`` — a headless smoke failure, a mute-leg park, a row
    predating this column, or a remote read that failed. Same daemon-first,
    local-fallback routing as :func:`load_assignment_test_state`.
    """
    if not assignment_id:
        return None
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment  # noqa: PLC0415

            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                return row.get("test_confirmation")
            return None
        except Exception:  # noqa: BLE001 — degraded fallback, never blocking
            return None
    try:
        conn = get_connection()
        row = sql.execute(conn,
            "SELECT test_confirmation FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    return row["test_confirmation"] if hasattr(row, "keys") else row[0]


def load_assignment_review_verdict(assignment_id: str) -> tuple[str | None, str | None]:
    """#2579: the parent WORK row's own ``(review_state, review_verdict)``.

    ``record_work_review_verdict`` stamps a completed review's verdict
    directly onto the *parent* work row (not just the ``type="review"`` child
    assignment) the moment the pipeline decides to advance — so this single-
    row read is enough to tell "this work row's review already reached a
    terminal, approved verdict" without walking the whole board the way
    ``coord/review.py``'s #1565 dispatch-side backstop does (that one lacks a
    single ``assignment_id`` to key off and has to scan for the linked review
    row instead).

    Used by ``coord notify``'s #2464 confirmation reap
    (:func:`coord.notify._confirmed_pass_verdict`) to detect the #2528/#2579
    race: an out-of-band re-run refuting a pass claim *after* that same work
    row's review already approved it. Same daemon-first, local-fallback
    routing as :func:`load_assignment_test_state`. Returns ``(None, None)``
    when the row is absent, both columns are NULL, or a remote read failed —
    every one of those means "no terminal verdict I can see", and callers
    must treat that the same as "no review yet", never as an approval.
    """
    if not assignment_id:
        return (None, None)
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment  # noqa: PLC0415

            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                return (row.get("review_state"), row.get("review_verdict"))
            return (None, None)
        except Exception:  # noqa: BLE001 — degraded fallback, never blocking
            return (None, None)
    try:
        conn = get_connection()
        row = sql.execute(conn,
            "SELECT review_state, review_verdict FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return (None, None)
    if row is None:
        return (None, None)
    if hasattr(row, "keys"):
        return (row["review_state"], row["review_verdict"])
    return (row[0], row[1])


def _load_assignment_review_findings_local(
    assignment_id: str,
) -> tuple[str, str] | None:
    """Local-DB read for :func:`load_assignment_review_findings` — used on the
    daemon host (local DB is canonical) or as the offline fallback."""
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT review_findings FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return None
    raw = row["review_findings"] if hasattr(row, "keys") else row[0]
    return _parse_review_findings_blob(raw)


def update_assignment_smoke_tests(
    assignment_id: str, smoke_tests: list[str],
) -> None:
    """#252: persist the worker's parsed SMOKE_TESTS list on the row — routes
    to the daemon when ``board_service`` is set (#749), else writes locally.

    Previously unrouted: on a thin client this silently wrote to a local DB
    that isn't the canonical one, so `coord notify` / `coord approve-plan`
    never actually recorded the SMOKE_TESTS block and the TUI never saw it.
    """
    if not assignment_id:
        return
    svc = _board_service()
    resp = _route_assignment_patch(
        svc, assignment_id, {"smoke_tests": smoke_tests},
        rpc_endpoint="/assignment-usage",
    )
    if resp is not None:
        return
    _update_assignment_smoke_tests_local(assignment_id, smoke_tests)


def _update_assignment_smoke_tests_local(
    assignment_id: str, smoke_tests: list[str],
) -> None:
    """#252: persist the worker's parsed SMOKE_TESTS list on the row.

    ``smoke_tests=[]`` (the explicit "no tests — change is internal"
    form) is stored as the JSON literal ``"[]"`` so the TUI can
    distinguish it from "no block emitted" (NULL).  Silently no-ops
    when the row doesn't exist — callers don't have to coordinate.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET smoke_tests=? WHERE assignment_id=?",
        (json.dumps(smoke_tests), assignment_id),
    )
    conn.commit()


def update_assignment_completion_summary(
    assignment_id: str, summary: str,
) -> None:
    """#874: persist the worker's ### Summary prose on the assignment row.

    Routes to the daemon via ``/assignment-usage`` when a ``board_service``
    is set, so the field lands on the shared DB.  Falls back to a local
    write.  Best-effort — callers catch exceptions; this helper does not
    raise on a missing row.
    """
    if not assignment_id or not summary:
        return
    svc = _board_service()
    resp = _route_assignment_patch(
        svc, assignment_id, {"completion_summary": summary},
        rpc_endpoint="/assignment-usage",
    )
    if resp is not None:
        return
    _update_assignment_completion_summary_local(assignment_id, summary)


def _update_assignment_completion_summary_local(
    assignment_id: str, summary: str,
) -> None:
    """Local-DB write for :func:`update_assignment_completion_summary`.

    Called directly by the daemon endpoint so it never re-routes back over HTTP.
    """
    if not assignment_id or not summary:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET completion_summary=? WHERE assignment_id=?",
        (summary, assignment_id),
    )
    conn.commit()


def update_assignment_claude_session_id(
    assignment_id: str, claude_session_id: str
) -> None:
    """#315: persist the worker's claude session ID on the assignment row.

    Called by ``coord notify`` once the agent reports the worker's completed
    session ID from its ``system.init`` event.  Best-effort: silently does
    nothing when the row doesn't exist or the ID is empty.  COALESCE-based
    UPDATE so the first writer wins (two concurrent notifies can't clobber
    a valid value with NULL).

    **Daemon-aware (#906):** routes to ``POST /assignment-session-id`` when a
    ``board_service`` is configured so the session ID lands on the shared DB.
    Fails-OPEN on HTTP error — a missed session-ID just means the next
    ``chat-continue`` will fall back to fetching it from the agent's
    ``/status`` endpoint (the #315 fallback already handles this).
    """
    if not assignment_id or not claude_session_id:
        return
    svc = _board_service()
    try:
        resp = _route_assignment_patch(
            svc,
            assignment_id,
            {"claude_session_id": claude_session_id},
            rpc_endpoint="/assignment-session-id",
        )
    except Exception as _e:  # noqa: BLE001
        import httpx as _httpx  # noqa: PLC0415
        if isinstance(_e, _httpx.HTTPError):
            _log.warning(
                "#906: update_assignment_claude_session_id: daemon write failed "
                "(deploy-lag?), falling back to local: %s", _e
            )
            resp = None
        else:
            raise
    if resp is not None:
        return
    _update_assignment_claude_session_id_local(assignment_id, claude_session_id)


def _update_assignment_claude_session_id_local(
    assignment_id: str, claude_session_id: str
) -> None:
    """Local-DB write for :func:`update_assignment_claude_session_id`.

    Called directly by the daemon endpoint so it never re-routes back over HTTP.
    """
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET claude_session_id=? WHERE assignment_id=? "
        "AND claude_session_id IS NULL",
        (claude_session_id, assignment_id),
    )
    conn.commit()


# #3314/#3931: the terminal statuses `_mark_notified_local` ever writes to
# `assignments.status` — kept as one literal tuple so
# `list_assignments_missing_claude_session_id`'s WHERE clause can't silently
# drift from what a completed/failed/advisory/refused-*/needs_decomposition
# row actually looks like on this table. `_mark_notified_local` folds
# EVENT_FAILURE *and* entry_status=='cancelled' (see `coord.notify.
# detect_transitions`) into the same `status='failed'` write, so 'cancelled'
# is deliberately not a separate member here — no row is ever persisted
# with that literal status.
_TERMINAL_ASSIGNMENT_STATUSES = (
    "done", "failed", "advisory", "refused_policy", "refused_premise",
    "needs_decomposition",
)


def list_assignments_missing_claude_session_id(
    *, max_age_seconds: float, now: float | None = None,
) -> list[dict]:
    """#3314: candidates for a claude_session_id re-poll — terminal rows that
    still have no session id, bounded to a recent window.

    ``coord.notify._capture_claude_session_id`` gets exactly one look at an
    assignment's agent-status entry (the poll that first observes its
    terminal transition); once that transition is posted, the assignment
    never surfaces again in ``detect_transitions``, so a session id the
    agent hadn't finished capturing *yet* at that exact instant was silently
    dropped and never retried. This is the query
    ``coord.notify.retry_pending_claude_session_id_captures`` sweeps each
    pass to give those rows another look — see that function's docstring for
    the retry itself.

    *max_age_seconds* bounds the sweep to recently-finished rows: the
    agent's own live ``/status`` response only reports a session id for an
    assignment it still remembers, so retrying rows from long ago costs a
    real HTTP round-trip per candidate machine for something structurally
    unrecoverable — the same reasoning ``count_purgeable``'s ``older_than_secs``
    window uses, applied here to bound retry cost rather than storage.

    Local-DB only, like :func:`_update_assignment_claude_session_id_local` —
    ``coord notify``'s callers (the CLI reroute, the daemon's own drain tick)
    always run this against the canonical DB directly (#1493's
    ``COORD_NOTIFY_ON_DAEMON``), so there is no ``board_service`` indirection
    to route through here.
    """
    conn = get_connection()
    cutoff = (now if now is not None else time.time()) - max_age_seconds
    placeholders = ", ".join("?" for _ in _TERMINAL_ASSIGNMENT_STATUSES)
    rows = sql.execute(
        conn,
        "SELECT assignment_id, machine_name FROM assignments "
        f"WHERE status IN ({placeholders}) "
        "AND (claude_session_id IS NULL OR claude_session_id = '') "
        "AND finished_at IS NOT NULL AND finished_at >= ?",
        (*_TERMINAL_ASSIGNMENT_STATUSES, cutoff),
    ).fetchall()
    return [
        {"assignment_id": row["assignment_id"], "machine_name": row["machine_name"]}
        for row in rows
    ]


def update_assignment_cost(assignment_id: str, cost_usd: float) -> None:
    """#208/#665: record the worker's final cost — routes to the daemon when set.

    Idempotent: UPDATE fires only when cost_usd is NULL or the stored value
    is lower (first-writer-wins / monotone).  Silently does nothing when the
    row doesn't exist — callers shouldn't have to coordinate.

    #3158: also stamps ``cost_capture_state='captured'`` in the SAME UPDATE
    — a real, positive cost is definitionally "captured", and doing it here
    (rather than as a separate write from each of this function's many call
    sites) means every caller gets the tri-state column right for free, with
    no chance of the two columns drifting apart.
    """
    if not assignment_id:
        return
    svc = _board_service()
    resp = _route_assignment_patch(
        svc, assignment_id, {"cost_usd": cost_usd},
        rpc_endpoint="/assignment-usage",
    )
    if resp is not None:
        return
    _update_assignment_cost_local(assignment_id, cost_usd)


def _update_assignment_cost_local(assignment_id: str, cost_usd: float) -> None:
    """Write cost_usd directly to the local DB.  Called by the daemon endpoint."""
    if not assignment_id:
        return
    conn = get_connection()

    # #2597: this write previously had no lock-contention protection at
    # all, so a momentary collision with a concurrent writer (the daemon's
    # own tick, another `coord merge`/`coord notify`) raised straight out to
    # `coord.notify._capture_cost`, which logs and swallows it — silently
    # understating per-assignment spend rather than losing the write to a
    # collision that a short retry would have ridden out.
    def _write() -> None:
        sql.execute(conn,
            "UPDATE assignments SET cost_usd=?, cost_capture_state='captured' "
            "WHERE assignment_id=? AND (cost_usd IS NULL OR cost_usd < ?)",
            (cost_usd, assignment_id, cost_usd),
        )
        conn.commit()

    retry_on_locked(_write)


def mark_cost_unmeasured(assignment_id: str) -> None:
    """#3158: record that a terminal assignment's log has been fully
    re-parsed and genuinely carries no cost data — routes to the daemon
    when set, exactly like :func:`update_assignment_cost`.

    This is the OTHER half of the tri-state: "un-measured" (this) versus
    "uncaptured" (``cost_usd`` and ``cost_capture_state`` both still NULL —
    nobody has looked yet). Never overwrites a real captured cost or an
    already-recorded state — see :func:`_mark_cost_unmeasured_local`'s
    guard. Silently does nothing when the row doesn't exist.
    """
    if not assignment_id:
        return
    svc = _board_service()
    resp = _route_assignment_patch(
        svc, assignment_id, {"cost_capture_state": "unmeasured"},
        rpc_endpoint="/assignment-usage",
    )
    if resp is not None:
        return
    _mark_cost_unmeasured_local(assignment_id)


def _mark_cost_unmeasured_local(assignment_id: str) -> None:
    """Write ``cost_capture_state='unmeasured'`` directly to the local DB.

    Called by the daemon endpoint. Guarded to only fire when ``cost_usd IS
    NULL OR cost_usd = 0`` (never downgrade a real, positive captured cost)
    and ``cost_capture_state IS NULL`` (never clobber an already-recorded
    state, 'captured' or otherwise) — a caller that already parsed a
    positive cost calls :func:`update_assignment_cost` instead, never both.

    The ``cost_usd = 0`` half of the guard matters for legacy rows that
    predate the ``cost > 0`` write guard (#1763) and have a literal stored
    zero rather than NULL: the candidate queries
    (:func:`load_review_assignments_missing_cost`,
    :func:`load_terminal_assignments_missing_cost`) treat ``cost_usd = 0``
    the same as NULL, so without this half the UPDATE below would silently
    affect 0 rows for such a row, ``cost_capture_state`` would never get
    set, and it would be re-selected and re-fetched forever — the exact
    trap the tri-state exists to close (#3158).
    """
    if not assignment_id:
        return
    conn = get_connection()

    def _write() -> None:
        sql.execute(conn,
            "UPDATE assignments SET cost_capture_state='unmeasured' "
            "WHERE assignment_id=? AND (cost_usd IS NULL OR cost_usd = 0) "
            "AND cost_capture_state IS NULL",
            (assignment_id,),
        )
        conn.commit()

    retry_on_locked(_write)


def update_assignment_branch(assignment_id: str, branch: str) -> None:
    """#611: backfill the branch on an assignment row that is missing it.

    A remote interactive work session can finish ``status=done`` with
    ``branch=None`` even though it pushed ``issue-{N}-*`` to origin — the TUI
    then greys Start review/test/merge because the gate requires a done work
    assignment WITH a non-empty branch.  Idempotent: only sets ``branch`` when
    it is currently NULL or empty, so a reconcile sweep can run repeatedly and
    never clobber a real value.  Silently no-ops when the row doesn't exist —
    matches the other ``update_assignment_*`` helpers.
    """
    if not assignment_id or not branch:
        return
    conn = get_connection()
    cur = sql.execute(conn,
        "UPDATE assignments SET branch=? WHERE assignment_id=? "
        "AND (branch IS NULL OR branch = '')",
        (branch, assignment_id),
    )
    conn.commit()
    if cur.rowcount > 0:
        row = sql.execute(conn,
            "SELECT repo_name, issue_number, machine_name FROM assignments WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        _record_audit(
            tier="business",
            category="dispatch",
            event_type="branch_set",
            actor="coordinator",
            summary=f"Backfilled branch {branch!r}"
            + (f" for {row['repo_name']}#{row['issue_number']}" if row is not None else ""),
            repo=row["repo_name"] if row is not None else None,
            issue=row["issue_number"] if row is not None else None,
            assignment_id=assignment_id,
            machine=row["machine_name"] if row is not None else None,
            details={"branch": branch},
        )


def mark_assignment_merged(assignment_id: str) -> None:
    """#609: flip a done work assignment to ``status='merged'``.

    Work merged out-of-band (a direct GitHub merge, or a merge_queue row that
    drained without flipping the board) is otherwise never recorded as merged,
    so the TUI shows a grey merge box forever.  Idempotent: only transitions a
    row whose status is currently ``'done'`` (so a second call, or a row that
    failed/was re-dispatched, is left alone).  Silently no-ops when the row
    doesn't exist.
    """
    if not assignment_id:
        return
    conn = get_connection()
    cur = sql.execute(conn,
        "UPDATE assignments SET status='merged' WHERE assignment_id=? "
        "AND status='done'",
        (assignment_id,),
    )
    conn.commit()
    if cur.rowcount > 0:
        row = sql.execute(conn,
            "SELECT repo_name, issue_number, machine_name, pr_url FROM assignments "
            "WHERE assignment_id=?",
            (assignment_id,),
        ).fetchone()
        # #3071: `coord journal`'s merge entries have nowhere else to learn a
        # PR URL from — `audit_log.details` is the only thing that fold reads
        # — so the board's own `assignments.pr_url` (populated well before
        # this flip, by whatever set it: a worker's PR, a whole-board upsert
        # from `merge_queue`) is threaded through here rather than left for
        # the journal to invent a join. Absent on a row merged out-of-band
        # with no PR ever recorded on it; that degrades to a null `artifact`,
        # never a raise.
        pr_url = row["pr_url"] if row is not None else None
        _record_audit(
            tier="business",
            category="merge",
            event_type="merged",
            actor="coordinator",
            summary=f"Merged: {row['repo_name']}#{row['issue_number']}"
            if row is not None else f"Merged: {assignment_id}",
            repo=row["repo_name"] if row is not None else None,
            issue=row["issue_number"] if row is not None else None,
            assignment_id=assignment_id,
            machine=row["machine_name"] if row is not None else None,
            details={"pr_url": pr_url} if pr_url else None,
        )


def mark_work_review_settled(assignment_id: str) -> None:
    """#951: clear a lingering ``review_state='pending'`` ghost on a work row
    whose issue is already terminal (closed or PR merged).

    ``mark_assignment_merged`` (#609) flips a done work row's ``status`` to
    ``'merged'`` but never touches ``review_state``.  Every finished work
    assignment defaults to ``review_state='pending'`` (set unconditionally so
    the review-dispatch loop can pick it up), so that ghost survives the
    status flip and the row keeps surfacing as "[awaiting review]" in
    ``coord status`` / the TUI forever — the display tag is keyed on
    ``review_state`` independent of ``status``. Sweep (e) (#894) already
    settles this ghost for sibling ``review``/``smoke``/``conflict-fix`` rows
    via :func:`mark_sibling_review_done`; this is the ``type='work'`` mirror,
    which fell between both sweeps (#951).

    Idempotent: only transitions rows that still carry
    ``review_state='pending'``.  Silently no-ops when the row doesn't exist.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET review_state='done' WHERE assignment_id=? "
        "AND type='work' AND review_state='pending'",
        (assignment_id,),
    )
    conn.commit()


def record_work_review_verdict(assignment_id: str, verdict: str) -> None:
    """#1565: stamp a completed review's verdict directly on the PARENT work
    row, immediately, as a single scoped UPDATE.

    ``auto_loop.process_review_completion`` has always recorded the parsed
    verdict on the *review* assignment (``review.review_verdict``) and left
    the parent work row's own ``review_verdict`` NULL forever — nothing ever
    wrote it. That gap meant #1180's wedged-review repair (which treats
    ``review_verdict IS NOT NULL`` as "a real review already happened, leave
    it alone") could never actually trust the work row's own column and had
    to fall back to a fragile same-branch lookup among ``type='review'``
    rows.  It also meant persisting the verdict onto the parent depended
    entirely on a *later*, whole-board ``save_board()`` call reaching the DB
    before anything else raced it — exactly the staleness window #1451/#1482
    (and now the ``review_state`` CAS above) exist to close.

    Called from ``_advance_pipeline`` the moment the pipeline decides to
    advance (approve / approve-with-nits), so the parent's terminal state is
    durable independent of whether/when the caller's own ``write_board()``
    lands.  Idempotent and narrow: only touches :data:`coord.models.
    WORK_LIKE_TYPES` rows, and always writes the winning terminal verdict
    (there is nothing to preserve — a work row's ``review_verdict`` is only
    ever set here).
    """
    if not assignment_id:
        return
    conn = get_connection()
    placeholders = ",".join("?" for _ in WORK_LIKE_TYPES)
    sql.execute(conn,
        "UPDATE assignments SET review_state='done', review_verdict=? "
        f"WHERE assignment_id=? AND type IN ({placeholders})",
        (verdict, assignment_id, *WORK_LIKE_TYPES),
    )
    conn.commit()


def repoint_review_of_assignment_id(review_assignment_id: str, new_parent_id: str) -> None:
    """Re-parent a ``type='review'`` row onto a different work row.

    A SCOPED re-review's ``review_of_assignment_id`` is set, at dispatch
    time, to the claim key the #3310 chain reuses (an OLDER round on the
    same issue) rather than the fix round it actually reviewed — see
    :func:`coord.review.dispatch_scoped_review` and
    :func:`coord.review.newest_done_work_leg`'s docstrings. Once
    :func:`coord.auto_loop.propagate_review_verdict` detects that mismatch
    it calls this to correct the durable row too, not just the in-memory
    board object — so a later ``read_board()`` (a fresh ``coord drive``
    poll, ``drive_state.project``'s review match, a daemon restart) sees
    the same corrected parent the in-memory write already applied.

    Idempotent and narrow: only touches ``type='review'`` rows, and is a
    no-op when either id is empty.

    **Ordering matters to the caller.**
    :func:`release_review_claim_if_row_is_review` releases the #3310
    review-dispatch claim by reading ``review_of_assignment_id`` straight
    back off this same row — so every current caller of this function runs
    it only AFTER that release has already happened (both go through the
    review's own terminal-status write first). Call this before that
    release ever runs and the claim leaks permanently on the OLD anchor —
    the coord-tui#49 "lost the atomic dispatch-claim race" wedge.
    """
    if not review_assignment_id or not new_parent_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET review_of_assignment_id=? "
        "WHERE assignment_id=? AND type='review'",
        (new_parent_id, review_assignment_id),
    )
    conn.commit()


def reset_wedged_test_author_review(assignment_id: str) -> None:
    """#1180: un-wedge a ``test-author``/``mock-author`` row whose
    ``review_state`` was stamped ``'done'`` by a ``work_is_terminal``
    false-positive but never actually went through a real ``type='review'``
    assignment.

    Before #1150, ``work_is_terminal``/``pr_is_merged`` asked "has this issue
    *ever* had a merged PR" instead of "is *this specific commit/branch*
    merged". Test-author assignments carry ``issue_number`` = the milestone's
    tracking issue (the JIT-slice aliasing convention, #1142/#1150), so any
    tracking issue with *any* historical merged PR could false-positive
    ``work_is_terminal`` for an unrelated, still-open slice sharing that issue
    number — :func:`coord.review.dispatch_pending_reviews` stamped
    ``review_state='done'`` and returned without ever dispatching a review.
    #1150 fixed the check going forward (branch/commit-scoped) but did not
    repair rows it had already corrupted: a row stuck at
    ``review_state='done'`` with no verdict and no ``type='review'``
    assignment ever run against its branch is invisible to
    ``dispatch_pending_reviews`` (only ``review_state in (None, 'pending')``
    is eligible) *and* to the merge gate (which requires a real approved
    ``type='review'`` row) — a permanent deadlock between the two
    subsystems.

    Idempotent: only transitions rows of these types that still carry
    ``review_state='done'`` and ``review_verdict IS NULL``.  Silently no-ops
    when the row doesn't exist or has already been repaired/reviewed.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET review_state='pending' WHERE assignment_id=? "
        "AND type IN ('test-author','mock-author') "
        "AND review_state='done' AND review_verdict IS NULL",
        (assignment_id,),
    )
    conn.commit()


def mark_sibling_review_done(assignment_id: str) -> None:
    """#894: clear the review_state='pending' ghost on a done sibling row.

    When a merged+closed issue has a lingering review/smoke/conflict-fix
    assignment that completed (status='done') but whose review_state was left
    at 'pending' by the interactive-completion path (issue_store sets
    review_state='pending' so reconcile picks it up like a claude -p worker),
    flip review_state → 'done' so it no longer surfaces as "awaiting review".

    Idempotent: only transitions rows that still carry review_state='pending'
    and status='done'.  Silently no-ops for other states.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET review_state='done' WHERE assignment_id=? "
        "AND type IN ('review','smoke','conflict-fix') "
        "AND status='done' AND review_state='pending'",
        (assignment_id,),
    )
    conn.commit()


def mark_advisory_settled(assignment_id: str) -> None:
    """#894: flip an advisory row to 'merged' when its issue is terminal.

    Advisory assignments (status='advisory') for a merged+closed issue are
    never touched by the existing #609 sweep (which only looks at
    status='done' work rows), so they linger in the board's advisory view
    forever.  This settles them by flipping status → 'merged', consistent with
    how a done work row is settled by mark_assignment_merged.

    Idempotent: only transitions rows still carrying status='advisory'.
    Silently no-ops when the row doesn't exist or is already settled.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET status='merged' WHERE assignment_id=? "
        "AND status='advisory'",
        (assignment_id,),
    )
    conn.commit()


def mark_refused_policy_settled(assignment_id: str) -> None:
    """#2234: flip a refused_policy row to 'merged' when its issue is terminal.

    Same shape as `mark_advisory_settled` above, for the same reason: a
    `refused_policy` row (a worker's 0-commit clean exit citing a standing
    repo-rule prohibition — `coord.agent.REFUSED_POLICY`) is never touched
    by the #609 sweep (which only looks at status='done' work rows), so it
    would otherwise linger on the board forever even after a human does the
    coordinator-side work and the issue closes.

    Idempotent: only transitions rows still carrying status='refused_policy'.
    Silently no-ops when the row doesn't exist or is already settled.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET status='merged' WHERE assignment_id=? "
        "AND status='refused_policy'",
        (assignment_id,),
    )
    conn.commit()


def mark_refused_premise_settled(assignment_id: str) -> None:
    """#3164: flip a refused_premise row to 'merged' when its issue is terminal.

    Same shape as `mark_refused_policy_settled` above, for the same reason: a
    `refused_premise` row (a worker's 0-commit clean exit reporting an
    investigated, refuted issue premise — `coord.agent.REFUSED_PREMISE`) is
    never touched by the #609 sweep (which only looks at status='done' work
    rows), so it would otherwise linger on the board forever even after the
    issue is re-scoped/closed and lands.

    Idempotent: only transitions rows still carrying status='refused_premise'.
    Silently no-ops when the row doesn't exist or is already settled.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET status='merged' WHERE assignment_id=? "
        "AND status='refused_premise'",
        (assignment_id,),
    )
    conn.commit()


def mark_needs_decomposition_settled(assignment_id: str) -> None:
    """#3931: flip a needs_decomposition row to 'merged' when its issue is
    terminal.

    Same shape as `mark_refused_premise_settled` above, for the same
    reason: a `needs_decomposition` row (a worker's 0-commit clean exit
    concluding the issue needs epic decomposition — `coord.agent.
    NEEDS_DECOMPOSITION`) is never touched by the #609 sweep (which only
    looks at status='done' work rows), so it would otherwise linger on the
    board forever even after the issue is decomposed/closed and lands.

    Idempotent: only transitions rows still carrying status=
    'needs_decomposition'. Silently no-ops when the row doesn't exist or is
    already settled.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET status='merged' WHERE assignment_id=? "
        "AND status='needs_decomposition'",
        (assignment_id,),
    )
    conn.commit()


def update_assignment_tokens(
    assignment_id: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    num_turns: int = 0,
) -> None:
    """#546/#665/#2786: record token counts (+ turns) — routes to the daemon when set.

    Only writes when at least one token count or ``num_turns`` is non-zero
    (interactive/Max sessions produce no per-token data and should not
    overwrite 0 with 0). Idempotent: the UPDATE only fires when the row's
    ``input_tokens`` is still 0 (first writer wins). Silently swallows
    ``OperationalError`` so pre-migration databases (tests, older installs
    that haven't restarted the coordinator yet) never crash the notify path.

    ``num_turns`` (#2786) rides the same write as the four token counts —
    it comes off the same final `result` event (``WorkerSummary.num_turns``,
    coord/worker_events.py) — rather than a separate column update, so it
    can't drift out of sync with them.
    """
    if not assignment_id:
        return
    total = input_tokens + output_tokens + cache_creation_tokens + cache_read_tokens
    if total <= 0 and num_turns <= 0:
        return
    svc = _board_service()
    resp = _route_assignment_patch(
        svc,
        assignment_id,
        {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_tokens": cache_creation_tokens,
            "cache_read_tokens": cache_read_tokens,
            "num_turns": num_turns,
        },
        rpc_endpoint="/assignment-usage",
    )
    if resp is not None:
        return
    _update_assignment_tokens_local(
        assignment_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cache_read_tokens=cache_read_tokens,
        num_turns=num_turns,
    )


def _update_assignment_tokens_local(
    assignment_id: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    num_turns: int = 0,
) -> None:
    """Write token counts (+ turns) directly to the local DB.  Called by the daemon endpoint."""
    if not assignment_id:
        return
    total = input_tokens + output_tokens + cache_creation_tokens + cache_read_tokens
    if total <= 0 and num_turns <= 0:
        return
    conn = get_connection()

    def _write() -> None:
        sql.execute(conn,
            "UPDATE assignments SET "
            "input_tokens=?, output_tokens=?, "
            "cache_creation_tokens=?, cache_read_tokens=?, num_turns=? "
            "WHERE assignment_id=? "
            "AND (input_tokens IS NULL OR input_tokens = 0)",
            (
                input_tokens, output_tokens,
                cache_creation_tokens, cache_read_tokens, num_turns,
                assignment_id,
            ),
        )
        conn.commit()

    try:
        # #2597: retry momentary lock contention (same rationale as
        # `_update_assignment_cost_local` above) before falling through to
        # this function's existing best-effort swallow, which stays in
        # place for the case that guard was originally written for — a
        # genuinely missing column on a pre-migration DB or test fixture —
        # and now also covers a lock that outlasts the retry budget.
        retry_on_locked(_write)
    except sql.driver_errors():  # #2784: was sqlite3.OperationalError only
        # #2983 audit: safe to swallow without a rollback here, unlike the
        # sibling handlers below — `retry_on_locked` guarantees it has not
        # left an aborted transaction behind when it returns OR raises (see
        # its "Transaction recovery" docstring section), so every handler
        # whose `try` body is a `retry_on_locked(...)` call inherits the fix
        # for free. Adding a second rollback here would be redundant, not
        # safer.
        pass


def update_assignment_stop_reason(assignment_id: str, stop_reason: str) -> None:
    """#2316: record the worker's terminal ``stop_reason`` — routes to the
    daemon when set.

    Persisted for EVERY terminal work-like assignment (not just failed
    ones) so ``coord gates``/``coord status``/the dashboard have something
    to read — before this column existed, a truncated worker's ``/status``
    already carried ``stop_reason`` but the coordinator dropped it on
    receipt (see ``coord.agent.AgentServer.list_assignments``, which parses
    the log and includes it on every terminal ``completed`` entry).

    Idempotent: the UPDATE only fires when the row's ``stop_reason`` is
    still NULL (first-writer-wins) — a terminal row's stop reason cannot
    change after the fact, so a later reconcile tick re-observing the same
    ``/status`` entry is a no-op rather than a redundant write.  Silently
    no-ops on a falsy *stop_reason* or a missing assignment row, and
    swallows ``OperationalError`` so a pre-migration DB (tests, an older
    install that hasn't restarted the coordinator yet) never crashes the
    reconcile/notify path this is called from.
    """
    if not assignment_id or not stop_reason:
        return
    svc = _board_service()
    resp = _route_assignment_patch(
        svc, assignment_id, {"stop_reason": stop_reason},
        rpc_endpoint="/assignment-usage",
    )
    if resp is not None:
        return
    _update_assignment_stop_reason_local(assignment_id, stop_reason)


def _update_assignment_stop_reason_local(assignment_id: str, stop_reason: str) -> None:
    """Write ``stop_reason`` directly to the local DB.  Called by the daemon endpoint."""
    if not assignment_id or not stop_reason:
        return
    conn = get_connection()
    try:
        sql.execute(conn,
            "UPDATE assignments SET stop_reason=? WHERE assignment_id=? "
            "AND stop_reason IS NULL",
            (stop_reason, assignment_id),
        )
        conn.commit()
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        # Column may not exist yet (pre-migration DB or test fixtures).
        #
        # #2983: `conn` is the process-/thread-lived `get_connection()`
        # singleton, so on Postgres swallowing this without a rollback
        # leaves the transaction aborted for every LATER caller of
        # `get_connection()` in this process, not just for the rest of this
        # function. Nothing uncommitted is lost: the only statement in the
        # transaction is the UPDATE that just failed (the `commit()` above
        # is the last thing in the block).
        rollback_after_driver_error(conn, exc)


def mark_premise_rechecked(assignment_id: str, reason: str) -> None:
    """#3339: record the operator's explicit assertion that a terminal
    ``refused_premise`` row's prerequisite has since landed — routes to the
    daemon when set.

    A `refused_premise` row (`coord.agent.REFUSED_PREMISE`, #3164) has no
    mechanical staleness check the way `refused_policy` does: rewriting the
    issue's title cannot make a missing prerequisite exist, so
    `coord.drive.decide()`'s `refused_premise` branch has nothing to compare
    against on its own. This is the signal that fills that gap — written by
    `coord drive-queue clear-refusal`, an explicit, auditable human claim
    ("I rechecked, the premise holds now"), never inferred. `decide()` reads
    it back (`IssueState.work_premise_rechecked_at`, populated from this
    column) and bypasses the `_die()` exactly once, for THIS assignment id
    only — a fresh dispatch that refuses again produces a new assignment id
    with this column unset, so the bypass never becomes a standing override.

    #3996: `coord.drive.decide()`'s `needs_decomposition` branch reads the
    identical column back the same way, for the identical reason — a
    body-only re-scope that keeps the issue's title leaves no mechanical
    signal either (its title-rewrite half IS auto-detected, mirroring
    `refused_policy`'s #2871 check). `clear-refusal` now accepts either
    terminal status; this function itself does not care which one it is
    writing against.

    *reason* is required (the CLI enforces non-empty) so the audit trail
    always carries the operator's own justification, not just a timestamp.
    Overwrite-idempotent (unlike `update_assignment_stop_reason`'s
    first-writer-wins): an operator asserting a second time — say, after
    fixing a typo'd upstream issue reference — should not have their
    correction silently dropped.
    """
    if not assignment_id or not reason:
        return
    svc = _board_service()
    resp = _route_assignment_patch(
        svc, assignment_id, {"premise_rechecked_reason": reason},
        rpc_endpoint="/assignment-usage",
    )
    if resp is not None:
        return
    _mark_premise_rechecked_local(assignment_id, reason)


def _mark_premise_rechecked_local(assignment_id: str, reason: str) -> None:
    """Write ``premise_rechecked_at``/``premise_rechecked_reason`` directly
    to the local DB.  Called by the daemon endpoint."""
    if not assignment_id or not reason:
        return
    conn = get_connection()
    try:
        sql.execute(conn,
            "UPDATE assignments SET premise_rechecked_at=?, "
            "premise_rechecked_reason=? WHERE assignment_id=?",
            (time.time(), reason, assignment_id),
        )
        conn.commit()
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        # Column may not exist yet (pre-migration DB or test fixtures).
        rollback_after_driver_error(conn, exc)


def mark_assignment_interactive(assignment_id: str) -> None:
    """#546/#665: flag the row as interactive — routes to the daemon when set.

    Called from :func:`coord.interactive.finalize_interactive_exit` so the
    TUI can reliably show "Max (subscription)" without misidentifying old
    automated rows that also lack ``cost_usd`` / token data.  Silently
    no-ops when the row doesn't exist or the column is missing (pre-migration
    DB).
    """
    if not assignment_id:
        return
    svc = _board_service()
    resp = _route_assignment_patch(
        svc, assignment_id, {"is_interactive": True},
        rpc_endpoint="/assignment-usage",
    )
    if resp is not None:
        return
    _mark_assignment_interactive_local(assignment_id)


def _mark_assignment_interactive_local(assignment_id: str) -> None:
    """Write is_interactive=1 directly to the local DB.  Called by the daemon endpoint."""
    if not assignment_id:
        return
    conn = get_connection()
    try:
        sql.execute(conn,
            "UPDATE assignments SET is_interactive=1 WHERE assignment_id=?",
            (assignment_id,),
        )
        conn.commit()
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        # Column may not exist on a pre-migration DB.
        # #2983: same shared-singleton reasoning as
        # `_update_assignment_stop_reason_local` above — swallow, but leave
        # the connection usable for the next `get_connection()` caller.
        rollback_after_driver_error(conn, exc)


def set_test_plan(
    assignment_id: str,
    plan: dict,
    *,
    branch_head: str | None = None,
) -> None:
    """#342/#349: persist a generated smoke-test plan on the assignment row.

    ``plan`` must be a valid plan dict (keys ``steps`` and ``blockers``).
    Stored as JSON-encoded TEXT in the ``test_plan`` column.  Silently
    no-ops when the row doesn't exist — matches the pattern used by the
    other ``update_assignment_*`` helpers.

    ``branch_head`` is the git HEAD SHA of the worker's branch at the time
    the plan was generated.  The TUI compares this against the current local
    branch HEAD to detect staleness and re-generate when needed.  When
    ``branch_head`` is ``None`` the column is explicitly reset to NULL so no
    stale SHA from a previous generation persists.

    Idempotent: calling again with a new plan overwrites the previous value.
    """
    if not assignment_id:
        return
    conn = get_connection()
    sql.execute(conn,
        "UPDATE assignments SET test_plan=?, test_plan_branch_head=? "
        "WHERE assignment_id=?",
        (json.dumps(plan), branch_head, assignment_id),
    )
    conn.commit()


def get_test_plan(assignment_id: str) -> dict | None:
    """#342 Phase A: read back the cached smoke-test plan for an assignment.

    Returns ``None`` when the row doesn't exist, the column is NULL
    (plan not yet generated), or the stored JSON is malformed.

    **Daemon-aware (#906):** reads from the daemon when a ``board_service`` is
    configured so a thin client (e.g. running ``--smoke-of`` for a local
    checkout but with the canonical DB on the daemon) reads the real cached
    plan rather than returning None from an empty local DB.  Fails-OPEN on
    error (returns None and lets the smoke briefing fall back to "no plan
    found").

    **#1946:** that read is now ``GET /assignment/{id}``, whose row already
    carries ``test_plan`` — the deprecated ``POST /assignment-test-plan`` was
    only ever a one-field projection of it, which is why #1944 gave it a
    pointer rather than a PATCH shape.  ``fetch_assignment`` returns ``None``
    on 404, which here means both "unknown assignment" and "daemon predates
    the endpoint"; both fall through to the local read, exactly as the old
    fail-open path did.
    """
    if not assignment_id:
        return None
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_assignment  # noqa: PLC0415

            row = fetch_assignment(svc, assignment_id)
            if row is not None:
                raw = row.get("test_plan")
                if not raw:
                    return None
                try:
                    value = json.loads(raw) if isinstance(raw, str) else raw
                except (json.JSONDecodeError, TypeError):
                    return None
                return value if isinstance(value, dict) else None
        except Exception:  # noqa: BLE001 — fail-open; smoke briefing handles None
            _log.warning(
                "#906: get_test_plan: daemon read failed for %s, using local",
                assignment_id,
            )
    return _get_test_plan_local(assignment_id)


def _get_test_plan_local(assignment_id: str) -> dict | None:
    """Local-DB read for :func:`get_test_plan`.

    Called directly by the daemon endpoint so it never re-routes back over HTTP.
    """
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT test_plan FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return None
    raw = row["test_plan"] if hasattr(row, "keys") else row[0]
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(value, dict):
        return None
    return value


def set_assignment_failure_reason(assignment_id: str, reason: str) -> None:
    """#618: persist a short launch-failure reason on the assignment row.

    Called immediately when an interactive session fails to start (e.g.
    ``git worktree add`` raises "branch already checked out at <path>") so
    the TUI can explain the red box even without a log file.

    Also marks the row terminal (``status='failed'``, ``finished_at=now``) so
    the stale-session reaper does not have to pick it up later — the operator
    sees the failure immediately without waiting for the next reconcile sweep.

    Silently no-ops when the column is missing (pre-migration DB) or when
    the row doesn't exist.

    **Daemon-aware (#906):** routes to ``POST /assignment-failure-reason`` when
    a ``board_service`` is configured so the terminal mark lands on the shared
    DB rather than the thin client's empty local one.  Fails-OPEN on HTTP error
    — the row was already written by ``record_dispatched_assignment`` via its
    own daemon route, so a missed failure-reason is recoverable (the assignment
    stays ``running`` until the next reconcile sweep).
    """
    if not assignment_id:
        return
    svc = _board_service()
    try:
        resp = _route_assignment_patch(
            svc,
            assignment_id,
            # The resource route names this field `failure_reason`; the RPC
            # route it falls back to still calls it `reason`, so the fallback
            # payload is spelled out rather than derived from the patch.
            {"failure_reason": reason},
            rpc_endpoint="/assignment-failure-reason",
            rpc_payload={"assignment_id": assignment_id, "reason": reason},
        )
    except Exception as _e:  # noqa: BLE001
        import httpx as _httpx  # noqa: PLC0415
        if isinstance(_e, _httpx.HTTPError):
            _log.warning(
                "#906: set_assignment_failure_reason: daemon write failed "
                "(deploy-lag?), falling back to local: %s", _e
            )
            resp = None
        else:
            raise
    if resp is not None:
        return
    _set_assignment_failure_reason_local(assignment_id, reason)


def _set_assignment_failure_reason_local(assignment_id: str, reason: str) -> None:
    """Local-DB write for :func:`set_assignment_failure_reason`.

    Called directly by the daemon endpoint so it never re-routes back over HTTP.
    """
    conn = get_connection()
    now = time.time()
    try:
        cur = sql.execute(conn,
            "UPDATE assignments SET failure_reason=?, status='failed', finished_at=? "
            "WHERE assignment_id=?",
            (reason[:512], now, assignment_id),  # cap at 512 chars — one-liner
        )
        conn.commit()
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        # Column may not exist on a pre-migration DB — best-effort.
        # #2983: the `return` ends this function but NOT the connection's
        # life — it is the shared `get_connection()` singleton, so an
        # un-rolled-back abort here would take out every later statement in
        # the process on Postgres (including this same daemon request's
        # audit write below).
        rollback_after_driver_error(conn, exc)
        return
    # #1036 fix review finding 2: no matching row (bad/stale assignment_id)
    # means the UPDATE above touched nothing — don't audit a transition that
    # didn't happen, matching the rowcount-guard pattern used elsewhere.
    if cur.rowcount == 0:
        return
    row = sql.execute(conn,
        "SELECT repo_name, issue_number, machine_name FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    _record_audit(
        tier="business",
        category="error",
        event_type="launch_failed",
        # #1036 fix review finding 3: this fires from the daemon endpoint as
        # a launcher-side backstop (e.g. worktree-add failure) *before* the
        # worker session starts — a coordinator/launcher self-report, not an
        # agent one. See serve_app.py's own docstring for this call site.
        actor="coordinator",
        summary=f"Launch failed: {reason[:200]}",
        repo=row["repo_name"] if row is not None else None,
        issue=row["issue_number"] if row is not None else None,
        assignment_id=assignment_id,
        machine=row["machine_name"] if row is not None else None,
        details={"reason": reason[:512]},
    )


def mark_review_posted(assignment_id: str) -> None:
    """Record that this review assignment's findings have been successfully posted.

    Sets ``review_posted_at`` on the assignment row.  Idempotent — calling
    it again after it's already set is harmless (the timestamp won't change
    because the UPDATE only fires when the row exists).

    **Daemon-aware (#905):** routes to ``POST /review-posted`` when a
    ``board_service`` is configured so the timestamp lands on the shared DB
    rather than the thin client's empty local one.
    """
    svc = _board_service()
    resp = _route_write(svc, "/review-posted", {"assignment_id": assignment_id})
    if resp is not None:
        return
    _mark_review_posted_local(assignment_id)


def _mark_review_posted_local(assignment_id: str) -> None:
    """Local-DB write for :func:`mark_review_posted`.

    Called directly by the daemon endpoint so it never re-routes back over HTTP.

    #2689: this fires from `post_orphaned_review_findings` *after* the review
    findings have already been posted to GitHub — it is bookkeeping, not the
    posting itself. Momentary lock contention here (a concurrent writer
    elsewhere in the daemon) used to raise straight out as a 503, which the
    notify loop then treated as a failed post and retried — risking a
    duplicate GitHub comment for what was really just a local flag that
    couldn't be set yet. `retry_on_locked` absorbs the transient case; if the
    lock never clears, log loudly and return rather than raising — a real
    schema-drift bug still surfaces via the `is_lock_contention_error` guard
    below.
    """
    conn = get_connection()

    def _write() -> None:
        sql.execute(conn,
            "UPDATE assignments SET review_posted_at=? WHERE assignment_id=?",
            (time.time(), assignment_id),
        )
        conn.commit()

    try:
        retry_on_locked(_write)
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        if not is_lock_contention_error(exc):
            raise
        _log.error(
            "#2689: marking review-posted for assignment %s hit a lock that "
            "never cleared after retrying; the findings were already posted "
            "to GitHub, so not failing the call: %s",
            assignment_id, exc,
        )
        return
    row = sql.execute(conn,
        "SELECT repo_name, issue_number, machine_name FROM assignments WHERE assignment_id=?",
        (assignment_id,),
    ).fetchone()
    if row is not None:
        _record_audit(
            tier="business",
            category="review",
            event_type="review_findings_posted",
            actor="coordinator",
            summary=f"Review findings posted: {row['repo_name']}#{row['issue_number']}",
            repo=row["repo_name"],
            issue=row["issue_number"],
            assignment_id=assignment_id,
            machine=row["machine_name"],
        )


def load_done_reviews_needing_post(repo_name: str | None = None) -> list[dict]:
    """Return done review assignments whose findings have not yet been posted.

    A review assignment needs posting when:
    - ``type = 'review'``
    - ``status = 'done'``
    - ``review_posted_at IS NULL``

    Optionally filtered to a single repo by *repo_name*.

    Returns dicts in the same format as :func:`load_dispatched` (keyed by
    ``assignment_id``, ``machine_name``, ``repo_github``, ``issue_number``,
    ``review_target``, etc.).

    **Daemon-aware (#905):** when a ``board_service`` is configured the local
    SQLite is empty/stale — the canonical assignments live on the daemon.
    Reads them from the ``GET /board`` payload so a thin client running
    ``coord notify`` or ``coord post-pending-reviews`` finds the real
    candidates instead of an empty list and therefore captures the verdict.
    Falls back to local on daemon-host (no board_service) or fetch failure.
    """
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_board_payload  # noqa: PLC0415

            payload = fetch_board_payload(svc)
            results: list[dict] = []
            for a in payload.get("assignments", []):
                if (
                    a.get("type") == "review"
                    and a.get("status") == "done"
                    and not a.get("review_posted_at")
                    and (repo_name is None or a.get("repo_name") == repo_name)
                ):
                    results.append({
                        "assignment_id": a.get("assignment_id"),
                        "machine_name": a.get("machine_name", ""),
                        "repo_name": a.get("repo_name", ""),
                        "repo_github": a.get("repo_github"),
                        "issue_number": a.get("issue_number", 0),
                        "issue_title": a.get("issue_title", ""),
                        "files_likely": a.get("files_allowed") or [],
                        "briefing": a.get("briefing") or "",
                        "model": a.get("model"),
                        "type": a.get("type", "review"),
                        "required_gates": a.get("required_gates") or [],
                        "dispatched_at": a.get("dispatched_at"),
                        "review_of_assignment_id": a.get("review_of_assignment_id"),
                        "review_target": a.get("review_target"),
                        "status": a.get("status"),
                        # #2476: threaded through to
                        # coord.notify.capture_cost_and_tokens_for_assignment so
                        # post_orphaned_review_findings' cost/token capture
                        # resolves the right Provider instead of always
                        # assuming claude (mirrors the #1710 provider_name
                        # threading everywhere else cost is parsed).
                        "provider_name": a.get("provider_name"),
                    })
            return results
        except Exception:  # noqa: BLE001 — daemon unreachable → local fallback
            pass
    return _load_done_reviews_needing_post_local(repo_name=repo_name)


def _load_done_reviews_needing_post_local(repo_name: str | None = None) -> list[dict]:
    """Local-DB read for :func:`load_done_reviews_needing_post`.

    Used on the daemon host (local DB is canonical) or as the offline fallback.
    """
    conn = get_connection()
    if repo_name:
        rows = sql.execute(conn,
            "SELECT * FROM assignments "
            "WHERE type='review' AND status='done' AND review_posted_at IS NULL "
            "AND repo_name=? ORDER BY finished_at",
            (repo_name,),
        ).fetchall()
    else:
        rows = sql.execute(conn,
            "SELECT * FROM assignments "
            "WHERE type='review' AND status='done' AND review_posted_at IS NULL "
            "ORDER BY finished_at",
        ).fetchall()
    return [_row_to_dispatched_dict(row) for row in rows]


def load_review_assignments_missing_cost(repo_name: str | None = None) -> list[dict]:
    """#2476: return terminal review assignments whose cost was never
    captured (``cost_usd IS NULL OR cost_usd = 0``).

    Feeds ``coord backfill-review-cost`` — the one-shot repair for the
    already-lost data the #2476 capture gap left behind. Unlike
    :func:`load_done_reviews_needing_post` this is NOT scoped to
    ``status='done'``/``review_posted_at IS NULL`` — a review can be
    terminal (``done``/``failed``/``advisory``) with a perfectly good
    verdict already posted and STILL be missing cost, since the capture gap
    is independent of whether the findings post succeeded. Excludes
    ``running``/``pending``/``finalizing`` rows: a still-in-flight or
    not-yet-promoted review has no final cost to recover yet — the live
    capture path (or a later backfill run) is the right place for those,
    not a one-shot repair racing an in-progress worker.

    Optionally filtered to a single repo by *repo_name*. Returns dicts in
    the same shape as :func:`load_done_reviews_needing_post` (including
    ``provider_name`` for :func:`coord.notify.capture_cost_and_tokens_for_assignment`).

    Also excludes rows already marked ``cost_capture_state='unmeasured'``
    (#3158) — a row a previous backfill run already examined and confirmed
    has NO cost in its log is not re-fetched and re-parsed on every
    subsequent run forever. See :func:`load_terminal_assignments_missing_cost`,
    whose otherwise-identical query added this filter first.

    **Daemon-aware:** mirrors :func:`load_done_reviews_needing_post` — reads
    the ``GET /board`` payload when a ``board_service`` is configured so a
    thin client sees the real candidates instead of an empty local table.
    """
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_board_payload  # noqa: PLC0415

            payload = fetch_board_payload(svc)
            results: list[dict] = []
            for a in payload.get("assignments", []):
                if (
                    a.get("type") == "review"
                    and a.get("status") not in ("running", "pending", "finalizing")
                    and not (a.get("cost_usd") or 0)
                    and a.get("cost_capture_state") is None
                    and (repo_name is None or a.get("repo_name") == repo_name)
                ):
                    results.append({
                        "assignment_id": a.get("assignment_id"),
                        "machine_name": a.get("machine_name", ""),
                        "repo_name": a.get("repo_name", ""),
                        "repo_github": a.get("repo_github"),
                        "issue_number": a.get("issue_number", 0),
                        "issue_title": a.get("issue_title", ""),
                        "status": a.get("status"),
                        "provider_name": a.get("provider_name"),
                    })
            return results
        except Exception:  # noqa: BLE001 — daemon unreachable → local fallback
            pass
    return _load_review_assignments_missing_cost_local(repo_name=repo_name)


def _load_review_assignments_missing_cost_local(repo_name: str | None = None) -> list[dict]:
    """Local-DB read for :func:`load_review_assignments_missing_cost`."""
    conn = get_connection()
    where = (
        "type='review' AND status NOT IN ('running', 'pending', 'finalizing') "
        "AND (cost_usd IS NULL OR cost_usd = 0) AND cost_capture_state IS NULL"
    )
    if repo_name:
        rows = sql.execute(conn,
            f"SELECT * FROM assignments WHERE {where} AND repo_name=? "
            "ORDER BY finished_at",
            (repo_name,),
        ).fetchall()
    else:
        rows = sql.execute(conn,
            f"SELECT * FROM assignments WHERE {where} ORDER BY finished_at",
        ).fetchall()
    return [_row_to_dispatched_dict(row) for row in rows]


def load_terminal_assignments_missing_cost(repo_name: str | None = None) -> list[dict]:
    """#3158: return terminal assignments of ANY type whose cost was never
    captured AND never conclusively determined to be un-measured.

    Generalizes :func:`load_review_assignments_missing_cost` (#2476), which
    stayed scoped to ``type='review'`` because that was the only population
    the capture gap it fixed touched. #3158 found the SAME gap — the
    daemon's passive reconcile tick capturing cost only opportunistically,
    from an agent-side entry that can evaporate before the tick observes it
    — hits every type: 102 of the 133 affected legs in the reference
    investigation were ``type='work'`` rows that had already **merged**.

    Filtered the same way as the review-only query — excludes
    ``running``/``pending``/``finalizing`` (nothing final to recover yet) —
    plus ``AND cost_capture_state IS NULL`` so a row a previous backfill run
    already examined and confirmed has NO cost in its log (marked
    ``'unmeasured'`` by :func:`coord.state.mark_cost_unmeasured`) is not
    re-fetched and re-parsed on every subsequent run forever.

    Optionally filtered to a single repo by *repo_name*. Returns dicts in
    the same shape as :func:`load_review_assignments_missing_cost`
    (including ``provider_name``, needed to resolve the right log parser).

    **Daemon-aware:** mirrors :func:`load_review_assignments_missing_cost`
    — reads the ``GET /board`` payload when a ``board_service`` is
    configured so a thin client sees the real candidates instead of an
    empty local table.
    """
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_board_payload  # noqa: PLC0415

            payload = fetch_board_payload(svc)
            results: list[dict] = []
            for a in payload.get("assignments", []):
                if (
                    a.get("status") not in ("running", "pending", "finalizing")
                    and not (a.get("cost_usd") or 0)
                    and a.get("cost_capture_state") is None
                    and (repo_name is None or a.get("repo_name") == repo_name)
                ):
                    results.append({
                        "assignment_id": a.get("assignment_id"),
                        "machine_name": a.get("machine_name", ""),
                        "repo_name": a.get("repo_name", ""),
                        "repo_github": a.get("repo_github"),
                        "issue_number": a.get("issue_number", 0),
                        "issue_title": a.get("issue_title", ""),
                        "type": a.get("type", "work"),
                        "status": a.get("status"),
                        "provider_name": a.get("provider_name"),
                    })
            return results
        except Exception:  # noqa: BLE001 — daemon unreachable → local fallback
            pass
    return _load_terminal_assignments_missing_cost_local(repo_name=repo_name)


def _load_terminal_assignments_missing_cost_local(repo_name: str | None = None) -> list[dict]:
    """Local-DB read for :func:`load_terminal_assignments_missing_cost`."""
    conn = get_connection()
    where = (
        "status NOT IN ('running', 'pending', 'finalizing') "
        "AND (cost_usd IS NULL OR cost_usd = 0) AND cost_capture_state IS NULL"
    )
    if repo_name:
        rows = sql.execute(conn,
            f"SELECT * FROM assignments WHERE {where} AND repo_name=? "
            "ORDER BY finished_at",
            (repo_name,),
        ).fetchall()
    else:
        rows = sql.execute(conn,
            f"SELECT * FROM assignments WHERE {where} ORDER BY finished_at",
        ).fetchall()
    return [_row_to_dispatched_dict(row) for row in rows]


# ── Plan persistence ────────────────────────────────────────────────────────────

def save_plan(assignment_id: str, plan_dict: dict) -> None:
    """Persist a parsed WorkerPlan for *assignment_id*.

    **Thin-client note (#906):** this function writes the local ``plans``
    table directly.  It is called from two paths:
    - ``coord.notify.post_transition`` — covered by the ``COORD_NOTIFY_ON_DAEMON``
      whole-command reroute; on a thin client ``coord notify`` runs the whole
      function on the daemon, so this local write is correct.
    - ``coord.reconcile._capture_plan_best_effort`` — only reached from the
      daemon's passive tick loop (``serve_app._passive_tick``); always local.

    The guard fires if a caller bypasses both reroutes.
    """
    _thin_client_local_board_guard("save_plan")
    conn = get_connection()
    # #2726: was `INSERT OR REPLACE`. `plans` is (assignment_id PRIMARY KEY,
    # plan_data) and both columns are supplied on every write, so
    # DELETE+INSERT's "unmentioned columns reset to defaults" hazard cannot
    # fire, and nothing holds an FK onto `plans`.
    sql.upsert(
        conn,
        "plans",
        ["assignment_id", "plan_data"],
        (assignment_id, json.dumps(plan_dict)),
        conflict_columns=["assignment_id"],
    )
    conn.commit()


def load_plans() -> dict[str, dict]:
    """Return all saved plans as ``{assignment_id: plan_dict}``."""
    conn = get_connection()
    rows = sql.execute(conn, "SELECT * FROM plans").fetchall()
    result: dict[str, dict] = {}
    for row in rows:
        try:
            result[row["assignment_id"]] = json.loads(row["plan_data"])
        except (json.JSONDecodeError, TypeError):
            pass
    return result


# ── Board persistence ──────────────────────────────────────────────────────────

def save_board(board: Board, *, config=None) -> Path:
    """Persist the board to the database.

    Note: this function mutates assignments that lack an ``assignment_id``,
    generating a deterministic fallback ID and writing it back to the
    assignment object in-place.

    #2087 (fix-review finding 1): validates ``repo_name``/``machine_name``
    for genuinely NEW rows — an ``assignment_id`` not already present in the
    ``assignments`` table — before writing. `_record_dispatched_local` /
    `_record_dispatched_assignment_local` already validate every INSERT they
    make, but `_UPSERT_SQL` (below) is a SECOND, distinct path to the same
    table: the daemon's generic `/board` thin-client endpoint (backing
    `assign`/`approve`/`stop`/`retry`/`resume`/`bounce`/`done`/`pr`/…, the
    dashboard, and `auto_loop`) reaches it, and for a brand-new
    `assignment_id` its `INSERT` branch writes whatever `repo_name`/
    `machine_name` the caller's `Board` carries with no gate at all — an
    unvalidated write straight through the "write every writer passes"
    waist this issue's fix otherwise closed. Existing rows are deliberately
    exempt from this check: `_UPSERT_SQL`'s `ON CONFLICT DO UPDATE` never
    touches `machine_name`/`repo_name` (so a row already in the table can't
    be corrupted through this path), and validating them anyway would wrongly
    block a stale-snapshot `save_board()` call from carrying forward a row's
    OTHER columns (status, pr_url, …) after its repo/machine was legitimately
    dispatched earlier and has since been trimmed from `coordinator.yml`.

    A *board* passed in here routinely carries many rows at once (a whole
    snapshot from `read_board()`), almost all of them pre-existing updates —
    only a handful of callers ever introduce a genuinely new one. A single
    bad new row must not cost every OTHER row in the same call its write: a
    `coord review` posting a real, valid verdict for one issue shares this
    same whole-board snapshot with every other in-flight assignment on the
    system, so one unrelated bad new row anywhere on the board used to raise
    mid-loop, inside the one shared `with conn:` transaction, rolling back
    every valid row's write (including the verdict this very call was made
    to persist) along with it — silently discarding real work while
    reporting only the unrelated failure. Bad new rows are now skipped
    (never written, matching the existing contract) while every other row
    in the same call still commits; the error is still raised, just after
    the valid rows are safely persisted, so a caller that reacts to it
    (logging, a 400 response) still gets exactly that reaction.

    ``config``: optional already-loaded :class:`~coord.config.Config` to
    validate against instead of an independent reload — see
    :func:`_validate_dispatch_target`'s docstring. The daemon's `/board`
    handler passes its own in-scope config; other callers omit it.
    """
    _thin_client_local_board_guard("save_board")
    conn = get_connection()
    bad_targets: list[UnknownDispatchTargetError] = []
    with conn:
        existing_ids = {
            row[0] for row in sql.execute(conn, "SELECT assignment_id FROM assignments")
        }
        for a in board.active + board.completed:
            if not a.assignment_id:
                # Generate a deterministic fallback ID for assignments that were
                # created without one (e.g. directly in tests).
                a.assignment_id = (
                    f"anon-{a.machine_name}-{a.repo_name}-{a.issue_number}"
                )
            if a.assignment_id not in existing_ids:
                # #2087: refuse before any side effect — a genuinely new row,
                # same gate as the dispatch-time INSERT writers. Skip only
                # THIS row on failure — every other row in the same call
                # must still get written (see the docstring above).
                try:
                    _validate_dispatch_target(
                        repo_name=a.repo_name,
                        machine_name=a.machine_name,
                        config=config,
                    )
                except UnknownDispatchTargetError as exc:
                    bad_targets.append(exc)
                    continue
            sql.execute(conn, _UPSERT_SQL, _assignment_upsert_params(a))
        # NOTE: we intentionally never DELETE here.  The assignments table is
        # append-only ground truth.  A partial board snapshot (e.g. from
        # coord status loading only recent assignments) must not wipe rows that
        # simply weren't included in the snapshot.  Explicit archival/pruning
        # should be a separate operation if ever needed.
        # Save round_number and mark that the board has been initialised.
        # #2726: both of these were `INSERT OR REPLACE`. `board_meta` is a
        # plain (key PRIMARY KEY, value) table and both columns are supplied
        # on every write below, so DELETE+INSERT's "unmentioned columns reset
        # to defaults" hazard cannot fire, and nothing holds an FK onto
        # `board_meta` — same reasoning applies to every other board_meta
        # rewrite in this file (milestone_drains, milestone_gates,
        # gate_a_approvals, portal_links below).
        sql.upsert(
            conn,
            "board_meta",
            ["key", "value"],
            ("round_number", str(board.round_number)),
            conflict_columns=["key"],
        )
        sql.upsert(
            conn,
            "board_meta",
            ["key", "value"],
            ("board_initialized", "1"),
            conflict_columns=["key"],
        )
    if bad_targets:
        # Raised AFTER the `with conn:` block above has already committed —
        # every valid row in this call is safely persisted by this point
        # (see the docstring's #2087 note); this still signals the refusal
        # to any caller that reacts to it (logging, a 400 response), it
        # just no longer costs the rest of the batch to do so.
        raise bad_targets[0]
    return sys.modules[__name__].BOARD_FILE  # Legacy return value


def load_board() -> Board | None:
    """Load the board from the database.

    Returns ``None`` if no board has been saved yet (``board_initialized``
    meta key absent), preserving the old "no board.json" → None semantics.
    """
    _thin_client_local_board_guard("load_board")
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT value FROM board_meta WHERE key = 'board_initialized'"
    ).fetchone()
    if row is None:
        return None
    return _query_board(conn)


def _query_board(conn: sqlite3.Connection) -> Board:
    """Build a Board from the current assignments table (no review_state inference)."""
    # Load all plans keyed by assignment_id.  #1353: a single malformed
    # plan_data row used to bare-json.loads() straight into a JSONDecodeError
    # that aborted the *entire* board load (and thus `coord merge`'s
    # auto-enqueue scan, which calls load_board() first) with no attribution
    # beyond a one-line "Expecting value" message. Route through the same
    # tolerant decoder every other JSON column in this module already uses
    # (_board_mapping.json_loads): a bad row degrades to "no plan" for that
    # one assignment instead of taking down every assignment's board data.
    plan_rows = sql.execute(conn, "SELECT assignment_id, plan_data FROM plans").fetchall()
    plans_by_id: dict[str, dict] = {
        r["assignment_id"]: _json_loads(r["plan_data"]) for r in plan_rows
    }
    plans_by_id = {k: v for k, v in plans_by_id.items() if v is not None}

    rows = sql.execute(conn, "SELECT * FROM assignments").fetchall()
    round_number_row = sql.execute(conn,
        "SELECT value FROM board_meta WHERE key = 'round_number'"
    ).fetchone()
    round_number = int(round_number_row["value"]) if round_number_row else 0
    # #749: shared row→Board assembly core — see coord._board_mapping.assemble_board.
    return _assemble_board(rows, plans_by_id, round_number)


def build_board() -> Board:
    """Reconstruct a Board from the database.

    In the SQLite world this is equivalent to :func:`load_board` but always
    returns a Board (never None).  Also infers ``review_state`` for completed
    work assignments by joining against review-type assignments.
    """
    _thin_client_local_board_guard("build_board")
    conn = get_connection()
    board = _query_board(conn)
    _infer_review_state(board, conn)
    return board


def register_milestone_drain(*, repo_name: str, tracking_issue: int) -> None:
    """Register a milestone for daemon auto-drain — routes to the daemon when set.

    Called once, by a non-dry-run bulk ``coord milestone dispatch`` (#769
    Phase 1) — the single explicit approval that lets the daemon's tick loop
    (``coord.serve_app._milestone_drain_tick``, opt-in via
    ``coordinator.yml`` ``milestone.auto_dispatch``) keep recomputing and
    dispatching this milestone's ready frontier as declared-order
    dependencies complete, with no further per-issue approval. Idempotent —
    registering an already-registered ``(repo_name, tracking_issue)`` pair is
    a no-op.
    """
    svc = _board_service()
    resp = _route_write(
        svc, "/milestone-drain",
        {"repo_name": repo_name, "tracking_issue": tracking_issue},
    )
    if resp is not None:
        return
    _register_milestone_drain_local(repo_name=repo_name, tracking_issue=tracking_issue)


def _register_milestone_drain_local(*, repo_name: str, tracking_issue: int) -> None:
    conn = get_connection()
    with conn:
        drains = _load_milestone_drains_raw(conn)
        key = (repo_name, tracking_issue)
        if not any(
            (d.get("repo_name"), d.get("tracking_issue")) == key for d in drains
        ):
            drains.append({"repo_name": repo_name, "tracking_issue": tracking_issue})
            sql.upsert(
                conn,
                "board_meta",
                ["key", "value"],
                ("milestone_drains", json.dumps(drains)),
                conflict_columns=["key"],
            )


def list_milestone_drains() -> list[dict]:
    """List milestones currently registered for daemon auto-drain.

    Local-DB only (no thin-client routing) — the only caller is the daemon's
    own tick loop, which always runs against the canonical DB directly.
    """
    conn = get_connection()
    return _load_milestone_drains_raw(conn)


def _load_milestone_drains_raw(conn: sqlite3.Connection) -> list[dict]:
    row = sql.execute(conn,
        "SELECT value FROM board_meta WHERE key = 'milestone_drains'"
    ).fetchone()
    if row is None:
        return []
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def deregister_milestone_drain(*, repo_name: str, tracking_issue: int) -> None:
    """Remove a milestone from the active-drain registry.

    Local-DB only — called by the daemon's tick loop once a milestone's
    whole work order reaches a terminal state (:func:`coord.
    milestone_dispatch.is_milestone_complete`).
    """
    conn = get_connection()
    with conn:
        drains = _load_milestone_drains_raw(conn)
        key = (repo_name, tracking_issue)
        remaining = [
            d for d in drains
            if (d.get("repo_name"), d.get("tracking_issue")) != key
        ]
        sql.upsert(
            conn,
            "board_meta",
            ["key", "value"],
            ("milestone_drains", json.dumps(remaining)),
            conflict_columns=["key"],
        )


# ── #1929: milestone gate records (epic #1440) ──────────────────────────────
#
# The durable half of the milestone gate state machine
# (:mod:`coord.milestone_gate`): one JSON record per driven
# ``(repo_name, tracking_issue)`` under the ``milestone_gates`` board_meta
# key, deliberately sitting in the same seam as ``milestone_drains`` above so
# **one board read answers "what is this milestone doing"**.
#
# Storage shape mirrors the drain registry exactly (a JSON list under one
# board_meta key, tolerant decode, whole-list rewrite under one transaction)
# rather than earning a table: the row count is "milestones an operator is
# actively driving", i.e. single digits, and the daemon tick rewrites the
# whole set each pass anyway.


def save_milestone_gate(record: dict) -> None:
    """Upsert one milestone's gate record — routes to the daemon when set.

    The write path for both ``coord milestone drive`` (cold start, from a
    possibly-thin client) and the daemon's own
    ``coord.serve_app._milestone_gate_tick`` (every transition).  Keyed on
    ``(repo_name, tracking_issue)``; an existing record for that pair is
    replaced wholesale, which is what makes the tick idempotent — re-running
    it with the same inputs re-persists the same record.
    """
    svc = _board_service()
    resp = _route_write(svc, "/milestone-gate", {"record": record})
    if resp is not None:
        return
    _save_milestone_gate_local(record)


def _save_milestone_gate_local(record: dict) -> None:
    repo_name = record.get("repo_name")
    tracking_issue = record.get("tracking_issue")
    if not isinstance(repo_name, str) or not repo_name or tracking_issue is None:
        raise ValueError("milestone gate record needs repo_name + tracking_issue")
    tracking_issue = int(tracking_issue)
    record = {**record, "tracking_issue": tracking_issue}

    conn = get_connection()
    with conn:
        gates = _load_milestone_gates_raw(conn)
        key = (repo_name, tracking_issue)
        remaining = [
            g for g in gates
            if (g.get("repo_name"), _as_int(g.get("tracking_issue"))) != key
        ]
        remaining.append(record)
        sql.upsert(
            conn,
            "board_meta",
            ["key", "value"],
            ("milestone_gates", json.dumps(remaining)),
            conflict_columns=["key"],
        )


def list_milestone_gates() -> list[dict]:
    """Every milestone currently under gate control.

    Local-DB only (no thin-client routing), matching
    :func:`list_milestone_drains`: the only readers are the daemon's own
    tick loop and :func:`_get_milestone_gate_local` (which single-record
    reads — including a thin client's, via ``GET /milestone-gate`` — funnel
    through), both of which always run against the canonical DB directly.
    """
    conn = get_connection()
    return _load_milestone_gates_raw(conn)


def get_milestone_gate(*, repo_name: str, tracking_issue: int) -> dict | None:
    """One milestone's gate record, or ``None`` if it isn't gate-driven.

    Routes to the daemon when ``board_service`` is set (#1930, epic #1440),
    mirroring :func:`get_drive_queue_entry`. This is the read half of the
    exactly-one-overseer guard in ``coord milestone dispatch`` (and the
    "resume, don't restart" check in ``coord milestone drive``) — both run
    on thin clients whose local DB never received the record
    :func:`save_milestone_gate` posted to the daemon, since all writes route
    away when a board service is configured. Unlike most routed readers
    here, a routing failure is **not** swallowed to ``None`` — see
    :func:`coord.client.fetch_milestone_gate` — so it propagates to the
    caller, which must treat "couldn't ask" as "assume gated, refuse" rather
    than silently proceed.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_milestone_gate  # noqa: PLC0415

        return fetch_milestone_gate(svc, repo_name, tracking_issue)
    return _get_milestone_gate_local(repo_name=repo_name, tracking_issue=tracking_issue)


def _get_milestone_gate_local(*, repo_name: str, tracking_issue: int) -> dict | None:
    """Local-DB-only lookup — the daemon's own reader, never routed.

    Used both as :func:`get_milestone_gate`'s local-mode fallback and
    directly by the daemon's ``GET /milestone-gate`` handler, matching
    :func:`_get_drive_queue_entry_local`'s shape: the daemon must always
    read its own canonical DB regardless of environment, never re-route to
    itself over HTTP.
    """
    for g in list_milestone_gates():
        if (
            g.get("repo_name") == repo_name
            and _as_int(g.get("tracking_issue")) == tracking_issue
        ):
            return g
    return None


def _as_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _load_milestone_gates_raw(conn: sqlite3.Connection) -> list[dict]:
    row = sql.execute(conn,
        "SELECT value FROM board_meta WHERE key = 'milestone_gates'"
    ).fetchone()
    if row is None:
        return []
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [d for d in data if isinstance(d, dict)]


# ── #2063: Gate A human sign-off records ────────────────────────────────────
#
# One JSON record per ``(repo_name, milestone_number)`` under the
# ``gate_a_approvals`` board_meta key — the same seam and the same
# whole-list-rewrite shape as ``milestone_gates`` above, for the same reason
# (the row count is "milestones with a contract", i.e. single digits, and one
# board read answers "has a human signed off on this surface").
#
# The write is ``coord gate-a --approved|--changes``; the read is
# :func:`coord.milestone_dispatch.issue_oracle_ready`, which refuses Work
# dispatch when a milestone's contract exists but carries no verdict for its
# CURRENT content (see :mod:`coord.gate_a`).


def save_gate_a_approval(record: dict) -> None:
    """Upsert one milestone's Gate-A verdict — routes to the daemon when set.

    Keyed on ``(repo_name, milestone_number)``; an existing verdict for that
    pair is replaced wholesale, so re-recording after an ``--amend`` is a
    plain overwrite rather than an append (there is exactly one live
    contract per milestone, so exactly one live verdict).
    """
    svc = _board_service()
    resp = _route_write(svc, "/gate-a-approval", {"record": record})
    if resp is not None:
        return
    _save_gate_a_approval_local(record)


def _save_gate_a_approval_local(record: dict) -> None:
    repo_name = record.get("repo_name")
    milestone_number = record.get("milestone_number")
    if not isinstance(repo_name, str) or not repo_name or milestone_number is None:
        raise ValueError("gate-a approval needs repo_name + milestone_number")
    milestone_number = int(milestone_number)
    record = {**record, "milestone_number": milestone_number}

    conn = get_connection()
    with conn:
        approvals = _load_gate_a_approvals_raw(conn)
        key = (repo_name, milestone_number)
        remaining = [
            a for a in approvals
            if (a.get("repo_name"), _as_int(a.get("milestone_number"))) != key
        ]
        remaining.append(record)
        sql.upsert(
            conn,
            "board_meta",
            ["key", "value"],
            ("gate_a_approvals", json.dumps(remaining)),
            conflict_columns=["key"],
        )


def list_gate_a_approvals() -> list[dict]:
    """Every recorded Gate-A verdict (local DB only, like
    :func:`list_milestone_gates`)."""
    conn = get_connection()
    return _load_gate_a_approvals_raw(conn)


def get_gate_a_approval(*, repo_name: str, milestone_number: int) -> dict | None:
    """One milestone's Gate-A verdict, or ``None`` if nobody has recorded one.

    Routes to the daemon when ``board_service`` is set, mirroring
    :func:`get_milestone_gate`. Unlike that reader, a routing failure IS
    swallowed to ``None`` (see :func:`coord.client.fetch_gate_a_approval`):
    "couldn't ask" collapsing to "no approval recorded" fails **closed**
    here — the guard refuses — which is the safe direction for this gate.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_gate_a_approval  # noqa: PLC0415

        return fetch_gate_a_approval(svc, repo_name, milestone_number)
    return _get_gate_a_approval_local(
        repo_name=repo_name, milestone_number=milestone_number
    )


def _get_gate_a_approval_local(
    *, repo_name: str, milestone_number: int
) -> dict | None:
    """Local-DB-only lookup — the daemon's own reader, never routed."""
    for a in list_gate_a_approvals():
        if (
            a.get("repo_name") == repo_name
            and _as_int(a.get("milestone_number")) == milestone_number
        ):
            return a
    return None


def _load_gate_a_approvals_raw(conn: sqlite3.Connection) -> list[dict]:
    row = sql.execute(conn,
        "SELECT value FROM board_meta WHERE key = 'gate_a_approvals'"
    ).fetchone()
    if row is None:
        return []
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [d for d in data if isinstance(d, dict)]


# ── #2507: milestone ↔ portal submission linkage ────────────────────────────
#
# One JSON record per ``(repo_name, milestone_number)`` — or, since #2665,
# per ``(repo_name, issue_number)`` for a one-off issue with no milestone —
# under the ``portal_links`` board_meta key — the same seam and the same
# whole-list-rewrite shape as ``gate_a_approvals`` above (the row count is
# "milestones/issues actually linked to a portal submission", i.e. single
# digits, and one board read answers "does this milestone/issue have a
# submission_id").
#
# #2665 widened the record's DICT SHAPE (a nullable ``issue_number``
# alongside the now-also-nullable ``milestone_number``, exactly one of the
# two set) rather than adding a second board_meta key or a schema migration
# — this seam only ever knows plain dicts, so a new optional field is a
# free, backward-compatible widening: an old row simply never has
# ``issue_number`` and decodes exactly as before (see
# :meth:`coord.portal_store.PortalLink.from_dict`).
#
# #2751: routes to the daemon (``/portal-link``) exactly like
# ``gate_a_approvals`` above, via ``save_portal_link``/``get_portal_link``
# below. This mapping used to be deliberately LOCAL ONLY — every
# state-touching ``coord portal`` command was a daemon-host command that
# refused outright on a thin client
# (``coord.commands.portal._refuse_if_thin_client``, #2336) — but a
# `type="decomposition-chat"` session can be dispatched to ANY machine that
# claims the submission's mapped repo(s), not just the daemon host, and its
# system prompt treats ``coord portal link`` as a mandatory, non-optional
# step (#2751). This is that follow-up for the one write an agent actually
# needs; the rest of the bridge's durable state
# (:mod:`coord.portal_store`'s four other ``portal_*`` tables) is unaffected
# and still refuses via ``_refuse_if_thin_client``.
#
# The domain shape (``PortalLink``, tolerant ``from_dict``) lives in
# :mod:`coord.portal_store`, which calls the functions below the same way
# :mod:`coord.gate_a` calls :func:`save_gate_a_approval` /
# :func:`get_gate_a_approval` — this module only knows about plain dicts.
#
# #3110: a real customer (``SUB-1EA1D3``) was mailed 161 "shipped" emails
# because TWO targets (``grocery-list ms-1`` and, wrongly, our own
# ``coord-portal ms-4``) both carried a link to the same submission_id —
# #2588's status fold ran once per link and alternated between two answers
# every tick. Nothing here constrained that fan-in, the write that caused it
# left no audit trail (the only forensic signal was ``actor=''``, i.e. "not
# the interactive CLI" — consistent with a hand-run ``curl POST
# /portal-link``), and clearing it required hand-editing
# ``board_meta.portal_links`` with sqlite on the daemon host. ``_save_
# portal_link_local``/``_delete_portal_link_local`` below now (1) refuse a
# write that would let a submission_id fan out to a second target unless the
# caller passes ``force=True`` (``coord portal link --force``), in which case
# the OTHER target's claim is replaced rather than added to, and (2) audit
# EVERY write/delete at the business tier, keyed off whatever the request
# itself carries — including an empty ``actor`` — so a future incident's
# forensic trail exists regardless of whether the caller went through the
# CLI, a routed thin client, or a raw HTTP call. This is the one choke point
# every path funnels through (a same-host CLI call reaches it directly; a
# thin client's HTTP POST/DELETE reaches it via ``post_portal_link``/
# ``delete_portal_link`` in ``coord/serve_app.py``), which is why the audit
# call moved here instead of staying in ``coord.commands.portal``'s CLI
# handler — `record_audit` itself never routes to the daemon (see
# ``coord/audit.py``), so an audit call left in the CLI would have written
# to a thin client's own empty local DB instead of the canonical one.


def save_portal_link(record: dict, *, force: bool = False) -> None:
    """Upsert one milestone's (or, since #2665, one issue's) portal
    ``submission_id`` link — routes to the daemon when set (#2751).

    Keyed on ``(repo_name, milestone_number)`` or ``(repo_name,
    issue_number)`` — whichever the record carries; an existing link for
    that pair is replaced wholesale — relinking is a plain overwrite,
    matching :func:`save_gate_a_approval`'s semantics for the same reason
    (exactly one live link per milestone/issue).

    ``force`` (#3110): pass ``True`` to move a submission_id that is already
    linked to a DIFFERENT target onto this one instead of refusing — see
    :func:`_save_portal_link_local` for the fan-in guard this overrides.
    Omitted from the routed payload when ``False`` so an already-daemon-side
    caller's request body is unchanged from before #3110.
    """
    svc = _board_service()
    payload: dict = {"record": record}
    if force:
        payload["force"] = True
    resp = _route_write(svc, "/portal-link", payload)
    if resp is not None:
        return
    _save_portal_link_local(record, force=force)


def _link_target_key(link: dict) -> tuple:
    """The ``(kind, repo_name, number)`` identity a link is keyed on —
    ``"ms"`` when ``milestone_number`` is set, ``"issue"`` otherwise (#2665).
    Shared by the save-time dedupe and by callers that need to compare two
    raw link dicts for "same target."
    """
    milestone_number = _as_int(link.get("milestone_number"))
    if milestone_number is not None:
        return ("ms", link.get("repo_name"), milestone_number)
    return ("issue", link.get("repo_name"), _as_int(link.get("issue_number")))


def _link_target_desc(link: dict) -> str:
    """``"ms-3"`` / ``"issue #42"`` for a raw link dict — the plain-dict
    counterpart to :attr:`coord.portal_store.PortalLink.target_desc`, needed
    here because this module only ever holds link state as dicts (#3110's
    conflict/audit messages)."""
    milestone_number = link.get("milestone_number")
    if milestone_number is not None:
        return f"ms-{milestone_number}"
    return f"issue #{link.get('issue_number')}"


def _save_portal_link_local(record: dict, *, force: bool = False) -> None:
    repo_name = record.get("repo_name")
    if not isinstance(repo_name, str) or not repo_name:
        raise ValueError("portal link needs repo_name")
    milestone_number = record.get("milestone_number")
    issue_number = record.get("issue_number")
    has_milestone = milestone_number is not None
    has_issue = issue_number is not None
    if has_milestone == has_issue:  # both set, or neither
        raise ValueError(
            "portal link needs exactly one of milestone_number or issue_number"
        )
    submission_id = record.get("submission_id")
    if not isinstance(submission_id, str) or not submission_id:
        raise ValueError("portal link needs a submission_id")
    record = {
        **record,
        "milestone_number": int(milestone_number) if has_milestone else None,
        "issue_number": int(issue_number) if has_issue else None,
    }

    conn = get_connection()
    with conn:
        links = _load_portal_links_raw(conn)
        key = _link_target_key(record)
        # #3110: refuse a write that would let SUBMISSION_ID fan out to a
        # SECOND target — the exact condition that made #2588's status fold
        # alternate every tick and mailed a real customer 161 times. `force`
        # is the escape hatch (`coord portal link --force`) for a genuine
        # relink (e.g. a decomposition re-filed under a new issue number);
        # it REPLACES the other target's claim rather than adding to it, so
        # forcing can never itself recreate the fan-in condition.
        conflicting = [
            link
            for link in links
            if link.get("submission_id") == submission_id
            and _link_target_key(link) != key
        ]
        if conflicting and not force:
            other = conflicting[0]
            raise ValueError(
                f"submission {submission_id!r} is already linked to "
                f"{other.get('repo_name')} {_link_target_desc(other)} — pass "
                "force=True (`coord portal link --force`) to move it here "
                "instead (#3110: a submission_id may map to at most one "
                "target)"
            )
        remaining = [
            link
            for link in links
            if _link_target_key(link) != key and link not in conflicting
        ]
        remaining.append(record)
        sql.upsert(
            conn,
            "board_meta",
            ["key", "value"],
            ("portal_links", json.dumps(remaining)),
            conflict_columns=["key"],
        )

    # #3110: audit EVERY write here — the one choke point every path funnels
    # through (see the section docstring above) — rather than in the CLI,
    # which never routed anywhere useful to begin with (`record_audit`
    # writes to whatever DB is local to the calling process, not the
    # daemon's canonical one) and was silent for any non-CLI caller, which
    # is how a hand-run `curl POST /portal-link` was the leading suspect for
    # the bogus link with no way to confirm it.
    _record_audit(
        tier="business",
        category="portal",
        event_type="portal_link",
        actor=str(record.get("actor") or ""),
        repo=repo_name,
        summary=(
            f"linked {repo_name} {_link_target_desc(record)} to portal "
            f"submission {submission_id}"
        ),
        details={
            "milestone_number": record["milestone_number"],
            "issue_number": record["issue_number"],
            "submission_id": submission_id,
            "force": force,
            "replaced": [
                {"repo_name": c.get("repo_name"), "target": _link_target_desc(c)}
                for c in conflicting
            ]
            if force and conflicting
            else [],
        },
    )


def list_portal_links() -> list[dict]:
    """Every recorded milestone- or issue-scoped submission link (local DB
    only, #2665)."""
    conn = get_connection()
    return _load_portal_links_raw(conn)


def get_portal_link(
    *, repo_name: str, milestone_number: int | None = None, issue_number: int | None = None
) -> dict | None:
    """One milestone's or one issue's portal link, or ``None`` if nobody has
    recorded one (#2665). Pass exactly one of ``milestone_number`` /
    ``issue_number``.

    Routes to the daemon when ``board_service`` is set (#2751), mirroring
    :func:`get_gate_a_approval`. A routing failure is swallowed to ``None``
    (see :func:`coord.client.fetch_portal_link`) — "couldn't ask" collapsing
    to "not linked" matches what the CLI already reports for a genuinely
    unlinked target, so a daemon hiccup degrades to the same message rather
    than a traceback.
    """
    if (milestone_number is None) == (issue_number is None):
        raise ValueError(
            "get_portal_link needs exactly one of milestone_number or issue_number"
        )
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_portal_link  # noqa: PLC0415

        return fetch_portal_link(
            svc,
            repo_name,
            milestone_number=milestone_number,
            issue_number=issue_number,
        )
    return _get_portal_link_local(
        repo_name=repo_name, milestone_number=milestone_number, issue_number=issue_number
    )


def _get_portal_link_local(
    *, repo_name: str, milestone_number: int | None, issue_number: int | None
) -> dict | None:
    """Local-DB-only lookup — the daemon's own reader, never routed."""
    for link in list_portal_links():
        if link.get("repo_name") != repo_name:
            continue
        if milestone_number is not None:
            if _as_int(link.get("milestone_number")) == milestone_number:
                return link
        elif _as_int(link.get("issue_number")) == issue_number:
            return link
    return None


def _load_portal_links_raw(conn: sqlite3.Connection) -> list[dict]:
    row = sql.execute(conn,
        "SELECT value FROM board_meta WHERE key = 'portal_links'"
    ).fetchone()
    if row is None:
        return []
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [d for d in data if isinstance(d, dict)]


def delete_portal_link(
    *,
    repo_name: str,
    milestone_number: int | None = None,
    issue_number: int | None = None,
    actor: str = "",
) -> bool:
    """Remove one milestone's or one issue's portal link (#3110) — the
    supported way to clear a bad or stale link.

    Before this existed, clearing a link that was actively mailing a
    customer (#3110's incident: two targets carrying the same submission_id,
    161 duplicate "shipped" emails) meant hand-editing
    ``board_meta.portal_links`` with sqlite on the daemon host. ``coord
    portal unlink`` is the CLI surface for this.

    Pass exactly one of ``milestone_number`` / ``issue_number``, same
    contract as :func:`get_portal_link`. Routes to the daemon when
    ``board_service`` is set, mirroring :func:`save_portal_link` — an
    operator clearing an active flood needs this to work from wherever they
    are, not just the daemon host, and unlike the read-side fetch this is
    deliberately NOT fail-soft on a routing failure (see
    :func:`coord.client.delete_portal_link`): "couldn't ask" must not
    collapse to "cleared" for a destructive, customer-safety-critical write.

    Returns ``True`` if a link was removed, ``False`` if there was nothing
    to remove.
    """
    if (milestone_number is None) == (issue_number is None):
        raise ValueError(
            "delete_portal_link needs exactly one of milestone_number or "
            "issue_number"
        )
    svc = _board_service()
    if svc is not None:
        from coord.client import delete_portal_link as _delete_portal_link_remote  # noqa: PLC0415

        return _delete_portal_link_remote(
            svc,
            repo_name,
            milestone_number=milestone_number,
            issue_number=issue_number,
            actor=actor,
        )
    return _delete_portal_link_local(
        repo_name=repo_name,
        milestone_number=milestone_number,
        issue_number=issue_number,
        actor=actor,
    )


def _delete_portal_link_local(
    *,
    repo_name: str,
    milestone_number: int | None,
    issue_number: int | None,
    actor: str = "",
) -> bool:
    """Local-DB-only delete — the daemon's own writer, mirroring
    :func:`_save_portal_link_local`. Called directly by a same-host CLI
    invocation and by ``coord.serve_app``'s ``DELETE /portal-link`` handler
    for a routed one — the single choke point both paths funnel through, so
    the audit call below fires exactly once per delete regardless of caller.
    """
    if (milestone_number is None) == (issue_number is None):
        raise ValueError(
            "delete_portal_link needs exactly one of milestone_number or "
            "issue_number"
        )
    key = (
        ("ms", repo_name, milestone_number)
        if milestone_number is not None
        else ("issue", repo_name, issue_number)
    )
    conn = get_connection()
    with conn:
        links = _load_portal_links_raw(conn)
        removed = [link for link in links if _link_target_key(link) == key]
        if not removed:
            return False
        remaining = [link for link in links if _link_target_key(link) != key]
        sql.upsert(
            conn,
            "board_meta",
            ["key", "value"],
            ("portal_links", json.dumps(remaining)),
            conflict_columns=["key"],
        )

    removed_link = removed[0]
    _record_audit(
        tier="business",
        category="portal",
        event_type="portal_unlink",
        actor=str(actor or ""),
        repo=repo_name,
        summary=(
            f"unlinked {repo_name} {_link_target_desc(removed_link)} "
            f"(was submission {removed_link.get('submission_id')})"
        ),
        details={
            "milestone_number": milestone_number,
            "issue_number": issue_number,
            "submission_id": removed_link.get("submission_id"),
        },
    )
    return True


def delete_milestone_gate(*, repo_name: str, tracking_issue: int) -> None:
    """Drop a milestone from gate control.

    Local-DB only — called by the daemon's gate tick once the walk reaches a
    terminal gate (:data:`coord.milestone_gate.TERMINAL_GATES`), the gate-record
    analogue of :func:`deregister_milestone_drain`.
    """
    conn = get_connection()
    with conn:
        gates = _load_milestone_gates_raw(conn)
        key = (repo_name, tracking_issue)
        remaining = [
            g for g in gates
            if (g.get("repo_name"), _as_int(g.get("tracking_issue"))) != key
        ]
        sql.upsert(
            conn,
            "board_meta",
            ["key", "value"],
            ("milestone_gates", json.dumps(remaining)),
            conflict_columns=["key"],
        )


# ── #2989: the false-merge audit's terminal marker ──────────────────────────
#
# Sweep (h) of :func:`coord.reconcile.reconcile_board_merges` re-derives
# "did this branch really land" for `status='merged'` rows.  Its candidate
# set was proportional to PROJECT HISTORY (1,302 rows on the drive host,
# growing by one per merge, never shrinking) and it re-probed every one of
# them against GitHub on the daemon's 30s tick — 97% of a reconcile pass's
# `gh` calls, and the generator behind the fleet-wide secondary rate
# limiting #2809/#2858/#2934/#2977 all treated symptomatically.
#
# A row whose audit came back CLEAN is clean forever: the branch was
# deleted after a real merge, or a merged PR sits at its exact tip, or its
# commits are already an ancestor of base, or its changed files are
# byte-identical on base.  None of those can un-happen for a row that is
# already terminal.  Recording the verdict makes the candidate set
# proportional to *unaudited* merges — bounded by recent throughput — which
# is the same discipline `coord.gate_snapshot`'s refresh already states
# ("merged history is never refreshed").
#
# Stored as a JSON list of assignment_ids under one board_meta key, in the
# same seam as `milestone_drains`/`milestone_gates` above.  Local-DB only:
# the only callers are the daemon's own reconcile tick and a `coord
# reconcile-merges` CLI run, both of which execute against the canonical DB
# (a thin client's `coord reconcile-merges` reroutes to the daemon before
# reaching this code).  Fail-open at both ends — a read or write problem
# degrades to "re-probe next pass", never to a wrong verdict.

_FALSE_MERGE_AUDIT_CLEAN_KEY = "false_merge_audit_clean"

# Cap on the persisted clean-verdict list.  It is append-only and bounded
# only by total merge history, so trim it the way a ring buffer would: the
# most recently confirmed rows are the ones a repeat pass would otherwise
# re-probe first.  Dropping the tail is safe — a forgotten row just gets
# re-audited once and re-marked.
_FALSE_MERGE_AUDIT_CLEAN_MAX = 5000


def load_false_merge_audit_clean() -> set[str]:
    """Return assignment_ids whose false-merge audit already came back clean.

    Fails open to an empty set on any read problem — the caller then simply
    re-probes, which is correct-but-slower, never wrong.
    """
    try:
        conn = get_connection()
        row = sql.execute(
            conn,
            "SELECT value FROM board_meta WHERE key = ?",
            (_FALSE_MERGE_AUDIT_CLEAN_KEY,),
        ).fetchone()
    except Exception:  # noqa: BLE001 — advisory cache, never load-bearing
        return set()
    if row is None:
        return set()
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {str(x) for x in data if isinstance(x, (str, int))}


def mark_false_merge_audit_clean(assignment_ids: Iterable[str]) -> None:
    """Record *assignment_ids* as permanently audited-clean (idempotent).

    Never raises — this is an optimisation marker, and a board that cannot
    persist it must still reconcile correctly (just without the speedup).
    """
    new = {str(a) for a in assignment_ids if a}
    if not new:
        return
    try:
        conn = get_connection()
        with conn:
            existing = load_false_merge_audit_clean()
            merged = existing | new
            if merged == existing:
                return
            # Keep insertion order stable-ish (old first, newly-confirmed
            # last) so the trim below drops the oldest confirmations.
            ordered = [a for a in existing if a in merged]
            ordered += [a for a in new if a not in existing]
            if len(ordered) > _FALSE_MERGE_AUDIT_CLEAN_MAX:
                ordered = ordered[-_FALSE_MERGE_AUDIT_CLEAN_MAX:]
            sql.upsert(
                conn,
                "board_meta",
                ["key", "value"],
                (_FALSE_MERGE_AUDIT_CLEAN_KEY, json.dumps(ordered)),
                conflict_columns=["key"],
            )
    except Exception:  # noqa: BLE001 — advisory cache, never load-bearing
        return


_FALSE_MERGE_AUDIT_LAST_RUN_KEY = "false_merge_audit_last_run"


def get_false_merge_audit_last_run() -> float:
    """Epoch seconds of the last throttled false-merge audit, 0.0 if never."""
    try:
        conn = get_connection()
        row = sql.execute(
            conn,
            "SELECT value FROM board_meta WHERE key = ?",
            (_FALSE_MERGE_AUDIT_LAST_RUN_KEY,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return 0.0
    if row is None:
        return 0.0
    try:
        return float(row["value"])
    except (TypeError, ValueError):
        return 0.0


def set_false_merge_audit_last_run(when: float) -> None:
    """Stamp the last throttled false-merge audit run. Never raises."""
    try:
        conn = get_connection()
        with conn:
            sql.upsert(
                conn,
                "board_meta",
                ["key", "value"],
                (_FALSE_MERGE_AUDIT_LAST_RUN_KEY, repr(float(when))),
                conflict_columns=["key"],
            )
    except Exception:  # noqa: BLE001
        return


# ── #1630: fleet-health aggregation ─────────────────────────────────────────
# Local-DB only, like list_milestone_drains above — the only writer is the
# daemon's own health-poll tick (coord.serve_app), which always runs
# against the canonical DB directly, and the only reader is the /board
# handler on that same daemon.  A thin client never calls these; it reads
# the aggregated snapshot the daemon already embedded in /board's JSON body
# (the normal board read path the issue's acceptance bar requires).


def save_machine_health(
    machine_name: str,
    *,
    state: str,
    reason: str = "",
    latency_ms: float | None,
    health: dict | None,
    received_at: float,
) -> None:
    """Upsert one machine's latest health snapshot.

    ``received_at`` is stamped by the caller (the daemon's own clock at poll
    time) — never derived from anything the agent self-reports — so a
    machine that stops responding but whose last-known payload still has an
    old ``checked_at`` inside it cannot be mistaken for "just polled".
    ``health`` is the agent's own H-1 report dict (``{"schema":1,
    "checked_at":..., "results": [...]}"``) when the agent is reachable and
    new enough to report one; ``None`` for an unreachable machine or an
    agent too old to have this feature (forward/backward compatible: an old
    agent's /health with no ``"health"`` key just means ``health=None`` here).
    """
    conn = get_connection()
    with conn:
        sql.execute(conn,
            """
            INSERT INTO machine_health
                (machine_name, state, reason, latency_ms, health_json, received_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(machine_name) DO UPDATE SET
                state=excluded.state,
                reason=excluded.reason,
                latency_ms=excluded.latency_ms,
                health_json=excluded.health_json,
                received_at=excluded.received_at
            """,
            (
                machine_name,
                state,
                reason,
                latency_ms,
                json.dumps(health) if health is not None else None,
                received_at,
            ),
        )


def load_machine_health() -> dict[str, dict]:
    """Every machine's latest health snapshot, keyed by machine name.

    Each value: ``{"state": ..., "reason": ..., "latency_ms": ...,
    "received_at": ..., "health": <dict | None>}``.  A machine with no row
    yet (daemon never polled it — e.g. right after a fresh install) is
    simply absent; callers must treat "absent" the same as "state=unknown",
    never as healthy (#1485's whole failure mode).
    """
    conn = get_connection()
    rows = sql.execute(conn,
        "SELECT machine_name, state, reason, latency_ms, health_json, received_at "
        "FROM machine_health"
    ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        out[r["machine_name"]] = {
            "state": r["state"],
            "reason": r["reason"] or "",
            "latency_ms": r["latency_ms"],
            "received_at": r["received_at"],
            "health": _json_loads(r["health_json"]) if r["health_json"] else None,
        }
    return out


def _infer_review_state(board: Board, conn: sqlite3.Connection) -> None:
    """Set review_state on completed work assignments from their linked reviews.

    Thin SQLite wrapper: fetch the review rows + notified ids, then delegate to
    the storage-neutral core (``coord._board_mapping.infer_review_state``) so the
    daemon/client path applies the identical logic (#584).
    """
    review_rows = sql.execute(conn,
        "SELECT assignment_id, review_of_assignment_id, status FROM assignments "
        "WHERE type = 'review' AND review_of_assignment_id IS NOT NULL"
    ).fetchall()
    notified_rows = sql.execute(conn, "SELECT assignment_id FROM notifications").fetchall()
    notified_ids = {r["assignment_id"] for r in notified_rows}
    _infer_review_state_core(board, review_rows, notified_ids)


def update_issue_labels(repo_name: str, issue_number: int, labels: list[str]) -> bool:
    """Update the issues cache's labels after a GitHub label change — routes to
    the daemon when ``board_service`` is set (#601), else writes the local DB.

    On a thin client the local DB is retired, so `coord ready`/`backlog`/`refine`/
    `track` changing a label would otherwise never reach the daemon's issues
    table and the TUI Pipeline (which reads it) wouldn't reflect the move.
    """
    svc = _board_service()
    resp = _route_issue_patch(
        svc,
        repo_name,
        issue_number,
        {"labels": labels},
        rpc_endpoint="/issue-labels",
        rpc_payload={
            "repo_name": repo_name, "issue_number": issue_number, "labels": labels,
        },
    )
    if resp is not None:
        return bool(resp.get("updated"))
    return _update_issue_labels_local(repo_name, issue_number, labels)


def _update_issue_labels_local(
    repo_name: str, issue_number: int, labels: list[str]
) -> bool:
    """Update the local ``issues`` row's labels column after a successful
    GitHub label change.

    Returns ``True`` when a row was updated, ``False`` when no row matched (the
    issue isn't in the local cache yet — it'll be inserted on the next sync; not
    an error here) **or** when a lock outlasted the retry budget (#2846, see
    below) — both self-heal on the next sync, so callers can't and shouldn't
    tell them apart.  Does not touch ``state`` or ``synced_at`` — only ``labels``.

    #2846: this is the seam both ``/issue-labels`` (this function called
    directly) and ``_apply_issue_labels_local``'s ``/issue-label`` (the GitHub
    write already landed there) route their cache-mirror write through — same
    shape as the sibling mirrors #2689 guarded. ``retry_on_locked`` absorbs
    transient contention (a concurrent writer elsewhere in the daemon, not a
    real bug); if it's still locked after the retry budget, log loudly and
    report "no row touched" rather than raising a 503 that would read as
    "nothing happened" when the label change already happened upstream.
    """
    def _write() -> int:
        conn = get_connection()
        cursor = sql.execute(conn,
            "UPDATE issues SET labels = ? WHERE repo_name = ? AND number = ?",
            (json.dumps(sorted(set(labels))), repo_name, issue_number),
        )
        conn.commit()
        return cursor.rowcount

    try:
        rowcount = retry_on_locked(_write)
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        if not is_lock_contention_error(exc):
            raise
        _log.error(
            "#2846: cache mirror for issue %s#%s label update hit a lock "
            "that never cleared after retrying; the upstream label change "
            "already happened, so not failing the call — the cache row "
            "will catch up on the next sync: %s",
            repo_name, issue_number, exc,
        )
        return False
    return rowcount > 0


def get_cached_issue_labels(repo_name: str, issue_number: int) -> list[str] | None:
    """Return the local cache's label list for an issue, or ``None`` if the
    issue isn't cached (or its ``labels`` column can't be parsed).

    Read-only lookup against the local ``issues`` table — never calls GitHub.
    Used to compute an accurate before/after delta for CLI echo messages
    (e.g. ``coord issue label``'s "labels updated: +{...} -{...}" summary),
    since ``apply_issue_labels`` only returns the post-change label set.
    """
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT labels FROM issues WHERE repo_name = ? AND number = ?",
        (repo_name, issue_number),
    ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["labels"] or "[]")
    except (json.JSONDecodeError, TypeError):
        return None


def get_cached_issue_state(repo_name: str, issue_number: int) -> str | None:
    """Return the local cache's ``"open"``/``"closed"`` reading for an
    issue, or ``None`` if the issue isn't cached.

    Read-only lookup against the local ``issues`` table — never calls
    GitHub — mirroring :func:`get_cached_issue_labels` exactly. Used by
    #3376's dispatch-liveness precondition (`coord.dispatch_liveness.
    check_dispatch_liveness`) to answer "is this issue already closed"
    without a live GitHub round-trip on every retry/reassign decision.

    ``None`` means "unknown", not "open" — either the issue was never
    synced at all, or (per :func:`_upsert_open_issues_local`'s 7-day
    prune) it closed more than a week ago and its cache row has since been
    reclaimed. A caller must treat ``None`` as "don't refuse", the same
    "no evidence supplied is not a refusal" posture every other structural
    gate in this codebase takes (see `coord.machine_fault.
    classify_machine_fault`) — never as "confirmed open".
    """
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT state FROM issues WHERE repo_name = ? AND number = ?",
        (repo_name, issue_number),
    ).fetchone()
    if row is None:
        return None
    return row["state"] or None


def apply_issue_labels(
    repo_name: str,
    issue_number: int,
    *,
    add: set[str],
    remove: set[str],
    repo_github: str | None = None,
) -> tuple[list[str], bool]:
    """Add and/or remove arbitrary labels on an issue through the seam (#802).

    Routes to the daemon (``PATCH /issue/{repo}/{n}`` since #1946, falling
    back to ``POST /issue-label`` against a daemon that predates #1944) when
    ``board_service`` is set, else writes locally. Returns
    ``(new_labels, changed)`` where ``changed`` is ``True`` when at least one
    label was added or removed.

    Tolerates already-present ``add`` labels and already-absent ``remove``
    labels (idempotent — no error raised). Updates the local ``issues``
    cache so the TUI reflects the change without waiting for ``coord sync``.

    With *both* sets empty the resource route applies no label mutation and so
    reports no label set, and this returns ``([], False)`` rather than
    ``(current_labels, False)``. No caller reads ``new_labels`` when
    ``changed`` is false, and both CLI entry points reject an empty
    add+remove before reaching here, so the two are interchangeable — but the
    ``changed`` half, which callers *do* branch on, is identical either way.
    """
    svc = _board_service()
    resp = _route_issue_patch(
        svc,
        repo_name,
        issue_number,
        {
            "add_labels": sorted(add),
            "remove_labels": sorted(remove),
            "repo_github": repo_github,
        },
        rpc_endpoint="/issue-label",
        rpc_payload={
            "repo_name": repo_name,
            "issue_number": issue_number,
            "add": sorted(add),
            "remove": sorted(remove),
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        # `labels`/`labels_changed` on the resource route, `labels`/`changed`
        # on the RPC one; read both so a deploy-lag fallback is invisible here.
        changed = resp.get("labels_changed")
        if changed is None:
            changed = resp.get("changed")
        return resp.get("labels") or [], bool(changed)
    return _apply_issue_labels_local(
        repo_name, issue_number,
        add=add, remove=remove,
        repo_github=repo_github,
    )


def _apply_issue_labels_local(
    repo_name: str,
    issue_number: int,
    *,
    add: set[str],
    remove: set[str],
    repo_github: str | None = None,
) -> tuple[list[str], bool]:
    """Backend adapter: write the label change to GitHub then mirror the new
    label set into the local ``issues`` cache.

    Returns ``(new_labels, changed)``; callers that need no-op detection use
    ``changed``. This is the seam endpoint the daemon calls directly — it
    never recurses back out over HTTP.
    """
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    new_labels, changed = github_ops.change_issue_labels(
        slug, issue_number, add=add, remove=remove
    )

    # #2689 / #2846: the GitHub label write above already landed and is
    # irreversible. The retry-then-log-and-swallow lock-contention guard now
    # lives inside `_update_issue_labels_local` itself (shared with the
    # `/issue-labels` plural endpoint's direct caller, which had the same gap
    # unguarded) — so this call site no longer needs its own wrapper.
    _update_issue_labels_local(repo_name, issue_number, new_labels)
    return new_labels, changed


def create_issue(
    repo_name: str,
    title: str,
    body: str,
    *,
    labels: list[str] | None = None,
    repo_github: str | None = None,
) -> dict:
    """Create a new GitHub issue through the issue-tracker seam (#802).

    Routes to the daemon (``POST /issue-create``) when ``board_service`` is
    set, else creates locally. Returns a dict with ``number`` and ``url``.
    Also inserts the new issue into the local ``issues`` cache so the TUI
    reflects it on the next refresh without waiting for ``coord sync``.
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/issue-create",
        {
            "repo_name": repo_name,
            "title": title,
            "body": body,
            "labels": labels or [],
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return resp
    return _create_issue_local(
        repo_name, title, body, labels=labels, repo_github=repo_github
    )


def _create_issue_local(
    repo_name: str,
    title: str,
    body: str,
    *,
    labels: list[str] | None = None,
    repo_github: str | None = None,
) -> dict:
    """Backend adapter: create the issue on GitHub then insert it into the
    local ``issues`` cache so the TUI sees it immediately.

    Returns ``{"number": N, "url": "..."}``. This is the seam endpoint the
    daemon calls directly — it never recurses back out over HTTP.
    """
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    result = github_ops.create_issue(slug, title, body, labels=labels or [])

    # Mirror the new issue into the local cache (best-effort in intent — the
    # GitHub write above is authoritative and a missing row just gets filled
    # on the next sync — but the SQL itself stays unguarded against real bugs:
    # a typo/schema-drift error in this hand-written SQL should still surface,
    # not vanish behind a bare except).
    #
    # #2689: the GitHub write above already landed and is irreversible — a
    # 503 here used to read to the caller as "nothing happened," and the
    # natural response (retry) filed a duplicate issue. `retry_on_locked`
    # absorbs transient lock contention (a concurrent writer elsewhere in the
    # daemon, not a real bug); if it's still locked after the retry budget,
    # log loudly and return the already-created result anyway rather than
    # raising — the missing cache row self-heals on the next sync, but a
    # duplicate GitHub issue does not.
    conn = get_connection()

    def _write() -> None:
        sql.execute(conn,
            """
            INSERT INTO issues
                (repo_name, number, title, body, state, labels, synced_at,
                 milestone_number, milestone_title)
            VALUES (?, ?, ?, ?, 'open', ?, ?, NULL, NULL)
            ON CONFLICT (repo_name, number) DO UPDATE SET
                title     = excluded.title,
                body      = excluded.body,
                state     = 'open',
                labels    = excluded.labels,
                synced_at = excluded.synced_at
            """,
            (
                repo_name,
                result["number"],
                title,
                body,
                json.dumps(sorted(labels or [])),
                time.time(),
            ),
        )
        conn.commit()

    try:
        retry_on_locked(_write)
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        if not is_lock_contention_error(exc):
            raise
        _log.error(
            "#2689: cache mirror for newly-created issue %s#%s hit a lock "
            "that never cleared after retrying; GitHub issue creation already "
            "succeeded, so not failing the call — the cache row will catch "
            "up on the next sync: %s",
            repo_name, result.get("number"), exc,
        )
    return result


def get_issue_test_mode(repo_name: str, issue_number: int) -> str | None:
    """Return the test-mode policy for an issue from the issues cache.

    Reads the ``test-mode:smoke`` / ``test-mode:auto`` label from the ``issues``
    table row.  Returns ``"smoke"``, ``"auto"``, or ``None`` (no label set — the
    caller should treat ``None`` as *old behaviour*, i.e. respect
    ``smoke_tests.auto_queue`` from the config).

    Does not call GitHub directly.  The cache is kept current by
    ``github_ops.set_test_mode_label``, so the value is fresh whenever the TUI
    has dispatched a headless session after #685.

    **Daemon-aware (#906):** reads from the daemon when a ``board_service`` is
    configured.  This function's caller,
    ``coord.reconcile.reconcile()`` (not the similarly-named, genuinely
    daemon-tick-only ``reconcile_completed_assignments()`` — an earlier
    version of this docstring conflated the two), is reached unconditionally
    from the thin-client-reachable ``coord resume`` command
    (``coord/commands/lifecycle.py``). Without daemon routing, a thin client's
    empty local ``issues`` table would return ``None`` here and silently
    auto-dispatch a headless smoke test for an issue explicitly labeled
    ``test-mode:smoke``. Fails-OPEN on error (returns ``None``, same as "no
    label set" — matches pre-#906 local-DB-miss behaviour).

    **#1946:** that read is now ``GET /issue/{repo}/{n}`` plus
    :func:`coord.models.test_mode_from_labels`, replacing the deprecated
    ``POST /issue-test-mode``.  The policy is *derived from labels* in exactly
    one place (#2024) — moving the derivation client-side keeps it that way
    rather than adding a second reading of the same labels on the wire, which
    is why #1944 pointed this route at the resource GET instead of giving it
    a PATCH shape.  A ``None`` row (unknown issue, or a daemon predating the
    endpoint) falls through to the local read, same as the old fail-open path.
    """
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_issue  # noqa: PLC0415

            row = fetch_issue(svc, repo_name, issue_number)
            if row is not None:
                labels = row.get("labels")
                if isinstance(labels, str):
                    # #1849 types this `list[str]` on the wire, but the column
                    # underneath is JSON TEXT. Decode defensively: handed a raw
                    # string, `test_mode_from_labels` iterates it CHARACTERWISE
                    # and quietly answers None — which reads as "no policy set"
                    # and would auto-dispatch a headless smoke test for an issue
                    # explicitly labeled `test-mode:smoke`. That is the #906 bug
                    # this function exists to prevent, so it must not come back
                    # through a shape mismatch.
                    labels = json.loads(labels or "[]")
                return test_mode_from_labels(labels)
        except Exception:  # noqa: BLE001 — fail-open; caller respects auto_queue
            _log.warning(
                "#906: get_issue_test_mode: daemon read failed for %s#%s, using local",
                repo_name, issue_number,
            )
    return _get_issue_test_mode_local(repo_name, issue_number)


def _get_issue_test_mode_local(repo_name: str, issue_number: int) -> str | None:
    """Local-DB read for :func:`get_issue_test_mode`.

    Called directly by the daemon endpoint so it never re-routes back over HTTP.
    """
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT labels FROM issues WHERE repo_name = ? AND number = ?",
        (repo_name, issue_number),
    ).fetchone()
    if row is None:
        return None
    try:
        labels: list[str] = json.loads(row["labels"] or "[]")
    except (json.JSONDecodeError, TypeError):
        return None
    # #2024: the label→policy reading lives in `coord.models` (imported at
    # module scope above, alongside this file's other `coord.models` names)
    # so the DRIVER's copy of it (`coord.drive_state.project`, which reads the
    # same labels off the `/board` payload) can never drift from the
    # DISPATCHER's.
    return test_mode_from_labels(labels)


def edit_issue_content(
    repo_name: str,
    issue_number: int,
    *,
    title: str | None = None,
    body: str | None = None,
    repo_github: str | None = None,
) -> bool:
    """Edit an issue's title and/or body through the issue-tracker seam.

    Routes to the daemon (`POST /issue-edit`) when ``board_service`` is set,
    else writes locally. The actual TRACKER write (GitHub via `gh` today;
    GitLab / bare-DB-as-tracker later) lives in the ``_local`` impl, so the
    backend stays behind one seam — the same boundary the chat-about-issue
    session edits through, never raw `gh`.

    Returns True when something was written, False on a no-op (no fields given).
    """
    svc = _board_service()
    resp = _route_issue_patch(
        svc,
        repo_name,
        issue_number,
        {"title": title, "body": body, "repo_github": repo_github},
        rpc_endpoint="/issue-edit",
        rpc_payload={
            "repo_name": repo_name,
            "issue_number": issue_number,
            "title": title,
            "body": body,
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return bool(resp.get("updated"))
    return _edit_issue_content_local(
        repo_name, issue_number, title=title, body=body, repo_github=repo_github
    )


def write_milestone(
    repo_name: str,
    *,
    number: int | None = None,
    title: str | None = None,
    description: str | None = None,
    due_on: str | None = None,
    repo_github: str | None = None,
) -> dict:
    """Create or edit a GitHub milestone through the milestone-tracker seam
    (#645, mirrors ``edit_issue_content``).

    Routes to the daemon (``POST /milestone-edit``) when ``board_service`` is
    set, else writes locally. ``number=None`` **creates** a new milestone;
    ``number=<int>`` **edits** an existing one — the same shape as
    ``coord milestone create``/``coord milestone edit``. Returns the
    milestone's JSON dict (``number``, ``title``, ``description``,
    ``due_on``, ...) from the tracker backend.
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/milestone-edit",
        {
            "repo_name": repo_name,
            "number": number,
            "title": title,
            "description": description,
            "due_on": due_on,
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return resp
    return _write_milestone_local(
        repo_name,
        number=number,
        title=title,
        description=description,
        due_on=due_on,
        repo_github=repo_github,
    )


def _write_milestone_local(
    repo_name: str,
    *,
    number: int | None = None,
    title: str | None = None,
    description: str | None = None,
    due_on: str | None = None,
    repo_github: str | None = None,
) -> dict:
    """Backend adapter (GitHub today): create or edit a milestone via
    ``github_ops``.

    Unlike ``_edit_issue_content_local`` there is no local cache row to
    mirror — per #645's store decision, milestones stay GitHub-native and
    the DB remains a read-cache of ``issues.milestone_number/title`` only
    (no new write tables). Raises ``ValueError`` when creating without a
    title (mirrors the CLI's own required-field validation, so a daemon
    thin-client call that skips the CLI still fails loudly instead of
    silently calling ``gh api`` with a blank title).
    """
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    if number is None:
        if not (title or "").strip():
            raise ValueError("creating a milestone requires a title")
        return github_ops.create_milestone(
            slug, title, description=description, due_on=due_on
        )
    return github_ops.edit_milestone(
        slug, number, title=title, description=description, due_on=due_on
    )


def _edit_issue_content_local(
    repo_name: str,
    issue_number: int,
    *,
    title: str | None = None,
    body: str | None = None,
    repo_github: str | None = None,
) -> bool:
    """Backend adapter (GitHub today): write the issue's title/body to the
    tracker, then mirror it into the local ``issues`` cache so the TUI reflects
    the edit on its next refresh without waiting for a full `coord sync`."""
    if title is None and body is None:
        return False
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    github_ops.edit_issue(slug, issue_number, title=title, body=body)

    # Mirror into the cache (best-effort: the tracker write above is
    # authoritative; a missing cache row just gets filled on the next sync).
    #
    # #2689: same shape as `_create_issue_local` — the GitHub write above is
    # irreversible and already landed, so a lock that outlasts the retry
    # budget must not turn into a 503 that reads as "nothing happened."
    conn = get_connection()
    sets: list[str] = []
    params: list[object] = []
    if title is not None:
        sets.append("title = ?")
        params.append(title)
    if body is not None:
        sets.append("body = ?")
        params.append(body)
    params.extend([repo_name, issue_number])

    def _write() -> None:
        sql.execute(conn,
            f"UPDATE issues SET {', '.join(sets)} WHERE repo_name = ? AND number = ?",
            tuple(params),
        )
        conn.commit()

    try:
        retry_on_locked(_write)
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        if not is_lock_contention_error(exc):
            raise
        _log.error(
            "#2689: cache mirror for edited issue %s#%s hit a lock that "
            "never cleared after retrying; the GitHub edit already "
            "succeeded, so not failing the call — the cache row will catch "
            "up on the next sync: %s",
            repo_name, issue_number, exc,
        )
    return True


def assign_issue_milestone(
    repo_name: str,
    issue_number: int,
    milestone_number: int,
    *,
    milestone_title: str | None = None,
    repo_github: str | None = None,
) -> None:
    """Assign *milestone_number* to *issue_number* through the issue-tracker seam.

    Routes to the daemon (``POST /issue-milestone``) when ``board_service`` is
    set, else writes locally. Also updates the local ``issues`` cache
    ``milestone_number`` / ``milestone_title`` columns so the TUI reflects the
    change on its next refresh without waiting for ``coord sync``.

    The caller is responsible for resolving *milestone_title* when only a number
    is given (``coord milestone assign`` does this before calling here so the
    cache can be fully populated).
    """
    svc = _board_service()
    resp = _route_issue_patch(
        svc,
        repo_name,
        issue_number,
        {
            # `milestone` is both the assign and the clear field: an explicit
            # None CLEARS (that is `unassign_issue_milestone`'s payload), so
            # this relies on the declared `milestone_number: int` — every
            # caller resolves a real number first (`coord milestone assign`
            # looks the milestone up before calling here).
            "milestone": milestone_number,
            "milestone_title": milestone_title,
            "repo_github": repo_github,
        },
        rpc_endpoint="/issue-milestone",
        rpc_payload={
            "repo_name": repo_name,
            "issue_number": issue_number,
            "milestone_number": milestone_number,
            "milestone_title": milestone_title,
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return
    _assign_issue_milestone_local(
        repo_name, issue_number, milestone_number,
        milestone_title=milestone_title, repo_github=repo_github,
    )


def _assign_issue_milestone_local(
    repo_name: str,
    issue_number: int,
    milestone_number: int,
    *,
    milestone_title: str | None = None,
    repo_github: str | None = None,
) -> None:
    """Backend adapter (GitHub today): assign the milestone via ``github_ops``,
    then mirror the updated ``milestone_number`` / ``milestone_title`` into the
    local ``issues`` cache so the TUI reflects the change on its next refresh
    without waiting for ``coord sync``.

    The daemon endpoint (``POST /issue-milestone``) calls this function directly —
    it never recurses back out over HTTP.
    """
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    github_ops.assign_issue_milestone(slug, issue_number, milestone_number)

    # Mirror into the cache (best-effort in intent — the tracker write above is
    # authoritative; a missing cache row just gets filled on the next sync).
    #
    # #2689: same shape as `_create_issue_local` — the tracker write above is
    # irreversible and already landed, so a lock that outlasts the retry
    # budget must not fail the call.
    conn = get_connection()

    def _write() -> None:
        sql.execute(conn,
            "UPDATE issues SET milestone_number = ?, milestone_title = ?"
            " WHERE repo_name = ? AND number = ?",
            (milestone_number, milestone_title, repo_name, issue_number),
        )
        conn.commit()

    try:
        retry_on_locked(_write)
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        if not is_lock_contention_error(exc):
            raise
        _log.error(
            "#2689: cache mirror for milestone assignment on %s#%s hit a "
            "lock that never cleared after retrying; the tracker write "
            "already succeeded, so not failing the call — the cache row "
            "will catch up on the next sync: %s",
            repo_name, issue_number, exc,
        )


def unassign_issue_milestone(
    repo_name: str,
    issue_number: int,
    *,
    repo_github: str | None = None,
) -> None:
    """Clear *issue_number*'s milestone through the issue-tracker seam (#1003).

    The counterpart to :func:`assign_issue_milestone` — routes to the daemon
    (``POST /issue-milestone-remove``) when ``board_service`` is set, else
    writes locally. Also clears the local ``issues`` cache
    ``milestone_number``/``milestone_title`` columns so the TUI reflects the
    change on its next refresh without waiting for ``coord sync``.
    """
    svc = _board_service()
    resp = _route_issue_patch(
        svc,
        repo_name,
        issue_number,
        # An explicit `null` is what CLEARS the milestone; omitting the key
        # would mean "leave it alone" (rest_schema: absent is not null).
        {"milestone": None, "repo_github": repo_github},
        rpc_endpoint="/issue-milestone-remove",
        rpc_payload={
            "repo_name": repo_name,
            "issue_number": issue_number,
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return
    _unassign_issue_milestone_local(repo_name, issue_number, repo_github=repo_github)


def _unassign_issue_milestone_local(
    repo_name: str,
    issue_number: int,
    *,
    repo_github: str | None = None,
) -> None:
    """Backend adapter (GitHub today): clear the milestone via ``github_ops``,
    then mirror the clear into the local ``issues`` cache, mirroring
    ``_assign_issue_milestone_local``.

    The daemon endpoint (``POST /issue-milestone-remove``) calls this function
    directly — it never recurses back out over HTTP.
    """
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    github_ops.unassign_issue_milestone(slug, issue_number)

    # #2689: same shape as `_assign_issue_milestone_local` — the tracker
    # write above is irreversible and already landed, so a lock that
    # outlasts the retry budget must not fail the call.
    conn = get_connection()

    def _write() -> None:
        sql.execute(conn,
            "UPDATE issues SET milestone_number = NULL, milestone_title = NULL"
            " WHERE repo_name = ? AND number = ?",
            (repo_name, issue_number),
        )
        conn.commit()

    try:
        retry_on_locked(_write)
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        if not is_lock_contention_error(exc):
            raise
        _log.error(
            "#2689: cache mirror for milestone removal on %s#%s hit a lock "
            "that never cleared after retrying; the tracker write already "
            "succeeded, so not failing the call — the cache row will catch "
            "up on the next sync: %s",
            repo_name, issue_number, exc,
        )


def close_issue(
    repo_name: str,
    issue_number: int,
    *,
    comment: str | None = None,
    repo_github: str | None = None,
    force: bool = False,
) -> None:
    """Close an issue through the issue-tracker seam (#1003, mirrors
    ``edit_issue_content``).

    Routes to the daemon (``PATCH /issue/{repo}/{n}`` with ``state:
    "closed"`` since #1946, falling back to ``POST /issue-close`` against a
    daemon that predates #1944) when ``board_service`` is set, else writes
    locally. The actual TRACKER write (GitHub via ``gh`` today) lives in the
    ``_local`` impl, so the backend stays behind one seam — the "Close /
    archive plan" Plans-panel action never calls raw ``gh``.

    #1196: *force* threads through to ``github_ops.close_issue``'s
    open-children guard — ``False`` (the default) refuses to close an issue
    that still has open children; pass ``True`` (CLI: ``--force``) to
    override, mirroring the ``--force-merge`` precedent. On the daemon path,
    a refusal comes back as HTTP 409 and is converted back into
    :class:`coord.github_ops.IssueHasOpenChildrenError` here (mirroring the
    400/503 conversion in ``coord.issue_store``) so callers see the same
    clean exception regardless of whether the write happened locally or was
    routed to the daemon.
    """
    svc = _board_service()
    if svc is not None:
        from coord.github_ops import IssueHasOpenChildrenError  # noqa: PLC0415
        import httpx  # noqa: PLC0415

        try:
            _route_issue_patch(
                svc,
                repo_name,
                issue_number,
                {
                    "state": "closed",
                    "comment": comment,
                    "repo_github": repo_github,
                    "force": force,
                },
                rpc_endpoint="/issue-close",
                rpc_payload={
                    "repo_name": repo_name,
                    "issue_number": issue_number,
                    "comment": comment,
                    "repo_github": repo_github,
                    "force": force,
                },
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 409:
                try:
                    detail = exc.response.json().get("detail") or str(exc)
                except Exception:  # noqa: BLE001
                    detail = str(exc)
                raise IssueHasOpenChildrenError(detail) from exc
            raise
        return
    _close_issue_local(
        repo_name, issue_number, comment=comment, repo_github=repo_github, force=force,
    )


def _close_issue_local(
    repo_name: str,
    issue_number: int,
    *,
    comment: str | None = None,
    repo_github: str | None = None,
    force: bool = False,
) -> None:
    """Backend adapter (GitHub today): close the issue via ``github_ops``.

    The daemon endpoint (``POST /issue-close``) calls this function directly
    — it never recurses back out over HTTP. Best-effort cache mirror is
    skipped here (unlike the milestone helpers): the local ``issues`` cache
    only tracks *open* issues (see ``upsert_open_issues``), so a closed issue
    is dropped from it on the next ``coord sync`` rather than updated in
    place.
    """
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    github_ops.close_issue(slug, issue_number, comment=comment, force=force)


def comment_on_issue(
    repo_name: str,
    issue_number: int,
    body: str,
    *,
    repo_github: str | None = None,
) -> None:
    """Post a plain comment on an issue through the issue-tracker seam
    (#2643, mirrors ``close_issue``).

    Routes to the daemon (``POST /issue-comment``) when ``board_service`` is
    set, else writes locally. The actual TRACKER write (GitHub via ``gh``
    today) lives in the ``_local`` impl, so the backend stays behind one
    seam.

    Unlike ``close_issue``/``reopen_issue``, this never touches issue state
    — an open issue stays open, a closed issue stays closed. It's the
    state-free write those two lack a standalone route for: previously the
    only way to post a comment without a close/reopen was
    ``close_issue(..., comment=...)`` on an *already-closed* issue (the close
    itself no-ops, but the comment still posts) — that trick doesn't exist
    for an open issue.
    """
    svc = _board_service()
    resp = _route_issue_comment(
        svc,
        repo_name,
        issue_number,
        {"action": "post", "body": body, "repo_github": repo_github},
        rpc_endpoint="/issue-comment",
        rpc_payload={
            "repo_name": repo_name,
            "issue_number": issue_number,
            "body": body,
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return
    _comment_on_issue_local(repo_name, issue_number, body, repo_github=repo_github)


def upsert_issue_comment(
    repo_name: str,
    issue_number: int,
    body: str,
    *,
    repo_github: str | None = None,
) -> None:
    """Post *body* on *issue_number* — OR, when a comment already exists on
    that issue carrying the SAME ``coord:event=...`` marker, edit that
    comment in place instead of appending a duplicate (#2109).

    Keyed purely on the marker's ``event=`` field (parsed straight back off
    *body* itself via :func:`coord.comments.parse_coord_comment_marker`),
    scoped to this one issue's own comments — a second merge of the same
    issue (a fix-1/retry landing a second branch) updates the standing
    verification note rather than piling up a new one each time.

    Routes to the daemon (``POST /issue-comments``, ``action="upsert"``)
    when ``board_service`` is set — mirroring ``record_issue_comment_
    capture``'s routing, since this (like that write) needs the SAME
    ``/issue-comments`` RPC shape rather than ``comment_on_issue``'s
    resource-addressable ``/issue-comment`` — else writes locally.
    """
    svc = _board_service()
    resp = _route_issue_comment(
        svc,
        repo_name,
        issue_number,
        {"action": "upsert", "body": body, "repo_github": repo_github},
        rpc_endpoint="/issue-comments",
        rpc_payload={
            "action": "upsert",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "body": body,
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return
    _upsert_issue_comment_local(repo_name, issue_number, body, repo_github=repo_github)


def _upsert_issue_comment_local(
    repo_name: str,
    issue_number: int,
    body: str,
    *,
    repo_github: str | None = None,
) -> None:
    """Backend adapter (GitHub today): see :func:`upsert_issue_comment`.

    Scans the issue's OWN live comments (``github_ops.get_issue_comments``)
    for one carrying the identical marker ``event=`` — not the local
    ``issue_comments`` DB mirror, so this is correct even against a comment
    some other coord instance (or an earlier process on this same machine)
    posted. Falls back to a plain post when no marker is found on *body*,
    no existing comment matches, or the scan itself fails — never blocks
    the write.
    """
    from coord import github_ops  # noqa: PLC0415
    from coord.comments import parse_coord_comment_marker  # noqa: PLC0415

    slug = repo_github or repo_name
    marker = parse_coord_comment_marker(body)
    event = marker.get("event") if marker else None
    existing_id: int | None = None
    if event:
        try:
            for c in github_ops.get_issue_comments(slug, issue_number):
                m = parse_coord_comment_marker(c.get("body") or "")
                if m and m.get("event") == event:
                    cid = github_ops.parse_comment_id(c.get("url") or "")
                    if cid is not None:
                        existing_id = cid
                        break
        except Exception:  # noqa: BLE001 — best-effort; falls through to post
            existing_id = None
    if existing_id is not None:
        github_ops.update_issue_comment(slug, issue_number, existing_id, body)
    else:
        github_ops.post_issue_comment(slug, issue_number, body)


def _comment_on_issue_local(
    repo_name: str,
    issue_number: int,
    body: str,
    *,
    repo_github: str | None = None,
) -> None:
    """Backend adapter (GitHub today): post the comment via ``github_ops``.

    The daemon endpoint (``POST /issue-comment``) calls this function
    directly — it never recurses back out over HTTP.
    ``github_ops.post_issue_comment`` already does the #873 capture-at-write
    into the durable ``issue_comments`` mirror, so no separate mirror step
    is needed here.
    """
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    github_ops.post_issue_comment(slug, issue_number, body)


def reopen_issue(
    repo_name: str,
    issue_number: int,
    *,
    comment: str | None = None,
    repo_github: str | None = None,
) -> None:
    """Reopen an issue through the issue-tracker seam (#1078, mirrors
    ``close_issue``).

    Routes to the daemon (``POST /issue-reopen``) when ``board_service`` is
    set, else writes locally. The actual TRACKER write (GitHub via ``gh``
    today) lives in the ``_local`` impl, so the backend stays behind one
    seam.

    Idempotent — reopening an already-open issue is a no-op.
    """
    svc = _board_service()
    resp = _route_issue_patch(
        svc,
        repo_name,
        issue_number,
        {"state": "open", "comment": comment, "repo_github": repo_github},
        rpc_endpoint="/issue-reopen",
        rpc_payload={
            "repo_name": repo_name,
            "issue_number": issue_number,
            "comment": comment,
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return
    _reopen_issue_local(
        repo_name, issue_number, comment=comment, repo_github=repo_github,
    )


def _reopen_issue_local(
    repo_name: str,
    issue_number: int,
    *,
    comment: str | None = None,
    repo_github: str | None = None,
) -> None:
    """Backend adapter (GitHub today): reopen the issue via ``github_ops``.

    The daemon endpoint (``POST /issue-reopen``) calls this function directly
    — it never recurses back out over HTTP. Like ``_close_issue_local``, the
    local ``issues`` cache only tracks *open* issues, so a reopened issue will
    be picked up on the next ``coord sync``.
    """
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    github_ops.reopen_issue(slug, issue_number, comment=comment)


def upsert_open_issues(repo_name: str, issues: list[dict]) -> None:
    """Persist open issues for a repo into the issues table — routes to the
    daemon when ``board_service`` is set (#601), else writes the local DB.

    On a thin client `coord sync` (and the TUI's `r` refresh) fetches from
    GitHub fine but must forward the upsert to the daemon, or the canonical
    issue cache the TUI reads never updates.
    """
    svc = _board_service()
    resp = _route_write(svc, "/issues-sync", {"repo_name": repo_name, "issues": issues})
    if resp is not None:
        return
    _upsert_open_issues_local(repo_name, issues)


def upsert_issue(repo_name: str, issue: dict) -> None:
    """Upsert ONE issue row — routes to the daemon when ``board_service`` is set.

    #2895: the single-row sibling of :func:`upsert_open_issues`.  The TUI
    fetches one issue at a time (``gh issue view``) when the operator opens an
    issue that isn't in the cache yet, and used to write it into ``coord.db``
    through its own rusqlite connection.  It now POSTs here instead, so the
    row lands in whichever engine the daemon owns.

    Unlike :func:`upsert_open_issues` this does **not** mark the repo's other
    issues closed — it is a targeted refresh of one row, not a sync.
    ``issue`` needs ``number``; ``title``/``body``/``state``/``labels``/
    ``milestone_number``/``milestone_title``/``stateReason`` are optional.
    ``labels`` accepts either GitHub's ``[{"name": ...}]`` shape or a plain
    list of strings (what the TUI sends). ``stateReason`` (#4365) is
    GitHub's own ``stateReason`` (``"reopened"``/``""``) — a caller that
    omits it (e.g. the TUI's pre-#4365 refresh) leaves the cached value
    alone rather than clearing it; see
    ``_resolve_single_issue_state_reason``.
    """
    svc = _board_service()
    resp = _route_write(svc, "/issue-upsert", {"repo_name": repo_name, "issue": issue})
    if resp is not None:
        return
    _upsert_issue_local(repo_name, issue)


def _resolve_single_issue_state_reason(conn: Any, repo_name: str, issue: dict) -> str:
    """The ``state_reason`` value :func:`_upsert_issue_local` should write.

    #4365: ``upsert_issue``'s caller may or may not know GitHub's
    ``stateReason`` — the TUI's own single-issue refresh never requested it
    before this issue, and a caller that supplies no opinion must not
    silently CLEAR an existing ``"reopened"`` witness back to ``""`` (that
    would just trade one staleness bug for another, opposite one). Checked
    via ``"stateReason" in issue`` rather than a truthy ``.get`` — a caller
    that explicitly passed ``stateReason=""`` (GitHub's own "not reopened"
    reading) must be able to clear a stale ``"reopened"`` row, which a bare
    ``issue.get("stateReason")`` falsy-check would silently refuse to do.
    """
    if "stateReason" in issue:
        return str(issue.get("stateReason") or "").lower()
    try:
        row = sql.execute(
            conn,
            "SELECT state_reason FROM issues WHERE repo_name = ? AND number = ?",
            (repo_name, int(issue["number"])),
        ).fetchone()
    except Exception:  # noqa: BLE001 — an unreadable prior value is just unknown
        return ""
    if row is None or not row["state_reason"]:
        return ""
    return str(row["state_reason"])


def _upsert_issue_local(repo_name: str, issue: dict) -> None:
    """Backend adapter for :func:`upsert_issue` — writes the local DB."""
    raw_labels = issue.get("labels") or []
    labels = json.dumps(
        [lbl["name"] if isinstance(lbl, dict) else str(lbl) for lbl in raw_labels]
    )
    conn = get_connection()
    state_reason = _resolve_single_issue_state_reason(conn, repo_name, issue)
    sql.execute(conn,
        """
        INSERT INTO issues (repo_name, number, title, body, state, labels, synced_at,
                            milestone_number, milestone_title, state_reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (repo_name, number) DO UPDATE SET
            title            = excluded.title,
            body             = excluded.body,
            state            = excluded.state,
            labels           = excluded.labels,
            synced_at        = excluded.synced_at,
            milestone_number = excluded.milestone_number,
            milestone_title  = excluded.milestone_title,
            state_reason     = excluded.state_reason
        """,
        (
            repo_name,
            int(issue["number"]),
            issue.get("title", "") or "",
            issue.get("body", "") or "",
            (issue.get("state") or "open").lower(),
            labels,
            time.time(),
            issue.get("milestone_number"),
            issue.get("milestone_title"),
            state_reason,
        ),
    )
    conn.commit()


def _upsert_open_issues_local(repo_name: str, issues: list[dict]) -> None:
    """Persist open issues for a repo into the local issues table.

    ``issues`` is the list of dicts returned by ``github_ops.get_open_issues``:
    each dict has at minimum ``number``, ``title``, ``body``, and ``labels``
    (a list of label dicts with a ``name`` key).

    All rows for this repo are first marked closed; then the supplied open
    issues are upserted with ``state='open'``.  This means issues closed on
    GitHub since the last sync will disappear from the Pending group on the
    next ``coord plan``.

    #771 review: the close-marking UPDATE below also stamps ``synced_at`` for
    rows that are transitioning ``open -> closed`` on *this* sync. Without
    that, a row's ``synced_at`` stayed frozen at whenever it was last synced
    while still open (the upsert below only refreshes ``synced_at`` for
    issues present in the current fetch, i.e. still-open ones) — so the
    7-day prune below effectively measured "days since last confirmed open,"
    not "days since closed," silently shrinking (sometimes to ~zero) the
    grace period consumers (e.g. the TUI's milestone DAG view) rely on to
    still find a just-closed issue in this cache. Already-closed rows are
    excluded from this stamp (``WHERE state = 'open'`` — the pre-flip state)
    so their clock keeps counting from when *they* closed, and the prune
    below still reclaims them on schedule.
    """
    conn = get_connection()
    now = time.time()
    # Mark all current open issues for this repo as closed (stamping
    # synced_at = now for exactly the rows flipping state right now); the
    # upsert below will reopen those still present in the fetched list.
    sql.execute(conn,
        "UPDATE issues SET state = 'closed', synced_at = ? WHERE repo_name = ? AND state = 'open'",
        (now, repo_name),
    )
    # Prune closed issues synced more than 7 days ago to keep the DB lean.
    sql.execute(conn,
        "DELETE FROM issues WHERE repo_name = ? AND state = 'closed' AND synced_at < ?",
        (repo_name, now - 7 * 86400),
    )
    for issue in issues:
        labels = json.dumps(
            [lbl["name"] for lbl in issue.get("labels", []) if isinstance(lbl, dict)]
        )
        # #406: milestone is either {number, title} or None.
        milestone = issue.get("milestone") or {}
        milestone_number = milestone.get("number") if milestone else None
        milestone_title = milestone.get("title") if milestone else None
        # #3384: `gh issue list --json stateReason` — `"reopened"` when a
        # human explicitly reopened this issue, `""`/null for an issue that
        # has simply never been closed. Lowercased on write so
        # `coord.drive_queue.build_board_view`'s `== "reopened"` compare
        # never has to guess GitHub's casing.
        state_reason = str(issue.get("stateReason") or "").lower()
        sql.execute(conn,
            """
            INSERT INTO issues (repo_name, number, title, body, state, labels, synced_at,
                                milestone_number, milestone_title, state_reason)
            VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)
            ON CONFLICT (repo_name, number) DO UPDATE SET
                title            = excluded.title,
                body             = excluded.body,
                state            = 'open',
                labels           = excluded.labels,
                synced_at        = excluded.synced_at,
                milestone_number = excluded.milestone_number,
                milestone_title  = excluded.milestone_title,
                state_reason     = excluded.state_reason
            """,
            (
                repo_name,
                issue["number"],
                issue.get("title", ""),
                issue.get("body", "") or "",
                labels,
                now,
                milestone_number,
                milestone_title,
                state_reason,
            ),
        )
    # #603: the per-issue context digest is short-lived — drop it for any issue
    # of this repo no longer open (closed, or already pruned from `issues`).
    # Keyed off the open set (not state='closed') so it's robust regardless of
    # the 7-day prune above.  Forgotten on close.
    sql.execute(conn,
        "DELETE FROM issue_context WHERE repo_name = ? AND issue_number NOT IN "
        "(SELECT number FROM issues WHERE repo_name = ? AND state = 'open')",
        (repo_name, repo_name),
    )
    conn.commit()


# ── Durable issue_comments mirror (#873) ────────────────────────────────────
#
# Two write paths populate the same table, both keyed on gh_comment_id:
# capture-at-write (record_issue_comment_capture, called from
# github_ops.post_issue_comment the instant a coord comment posts — the
# structural fix for the review-capture-recurrence, since it no longer
# depends on any later reconciliation pass) and the backfill sync
# (sync_issue_comments, for human + out-of-band comments coord never wrote
# itself). Both route through the daemon when board_service is set, exactly
# like issue_context below.


def _parse_github_timestamp(value: str | None) -> float | None:
    """GitHub's ISO-8601 ``createdAt``/``updatedAt`` (e.g.
    ``"2026-07-02T01:27:50Z"``) -> epoch seconds, matching this schema's
    REAL timestamp convention. Returns ``None`` for blank/unparseable input."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def record_issue_comment_capture(
    *,
    repo_name: str,
    issue_number: int,
    body: str,
    gh_comment_id: int | None = None,
    author: str | None = None,
    created_at: float | None = None,
) -> None:
    """Capture-at-write mirror of a just-posted comment (#873) — routes to
    the daemon when ``board_service`` is set, else writes the local DB.

    Best-effort by design: the caller (``github_ops.post_issue_comment``)
    already wraps this in a try/except, but a DB error here still must never
    propagate back out as a failure of the (already-successful) GitHub post.

    **#1946 — the one seam that does NOT migrate.** Its caller passes the
    ``gh --repo`` slug (``owner/repo``) as *repo_name*, because
    ``issue_comments`` is keyed that way while ``issues`` is keyed on
    ``coordinator.yml``'s short ``name:``.  A slash cannot be a path segment
    on ``POST /issue/{repo_name}/{n}/comments``, so this keeps using
    ``/issue-comments`` — see
    :func:`coord.board_service.resource_addressable`.  #1947 must not read
    that route's residual telemetry as "some client failed to migrate".
    """
    svc = _board_service()
    resp = _route_issue_comment(
        svc,
        repo_name,
        issue_number,
        {
            "action": "capture",
            "body": body,
            "gh_comment_id": gh_comment_id,
            "author": author,
            "created_at": created_at,
        },
        rpc_endpoint="/issue-comments",
        rpc_payload={
            "action": "capture",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "body": body,
            "gh_comment_id": gh_comment_id,
            "author": author,
            "created_at": created_at,
        },
    )
    if resp is not None:
        return
    _record_issue_comment_capture_local(
        repo_name=repo_name,
        issue_number=issue_number,
        body=body,
        gh_comment_id=gh_comment_id,
        author=author,
        created_at=created_at,
    )


def _record_issue_comment_capture_local(
    *,
    repo_name: str,
    issue_number: int,
    body: str,
    gh_comment_id: int | None = None,
    author: str | None = None,
    created_at: float | None = None,
) -> None:
    """Best-effort durable mirror of a just-posted comment (#873).

    #2846: the GitHub comment this mirrors has already posted — irreversibly
    — by the time this runs (the daemon's own ``/issue-comment``, and every
    remote caller via ``github_ops._capture_comment_write``, only reach here
    after ``gh issue comment`` succeeded). Same shape as the sibling mirrors
    #2689 guarded: ``retry_on_locked`` absorbs transient contention, and if
    it's still locked after the retry budget, log loudly and return rather
    than raising — a 503 out of the ``/issue-comments`` capture route would
    read as "nothing happened" when the comment already exists on GitHub,
    and the missing mirror row self-heals on the next backfill sync
    (``sync_issue_comments``).
    """
    from coord.comments import parse_coord_comment_marker  # noqa: PLC0415

    now = time.time()
    ts = created_at if created_at is not None else now
    marker = parse_coord_comment_marker(body)
    coord_event = marker["event"] if marker else None
    coord_assignment_id = marker["assignment_id"] if marker else None
    machine = marker["machine"] if marker else None
    verdict = marker["verdict"] if marker else None

    def _write() -> None:
        conn = get_connection()
        if gh_comment_id is not None:
            # Idempotent upsert keyed on the natural key (the GitHub comment
            # id) — capture-at-write and the backfill sync converge on the
            # same row regardless of which wrote it first. COALESCE keeps a
            # real author captured-at-write time even if a later call (e.g.
            # a race with the backfill sync) supplies None.
            sql.execute(conn,
                """
                INSERT INTO issue_comments (
                    gh_comment_id, repo_name, issue_number, author, created_at,
                    updated_at, body, coord_event, coord_assignment_id, machine, verdict
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (gh_comment_id) DO UPDATE SET
                    repo_name           = excluded.repo_name,
                    issue_number        = excluded.issue_number,
                    author              = COALESCE(excluded.author, issue_comments.author),
                    updated_at          = excluded.updated_at,
                    body                = excluded.body,
                    coord_event         = excluded.coord_event,
                    coord_assignment_id = excluded.coord_assignment_id,
                    machine             = excluded.machine,
                    verdict             = excluded.verdict
                """,
                (
                    gh_comment_id, repo_name, issue_number, author, ts, ts, body,
                    coord_event, coord_assignment_id, machine, verdict,
                ),
            )
        else:
            # gh didn't hand back a parseable comment id (should be rare —
            # see github_ops.parse_comment_id) — durability still wins over
            # dedup here; the row just can't be upserted against by a later
            # sync.
            sql.execute(conn,
                """
                INSERT INTO issue_comments (
                    gh_comment_id, repo_name, issue_number, author, created_at,
                    updated_at, body, coord_event, coord_assignment_id, machine, verdict
                ) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    repo_name, issue_number, author, ts, ts, body,
                    coord_event, coord_assignment_id, machine, verdict,
                ),
            )
        conn.commit()

    try:
        retry_on_locked(_write)
    except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
        if not is_lock_contention_error(exc):
            raise
        _log.error(
            "#2846: durable comment-capture mirror for issue %s#%s hit a "
            "lock that never cleared after retrying; the GitHub comment "
            "already posted, so not failing the call — the mirror row will "
            "catch up on the next backfill sync: %s",
            repo_name, issue_number, exc,
        )


def sync_issue_comments(
    repo_name: str, issue_number: int, *, repo_github: str | None = None
) -> int:
    """Backfill *all* of an issue's comments (human + out-of-band, plus a
    self-heal of any coord comment already captured) into the durable
    ``issue_comments`` mirror — routes to the daemon when ``board_service``
    is set, else writes the local DB (#873).

    Idempotent — safe to re-run; every row upserts on ``gh_comment_id``.
    Returns the number of comments processed.
    """
    svc = _board_service()
    resp = _route_issue_comment(
        svc,
        repo_name,
        issue_number,
        {"action": "sync", "repo_github": repo_github},
        rpc_endpoint="/issue-comments",
        rpc_payload={
            "action": "sync",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "repo_github": repo_github,
        },
    )
    if resp is not None:
        return int(resp.get("synced") or 0)
    return _sync_issue_comments_local(repo_name, issue_number, repo_github=repo_github)


def _sync_issue_comments_local(
    repo_name: str, issue_number: int, *, repo_github: str | None = None
) -> int:
    from coord import github_ops  # noqa: PLC0415

    slug = repo_github or repo_name
    try:
        comments = github_ops.get_issue_comments(slug, issue_number)
    except Exception:  # noqa: BLE001 — best-effort backfill, never blocks callers
        return 0
    n = 0
    for c in comments:
        gh_id = github_ops.parse_comment_id(c.get("url") or "")
        if gh_id is None:
            continue  # can't dedup without the natural key; skip (malformed/missing url)
        _record_issue_comment_capture_local(
            repo_name=slug,
            issue_number=issue_number,
            body=c.get("body") or "",
            gh_comment_id=gh_id,
            author=(c.get("author") or {}).get("login"),
            created_at=_parse_github_timestamp(c.get("createdAt")),
        )
        n += 1
    return n


def list_issue_comments(repo_name: str, issue_number: int) -> list[dict]:
    """Read an issue's captured comments (oldest-first) from the local DB —
    for `coord.diagnose` / a future Summary tab. Does not route to the
    daemon (read-only, mirrors ``_list_issue_context_local``'s directness);
    a thin client reads the daemon's copy via the HTTP endpoint directly."""
    conn = get_connection()
    rows = sql.execute(conn,
        "SELECT id, gh_comment_id, repo_name, issue_number, author, created_at, "
        "updated_at, body, coord_event, coord_assignment_id, machine, verdict "
        "FROM issue_comments WHERE repo_name = ? AND issue_number = ? "
        "ORDER BY COALESCE(created_at, 0), id",
        (repo_name, issue_number),
    ).fetchall()
    return [dict(r) for r in rows]


def list_issue_numbers_with_assignments(repo_name: str) -> set[int]:
    """Issue numbers in *repo_name* with at least one assignment, active or
    archived (#873) — scopes `coord sync`'s opportunistic issue_comments
    backfill to issues coord has actually dispatched work on, rather than
    crawling every open issue's full comment history on every sync.

    Read-only, best-effort: any failure (daemon unreachable, DB error)
    returns an empty set rather than blocking `coord sync`.
    """
    svc = _board_service()
    if svc is not None:
        try:
            from coord.client import fetch_remote_board  # noqa: PLC0415

            board = fetch_remote_board(svc)
            return {
                a.issue_number
                for a in (board.active + board.completed)
                if a.repo_name == repo_name
            }
        except Exception:  # noqa: BLE001 — best-effort scoping, never blocks coord sync
            return set()
    return _list_issue_numbers_with_assignments_local(repo_name)


def _list_issue_numbers_with_assignments_local(repo_name: str) -> set[int]:
    conn = get_connection()
    numbers: set[int] = set()
    for table in ("assignments", "assignments_archive"):
        try:
            rows = sql.execute(conn,
                f"SELECT DISTINCT issue_number FROM {table} WHERE repo_name = ?",  # noqa: S608
                (repo_name,),
            ).fetchall()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            # #2983: `continue` goes straight back round the loop on the SAME
            # connection, so on Postgres a missing `assignments_archive` (the
            # exact case named below) aborted the transaction and the NEXT
            # iteration — plus everything else this process later ran through
            # `get_connection()` — raised InFailedSqlTransaction uncaught.
            # Read-only loop, so the rollback can only discard the SELECT
            # that just failed.
            rollback_after_driver_error(conn, exc)
            continue  # assignments_archive may not exist yet (housekeeping never ran)
        numbers.update(r[0] for r in rows if r[0] is not None)
    return numbers


# ── Per-issue rolling context digest (#603) ─────────────────────────────────────

# Deterministic curation budget for the rendered digest (Phase 1/4).  Pins are
# always kept; non-pinned notes fill the remaining slots newest-first and the
# whole block is char-capped.  Kept small on purpose — this rides the TOP of
# every agent briefing, so it must stay short.
ISSUE_CONTEXT_MAX_ENTRIES = 12
ISSUE_CONTEXT_MAX_CHARS = 2500

# #3676: the `issue_context.source` of a blocking review finding carried over
# from a SIBLING issue (same epic/milestone) by
# `coord.briefing_lessons.record_sibling_lessons`. Kept out of the per-issue
# digest (`render_issue_context`) and rendered as its own "Lessons from
# siblings" briefing section instead.
SIBLING_LESSON_SOURCE = "sibling-lesson"

# #3113: `source="review"` entries are exempt from the char cap below (a
# reviewer's full `## Blocking findings` section must never be truncated
# mid-word — that's the whole point of the exemption). Left fully open-ended,
# that combines with `ISSUE_CONTEXT_MAX_ENTRIES` to allow up to 12 uncapped
# multi-KB review sections in one briefing on a heavily-iterated issue. Cap
# how many *review* entries get the uncapped treatment — the newest ones,
# since those are the ones a fix worker is actually iterating against right
# now; anything older falls back into the normal char-capped/droppable pool
# alongside every other note source.
ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES = 4


def add_issue_context_entry(
    repo_name: str,
    issue_number: int,
    body: str,
    *,
    pinned: bool = False,
    source: str | None = None,
) -> int | None:
    """Append a per-issue context entry — routes to the daemon when
    ``board_service`` is set (#603), else writes the local DB.

    Returns the new entry id on the local path; ``None`` when routed (the
    daemon owns the autoincrement) or when *body* is blank.
    """
    body = (body or "").strip()
    if not body:
        return None
    svc = _board_service()
    resp = _route_write(
        svc,
        "/issue-context",
        {
            "action": "add",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "body": body,
            "pinned": pinned,
            "source": source,
        },
    )
    if resp is not None:
        return resp.get("entry_id")
    return _add_issue_context_entry_local(
        repo_name, issue_number, body, pinned=pinned, source=source
    )


def _add_issue_context_entry_local(
    repo_name: str,
    issue_number: int,
    body: str,
    *,
    pinned: bool = False,
    source: str | None = None,
) -> int:
    conn = get_connection()
    new_id = sql.insert_returning_id(
        conn,
        "INSERT INTO issue_context "
        "(repo_name, issue_number, pinned, source, body, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (repo_name, issue_number, 1 if pinned else 0, source, body.strip(), time.time()),
        pk_column="id",
    )
    conn.commit()
    return int(new_id or 0)


def set_issue_context_pin(
    repo_name: str, issue_number: int, entry_id: int, pinned: bool
) -> bool:
    """Pin/unpin one entry — routes to the daemon when set.  Returns whether a
    row was updated."""
    svc = _board_service()
    resp = _route_write(
        svc,
        "/issue-context",
        {
            "action": "pin",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "entry_id": entry_id,
            "pinned": pinned,
        },
    )
    if resp is not None:
        return bool(resp.get("updated"))
    return _set_issue_context_pin_local(repo_name, issue_number, entry_id, pinned)


def _set_issue_context_pin_local(
    repo_name: str, issue_number: int, entry_id: int, pinned: bool
) -> bool:
    conn = get_connection()
    cur = sql.execute(conn,
        "UPDATE issue_context SET pinned = ? "
        "WHERE id = ? AND repo_name = ? AND issue_number = ?",
        (1 if pinned else 0, entry_id, repo_name, issue_number),
    )
    conn.commit()
    return cur.rowcount > 0


def clear_issue_context(repo_name: str, issue_number: int) -> int:
    """Delete all context entries for an issue — routes to the daemon when set.
    Returns the number of rows removed (0 when routed)."""
    svc = _board_service()
    resp = _route_write(
        svc,
        "/issue-context",
        {
            "action": "clear",
            "repo_name": repo_name,
            "issue_number": issue_number,
        },
    )
    if resp is not None:
        return int(resp.get("deleted") or 0)
    return _clear_issue_context_local(repo_name, issue_number)


def _clear_issue_context_local(repo_name: str, issue_number: int) -> int:
    conn = get_connection()
    cur = sql.execute(conn,
        "DELETE FROM issue_context WHERE repo_name = ? AND issue_number = ?",
        (repo_name, issue_number),
    )
    conn.commit()
    return cur.rowcount


def replace_issue_context(
    repo_name: str, issue_number: int, entries: list[dict]
) -> None:
    """Atomically replace ALL context entries for an issue (used by `coord
    context curate`) — routes to the daemon when set.  *entries* is an ordered
    list of ``{body, pinned?, source?}`` dicts."""
    svc = _board_service()
    resp = _route_write(
        svc,
        "/issue-context",
        {
            "action": "replace",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "entries": entries,
        },
    )
    if resp is not None:
        return
    _replace_issue_context_local(repo_name, issue_number, entries)


def _replace_issue_context_local(
    repo_name: str, issue_number: int, entries: list[dict]
) -> None:
    conn = get_connection()
    sql.execute(conn,
        "DELETE FROM issue_context WHERE repo_name = ? AND issue_number = ?",
        (repo_name, issue_number),
    )
    now = time.time()
    for i, e in enumerate(entries):
        body = (e.get("body") or "").strip()
        if not body:
            continue
        sql.execute(conn,
            "INSERT INTO issue_context "
            "(repo_name, issue_number, pinned, source, body, created_at, "
            " resolved_at, resolved_note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            # +i·µs keeps the supplied order stable under the created_at sort.
            # #3148: carry resolved_at/resolved_note through a curate
            # round-trip — a `coord context show --json | edit | replace`
            # cycle must not silently un-resolve an already-waived finding.
            (repo_name, issue_number, 1 if e.get("pinned") else 0,
             e.get("source"), body, now + i * 1e-6,
             e.get("resolved_at"), e.get("resolved_note")),
        )
    conn.commit()


def list_issue_context(repo_name: str, issue_number: int) -> list[dict]:
    """Return an issue's raw context entries (oldest-first) — routes to the
    daemon when set, else reads the local DB.  Each entry:
    ``{id, pinned, source, body, created_at}``."""
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_issue_context  # noqa: PLC0415

        return fetch_issue_context(svc, repo_name, issue_number)
    return _list_issue_context_local(repo_name, issue_number)


# ── Driver escalation records (#1505) ───────────────────────────────────────
#
# Written by `coord drive`'s merge stage the moment it hits a status no
# amount of retrying can fix (NEEDS_ATTENTION / an unrecognised status) —
# see coord/drive.py's `_decide_merge`. One row per (repo_name,
# issue_number); a fresh `record` replaces the previous one, `dismiss`
# deletes it. Mirrors the issue_context CRUD pattern above: a routed public
# function + a `_*_local` DB-only twin, so the same code works whether this
# call is running on the daemon host or a thin client.


def record_drive_escalation(
    repo_name: str,
    issue_number: int,
    *,
    stage: str,
    reason: str,
    gate_readings: str,
    proposed_command: str,
    assignment_id: str | None = None,
) -> int | None:
    """Write (or renew) the escalation record for an issue.

    Routes to the daemon when ``board_service`` is set, else writes the
    local DB.  Returns the local row id on the local path; ``None`` when
    routed (the daemon owns the id). See
    :func:`_record_drive_escalation_local` for the #3413 "renewal preserves
    created_at" contract this applies on both paths (the daemon's own
    ``/drive-escalations`` POST handler calls that same local function).
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/drive-escalations",
        {
            "action": "record",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "stage": stage,
            "reason": reason,
            "gate_readings": gate_readings,
            "proposed_command": proposed_command,
            "assignment_id": assignment_id,
        },
    )
    if resp is not None:
        return resp.get("entry_id")
    return _record_drive_escalation_local(
        repo_name,
        issue_number,
        stage=stage,
        reason=reason,
        gate_readings=gate_readings,
        proposed_command=proposed_command,
        assignment_id=assignment_id,
    )


def _record_drive_escalation_local(
    repo_name: str,
    issue_number: int,
    *,
    stage: str,
    reason: str,
    gate_readings: str,
    proposed_command: str,
    assignment_id: str | None = None,
) -> int:
    """Write (or renew) the escalation record for an issue.

    A renewal — the SAME ``reason`` re-recorded by a later tick, which is
    exactly what a persistent condition (a release cordon, a HELD gate)
    produces every cycle it stays true — preserves ``created_at`` (#3413).
    Only a materially DIFFERENT ``reason`` resets it. This mirrors
    ``coord.machine_pause.local_set_cordon``'s identical "renewal preserves
    created_at" contract, and for the identical reason: without it,
    ``created_at`` answers "when was this last re-recorded" rather than
    "when did this condition start", which is indistinguishable from a
    tick that is doing nothing except re-stamping the same stale finding —
    the exact ambiguity that let a cleared release cordon's alert read as
    current for ~20 minutes after the cordon itself had lifted (claude-
    coordinator#3413). Callers reading ``created_at`` (``coord drive-queue
    status``'s age display) get "how long has THIS exact reason held,
    unbroken" instead.
    """
    conn = get_connection()
    now = time.time()
    sql.execute(conn,
        "INSERT INTO drive_escalations "
        "(repo_name, issue_number, stage, assignment_id, reason, "
        " gate_readings, proposed_command, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(repo_name, issue_number) DO UPDATE SET "
        "stage=excluded.stage, assignment_id=excluded.assignment_id, "
        "reason=excluded.reason, gate_readings=excluded.gate_readings, "
        "proposed_command=excluded.proposed_command, "
        "created_at=CASE WHEN drive_escalations.reason = excluded.reason "
        "THEN drive_escalations.created_at ELSE excluded.created_at END",
        (
            repo_name, issue_number, stage, assignment_id, reason,
            gate_readings, proposed_command, now,
        ),
    )
    conn.commit()
    row = sql.execute(conn,
        "SELECT id FROM drive_escalations WHERE repo_name = ? AND issue_number = ?",
        (repo_name, issue_number),
    ).fetchone()
    return int(row["id"]) if row is not None else 0


def dismiss_drive_escalation(repo_name: str, issue_number: int) -> bool:
    """Clear the escalation record for an issue, if one exists.

    Routes to the daemon when ``board_service`` is set, else deletes from
    the local DB.  Returns whether a record was actually removed.
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/drive-escalations",
        {
            "action": "dismiss",
            "repo_name": repo_name,
            "issue_number": issue_number,
        },
    )
    if resp is not None:
        return bool(resp.get("deleted"))
    return _dismiss_drive_escalation_local(repo_name, issue_number)


def _dismiss_drive_escalation_local(repo_name: str, issue_number: int) -> bool:
    conn = get_connection()
    cur = sql.execute(conn,
        "DELETE FROM drive_escalations WHERE repo_name = ? AND issue_number = ?",
        (repo_name, issue_number),
    )
    conn.commit()
    return cur.rowcount > 0


def get_drive_escalation(repo_name: str, issue_number: int) -> dict | None:
    """The (at most one) open escalation record for an issue, or ``None``.

    Routes to the daemon when ``board_service`` is set, else reads the
    local DB directly.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_drive_escalation  # noqa: PLC0415

        return fetch_drive_escalation(svc, repo_name, issue_number)
    return _get_drive_escalation_local(repo_name, issue_number)


def _get_drive_escalation_local(repo_name: str, issue_number: int) -> dict | None:
    conn = get_connection()
    row = sql.execute(conn,
        "SELECT id, repo_name, issue_number, stage, assignment_id, reason, "
        "gate_readings, proposed_command, created_at FROM drive_escalations "
        "WHERE repo_name = ? AND issue_number = ?",
        (repo_name, issue_number),
    ).fetchone()
    return dict(row) if row is not None else None


def list_drive_escalations(repo_name: str | None = None) -> list[dict]:
    """Every open escalation record, optionally filtered to one repo.

    Routes to the daemon when ``board_service`` is set, else reads the
    local DB directly.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_drive_escalations  # noqa: PLC0415

        return fetch_drive_escalations(svc, repo_name)
    return _list_drive_escalations_local(repo_name)


def _list_drive_escalations_local(repo_name: str | None = None) -> list[dict]:
    conn = get_connection()
    if repo_name:
        rows = sql.execute(conn,
            "SELECT id, repo_name, issue_number, stage, assignment_id, reason, "
            "gate_readings, proposed_command, created_at FROM drive_escalations "
            "WHERE repo_name = ? ORDER BY id",
            (repo_name,),
        ).fetchall()
    else:
        rows = sql.execute(conn,
            "SELECT id, repo_name, issue_number, stage, assignment_id, reason, "
            "gate_readings, proposed_command, created_at FROM drive_escalations "
            "ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


# ── Drive queue (#1753, DQ-1) ───────────────────────────────────────────────
#
# The operator-declared `coord drive` work queue — see coord/db.py's
# drive_queue table comment for the storage contract. One row per (repo_name,
# issue_number); `position` is dense and 0-based at all times, which is why
# enqueue/dequeue/move all renumber rather than leaving gaps.
#
# Same routed-public + `_*_local` twin split as the escalation functions
# above, so an identical call works on the daemon host and on a thin client.
# This layer STORES `after` (the pre-req list); interpreting it is the tick
# processor's job (DQ-2), not this module's.

_DRIVE_QUEUE_COLUMNS = (
    "id, repo_name, issue_number, position, machine, after_json, state, "
    "attempts, deferrals, last_reason, reason_at, session_name, launched_at, "
    "enqueued_at, hold_after, hold_reason, resume_when, hold_state, "
    "hold_probes, launch_host, hold_scope, resumes, retry_backoff_at, "
    "max_fix_rounds, no_acceptance, plan_destructive, apply_verdict, "
    "apply_verdict_reason, apply_verdict_at, legs_at_enqueue, "
    "intervention_json, stacked_on"
)

# Fields `update_drive_queue_entry` may write. Deliberately excludes the
# operator-declared columns (position/machine/after_json, and #1757's
# hold_after/hold_reason/resume_when) — those move via `enqueue`/`move`, so a
# tick can never silently reorder the queue or re-author a deploy gate. The
# gate's RUN state (`hold_state`/`hold_probes`) IS the tick's to write, the
# same split `state`/`attempts` already draw. `launch_host` (#1870) joins
# `session_name`/`launched_at` in that same tick-owned set — it is stamped
# with the LAUNCHING host's identity at the moment the launch subprocess
# reports success, never operator-declared. `resumes` (#2230) joins it too —
# only `plan_tick`'s blocked-reconciliation sweep ever increments it.
# `retry_backoff_at` (#2273 post-review) joins it too, written ONLY by a
# `retry` reconcile — never by the backoff-deferral's own `deferrals`/
# `last_reason` status write, which is the whole point: that write must not
# move the anchor the backoff window is measured from.
_DRIVE_QUEUE_UPDATABLE = frozenset(
    {
        "state",
        "attempts",
        "deferrals",
        "last_reason",
        "session_name",
        "launched_at",
        "hold_state",
        "hold_probes",
        "launch_host",
        "resumes",
        "retry_backoff_at",
        # #3236: the apply-verdict gate extension — written by `coord
        # drive-queue apply-verdict`, the same generic `update` path
        # `resume` already uses for `hold_state`/`hold_probes`. Deliberately
        # NOT `plan_destructive` — that is operator-declared at `add` time,
        # same provenance split as `hold_after`/`hold_reason`/`resume_when`
        # above it.
        "apply_verdict",
        "apply_verdict_reason",
        "apply_verdict_at",
        # The narrow exception to "order columns are owned by
        # enqueue/move" — an autonomous caller that only wants to drop a
        # stale predicted `after=` edge (`coord.drive_queue.
        # write_queue_after`) needs a write path that touches NOTHING
        # else on the row, unlike `enqueue_drive_queue`'s full-row upsert
        # (which also re-arms the deploy gate and restamps
        # `legs_at_enqueue`). `position`/`machine` stay enqueue/move-only;
        # only the edge list itself is updatable here.
        "after_json",
        # #4216: operator/agent-declared — written by `coord drive-queue
        # note`/`coord.state.set_drive_queue_intervention`/
        # `clear_drive_queue_intervention`, never by a tick. Updatable
        # (rather than enqueue/move-only like `after_json` just above)
        # because it must be settable mid-queue-life, against a row the
        # operator never re-`add`s.
        "intervention_json",
        # #4496: tick-owned, same provenance as `hold_state`/`session_name`
        # above — resolved and written by the dispatch-side follow-up
        # tranche when a row's hard pre-req is approved and in flight,
        # never operator-declared at `add` time. Nothing writes a real
        # value here yet; this just gives that tranche an update path.
        "stacked_on",
    }
)


def _decode_drive_queue_row(row) -> dict:
    """One ``drive_queue`` row as a dict with ``after_json``/``intervention_
    json`` decoded to their wire types.

    Mirrors ``coord.board_schema.BoardDriveQueueEntry``'s ``after_json:
    list[str]`` field so the ``/drive-queue`` and ``/board`` payloads agree:
    ``after_json`` is a real JSON array on the wire,
    never a string. A row written by hand with unparseable JSON degrades to
    ``[]`` rather than blowing up the whole list read.

    #4216: ``intervention_json`` decodes the same way, to a ``dict`` (or
    ``None`` for the common "nothing recorded" case — the empty-string
    column default) rather than ``[]``, matching
    ``BoardDriveQueueEntry.intervention_json``'s ``dict | None`` annotation.
    """
    entry = dict(row)
    raw = entry.get("after_json")
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            decoded = []
        entry["after_json"] = decoded if isinstance(decoded, list) else []
    elif raw is None:
        entry["after_json"] = []
    raw_intervention = entry.get("intervention_json")
    if isinstance(raw_intervention, str):
        decoded_intervention = None
        if raw_intervention:
            try:
                decoded_intervention = json.loads(raw_intervention)
            except (TypeError, ValueError):
                decoded_intervention = None
        entry["intervention_json"] = (
            decoded_intervention if isinstance(decoded_intervention, dict) else None
        )
    elif not isinstance(raw_intervention, dict):
        entry["intervention_json"] = None
    return entry


def _renumber_drive_queue(conn) -> None:
    """Rewrite every ``position`` to a dense 0-based sequence in current order.

    Caller commits. Ties on ``position`` fall back to ``id`` so the result is
    deterministic even if a row was written out-of-band.
    """
    rows = sql.execute(conn,
        "SELECT id FROM drive_queue ORDER BY position, id"
    ).fetchall()
    for index, row in enumerate(rows):
        sql.execute(conn,
            "UPDATE drive_queue SET position = ? WHERE id = ?", (index, row["id"])
        )


def enqueue_drive_queue(
    repo_name: str,
    issue_number: int,
    *,
    machine: str | None = None,
    after: list[str] | None = None,
    position: int | None = None,
    hold_after: bool = False,
    hold_reason: str = "",
    resume_when: str = "",
    hold_scope: str = "entry",
    max_fix_rounds: int | None = None,
    no_acceptance: bool = False,
    plan_destructive: bool = False,
) -> int | None:
    """Add an issue to the drive queue (or update the entry already there).

    ``after`` is a list of fully-qualified pre-req keys (``"repo#N"``).
    ``machine=None`` means "let ``coord drive`` route it". ``position=None``
    appends at the tail; an explicit ``position`` inserts at that slot and
    renumbers the rest.

    ``hold_after`` (#1757) arms a DEPLOY GATE on the entry: when the tick
    transitions it to ``done`` the gate fires until a human deploys and runs
    ``coord drive-queue resume`` (or ``resume_when`` starts exiting 0). Arming
    happens HERE, at enqueue — ``hold_state`` goes ``armed`` — so the gate is
    declared by the same operator write that declared the order.

    ``hold_scope`` (#2186) is WHAT a fired gate holds: ``"entry"`` (the
    default) holds only entries whose own ``after=`` names this one;
    ``"fleet"`` is the whole-queue stop from before #2186, opt-in only. Any
    value other than the literal string ``"fleet"`` is stored as ``"entry"``
    — see ``coord.drive_queue.QueueEntry._normalize_hold_scope`` for why the
    read side fails the same way, so a malformed value can never silently
    become a fleet-wide stop from either direction.

    ``max_fix_rounds`` (#2604) is a per-entry override of the tick's
    ``coord drive --tmux --max-fix-rounds`` value — see
    ``coord.drive_queue.effective_max_fix_rounds`` for the full resolution
    order. ``None`` (the default) means "no override": the tick falls back to
    ``pipeline.max_fix_rounds`` / its own built-in default, exactly as before
    this column existed. Like ``machine``/``after``/the ``hold_*`` fields,
    this is fully replaced on every ``enqueue`` call for an already-queued
    entry — omitting the flag on a later ``add`` reverts to the fleet
    default, it does not leave a previous override in place.

    ``no_acceptance`` (#2589) is a per-entry passthrough of `coord drive
    --no-acceptance` — appended to the tick's launch argv verbatim by
    ``coord.commands.drive_queue._launch_argv``. Same replace-on-every-`add`
    posture as ``max_fix_rounds``: a later `add` that omits `--no-acceptance`
    clears a previously-set one rather than leaving it in place.

    ``plan_destructive`` (#3236) declares this gate as carrying a
    destroy/replace terraform plan — see
    ``coord.drive_queue.validate_apply_gate``/``plan_is_destructive`` for
    what enforces the hard rule this unlocks ("a destroy/replace plan never
    auto-resumes via ``resume_when``"). Same replace-on-every-`add` posture
    as ``max_fix_rounds``/``no_acceptance``.

    Routes to the daemon when ``board_service`` is set, else writes the local
    DB. Returns the local row id on the local path; the daemon's row id when
    routed.
    """
    normalized_scope = "fleet" if str(hold_scope or "") == "fleet" else "entry"
    svc = _board_service()
    resp = _route_write(
        svc,
        "/drive-queue",
        {
            "action": "enqueue",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "machine": machine,
            "after": list(after or []),
            "position": position,
            "hold_after": bool(hold_after),
            "hold_reason": hold_reason,
            "resume_when": resume_when,
            "hold_scope": normalized_scope,
            "max_fix_rounds": max_fix_rounds,
            "no_acceptance": bool(no_acceptance),
            "plan_destructive": bool(plan_destructive),
        },
    )
    if resp is not None:
        return resp.get("entry_id")
    return _enqueue_drive_queue_local(
        repo_name,
        issue_number,
        machine=machine,
        after=after,
        position=position,
        hold_after=hold_after,
        hold_reason=hold_reason,
        resume_when=resume_when,
        hold_scope=normalized_scope,
        max_fix_rounds=max_fix_rounds,
        no_acceptance=no_acceptance,
        plan_destructive=plan_destructive,
    )


# #3998: a WORK_LIKE assignment row counts toward the #2972 fix-round
# ceiling only if a worker session actually started for it. A worktree-setup
# failure, a pre-session API/HTTP error, or a launch refused for a live
# conflicting worktree (#3912) all land here: the agent sets `status =
# 'failed'` directly without ever reaching `_reap` (or `_reap` runs but the
# underlying `claude -p` process never emitted even its `system.init`
# stream-json event), so `claude_session_id` — populated by `_reap` parsing
# the worker's own log for that event the moment output starts — stays NULL.
#
# `claude_session_id` alone is NOT a reliable witness, though: it is also
# NULL for a leg that DID run, if `_capture_claude_session_id` simply missed
# its one look at the agent's `/status` entry (the #3314 race —
# `list_assignments_missing_claude_session_id` / `retry_pending_
# claude_session_id_captures` exist to retry that capture, but only within
# `CLAUDE_SESSION_ID_RETRY_WINDOW_SECONDS` and only while the agent is
# reachable), or if the leg's host went unreachable mid-run and
# `coord.reconcile`'s stale-leg sweep terminated it via
# `mark_failed_by_id` with no `/status` entry to capture from at all. Either
# way the leg may have run for an hour and pushed real commits. So this
# predicate requires a NULL `claude_session_id` to be CORROBORATED by every
# other signal the board has of a session never starting, before excluding
# the row — any one of them being non-empty means a session ran and the row
# counts:
#   - `failure_reason` empty, OR carrying nothing but an agent-authored
#     pre-spawn setup signature (#3654/#4018 — `coord.failure_class.
#     KIND_SETUP`: `AgentServer.assign`'s worktree checkout, or
#     `_pull_then_spawn`'s dependency pull, failing before any worker
#     started). All seven OTHER reasons `coord.reconcile` stamps
#     (usage-limit, API-error, push-failure, spend-ceiling, truncation,
#     runtime-ceiling, host-sleep) imply a reaped transcript, i.e. a session
#     that started. A pre-session 403 (quadraui#2347) or the #3912
#     worktree-setup refusal stamp none of these. #4018 made
#     `coord.reconcile` ALSO fall back to `AgentAssignment.error` (the
#     agent's own "worktree setup failed: ..." text) when none of the seven
#     fired — a real diagnostic improvement for `coord status`/`coord log`,
#     but it means a pre-spawn failure's `failure_reason` is no longer
#     empty, so the plain "empty" check alone would now wrongly count it:
#     exactly the coord#3654 shape where two dispatchers racing the same
#     row's worktree burned a real `fix_rounds` unit on a leg that never
#     started a worker at all. The `KIND_SETUP` carve-out keeps this
#     predicate's answer unchanged for that text specifically, while any
#     OTHER non-empty `failure_reason` still counts as a positive witness.
#   - `unreachable_count` zero/NULL: this is the direct witness against the
#     reconcile-sweep path above — a leg terminated for host unreachability
#     has this at or above `stale_threshold`, never zero.
#   - `cost_usd` NULL: stamped once at completion (#208) only once `claude
#     -p` actually billed tokens, so any non-NULL value means it ran.
# A `failed` row WITH a session id (the worker started, then crashed or was
# killed) is a real attempt and must still count regardless of these other
# fields: `status` alone cannot tell the two apart, so the condition stays
# scoped to `status = 'failed'`. Every OTHER terminal status (`done`,
# `merged`, `advisory`, `refused_policy`, `refused_premise`,
# `needs_decomposition`) always implies a session ran to completion
# regardless of whether `claude_session_id` happens to be populated, so a
# currently-running leg and a pre-#315 row predating the
# `claude_session_id` column are both never miscounted.
#
# The `KIND_SETUP` carve-out needs `coord.failure_class.classify_failure` —
# a Python call, not expressible as a plain SQL predicate — so there is no
# SQL-fragment twin of this check any more (#3654 review: the earlier plain
# SQL fragment and this Python predicate were "two independent
# implementations of the same question", the #2096/#2085 split-brain this
# repo's own rules warn about; #4018 silently broke only the SQL copy's
# underlying assumption since nothing exercised them against the same
# fixture). `_work_leg_count_for_issue_local` now reads the same raw
# columns from SQL and calls this ONE function per row instead.


def _is_infra_failed_launch(
    status: str | None,
    claude_session_id: str | None,
    failure_reason: str | None,
    unreachable_count: int | None,
    cost_usd: float | None,
) -> bool:
    """True iff an assignment row ended WITHOUT a worker session ever
    starting (#3998, carved out further by #3654/#4018 for an agent-
    authored pre-spawn setup failure) — see the comment above this
    function for the full reasoning, including why a NULL
    ``claude_session_id`` alone is not sufficient."""
    if (status or "") != "failed":
        return False
    if claude_session_id or unreachable_count or cost_usd is not None:
        return False
    if not failure_reason:
        return True
    from coord.failure_class import KIND_SETUP, classify_failure  # noqa: PLC0415

    return classify_failure(failure_reason=failure_reason).kind == KIND_SETUP


def _work_leg_count_for_issue_local(conn, repo_name: str, issue_number: int) -> int:
    """All-time WORK_LIKE assignment count for ONE issue, right now (#3463),
    EXCLUDING a leg that never started a worker session (#3998, refined by
    #3654 — :func:`_is_infra_failed_launch`).

    Same scope as :func:`_leg_counts_local` (both ``assignments`` and
    ``assignments_archive``, so a long-lived issue's early legs don't drop
    out of the count as they age past the archive retention window) but
    narrowed to a single ``(repo_name, issue_number)`` and run on the
    CALLER's own connection — so ``_enqueue_drive_queue_local`` can stamp
    ``legs_at_enqueue`` atomically with the very write that declares the
    row, rather than racing a second connection's transaction.

    A NULL/empty ``type`` counts as ``"work"`` — same convention
    :func:`coord.drive_queue.compute_leg_counts` uses (``t = assignment_type
    or "work"``) — which is always in ``WORK_LIKE_TYPES``, so a bare
    ``type IS NULL`` row is counted, never silently dropped.

    #3998: without the infra exclusion, a brand-new row's
    ``legs_at_enqueue`` baseline could be stamped with a leg that never
    actually ran (a 403 from the provider, a worktree-setup error) — the
    exact same over-count :attr:`coord.drive_queue.IssueFacts.
    work_leg_count` must also exclude, via ``_leg_counts_local`` below,
    for ``remaining_fix_rounds`` to read the identical figure at both ends.
    #3654: the exclusion decision now needs a Python call
    (:func:`_is_infra_failed_launch`, via ``coord.failure_class.
    classify_failure``) rather than a plain SQL predicate, so this fetches
    the raw columns per row instead of a SQL-side ``COUNT(*)`` — the same
    "one question, one answer" shape :func:`_leg_counts_local` already uses.
    """
    placeholders = ",".join("?" for _ in WORK_LIKE_TYPES)
    total = 0
    for table in ("assignments", "assignments_archive"):
        try:
            rows = sql.execute(conn,
                f"SELECT status, claude_session_id, failure_reason, "  # noqa: S608 — constant
                f"unreachable_count, cost_usd FROM {table} WHERE repo_name = ? "
                f"AND issue_number = ? AND (type IS NULL OR type IN ({placeholders}))",
                (repo_name, issue_number, *WORK_LIKE_TYPES),
            ).fetchall()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            # Mirrors `_leg_counts_local`: `continue` on the SAME connection
            # so a missing `assignments_archive` (housekeeping never ran)
            # doesn't poison the transaction the caller's write is still
            # inside of (#2983).
            rollback_after_driver_error(conn, exc)
            continue
        for r in rows:
            if not _is_infra_failed_launch(r[0], r[1], r[2], r[3], r[4]):
                total += 1
    return total


def _enqueue_drive_queue_local(
    repo_name: str,
    issue_number: int,
    *,
    machine: str | None = None,
    after: list[str] | None = None,
    position: int | None = None,
    hold_after: bool = False,
    hold_reason: str = "",
    resume_when: str = "",
    hold_scope: str = "entry",
    max_fix_rounds: int | None = None,
    no_acceptance: bool = False,
    plan_destructive: bool = False,
) -> int:
    now = time.time()
    after_json = json.dumps([str(a) for a in (after or [])])
    # #1757: the gate's declared shape AND its starting run state, derived
    # together so "armed" can never disagree with "hold_after".  An `add`
    # without `--hold-after` clears any previous gate rather than leaving a
    # stale `armed` behind — re-declaring the entry re-declares the gate.
    hold_after_int = 1 if hold_after else 0
    hold_state = "armed" if hold_after else ""
    hold_reason = str(hold_reason or "")
    resume_when = str(resume_when or "")
    # #2186: normalized again here so a direct `_local` caller (a test, the
    # daemon handler) gets the same fail-closed-to-`entry` guarantee as the
    # public `enqueue_drive_queue` above, not just callers that went through it.
    hold_scope = "fleet" if str(hold_scope or "") == "fleet" else "entry"
    # #2604: a non-positive override is nonsensical (a drive that fixes
    # nothing is indistinguishable from one that never got a fix round) and
    # would otherwise silently coerce to "no fix rounds at all" — normalize
    # it to "no override" instead, the same fail-closed-to-default posture
    # `_normalize_hold_scope` uses for a malformed `hold_scope`.
    if max_fix_rounds is not None and int(max_fix_rounds) < 1:
        max_fix_rounds = None
    no_acceptance_int = 1 if no_acceptance else 0
    plan_destructive_int = 1 if plan_destructive else 0

    # #2846: wrapped in retry_on_locked like every other write in this
    # module — this upsert is idempotent by natural key (repo_name,
    # issue_number), so re-running the whole closure on a retry is safe. A
    # transient lock from a concurrent writer elsewhere in the daemon now
    # resolves instead of 503ing the caller.
    def _write() -> int:
        conn = get_connection()
        existing = sql.execute(conn,
            "SELECT id FROM drive_queue WHERE repo_name = ? AND issue_number = ?",
            (repo_name, issue_number),
        ).fetchone()
        # #3463: the all-time WORK_LIKE leg count for THIS issue, read on
        # THIS connection right before the write below commits it as the
        # row's new baseline. Recomputed on every `enqueue_drive_queue` call
        # — insert AND update-in-place — never carried forward from a prior
        # `legs_at_enqueue`, so an explicit `add` (whether it lands on a
        # brand-new row after `remove`, or refreshes an already-queued one)
        # always measures this row's spend from "legs as of right now",
        # which is what lets `remaining_fix_rounds` hand out the fresh
        # budget the #3454 ceiling message promises. A bare relaunch never
        # reaches this function at all (it goes through
        # `update_drive_queue_entry` instead), so the #2972 "no fresh
        # budget from a relaunch" guarantee is untouched.
        legs_at_enqueue = _work_leg_count_for_issue_local(
            conn, repo_name, issue_number
        )
        if existing is not None:
            # Already queued → update the operator-declared fields in place
            # rather than creating a second row for the same issue.  Run
            # state (attempts / state / last_reason) is deliberately left
            # alone: that is the tick's column set, written via
            # `update_drive_queue_entry`.  The gate is the exception,
            # because `hold_state`/`hold_probes` are derived from the
            # operator-declared `hold_after` and would otherwise survive
            # their own declaration being withdrawn. `max_fix_rounds`
            # (#2604) is fully replaced too, same as `machine`/`after` — see
            # the public `enqueue_drive_queue`'s docstring.
            sql.execute(conn,
                "UPDATE drive_queue SET machine = ?, after_json = ?, hold_after = ?, "
                "hold_reason = ?, resume_when = ?, hold_state = ?, hold_probes = 0, "
                "hold_scope = ?, max_fix_rounds = ?, no_acceptance = ?, "
                "plan_destructive = ?, legs_at_enqueue = ? WHERE id = ?",
                (
                    machine,
                    after_json,
                    hold_after_int,
                    hold_reason,
                    resume_when,
                    hold_state,
                    hold_scope,
                    max_fix_rounds,
                    no_acceptance_int,
                    plan_destructive_int,
                    legs_at_enqueue,
                    existing["id"],
                ),
            )
            conn.commit()
            return int(existing["id"])
        tail = sql.execute(conn,
            "SELECT MAX(position) AS m FROM drive_queue"
        ).fetchone()
        next_pos = 0 if tail is None or tail["m"] is None else int(tail["m"]) + 1
        new_id = sql.insert_returning_id(
            conn,
            "INSERT INTO drive_queue "
            "(repo_name, issue_number, position, machine, after_json, enqueued_at, "
            " hold_after, hold_reason, resume_when, hold_state, hold_scope, "
            " max_fix_rounds, no_acceptance, plan_destructive, legs_at_enqueue) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                repo_name,
                issue_number,
                next_pos,
                machine,
                after_json,
                now,
                hold_after_int,
                hold_reason,
                resume_when,
                hold_state,
                hold_scope,
                max_fix_rounds,
                no_acceptance_int,
                plan_destructive_int,
                legs_at_enqueue,
            ),
            pk_column="id",
        )
        conn.commit()
        return int(new_id)

    entry_id = retry_on_locked(_write)
    if position is not None:
        # #2846: the row above is already durably committed (upsert by
        # natural key) by the time we get here — the enqueue itself
        # happened. The position move is a *separate* transaction
        # (`_move_drive_queue_entry_local`), and if its own retry budget is
        # exhausted by sustained contention, re-raising here would surface a
        # 503 for a call that in fact succeeded, same shape as the cache-mirror
        # sites above. Log loudly and still return `entry_id`: a position
        # that didn't land self-heals on the next explicit move/renumber
        # (e.g. queue drift correction, or another `add --position`), same
        # self-heal framing used there.
        try:
            _move_drive_queue_entry_local(repo_name, issue_number, position)
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            if not is_lock_contention_error(exc):
                raise
            _log.error(
                "#2846: positioning drive-queue entry %s (repo=%s, issue=%s) "
                "at %s hit a lock that never cleared after retrying; the "
                "entry itself was already enqueued, so not failing the call "
                "— the position will catch up on the next explicit move or "
                "renumber: %s",
                entry_id, repo_name, issue_number, position, exc,
            )
    return entry_id


def dequeue_drive_queue(
    repo_name: str, issue_number: int, *, operator: bool = True
) -> dict:
    """Remove an issue from the drive queue, renumbering what's left — and,
    #3282, own the live driver session that removal orphans.

    Routes to the daemon when ``board_service`` is set. Either way, a
    successful removal is followed by a
    :func:`coord.drive.stop_live_driver_session` attempt: the daemon branch
    lets the daemon's own ``/drive-queue`` ``dequeue`` handler
    (``coord.serve_app.post_drive_queue``) do it — on the daemon host, the
    only machine a drive session's tmux server can actually be reached from
    — and the local branch does it in-process here, since a local
    (non-daemon) write always executes on that same machine. Neither branch
    probes for a driver when nothing was removed (an issue never in the
    queue has nothing to orphan).

    ``operator`` (#3944) records, in the shared `audit_log` (not the
    per-host, one-generation `block_log`), whether this removal is a human
    decision — the default — or part of an automated sweep's own self-heal.
    `coord.board_doctor`'s stranded-prereq guard reads this record to decide
    whether re-adding a dep an operator deliberately took out would second-
    guess that decision; an automated caller (`board_doctor_permissions`'s
    own dequeue action, `upstream_gaps`'s stale-upstream cleanup) passes
    ``operator=False`` so its own removals never read back as a human veto.

    Returns ``{"removed": bool, "driver_ok": bool, "driver_session":
    str | None, "driver_detail": str | None}``. ``driver_session`` is
    ``None`` when no live session was found — nothing to report, the exact
    pre-#3282 behaviour. ``driver_ok`` is only ever ``False`` when a live
    session existed and could not be confirmed dead; ``driver_detail`` then
    says why (see :func:`coord.drive.stop_live_driver_session`'s own
    ``(ok, session, detail)`` contract, which this layers ``removed`` on top
    of unchanged).
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/drive-queue",
        {
            "action": "dequeue",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "operator": bool(operator),
        },
    )
    if resp is not None:
        return {
            "removed": bool(resp.get("deleted")),
            "driver_ok": bool(resp.get("driver_ok", True)),
            "driver_session": resp.get("driver_session"),
            "driver_detail": resp.get("driver_detail"),
        }

    removed = _dequeue_drive_queue_local(repo_name, issue_number, operator=operator)
    driver_ok, driver_session, driver_detail = True, None, None
    if removed:
        from coord.drive import stop_live_driver_session  # noqa: PLC0415

        driver_ok, driver_session, driver_detail = stop_live_driver_session(
            repo_name, issue_number
        )
    return {
        "removed": removed,
        "driver_ok": driver_ok,
        "driver_session": driver_session,
        "driver_detail": driver_detail,
    }


def _dequeue_drive_queue_local(
    repo_name: str, issue_number: int, *, operator: bool = True
) -> bool:
    # #2846: wrapped in retry_on_locked like every other write in this
    # module (DELETE-by-natural-key is idempotent, so extending the retry
    # budget here is pure upside — a transient lock from a concurrent writer
    # elsewhere in the daemon now resolves instead of 503ing the caller).
    def _write() -> bool:
        conn = get_connection()
        cur = sql.execute(conn,
            "DELETE FROM drive_queue WHERE repo_name = ? AND issue_number = ?",
            (repo_name, issue_number),
        )
        removed = cur.rowcount > 0
        if removed:
            _renumber_drive_queue(conn)
        conn.commit()
        return removed

    removed = retry_on_locked(_write)
    if removed:
        # #3944: business tier — shared across hosts (unlike `block_log`,
        # which is per-host) and never swept by retention, so this stays
        # readable no matter which machine the removal was typed on or how
        # long ago it happened. `operator=False` is the one bit that tells
        # `coord.board_doctor`'s stranded-prereq guard this wasn't a human
        # decision to leave the row out.
        _record_audit(
            tier="business",
            category="drive_queue",
            event_type="drive_queue_removed",
            actor="operator" if operator else "system",
            summary=f"Removed {repo_name}#{issue_number} from the drive queue",
            repo=repo_name,
            issue=issue_number,
            details={"operator": bool(operator)},
        )
    return removed


def update_drive_queue_entry(repo_name: str, issue_number: int, **fields) -> bool:
    """Write the tick-owned columns of a queue entry.

    See :data:`_DRIVE_QUEUE_UPDATABLE` for the full accepted set; anything
    else raises ``ValueError``. Most of those columns are tick-owned
    rather than operator-declared; ``after_json`` is the one narrow
    exception, letting an autonomous caller replace just a row's `after=`
    edges without the deploy-gate and fix-round-baseline side effects
    `enqueue_drive_queue`'s full-row upsert carries along with
    `position`/`machine`. A ``last_reason`` update is stamped with its
    capture time
    (``reason_at``, #2133) by ``_update_drive_queue_entry_local`` — the one
    function both this local path and the daemon's ``/drive-queue`` handler
    call, so no caller can write a reason without also dating it.

    Routes to the daemon when ``board_service`` is set. Returns whether a row
    was actually updated.
    """
    unknown = set(fields) - _DRIVE_QUEUE_UPDATABLE
    if unknown:
        raise ValueError(f"not updatable on drive_queue: {sorted(unknown)}")
    svc = _board_service()
    resp = _route_write(
        svc,
        "/drive-queue",
        {
            "action": "update",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "fields": fields,
        },
    )
    if resp is not None:
        return bool(resp.get("updated"))
    return _update_drive_queue_entry_local(repo_name, issue_number, **fields)


def _update_drive_queue_entry_local(
    repo_name: str, issue_number: int, **fields
) -> bool:
    unknown = set(fields) - _DRIVE_QUEUE_UPDATABLE
    if unknown:
        raise ValueError(f"not updatable on drive_queue: {sorted(unknown)}")
    if not fields:
        return False
    if "last_reason" in fields:
        # #2133: `last_reason` is a point-in-time observation (the tick's
        # gate reading at the moment it wrote it), not a live probe. Without
        # a capture timestamp a `blocked` entry's displayed reason ages
        # silently and a stale-but-plausible reason reads as current state
        # — see coord/db.py's CREATE TABLE comment for the incident this
        # closes. Stamped here, the single choke point every `last_reason`
        # write passes through (both the no-daemon local path and the
        # daemon's `/drive-queue` update handler call this same function),
        # so no caller can set one without the other.
        fields = {**fields, "reason_at": time.time()}
    if fields.get("state") == "done" and "intervention_json" not in fields:
        # #4216: a row reaching `done` ("done" literal mirrors
        # `coord.drive_queue.STATE_DONE` — this module cannot import that
        # name without a circular import, see `coord.drive_queue`'s own
        # module docstring) clears any intervention record automatically —
        # the rescue it described, if any, is moot once the row is finished,
        # and leaving it would show a stale "held: ..." reason on a row that
        # is actually done. Skipped when the SAME call already supplies its
        # own `intervention_json` (none does today), so a future caller
        # that wants to set `state="done"` and a fresh record in one write
        # is never silently overridden.
        fields = {**fields, "intervention_json": ""}
    if fields.get("state") == "done":
        # #4217: a row reaching `done` also drops its rescue watermark (see
        # `clear_rescue_watch` below) — a future `coord drive-queue add` for
        # the same repo#issue starts the #4217 sweep fresh rather than
        # comparing its very first live SHA read against a watermark this
        # row's earlier run left behind.
        clear_rescue_watch(repo_name, issue_number)

    # #2846: wrapped in retry_on_locked like every other write in this
    # module (UPDATE-by-natural-key is idempotent, so extending the retry
    # budget here is pure upside — a transient lock from a concurrent writer
    # elsewhere in the daemon now resolves instead of 503ing the caller).
    def _write() -> bool:
        conn = get_connection()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        cur = sql.execute(conn,
            f"UPDATE drive_queue SET {assignments} "  # noqa: S608 — names whitelisted above
            "WHERE repo_name = ? AND issue_number = ?",
            (*fields.values(), repo_name, issue_number),
        )
        conn.commit()
        return cur.rowcount > 0

    return retry_on_locked(_write)


def set_drive_queue_intervention(
    repo_name: str,
    issue_number: int,
    *,
    by: str,
    did: str,
    next_step: str,
    sha: str | None = None,
    stale_after_seconds: float | None = None,
    now: float | None = None,
) -> bool:
    """Record a #4216 out-of-band-rescue note on REPO#ISSUE's drive-queue row.

    Written by ``coord drive-queue note`` whenever an operator or agent
    rescues a row outside the queue's own commands (a hand push, a fix to a
    red base, a CI rerun) — something the tick itself has no way to observe.
    The record is a plain JSON object (``by``/``did``/``next``/``sha``/
    ``at``/``stale_after``); :func:`coord.drive_queue.
    format_intervention_reason` is what turns it into the row's displayed
    reason (``coord drive-queue list``, the board API, the dashboard) —
    this function only stores it.

    *stale_after_seconds* is ``None`` unless the caller overrides it — a
    `None` reads as "use :data:`coord.drive_queue.
    INTERVENTION_DEFAULT_STALE_SECONDS`" at DISPLAY time (never baked in
    here), so a later change to that default also applies to every
    already-recorded row, not just new ones. *now* mirrors every other
    ``now=`` parameter in this tree (DQ-2's "no ambient state" rule) —
    ``None`` reads the wall clock.

    Routes to the daemon the same way :func:`update_drive_queue_entry`
    already does (this is a thin wrapper around it); returns whether a row
    was actually updated.
    """
    record: dict[str, Any] = {
        "by": by,
        "did": did,
        "next": next_step,
        "sha": sha,
        "at": time.time() if now is None else now,
        "stale_after": (
            stale_after_seconds if stale_after_seconds and stale_after_seconds > 0
            else None
        ),
    }
    return update_drive_queue_entry(
        repo_name, issue_number, intervention_json=json.dumps(record)
    )


def clear_drive_queue_intervention(repo_name: str, issue_number: int) -> bool:
    """Remove REPO#ISSUE's #4216 intervention record, if any.

    Also happens automatically the moment a row reconciles to `done` (see
    ``_update_drive_queue_entry_local``'s own state="done" clear) — this is
    the explicit ``coord drive-queue note --clear`` path for every other
    case: the rescue turned out to be unnecessary, or was recorded against
    the wrong row.
    """
    return update_drive_queue_entry(repo_name, issue_number, intervention_json="")


# ── #4217 out-of-band rescue watermark (board truth 2/3) ────────────────────
#
# A `blocked` drive-queue row carries no branch/head column of its own
# (`coord.drive_queue.QueueEntry` is keyed on repo+issue alone) — detecting
# "did someone push to this row's branch since the sweep last looked" needs
# a durable watermark `coord.reconcile.reconcile_rescued_blocked_rows` can
# compare each tick's live branch SHA against. `intervention_json` (#4216)
# is NOT that watermark: an operator's own `--clear`, a fresh `coord
# drive-queue note`, or the row reaching `done` can all rewrite/clear it at
# any time, and none of those events should make an UNCHANGED branch look
# "newly pushed" on the very next tick. This is its own `board_meta` row
# instead — same single-JSON-blob-per-key, trimmed-from-the-front shape as
# `_PR_MERGE_CI_RERUN_META_KEY` above — keyed by `repo#issue`, holding
# ``{"baseline": <SHA the sweep last confirmed this row sitting on>,
# "resumed_sha": <SHA the sweep already reset Test/Review for, or None>}``.
_RESCUE_WATCH_META_KEY = "drive_queue_rescue_watch"

#: Cap on the number of (repo, issue) watermarks tracked at once — same
#: "never allowed to grow the `board_meta` row without bound" rationale as
#: :data:`PR_MERGE_CI_RERUN_LIMIT`.
RESCUE_WATCH_LIMIT = 1000


def _rescue_watch_key(repo_name: str, issue_number: int) -> str:
    return f"{repo_name}#{issue_number}"


def _load_rescue_watch_raw(conn) -> dict[str, dict]:
    row = sql.execute(
        conn, "SELECT value FROM board_meta WHERE key = ?",
        (_RESCUE_WATCH_META_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def get_rescue_watch(repo_name: str, issue_number: int) -> dict | None:
    """The #4217 rescue watermark for *repo_name*#*issue_number*, or
    ``None`` when this row has never been observed by the sweep.

    **Local-DB read only**, same ``_thin_client_local_board_guard`` limitation
    as :func:`pr_merge_ci_rerun_already_attempted`: this lives in
    ``board_meta`` on the canonical board (the daemon host). The sweep that
    owns this (:func:`coord.reconcile.reconcile_rescued_blocked_rows`) only
    ever runs daemon-side (see that function's own docstring for why), so a
    thin-client call is never a concern in practice — the guard is here
    anyway so a misuse fails loudly rather than silently reading/writing an
    empty local copy.
    """
    _thin_client_local_board_guard("get_rescue_watch")
    data = _load_rescue_watch_raw(get_connection())
    found = data.get(_rescue_watch_key(repo_name, issue_number))
    return found if isinstance(found, dict) else None


def set_rescue_watch(
    repo_name: str, issue_number: int, *, baseline: str, resumed_sha: str | None
) -> None:
    """Persist *repo_name*#*issue_number*'s #4217 rescue watermark.

    Local-DB write only, same scope caveat as :func:`get_rescue_watch`.
    """
    _thin_client_local_board_guard("set_rescue_watch")
    conn = get_connection()

    def _write() -> None:
        data = _load_rescue_watch_raw(conn)
        data[_rescue_watch_key(repo_name, issue_number)] = {
            "baseline": baseline, "resumed_sha": resumed_sha,
        }
        if len(data) > RESCUE_WATCH_LIMIT:
            data = dict(list(data.items())[-RESCUE_WATCH_LIMIT:])
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            (_RESCUE_WATCH_META_KEY, json.dumps(data)),
            conflict_columns=["key"],
        )
        conn.commit()

    retry_on_locked(_write)


def clear_rescue_watch(repo_name: str, issue_number: int) -> None:
    """Drop *repo_name*#*issue_number*'s #4217 rescue watermark.

    Called automatically once the row reconciles to ``done`` (see
    ``_update_drive_queue_entry_local``'s own state="done" clear, mirroring
    how that same write clears ``intervention_json``) so a future re-add of
    the same repo#issue starts the sweep fresh rather than comparing its
    first live SHA read against a watermark an earlier run of this row
    left behind. Local-DB write only, same scope caveat as
    :func:`get_rescue_watch`.
    """
    _thin_client_local_board_guard("clear_rescue_watch")
    conn = get_connection()

    def _write() -> None:
        data = _load_rescue_watch_raw(conn)
        key = _rescue_watch_key(repo_name, issue_number)
        if key not in data:
            return
        del data[key]
        sql.upsert(
            conn, "board_meta", ["key", "value"],
            (_RESCUE_WATCH_META_KEY, json.dumps(data)),
            conflict_columns=["key"],
        )
        conn.commit()

    retry_on_locked(_write)


def move_drive_queue_entry(
    repo_name: str, issue_number: int, to_position: int
) -> bool:
    """Move a queue entry to *to_position*, renumbering the affected span.

    ``to_position`` is clamped into range, and the whole queue is rewritten to
    a dense 0-based sequence in one transaction — no gaps, no collisions, no
    fractional positions.

    Routes to the daemon when ``board_service`` is set. Returns whether the
    entry exists (``False`` when there is nothing to move).
    """
    svc = _board_service()
    resp = _route_write(
        svc,
        "/drive-queue",
        {
            "action": "move",
            "repo_name": repo_name,
            "issue_number": issue_number,
            "to_position": to_position,
        },
    )
    if resp is not None:
        return bool(resp.get("moved"))
    return _move_drive_queue_entry_local(repo_name, issue_number, to_position)


def _move_drive_queue_entry_local(
    repo_name: str, issue_number: int, to_position: int
) -> bool:
    # #2846: wrapped in retry_on_locked like every other write in this
    # module. Re-running this whole read-then-renumber closure on a retry is
    # safe — it recomputes the target order fresh against the *current*
    # queue each attempt, so a transient lock from a concurrent writer
    # elsewhere in the daemon now resolves instead of 503ing the caller.
    def _write() -> bool:
        conn = get_connection()
        rows = sql.execute(conn,
            "SELECT id, repo_name, issue_number FROM drive_queue ORDER BY position, id"
        ).fetchall()
        order = [int(r["id"]) for r in rows]
        target = next(
            (
                int(r["id"])
                for r in rows
                if r["repo_name"] == repo_name and int(r["issue_number"]) == issue_number
            ),
            None,
        )
        if target is None:
            return False
        order.remove(target)
        dest = max(0, min(int(to_position), len(order)))
        order.insert(dest, target)
        for index, row_id in enumerate(order):
            sql.execute(conn,
                "UPDATE drive_queue SET position = ? WHERE id = ?", (index, row_id)
            )
        conn.commit()
        return True

    return retry_on_locked(_write)


def get_drive_queue_entry(repo_name: str, issue_number: int) -> dict | None:
    """The (at most one) drive-queue entry for an issue, or ``None``.

    Routes to the daemon when ``board_service`` is set, else reads the local
    DB directly. ``after_json`` comes back as a list either way.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_drive_queue_entry  # noqa: PLC0415

        return fetch_drive_queue_entry(svc, repo_name, issue_number)
    return _get_drive_queue_entry_local(repo_name, issue_number)


def _get_drive_queue_entry_local(repo_name: str, issue_number: int) -> dict | None:
    conn = get_connection()
    row = sql.execute(conn,
        f"SELECT {_DRIVE_QUEUE_COLUMNS} FROM drive_queue "  # noqa: S608 — constant
        "WHERE repo_name = ? AND issue_number = ?",
        (repo_name, issue_number),
    ).fetchone()
    return _decode_drive_queue_row(row) if row is not None else None


def _get_drive_queue_archive_entry_local(
    repo_name: str, issue_number: int
) -> dict | None:
    """The archived drive-queue entry for one issue, or ``None``.

    #3296: a live-table miss for (repo_name, issue_number) is ambiguous —
    "never queued" and "archived after going terminal" look identical
    without this. Callers that want to tell them apart (the `?state=`
    history read in ``coord.serve_app``) fall back to this. Defensive
    against ``drive_queue_archive`` not existing yet, same guard as
    :func:`_drive_queue_archive_rows_local`.
    """
    conn = get_connection()
    try:
        row = sql.execute(
            conn,
            f"SELECT {_DRIVE_QUEUE_COLUMNS} FROM drive_queue_archive "  # noqa: S608 — constant
            "WHERE repo_name = ? AND issue_number = ?",
            (repo_name, issue_number),
        ).fetchone()
    except sql.driver_errors() as exc:  # #2784: not just sqlite3.OperationalError
        rollback_after_driver_error(conn, exc)
        return None
    return _decode_drive_queue_row(row) if row is not None else None


def list_drive_queue(repo_name: str | None = None) -> list[dict]:
    """Every drive-queue entry in run order, optionally filtered to one repo.

    Routes to the daemon when ``board_service`` is set, else reads the local
    DB directly. ``after_json`` comes back as a list either way.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_drive_queue  # noqa: PLC0415

        return fetch_drive_queue(svc, repo_name)
    return _list_drive_queue_local(repo_name)


def _list_drive_queue_local(
    repo_name: str | None = None, *, state: str | None = None
) -> list[dict]:
    """Live ``drive_queue`` rows, optionally filtered to one repo and/or one
    ``state`` value.

    #3296: an explicit ``state`` filter also pulls in matching
    ``drive_queue_archive`` rows — ``coord.housekeeping.sweep()`` moves
    terminal drive-queue rows there once they age out of the retention
    window, and a caller asking "show me every `done` entry" must not have
    them silently vanish the moment they're archived. Omitting ``state``
    (the pre-#3296 call shape every other caller in this module still uses)
    reads only the live table, unchanged.
    """
    conn = get_connection()
    where: list[str] = []
    params: list[object] = []
    if repo_name:
        where.append("repo_name = ?")
        params.append(repo_name)
    if state:
        where.append("state = ?")
        params.append(state)
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    rows = sql.execute(
        conn,
        f"SELECT {_DRIVE_QUEUE_COLUMNS} FROM drive_queue{clause} "  # noqa: S608 — constant
        "ORDER BY position, id",
        params,
    ).fetchall()
    entries = [_decode_drive_queue_row(r) for r in rows]
    if state:
        entries.extend(_drive_queue_archive_rows_local(repo_name, state))
    return entries


def _drive_queue_archive_rows_local(repo_name: str | None, state: str) -> list[dict]:
    """``drive_queue_archive`` rows matching *state* (+ optional *repo_name*).

    Defensive against ``drive_queue_archive`` not existing yet — it is only
    created the first time ``coord.housekeeping.sweep()`` archives a
    drive-queue row — mirroring
    :func:`coord.merge_queue._archived_merged_issue_keys`'s guard for the
    same not-yet-archived case on ``merge_queue_archive``.
    """
    conn = get_connection()
    where = ["state = ?"]
    params: list[object] = [state]
    if repo_name:
        where.append("repo_name = ?")
        params.append(repo_name)
    try:
        rows = sql.execute(
            conn,
            f"SELECT {_DRIVE_QUEUE_COLUMNS} FROM drive_queue_archive "  # noqa: S608 — constant
            f"WHERE {' AND '.join(where)} ORDER BY id",
            params,
        ).fetchall()
    except sql.driver_errors() as exc:  # #2784: not just sqlite3.OperationalError
        rollback_after_driver_error(conn, exc)
        return []
    return [_decode_drive_queue_row(r) for r in rows]


def get_issue_titles(keys: Iterable[tuple[str, int]]) -> dict[str, str]:
    """Best-effort issue titles for ``(repo_name, issue_number)`` pairs, keyed
    ``"repo_name#N"`` — backs ``GET /api/drive-queue``'s ``titles`` sibling
    field (#3160).

    Routes to the daemon when ``board_service`` is set — one ``GET
    /issue/{repo}/{n}`` per unique key via :func:`coord.client.fetch_issue`,
    the same routed single-issue read ``coord.reconcile`` already relies on —
    else reads the local ``issues`` table directly. This split matters: a
    thin client (``coord web`` pointed at a remote daemon) has no local
    ``issues`` table, so a bare local SELECT here would silently return an
    empty map and reintroduce the exact bug this function exists to fix.

    Best-effort like ``coord.reports._lookup_titles``: an issue absent from
    the ``issues`` table (not yet synced) is simply missing from the returned
    map — never an empty string, never a raised error.
    """
    unique = sorted({(repo, int(number)) for repo, number in keys})
    if not unique:
        return {}
    out: dict[str, str] = {}
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_issue  # noqa: PLC0415

        for repo, number in unique:
            row = fetch_issue(svc, repo, number)
            if row is not None and row.get("title"):
                out[f"{repo}#{number}"] = row["title"]
        return out
    conn = get_connection()
    for repo, number in unique:
        row = sql.execute(
            conn,
            "SELECT title FROM issues WHERE repo_name = ? AND number = ?",
            (repo, number),
        ).fetchone()
        if row is not None and row["title"]:
            out[f"{repo}#{number}"] = row["title"]
    return out


def cached_open_issues(repo_names: Iterable[str]) -> list[dict]:
    """Cached issue rows (``repo_name``, ``number``, ``title``, ``body``,
    ``state``, ``labels`` — ``labels`` decoded to a plain ``list[str]``) for
    every ``repo_names`` entry, straight off the locally-cached ``issues``
    table — backs ``coord plans --lint-epics``'
    :func:`coord.plans.find_unlabelled_epics` scan (#3227) and
    ``--lint-stale-epics``' :func:`coord.plans.find_stale_epics` scan
    (#3228), which needs ``body`` to parse each epic's declared children.

    Routes to the daemon when ``board_service`` is set, else reads the local
    ``issues`` table directly — the same split as :func:`get_issue_titles`,
    for the same reason: a thin client (``coord web``/``coord plans`` pointed
    at a remote daemon) has no local ``issues`` table, so a bare local SELECT
    here would silently return an empty list and the lint would falsely
    report "clean" on every machine but the daemon host.

    Fail-soft like :func:`fetch_leg_counts`/``coord.reports._default_completed_source``:
    an unreadable local DB (or a daemon predating the ``/issues`` route, or
    any transport failure) degrades to ``[]`` rather than raising — a lint
    scan should never crash the rest of ``coord plans``' output over this.
    """
    names = sorted({r for r in repo_names if r})
    if not names:
        return []
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_cached_issues  # noqa: PLC0415

        return fetch_cached_issues(svc, names)
    return _cached_open_issues_local(names)


def _cached_open_issues_local(repo_names: list[str] | None = None) -> list[dict]:
    """Local-DB half of :func:`cached_open_issues` — also what the daemon's
    ``GET /issues`` route runs, on the daemon's own DB, to serve a thin
    client's request. ``repo_names=None`` reads every repo's rows.
    """
    try:
        conn = get_connection()
        if repo_names:
            placeholders = ",".join("?" for _ in repo_names)
            rows = sql.execute(
                conn,
                "SELECT repo_name, number, title, body, state, labels FROM issues "  # noqa: S608 — placeholders only
                f"WHERE repo_name IN ({placeholders})",
                tuple(repo_names),
            ).fetchall()
        else:
            rows = sql.execute(
                conn, "SELECT repo_name, number, title, body, state, labels FROM issues"
            ).fetchall()
    except Exception:  # noqa: BLE001 — an unreadable cache is an empty scan
        return []
    out: list[dict] = []
    for r in rows:
        row = dict(r)
        try:
            row["labels"] = json.loads(row.get("labels") or "[]")
        except (TypeError, ValueError):
            row["labels"] = []
        out.append(row)
    return out


def leg_counts() -> dict[str, dict[str, int]]:
    """All-time per-issue assignment leg counts by type, keyed ``"repo#N"``
    (#3060) — backs ``GET /api/drive-queue``'s ``leg_counts`` sibling field.

    Unlike ``drive_queue.attempts`` (a relaunch counter on the queue ROW,
    reset by a relaunch while the fix budget it's meant to track keeps
    burning — #2972), this counts every dispatched assignment leg for that
    issue, ALL TIME, and never resets. Spans both ``assignments`` and
    ``assignments_archive`` — ``coord housekeeping`` MOVES (never deletes)
    terminal assignments older than the retention window (default 30 days,
    ``COORD_ARCHIVE_RETENTION_DAYS``) into the archive table, and a
    long-lived queue entry would otherwise see its early legs silently
    disappear from the count as they age past that window.

    Routes to the daemon when ``board_service`` is set, else reads the local
    DB directly — the counts come from the ``assignments`` table, which only
    exists wherever the DB actually lives, so (unlike a pure computation
    such as :func:`coord.drive_queue.summarize_drive_queue`) this cannot be
    satisfied locally by a thin client the way ``_read_drive_queue()`` reads
    the drive-queue table.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_leg_counts  # noqa: PLC0415

        return fetch_leg_counts(svc)
    return _leg_counts_local()


def _leg_counts_local() -> dict[str, dict[str, int]]:
    from coord.drive_queue import (  # noqa: PLC0415
        INFRA_FAILED_LAUNCH_KEY,
        compute_leg_counts,
    )

    conn = get_connection()
    rows: list[tuple[str, int, str]] = []
    # #3998: a WORK_LIKE row that never started a worker session goes into
    # its OWN bucket, counted separately below — see
    # `_is_infra_failed_launch`'s docstring. Scoped to WORK_LIKE types only
    # (matching `_work_leg_count_for_issue_local`'s own scope): a
    # `review`/`smoke`/other non-WORK_LIKE row keeps counting exactly as
    # before this issue, since only the #2972 WORK-leg ceiling is wrong
    # about never-started launches.
    infra_rows: list[tuple[str, int, str]] = []
    for table in ("assignments", "assignments_archive"):
        try:
            result = sql.execute(conn,
                f"SELECT repo_name, issue_number, type, status, "  # noqa: S608 — constant
                f"claude_session_id, failure_reason, unreachable_count, "
                f"cost_usd FROM {table}",
            ).fetchall()
        except sql.driver_errors() as exc:  # #2784: was sqlite3.OperationalError only
            # Mirrors `_list_issue_numbers_with_assignments_local`: `continue`
            # goes straight back round the loop on the SAME connection, so on
            # Postgres a missing `assignments_archive` (the exact case named
            # below) would otherwise abort the transaction and poison every
            # later query on this connection (#2983).
            rollback_after_driver_error(conn, exc)
            continue  # assignments_archive may not exist yet (housekeeping never ran)
        for r in result:
            repo_name, issue_number, assignment_type = r[0], r[1], r[2]
            is_work_like = (assignment_type or "work") in WORK_LIKE_TYPES
            if is_work_like and _is_infra_failed_launch(
                r[3], r[4], r[5], r[6], r[7]
            ):
                infra_rows.append((repo_name, issue_number, assignment_type))
            else:
                rows.append((repo_name, issue_number, assignment_type))
    counts = compute_leg_counts(rows)
    # #3998: fold the infra-failed-launch rows in too, under the reserved
    # `INFRA_FAILED_LAUNCH_KEY` pseudo-type — never a real `AssignmentType`,
    # so every `kind in WORK_LIKE` consumer (`build_board_view`'s
    # `work_leg_count` fold, `coord.commands.drive_queue`'s `lifetime_legs`
    # display) excludes it automatically, while `IssueFacts.
    # infra_failed_leg_count` still has a count to read.
    for key, by_type in compute_leg_counts(infra_rows).items():
        counts.setdefault(key, {})[INFRA_FAILED_LAUNCH_KEY] = sum(by_type.values())
    return counts


def list_audit_log(
    *,
    since: float | None = None,
    until: float | None = None,
    event_type: str | None = None,
    category: str | None = None,
    repo: str | None = None,
    issue: int | None = None,
    assignment_id: str | None = None,
    tier: str | None = None,
    limit: int = 200,
    cursor: str | None = None,
) -> dict:
    """Paginated read over the audit trail (#1037) — routes to the daemon
    when ``board_service`` is set, else queries the local DB directly.

    Unlike :func:`list_issue_context` (fail-soft — it rides the briefing
    read-path), a daemon-fetch failure here propagates: ``coord audit`` is
    the user's explicit ask for this data, so a transport/HTTP error should
    surface as a CLI error, not silently render an empty log.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_audit_log  # noqa: PLC0415

        return fetch_audit_log(
            svc,
            since=since, until=until, event_type=event_type, category=category,
            repo=repo, issue=issue, assignment_id=assignment_id, tier=tier,
            limit=limit, cursor=cursor,
        )
    from coord.audit import query_audit_log  # noqa: PLC0415

    return query_audit_log(
        since=since, until=until, event_type=event_type, category=category,
        repo=repo, issue=issue, assignment_id=assignment_id, tier=tier,
        limit=limit, cursor=cursor,
    )


def list_reports() -> dict:
    """The report catalogue (#1742) — daemon when ``board_service`` is set,
    local registry otherwise.

    Same seam shape as :func:`list_audit_log`, and the same fail-loud
    policy: ``coord report list`` is an explicit read, so a transport error
    surfaces rather than rendering an empty catalogue.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_report_catalogue  # noqa: PLC0415

        return fetch_report_catalogue(svc)
    from coord.reports import catalogue  # noqa: PLC0415

    return catalogue()


def run_report(report_id: str, params: dict[str, str] | None = None) -> dict:
    """Run a report (#1742) and return its ``ReportResult`` as a dict.

    The fold is deliberately **server-side**: a thin client's
    ``~/.coord/coordinator.remote.yml`` is a cache, the audit trail lives on
    the daemon host, and a client-side fold would both be wrong off-host and
    drift from the daemon's answer. So when ``board_service`` is set this is
    a ``GET /report/{id}``, and the CLI renders exactly what the daemon
    computed.
    """
    svc = _board_service()
    if svc is not None:
        from coord.client import fetch_report  # noqa: PLC0415

        return fetch_report(svc, report_id, params or {})
    from coord.reports import run_report as _run_report  # noqa: PLC0415

    return _run_report(report_id, params or {}).to_dict()


def _list_issue_context_local(repo_name: str, issue_number: int) -> list[dict]:
    conn = get_connection()
    rows = sql.execute(conn,
        "SELECT id, pinned, source, body, created_at, resolved_at, resolved_note "
        "FROM issue_context "
        "WHERE repo_name = ? AND issue_number = ? ORDER BY created_at",
        (repo_name, issue_number),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "pinned": bool(r["pinned"]),
            "source": r["source"],
            "body": r["body"],
            "created_at": r["created_at"],
            # #3148: NULL until a later review explicitly resolves/waives
            # this entry (e.g. an approve carrying it forward as settled).
            "resolved_at": r["resolved_at"],
            "resolved_note": r["resolved_note"],
        }
        for r in rows
    ]


def render_issue_context_entries(
    entries: list[dict],
    *,
    max_entries: int = ISSUE_CONTEXT_MAX_ENTRIES,
    max_chars: int = ISSUE_CONTEXT_MAX_CHARS,
) -> str:
    """Render raw entries into the markdown digest block (pure function): pinned
    criticals first (oldest-first, so the foundational pin stays on top), then
    non-pinned notes newest-first, total capped at *max_entries* and the whole
    block char-capped.  Returns "" when there are no entries (caller omits the
    section).  Shared by the briefing read-path and ``coord context show``.

    #3113: the char cap used to slice the joined block at a raw character
    offset, which cuts clean through whichever entry straddles the cutoff —
    including a ``source="review"`` entry, which carries a reviewer's
    ``## Blocking findings`` section verbatim (#2466) and is the fix worker's
    one authoritative record of what to fix. Two reviews racing for the same
    work assignment (#3113's root cause) each add their own ``source="review"``
    entry, and two full blocking sections routinely exceed this cap on their
    own — the old behavior silently truncated one mid-word. Entries whose
    ``source`` is ``"review"`` are therefore exempt from the char cap: they
    always render in full; only non-review lines are eligible to be dropped
    (oldest-selected-first) to bring the rest of the block back toward
    *max_chars*. Order is otherwise unchanged from before this exemption
    existed (pinned first, then notes newest-first) whenever no truncation is
    needed at all — the overwhelmingly common case. When truncation DOES
    trigger, the rebuilt block instead orders as protected-review-lines then
    kept-other-lines, which can differ from the untruncated ordering above.

    Only the newest ``ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES`` review
    entries get this uncapped treatment — otherwise a heavily-iterated issue
    could accumulate up to *max_entries* uncapped multi-KB review sections in
    every future briefing. Older review entries beyond that fall back into
    the normal char-capped/droppable pool alongside every other source.
    """
    if not entries:
        return ""
    pinned = sorted(
        (e for e in entries if e.get("pinned")), key=lambda e: e.get("created_at") or 0
    )
    notes = sorted(
        (e for e in entries if not e.get("pinned")),
        key=lambda e: e.get("created_at") or 0,
        reverse=True,
    )
    note_slots = max(0, max_entries - len(pinned))

    def _fmt(e: dict) -> str:
        tag = "📌 " if e.get("pinned") else ""
        src = f"  _[{e['source']}]_" if e.get("source") else ""
        # #3148: a resolved entry (e.g. a blocking finding an approve
        # explicitly waived) stays in the digest — deleting it would lose the
        # audit trail of "raised, then waived, by whom" — but must render as
        # visibly settled so a later re-review doesn't read it as still
        # outstanding and mechanically re-block on it.
        resolved_note = (e.get("resolved_note") or "").strip()
        resolved = (
            f"  ✅ **RESOLVED** — {resolved_note}" if resolved_note else ""
        )
        return f"- {tag}{(e.get('body') or '').strip()}{src}{resolved}"

    # (entry, formatted line), in display order — pinned first, then the
    # newest notes up to the max_entries budget.
    selected = [(e, _fmt(e)) for e in pinned] + [(e, _fmt(e)) for e in notes[:note_slots]]
    entries_dropped = max(0, len(notes) - note_slots)

    lines = [line for _, line in selected]
    block = "\n".join(lines)
    if entries_dropped > 0:
        marker = f"- _… {entries_dropped} older note(s) trimmed — `coord context show` for all_"
        block = f"{block}\n{marker}" if block else marker

    if len(block) <= max_chars:
        return block

    # Char-cap truncation is needed. Split into review-sourced (protected,
    # always kept whole) vs everything else (eligible to be trimmed). Only
    # the newest ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES review entries are
    # protected — older ones fall back into the trimmable pool so a
    # heavily-iterated issue can't accumulate unbounded uncapped review text
    # (see the docstring above).
    review_entries_newest_first = sorted(
        (e for e, _ in selected if e.get("source") == "review"),
        key=lambda e: e.get("created_at") or 0,
        reverse=True,
    )
    protected_ids = {
        id(e)
        for e in review_entries_newest_first[:ISSUE_CONTEXT_MAX_UNCAPPED_REVIEW_ENTRIES]
    }
    review_lines = [line for e, line in selected if id(e) in protected_ids]
    other_lines = [line for e, line in selected if id(e) not in protected_ids]
    review_len = sum(len(x) + 1 for x in review_lines)  # +1 per joining newline
    budget = max(0, max_chars - review_len)

    kept_other: list[str] = []
    used = 0
    for line in other_lines:
        needed = len(line) + 1
        if used + needed > budget:
            break
        kept_other.append(line)
        used += needed

    total_dropped = entries_dropped + (len(other_lines) - len(kept_other))
    final_lines = review_lines + kept_other
    if total_dropped > 0:
        final_lines.append(
            f"- _… {total_dropped} older note(s) trimmed — `coord context show` for all_"
        )
    return "\n".join(final_lines)


def render_issue_context(
    repo_name: str,
    issue_number: int,
    *,
    max_entries: int = ISSUE_CONTEXT_MAX_ENTRIES,
    max_chars: int = ISSUE_CONTEXT_MAX_CHARS,
) -> str:
    """Render an issue's curated context digest (routes the list read to the
    daemon when set).  Returns "" when empty.  This is what the briefing
    read-path prepends and what ``coord fix-briefing`` includes.

    #3676: ``SIBLING_LESSON_SOURCE`` entries are left out — they are lessons
    carried over from OTHER issues in the same epic/milestone, rendered as
    their own "Lessons from siblings" section by
    :func:`coord.briefing_lessons.sibling_lessons_block`, and must not eat
    this digest's per-issue entry budget."""
    return render_issue_context_entries(
        [
            e for e in list_issue_context(repo_name, issue_number)
            if e.get("source") != SIBLING_LESSON_SOURCE
        ],
        max_entries=max_entries,
        max_chars=max_chars,
    )


def issue_context_block(repo_name: str, issue_number: int) -> str:
    """The full briefing section (header + digest) prepended to the TOP of every
    agent briefing (#603), or "" when there is no context.

    This is the read-path: it carries findings from earlier attempts on the
    issue (cross-repo dependencies, failed approaches, hard constraints) so the
    next agent doesn't rediscover or contradict them.  FULLY fail-soft — this
    runs on the dispatch hot path, so ANY failure (daemon miss, DB hiccup,
    cross-thread conn) degrades to "no block" and never breaks a dispatch.
    """
    try:
        digest = render_issue_context(repo_name, issue_number)
    except Exception:  # noqa: BLE001 — never let a context read break dispatch
        return ""
    if not digest:
        return ""
    return (
        "## ⚠️ Issue context — READ THIS FIRST\n\n"
        "Findings carried forward from earlier work on this issue (cross-repo "
        "dependencies, approaches already tried, hard constraints). Treat these "
        "as authoritative — do **not** rediscover or contradict them; build on "
        "them. 📌 = pinned critical. ✅ RESOLVED = a prior finding a later "
        "review explicitly waived/resolved (e.g. an approve) — settled, not "
        "still outstanding.\n\n"
        f"{digest}\n\n"
        "---\n\n"
    )


# ── Purge ──────────────────────────────────────────────────────────────────────

def count_purgeable(older_than_secs: float) -> tuple[int, int]:
    """``(assignments, closed_issues)`` :func:`purge_done_assignments_split` would delete.

    Routes to the daemon's ``POST /purge`` (``dry_run=True``) when
    ``board_service`` is set, else counts against the local DB.  #2895: the
    TUI's purge confirmation prompt reads this over HTTP — it no longer opens
    ``coord.db`` itself — so the number it shows and the number it deletes
    come from the same engine.
    """
    svc = _board_service()
    resp = _route_write(
        svc, "/purge", {"older_than_secs": older_than_secs, "dry_run": True}
    )
    if resp is not None:
        return int(resp.get("assignments", 0)), int(resp.get("issues", 0))
    return _count_purgeable_local(older_than_secs)


def _count_purgeable_local(older_than_secs: float) -> tuple[int, int]:
    """Backend adapter for :func:`count_purgeable` — counts, deletes nothing."""
    cutoff = time.time() - older_than_secs
    conn = get_connection()
    assignments = sql.execute(conn,
        "SELECT COUNT(*) FROM assignments "
        "WHERE status IN ('done', 'failed') "
        "AND finished_at IS NOT NULL "
        "AND finished_at < ?",
        (cutoff,),
    ).fetchone()[0]
    issues = sql.execute(conn,
        "SELECT COUNT(*) FROM issues "
        "WHERE state = 'closed' "
        "AND synced_at IS NOT NULL "
        "AND synced_at < ?",
        (cutoff,),
    ).fetchone()[0]
    return int(assignments), int(issues)


def purge_done_assignments_split(older_than_secs: float) -> tuple[int, int]:
    """Delete old done/failed assignments + closed issues; return per-table counts.

    Routes to the daemon's ``POST /purge`` when ``board_service`` is set, else
    deletes from the local DB.  The per-table split (rather than
    :func:`purge_done_assignments`'s single total) is what the TUI's purge
    toast reports, so it matches the confirmation prompt fed by
    :func:`count_purgeable`.
    """
    svc = _board_service()
    resp = _route_write(
        svc, "/purge", {"older_than_secs": older_than_secs, "dry_run": False}
    )
    if resp is not None:
        return int(resp.get("assignments", 0)), int(resp.get("issues", 0))
    return _purge_done_assignments_local(older_than_secs)


def _purge_done_assignments_local(older_than_secs: float) -> tuple[int, int]:
    """Backend adapter for :func:`purge_done_assignments_split`.

    Removes from two tables:

    * ``assignments`` — rows where ``status IN ('done', 'failed')`` and
      ``finished_at < now - older_than_secs``.
    * ``issues`` — rows where ``state = 'closed'`` and
      ``synced_at < now - older_than_secs``.
    """
    cutoff = time.time() - older_than_secs
    conn = get_connection()
    deleted_assignments = sql.execute(conn,
        "DELETE FROM assignments "
        "WHERE status IN ('done', 'failed') "
        "AND finished_at IS NOT NULL "
        "AND finished_at < ?",
        (cutoff,),
    ).rowcount
    deleted_issues = sql.execute(conn,
        "DELETE FROM issues "
        "WHERE state = 'closed' "
        "AND synced_at IS NOT NULL "
        "AND synced_at < ?",
        (cutoff,),
    ).rowcount
    # #603: backstop — drop context for any issue no longer open (closed or
    # already purged above), in case drop-on-close was missed.
    sql.execute(conn,
        "DELETE FROM issue_context WHERE (repo_name, issue_number) NOT IN "
        "(SELECT repo_name, number FROM issues WHERE state = 'open')"
    )
    conn.commit()
    return int(deleted_assignments), int(deleted_issues)


def purge_done_assignments(older_than_days: float = 7.0) -> int:
    """Total rows deleted by a purge older than *older_than_days* days.

    Thin day-denominated wrapper over :func:`purge_done_assignments_split`
    (which is seconds-denominated because that is the unit the TUI's Settings
    retention field uses).  Kept so a future ``coord purge`` CLI command or
    maintenance hook has the simple "how many rows went away" shape.
    """
    assignments, issues = purge_done_assignments_split(older_than_days * 86_400)
    return assignments + issues
