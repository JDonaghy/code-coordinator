"""Report engine (#1742) — a registry of named, parameterised reports folded
out of the coordinator's own history.

The point is to stop paying an Opus coordinator session to hand-roll the same
aggregation every morning.  "What did the fleet do overnight, and where did it
all end up?" is pure deterministic arithmetic over the audit trail (#1036 /
#1037) — this module makes it a `coord report run` away, and reproducible.

Three layers, deliberately separated so the interesting one is testable:

1. :func:`fold_issue_activity` — **pure**.  Takes already-fetched audit
   entries plus an explicit ``(start, end)`` window and returns a
   :class:`ReportResult`.  No daemon, no DB, no clock (``generated_at``
   defaults to the window end).  This is where every derivation lives, and
   it unit-tests against fixture events.
2. :func:`fetch_audit_window` — pagination.  The audit read path hard-caps a
   single call at 500 rows (``coord.audit.MAX_LIMIT``); that is a *page
   size*, not a window bound, so this walks the keyset cursor until the
   window is covered and reports ``truncated=True`` if it genuinely could
   not finish.  Never silently drops the tail (#1742: "no silent caps").
3. :data:`REPORTS` + :func:`run_report` — the registry and its parameter
   validation.  Eight entries: ``issue-activity``; ``completed`` (#2454 /
   #2472), one row per issue that FINISHED in a window rather than one row
   per audit event, joined with each issue's lifetime legs/tokens/cost;
   ``drive-queue-status`` (#1805), a **live snapshot** of ``drive_queue`` (no
   window, no audit trail, no clock beyond ``generated_at``) rather than a
   fold over history; ``decisions`` (#2369), option-based cards folded from
   the SAME live snapshot plus :func:`coord.state.list_drive_escalations` —
   "why is this stuck, and what do I run" per root cause, with a downstream
   `after=` cascade collapsed into its root's card rather than shown as N
   separate problems; ``usage`` (#1763), a cost/token fold over board
   assignment rows that delegates every number to :mod:`coord.usage_rollup`
   priced with the daemon's own loaded ``pricing:`` config — the report that
   replaced coord-tui's ``panel:usage`` and its hardcoded pricing snapshot;
   ``queue-outcomes`` (#2270), the one number the morning report is for —
   *what fraction of the queue got over the line without a human* — folded
   from #2235's per-host block log rather than from the audit trail, and the
   only report here that refuses to answer at all when its input file is not
   on this host; and ``trend`` (#2826), the one **bucketed** fold — a row per
   fixed-width time bucket rather than per issue or per episode, pairing
   merge throughput with a trailing-window mean cost/legs per merged issue so
   an empty bucket reads as a gap, never a false cost collapse to `$0`. It
   reuses ``completed``'s own merged-issue rows rather than a second cost
   calculator, and reuses its exact definition of "merged" so the two can
   never silently disagree on what counts; and ``issue-cost`` (#3470),
   ``completed``'s full-history sibling — one row per issue spanning
   ``assignments`` + ``assignments_archive`` (never just the retention-capped
   live table), adding wall-clock vs agent time, legs/cost by pipeline stage
   and model mix, and #3158's captured/estimated/unmeasured cost-capture
   coverage so a partial number is never shown as a whole one. Shares
   ``completed``'s exact "merged" definition (:func:`_merged_at_by_issue`)
   and its :func:`~coord.usage_rollup.rollup` per-issue aggregator, rather
   than a third reimplementation of either; and ``scorecard`` (#3953), one
   row per repo plus a fleet ``totals`` row, grading the fleet against its
   own goal — issues mostly finishing without intervention, in under 3 work
   rounds, for under ~$20 each — over issues **completed** in the window.
   Folds :func:`fold_completed` (the completed-issue set and its lifetime
   `cost_total`) and :func:`fold_issue_activity` (fix-round-ceiling hits,
   blocked/parked driver exits, and new-in-window follow-up issues) rather
   than re-deriving either; work-rounds-per-issue and the partial-merge rate
   read the SAME per-issue leg rows :func:`_completed_spend` already
   produces for ``completed``'s own `cost_total`. The two numbers neither
   existing fold carries — operator interventions — come from
   :mod:`coord.block_log`'s ``log-intervention`` records plus the audit
   trail's own `drive_queue_removed(operator=True)` rows. A metric whose
   source genuinely cannot be read (no block log on this host) reads
   ``"no_data"``, never a fabricated `0`.

The :class:`ReportResult` field names are the **wire contract** the coord-tui
Reports panel (#1741) renders against, and the CLI's ``--json`` and the
daemon's ``GET /report/{id}`` both emit exactly this shape — treat them as
public.

Read-only by construction: every query here is a ``SELECT``.  Running a
report must never touch the board (this repo has a recurring
"``reconcile()`` accretes behaviour" problem; reports do not join it).
"""

from __future__ import annotations

import csv
import io
import json
import re
import statistics
import time
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from coord.models import (
    CLOSES_ISSUE_TYPES,
    DEFAULT_ISSUE_RESOLUTION,
    WORK_LIKE_TYPES,
    parse_issue_resolution,
)
from coord.release_gate import LaneResult as ReleaseGateLaneResult

__all__ = [
    "ReportError",
    "UnknownReportError",
    "ReportParam",
    "ReportDef",
    "RowIdentity",
    "ColumnMeta",
    "ChartSeries",
    "ChartSpec",
    "CHART_KINDS",
    "ReportResult",
    "REPORTS",
    "catalogue",
    "resolve_params",
    "run_report",
    "fetch_audit_window",
    "detect_prior_activity",
    "fold_issue_activity",
    "run_issue_activity",
    "COMPLETED_COLUMNS",
    "COMPLETED_COLUMN_META",
    "fold_completed",
    "run_completed",
    "fold_drive_queue_status",
    "run_drive_queue_status",
    "fold_decisions",
    "run_decisions",
    "find_decision",
    "resolve_usage_window",
    "fold_usage",
    "run_usage",
    "QUEUE_OUTCOMES_COLUMNS",
    "QUEUE_OUTCOMES_COLUMN_META",
    "QUEUE_OUTCOMES_WINDOW_CHOICES",
    "resolve_queue_outcomes_window",
    "fold_queue_outcomes",
    "queue_outcomes_chart",
    "run_queue_outcomes",
    "TREND_COLUMNS",
    "TREND_COLUMN_META",
    "TREND_RANGE_CHOICES",
    "TREND_TRAILING_BUCKETS",
    "resolve_trend_range",
    "fold_trend",
    "run_trend",
    "ISSUE_COST_COLUMNS",
    "ISSUE_COST_COLUMN_META",
    "ISSUE_COST_SINCE_CHOICES",
    "ISSUE_COST_STATUS_CHOICES",
    "fold_issue_cost",
    "run_issue_cost",
    "SCORECARD_COLUMNS",
    "SCORECARD_COLUMN_META",
    "SCORECARD_NO_DATA",
    "fold_scorecard",
    "run_scorecard",
    "Tier1FeatureSupport",
    "fold_release_parity_matrix",
    "run_release_parity_matrix",
    "RELEASE_PARITY_MATRIX",
    "parse_duration",
    "result_to_csv",
    "csv_filename",
    "XlsxExtraMissingError",
    "result_to_ndjson",
    "ndjson_filename",
    "result_to_md",
    "md_filename",
    "result_to_xlsx",
    "xlsx_filename",
    "EXPORT_FORMATS",
    "report_filename",
    "PublicExportError",
    "PUBLIC_PRIVATE_REPO_LABEL",
    "redact_report_for_public",
    "load_public_allowlist",
    "has_cost_columns",
    "has_basis_note",
    "assert_public_export_allowed",
    "run_public_export",
    "result_to_public_html",
    "public_html_filename",
    "public_csv_filename",
]


class ReportError(ValueError):
    """A bad request against the report engine — unknown parameter, bad value.

    Callers (the CLI, the daemon) turn this into a clean message + non-zero
    exit / 400, never a traceback.
    """


class UnknownReportError(ReportError):
    """The requested ``report_id`` is not in :data:`REPORTS` (daemon: 404)."""


class XlsxExtraMissingError(ReportError):
    """``format=xlsx`` requested without the writer dependency installed.

    #3472: xlsx support needs ``openpyxl``, which lives in the optional
    ``reports-xlsx`` extra (``pip install 'code-coordinator[reports-xlsx]'``)
    — never a base/server dependency, so a caller that never asks for xlsx
    pays nothing for it. Both the CLI (``coord.commands.report``) and the
    daemon/dashboard routes catch this and turn it into a clean CLI error /
    400 that names the extra, never a raw ``ModuleNotFoundError`` traceback.
    """


# ── parameter / definition / result shapes ─────────────────────────────────


@dataclass(frozen=True)
class ReportParam:
    """One parameter of a report, described richly enough that a client can
    build its input form from the catalogue alone (#1741 must NOT hardcode
    the param list).

    ``kind`` is ``"choice"`` (render a picker over ``choices``) or ``"text"``
    (render a free-text field).  ``free_form`` marks a ``choice`` param whose
    ``choices`` are *presets* rather than a whitelist — ``since`` is one:
    ``13h`` is a perfectly good window that nobody wants in a five-item
    picker.  ``validate`` is the server-side check, and is the authority; a
    client's form is a convenience on top of it.
    """

    id: str
    label: str
    kind: str = "text"
    choices: tuple[str, ...] = ()
    default: str = ""
    help: str = ""
    free_form: bool = False
    # Not part of the wire shape — the server-side validator. Raises
    # ReportError (message names the allowed values) on a bad value.
    validate: Callable[[str], None] | None = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "kind": self.kind,
            "choices": list(self.choices),
            "default": self.default,
            "help": self.help,
            "free_form": self.free_form,
        }


@dataclass(frozen=True)
class RowIdentity:
    """#2454: which two ``columns`` of a report's rows name the ``(repo,
    issue)`` that row is *about*.

    Purely declarative, and deliberately **not** a rendering hint like
    :class:`ColumnMeta`.  A client that knows how to navigate to an issue —
    coord-tui's Reports panel, which offers a right-click "View on Board" on
    a result row — needs the row's *identity*, never its *content*.  Saying
    it here, once per report, is what lets that client stay generic: it reads
    an optional field off the catalogue entry instead of carrying a
    ``match`` on report ids (the exact coupling #2405 declined to introduce).

    ``repo_column`` names the column holding the **coord-local** repo name
    (matches ``coordinator.yml``, i.e. what ``select_issue`` and every
    ``coord`` verb take), ``issue_column`` the one holding the issue number.

    **Optional in both directions.**  Reports whose rows have no single
    ``(repo, issue)`` — ``usage`` grouped ``by=repo``, ``decisions``' cards,
    ``queue-outcomes``' per-period aggregates whose ``issues`` column is a
    *list* — simply declare none, and a client offers no per-row navigation
    for them.  A client that predates the field ignores it and renders
    exactly as before.
    """

    repo_column: str
    issue_column: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_column": self.repo_column,
            "issue_column": self.issue_column,
        }


@dataclass(frozen=True)
class ReportDef:
    """A named report.  ``run(**params)`` returns a :class:`ReportResult`."""

    id: str
    title: str
    description: str
    params: tuple[ReportParam, ...]
    run: Callable[..., "ReportResult"] = field(compare=False)
    #: #2454 — optional per-row ``(repo, issue)`` identity.  See
    #: :class:`RowIdentity`; ``None`` means "this report's rows are not
    #: about one issue".
    row_identity: RowIdentity | None = None
    #: #4541 — optional free-form grouping label for the catalogue sidebar
    #: (e.g. ``"Activity"``, ``"Queue"``).  ``None`` means ungrouped; a
    #: client that understands the field puts ungrouped reports in a
    #: trailing "Other" folder, and a client that predates it ignores the
    #: key entirely and renders the flat list it always has.
    group: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Catalogue entry — everything a client needs except the callable."""
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "params": [p.to_dict() for p in self.params],
            # #2454: additive, and `null` for most reports. A client that
            # predates it ignores the key; one that understands it gets
            # per-row navigation without knowing which report it is looking at.
            "row_identity": (
                None if self.row_identity is None else self.row_identity.to_dict()
            ),
            # #4541: additive grouping label for a tree-shaped catalogue.
            "group": self.group,
        }


@dataclass(frozen=True)
class ColumnMeta:
    """Display metadata for one entry of ``ReportResult.columns`` (#1760).

    Additive, not a retype: ``columns`` stays a bare ``list[str]`` (the
    already-shipped #1741 panel deserialises it as ``Vec<String>`` and must
    keep working unchanged), and row values stay raw — a ``started_at`` cell
    is still an epoch float, a ``machines`` cell is still a list.  This is
    only the hint a generic renderer needs to turn that raw value into a
    reasonable cell: ``kind`` says how to format it, ``align``/``weight``
    say how to lay out the column.  ``id`` matches the corresponding
    ``columns[]`` entry (and order matches too), so a client can zip them.

    ``basis`` (#3471) is additive and empty (``""``) on every non-cost
    column.  On a cost column (a ``kind="money"`` figure that sums
    ``cost_usd`` — ``cost_captured``/``cost_est``/``cost_total`` in
    ``usage``, ``cost_total`` in ``completed``/``issue-cost``,
    ``cost_per_issue`` in ``trend``) it carries the fleet's configured
    ``reporting.cost_basis`` (:class:`coord.config.ReportingConfig`) —
    ``"api_equivalent"`` by default, or ``"billed"`` when the operator
    asserts the fleet actually pays per-call API rates.  The point: a chart
    screenshotted out of context for external use still states what its
    dollar figure actually represents instead of silently implying real
    billed spend.  A client that predates the field ignores the key and
    renders the number exactly as before.
    """

    id: str
    label: str
    # Open vocabulary — a client that meets a `kind` it predates must fall
    # back to plain stringification, never fail to parse:
    # "text" | "int" | "timestamp" | "list" | "enum" | "duration" | "money"
    kind: str
    align: str = "left"  # "left" | "right"
    weight: float = 1.0  # relative column width hint
    basis: str = ""  # "" (not a cost column) | "api_equivalent" | "billed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "kind": self.kind,
            "align": self.align,
            "weight": self.weight,
            "basis": self.basis,
        }


def _stamp_cost_basis(
    column_meta: Sequence[ColumnMeta], cost_basis: str, cost_columns: frozenset[str]
) -> list[ColumnMeta]:
    """Return *column_meta* with ``basis`` set to ``cost_basis`` on every
    entry whose ``id`` is in *cost_columns*, unchanged otherwise (#3471).

    The module-level ``*_COLUMN_META`` constants (``COMPLETED_COLUMN_META``,
    ``TREND_COLUMN_META``, ``ISSUE_COST_COLUMN_META``, the ``usage`` columns
    built from ``_USAGE_COLUMN_META``) stay basis-free templates: the actual
    value is config-driven (``reporting.cost_basis``) and not known until a
    report actually runs, so stamping it here — once, at fold time — is the
    ONE place that does it, rather than every fold duplicating the same
    ``replace()`` call inline.
    """
    return [
        replace(m, basis=cost_basis) if m.id in cost_columns else m
        for m in column_meta
    ]


#: Default ``reporting.cost_basis`` (#3471) — mirrors
#: :class:`coord.config.ReportingConfig`'s own default verbatim, kept here
#: too so a bare ``fold_*`` call (this module's own unit tests, the common
#: case) gets the same honest default the daemon's loaded config would,
#: without importing :mod:`coord.config` at module scope (every other
#: config read in this module is a deferred import for the same reason —
#: see :func:`_load_pricing`).
DEFAULT_COST_BASIS = "api_equivalent"


# ── chart declaration (#2271) ──────────────────────────────────────────────
#
# A report says "this table also reads as a chart"; it does NOT ship a second
# copy of the numbers.  Every series names a `columns[]` id and the renderer
# reads the same `rows` the table renders, so there is exactly one source of
# truth, the table stays the fallback rendering, and `result_to_csv` (#1765)
# needs no change at all — it is driven by `columns`/`rows`/`totals` and never
# looks at this block.
#
# THE COMPATIBILITY RULE, same as `ColumnMeta.kind`'s (#1760): a client that
# does not understand this block, or meets a `kind` it predates, **renders the
# table and ignores the chart**.  It must never fail to parse and must never
# leave a hole where the chart would have gone.  That matters more than usual
# here because coord-tui ships as a per-host locally-built binary, outside
# propagation's reach, so the fleet routinely runs mixed versions.

#: Open vocabulary — the kinds a client is *expected* to know today.  A newer
#: daemon may name one that is not here; see the compatibility rule above.
CHART_KINDS = ("bar", "line", "sparkline")


@dataclass(frozen=True)
class ChartSeries:
    """One series of a :class:`ChartSpec`, derived from an existing column.

    ``column`` is a ``ReportResult.columns`` id whose per-row value supplies
    the y-values; ``label`` is what the legend shows.  ``color`` is an
    optional ``"#rrggbb"`` hint — when :attr:`ChartSpec.group_by` is set the
    series are generated per group and the backend palette picks the colours
    instead, because one declared colour cannot describe N groups.
    """

    label: str
    column: str
    color: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "column": self.column, "color": self.color}


@dataclass(frozen=True)
class ChartSpec:
    """An optional chart rendering of a :class:`ReportResult`'s own rows.

    Two shapes, and which one you get depends on ``group_by``:

    * **``group_by is None`` — one data point per row, in the report's
      canonical row order.**  ``x`` names the column supplying each point's
      category/time label; each :class:`ChartSeries` reads its own column
      straight off the row.  This is the "one bar per category" shape.
    * **``group_by`` set — a pivot.**  The x-axis is the *distinct* values of
      ``x`` in first-appearance order, and one output series is produced per
      distinct ``group_by`` value.  Rows landing in the same ``(group, x)``
      cell are **summed**, and an empty cell is ``0`` — so this shape is for
      magnitudes (counts, totals), not for averages or rates.  This is the
      "one trendline per bucket" shape that a long-form result needs.

    ``stacked`` is bar-only and ignored by every other kind.  Rendering a
    multi-series bar chart at all needs quadraui#584; a client whose pinned
    build predates it must degrade the section to a table with a stated
    reason rather than draw a chart that silently omits every series but the
    first.
    """

    kind: str
    series: tuple[ChartSeries, ...]
    x: str | None = None
    group_by: str | None = None
    stacked: bool = False
    title: str = ""
    y_label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "series": [s.to_dict() for s in self.series],
            "x": self.x,
            "group_by": self.group_by,
            "stacked": self.stacked,
            "title": self.title,
            "y_label": self.y_label,
        }


@dataclass
class ReportResult:
    """The wire contract (#1741 renders against these exact field names).

    ``columns`` is the ordered list of row keys worth putting in a table;
    ``rows`` may carry extra keys beyond it (``started_before_window``,
    ``last_event_at``, ...) for clients that want the detail.  ``notes``
    holds derived anomalies and caveats, rendered under the table.
    ``column_meta`` is additive display metadata, one entry per ``columns``
    entry in the same order (#1760) — a client that ignores it entirely
    still gets byte-identical ``columns``/``rows``.

    ``totals`` (#1763) is an optional grand-total row for reports that are a
    *fold* with a meaningful sum (``usage``), keyed by the same column ids as
    ``rows``.  It is **additive and defaults to ``None``**: reports that have
    no meaningful total (``issue-activity``, ``drive-queue-status``) leave it
    unset, and a client that ignores the key renders exactly as it did
    before.  Identity columns are deliberately *absent* from the dict rather
    than filled with a placeholder — a renderer that wants a ``Σ`` marker
    picks one itself, and one that doesn't leaves the cell blank.

    ``chart`` (#2271) is an optional declaration that this result also reads
    as a chart, derived from the very columns the table renders — see
    :class:`ChartSpec`.  **Additive and defaulting to ``None``**, and a
    client that ignores the key (or meets a ``kind`` it predates) renders the
    table exactly as it did before.
    """

    report_id: str
    generated_at: float
    window: tuple[float, float]
    columns: list[str]
    rows: list[dict]
    notes: list[str]
    column_meta: list[ColumnMeta] = field(default_factory=list)
    totals: dict[str, Any] | None = None
    chart: ChartSpec | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "generated_at": self.generated_at,
            "window": [self.window[0], self.window[1]],
            "columns": list(self.columns),
            "column_meta": [m.to_dict() for m in self.column_meta],
            "rows": list(self.rows),
            "notes": list(self.notes),
            "totals": None if self.totals is None else dict(self.totals),
            "chart": None if self.chart is None else self.chart.to_dict(),
        }


# ── time helpers ───────────────────────────────────────────────────────────

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}


def parse_duration(raw: str) -> float:
    """``"13h"`` → ``46800.0``.  Units: s, m, h, d, w.  Raises ReportError."""
    match = _DURATION_RE.match(raw or "")
    if match is None:
        raise ReportError(
            f"not a duration: {raw!r} — expected e.g. '90m', '13h', '3d' "
            "(units: s, m, h, d, w)"
        )
    return float(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]


def parse_timestamp(raw: str) -> float:
    """Epoch seconds or ISO-8601 → float.  Mirrors ``coord audit``'s parsing
    so ``--param until=...`` and ``coord audit --until`` agree."""
    try:
        return float(raw)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError as exc:
        raise ReportError(
            f"not an epoch number or ISO-8601 timestamp: {raw!r}"
        ) from exc


def _iso(ts: float | None) -> str:
    if ts is None:
        return "?"
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%SZ"
    )


# ── parameter resolution ───────────────────────────────────────────────────


def resolve_params(report: ReportDef, raw: Mapping[str, Any] | None) -> dict[str, str]:
    """Validate ``raw`` against ``report.params`` and fill in defaults.

    Unknown keys and bad values raise :class:`ReportError` with a message
    that names what *was* allowed — the CLI and the daemon both surface it
    verbatim, so it has to read well on its own.
    """
    raw = dict(raw or {})
    known = {p.id: p for p in report.params}
    for key in raw:
        if key not in known:
            raise ReportError(
                f"unknown parameter {key!r} for report {report.id!r} — "
                f"known parameters: {', '.join(sorted(known)) or '(none)'}"
            )
    resolved: dict[str, str] = {}
    for param in report.params:
        value = raw.get(param.id)
        value = param.default if value is None or value == "" else str(value)
        _validate_param(param, value)
        resolved[param.id] = value
    return resolved


def _validate_param(param: ReportParam, value: str) -> None:
    if param.validate is not None:
        param.validate(value)
        return
    if param.kind == "choice" and param.choices and not param.free_form:
        if value not in param.choices:
            raise ReportError(
                f"invalid value for {param.id!r}: {value!r} — "
                f"allowed values: {', '.join(param.choices)}"
            )


# ── audit fetch + pagination ───────────────────────────────────────────────

# 100 pages x 500 rows = 50k events. Far past any real window; a backstop
# against an infinite cursor walk, not a coverage limit — hitting it sets
# truncated=True and the report says so in `notes`.
MAX_PAGES = 100


def _default_fetch(**kwargs: Any) -> dict:
    from coord.audit import query_audit_log  # noqa: PLC0415

    return query_audit_log(**kwargs)


def fetch_audit_window(
    *,
    since: float,
    until: float,
    repo: str | None = None,
    fetch: Callable[..., Mapping[str, Any]] | None = None,
    page_limit: int | None = None,
    max_pages: int = MAX_PAGES,
    category: str | None = None,
    event_type: str | None = None,
) -> tuple[list[dict], bool]:
    """Walk the keyset cursor until the whole ``[since, until]`` window is
    covered.  Returns ``(entries, truncated)``.

    ``truncated`` is True only when the walk gave up with rows still
    outstanding (page cap hit, or a page claimed ``has_more`` but handed
    back no cursor) — the caller turns that into an explicit note rather
    than shipping a silently short answer.

    ``category``/``event_type`` push the filter down into
    :func:`coord.audit.query_audit_log` rather than filtering the pages
    afterwards — a four-week window (``queue-outcomes``) is exactly where
    reading every row to keep a handful of ``merged`` ones would hit the page
    cap and report itself truncated for no reason.  They are passed to
    ``fetch`` **only when set**, so an injected fetch that predates them keeps
    receiving byte-identical kwargs.
    """
    if fetch is None:
        fetch = _default_fetch
    if page_limit is None:
        from coord.audit import MAX_LIMIT  # noqa: PLC0415

        page_limit = MAX_LIMIT

    filters: dict[str, Any] = {}
    if category:
        filters["category"] = category
    if event_type:
        filters["event_type"] = event_type

    entries: list[dict] = []
    cursor: str | None = None
    truncated = True  # flipped to False the moment a page says "that's all"
    for _ in range(max(1, int(max_pages))):
        page = fetch(
            since=since,
            until=until,
            repo=repo or None,
            limit=page_limit,
            cursor=cursor,
            **filters,
        ) or {}
        entries.extend(page.get("entries") or [])
        if not page.get("has_more"):
            truncated = False
            break
        cursor = page.get("next_cursor")
        if not cursor:
            # has_more with no cursor — can't advance; stop rather than loop.
            break
    return entries, truncated


# ── issue-activity: the fold ───────────────────────────────────────────────

ISSUE_ACTIVITY_COLUMNS = [
    "repo",
    "issue",
    "title",
    "started_at",
    "machines",
    "fix_iterations",
    "test_verdicts",
    "review_verdicts",
    "merged_at",
    "drive_exit",
    "outcome",
]

# One entry per ISSUE_ACTIVITY_COLUMNS entry, same order (#1760) — the
# display metadata a generic renderer (CLI table, coord-tui panel) needs to
# format a raw row value without hardcoding per-report field knowledge.
ISSUE_ACTIVITY_COLUMN_META = [
    ColumnMeta(id="repo", label="Repo", kind="text"),
    ColumnMeta(id="issue", label="Issue", kind="int", align="right"),
    ColumnMeta(id="title", label="Title", kind="text", weight=3.0),
    ColumnMeta(id="started_at", label="Started", kind="timestamp"),
    ColumnMeta(id="machines", label="Machines", kind="list"),
    ColumnMeta(id="fix_iterations", label="Fixes", kind="int", align="right"),
    ColumnMeta(id="test_verdicts", label="Tests", kind="list"),
    ColumnMeta(id="review_verdicts", label="Reviews", kind="list"),
    ColumnMeta(id="merged_at", label="Merged", kind="timestamp"),
    ColumnMeta(id="drive_exit", label="Drive Exit", kind="text"),
    ColumnMeta(id="outcome", label="Outcome", kind="enum"),
]

_TEST_EVENTS = ("test_passed", "test_failed", "test_skipped")
_REVIEW_EVENTS = ("review_approve", "review_request-changes")

# An issue with no drive_exit and no event for this long by the end of the
# window is called `stalled` rather than `in-flight`. Two hours is well past
# any normal gate turnaround in this fleet.
STALL_QUIET_SECONDS = 2 * 3600.0

# A work-like dispatch is a real attempt at the issue; a review/smoke/plan
# dispatch is not, and must not count as a fix iteration.
#
# #3132 review: this used to be a locally-hardcoded frozenset independent of
# `coord.models.WORK_LIKE_TYPES`, which drifted once already (mock-author
# missing here, per #1141) and would have drifted again the moment
# `epic-decompose` was added there without a matching update here. Import
# the canonical set instead of re-declaring it.
_WORK_LIKE_TYPES = WORK_LIKE_TYPES


def fold_issue_activity(
    entries: Iterable[Mapping[str, Any]],
    window: tuple[float, float],
    *,
    titles: Mapping[tuple[str, int], str] | None = None,
    generated_at: float | None = None,
    truncated: bool = False,
    prior_activity: frozenset[tuple[str, int]] = frozenset(),
) -> ReportResult:
    """Fold audit entries into one row per ``(repo, issue)``.

    **Pure** — no DB, no daemon, no clock.  ``generated_at`` defaults to the
    window end so a frozen-clock test gets a deterministic result.

    ``entries`` may arrive in any order (the audit read path is newest-first);
    they are sorted ascending on ``(ts, id)`` here, which is what makes
    "first dispatch", "last merge" and the ordered verdict lists mean what
    they say.

    ``prior_activity`` (#1760) is the one fact this pure fold cannot derive
    for itself: the set of ``(repo, issue)`` keys that have *any* audit event
    before the window opened, as determined by the caller's bounded
    look-back (:func:`detect_prior_activity`).  Without it, an issue whose
    real start predates the window but which was re-dispatched inside it
    reads as "started here, zero fixes" — a real timestamp and a real count
    that are both wrong, with nothing in the row saying so.  With it, that
    row instead reports ``started_at=None``, ``started_before_window=True``
    and ``counts_partial=True``, and every in-window work dispatch counts as
    a fix (the issue was already running when the window opened, so each one
    is a re-dispatch).  Default is empty, so existing callers are unaffected
    in shape.
    """
    start, end = float(window[0]), float(window[1])
    title_map = dict(titles or {})

    usable: list[Mapping[str, Any]] = []
    orphans = 0
    for entry in entries:
        if entry.get("repo") and entry.get("issue") is not None:
            usable.append(entry)
        else:
            orphans += 1
    usable.sort(key=lambda e: (float(e.get("ts") or 0.0), int(e.get("id") or 0)))

    groups: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    for entry in usable:
        key = (str(entry["repo"]), int(entry["issue"]))
        groups.setdefault(key, []).append(entry)

    rows = [
        _fold_one_issue(
            repo,
            issue,
            evs,
            end,
            title_map.get((repo, issue)),
            had_prior_activity=(repo, issue) in prior_activity,
        )
        for (repo, issue), evs in groups.items()
    ]
    # Most-recently-active first: the morning question is "what moved", and
    # the thing that moved last is the thing still moving.
    rows.sort(key=lambda r: r["last_event_at"] or 0.0, reverse=True)

    notes: list[str] = []
    if truncated:
        notes.append(
            f"TRUNCATED: the window {_iso(start)} → {_iso(end)} could not be "
            f"fully fetched from the audit trail ({len(usable) + orphans} "
            "events read before the page cap). Rows below cover only part of "
            "the window — narrow it with a smaller `since` for a complete "
            "answer."
        )
    if orphans:
        notes.append(
            f"{orphans} event(s) in the window carry no repo/issue "
            "(fleet-level housekeeping) and are not represented in any row."
        )
    notes.extend(_derive_notes(rows))

    return ReportResult(
        report_id="issue-activity",
        generated_at=end if generated_at is None else float(generated_at),
        window=(start, end),
        columns=list(ISSUE_ACTIVITY_COLUMNS),
        column_meta=list(ISSUE_ACTIVITY_COLUMN_META),
        rows=rows,
        notes=notes,
    )


def _fold_one_issue(
    repo: str,
    issue: int,
    events: Sequence[Mapping[str, Any]],
    window_end: float,
    title: str | None,
    *,
    had_prior_activity: bool = False,
) -> dict[str, Any]:
    started_at: float | None = None
    machines: list[str] = []
    work_dispatches = 0
    test_verdicts: list[str] = []
    review_verdicts: list[str] = []
    merged_at: float | None = None
    drive_exit: dict[str, Any] | None = None

    for entry in events:
        category = entry.get("category")
        event_type = entry.get("event_type")
        ts = float(entry.get("ts") or 0.0)
        details = entry.get("details") or {}
        if not isinstance(details, Mapping):
            details = {}
        machine = entry.get("machine")
        if machine and machine not in machines:
            machines.append(machine)

        if category == "drive" and event_type == "drive_started":
            if started_at is None:
                started_at = ts
        elif category == "dispatch" and event_type == "dispatched":
            # `details.type` is absent on the oldest rows; "work" is the
            # assignment default, so that is the right assumption.
            if (details.get("type") or "work") in _WORK_LIKE_TYPES:
                work_dispatches += 1
                if started_at is None:
                    started_at = ts
        elif category == "test" and event_type in _TEST_EVENTS:
            test_verdicts.append(str(event_type)[len("test_"):])
        elif category == "review" and event_type in _REVIEW_EVENTS:
            review_verdicts.append(str(event_type)[len("review_"):])
        elif category == "merge" and event_type == "merged":
            merged_at = ts
        elif category == "drive" and event_type == "drive_exited":
            drive_exit = {
                "at": ts,
                "exit_code": details.get("exit_code"),
                "reason": details.get("reason") or details.get("error"),
            }

    if had_prior_activity:
        # The caller's look-back (#1760) found an event before the window
        # opened — this issue was already running. Report that plainly
        # rather than claiming a start the window cannot support: no start
        # time, and every in-window work dispatch is a re-dispatch (not
        # "first dispatch, zero fixes").
        started_at = None
        started_before_window = True
        fix_iterations = work_dispatches
    else:
        # "In-window activity, but no start event in it" — the issue began
        # before the window opened. Reported as started_at=None + this flag
        # rather than as a bogus start time taken from the first event we
        # happened to see.
        started_before_window = started_at is None
        # Every work dispatch after the *first* one is a fix iteration.
        fix_iterations = max(0, work_dispatches - 1)
    # counts_partial is narrower than started_before_window: the latter can
    # also fire from the plain "no start event in this window" inference
    # above, which doesn't know whether fix_iterations/test_verdicts are
    # complete or merely empty. Only a confirmed look-back hit means the
    # counts are a known lower bound.
    counts_partial = had_prior_activity

    first_event_at = float(events[0].get("ts") or 0.0) if events else None
    last_event_at = float(events[-1].get("ts") or 0.0) if events else None

    return {
        "repo": repo,
        "issue": issue,
        "title": title,
        "started_at": started_at,
        "started_before_window": started_before_window,
        "machines": machines,
        "fix_iterations": fix_iterations,
        "counts_partial": counts_partial,
        "test_verdicts": test_verdicts,
        "review_verdicts": review_verdicts,
        "merged_at": merged_at,
        "drive_exit": drive_exit,
        "outcome": _derive_outcome(merged_at, drive_exit, last_event_at, window_end),
        "first_event_at": first_event_at,
        "last_event_at": last_event_at,
        "event_count": len(events),
    }


def _nonzero_exit(drive_exit: Mapping[str, Any] | None) -> bool:
    """True when the driver did NOT exit clean.  A missing/None ``exit_code``
    counts — that shape is written by the crash path
    (``DriveRunner._drive_exit_summary``), which is exactly as unclean as a
    non-zero code."""
    return drive_exit is not None and drive_exit.get("exit_code") != 0


def _derive_outcome(
    merged_at: float | None,
    drive_exit: Mapping[str, Any] | None,
    last_event_at: float | None,
    window_end: float,
) -> str:
    if merged_at is not None:
        return "merged"
    if drive_exit is not None:
        # The driver is gone. Non-zero => it gave up loudly; clean exit with
        # nothing landed => it gave up quietly. Neither is in-flight.
        return "failed" if _nonzero_exit(drive_exit) else "stalled"
    if last_event_at is not None and (window_end - last_event_at) > STALL_QUIET_SECONDS:
        return "stalled"
    return "in-flight"


def _derive_notes(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Anomalies worth a human's eye, derived from the folded rows.

    The load-bearing one is the first: a driver that exits non-zero on an
    issue that then merges anyway.  That is the real 2026-08-02 case
    (#1631 exited 1 with "merge attempted 3 times without landing" at 21:48;
    the merge landed at 22:01) — a driver giving up on a merge that was
    still converging, otherwise invisible in both the event stream and the
    final board state.
    """
    notes: list[str] = []
    for row in rows:
        ident = f"{row['repo']}#{row['issue']}"
        drive_exit = row.get("drive_exit")
        if drive_exit and _nonzero_exit(drive_exit) and row.get("merged_at") is not None:
            reason = drive_exit.get("reason")
            reason_part = f" ({reason})" if reason else ""
            notes.append(
                f"{ident}: driver exited exit_code="
                f"{drive_exit.get('exit_code')!r} at {_iso(drive_exit.get('at'))}"
                f"{reason_part}, but the merge landed at "
                f"{_iso(row['merged_at'])} — the driver gave up on a merge "
                "that was still converging."
            )
        if (
            row.get("merged_at") is not None
            and row.get("test_verdicts")
            and row["test_verdicts"][-1] == "failed"
        ):
            notes.append(
                f"{ident}: merged at {_iso(row['merged_at'])} with the last "
                "in-window Test-gate verdict still 'failed'."
            )
        if int(row.get("fix_iterations") or 0) >= 3:
            notes.append(
                f"{ident}: {row['fix_iterations']} fix iterations in this "
                "window — the work is not converging on its own."
            )
        if row.get("counts_partial"):
            # #1760: this issue was already running when the window opened
            # (the caller's look-back found an earlier event) — say so
            # explicitly rather than let a real-looking fix_iterations/
            # test_verdicts count pass as complete.
            notes.append(
                f"{ident}: started before this window — fix_iterations and "
                "test_verdicts are lower bounds, not the full count. Widen "
                "`since` to see the real start."
            )
        elif (
            "request-changes" in (row.get("review_verdicts") or [])
            and int(row.get("fix_iterations") or 0) == 0
        ):
            # #1760: a request-changes verdict implies at least one
            # re-dispatch happened. fix_iterations=0 with counts_partial
            # False (the elif) means the fold believes it saw the whole
            # window's activity — this combination should not be reachable,
            # and if it appears the row is self-contradictory.
            notes.append(
                f"{ident}: review verdict 'request-changes' with "
                "fix_iterations=0 — this combination should not happen; the "
                "row is internally inconsistent."
            )
    return notes


# ── issue-activity: the runner ─────────────────────────────────────────────


def _lookup_titles(
    keys: Iterable[tuple[str, int]],
) -> dict[tuple[str, int], str]:
    """Best-effort issue titles from the local DB.  Read-only, and failure is
    not an error — a missing title renders as ``None`` in the row, which is
    strictly better than failing the whole report over cosmetics."""
    keys = sorted(set(keys))
    if not keys:
        return {}
    out: dict[tuple[str, int], str] = {}
    try:
        from coord import sql  # noqa: PLC0415
        from coord.db import get_connection  # noqa: PLC0415

        conn = get_connection()
        for repo, number in keys:
            row = sql.execute(
                conn,
                "SELECT title FROM issues WHERE repo_name = ? AND number = ?",
                (repo, number),
            ).fetchone()
            if row is not None and row["title"]:
                out[(repo, number)] = row["title"]
                continue
            row = sql.execute(
                conn,
                "SELECT issue_title FROM assignments WHERE repo_name = ? "
                "AND issue_number = ? AND issue_title IS NOT NULL "
                "ORDER BY rowid DESC LIMIT 1",
                (repo, number),
            ).fetchone()
            if row is not None and row["issue_title"]:
                out[(repo, number)] = row["issue_title"]
    except Exception:  # noqa: BLE001 — titles are cosmetic; never fail a report
        return out
    return out


def detect_prior_activity(
    keys: Iterable[tuple[str, int]],
    *,
    until: float,
    fetch: Callable[..., Mapping[str, Any]],
) -> frozenset[tuple[str, int]]:
    """Bounded look-back (#1760): which ``(repo, issue)`` keys already have
    at least one audit event before ``until`` (the window start)?

    One query per issue in ``keys`` — not one per event, not an unbounded
    scan.  Same query path as the window fetch (``fetch`` is the same
    callable, real or injected), just ``until=window_start``, a per-issue
    filter, and ``limit=1`` newest-first: the fold only needs a yes/no per
    issue, not the events themselves.
    """
    prior: set[tuple[str, int]] = set()
    for key_repo, key_issue in sorted(set(keys)):
        page = fetch(
            since=None,
            until=until,
            repo=key_repo,
            issue=key_issue,
            limit=1,
            cursor=None,
        ) or {}
        if page.get("entries"):
            prior.add((key_repo, key_issue))
    return frozenset(prior)


def run_issue_activity(
    *,
    since: str = "24h",
    until: str = "",
    repo: str = "",
    now: float | None = None,
    fetch: Callable[..., Mapping[str, Any]] | None = None,
    title_lookup: Callable[..., Mapping[tuple[str, int], str]] | None = None,
) -> ReportResult:
    """Fetch the window (paginated) and fold it.  ``now``/``fetch``/
    ``title_lookup`` are test seams; the report's own parameters are
    ``since``/``until``/``repo``."""
    generated_at = time.time() if now is None else float(now)
    end = parse_timestamp(until) if until else generated_at
    start = end - parse_duration(since)

    fetch_fn = _default_fetch if fetch is None else fetch

    entries, truncated = fetch_audit_window(
        since=start, until=end, repo=repo or None, fetch=fetch_fn
    )
    keys = {
        (str(e["repo"]), int(e["issue"]))
        for e in entries
        if e.get("repo") and e.get("issue") is not None
    }
    lookup = _lookup_titles if title_lookup is None else title_lookup
    titles = lookup(keys)
    prior_activity = detect_prior_activity(keys, until=start, fetch=fetch_fn)
    return fold_issue_activity(
        entries,
        (start, end),
        titles=titles,
        generated_at=generated_at,
        truncated=truncated,
        prior_activity=prior_activity,
    )


# ── drive-queue-status: a live snapshot, not a fold ────────────────────────
#
# #1805: "what is queued, and is it moving?" without a CLI round-trip.  Unlike
# issue-activity this is not a fold over an audit-trail window — it is a
# point-in-time read of `drive_queue` via `coord.state.list_drive_queue`
# (daemon-or-local already handled there), so `window` is degenerate:
# `(generated_at, generated_at)`.  `drive_queue` has no `completed_at` and
# `coord/drive_queue.py` emits no audit events, so there is no data source
# for a queue *history* report — see this issue's "Out of scope".
#
# #1909: the rows are ordered by LIFECYCLE BAND, not by raw `position` — see
# `_drive_queue_lifecycle_sort_key` below. `band` is a derived display column
# (not a `drive_queue` row field) naming which of the three bands a row fell
# into, so a client never has to infer it from `state` alone.

DRIVE_QUEUE_STATUS_COLUMNS = [
    "band",
    "position",
    "repo",
    "issue",
    "title",
    "state",
    "machine",
    "attempts",
    "deferrals",
    "last_reason",
    "reason_at",
    "enqueued_at",
    "launched_at",
    "hold_state",
    "after",
]

# One entry per DRIVE_QUEUE_STATUS_COLUMNS entry, same order (#1760).
DRIVE_QUEUE_STATUS_COLUMN_META = [
    # #1909: the band an entry's row was sorted into — "terminal" (done and
    # the other states in `TERMINAL_QUEUE_STATES`), "running", or "pending"
    # (everything still waiting to launch). Named distinctly from `state`
    # because several raw states fold into one band (`done`/`merged-partial`/
    # `blocked`/`failed` all read `terminal`).
    ColumnMeta(id="band", label="Band", kind="enum"),
    ColumnMeta(id="position", label="Pos", kind="int", align="right"),
    ColumnMeta(id="repo", label="Repo", kind="text"),
    ColumnMeta(id="issue", label="Issue", kind="int", align="right"),
    ColumnMeta(id="title", label="Title", kind="text", weight=2.0),
    ColumnMeta(id="state", label="State", kind="enum"),
    ColumnMeta(id="machine", label="Machine", kind="text"),
    ColumnMeta(id="attempts", label="Attempts", kind="int", align="right"),
    ColumnMeta(id="deferrals", label="Deferrals", kind="int", align="right"),
    ColumnMeta(id="last_reason", label="Last Reason", kind="text", weight=3.0),
    # #2133: capture time of `last_reason` — a client renders it as an age
    # next to the reason so a stale snapshot never reads as current state.
    # `None`/absent for a row predating the migration.
    ColumnMeta(id="reason_at", label="Reason At", kind="timestamp"),
    ColumnMeta(id="enqueued_at", label="Enqueued", kind="timestamp"),
    ColumnMeta(id="launched_at", label="Launched", kind="timestamp"),
    ColumnMeta(id="hold_state", label="Hold", kind="enum"),
    ColumnMeta(id="after", label="After", kind="list"),
]

# The #1794 tell: an entry that has already burned at least one launch
# attempt is the thing an operator most wants shouted at them.
_RETRIED_ATTEMPTS_THRESHOLD = 1

# #1909: the three lifecycle bands, in display order. "terminal" (done and
# the rest of `TERMINAL_QUEUE_STATES`) sorts first, then "running", then
# "pending" — literally the order the issue names them in, not "what the
# operator probably cares about most" (that question belongs to #1866's
# live Queue panel, not this report).
_LIFECYCLE_BAND_RANK = {"terminal": 0, "running": 1, "pending": 2}


def _drive_queue_lifecycle_band(
    state: str, terminal_states: frozenset[str], running_state: str
) -> str:
    """The #1909 band label for one row's raw ``state``.

    Always one of ``"terminal"``/``"running"``/``"pending"`` — never
    anything else — so a client can switch on it exhaustively without a
    fallback case. ``hold_state`` (a fired deploy gate) is deliberately NOT
    consulted here: it is orthogonal to ``state`` (see `coord/drive_queue.py`
    around `HOLD_FIRED`) — a held entry's `state` stays `waiting`, so it
    already lands in `pending` without any extra check, which is exactly
    the issue's "waiting (and any held)" wording.
    """
    if state == running_state:
        return "running"
    if state in terminal_states:
        return "terminal"
    return "pending"


def _drive_queue_lifecycle_sort_key(row: Mapping[str, Any]) -> tuple[int, float, int]:
    """#1909's row ordering: ``(band rank, recency/0, position)``.

    * **terminal** — most-recently-finished first. The recency proxy is
      whichever of ``reason_at`` / ``launched_at`` / ``enqueued_at`` is
      present, in that priority. ``reason_at`` is stamped by
      ``_update_drive_queue_entry_local`` on every ``last_reason`` write, and
      every call site in ``coord/drive_queue.py`` that flips a row terminal
      writes ``last_reason`` in the SAME update (e.g. every
      ``_merge_landed_state`` caller) — so ``reason_at`` reads as "when this
      row last changed", which for a terminal row IS when it finished.
      Negated so the largest (most recent) timestamp sorts first; a row
      with none of the three (predates the columns) falls back to ``0.0``,
      the oldest possible reading, and ties within that are broken by
      ``position`` descending (the more recently enqueued of two
      equally-undated rows is still the newer one).
    * **running** — no ordering requirement from the issue; broken by
      ``position`` ascending for determinism (typically a single row).
    * **pending** — ``position`` ascending, exactly the order
      ``plan_tick``'s launch walk (`_resolve_prereqs` in
      `coord/drive_queue.py`) will reach them. This is the band the issue
      calls "the important one".
    """
    band = row["band"]
    position = int(row["position"])
    if band == "terminal":
        recency = row.get("reason_at")
        if recency is None:
            recency = row.get("launched_at")
        if recency is None:
            recency = row.get("enqueued_at")
        if recency is None:
            recency = 0.0
        return (_LIFECYCLE_BAND_RANK[band], -float(recency), -position)
    return (_LIFECYCLE_BAND_RANK[band], 0.0, position)


def fold_drive_queue_status(
    entries: Iterable[Mapping[str, Any]],
    generated_at: float,
    *,
    titles: Mapping[tuple[str, int], str] | None = None,
    queue_escalation: Mapping[str, Any] | None = None,
) -> ReportResult:
    """Fold already-fetched ``drive_queue`` rows into a snapshot ``ReportResult``.

    **Pure** — no DB, no daemon, no clock: ``entries`` is whatever
    :func:`coord.state.list_drive_queue` returned (raw column names,
    ``after_json`` already decoded to a list) and ``generated_at`` is the
    caller's clock reading, reused verbatim for both ends of ``window`` since
    a live snapshot has no meaningful range.

    ``entries`` arrives pre-ordered (``list_drive_queue`` is ``ORDER BY
    position, id``), but **this fold DOES re-sort** (#1909) — deliberately
    relaxing the "never re-sorts" contract this docstring used to state.
    Raw `position` order interleaves finished work with what hasn't run
    yet, which reads as noise (see the issue's own reproduction). Output
    rows are grouped into three lifecycle bands instead — terminal (done
    and the rest of `TERMINAL_QUEUE_STATES`, most-recently-finished first),
    running, then pending (everything else, ascending `position` — the
    exact order `plan_tick`'s launch walk, `_resolve_prereqs` in
    `coord/drive_queue.py`, will reach them). See
    :func:`_drive_queue_lifecycle_sort_key` for the exact key. Each row
    also carries a derived ``band`` column naming which band it landed in.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        STATE_BLOCKED,
        STATE_DONE,
        STATE_FAILED,
        STATE_RUNNING,
        STATE_WAITING,
        TERMINAL_QUEUE_STATES,
    )

    title_map = dict(titles or {})
    rows: list[dict[str, Any]] = []
    for entry in entries:
        repo = str(entry.get("repo_name") or "")
        issue = int(entry.get("issue_number") or 0)
        state = entry.get("state") or ""
        rows.append(
            {
                "band": _drive_queue_lifecycle_band(state, TERMINAL_QUEUE_STATES, STATE_RUNNING),
                "position": int(entry.get("position") or 0),
                "repo": repo,
                "issue": issue,
                "title": title_map.get((repo, issue)),
                "state": state,
                "machine": entry.get("machine") or "",
                "attempts": int(entry.get("attempts") or 0),
                "deferrals": int(entry.get("deferrals") or 0),
                "last_reason": entry.get("last_reason") or "",
                "reason_at": entry.get("reason_at"),
                "enqueued_at": entry.get("enqueued_at"),
                "launched_at": entry.get("launched_at"),
                "hold_state": entry.get("hold_state") or "",
                "after": list(entry.get("after_json") or []),
                # Extra keys beyond `columns` — ReportResult's contract
                # explicitly allows this for clients that want the detail.
                "session_name": entry.get("session_name") or "",
                "hold_reason": entry.get("hold_reason") or "",
                "resume_when": entry.get("resume_when") or "",
                # #2186: without this, a report consumer (or `coord reports
                # drive-queue-status`) has the same blind spot the TUI had —
                # a fired gate with no way to tell "this entry alone is
                # held" from "the whole queue stopped". Fail-closed exactly
                # like `coord.state.list_drive_queue`'s own normalisation
                # (and `QueueEntry._normalize_hold_scope`): anything other
                # than the literal `"fleet"` reads as the narrower `"entry"`.
                "hold_scope": "fleet" if str(entry.get("hold_scope") or "") == "fleet" else "entry",
            }
        )

    # #1909: lifecycle-band order, not the raw `position`/`id` order
    # `entries` arrived in — see `_drive_queue_lifecycle_sort_key`. `position`
    # is unique per entry, so the key never actually ties; `sort`'s stability
    # only matters if a future band grows a coarser key.
    rows.sort(key=_drive_queue_lifecycle_sort_key)

    notes: list[str] = []
    if not rows:
        notes.append("The drive queue is empty.")
    else:
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        # The headline is entries the queue will still act on — `done` (and
        # any other terminal state) is run history, not queue depth, so it
        # is excluded here rather than folded into `len(rows)` (#1855).
        queued = sum(n for state, n in counts.items() if state not in TERMINAL_QUEUE_STATES)

        def _ordered(present: set[str], preferred: tuple[str, ...]) -> list[str]:
            # `preferred` is display polish only — any state absent from it
            # (a future addition to drive_queue.py's five, or one we simply
            # forgot to list) still surfaces, just alphabetically after the
            # known ones, so nothing can silently vanish the way `blocked`
            # did before this fix.
            return [s for s in preferred if s in present] + sorted(present - set(preferred))

        non_terminal_states = _ordered(
            {s for s in counts if s not in TERMINAL_QUEUE_STATES},
            (STATE_RUNNING, STATE_WAITING),
        )
        # `blocked`/`failed` are the states that need a human — call them
        # out ahead of the benign `done` count, not appended after it.
        terminal_states = _ordered(
            {s for s in counts if s in TERMINAL_QUEUE_STATES},
            (STATE_BLOCKED, STATE_FAILED, STATE_DONE),
        )

        breakdown = ", ".join(f"{counts[s]} {s}" for s in non_terminal_states)
        headline = f"{queued} entr{'y' if queued == 1 else 'ies'} queued"
        if breakdown:
            headline += f" ({breakdown})"
        terminal_parts = [f"{counts[s]} {s}" for s in terminal_states]
        if terminal_parts:
            headline += " · " + " · ".join(terminal_parts)
        notes.append(headline + ".")
        retried = [r for r in rows if r["attempts"] >= _RETRIED_ATTEMPTS_THRESHOLD]
        if retried:
            named = ", ".join(
                f"{r['repo']}#{r['issue']} (attempts={r['attempts']})" for r in retried
            )
            notes.append(f"attempts>=1: {named}.")
    if queue_escalation:
        reason = queue_escalation.get("reason") or "(no reason recorded)"
        stage = queue_escalation.get("stage") or "?"
        notes.append(
            f"standing queue-level escalation: stage={stage!r} — {reason}"
        )

    return ReportResult(
        report_id="drive-queue-status",
        generated_at=generated_at,
        window=(generated_at, generated_at),
        columns=list(DRIVE_QUEUE_STATUS_COLUMNS),
        column_meta=list(DRIVE_QUEUE_STATUS_COLUMN_META),
        rows=rows,
        notes=notes,
    )


def _default_list_drive_queue(repo: str | None) -> list[dict]:
    from coord.state import list_drive_queue  # noqa: PLC0415

    return list_drive_queue(repo)


def _default_queue_escalation() -> Mapping[str, Any] | None:
    """The standing queue-level escalation record (#1754's synthetic key),
    if one exists.  A plain read — never runs a tick — so it is safe to
    surface here; best-effort, mirroring :func:`_lookup_titles`."""
    try:
        from coord.drive_queue import (  # noqa: PLC0415
            QUEUE_ALERT_ISSUE,
            QUEUE_ALERT_REPO,
        )
        from coord.state import get_drive_escalation  # noqa: PLC0415

        return get_drive_escalation(QUEUE_ALERT_REPO, QUEUE_ALERT_ISSUE)
    except Exception:  # noqa: BLE001 — cosmetic; never fail the report over it
        return None


def run_drive_queue_status(
    *,
    repo: str = "",
    now: float | None = None,
    fetch: Callable[[str | None], Sequence[Mapping[str, Any]]] | None = None,
    title_lookup: Callable[..., Mapping[tuple[str, int], str]] | None = None,
    escalation_lookup: Callable[[], Mapping[str, Any] | None] | None = None,
) -> ReportResult:
    """Fetch the live queue and fold it.  ``now``/``fetch``/``title_lookup``/
    ``escalation_lookup`` are test seams (mirrors :func:`run_issue_activity`);
    the report's own parameter is ``repo``.

    Read-only and tick-free by construction: the only call here is
    ``list_drive_queue`` (or the injected ``fetch``) — never ``plan_tick``.
    """
    generated_at = time.time() if now is None else float(now)
    fetch_fn = _default_list_drive_queue if fetch is None else fetch
    entries = list(fetch_fn(repo or None) or [])

    keys = {
        (str(e["repo_name"]), int(e["issue_number"]))
        for e in entries
        if e.get("repo_name") and e.get("issue_number") is not None
    }
    lookup = _lookup_titles if title_lookup is None else title_lookup
    titles = lookup(keys)

    esc_lookup = _default_queue_escalation if escalation_lookup is None else escalation_lookup
    queue_escalation = esc_lookup()

    return fold_drive_queue_status(
        entries,
        generated_at,
        titles=titles,
        queue_escalation=queue_escalation,
    )


# ── decisions: escalations + blocked queue roots as option-based cards ────
#
# #2369.  "Why is the fleet stuck" today means opening `drive-queue list`,
# `merge --plan`, `gh pr checks` and sometimes a CI log, then translating
# dense infra text into something actionable by hand. The raw material
# already exists — `coord.state.list_drive_escalations()` (written by
# `coord/drive.py`'s `_escalate_merge`/`_escalate_dead_end`) already carries
# a structured `reason` + `proposed_command` per issue, and a `blocked`/
# `failed` `drive_queue` row's `last_reason` already embeds "inspect:" /
# "remedy:"-shaped lines a human reads by eye. This report folds BOTH
# sources into one card per root cause — reusing `proposed_command`
# verbatim and PARSING the embedded lines rather than re-deriving either.
#
# Read-only and additive, same posture as `drive-queue-status` above: no new
# escalation-detection logic, no new persistence, and no touch on `coord
# status`/`coord health`/`coord diagnose`.

DECISIONS_COLUMNS = [
    "repo",
    "issue",
    "title",
    "why",
    "options",
    "downstream_count",
    "downstream",
    "since",
    "source",
]

# One entry per DECISIONS_COLUMNS entry, same order (#1760).
DECISIONS_COLUMN_META = [
    ColumnMeta(id="repo", label="Repo", kind="text"),
    ColumnMeta(id="issue", label="Issue", kind="int", align="right"),
    ColumnMeta(id="title", label="Title", kind="text", weight=2.0),
    ColumnMeta(id="why", label="Why", kind="text", weight=3.0),
    ColumnMeta(id="options", label="Options", kind="list", weight=3.0),
    ColumnMeta(id="downstream_count", label="Downstream", kind="int", align="right"),
    ColumnMeta(id="downstream", label="Downstream Of This", kind="list"),
    ColumnMeta(id="since", label="Since", kind="timestamp"),
    ColumnMeta(id="source", label="Source", kind="enum"),
]

# `_resolve_prereqs`'s "queued but blocked/failed" verdict — the ONE
# unsatisfiable `after=` shape `coord/drive_queue.py`'s own blocked-row
# handling (and this fold) treats as "downstream of another card", never a
# novel root cause. `_is_unsatisfiable_prereq_reason` is the actual reused
# predicate (imported below) — reused conceptually, not mechanically, same
# as #2369's own docstring says of `coord/dead_end.py`.
# Imported lazily (mirrors every other `coord.drive_queue` import in this
# module) to keep this module importable from the thin client base install.
def _unsatisfiable_prereq_reason(text: str) -> bool:
    from coord.drive_queue import _is_unsatisfiable_prereq_reason  # noqa: PLC0415

    return _is_unsatisfiable_prereq_reason(text)


# A "Label: rest of the line" shape this fold recognises as an embedded
# option — deliberately narrow (an allowlist below), so a `gates: k=v | ...`
# or `last board state: ...` line (informational, not actionable) is never
# mistaken for one.
_LABELED_LINE_RE = re.compile(r"^(?P<label>[A-Za-z][A-Za-z '-]{1,40}?):\s*(?P<rest>\S.*)$")
_OR_RERUN_RE = re.compile(r"^or\s+re-run\s+(?P<rest>\S.*)$", re.IGNORECASE)

# `coord/drive_queue.py`'s `reason = f"{own_reason} — {explanation}"` (the
# #1844/#2019 "permanent" branch, and its `parking without spending an
# attempt` siblings) appends its rationale to `own_reason`'s LAST line with
# no newline in between — so when that last line is itself the "or re-run
# ..."/labeled-line an option is parsed from, the appended rationale reads
# as if it were part of the command (#2369 review: the #2283 dead-end
# fixture's `Re-run` option ends up with "... skip JIT authoring. — the
# board row is terminal and unactionable ..., blocking without spending an
# attempt" as its `command_or_action`). `" — "` (em dash, never a bare
# `--` flag) is the one join marker this repo uses for "reason + why", so
# stripping from its first occurrence recovers just the command.
_APPENDED_RATIONALE_RE = re.compile(r"\s+—\s+.*$")


def _strip_appended_rationale(text: str) -> str:
    return _APPENDED_RATIONALE_RE.sub("", text).strip()

# Every label `coord/drive.py`'s `_die`/`_escalate_*` calls are already
# known to embed (see #2283's "inspect:"/"Re-author by hand:"/"or re-run"
# shape and coord-portal#107's "inspect: coord merge --plan --repo ..."
# shape, both quoted in #2369) — reused verbatim, not reinvented.
_OPTION_LABEL_WHAT_HAPPENS = {
    "inspect": "Shows the raw log for the failed run.",
    "inspect the gates": "Shows the current merge/test/review gate state.",
    "remedy": "Applies the documented remedy for this block.",
    "recover": "Runs the recorded recovery command.",
    "recovery": "Runs the recorded recovery command.",
    "proposed": "Runs the proposed fix.",
    "re-author by hand": "Manually re-authors the slice from scratch.",
    "re-dispatch by hand": "Manually re-dispatches the failed step.",
    "resolve by hand": "Manually resolves the block, then clears the record.",
    "continue by hand": "Manually continues the work the automation stopped.",
    "re-run": "Re-runs the drive with the named flag.",
}


def _parse_reason_options(reason: str) -> list[dict[str, Any]]:
    """Pull the de facto options already embedded in a `last_reason` (#2283 /
    coord-portal#107's worked shapes) rather than inventing new ones.

    The first line is the headline ("why"); every line after it is a
    candidate. Recognises `"<label>: <command>"` lines whose label is in
    :data:`_OPTION_LABEL_WHAT_HAPPENS`, and the `"or re-run ..."` shape
    `coord/drive.py` writes with no colon. Anything else (a `gates:` summary,
    a diagnostic block line, plain prose) is silently skipped — it isn't an
    option, and #2369 explicitly scopes this to reformatting, not a new
    taxonomy of failure classes.
    """
    options: list[dict[str, Any]] = []
    lines = (reason or "").splitlines()[1:]
    for raw_line in lines:
        line = raw_line.strip().lstrip("-*•").strip()
        if not line:
            continue
        match = _LABELED_LINE_RE.match(line)
        if match:
            label = match.group("label").strip()
            key = label.lower()
            if key in _OPTION_LABEL_WHAT_HAPPENS:
                options.append(
                    {
                        "label": label[:1].upper() + label[1:],
                        "command_or_action": _strip_appended_rationale(
                            match.group("rest")
                        ),
                        "what_happens": _OPTION_LABEL_WHAT_HAPPENS[key],
                    }
                )
                continue
        rerun = _OR_RERUN_RE.match(line)
        if rerun:
            options.append(
                {
                    "label": "Re-run",
                    "command_or_action": _strip_appended_rationale(
                        rerun.group("rest")
                    ),
                    "what_happens": _OPTION_LABEL_WHAT_HAPPENS["re-run"],
                }
            )
    return options[:4]


def _generic_fallback_option(repo: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """The card #2369 promises even a genuinely novel shape gets — never a
    silently dropped stuck item.  Merge-shaped text (mentions "merge"/"CI"/
    "check", the coord-portal#107 shape) points at `coord merge --plan`;
    anything else points at `coord drive-queue list --repo <repo>` — the one
    command guaranteed to resolve.  A `coord log <id>` fallback was tried
    first and dropped (#2369 review): a drive-queue row's `session_name` is
    the *tmux session name* `drive_session_name` writes for `tmux attach`,
    not a `coord log` `ASSIGNMENT_ID`, and `entry_key(repo, issue)`
    (`"repo#issue"`) isn't one either — both would hand the operator a
    command that resolves nothing."""
    reason = str(row.get("last_reason") or "").lower()
    if any(word in reason for word in ("merge", " ci ", "check", "ci)")):
        return {
            "label": "Inspect the merge plan",
            "command_or_action": f"coord merge --plan --repo {repo}",
            "what_happens": "Shows the current merge/test/review gate state for this repo.",
        }
    issue = int(row.get("issue_number") or 0)
    return {
        "label": "Inspect the queue row",
        "command_or_action": f"coord drive-queue list --repo {repo}",
        "what_happens": f"Shows this and every other queued entry for {repo} (look for #{issue}).",
    }


def _first_line(text: str) -> str:
    stripped = (text or "").strip()
    return stripped.splitlines()[0].strip() if stripped else ""


def _looks_stale_smoke(reason: str) -> bool:
    low = (reason or "").lower()
    return "stale" in low and "smoke" in low


def _escalation_why(reason: str) -> str:
    """The escalation's own `reason`, paired with what it means practically
    when the shape is recognised (#2369's #2360 worked example: a stale
    smoke verdict). A bare status string is not explanation enough on its
    own — anything NOT recognised still gets the raw reason verbatim rather
    than a guessed rephrasing (#2369: no new taxonomy of failure classes)."""
    text = (reason or "").strip() or "(no reason recorded)"
    if _looks_stale_smoke(text):
        return (
            f"{text.rstrip('.')}. Main moved forward past what was tested, "
            "so the system can't confirm the tested code is still safe to "
            "merge without a human saying so."
        )
    return text


def _decisions_notes(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """The headline note for a set of already-finished decision cards.

    A function of *rows* alone (never the unfiltered fold input) so it can
    be recomputed after `run_decisions` applies its `repo` filter (#2369
    review: computing this once, before the filter, left a `--repo`-scoped
    call reporting a global count next to a repo-scoped row list)."""
    if not rows:
        return [
            "Nothing needs a decision — no blocked/failed drive-queue "
            "entries and no open escalations."
        ]
    total_downstream = sum(r["downstream_count"] for r in rows)
    headline = f"{len(rows)} decision{'s' if len(rows) != 1 else ''} pending"
    if total_downstream:
        headline += (
            f" ({total_downstream} more entr"
            f"{'y' if total_downstream == 1 else 'ies'} waiting on them)"
        )
    return [headline + "."]


def fold_decisions(
    escalations: Iterable[Mapping[str, Any]],
    queue_entries: Iterable[Mapping[str, Any]],
    generated_at: float,
    *,
    titles: Mapping[tuple[str, int], str] | None = None,
) -> ReportResult:
    """Fold escalation-table rows + blocked/failed queue rows into cards.

    **Pure** — no DB, no daemon, no clock: *escalations* is whatever
    :func:`coord.state.list_drive_escalations` returned, *queue_entries* is
    whatever :func:`coord.state.list_drive_queue` returned (the FULL queue,
    every state — this needs `waiting`/`done` rows too, to resolve an
    `after=` chain's roots), and ``generated_at`` is the caller's clock
    reading.

    One card per root cause. An escalation-table row is always a root — it
    names its own gate divergence, never another queue entry. A `blocked`/
    `failed` queue row is a root UNLESS its `last_reason` is
    `_resolve_prereqs`'s "queued but blocked/failed — it will never satisfy"
    verdict AND its `after=` graph names another card's key — that row folds
    into the root's card as a `downstream` entry instead of getting its own
    (the #2283 cascade-collapse: "1 real problem, N waiting on it").
    """
    from coord.drive_queue import STATE_BLOCKED, STATE_FAILED, parse_key  # noqa: PLC0415

    title_map = dict(titles or {})

    escalated: dict[str, Mapping[str, Any]] = {}
    for esc in escalations:
        repo = esc.get("repo_name")
        issue = esc.get("issue_number")
        if not repo or issue is None:
            continue
        escalated[f"{repo}#{int(issue)}"] = esc

    blocked_or_failed: dict[str, Mapping[str, Any]] = {}
    for row in queue_entries:
        repo = row.get("repo_name")
        issue = row.get("issue_number")
        if not repo or issue is None:
            continue
        if row.get("state") not in (STATE_BLOCKED, STATE_FAILED):
            continue
        blocked_or_failed[f"{repo}#{int(issue)}"] = row

    universe = set(escalated) | set(blocked_or_failed)

    # Immediate parent for every queue row whose own block is nothing but
    # "one of my pre-reqs is itself stuck" — never for an escalation (an
    # escalation names its own gate divergence, not another entry's key).
    parent_of: dict[str, str] = {}
    for key, row in blocked_or_failed.items():
        if not _unsatisfiable_prereq_reason(row.get("last_reason") or ""):
            continue
        for dep_key in row.get("after_json") or []:
            if dep_key in universe and dep_key != key:
                parent_of[key] = dep_key
                break

    def _resolve_root(key: str) -> str:
        seen: set[str] = set()
        current = key
        while current in parent_of and current not in seen:
            seen.add(current)
            current = parent_of[current]
        return current

    downstream_of: dict[str, list[str]] = {}
    for key in parent_of:
        root = _resolve_root(key)
        downstream_of.setdefault(root, []).append(key)

    # Numeric-aware: sorting the raw `"repo#issue"` strings would put
    # `"api#10"` before `"api#2"` (#2369 review nit) — `parse_key` gives
    # `(repo, issue)` so the issue number sorts as a number, not text. A key
    # `parse_key` can't parse (shouldn't happen — `universe` is built from
    # `entry_key`-shaped keys) sorts last rather than raising.
    root_keys = sorted(
        (k for k in universe if k not in parent_of),
        key=lambda k: parse_key(k) or (k, 1 << 62),
    )

    rows: list[dict[str, Any]] = []
    for key in root_keys:
        parsed = parse_key(key)
        if parsed is None:
            continue
        repo, issue = parsed
        downstream = sorted(set(downstream_of.get(key, [])))

        if key in escalated:
            esc = escalated[key]
            reason = str(esc.get("reason") or "")
            proposed = str(esc.get("proposed_command") or "")
            options = [
                {
                    "label": "Recommended",
                    "command_or_action": proposed,
                    "what_happens": "Runs the fix the driver proposed when it escalated.",
                    "recommended": True,
                },
                {
                    "label": "Inspect",
                    "command_or_action": f"coord escalate list --repo {repo}",
                    "what_happens": "Shows the full escalation record, including gate readings.",
                    "recommended": False,
                },
            ]
            rows.append(
                {
                    "repo": repo,
                    "issue": issue,
                    "title": title_map.get((repo, issue)),
                    "why": _escalation_why(reason),
                    "options": options,
                    "downstream_count": len(downstream),
                    "downstream": downstream,
                    "since": esc.get("created_at"),
                    "source": "escalation",
                    # Extra keys beyond `columns` — ReportResult's contract
                    # allows this for a client that wants the detail.
                    "stage": esc.get("stage") or "",
                    "raw_reason": reason,
                }
            )
            continue

        row = blocked_or_failed[key]
        reason = str(row.get("last_reason") or "")
        parsed_options = _parse_reason_options(reason)
        if parsed_options:
            for i, opt in enumerate(parsed_options):
                opt["recommended"] = i == 0
            options = parsed_options
        else:
            fallback = _generic_fallback_option(repo, row)
            fallback["recommended"] = True
            options = [fallback]
        rows.append(
            {
                "repo": repo,
                "issue": issue,
                "title": title_map.get((repo, issue)),
                "why": _first_line(reason) or reason or "(no reason recorded)",
                "options": options,
                "downstream_count": len(downstream),
                "downstream": downstream,
                "since": row.get("reason_at") or row.get("enqueued_at"),
                "source": "queue",
                "stage": row.get("state") or "",
                "raw_reason": reason,
            }
        )

    return ReportResult(
        report_id="decisions",
        generated_at=generated_at,
        window=(generated_at, generated_at),
        columns=list(DECISIONS_COLUMNS),
        column_meta=list(DECISIONS_COLUMN_META),
        rows=rows,
        notes=_decisions_notes(rows),
    )


def _default_list_drive_escalations(repo: str | None) -> list[dict]:
    from coord.state import list_drive_escalations  # noqa: PLC0415

    return list_drive_escalations(repo)


def run_decisions(
    *,
    repo: str = "",
    now: float | None = None,
    escalations_fetch: Callable[[str | None], Sequence[Mapping[str, Any]]] | None = None,
    queue_fetch: Callable[[str | None], Sequence[Mapping[str, Any]]] | None = None,
    title_lookup: Callable[..., Mapping[tuple[str, int], str]] | None = None,
) -> ReportResult:
    """Fetch both sources and fold them.  ``now``/``*_fetch``/``title_lookup``
    are test seams; the report's own parameter is ``repo``.

    Fetches the FULL (unfiltered) queue and escalation table regardless of
    ``repo`` — mirrors `coord drive-queue list`'s #2183 fix: an `after=`
    chain can cross repos, so filtering before the cascade collapse would
    misdiagnose a cross-repo prereq as unrelated. ``repo`` is applied to the
    finished cards instead — and ``notes`` is recomputed from those same
    finished cards (#2369 review), so a ``--repo``-scoped call never reports
    a headline count that includes another repo's decisions.
    """
    generated_at = time.time() if now is None else float(now)
    esc_fn = _default_list_drive_escalations if escalations_fetch is None else escalations_fetch
    queue_fn = _default_list_drive_queue if queue_fetch is None else queue_fetch
    escalations = list(esc_fn(None) or [])
    queue_entries = list(queue_fn(None) or [])

    # Folded WITHOUT titles first, then the title lookup is scoped to just
    # the resulting cards' keys (#2369 review non-blocking finding): the
    # queue fetch above is intentionally the FULL, unfiltered queue (every
    # state, needed to resolve `after=` roots), so keying the lookup off its
    # raw rows would query titles for `waiting`/`done`/`running` entries
    # that never surface in this report — the exact "280+ historical rows"
    # overhead #2369 opens by naming as the problem this report exists to
    # avoid.
    result = fold_decisions(escalations, queue_entries, generated_at, titles=None)
    card_keys = {(r["repo"], r["issue"]) for r in result.rows}
    lookup = _lookup_titles if title_lookup is None else title_lookup
    titles = lookup(card_keys)
    for r in result.rows:
        r["title"] = titles.get((r["repo"], r["issue"]))

    if repo:
        result.rows = [r for r in result.rows if r["repo"] == repo]
    result.notes = _decisions_notes(result.rows)
    return result


def find_decision(
    repo: str,
    issue: int,
    *,
    now: float | None = None,
    escalations_fetch: Callable[[str | None], Sequence[Mapping[str, Any]]] | None = None,
    queue_fetch: Callable[[str | None], Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    """Look up the single `decisions` card for ``repo``#``issue``, fresh,
    every call — `coord decide` (#2370) is required to never re-derive or
    cache its own copy of "what the options are", so it calls this instead
    of hand-rolling a filtered fold.

    Folds the SAME full envelope :func:`run_decisions` would (escalation
    table + the FULL, unfiltered drive queue — an `after=` chain can cross
    repos, so scoping the queue fetch to ``repo`` before the cascade
    collapse would misdiagnose a cross-repo prereq, same #2183 reasoning
    `run_decisions` documents) but skips the title lookup entirely: unlike
    the report, `coord decide` never displays a title, so paying for
    `_lookup_titles` — which `run_decisions` already has to run for every
    OTHER repo's cards too, since it only learns which cards are "this
    repo's" after folding the whole fleet — would be pure waste for a
    single-issue call.

    Returns ``None`` if ``repo``#``issue`` has no open decision: no
    escalation record and no blocked/failed queue row, OR it exists as a
    queue row but folds as a `downstream` entry into some OTHER root's card
    (matching the report itself, which gives that row no card of its own —
    see `fold_decisions`'s cascade-collapse docstring).
    """
    generated_at = time.time() if now is None else float(now)
    esc_fn = _default_list_drive_escalations if escalations_fetch is None else escalations_fetch
    queue_fn = _default_list_drive_queue if queue_fetch is None else queue_fetch
    escalations = list(esc_fn(None) or [])
    queue_entries = list(queue_fn(None) or [])
    result = fold_decisions(escalations, queue_entries, generated_at, titles=None)
    for row in result.rows:
        if row["repo"] == repo and int(row["issue"]) == int(issue):
            return row
    return None


# ── usage: the per-issue / per-repo cost + token rollup ────────────────────
#
# #1763.  This is a **correctness fix**, not a consolidation.  `coord-tui`'s
# `panel:usage` was a Rust port of `coord/usage_rollup.py` carrying a
# hardcoded snapshot of `coord.config.PricingConfig`'s shipped defaults, so
# an operator who overrode `pricing:` in coordinator.yml changed what
# `coord usage` reported and left the panel confidently showing different
# numbers (the durable #1116 finding).  The daemon holds the config, so the
# daemon does the arithmetic: everything below *calls* `usage_rollup.rollup`
# / `rollup_by_stage` with the loaded `PricingConfig` and reimplements none
# of its window predicate, leg-cost rule or default sort.

USAGE_WINDOW_CHOICES = ("today", "week", "month", "7d", "30d")
USAGE_GROUP_BY_CHOICES = ("issue", "repo")

# Columns depend on `group_by`: a repo-grouped row IS the whole repo, so it
# carries no issue number and no title (same shape the retired panel used).
#
# #2786: `cache_read`/`cache_create`/`turns` were added alongside the
# existing `tokens_in`/`tokens_out` — never folded into them. `tokens_in`
# keeps meaning exactly what it always meant (raw uncached input, ~0.001% of
# `work`-leg spend); redefining it to a sum would silently change every
# historical number a dashboard already rendered. `cache_read` is the one
# that actually carries the money (~66% of `work` spend, #2786) and is
# listed right after the existing token columns so it isn't the column a
# narrow client truncates first.
USAGE_ISSUE_COLUMNS = [
    "issue",
    "repo",
    "title",
    "legs",
    "tokens_in",
    "tokens_out",
    "cache_read",
    "cache_create",
    "turns",
    "cost_captured",
    "cost_est",
    "cost_total",
]

USAGE_REPO_COLUMNS = [
    "repo",
    "legs",
    "tokens_in",
    "tokens_out",
    "cache_read",
    "cache_create",
    "turns",
    "cost_captured",
    "cost_est",
    "cost_total",
]

# #1760 display metadata, indexed by column id and emitted in `columns`
# order — a large `weight` on `title`, `int`/`right` for the counts, and
# `money`/`right` for the three dollar columns.  `money` is a *generic* kind
# (the vocabulary is open, see ColumnMeta): a client that predates it falls
# back to plain stringification and still shows the number.
_USAGE_COLUMN_META: dict[str, ColumnMeta] = {
    "issue": ColumnMeta(id="issue", label="Issue", kind="int", align="right", weight=0.8),
    "repo": ColumnMeta(id="repo", label="Repo", kind="text", weight=1.5),
    "title": ColumnMeta(id="title", label="Title", kind="text", weight=4.0),
    "legs": ColumnMeta(id="legs", label="Legs", kind="int", align="right", weight=0.6),
    # #2825: labelled "Raw In", not "Tok In" — sitting next to a full "Tok
    # Out", "Tok In" reads as its matched pair, and it is not: this is raw
    # UNCACHED input, ~0.001% of what a `work` leg actually sends (the other
    # ~98% is `cache_read`, below). The column `id` stays `tokens_in` so no
    # historical number or saved sort changes.
    "tokens_in": ColumnMeta(id="tokens_in", label="Raw In", kind="int", align="right"),
    "tokens_out": ColumnMeta(id="tokens_out", label="Tok Out", kind="int", align="right"),
    # #2786: the column that carries the money — see module comment above.
    "cache_read": ColumnMeta(id="cache_read", label="Cache Rd", kind="int", align="right"),
    "cache_create": ColumnMeta(id="cache_create", label="Cache Cr", kind="int", align="right"),
    "turns": ColumnMeta(id="turns", label="Turns", kind="int", align="right", weight=0.6),
    "cost_captured": ColumnMeta(
        id="cost_captured", label="Cost $", kind="money", align="right"
    ),
    "cost_est": ColumnMeta(id="cost_est", label="Est ~$", kind="money", align="right"),
    "cost_total": ColumnMeta(id="cost_total", label="Total $", kind="money", align="right"),
}

# Dollar figures are rounded before they go on the wire so a float artefact
# (2.8000000000000003) never reaches a generic renderer. Six places is far
# below any real per-leg cost and above any rounding that could change a
# reported cent.
_USAGE_COST_PLACES = 6


def usage_columns(group_by: str) -> list[str]:
    """The ``columns`` list for *group_by*.  Raises :class:`ReportError`."""
    if group_by == "issue":
        return list(USAGE_ISSUE_COLUMNS)
    if group_by == "repo":
        return list(USAGE_REPO_COLUMNS)
    raise ReportError(
        f"invalid value for 'group_by': {group_by!r} — "
        f"allowed values: {', '.join(USAGE_GROUP_BY_CHOICES)}"
    )


def resolve_usage_window(window: str, now: float | None = None):
    """Resolve a ``window`` parameter to a :class:`coord.usage_rollup.TimeWindow`.

    Every preset is *called* from :mod:`coord.usage_rollup`, never
    reimplemented — that module owns the calendar (this is precisely what the
    retired panel hand-rolled a civil calendar to duplicate).
    """
    from coord.usage_rollup import (  # noqa: PLC0415
        Window,
        window_month,
        window_today,
        window_week,
    )

    if window == "today":
        return window_today(now)
    if window == "week":
        return window_week(now)
    if window == "month":
        return window_month(now)
    if window in ("7d", "30d"):
        # Window.since is the *bounded* variant: [now - spec, now).
        return Window.since(window, now)
    raise ReportError(
        f"invalid value for 'window': {window!r} — "
        f"allowed values: {', '.join(USAGE_WINDOW_CHOICES)}"
    )


def _usage_row_title(leg_rows: Sequence[Mapping[str, Any]]) -> str | None:
    for row in leg_rows:
        title = row.get("issue_title")
        if title:
            return str(title)
    return None


def _usage_metrics(group: Any) -> dict[str, Any]:
    """The numeric half of a row (or of ``totals``) — identical for both."""
    turns = int(group.turns)
    cache_read = int(group.tokens.cache_read)
    cache_create = int(group.tokens.cache_creation)
    metrics = {
        "legs": int(group.legs),
        "tokens_in": int(group.tokens.input),
        "tokens_out": int(group.tokens.output),
        # #2786: cache_read is the column that carries the money (~66% of
        # `work`-leg spend) — see the module comment above USAGE_ISSUE_COLUMNS.
        "cache_read": cache_read,
        "cache_create": cache_create,
        "turns": turns,
        "cost_captured": round(float(group.cost_captured), _USAGE_COST_PLACES),
        "cost_est": round(float(group.cost_est), _USAGE_COST_PLACES),
        "cost_total": round(float(group.cost_total), _USAGE_COST_PLACES),
        "duration_secs": round(float(group.duration_secs), 3),
        "open_legs": int(group.open_legs),
        "unknown_model_legs": int(group.unknown_model_legs),
    }
    # #2786: tok/turn — beyond `columns` (the contract explicitly allows
    # extra row keys), a derived figure that makes "long context" vs "many
    # turns" directly readable without a client doing its own division. 0
    # (not a crash / not a bare token total) when there's no turn data to
    # divide by, e.g. every row predating the `num_turns` column.
    total_tokens = (
        metrics["tokens_in"] + metrics["tokens_out"] + cache_read + cache_create
    )
    metrics["tok_per_turn"] = round(total_tokens / turns) if turns > 0 else 0
    return metrics


def _usage_stage_breakdown(
    leg_rows: Sequence[Mapping[str, Any]], window: Any, pricing: Any
) -> list[dict[str, Any]]:
    """Per-stage sub-rollup for one group, as a list of plain dicts.

    The panel's only drill-down was "click a row → its per-stage legs"; that
    maps onto rows without needing a second request, so it ships inline as an
    extra row key rather than as a second report.
    """
    from coord.usage_rollup import rollup_by_stage  # noqa: PLC0415

    sub = rollup_by_stage(list(leg_rows), window, pricing)
    stages = [
        {"stage": str(key), **_usage_metrics(grp)} for key, grp in sub.groups.items()
    ]
    stages.sort(key=lambda s: s["cost_total"], reverse=True)
    return stages


#: #3471 — the ``usage`` columns a ``basis`` belongs on: every dollar figure,
#: none of the counts/tokens/durations around them.
_USAGE_COST_COLUMNS = frozenset({"cost_captured", "cost_est", "cost_total"})


def fold_usage(
    rows: Iterable[Mapping[str, Any]],
    window: Any,
    *,
    group_by: str = "issue",
    pricing: Any = None,
    generated_at: float | None = None,
    extra_notes: Sequence[str] = (),
    cost_basis: str = DEFAULT_COST_BASIS,
) -> ReportResult:
    """Fold board assignment rows into a per-issue / per-repo cost rollup.

    **Pure** — no DB, no daemon, no clock: *rows* is whatever the caller
    fetched (daemon ``/board`` ``assignments`` wire shape), *window* is a
    resolved :class:`~coord.usage_rollup.TimeWindow`, and *pricing* is the
    :class:`~coord.config.PricingConfig` that was actually loaded.  Every
    number comes back out of :func:`coord.usage_rollup.rollup` — this
    function only shapes it into the report wire contract.

    *pricing* left at ``None`` falls through to ``usage_rollup``'s own
    built-in defaults, which is correct for a unit test and **not** what the
    runner does (see :func:`run_usage`, which loads ``coordinator.yml``).

    *cost_basis* (#3471) is stamped onto every cost column's ``ColumnMeta``
    and named in the standard coverage note appended to ``notes`` — see
    :func:`_stamp_cost_basis` / :func:`_capture_coverage_note`.
    """
    from coord.usage_rollup import IssueKey, rollup  # noqa: PLC0415

    columns = usage_columns(group_by)
    rows = list(rows)
    result = rollup(rows, group_by=group_by, window=window, pricing=pricing)

    out_rows: list[dict[str, Any]] = []
    for key, group in result.groups.items():
        row: dict[str, Any] = {}
        if isinstance(key, IssueKey):
            row["issue"] = int(key.issue_number)
            row["repo"] = str(key.repo_name)
            row["title"] = _usage_row_title(group.leg_rows)
        else:
            row["repo"] = str(key)
        row.update(_usage_metrics(group))
        row["stages"] = _usage_stage_breakdown(group.leg_rows, window, pricing)
        out_rows.append(row)

    # Same default order as `coord usage` and the retired panel: biggest
    # spend first. `_ident` breaks ties deterministically so a frozen-clock
    # test isn't at the mercy of dict ordering.
    out_rows.sort(
        key=lambda r: (-r["cost_total"], str(r.get("repo") or ""), int(r.get("issue") or 0))
    )

    start = 0.0 if getattr(window, "start", None) is None else float(window.start)
    end = (
        float(generated_at if generated_at is not None else start)
        if getattr(window, "end", None) is None
        else float(window.end)
    )

    totals = _usage_metrics(result.total)

    notes: list[str] = list(extra_notes)
    if not out_rows:
        notes.append("No usage recorded in this window.")
    for row in out_rows:
        unknown = int(row.get("unknown_model_legs") or 0)
        if unknown:
            ident = (
                f"{row['repo']}#{row['issue']}" if "issue" in row else str(row["repo"])
            )
            notes.append(
                f"{ident}: {unknown} leg(s) ran a model with no entry in the "
                "loaded `pricing:` config — their tokens are counted but "
                "their spend is NOT in `cost_est` (never silently priced at "
                "$0). Add a rate for that model to coordinator.yml."
            )
    if totals["open_legs"]:
        notes.append(
            f"{totals['open_legs']} leg(s) in this window are still running — "
            "their duration counts as 0 and their cost is not final."
        )
    # #3471: the standard coverage line, over every leg that fed `totals`
    # (i.e. `result.total.leg_rows` — the window/group_by/repo-filtered set
    # this report's own `rollup` call just aggregated), so the dollar share
    # it quotes matches the dollars this report actually shows.
    coverage_note = _capture_coverage_note(result.total.leg_rows, pricing, cost_basis)
    if coverage_note:
        notes.append(coverage_note)

    return ReportResult(
        report_id="usage",
        generated_at=end if generated_at is None else float(generated_at),
        window=(start, end),
        columns=columns,
        column_meta=_stamp_cost_basis(
            [_USAGE_COLUMN_META[c] for c in columns], cost_basis, _USAGE_COST_COLUMNS
        ),
        rows=out_rows,
        notes=notes,
        totals=totals,
    )


def _default_usage_rows(repo: str | None) -> list[dict]:  # noqa: ARG001
    """Board assignment rows from the local DB.

    Deliberately **not** :func:`coord.usage.fetch_usage_rows`: that helper
    branches to a ``GET /board`` when a board service is configured, and a
    report already runs *on* the daemon host (``coord.state.run_report``
    routes a thin client's request to ``GET /report/{id}``), so going through
    it would make the daemon HTTP-call itself.  This mirrors that helper's
    *local* branch exactly — ``list_assignments()`` rather than the
    retention-capped ``/board`` projection, because a usage rollup wants full
    history.
    """
    from coord.dao import SqliteStore  # noqa: PLC0415

    return SqliteStore().list_assignments()


def _load_pricing() -> tuple[Any, str, list[str]]:
    """The ``pricing:`` and ``reporting.cost_basis`` settings from the loaded
    ``coordinator.yml``.

    Returns ``(PricingConfig, cost_basis, notes)`` — both off the SAME loaded
    :class:`~coord.config.Config` in one read (#3471), so a config that
    cannot be loaded only reports ONE "could not be loaded" warning, not two
    disagreeing ones, and the two values can never be evaluated against two
    different configs. A config that cannot be loaded falls back to the
    built-in pricing defaults and ``"api_equivalent"`` (:data:`DEFAULT_COST_
    BASIS`) and **says so in ``notes``** — silently falling back is exactly
    the failure mode #1763 exists to remove, and #3471 extends that rule to
    the cost basis.
    """
    from coord.config import PricingConfig  # noqa: PLC0415

    try:
        from coord.config import load, resolve_config_path  # noqa: PLC0415

        cfg = load(resolve_config_path())
        return cfg.pricing, cfg.reporting.cost_basis, []
    except Exception as exc:  # noqa: BLE001 — surfaced as a note, not a crash
        return (
            PricingConfig(),
            DEFAULT_COST_BASIS,
            [
                "WARNING: coordinator.yml could not be loaded "
                f"({type(exc).__name__}: {exc}) — `cost_est` uses the built-in "
                "default rates, which may differ from this fleet's `pricing:` "
                f"block, and the cost basis defaults to `{DEFAULT_COST_BASIS}`."
            ],
        )


def run_usage(
    *,
    window: str = "today",
    group_by: str = "issue",
    repo: str = "",
    now: float | None = None,
    fetch: Callable[[str | None], Sequence[Mapping[str, Any]]] | None = None,
    pricing: Any = None,
    cost_basis: str | None = None,
) -> ReportResult:
    """Fetch board rows and fold them.  ``now``/``fetch``/``pricing``/
    ``cost_basis`` are test seams; the report's own parameters are
    ``window``/``group_by``/``repo``."""
    generated_at = time.time() if now is None else float(now)
    resolved = resolve_usage_window(window, generated_at)

    fetch_fn = _default_usage_rows if fetch is None else fetch
    rows = list(fetch_fn(repo or None) or [])
    if repo:
        rows = [r for r in rows if str(r.get("repo_name") or "") == repo]

    # Same seam, same reason as `pricing` (#1763) — #3471 extends it to the
    # cost basis stamped on every cost column. One `_load_pricing()` call
    # covers whichever of the two the caller left unset.
    extra_notes: list[str] = []
    if pricing is None or cost_basis is None:
        loaded_pricing, loaded_basis, extra_notes = _load_pricing()
        if pricing is None:
            pricing = loaded_pricing
        if cost_basis is None:
            cost_basis = loaded_basis

    return fold_usage(
        rows,
        resolved,
        group_by=group_by,
        pricing=pricing,
        generated_at=generated_at,
        extra_notes=extra_notes,
        cost_basis=cost_basis,
    )


# ── queue-outcomes: the morning number (#2270) ─────────────────────────────
#
# One question: **what fraction of the queue got over the line without me?**
# The operator's target is `(succeeded + auto_resolved_mechanism +
# auto_resolved_rescue) / total` trending to ~100%.
#
# This is the view over #2235's Phase-0 recorder (`coord.block_log`), which is
# the only durable record of a stall *and how it ended*.  `drive-queue-status`
# cannot answer it and says so in its own description ("a snapshot, not a
# history: `drive_queue` has no `completed_at`"), so nothing here reads the
# queue table.
#
# TWO SOURCES, and the seam between them is deliberate:
#
# * every bucket except `succeeded` folds out of block-log EPISODES, because a
#   stall is the only thing that log records; and
# * `succeeded` — merged with no stall at all — has no episode by
#   construction, so it is counted from `merged` audit events in the same
#   window, minus any key that already has an episode there (a stall that
#   later landed is auto_resolved, not succeeded, and must not be counted
#   twice).  The report says which number came from where in its notes; a
#   headline whose denominator is silently half-sourced is worse than none.

QUEUE_OUTCOMES_WINDOW_CHOICES = ("24h", "7d", "4w")

#: window -> (span, period).  The bar view is one period; the trend views are
#: 7 daily and 4 weekly points of the same arithmetic, so a client renders a
#: trendline by grouping rows on `period_start` and needs no second report.
_QUEUE_OUTCOMES_WINDOWS: dict[str, tuple[float, float]] = {
    "24h": (86400.0, 86400.0),
    "7d": (7 * 86400.0, 86400.0),
    "4w": (28 * 86400.0, 7 * 86400.0),
}

QUEUE_OUTCOMES_COLUMNS = [
    "period_start",
    "bucket",
    "category",
    "by_design",
    "count",
    "share_pct",
    "issues",
]

# One entry per QUEUE_OUTCOMES_COLUMNS entry, same order (#1760).
QUEUE_OUTCOMES_COLUMN_META = [
    ColumnMeta(id="period_start", label="Period", kind="timestamp"),
    ColumnMeta(id="bucket", label="Bucket", kind="enum", weight=1.6),
    ColumnMeta(id="category", label="Category", kind="text", weight=3.0),
    ColumnMeta(id="by_design", label="By Design", kind="text"),
    ColumnMeta(id="count", label="Count", kind="int", align="right", weight=0.6),
    ColumnMeta(id="share_pct", label="Share %", kind="text", align="right", weight=0.7),
    # Attributability (#2270 acceptance): every count drills to the exact
    # `(repo, issue)` list behind it. Truncated in a terminal table, whole in
    # --format json / csv.
    ColumnMeta(id="issues", label="Issues", kind="list", weight=3.0),
]

_MERGE_AUDIT_CATEGORY = "merge"
_MERGE_AUDIT_EVENT = "merged"


def resolve_queue_outcomes_window(
    window: str, end: float
) -> tuple[float, float, float]:
    """``(start, end, period_seconds)`` for a ``window`` preset.

    Periods are aligned to ``end``, not to the civil calendar: the report has
    to be reproducible from ``until`` alone, and a calendar alignment would
    make the same ``until`` produce different buckets in different timezones.
    """
    try:
        span, period = _QUEUE_OUTCOMES_WINDOWS[window]
    except KeyError:
        raise ReportError(
            f"invalid value for 'window': {window!r} — "
            f"allowed values: {', '.join(QUEUE_OUTCOMES_WINDOW_CHOICES)}"
        ) from None
    return float(end) - span, float(end), period


def _period_bounds(start: float, end: float, period: float) -> list[float]:
    """The start timestamp of each period in ``[start, end)``, ascending."""
    if period <= 0:
        return [start]
    count = max(1, int(round((end - start) / period)))
    return [start + i * period for i in range(count)]


def _period_index(ts: float, start: float, period: float, count: int) -> int:
    if period <= 0:
        return 0
    return min(count - 1, max(0, int((ts - start) // period)))


def _episode_period_ts(episode: Mapping[str, Any]) -> tuple[float, bool]:
    """``(the timestamp this episode is bucketed on, is_open)``.

    A resolved episode belongs to the period it *ended* in — that is when it
    got over the line (or didn't).  An open one has no such moment, so it
    belongs to the period it stalled in: "still stalled" is a fact about the
    day the queue stopped, not about today.
    """
    if episode.get("resolved"):
        return float(episode.get("resolved_at") or 0.0), False
    return float(episode.get("entered_at") or 0.0), True


def fold_queue_outcomes(
    episodes: Iterable[Mapping[str, Any]],
    window: tuple[float, float],
    *,
    period_seconds: float | None = None,
    merged: Iterable[tuple[str, float]] = (),
    generated_at: float | None = None,
    log_location: Mapping[str, Any] | None = None,
    log_starts_at: float | None = None,
    extra_notes: Sequence[str] = (),
) -> ReportResult:
    """Fold block-log episodes (+ merge events) into outcome buckets.

    **Pure** — no log read, no DB, no daemon, no clock: *episodes* is whatever
    :func:`coord.block_log.episodes` returned, *merged* is a sequence of
    ``(key, ts)`` pairs for issues that merged in the window, and
    ``generated_at`` defaults to the window end so a frozen-clock test is
    deterministic.

    Every category comes out of :func:`coord.block_log.episode_category`, an
    **open vocabulary** read from the data — a cause this build has never seen
    appears in the report as itself.  Every bucket comes out of
    :func:`coord.block_log.episode_bucket`, and the ``by_design`` split out of
    :func:`coord.block_log.is_by_design`; none of the three is re-derived here,
    so the report and ``coord drive-queue block-log`` cannot drift.

    An episode that entered before the window and is **still open** is folded
    into the first period rather than dropped.  Dropping it would be the
    single most flattering bug available to this report: the longest-running
    unresolved stalls are exactly the ones whose ``entered_at`` has fallen off
    the back of the window.
    """
    from coord.block_log import (  # noqa: PLC0415
        AUTO_BUCKETS,
        BUCKET_OPEN,
        BUCKET_SUCCEEDED,
        OUTCOME_BUCKETS,
        UNCLASSIFIED_CATEGORY,
        episode_bucket,
        episode_category,
        is_by_design,
    )

    start, end = float(window[0]), float(window[1])
    period = float(period_seconds) if period_seconds else max(1.0, end - start)
    period_starts = _period_bounds(start, end, period)
    n_periods = len(period_starts)

    # (period, bucket, category, by_design) -> [key, ...]
    tally: dict[tuple[int, str, str, bool], list[str]] = {}
    windowed_keys: set[str] = set()
    open_before_window = 0

    for episode in episodes:
        key = str(episode.get("key") or "")
        ts, is_open = _episode_period_ts(episode)
        if is_open:
            if ts >= end:
                continue  # stalled after this window closed
            if ts < start:
                open_before_window += 1
        elif not (start <= ts < end):
            continue
        idx = _period_index(max(ts, start), start, period, n_periods)
        cell = (
            idx,
            episode_bucket(episode),
            episode_category(episode),
            is_by_design(episode),
        )
        tally.setdefault(cell, []).append(key)
        windowed_keys.add(key)

    for key, ts in merged:
        key = str(key)
        ts = float(ts)
        if not (start <= ts < end):
            continue
        if key in windowed_keys:
            # It stalled first. That episode already counted it in an
            # auto_resolved/human bucket; counting the merge again would
            # inflate the numerator with the very entries that needed help.
            continue
        idx = _period_index(ts, start, period, n_periods)
        tally.setdefault((idx, BUCKET_SUCCEEDED, "merged", False), []).append(key)

    bucket_order = {name: i for i, name in enumerate(OUTCOME_BUCKETS)}
    per_period_total: dict[int, int] = {}
    for (idx, _bucket, _cat, _bd), keys in tally.items():
        per_period_total[idx] = per_period_total.get(idx, 0) + len(keys)

    rows: list[dict[str, Any]] = []
    for (idx, bucket, category, by_design), keys in tally.items():
        total = per_period_total.get(idx, 0)
        rows.append(
            {
                "period_start": period_starts[idx],
                "period_end": period_starts[idx] + period,
                "bucket": bucket,
                "category": category,
                "by_design": by_design,
                "count": len(keys),
                "share_pct": round(100.0 * len(keys) / total, 1) if total else 0.0,
                "issues": sorted(set(keys)),
            }
        )
    rows.sort(
        key=lambda r: (
            r["period_start"],
            bucket_order.get(r["bucket"], len(bucket_order)),
            -r["count"],
            r["category"],
        )
    )

    grand_total = sum(per_period_total.values())
    grand_auto = sum(r["count"] for r in rows if r["bucket"] in AUTO_BUCKETS)
    grand_by_design = sum(r["count"] for r in rows if r["by_design"])

    notes: list[str] = list(extra_notes)
    notes.extend(_queue_outcomes_location_notes(log_location))
    if not rows:
        notes.append(
            "No queue entry reached a terminal state in this window — neither "
            "a recorded stall nor a merge. That is an EMPTY result, not a "
            "100% score."
        )
    else:
        notes.append(
            "headline: "
            + _headline_note(grand_auto, grand_total, grand_by_design)
            + " over the whole window."
        )
        if n_periods > 1:
            for idx, period_start in enumerate(period_starts):
                total = per_period_total.get(idx, 0)
                auto = sum(
                    r["count"]
                    for r in rows
                    if r["period_start"] == period_start and r["bucket"] in AUTO_BUCKETS
                )
                by_design = sum(
                    r["count"]
                    for r in rows
                    if r["period_start"] == period_start and r["by_design"]
                )
                notes.append(
                    f"  {_iso(period_start)}: "
                    + _headline_note(auto, total, by_design)
                )
    notes.extend(
        _queue_outcomes_caveats(
            rows,
            open_before_window=open_before_window,
            unclassified_label=UNCLASSIFIED_CATEGORY,
            open_bucket=BUCKET_OPEN,
        )
    )
    if rows and log_starts_at is not None and log_starts_at > start:
        # The recorder (#2235) landed in v0.5.90 and the fleet was on v0.5.88
        # when this report was written, so EVERY early window will hit this.
        # It is the same failure as a missing log, one granularity down: with
        # no stall records but a complete merge history, a period scores 100%
        # because nothing was measured — the most flattering possible way to
        # read an instrument that was switched off.
        notes.append(
            "PARTIAL WINDOW: the block log's oldest record is "
            f"{_iso(log_starts_at)}, after this window opened at "
            f"{_iso(start)}. Every period before that has merges but NO stall "
            "records, so its score is unmeasured, not perfect — the recorder "
            "was not running yet. Trust the periods from "
            f"{_iso(log_starts_at)} onward."
        )

    totals = (
        {"count": grand_total, "share_pct": 100.0 if grand_total else 0.0}
        if rows
        else None
    )

    return ReportResult(
        report_id="queue-outcomes",
        generated_at=end if generated_at is None else float(generated_at),
        window=(start, end),
        columns=list(QUEUE_OUTCOMES_COLUMNS),
        column_meta=list(QUEUE_OUTCOMES_COLUMN_META),
        rows=rows,
        notes=notes,
        totals=totals,
        chart=queue_outcomes_chart(rows, n_periods),
    )


def queue_outcomes_chart(
    rows: Sequence[Mapping[str, Any]], n_periods: int
) -> ChartSpec | None:
    """The chart declaration for a ``queue-outcomes`` fold (#2271).

    Exactly the two views the report's own description already promises:
    ``24h`` is a single period, so it is **one stacked bar per bucket** over
    the categories in it; ``7d``/``4w`` are the same arithmetic in 7 daily /
    4 weekly points, so they are **one trendline per bucket** over
    ``period_start``.  Both derive from ``count`` — the column the table
    renders — so there is nothing to keep in sync.

    ``None`` when there is nothing to plot: an empty fold is an EMPTY result,
    and an axis with no marks on it reads as a zero score rather than as no
    measurement.
    """
    if not rows:
        return None
    if n_periods > 1:
        return ChartSpec(
            kind="line",
            series=(ChartSeries(label="Entries", column="count"),),
            x="period_start",
            group_by="bucket",
            title="Outcomes per period",
            y_label="Entries",
        )
    # `x` and `group_by` are deliberately the same column. A terminal chart
    # has a legend but no per-tick category text, so the legend is the only
    # place a bucket NAME can appear — grouping on the axis column is what
    # puts "succeeded / auto_resolved_* / human / open" on screen next to its
    # own colour, instead of five anonymous bars.
    return ChartSpec(
        kind="bar",
        series=(ChartSeries(label="Entries", column="count"),),
        x="bucket",
        group_by="bucket",
        stacked=True,
        title="Outcomes by bucket",
        y_label="Entries",
    )


def _headline_note(auto: int, total: int, by_design: int) -> str:
    """``(succeeded + auto_*) / total``, with the by-design-excluded variant.

    Both, always, because they answer different questions: the raw fraction is
    the operator's stated target, and the adjusted one is the only fraction
    that CAN reach 100% — a Gate-A sign-off and a policy refusal are supposed
    to stop for a human, so counting them as misses would make a working queue
    read as permanent failure (#2270).
    """
    if total <= 0:
        return "no terminal entries"
    pct = 100.0 * auto / total
    out = f"{pct:.1f}% got over the line without a human ({auto}/{total})"
    remaining = total - by_design
    if by_design:
        adjusted = (100.0 * auto / remaining) if remaining > 0 else 100.0
        out += (
            f" · excluding {by_design} that stop for a human BY DESIGN "
            f"(Gate A, policy): {adjusted:.1f}% ({auto}/{remaining})"
        )
    return out


def _queue_outcomes_location_notes(
    location: Mapping[str, Any] | None,
) -> list[str]:
    """Say where the log was read — and shout when it was not there (#1806).

    The block log is a per-host file and only the host that runs the tick
    writes one, so a reader that quietly reports zeros from the wrong machine
    has produced a *perfect score* out of a missing file.  That is the exact
    thin-client trap #1806 documents, and the one thing this report must never
    do silently.
    """
    if not location:
        return []
    path = location.get("path") or "?"
    host = location.get("host") or "?"
    if location.get("exists"):
        return [f"source: the block log on {host} ({path})."]
    return [
        f"NO BLOCK LOG ON THIS HOST: {path} does not exist on {host}, so this "
        "report has no input and the table above is EMPTY — not a clean "
        "sweep. The log is written by the drive-queue tick and is per-host "
        "(#2235), so run this on the tick host, or point a board_service "
        "thin client at that host's daemon and let it answer.",
    ]


def _queue_outcomes_caveats(
    rows: Sequence[Mapping[str, Any]],
    *,
    open_before_window: int,
    unclassified_label: str,
    open_bucket: str,
) -> list[str]:
    from coord.block_log import BUCKET_AUTO_RESCUE  # noqa: PLC0415

    notes: list[str] = []
    if not rows:
        return notes
    if not any(r["bucket"] == BUCKET_AUTO_RESCUE for r in rows):
        notes.append(
            f"`{BUCKET_AUTO_RESCUE}` is 0 because nothing writes it yet — the "
            "rescue agent (#2268) does not exist. It is modelled as its own "
            "series from day one so this report does not change shape when it "
            "lands, and so 'a deterministic arm fixed it' never quietly "
            "becomes 'an agent judged it'."
        )
    unclassified = sum(
        r["count"] for r in rows if r["category"] == unclassified_label
    )
    if unclassified:
        notes.append(
            f"{unclassified} episode(s) have no cause at all and are grouped "
            f"as '{unclassified_label}' — a stall nobody has diagnosed. Run "
            "`coord drive-queue diagnose` (#2276) to fill that column; until "
            "then the category breakdown under-reports every real cause."
        )
    still_open = sum(r["count"] for r in rows if r["bucket"] == open_bucket)
    if still_open:
        notes.append(
            f"{still_open} entr(y/ies) are still stalled. Read this beside the "
            "headline: a queue that stops needing interventions by leaving "
            "everything blocked forever scores well on `human` and badly here."
        )
    if open_before_window:
        notes.append(
            f"{open_before_window} of those stalled before this window opened "
            "and are folded into its first period — they are counted, not "
            "dropped, because the oldest unresolved stalls are exactly the "
            "ones a window would otherwise hide."
        )
    return notes


def _default_block_log_episodes() -> list[dict]:
    """Every episode in this host's block log, oldest first.

    The WHOLE log, never a windowed read: :func:`coord.block_log.read_events`
    filters raw records, and an episode whose `enter` fell before the window
    would arrive as an orphan `resolve` that
    :func:`coord.block_log.episodes` correctly drops — silently deleting
    exactly the long stalls this report exists to count.  Windowing happens on
    the paired episode, in :func:`fold_queue_outcomes`.  A whole-file parse is
    the shape that module already commits to (it rotates at 4 MiB for this
    reason).
    """
    from coord.block_log import episodes, read_events  # noqa: PLC0415

    return episodes(read_events())


def _fetch_merged_keys(
    *,
    since: float,
    until: float,
    repo: str | None,
    fetch: Callable[..., Mapping[str, Any]],
) -> tuple[list[tuple[str, float]], list[str]]:
    """``merged`` audit events in the window, as ``[(key, ts)]`` + notes.

    Fails **soft**: a report whose `succeeded` count is missing under-states
    the headline (never over-states it), so a broken audit read is worth a
    loud note rather than a dead report.
    """
    try:
        entries, truncated = fetch_audit_window(
            since=since,
            until=until,
            repo=repo,
            fetch=fetch,
            category=_MERGE_AUDIT_CATEGORY,
            event_type=_MERGE_AUDIT_EVENT,
        )
    except Exception as exc:  # noqa: BLE001 — surfaced as a note, not a crash
        return [], [
            "WARNING: the audit trail could not be read "
            f"({type(exc).__name__}: {exc}) — the `succeeded` bucket (merged "
            "with no stall) is MISSING from this run, so the headline is a "
            "lower bound, not the real number."
        ]

    out: list[tuple[str, float]] = []
    for entry in entries:
        if entry.get("event_type") != _MERGE_AUDIT_EVENT:
            continue
        repo_name, issue = entry.get("repo"), entry.get("issue")
        if not repo_name or issue is None:
            continue
        out.append((f"{repo_name}#{int(issue)}", float(entry.get("ts") or 0.0)))
    notes: list[str] = []
    if truncated:
        notes.append(
            "TRUNCATED: the audit trail's merge events could not be fully "
            "fetched for this window, so the `succeeded` bucket is a lower "
            "bound. Use a shorter window for a complete answer."
        )
    return out, notes


def run_queue_outcomes(
    *,
    window: str = "24h",
    until: str = "",
    repo: str = "",
    now: float | None = None,
    episode_source: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
    fetch: Callable[..., Mapping[str, Any]] | None = None,
    location: Mapping[str, Any] | None = None,
) -> ReportResult:
    """Read this host's block log (+ the merge events) and fold it.

    ``now``/``episode_source``/``fetch``/``location`` are test seams; the
    report's own parameters are ``window``/``until``/``repo``.

    Refuses to invent a score when the log is not here: on a host with no
    ``queue-block-log.jsonl`` this returns an EMPTY result — columns intact,
    zero rows — with a note naming the host and the path, rather than a table
    of zeros that reads as a perfect week (#1806, and this issue's own
    acceptance).
    """
    from coord.block_log import log_location as _log_location  # noqa: PLC0415

    generated_at = time.time() if now is None else float(now)
    end = parse_timestamp(until) if until else generated_at
    start, end, period = resolve_queue_outcomes_window(window, end)

    where = dict(_log_location() if location is None else location)
    if not where.get("exists"):
        return fold_queue_outcomes(
            (), (start, end), period_seconds=period,
            generated_at=generated_at, log_location=where,
        )

    source = _default_block_log_episodes if episode_source is None else episode_source
    episodes = list(source() or [])
    # Before the repo filter: "when did this log start recording?" is a fact
    # about the FILE, and a repo that happens to have stalled late must not
    # make the whole log look younger than it is.
    entered = [float(ep.get("entered_at") or 0.0) for ep in episodes]
    log_starts_at = min((t for t in entered if t > 0), default=None)
    if repo:
        episodes = [
            ep for ep in episodes
            if str(ep.get("key") or "").split("#")[0] == repo
        ]

    merged, notes = _fetch_merged_keys(
        since=start,
        until=end,
        repo=repo or None,
        fetch=_default_fetch if fetch is None else fetch,
    )

    return fold_queue_outcomes(
        episodes,
        (start, end),
        period_seconds=period,
        merged=merged,
        generated_at=generated_at,
        log_location=where,
        log_starts_at=log_starts_at,
        extra_notes=notes,
    )


# ── completed: what left the pipeline inside a window ──────────────────────
#
# #2454.  #2405 built exactly this table as a Pipeline-local detail tab
# (`tui/src/app/pipeline.rs`'s `completed_rows`) rather than a catalogue
# entry, because the interaction it wanted — row click opens that issue's
# Pipeline detail — could only be expressed as a per-report `match` inside
# `tui/src/app/reports.rs`, which is precisely the coupling that module
# exists to prevent.  #2454 changes the interaction (right-click → "View on
# Board", which needs row *identity* and not row *content*, declared
# generically by `RowIdentity` above), so the report can live here where it
# belongs: filterable by time range and repo, sortable, and exportable
# through the panel's existing CSV action, instead of only inside one tab.
#
# The fold is a port of `completed_rows`' rules, not a new definition of
# "done":
#
#   * an issue is completed when it is **closed** OR its `merge_queue` row
#     says `merged` (the PR closed it via `fixes #N` before the brain synced
#     the GitHub close — `pipeline_lifecycle_section`'s rule 1 and rule 3),
#   * ENDED is the merged `merge_queue` row's `last_attempt`, falling back to
#     the **max** `finished_at` across the issue's assignments (`issue_done_at`),
#   * STARTED is the **min** `dispatched_at` across them (`issue_started_at`),
#   * the window is applied to ENDED, and an issue with no ENDED at all is
#     dropped and *counted in a note* — it cannot be placed in any time range,
#     the same call `completed_rows` documents making.
#
# Deliberately NOT ported: the epic-aggregation branch (`epic_lifecycle_section`,
# #1253).  A tracking issue whose children are all done but which is itself
# still open reads as in-progress here.  That branch is a *sidebar bucketing*
# rule with no server-side counterpart, and inventing one is a behaviour
# change to "what is done", which this issue is not.  See the note this fold
# emits when it drops such rows for lack of an ENDED timestamp.

COMPLETED_COLUMNS = [
    "repo",
    "issue",
    "title",
    "started_at",
    "ended_at",
    # #2472's four, plus #2825's `cache_read`. #2472's own five (`repo`
    # through `ended_at` above) keep the indices they had — the client
    # addresses columns by INDEX for sorting (`reports_sort_by_column`), so
    # THAT boundary is never interleaved. `cost_total` shifting from index 8
    # to 9 here is accepted, not an oversight: it mirrors `usage`'s own
    # precedent (#2786 inserted `cache_read`/`cache_create`/`turns` ahead of
    # `cost_captured`/`cost_est`/`cost_total` there too), and grouping token
    # counts together beats preserving one more index.
    "legs",
    "tokens_in",
    "tokens_out",
    # #2825: `cache_read` was already on the wire as a row key (see
    # `_completed_spend`) — ~98% of a `work` leg's input, sitting next to a
    # `tokens_in` that is ~0.001% of it. Without this column, `Tok Out`
    # (uncapped) next to `tokens_in` (raw uncached input) reads as "output
    # dwarfs input", which is backwards by five orders of magnitude. Reuses
    # `_USAGE_COLUMN_META`'s `cache_read` verbatim.
    "cache_read",
    "cost_total",
]

# One entry per COMPLETED_COLUMNS entry, same order (#1760).
#
# `repo` is present even though #2405's grid had no repo column: that grid
# folded the repo into its `C#2345` issue ref, which works because
# `CoordApp::repo_tag` shortens against the repos actually on screen. A
# server-side report has no such screen context, and its `repo` param
# defaults to *all repos*, so the pair has to be two real columns — which is
# also what `issue-activity` already does, and what `RowIdentity` reads.
#
# #2472's spend columns reuse `_USAGE_COLUMN_META`'s labels/kinds verbatim
# (`Legs`, `Raw In`, `Tok Out`, `Cache Rd`, `Total $`) rather than inventing
# near-synonyms: an operator reading `completed` and `usage` side by side is
# looking at the same numbers out of the same rollup, and two spellings of
# the same column would imply otherwise.
#
# #2825: `tokens_in` is labelled "Raw In", not "Tok In" — see the comment on
# `_USAGE_COLUMN_META["tokens_in"]` for why. Applied here too so the two
# reports keep agreeing.
#
# ONE cost column, not `usage`'s `cost_captured`/`cost_est` split. `usage`
# splits because it is the dedicated cost report, where "some legs have no
# captured cost, don't silently price at $0" (#1763) is the headline; here the
# headline is still the time-range list, and a 5-column table growing to 11
# would push `title` off a narrow pane. Both halves still ship as extra ROW
# keys (see `_completed_spend`) — the wire contract allows row keys beyond
# `columns`, so a client that wants the split has it without another column,
# and `usage` remains the report to visit for it on screen. `cache_read` is
# the one exception (#2825): it isn't a split of an existing column, it's the
# ~98% of input spend that `tokens_in` alone cannot represent.
COMPLETED_COLUMN_META = [
    ColumnMeta(id="repo", label="Repo", kind="text"),
    ColumnMeta(id="issue", label="Issue", kind="int", align="right"),
    ColumnMeta(id="title", label="Title", kind="text", weight=3.0),
    ColumnMeta(id="started_at", label="Started", kind="timestamp"),
    ColumnMeta(id="ended_at", label="Ended", kind="timestamp"),
    ColumnMeta(id="legs", label="Legs", kind="int", align="right", weight=0.6),
    ColumnMeta(id="tokens_in", label="Raw In", kind="int", align="right"),
    ColumnMeta(id="tokens_out", label="Tok Out", kind="int", align="right"),
    ColumnMeta(id="cache_read", label="Cache Rd", kind="int", align="right"),
    ColumnMeta(id="cost_total", label="Total $", kind="money", align="right"),
]

def _completed_spend(
    assignment_rows: Sequence[Mapping[str, Any]], pricing: Any
) -> tuple[dict[tuple[str, int], dict[str, Any]], dict[tuple[str, int], list[dict]]]:
    """``(spend, leg_rows)`` — per-issue ``legs``/tokens/cost, plus the raw
    leg rows that produced them, both keyed ``(repo_name, issue_number)``.

    A thin adapter over :func:`coord.usage_rollup.rollup`, **not** a second
    cost calculator: the pricing rules, the captured-vs-estimated split and
    the "never silently priced at $0" unknown-model rule all stay in
    ``usage_rollup``, exactly as #1763 requires, and the numbers are shaped by
    the same :func:`_usage_metrics` that builds a ``usage`` row.  ``legs``
    therefore counts agent SESSIONS (every dispatch attempt and retry), which
    is what ``GroupRollup.legs`` already means — no new arithmetic here.

    One keying detail worth being explicit about: ``rollup``'s ``IssueKey``
    books a leg to :func:`~coord.usage_rollup.row_issue_number`, i.e.
    ``for_issue_number`` when the leg carries one (#1553's oracle-loop
    attribution), while this fold's own ``first_dispatch``/``last_finish`` key
    on the raw ``issue_number``.  That divergence is DELIBERATE: the whole
    point of #2472 is that ``completed``'s cost for an issue equals what
    ``usage`` reports for the same issue, so the cost columns must use
    ``usage``'s attribution rule.  The timestamps keep #2454's, which is a
    port of ``completed_rows``.

    ``leg_rows`` (#3471) is the raw leg rows behind each issue's numbers —
    not shipped on the wire itself, but what :func:`fold_completed` feeds
    :func:`_capture_coverage_note` for its own standard coverage line, over
    exactly the legs that fed the `cost_total` it shows, no more and no
    less.
    """
    from coord.usage_rollup import IssueKey, TimeWindow, rollup  # noqa: PLC0415

    # THE WINDOW IS UNBOUNDED — the spend figures are the issue's *lifetime*
    # spend, not spend inside the report's own window.
    #
    # `completed`'s `since`/`until` filters on ENDED — "what finished in this
    # range". An issue's legs routinely ran before that window opened (a 24h
    # window over an issue dispatched a week ago is the normal case, not the
    # edge case), so windowing the cost the same way would answer "what did
    # this issue cost me *today*" under a column an operator reads as "what did
    # finishing this issue cost me" — and would report a smaller number every
    # time the window narrowed, for an issue whose true cost never changed.
    # `usage` is where a windowed spend question belongs; it has a `window`
    # param and this report does not.
    #
    # Consequence worth stating: an unbounded `TimeWindow` still drops a leg
    # with NEITHER `dispatched_at` NOR `finished_at` (`leg_in_window` needs one
    # of the two to be in range, and `contains(None)` is False). Such a row is
    # not a session that ran — it is a row with no evidence it ever started —
    # and `usage` excludes it on the same rule.
    result = rollup(
        [dict(a) for a in assignment_rows],
        group_by="issue",
        window=TimeWindow(),
        pricing=pricing,
    )
    spend: dict[tuple[str, int], dict[str, Any]] = {}
    leg_rows: dict[tuple[str, int], list[dict]] = {}
    for key, group in result.groups.items():
        if not isinstance(key, IssueKey) or not key.repo_name:
            continue
        ikey = (str(key.repo_name), int(key.issue_number))
        spend[ikey] = _usage_metrics(group)
        leg_rows[ikey] = group.leg_rows
    return spend, leg_rows


def _merged_at_by_issue(
    merge_rows: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, int], float]:
    """The newest ``merged`` ``merge_queue.last_attempt`` per issue, keyed
    ``(repo_name, issue_number)`` — "when did this issue END" (#2472).

    Shared by :func:`fold_completed` and :func:`fold_issue_cost` (#3470) so
    the two reports can never silently disagree on what "merged" means: one
    question ("is this issue merged, and when"), one function answering it,
    per this repo's own #2096 rule.  ``merge_queue`` may hold several rows
    for one issue (a re-queue after a failed merge attempt) — the newest
    MERGED one wins, since ``last_attempt`` is when that merge actually
    landed.
    """
    merged_at: dict[tuple[str, int], float] = {}
    for m in merge_rows:
        if str(m.get("state") or "") != "merged":
            continue
        name = str(m.get("repo_name") or "")
        number = m.get("issue_number")
        stamp = m.get("last_attempt")
        if not name or number is None or stamp is None:
            continue
        try:
            key = (name, int(number))
            value = float(stamp)
        except (TypeError, ValueError):
            continue
        if value > merged_at.get(key, float("-inf")):
            merged_at[key] = value
    return merged_at


#: What a row gets when the rollup saw no legs at all for its issue — a real
#: zero, not a missing key. An issue can be closed with no assignment ever
#: dispatched against it (closed by hand, or fixed as a drive-by in someone
#: else's PR), and that row's honest answer is "0 legs, $0", not a blank cell
#: a client would have to guess the meaning of.
_COMPLETED_NO_LEGS: dict[str, Any] = {
    "legs": 0,
    "tokens_in": 0,
    "tokens_out": 0,
    "cache_read": 0,
    "cache_create": 0,
    "turns": 0,
    "cost_captured": 0.0,
    "cost_est": 0.0,
    "cost_total": 0.0,
    "duration_secs": 0.0,
    "open_legs": 0,
    "unknown_model_legs": 0,
    "tok_per_turn": 0,
}


def fold_completed(
    issues: Iterable[Mapping[str, Any]],
    assignments: Iterable[Mapping[str, Any]],
    merge_queue: Iterable[Mapping[str, Any]],
    window: tuple[float, float],
    *,
    repo: str = "",
    generated_at: float | None = None,
    pricing: Any = None,
    extra_notes: Sequence[str] = (),
    cost_basis: str = DEFAULT_COST_BASIS,
) -> ReportResult:
    """Fold the board's own tables into one row per issue that *finished*
    inside ``window``.

    Pure — every input is a plain sequence of mappings, so the whole rule set
    above is testable without a database (same posture as
    :func:`fold_issue_activity`).  Rows come back newest-ENDED first, which
    is #2405's default order; the client re-sorts by column head-click.

    *pricing* left at ``None`` falls through to ``usage_rollup``'s built-in
    default rates, which is correct for a unit test and **not** what the
    runner does — :func:`run_completed` loads ``coordinator.yml`` and passes
    the real ``pricing:`` block, the same seam :func:`fold_usage` uses and for
    the same #1763 reason.

    *cost_basis* (#3471) is stamped onto ``cost_total``'s ``ColumnMeta`` and
    named in the standard coverage note — see :func:`_stamp_cost_basis` /
    :func:`_capture_coverage_note`. :func:`fold_trend` (#2826) folds THIS
    function's own rows rather than re-deriving cost, so passing it through
    here is also what gives ``trend`` the identical note, for free.
    """
    start, end = window
    generated_at = time.time() if generated_at is None else float(generated_at)
    repo_filter = (repo or "").strip()

    issue_rows = list(issues)
    assignment_rows = list(assignments)
    merge_rows = list(merge_queue)

    merged_at = _merged_at_by_issue(merge_rows)

    # One pass over assignments for both timestamps, keyed the same way
    # `issue_done_at`/`issue_started_at` key theirs: coord-LOCAL repo name
    # plus issue number, so repo-a#7 and repo-b#7 can never contribute to
    # each other.
    first_dispatch: dict[tuple[str, int], float] = {}
    last_finish: dict[tuple[str, int], float] = {}
    for a in assignment_rows:
        name = str(a.get("repo_name") or "")
        number = a.get("issue_number")
        if not name or number is None:
            continue
        try:
            key = (name, int(number))
        except (TypeError, ValueError):
            continue
        dispatched = a.get("dispatched_at")
        if dispatched is not None:
            try:
                value = float(dispatched)
            except (TypeError, ValueError):
                value = None
            if value is not None and value < first_dispatch.get(key, float("inf")):
                first_dispatch[key] = value
        finished = a.get("finished_at")
        if finished is not None:
            try:
                value = float(finished)
            except (TypeError, ValueError):
                value = None
            if value is not None and value > last_finish.get(key, float("-inf")):
                last_finish[key] = value

    spend, spend_leg_rows = _completed_spend(assignment_rows, pricing)

    rows: list[dict] = []
    no_end_time = 0
    for issue in issue_rows:
        name = str(issue.get("repo_name") or "")
        number = issue.get("number")
        if not name or number is None:
            continue
        try:
            key = (name, int(number))
        except (TypeError, ValueError):
            continue
        is_closed = str(issue.get("state") or "open") == "closed"
        if not is_closed and key not in merged_at:
            continue
        if repo_filter and name != repo_filter:
            continue
        ended = merged_at.get(key, last_finish.get(key))
        if ended is None:
            # No END timestamp anywhere — it cannot be placed in *any* time
            # range, so it is dropped rather than silently windowed to now
            # (`completed_rows` makes the same call). Counted in a note below
            # so "my issue is missing" has a visible answer.
            no_end_time += 1
            continue
        if ended < start or ended > end:
            continue
        rows.append(
            {
                "repo": name,
                "issue": key[1],
                "title": str(issue.get("title") or "") or None,
                "started_at": first_dispatch.get(key),
                "ended_at": ended,
                # #2472. `**` copies the pairs into this row's own dict, so
                # the shared `_COMPLETED_NO_LEGS` constant can never end up
                # aliased by two zero-leg rows.
                **spend.get(key, _COMPLETED_NO_LEGS),
            }
        )

    # Newest-ended first, with `(repo, issue)` as a total secondary key so a
    # re-run can never reshuffle rows that tie on the same second (#2405's
    # `sort_completed_rows` takes the same precaution for the same reason).
    rows.sort(key=lambda r: (-float(r["ended_at"]), r["repo"], r["issue"]))

    notes: list[str] = list(extra_notes)
    if no_end_time:
        notes.append(
            f"{no_end_time} completed issue(s) have no end timestamp (no merged "
            "merge_queue row and no assignment finished_at) and are not shown — "
            "there is no time range that could contain them."
        )
    if repo_filter and not any(
        str(i.get("repo_name") or "") == repo_filter for i in issue_rows
    ):
        notes.append(
            f"No issue in this board belongs to repo {repo_filter!r} — check the "
            "coord-local repo name (the one in coordinator.yml), not the GitHub slug."
        )
    # #1763's rule is "never silently priced at $0", and `cost_total` here is
    # exactly the number that would go silently short. So it IS noted — but as
    # ONE aggregate line rather than `fold_usage`'s line-per-issue: this report
    # is a time-range list that can easily carry a hundred rows, and a hundred
    # near-identical notes would bury the two above that are about the list
    # itself. The per-issue breakdown is a question for `usage`, which the note
    # names.
    unpriced = sorted(
        f"{r['repo']}#{r['issue']}" for r in rows if r.get("unknown_model_legs")
    )
    if unpriced:
        shown = ", ".join(unpriced[:5])
        more = f" (and {len(unpriced) - 5} more)" if len(unpriced) > 5 else ""
        notes.append(
            f"{len(unpriced)} issue(s) ran leg(s) on a model with no entry in "
            f"the loaded `pricing:` config — {shown}{more}. Their tokens are "
            "counted but that spend is NOT in `Total $` (never silently priced "
            "at $0), so those rows read LOW. Add a rate for the model to "
            "coordinator.yml, or run the `usage` report for the per-issue "
            "breakdown."
        )
    # #3471: the standard coverage line, over exactly the legs behind the
    # shown rows' `cost_total` (every leg of every issue that made it into
    # `rows` — not every assignment ever fetched, which would include
    # issues this window dropped).
    shown_legs = [
        leg
        for r in rows
        for leg in spend_leg_rows.get((r["repo"], r["issue"]), ())
    ]
    coverage_note = _capture_coverage_note(shown_legs, pricing, cost_basis)
    if coverage_note:
        notes.append(coverage_note)

    return ReportResult(
        report_id="completed",
        generated_at=generated_at,
        window=(start, end),
        columns=list(COMPLETED_COLUMNS),
        column_meta=_stamp_cost_basis(
            COMPLETED_COLUMN_META, cost_basis, frozenset({"cost_total"})
        ),
        rows=rows,
        notes=notes,
    )


def _default_completed_source() -> tuple[list[dict], list[dict], list[dict]]:
    """``(issues, assignments, merge_queue)`` straight off the local board DB.

    A plain read — three ``SELECT``s, no tick, no reconcile — mirroring
    :func:`_lookup_titles`' posture (and its "never fail the report over a DB
    that isn't there" degradation).  Like ``queue-outcomes``' block log this
    is a *host-local* source: run the report where the board lives, or let
    that host's daemon answer it over ``GET /report/completed``.
    """
    try:
        from coord import sql  # noqa: PLC0415
        from coord.db import get_connection  # noqa: PLC0415

        conn = get_connection()
        issues = [
            dict(r)
            for r in sql.execute(
                conn, "SELECT repo_name, number, title, state FROM issues"
            ).fetchall()
        ]
        # #2472 widens this one SELECT rather than adding a second source
        # function: the spend columns fold out of the SAME assignment rows the
        # timestamps do, so a second round trip would re-read the same table to
        # get columns this one could have carried. Everything past
        # `finished_at` is what `usage_rollup.rollup`/`leg_cost` read — token
        # counts, the captured `cost_usd`, the `model` its estimate is keyed
        # by, and `for_issue_number` for #1553's attribution. `type` is NOT
        # selected: it only feeds `usage`'s per-stage drill-down, which this
        # report does not emit. `cost_capture_state` (#3471) IS selected —
        # `_capture_coverage_note`'s classifier (`_leg_capture_bucket`) reads
        # it as the authoritative #3158 tri-state before falling back to
        # `leg_cost`, the same rule `issue-cost` already applies.
        assignments = [
            dict(r)
            for r in sql.execute(
                conn,
                "SELECT repo_name, issue_number, for_issue_number, "
                "dispatched_at, finished_at, input_tokens, output_tokens, "
                "cache_read_tokens, cache_creation_tokens, cost_usd, model, "
                "cost_capture_state FROM assignments",
            ).fetchall()
        ]
        merge_queue = [
            dict(r)
            for r in sql.execute(
                conn, "SELECT repo_name, issue_number, state, last_attempt FROM merge_queue"
            ).fetchall()
        ]
    except Exception:  # noqa: BLE001 — an unreadable board is an empty report
        return [], [], []
    return issues, assignments, merge_queue


def run_completed(
    *,
    since: str = "24h",
    until: str = "",
    repo: str = "",
    now: float | None = None,
    source: Callable[[], tuple[
        Sequence[Mapping[str, Any]],
        Sequence[Mapping[str, Any]],
        Sequence[Mapping[str, Any]],
    ]] | None = None,
    pricing: Any = None,
    cost_basis: str | None = None,
) -> ReportResult:
    """Read the board and fold it.  ``now``/``source``/``pricing``/
    ``cost_basis`` are test seams (mirrors :func:`run_issue_activity`); the
    report's own parameters are ``since``/``until``/``repo`` — the same
    three, with the same vocabulary and the same validators, that
    ``issue-activity`` uses."""
    generated_at = time.time() if now is None else float(now)
    end = parse_timestamp(until) if until else generated_at
    start = end - parse_duration(since)
    source_fn = _default_completed_source if source is None else source
    issues, assignments, merge_queue = source_fn()

    # Same seam, same reason as `run_usage`: the estimated half of `cost_total`
    # has to be priced off the fleet's OWN `pricing:` block, and a config that
    # could not be loaded says so in a note instead of silently falling back
    # (#1763). #3471 extends this to the cost basis stamped on `cost_total`.
    extra_notes: list[str] = []
    if pricing is None or cost_basis is None:
        loaded_pricing, loaded_basis, extra_notes = _load_pricing()
        if pricing is None:
            pricing = loaded_pricing
        if cost_basis is None:
            cost_basis = loaded_basis

    return fold_completed(
        issues,
        assignments,
        merge_queue,
        (start, end),
        repo=repo,
        generated_at=generated_at,
        pricing=pricing,
        extra_notes=extra_notes,
        cost_basis=cost_basis,
    )


# ── trend: time-bucketed merge throughput + cost efficiency (#2826) ────────
#
# One question: does throughput rise while cost per merged issue falls? None
# of the six reports above can show it — they are all point-in-time
# (`drive-queue-status`, `decisions`), per-issue (`issue-activity`,
# `completed`, `usage`), or per-episode (`queue-outcomes`), never
# per-time-bucket. This is the one BUCKETED fold: a row is a bucket, not an
# issue, not a period-of-outcomes.
#
# "MERGED" here means exactly what `completed` means by ENDED (#2472): the
# issue is closed, or its `merge_queue` row says `merged`; the timestamp a
# bucket is chosen by is the merge timestamp, falling back to the last
# assignment to finish. An issue with neither is placed in no bucket at all
# — same drop, same reason, as `completed`. Keeping this identical to
# `completed` matters more than usual here: a trend line whose denominator
# quietly differs from the `completed` panel's row count would be worse than
# no trend line.
#
# `cost_per_issue`/`legs_per_issue` are a TRAILING-WINDOW mean over the
# trailing `TREND_TRAILING_BUCKETS` buckets (this one plus the previous
# N-1), **not** a per-bucket mean. A bucket with zero merges has an
# UNDEFINED mean cost, and the chart widget this report exists to feed takes
# a plain evenly-spaced `Vec<f64>` with no way to express a gap — no NaN /
# `is_finite` guard anywhere in quadraui's `primitives/chart.rs` or
# `tui/chart.rs` — so an empty bucket emitted as `0.0` would draw a dramatic
# cost collapse that never happened, which is exactly the graph the
# hypothesis hopes to see, falsely. At `1d`'s hourly granularity most
# buckets genuinely are empty, so this is not an edge case. Where even the
# trailing window has zero merges, the column comes back `None` — never
# `0.0` — and a note says how many buckets that hit. A CUMULATIVE mean was
# considered and rejected: it is dominated by history and would hide exactly
# the recent improvement this report exists to show.
#
# Cost/legs are not a second calculator: `fold_completed` above already
# derives them, per issue, via `_completed_spend` -> `usage_rollup.rollup`
# (lifetime spend, not windowed — see that function's own comment for why).
# This fold reuses `fold_completed`'s own ROWS — fetched over a window
# widened backward far enough to give the *earliest* reported bucket the
# same trailing-window WIDTH every other bucket gets — rather than
# re-deriving anything.

TREND_RANGE_CHOICES = ("1d", "3d", "7d", "1m")

#: range -> (bucket_seconds, point_count). Fixed point counts (~24-30 per
#: range, per #2826) keep the x-axis readable at any pane width and keep a
#: client from having to resample.
_TREND_RANGES: dict[str, tuple[float, int]] = {
    "1d": (3600.0, 24),  # hourly
    "3d": (3 * 3600.0, 24),  # 3-hourly
    "7d": (6 * 3600.0, 28),  # 6-hourly
    "1m": (86400.0, 30),  # daily
}

#: What each range's bucket width is called in a note — kept as a table
#: rather than derived from the seconds so the wording never has to handle
#: an odd fraction of an hour.
_TREND_RANGE_BUCKET_LABEL: dict[str, str] = {
    "1d": "hourly",
    "3d": "3-hourly",
    "7d": "6-hourly",
    "1m": "daily",
}

#: Width of the trailing window `cost_per_issue`/`legs_per_issue` average
#: over, in BUCKETS rather than a fixed duration — a fixed duration would
#: mean a different number of buckets contribute at every range, which is
#: not what "~5 buckets" (#2826) means. 5 is wide enough that most windows
#: contain at least one merge even at `1d`'s hourly granularity, without
#: being so wide it smears away the recent-improvement signal the report
#: exists to show.
TREND_TRAILING_BUCKETS = 5

TREND_COLUMNS = ["bucket_start", "merged", "cost_per_issue", "legs_per_issue"]

# One entry per TREND_COLUMNS entry, same order (#1760). `cost_per_issue`
# reuses the `money` kind `usage`/`completed` already declare;
# `legs_per_issue` is a per-bucket MEAN, not a count, so it is `float`
# rather than their `int` `legs` — an open-vocabulary `kind` (same rule
# every other one here follows), so a client that predates it falls back to
# plain stringification, which still reads fine for a number.
TREND_COLUMN_META = [
    ColumnMeta(id="bucket_start", label="Bucket", kind="timestamp"),
    ColumnMeta(id="merged", label="Merged", kind="int", align="right", weight=0.6),
    ColumnMeta(id="cost_per_issue", label="$/Issue", kind="money", align="right"),
    ColumnMeta(
        id="legs_per_issue", label="Legs/Issue", kind="float", align="right", weight=0.8
    ),
]


def resolve_trend_range(value: str) -> tuple[float, int]:
    """``(bucket_seconds, point_count)`` for a ``range`` preset.  Raises
    :class:`ReportError` on an unknown value."""
    try:
        return _TREND_RANGES[value]
    except KeyError:
        raise ReportError(
            f"invalid value for 'range': {value!r} — "
            f"allowed values: {', '.join(TREND_RANGE_CHOICES)}"
        ) from None


def fold_trend(
    issues: Iterable[Mapping[str, Any]],
    assignments: Iterable[Mapping[str, Any]],
    merge_queue: Iterable[Mapping[str, Any]],
    window_end: float,
    *,
    range_: str = "7d",
    repo: str = "",
    generated_at: float | None = None,
    pricing: Any = None,
    extra_notes: Sequence[str] = (),
    cost_basis: str = DEFAULT_COST_BASIS,
) -> ReportResult:
    """Bucket MERGED issues (see the #2826 section comment above for the
    exact definition) into fixed-width buckets ending at ``window_end``, one
    row per bucket.

    **Pure** — no DB, no daemon, no clock beyond the explicit ``window_end``
    (mirrors :func:`fold_completed`). Reuses :func:`fold_completed`'s own
    fold over the SAME ``issues``/``assignments``/``merge_queue`` inputs,
    fetched over a window widened backward by the trailing lookback, rather
    than re-deriving which issues are "done" or what they cost.
    ``generated_at`` defaults to ``window_end``, same convention as every
    other fold here.

    ``range_`` (not ``range``) — the report's own parameter IS named
    ``range``, but shadowing the builtin in a function that needs to call
    ``range()`` in the bucket loop below is a trap, not a style nit; see
    :func:`run_trend`, which owns the ``range`` name at the wire boundary.

    *cost_basis* (#3471) is passed straight through to the ``fold_completed``
    call below, so the SAME standard coverage note (over the exact
    merged-issue legs this fold buckets, across the widened trailing window)
    rides along in ``completed.notes`` and ends up in ``trend``'s own
    ``notes`` with no separate computation — one question ("what did these
    legs cost, and how completely do we know it"), one function answering
    it, reused rather than re-derived (#2096).
    """
    bucket_seconds, point_count = resolve_trend_range(range_)
    window_end = float(window_end)
    generated_at = window_end if generated_at is None else float(generated_at)
    window_start = window_end - bucket_seconds * point_count
    # Widen the fetch so the FIRST reported bucket's trailing window is the
    # same width as every other bucket's — without this, bucket 0's
    # "trailing window" would silently mean "everything before it", i.e. a
    # narrower lookback than the rest of the series gets.
    fetch_start = window_start - bucket_seconds * (TREND_TRAILING_BUCKETS - 1)

    completed = fold_completed(
        issues,
        assignments,
        merge_queue,
        (fetch_start, window_end),
        repo=repo,
        generated_at=generated_at,
        pricing=pricing,
        cost_basis=cost_basis,
    )

    bucket_starts = _period_bounds(window_start, window_end, bucket_seconds)
    # bucket index -> [(cost_total, legs), ...] for issues merged in it.
    # Indices below 0 are merges in the trailing lookback ONLY, ahead of the
    # first reported bucket — they feed that bucket's trailing mean without
    # ever being reported as a (nonexistent) bucket of their own. `_period_bounds`
    # / `_period_index` (used by `queue-outcomes`) assume a single in-range
    # index, so the assignment is inlined here rather than reused.
    per_bucket: dict[int, list[tuple[float, float]]] = {}
    for row in completed.rows:
        ended = row.get("ended_at")
        if ended is None:
            continue
        idx = int((float(ended) - window_start) // bucket_seconds)
        idx = min(idx, point_count - 1)
        per_bucket.setdefault(idx, []).append(
            (float(row.get("cost_total") or 0.0), float(row.get("legs") or 0))
        )

    rows: list[dict[str, Any]] = []
    empty_trailing = 0
    for i, start in enumerate(bucket_starts):
        merged_here = per_bucket.get(i, ())
        trailing: list[tuple[float, float]] = []
        for j in range(i - TREND_TRAILING_BUCKETS + 1, i + 1):
            trailing.extend(per_bucket.get(j, ()))
        if trailing:
            cost_per_issue = round(
                sum(c for c, _ in trailing) / len(trailing), _USAGE_COST_PLACES
            )
            legs_per_issue = round(sum(legs for _, legs in trailing) / len(trailing), 2)
        else:
            cost_per_issue = None
            legs_per_issue = None
            empty_trailing += 1
        rows.append(
            {
                "bucket_start": start,
                "merged": len(merged_here),
                "cost_per_issue": cost_per_issue,
                "legs_per_issue": legs_per_issue,
            }
        )

    total_merged = sum(r["merged"] for r in rows)
    bucket_label = _TREND_RANGE_BUCKET_LABEL[range_]

    notes: list[str] = list(extra_notes) + list(completed.notes)
    notes.append(
        f"{total_merged} issue(s) merged across {point_count} {bucket_label} "
        "buckets. `cost_per_issue`/`legs_per_issue` are a TRAILING mean over "
        f"the {TREND_TRAILING_BUCKETS} most recent buckets (this one plus "
        f"the previous {TREND_TRAILING_BUCKETS - 1}), not a per-bucket mean "
        "— a bucket with zero merges has no defined mean cost of its own."
    )
    if empty_trailing:
        notes.append(
            f"{empty_trailing} of {point_count} bucket(s) show `null` for "
            "cost_per_issue/legs_per_issue — even their trailing window saw "
            "no merge at all. That is a real gap, not a zero cost; render it "
            "as one rather than a dip to $0."
        )
    if range_ in ("1d", "3d"):
        notes.append(
            f"`{range_}` buckets are small (often a handful of merges each) "
            "— expect a noisy line, not a smooth one. `7d`/`1m` are where a "
            "real throughput-up/cost-down trend is actually testable."
        )

    return ReportResult(
        report_id="trend",
        generated_at=generated_at,
        window=(window_start, window_end),
        columns=list(TREND_COLUMNS),
        column_meta=_stamp_cost_basis(
            TREND_COLUMN_META, cost_basis, frozenset({"cost_per_issue"})
        ),
        rows=rows,
        notes=notes,
    )


def run_trend(
    *,
    range: str = "7d",
    until: str = "",
    repo: str = "",
    now: float | None = None,
    source: Callable[[], tuple[
        Sequence[Mapping[str, Any]],
        Sequence[Mapping[str, Any]],
        Sequence[Mapping[str, Any]],
    ]] | None = None,
    pricing: Any = None,
    cost_basis: str | None = None,
) -> ReportResult:
    """Read the board and fold it.  ``now``/``source``/``pricing``/
    ``cost_basis`` are test seams (mirrors :func:`run_completed`); the
    report's own parameters are ``range``/``until``/``repo``."""
    generated_at = time.time() if now is None else float(now)
    window_end = parse_timestamp(until) if until else generated_at
    # Same source as `completed` — the merged-issue fold this report buckets
    # is exactly `fold_completed`'s, over the same three tables.
    source_fn = _default_completed_source if source is None else source
    issues, assignments, merge_queue = source_fn()

    # Same seam, same reason as `run_completed`/`run_usage`: the estimated
    # half of `cost_per_issue` has to be priced off the fleet's OWN
    # `pricing:` block, and a config that could not be loaded says so in a
    # note instead of silently falling back (#1763). #3471 extends this to
    # the cost basis stamped on `cost_per_issue`.
    extra_notes: list[str] = []
    if pricing is None or cost_basis is None:
        loaded_pricing, loaded_basis, extra_notes = _load_pricing()
        if pricing is None:
            pricing = loaded_pricing
        if cost_basis is None:
            cost_basis = loaded_basis

    return fold_trend(
        issues,
        assignments,
        merge_queue,
        window_end,
        range_=range,
        repo=repo,
        generated_at=generated_at,
        pricing=pricing,
        extra_notes=extra_notes,
        cost_basis=cost_basis,
    )


# ── issue-cost: per-issue burn, full history (#3470) ────────────────────────
#
# One row per issue that has EVER had a leg dispatched against it, spanning
# `assignments` + `assignments_archive` — `coord housekeeping` MOVES (never
# deletes) a terminal assignment older than the retention window into the
# archive table, and this report's whole point is "what did this issue cost,
# ever", so a read of `assignments` alone would silently under-report any
# issue whose early legs have aged out. `since`/`until` narrow which ISSUES
# are rows (by their end time, same rule `completed` uses), never what a
# shown issue's own numbers cover — an issue's cost/time figures are always
# its full lifetime, exactly like `completed`'s spend columns (#2472).
#
# Beyond `completed`'s legs/tokens/whole-life cost, each row adds:
#   * wall-clock (first dispatch → merge/close) vs agent time (sum of leg
#     `finished_at - dispatched_at`) — two different questions ("how long did
#     a human wait" vs "how much of that was actually spent computing"),
#     answered separately rather than conflated into one duration.
#   * legs/cost BY STAGE (`work` / `test` / `review` / `fix-rounds`) and the
#     model mix — where the money went, not just how much.
#   * cost-capture COVERAGE (#3158's `cost_capture_state` tri-state) — legs
#     captured / estimated / unmeasured, so a partial number is never shown
#     as a whole one.
#
# Reuses `usage_rollup.rollup(group_by="issue")` for the per-issue leg
# aggregation — the SAME aggregator `completed`/`usage` call, not a second
# cost calculator (#2096's "one question, one answer") — and `_merged_at_by_
# issue` for "is this issue merged, and when", the same function `completed`
# uses, so the two reports can never silently disagree on what "merged"
# means.

ISSUE_COST_SINCE_CHOICES = ("24h", "7d", "30d", "90d", "all")
ISSUE_COST_STATUS_CHOICES = ("merged", "closed", "all")

ISSUE_COST_COLUMNS = [
    "repo",
    "issue",
    "title",
    "status",
    "started_at",
    "ended_at",
    "wall_clock_secs",
    "agent_time_secs",
    "legs",
    "cost_total",
    "coverage_pct",
]

# One entry per ISSUE_COST_COLUMNS entry, same order (#1760).
ISSUE_COST_COLUMN_META = [
    ColumnMeta(id="repo", label="Repo", kind="text"),
    ColumnMeta(id="issue", label="Issue", kind="int", align="right"),
    ColumnMeta(id="title", label="Title", kind="text", weight=3.0),
    ColumnMeta(id="status", label="Status", kind="enum"),
    ColumnMeta(id="started_at", label="Started", kind="timestamp"),
    ColumnMeta(id="ended_at", label="Ended", kind="timestamp"),
    ColumnMeta(id="wall_clock_secs", label="Wall Clock", kind="duration", align="right"),
    ColumnMeta(id="agent_time_secs", label="Agent Time", kind="duration", align="right"),
    ColumnMeta(id="legs", label="Legs", kind="int", align="right", weight=0.6),
    ColumnMeta(id="cost_total", label="Total $", kind="money", align="right"),
    # `kind` is an open vocabulary (see ColumnMeta's own docstring) — a
    # client that meets "percent" before it knows the word falls back to
    # plain stringification per the documented compatibility rule, and still
    # shows the number.
    ColumnMeta(id="coverage_pct", label="Coverage %", kind="percent", align="right"),
]

#: Stage vocabulary #3470 asks for, plus `other` so a `conflict-fix` /
#: `audit` / `chat` / `plan` / etc. leg is still counted in the issue's
#: total rather than silently dropped from every stage bucket.
_ISSUE_COST_STAGES = ("work", "fix-rounds", "test", "review", "other")


def _issue_cost_stage_for_leg(leg_type: str, *, is_fix_round: bool) -> str:
    """Bucket ONE leg's raw ``type`` into the four-stage vocabulary #3470
    asks for.

    ``is_fix_round`` is the caller's own call, made with the SAME rule
    ``issue-activity``'s ``fix_iterations`` already uses (imported
    ``WORK_LIKE_TYPES``, never a local synonym — see ``_WORK_LIKE_TYPES``
    above): the first work-like dispatch for the issue is ``work``, every
    later one is a review-driven re-dispatch, i.e. ``fix-rounds``.
    """
    if leg_type == "smoke":
        return "test"
    if leg_type == "review":
        return "review"
    if leg_type in _WORK_LIKE_TYPES:
        return "fix-rounds" if is_fix_round else "work"
    return "other"


def _leg_capture_bucket(row: Mapping[str, Any], pricing: Any) -> str:
    """Classify ONE leg's cost-capture coverage into ``captured`` /
    ``estimated`` / ``unmeasured`` (#3158's tri-state; #3470's ``issue-cost``
    coverage column; #3471's standard coverage note shared by all four
    cost-bearing reports — ``usage``, ``completed``, ``trend``,
    ``issue-cost``).  One classifier, called from everywhere a leg's
    coverage is asked about, per this repo's own #2096 "one question, one
    answer" rule — `issue-cost`'s per-row ``coverage_pct`` and every
    report's #3471 note both resolve a leg's bucket here, never a second
    reimplementation that could silently disagree with this one.

    ``cost_capture_state`` is authoritative when set — ``"captured"``
    (written alongside a real ``cost_usd`` by
    ``coord.state.update_assignment_cost``) or ``"unmeasured"`` (written by
    ``coord.state.mark_cost_unmeasured`` when a full re-parse of the log
    conclusively found no cost at all). A row predating that column, or one
    nobody has (re-)examined yet, falls through to
    :func:`~coord.usage_rollup.leg_cost`: a real captured ``cost_usd`` is
    still ``captured``, a priced token estimate is ``estimated``, and
    anything left — a genuinely unknown-model leg, an open leg with no
    tokens yet, or a leg nobody has looked at — is ``unmeasured``: it
    contributes $0 to ``cost_total`` with nothing on the wire admitting
    that, which is exactly the #1763 trap this column exists to surface.
    """
    from coord.usage_rollup import leg_cost  # noqa: PLC0415

    state = row.get("cost_capture_state")
    if state == "captured":
        return "captured"
    if state == "unmeasured":
        return "unmeasured"
    captured, est, _unknown_model = leg_cost(dict(row), pricing)
    if captured:
        return "captured"
    if est:
        return "estimated"
    return "unmeasured"


def _capture_coverage_note(
    leg_rows: Sequence[Mapping[str, Any]], pricing: Any, cost_basis: str
) -> str | None:
    """The standard #3471 coverage line every cost-bearing report appends to
    its own ``notes``: how many of the legs behind its dollar figure are
    ``captured`` / ``estimated`` / ``unmeasured`` (:func:`_leg_capture_bucket`
    — the SAME classifier ``issue-cost``'s own ``coverage_pct`` column uses,
    per #2096's "one question, one answer"), and the SHARE of the shown
    dollar total each bucket represents — not just a leg count, since 3.8k
    of 14.1k all-time legs having no captured cost (the number this issue
    opens with) says little about whether that 27% is 27% of the MONEY too.

    Returns ``None`` when *leg_rows* is empty — nothing to report coverage
    over; callers already have their own "no usage/no issues" note for that
    case and this would just be a second, redundant way of saying it.

    *pricing* left at ``None`` resolves to the built-in
    :class:`~coord.config.PricingConfig` defaults — same fallback
    :func:`~coord.usage_rollup.rollup` itself applies, so a caller that
    passes ``None`` through (a unit test that never loaded a config) gets
    the identical rates its own `cost_total` was already priced with,
    rather than a crash on ``None.rates_for``.
    """
    from coord.config import PricingConfig  # noqa: PLC0415
    from coord.usage_rollup import leg_cost  # noqa: PLC0415

    resolved_pricing = PricingConfig() if pricing is None else pricing

    captured_legs = estimated_legs = unmeasured_legs = 0
    captured_cost = 0.0
    estimated_cost = 0.0
    for row in leg_rows:
        bucket = _leg_capture_bucket(row, resolved_pricing)
        captured, est, _unknown = leg_cost(dict(row), resolved_pricing)
        if bucket == "captured":
            captured_legs += 1
        elif bucket == "estimated":
            estimated_legs += 1
        else:
            unmeasured_legs += 1
        captured_cost += captured
        estimated_cost += est

    total_legs = captured_legs + estimated_legs + unmeasured_legs
    if total_legs == 0:
        return None

    total_cost = captured_cost + estimated_cost
    captured_share = (captured_cost / total_cost * 100.0) if total_cost else 0.0
    estimated_share = (estimated_cost / total_cost * 100.0) if total_cost else 0.0
    if cost_basis == "billed":
        # #3471 review: the "billed" basis asserts `cost_usd` IS real money
        # charged (ReportingConfig's own docstring) — the note must not then
        # turn around and deny that in the same breath. Only the
        # "api_equivalent" (default) basis gets the list-price-not-billed
        # caveat; "billed" gets its own, non-contradictory sentence.
        basis_sentence = (
            f"Cost basis: `{cost_basis}` (see column_meta `basis`) — "
            "`cost_usd` is asserted to be real money billed to the fleet."
        )
    else:
        basis_sentence = (
            f"Cost basis: `{cost_basis}` (see column_meta `basis`) — "
            "`cost_usd` is what `claude -p` reports, an API-list-price "
            "equivalent, not necessarily money billed."
        )
    return (
        f"{basis_sentence} Coverage: "
        f"{captured_legs} leg(s) captured ({captured_share:.1f}% of the $ "
        f"shown), {estimated_legs} estimated ({estimated_share:.1f}%), "
        f"{unmeasured_legs} unmeasured (contributes $0, 0% of the $ shown) "
        f"of {total_legs} leg(s) total."
    )


#: What a row gets when nothing was ever dispatched against its issue — a
#: real zero/`None`, not a missing key (same convention `_COMPLETED_NO_LEGS`
#: uses).
_ISSUE_COST_NO_LEGS: dict[str, Any] = {
    "agent_time_secs": 0.0,
    "cost_total": 0.0,
    "cost_captured": 0.0,
    "cost_est": 0.0,
    "open_legs": 0,
    "unknown_model_legs": 0,
}


def fold_issue_cost(
    issues: Iterable[Mapping[str, Any]],
    assignments: Iterable[Mapping[str, Any]],
    merge_queue: Iterable[Mapping[str, Any]],
    window: tuple[float, float],
    *,
    repo: str = "",
    status: str = "merged",
    generated_at: float | None = None,
    pricing: Any = None,
    extra_notes: Sequence[str] = (),
    cost_basis: str = DEFAULT_COST_BASIS,
) -> ReportResult:
    """Fold full-history board rows into one row per issue's whole-life cost.

    Pure — same posture as :func:`fold_completed`: every input is a plain
    sequence of mappings, no DB, no clock beyond the explicit
    ``generated_at``/``now`` seam.

    *cost_basis* (#3471) is stamped onto ``cost_total``'s ``ColumnMeta`` and
    named in the standard coverage note, computed here from the SAME
    per-leg ``captured_legs``/``estimated_legs``/``unmeasured_legs`` tally
    this fold already accumulates for ``coverage_pct`` — see
    :func:`_leg_capture_bucket` / :func:`_capture_coverage_note`.

    ``status`` (default ``"merged"``) narrows which issues get a row:
    ``"merged"`` only issues `_merged_at_by_issue` confirms landed,
    ``"closed"`` adds issues closed by hand with no `merge_queue` row at
    all, ``"all"`` additionally includes issues still open/in-flight — for
    those, ``ended_at``/``wall_clock_secs`` come back ``None`` rather than a
    guessed "now", since the issue has not finished.

    ``since``/``until`` (resolved to ``window`` by :func:`run_issue_cost`)
    filter on the same ENDED value ``completed`` filters on; an in-flight
    row (``status="all"``, no end yet) is never excluded by the window,
    since it has no end timestamp to compare.
    """
    from coord.config import PricingConfig  # noqa: PLC0415
    from coord.usage_rollup import (  # noqa: PLC0415
        IssueKey,
        TimeWindow,
        leg_cost,
        normalize_model,
        rollup,
    )

    if status not in ISSUE_COST_STATUS_CHOICES:
        raise ReportError(
            f"invalid value for 'status': {status!r} — allowed values: "
            f"{', '.join(ISSUE_COST_STATUS_CHOICES)}"
        )

    start, end = window
    generated_at = time.time() if generated_at is None else float(generated_at)
    repo_filter = (repo or "").strip()
    resolved_pricing = PricingConfig() if pricing is None else pricing

    issue_rows = list(issues)
    assignment_rows = list(assignments)
    merge_rows = list(merge_queue)

    merged_at = _merged_at_by_issue(merge_rows)

    closed_by_key: dict[tuple[str, int], bool] = {}
    title_by_key: dict[tuple[str, int], str | None] = {}
    for issue in issue_rows:
        name = str(issue.get("repo_name") or "")
        number = issue.get("number")
        if not name or number is None:
            continue
        try:
            key = (name, int(number))
        except (TypeError, ValueError):
            continue
        closed_by_key[key] = str(issue.get("state") or "open") == "closed"
        title_by_key[key] = str(issue.get("title") or "") or None

    # THE WINDOW IS UNBOUNDED for the rollup itself — see the module comment
    # above: `since`/`until` choose which issues become ROWS, never what a
    # shown issue's own cost/time figures cover (#2472's rule, reused
    # verbatim from `_completed_spend`).
    result = rollup(
        [dict(a) for a in assignment_rows],
        group_by="issue",
        window=TimeWindow(),
        pricing=resolved_pricing,
    )

    # Every key worth a row: has legs, OR is known to the `issues` table
    # (closed with zero legs is a real, valid zero-cost row — same rule
    # `fold_completed` applies), OR merged. Union, not intersection, so no
    # source can silently hide an issue the others know about.
    keys: set[tuple[str, int]] = {
        (str(k.repo_name), int(k.issue_number))
        for k in result.groups
        if isinstance(k, IssueKey) and k.repo_name
    }
    keys |= set(closed_by_key)
    keys |= set(merged_at)

    rows: list[dict[str, Any]] = []
    # #3471: every leg behind a SHOWN row, flattened — fed to
    # `_capture_coverage_note` below for the standard coverage line, over
    # exactly the legs whose cost this report's rows actually display.
    shown_legs: list[dict] = []
    no_end_time = 0
    for key in keys:
        name, number = key
        if repo_filter and name != repo_filter:
            continue

        is_closed = closed_by_key.get(key, False)
        is_merged = key in merged_at
        if status == "merged" and not is_merged:
            continue
        if status == "closed" and not (is_merged or is_closed):
            continue
        # status == "all": every key reaches here, including still-open ones.

        group = result.groups.get(IssueKey(repo_name=name, issue_number=number))
        leg_rows = list(group.leg_rows) if group is not None else []
        leg_rows.sort(
            key=lambda r: (r.get("dispatched_at") is None, r.get("dispatched_at") or 0.0)
        )

        started_at = next(
            (
                float(r["dispatched_at"])
                for r in leg_rows
                if r.get("dispatched_at") is not None
            ),
            None,
        )
        finish_times = [
            float(r["finished_at"]) for r in leg_rows if r.get("finished_at") is not None
        ]
        ended_at = merged_at.get(key)
        if ended_at is None and finish_times:
            ended_at = max(finish_times)

        if ended_at is None:
            if status != "all":
                # No END timestamp anywhere and this row is supposed to have
                # finished — cannot be placed in any time range (same call
                # `fold_completed` makes), so it's dropped and counted below.
                no_end_time += 1
                continue
            # status == "all": a genuinely in-flight issue. Shown with
            # ended_at=None / wall_clock_secs=None rather than a guessed
            # "now" — never excluded by the window, since it has no end to
            # compare against it.
        elif ended_at < start or ended_at > end:
            continue

        wall_clock_secs = (
            None
            if started_at is None or ended_at is None
            else max(0.0, ended_at - started_at)
        )
        shown_legs.extend(leg_rows)

        legs_by_stage: dict[str, int] = {s: 0 for s in _ISSUE_COST_STAGES}
        cost_by_stage: dict[str, float] = {s: 0.0 for s in _ISSUE_COST_STAGES}
        models: dict[str, dict[str, float]] = {}
        captured_legs = estimated_legs = unmeasured_legs = 0
        seen_work = False
        for leg in leg_rows:
            leg_type = str(leg.get("type") or "work")
            is_fix_round = False
            if leg_type in _WORK_LIKE_TYPES:
                is_fix_round = seen_work
                seen_work = True
            stage = _issue_cost_stage_for_leg(leg_type, is_fix_round=is_fix_round)

            captured, est, _unknown = leg_cost(dict(leg), resolved_pricing)
            leg_total = captured + est
            legs_by_stage[stage] += 1
            cost_by_stage[stage] += leg_total

            model = normalize_model(leg.get("model"))
            model_bucket = models.setdefault(model, {"legs": 0, "cost_total": 0.0})
            model_bucket["legs"] += 1
            model_bucket["cost_total"] += leg_total

            capture_bucket = _leg_capture_bucket(leg, resolved_pricing)
            if capture_bucket == "captured":
                captured_legs += 1
            elif capture_bucket == "estimated":
                estimated_legs += 1
            else:
                unmeasured_legs += 1

        total_legs = len(leg_rows)
        coverage_pct = (
            None
            if total_legs == 0
            else round((captured_legs + estimated_legs) / total_legs * 100.0, 1)
        )
        row_status = "merged" if is_merged else ("closed" if is_closed else "open")

        base = dict(_ISSUE_COST_NO_LEGS) if group is None else {
            "agent_time_secs": round(float(group.duration_secs), 3),
            "cost_total": round(float(group.cost_total), _USAGE_COST_PLACES),
            "cost_captured": round(float(group.cost_captured), _USAGE_COST_PLACES),
            "cost_est": round(float(group.cost_est), _USAGE_COST_PLACES),
            "open_legs": int(group.open_legs),
            "unknown_model_legs": int(group.unknown_model_legs),
        }

        rows.append(
            {
                "repo": name,
                "issue": number,
                "title": title_by_key.get(key),
                "status": row_status,
                "started_at": started_at,
                "ended_at": ended_at,
                "wall_clock_secs": wall_clock_secs,
                "legs": total_legs,
                "coverage_pct": coverage_pct,
                "captured_legs": captured_legs,
                "estimated_legs": estimated_legs,
                "unmeasured_legs": unmeasured_legs,
                "legs_by_stage": legs_by_stage,
                "cost_by_stage": {
                    s: round(c, _USAGE_COST_PLACES) for s, c in cost_by_stage.items()
                },
                "models": [
                    {
                        "model": m,
                        "legs": int(v["legs"]),
                        "cost_total": round(v["cost_total"], _USAGE_COST_PLACES),
                    }
                    for m, v in sorted(
                        models.items(), key=lambda kv: -kv[1]["cost_total"]
                    )
                ],
                **base,
            }
        )

    # Newest-ended first, with in-flight rows (status="all", ended_at=None)
    # last, and `(repo, issue)` as a total secondary key — same tie-break
    # discipline `fold_completed` uses (#2405).
    rows.sort(
        key=lambda r: (
            r["ended_at"] is None,
            -(r["ended_at"] or 0.0),
            r["repo"],
            r["issue"],
        )
    )

    notes: list[str] = list(extra_notes)
    if no_end_time:
        notes.append(
            f"{no_end_time} issue(s) matching status={status!r} have no end "
            "timestamp (no merged merge_queue row and no assignment "
            "finished_at) and are not shown — there is no time range that "
            "could contain them. Try status=all to see them anyway."
        )
    if repo_filter and not any(
        str(i.get("repo_name") or "") == repo_filter for i in issue_rows
    ):
        notes.append(
            f"No issue in this board belongs to repo {repo_filter!r} — check "
            "the coord-local repo name (the one in coordinator.yml), not the "
            "GitHub slug."
        )
    unpriced = sorted(
        f"{r['repo']}#{r['issue']}" for r in rows if r.get("unknown_model_legs")
    )
    if unpriced:
        shown = ", ".join(unpriced[:5])
        more = f" (and {len(unpriced) - 5} more)" if len(unpriced) > 5 else ""
        notes.append(
            f"{len(unpriced)} issue(s) ran leg(s) on a model with no entry in "
            f"the loaded `pricing:` config — {shown}{more}. Their tokens are "
            "counted but that spend is NOT in `cost_total` (never silently "
            "priced at $0), so those rows read LOW."
        )
    # #3158/#1763: a coverage_pct < 100% means part of `cost_total` is a
    # confirmed-incomplete picture, not just an estimate — say so per issue
    # (capped, like the unpriced note above) rather than let a partial number
    # pass for a whole one.
    partial_coverage = sorted(
        (
            f"{r['repo']}#{r['issue']} ({r['coverage_pct']}%, "
            f"{r['unmeasured_legs']} unmeasured leg(s))"
            for r in rows
            if r.get("coverage_pct") is not None and r["coverage_pct"] < 100.0
        )
    )
    if partial_coverage:
        shown = "; ".join(partial_coverage[:5])
        more = (
            f" (and {len(partial_coverage) - 5} more)"
            if len(partial_coverage) > 5
            else ""
        )
        notes.append(
            f"{len(partial_coverage)} issue(s) have cost-capture coverage "
            f"below 100% — {shown}{more}. `cost_total` for those rows is a "
            "lower bound, not the whole story: some leg(s) contributed "
            "neither a captured nor an estimated cost."
        )
    # #3471: the standard coverage line, shared verbatim with
    # `usage`/`completed`/`trend` — over `shown_legs`, the exact legs behind
    # the `cost_total` these rows display, so its dollar-share arithmetic is
    # never asked to agree with `partial_coverage`'s per-issue leg counts
    # above by coincidence; both read `_leg_capture_bucket`.
    coverage_note = _capture_coverage_note(shown_legs, resolved_pricing, cost_basis)
    if coverage_note:
        notes.append(coverage_note)

    totals: dict[str, Any] | None = None
    if rows:
        total_legs_sum = sum(r["legs"] for r in rows)
        total_captured = sum(r["captured_legs"] for r in rows)
        total_estimated = sum(r["estimated_legs"] for r in rows)
        totals = {
            "legs": total_legs_sum,
            "cost_total": round(sum(r["cost_total"] for r in rows), _USAGE_COST_PLACES),
            "agent_time_secs": round(sum(r["agent_time_secs"] for r in rows), 3),
            # `wall_clock_secs` is deliberately absent from `totals`: issues
            # run concurrently, so summing their wall-clock spans would not
            # answer any real question (unlike `agent_time_secs`, which is
            # additive compute regardless of overlap).
            "coverage_pct": (
                round((total_captured + total_estimated) / total_legs_sum * 100.0, 1)
                if total_legs_sum
                else None
            ),
        }

    return ReportResult(
        report_id="issue-cost",
        generated_at=generated_at,
        window=(start, end),
        columns=list(ISSUE_COST_COLUMNS),
        column_meta=_stamp_cost_basis(
            ISSUE_COST_COLUMN_META, cost_basis, frozenset({"cost_total"})
        ),
        rows=rows,
        notes=notes,
        totals=totals,
        # "Cost vs wall-clock" (#3470) — one point per row, x=wall_clock_secs,
        # y=cost_total. `scatter` is not yet in `CHART_KINDS` (today's known
        # set is bar/line/sparkline); per the documented compatibility rule
        # above `ChartSpec`, a client that doesn't know the word renders the
        # table and ignores the chart rather than failing — never a hole
        # where the chart would have gone. The table itself already answers
        # "cost-per-issue distribution" (sorted rows), so the chart is spent
        # on the question the table can't show: relationship, not ranking.
        chart=(
            None
            if not rows
            else ChartSpec(
                kind="scatter",
                series=(ChartSeries(label="Cost $", column="cost_total"),),
                x="wall_clock_secs",
                title="Cost vs wall-clock",
                y_label="Cost $",
            )
        ),
    )


def _default_issue_cost_source() -> tuple[list[dict], list[dict], list[dict]]:
    """``(issues, assignments, merge_queue)`` for :func:`fold_issue_cost`'s
    FULL-HISTORY fold.

    Assignments span BOTH ``assignments`` and ``assignments_archive``
    (#3470) — ``coord housekeeping`` MOVES (never deletes) a terminal
    assignment older than ``COORD_ARCHIVE_RETENTION_DAYS`` out of the live
    table, so an issue whose early legs have aged into the archive would
    otherwise silently lose part of its cost, exactly the gap #3313 already
    closed for ``coord usage``. Mirrors :func:`coord.usage._local_usage_rows`
    — same rollback-and-continue on a missing archive table (#2983) — and
    reuses ``board_schema.decode_row`` under the ``"assignments"`` key so an
    archived row gets the identical slim projection a live one does (no
    ~8 MB ``briefing`` column on the wire, #1849).

    ``issues``/``merge_queue`` mirror :func:`_default_completed_source`'s own
    plain, single-table reads — housekeeping never archives either of those.
    """
    try:
        from coord import sql  # noqa: PLC0415
        from coord.board_schema import decode_row  # noqa: PLC0415
        from coord.db import get_connection, rollback_after_driver_error  # noqa: PLC0415

        conn = get_connection()
        issues = [
            dict(r)
            for r in sql.execute(
                conn, "SELECT repo_name, number, title, state FROM issues"
            ).fetchall()
        ]
        assignments: list[dict] = []
        for table in ("assignments", "assignments_archive"):
            try:
                result = sql.execute(
                    conn, f"SELECT * FROM {table}"  # noqa: S608 — literal table name
                ).fetchall()
            except sql.driver_errors() as exc:
                rollback_after_driver_error(conn, exc)
                continue  # assignments_archive may not exist yet (housekeeping never ran)
            assignments.extend(decode_row("assignments", r) for r in result)
        merge_queue = [
            dict(r)
            for r in sql.execute(
                conn,
                "SELECT repo_name, issue_number, state, last_attempt FROM merge_queue",
            ).fetchall()
        ]
    except Exception:  # noqa: BLE001 — an unreadable board is an empty report
        return [], [], []
    return issues, assignments, merge_queue


def run_issue_cost(
    *,
    since: str = "30d",
    until: str = "",
    repo: str = "",
    status: str = "merged",
    now: float | None = None,
    source: Callable[[], tuple[
        Sequence[Mapping[str, Any]],
        Sequence[Mapping[str, Any]],
        Sequence[Mapping[str, Any]],
    ]] | None = None,
    pricing: Any = None,
    cost_basis: str | None = None,
) -> ReportResult:
    """Read the board and fold it.  ``now``/``source``/``pricing``/
    ``cost_basis`` are test seams (mirrors :func:`run_completed`); the
    report's own parameters are ``since``/``until``/``repo``/``status``.
    ``since="all"`` means no lower bound at all — the whole history."""
    generated_at = time.time() if now is None else float(now)
    end = parse_timestamp(until) if until else generated_at
    start = 0.0 if since == "all" else end - parse_duration(since)
    source_fn = _default_issue_cost_source if source is None else source
    issues, assignments, merge_queue = source_fn()

    # Same seam, same reason as `run_completed`/`run_usage`: the estimated
    # half of `cost_total` has to be priced off the fleet's OWN `pricing:`
    # block, and a config that could not be loaded says so in a note instead
    # of silently falling back (#1763). #3471 extends this to the cost basis
    # stamped on `cost_total`.
    extra_notes: list[str] = []
    if pricing is None or cost_basis is None:
        loaded_pricing, loaded_basis, extra_notes = _load_pricing()
        if pricing is None:
            pricing = loaded_pricing
        if cost_basis is None:
            cost_basis = loaded_basis

    return fold_issue_cost(
        issues,
        assignments,
        merge_queue,
        (start, end),
        repo=repo,
        status=status,
        generated_at=generated_at,
        pricing=pricing,
        extra_notes=extra_notes,
        cost_basis=cost_basis,
    )


def _validate_issue_cost_since(value: str) -> None:
    if value in ISSUE_COST_SINCE_CHOICES:
        return
    try:
        parse_duration(value)
    except ReportError as exc:
        raise ReportError(
            f"invalid value for 'since': {value!r} — allowed values: "
            f"{', '.join(ISSUE_COST_SINCE_CHOICES)}, or any duration like "
            "'13h' (units: s, m, h, d, w)"
        ) from exc


def _validate_issue_cost_status(value: str) -> None:
    if value not in ISSUE_COST_STATUS_CHOICES:
        raise ReportError(
            f"invalid value for 'status': {value!r} — allowed values: "
            f"{', '.join(ISSUE_COST_STATUS_CHOICES)}"
        )


# ── scorecard: is the fleet meeting its own goal? (#3953) ──────────────────
#
# Milestone 83's overseer epic, step 1: the fleet's stated goal is that an
# issue mostly finishes without intervention, in fewer than 3 work rounds,
# for under ~$20. Nothing added that up — this report is pure arithmetic over
# three already-folded sources, never a fourth independent reading of any of
# them (#2096):
#
#   * :func:`fold_completed` — the completed-issue set for the window, and
#     each issue's lifetime `cost_total`. `issues_completed`/`cost_mean`/
#     `cost_median` are read straight off its rows.
#   * :func:`_completed_spend` — the SAME per-issue leg rows `fold_completed`
#     already asked `usage_rollup.rollup` for. `work_rounds_*` counts every
#     leg whose `type` is in :data:`coord.models.CLOSES_ISSUE_TYPES` (today
#     exactly `{"work"}`, which also covers every fix round — a fix leg's
#     own type mirrors the work leg it fixes). Deliberately narrower than
#     `issue-activity`'s own `fix_iterations`, which counts every
#     `WORK_LIKE_TYPES` dispatch event: a `test-author` leg attributed to
#     this key by `for_issue_number` (an oracle-loop milestone's one-off
#     acceptance-authoring leg) is not a work round, so "a work round"
#     does NOT mean quite the same thing in both reports here.
#     `partial_rate_pct` reads the worker's own `ISSUE_RESOLUTION:`
#     self-report (:func:`coord.models.parse_issue_resolution`) off the
#     `work` leg's `completion_summary`, with the SAME merged-row-wins
#     precedence `coord.drive_queue`'s `BoardView` reduction applies for
#     its own `merged_partial`/`STATE_MERGED_PARTIAL` reasoning
#     (:func:`_scorecard_merge_resolution`) — but NOT identical to it:
#     `facts.merged_partial` additionally reads `False` for a `closed`
#     issue regardless of its `merge_resolution` (see that property's own
#     docstring), while this rate has no such exclusion. The two can
#     therefore still read differently for a closed-but-partial issue —
#     intentional, since this report counts the worker's self-report over
#     every completed issue, not just the ones the live board still
#     tracks as merged-and-open.
#   * :func:`fold_issue_activity` — the SAME audit-trail fold, over the SAME
#     window, that report already performs; never a second, independent
#     audit query. `fix_round_ceiling_hits` reads a row's `drive_exit.reason`
#     through :func:`coord.drive_queue.is_review_fix_budget_stop_reason` —
#     the same marker-based predicate `_reconcile_running` itself consults
#     to recognise "this ONE drive session exhausted its own
#     `--max-fix-rounds` budget and stopped" (#2096: not a second, looser
#     regex here). This is deliberately NOT the cross-relaunch, permanent
#     `(#2972)` lifetime ceiling (`is_fix_round_ceiling_reason`) — that one
#     lives only on a LIVE `drive_queue` row's `last_reason`, which a
#     completed issue's row has usually already been removed by the time
#     this report runs, so there is no audit-trail footprint to fold over.
#     `blocked_parked_exits` is every OTHER `outcome == "failed"` row (a
#     driver that exited loudly, but not via the per-session budget
#     give-up already counted above) — a proxy, not a live
#     `STATE_BLOCKED`/`STATE_PARKED` read, named as such in this report's
#     own description. `followups_spawned` matches a completed issue's own
#     title/body against "remainder of #N" / "split from #N" (the phrasing
#     `coord.board_doctor_followthrough` itself files those issues with)
#     among rows the SAME fold already marks `started_before_window=False`
#     — i.e. genuinely new to the audit trail in this window, the best
#     signal available since the local `issues` table carries no GitHub
#     `created_at` to check directly.
#
# `operator_interventions` is the one metric neither fold above carries, so
# it names its OWN two sources explicitly (and only these two — see this
# report's own description, which lists them for a reader who distrusts the
# number): `coord drive-queue log-intervention`'s own per-host block-log
# record (:mod:`coord.block_log`), and the audit trail's own
# `drive_queue_removed` row stamped `operator=True`
# (`coord.state._dequeue_drive_queue_local`). The block log is per-host,
# like `queue-outcomes`'s own source — on a host with no log file at all,
# this metric reads `SCORECARD_NO_DATA`, never a confident `0` assembled
# from the audit-trail half alone.

SCORECARD_COLUMNS = [
    "repo",
    "issues_completed",
    "work_rounds_mean",
    "work_rounds_median",
    "work_rounds_p90",
    "work_rounds_le3_pct",
    "cost_mean",
    "cost_median",
    "partial_rate_pct",
    "followups_spawned",
    "fix_round_ceiling_hits",
    "blocked_parked_exits",
    "operator_interventions",
]

# One entry per SCORECARD_COLUMNS entry, same order (#1760).
SCORECARD_COLUMN_META = [
    ColumnMeta(id="repo", label="Repo", kind="text"),
    ColumnMeta(id="issues_completed", label="Completed", kind="int", align="right"),
    ColumnMeta(
        id="work_rounds_mean", label="Rounds (mean)", kind="float", align="right"
    ),
    ColumnMeta(
        id="work_rounds_median", label="Rounds (median)", kind="float", align="right"
    ),
    ColumnMeta(
        id="work_rounds_p90", label="Rounds (p90)", kind="float", align="right"
    ),
    ColumnMeta(
        id="work_rounds_le3_pct", label="Rounds ≤ 3 %", kind="float", align="right"
    ),
    ColumnMeta(id="cost_mean", label="$/Issue (mean)", kind="money", align="right"),
    ColumnMeta(id="cost_median", label="$/Issue (median)", kind="money", align="right"),
    ColumnMeta(id="partial_rate_pct", label="Partial %", kind="float", align="right"),
    ColumnMeta(id="followups_spawned", label="Follow-ups", kind="int", align="right"),
    ColumnMeta(
        id="fix_round_ceiling_hits", label="Ceiling Hits", kind="int", align="right"
    ),
    ColumnMeta(
        id="blocked_parked_exits", label="Blocked/Parked", kind="int", align="right"
    ),
    ColumnMeta(
        id="operator_interventions", label="Interventions", kind="int", align="right"
    ),
]

#: The sentinel every scorecard metric reads when ITS OWN source could not
#: supply a number — distinct from a real `0`, which means the source WAS
#: read and genuinely found nothing (#3953's own acceptance bullet). Reuses
#: the exact string :data:`DEPRECATED_ROUTE_NO_DATA` already established as
#: this codebase's "absence is not evidence of zero" spelling, kept as its
#: own named constant here rather than importing that one — the two values
#: are the same text by deliberate convention, not because one report's
#: vocabulary is the other's.
SCORECARD_NO_DATA = "no_data"

#: "remainder of #N" / "split from #N" — the exact phrasing
#: `coord.board_doctor_followthrough` already files a merged-partial
#: remainder issue with (see its `title = f"{candidate.title} (split from
#: #{candidate.issue_number})"`), matched case-insensitively against a
#: candidate issue's own title + body.
_FOLLOWUP_RE = re.compile(r"(?:remainder of|split from)\s+#\d+", re.IGNORECASE)


def _scorecard_percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile over *values* (assumed non-empty).

    Deliberately not :func:`statistics.quantiles` — that raises on a
    single-element input, which this report hits constantly (a repo with
    exactly one completed issue in the window is the common case, not an
    edge case worth a crash).
    """
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    idx = max(0, min(len(ordered) - 1, round(pct / 100.0 * (len(ordered) - 1))))
    return ordered[idx]


def _scorecard_issue_stats(
    rows_for_repo: Sequence[Mapping[str, Any]],
    rounds_by_key: Mapping[tuple[str, int], int],
    partial_by_key: Mapping[tuple[str, int], bool],
) -> dict[str, Any]:
    """The 7 per-issue-averaged metrics for one repo's (or the fleet's)
    slice of :func:`fold_completed`'s rows.

    ``SCORECARD_NO_DATA`` when *rows_for_repo* is empty — zero completed
    issues leaves nothing to average, which is a fact about the data, not a
    real `0.0` mean/median/rate (#3953's own "no_data distinct from zero"
    acceptance bullet).
    """
    n = len(rows_for_repo)
    if n == 0:
        return {
            "issues_completed": 0,
            "work_rounds_mean": SCORECARD_NO_DATA,
            "work_rounds_median": SCORECARD_NO_DATA,
            "work_rounds_p90": SCORECARD_NO_DATA,
            "work_rounds_le3_pct": SCORECARD_NO_DATA,
            "cost_mean": SCORECARD_NO_DATA,
            "cost_median": SCORECARD_NO_DATA,
            "partial_rate_pct": SCORECARD_NO_DATA,
        }
    rounds = [rounds_by_key.get((r["repo"], r["issue"]), 0) for r in rows_for_repo]
    costs = [float(r.get("cost_total") or 0.0) for r in rows_for_repo]
    partial_count = sum(
        1 for r in rows_for_repo if partial_by_key.get((r["repo"], r["issue"]), False)
    )
    le3 = sum(1 for v in rounds if v <= 3)
    return {
        "issues_completed": n,
        "work_rounds_mean": round(sum(rounds) / n, 2),
        "work_rounds_median": round(float(statistics.median(rounds)), 2),
        "work_rounds_p90": round(_scorecard_percentile(rounds, 90), 2),
        "work_rounds_le3_pct": round(le3 / n * 100.0, 1),
        "cost_mean": round(sum(costs) / n, _USAGE_COST_PLACES),
        "cost_median": round(float(statistics.median(costs)), _USAGE_COST_PLACES),
        "partial_rate_pct": round(partial_count / n * 100.0, 1),
    }


def _scorecard_merge_resolution(legs: Iterable[Mapping[str, Any]]) -> bool:
    """``True`` when one issue's own legs read `merged-partial` (#3953).

    Mirrors ``coord.drive_queue``'s `BoardView` reduction precedence, NOT a
    second, looser `any()` over every `merged`/`done` leg: a `merged` row's
    own `completion_summary` wins outright over any `done` row for the same
    key, since a `done` leg lingers forever for every OTHER leg of an issue
    that already landed (multiple work legs per issue is normal). Without
    this precedence, a completed first attempt (`done`, `ISSUE_RESOLUTION:
    partial`) followed by a landed fix (`merged`, resolved) reads partial
    here — #2096's "one question, one answer" rule failing against the
    live board's own `facts.merged_partial` reading of the SAME issue.
    """
    resolution_from_merged = False
    partial = False
    for leg in legs:
        if (leg.get("type") or "work") not in CLOSES_ISSUE_TYPES:
            continue
        status = leg.get("status") or ""
        if status == "merged":
            partial = (
                parse_issue_resolution(leg.get("completion_summary")).value
                != DEFAULT_ISSUE_RESOLUTION
            )
            resolution_from_merged = True
        elif status == "done" and not resolution_from_merged:
            summary = leg.get("completion_summary")
            if summary:
                partial = (
                    parse_issue_resolution(summary).value != DEFAULT_ISSUE_RESOLUTION
                )
    return partial


def fold_scorecard(
    issues: Iterable[Mapping[str, Any]],
    assignments: Iterable[Mapping[str, Any]],
    merge_queue: Iterable[Mapping[str, Any]],
    activity_entries: Iterable[Mapping[str, Any]],
    intervention_events: Sequence[Mapping[str, Any]] | None,
    window: tuple[float, float],
    *,
    repo: str = "",
    generated_at: float | None = None,
    pricing: Any = None,
    cost_basis: str = DEFAULT_COST_BASIS,
    truncated: bool = False,
    prior_activity: frozenset[tuple[str, int]] = frozenset(),
    extra_notes: Sequence[str] = (),
) -> ReportResult:
    """Fold the fleet's own history into one scorecard row per repo (#3953).

    Pure, like every other fold in this module: every input is an
    already-fetched sequence (board tables, an audit-trail window, a
    per-host block-log read), so the whole rule set is testable without a
    DB, a daemon, or a clock. See the module-level comment just above this
    section for exactly which existing fold backs each column, and why.

    ``intervention_events`` is ``None`` when the block log genuinely does
    not exist on this host — distinct from ``()``, which means the log
    exists and has zero `log-intervention` records in it. Only the first
    reads `operator_interventions` as :data:`SCORECARD_NO_DATA`.
    """
    from coord.drive_queue import (  # noqa: PLC0415
        is_review_fix_budget_stop_reason,
        parse_key,
    )

    start, end = window
    generated_at = time.time() if generated_at is None else float(generated_at)
    repo_filter = (repo or "").strip()

    issue_rows = list(issues)
    assignment_rows = list(assignments)
    merge_rows = list(merge_queue)
    activity_rows = list(activity_entries)

    # #2472's own fold, reused verbatim for "what counts as completed" and
    # each issue's lifetime cost — never a second definition of either.
    completed = fold_completed(
        issue_rows,
        assignment_rows,
        merge_rows,
        window,
        generated_at=generated_at,
        pricing=pricing,
        cost_basis=cost_basis,
    )
    _, leg_rows_by_key = _completed_spend(assignment_rows, pricing)

    body_by_key: dict[tuple[str, int], str] = {}
    for iss in issue_rows:
        name = str(iss.get("repo_name") or "")
        number = iss.get("number")
        if not name or number is None:
            continue
        try:
            key = (name, int(number))
        except (TypeError, ValueError):
            continue
        body_by_key[key] = f"{iss.get('title') or ''}\n{iss.get('body') or ''}"

    rounds_by_key: dict[tuple[str, int], int] = {}
    partial_by_key: dict[tuple[str, int], bool] = {}
    for row in completed.rows:
        key = (row["repo"], row["issue"])
        legs = leg_rows_by_key.get(key, ())
        # #3953: `CLOSES_ISSUE_TYPES` (today exactly `{"work"}`), NOT
        # the broader `WORK_LIKE_TYPES` `issue-activity`'s `fix_iterations`
        # reads dispatch events for — a `test-author` leg attributed to this
        # key by `for_issue_number` (an oracle-loop milestone's one-off
        # acceptance-authoring leg, `coord.drive_state`) is not a work round
        # at all, and must not inflate it. A fix leg's own type mirrors the
        # work leg it is fixing (`coord.auto_loop._dispatch_fix_for_review`),
        # so every real work + fix round is still counted.
        rounds_by_key[key] = sum(
            1 for leg in legs if (leg.get("type") or "work") in CLOSES_ISSUE_TYPES
        )
        partial_by_key[key] = _scorecard_merge_resolution(legs)

    # The SAME #1742 audit-trail fold `issue-activity` performs over this
    # exact window — never a second, independent query of the trail.
    activity = fold_issue_activity(
        activity_rows,
        window,
        generated_at=generated_at,
        prior_activity=prior_activity,
    )
    # The universe of repos to show a row for: every repo this board tracks
    # an issue of at all, so a repo with zero completed issues and zero
    # in-window activity still gets a real (zero/no_data) row rather than
    # silently vanishing from the scorecard.
    all_repos: set[str] = {key[0] for key in body_by_key}
    ceiling_hits: dict[str, int] = {}
    blocked_parked: dict[str, int] = {}
    followups: dict[str, int] = {}
    for arow in activity.rows:
        a_repo = str(arow["repo"])
        all_repos.add(a_repo)
        drive_exit = arow.get("drive_exit")
        reason = drive_exit.get("reason") if drive_exit else None
        is_ceiling = bool(drive_exit) and is_review_fix_budget_stop_reason(reason)
        if is_ceiling:
            ceiling_hits[a_repo] = ceiling_hits.get(a_repo, 0) + 1
        elif arow.get("outcome") == "failed":
            blocked_parked[a_repo] = blocked_parked.get(a_repo, 0) + 1
        if not arow.get("started_before_window"):
            text = body_by_key.get((a_repo, arow["issue"])) or (arow.get("title") or "")
            if _FOLLOWUP_RE.search(text):
                followups[a_repo] = followups.get(a_repo, 0) + 1

    # The audit trail's own half of `operator_interventions` — an
    # operator's `drive-queue remove`, stamped `operator=True` by
    # `coord.state._dequeue_drive_queue_local`. Read off the SAME entries
    # `activity` just folded, never a second audit query.
    operator_removed: dict[str, int] = {}
    for entry in activity_rows:
        if entry.get("category") != "drive_queue":
            continue
        if entry.get("event_type") != "drive_queue_removed":
            continue
        details = entry.get("details") or {}
        if not isinstance(details, Mapping) or not details.get("operator"):
            continue
        r_repo = entry.get("repo")
        if not r_repo:
            continue
        r_repo = str(r_repo)
        all_repos.add(r_repo)
        operator_removed[r_repo] = operator_removed.get(r_repo, 0) + 1

    # The block log's own half — #2540's `log-intervention` records.
    # `None` means the log does not exist on this host at all; `()` means
    # it exists and has nothing in this window (a real, trustworthy zero).
    intervention_counts: dict[str, int] | None = None
    if intervention_events is not None:
        intervention_counts = {}
        for event in intervention_events:
            ts = float(event.get("ts") or 0.0)
            if ts < start or ts > end:
                continue
            parsed = parse_key(str(event.get("key") or ""))
            if parsed is None:
                continue
            i_repo = parsed[0]
            all_repos.add(i_repo)
            intervention_counts[i_repo] = intervention_counts.get(i_repo, 0) + 1

    for row in completed.rows:
        all_repos.add(row["repo"])

    notes: list[str] = list(extra_notes)
    if repo_filter:
        if repo_filter not in all_repos and not any(
            str(i.get("repo_name") or "") == repo_filter for i in issue_rows
        ):
            notes.append(
                f"No issue in this board belongs to repo {repo_filter!r} — "
                "check the coord-local repo name (the one in "
                "coordinator.yml), not the GitHub slug."
            )
        all_repos &= {repo_filter}

    completed_by_repo: dict[str, list[dict]] = {}
    for row in completed.rows:
        if repo_filter and row["repo"] != repo_filter:
            continue
        completed_by_repo.setdefault(row["repo"], []).append(row)

    rows: list[dict[str, Any]] = []
    for r_name in sorted(all_repos):
        stats = _scorecard_issue_stats(
            completed_by_repo.get(r_name, []), rounds_by_key, partial_by_key
        )
        rows.append(
            {
                "repo": r_name,
                **stats,
                "followups_spawned": followups.get(r_name, 0),
                "fix_round_ceiling_hits": ceiling_hits.get(r_name, 0),
                "blocked_parked_exits": blocked_parked.get(r_name, 0),
                "operator_interventions": (
                    SCORECARD_NO_DATA
                    if intervention_counts is None
                    else intervention_counts.get(r_name, 0)
                    + operator_removed.get(r_name, 0)
                ),
            }
        )

    # Fleet totals: counts ADD UP across the rows above; the averaged
    # metrics are recomputed over the POOLED issue set, never an average of
    # per-repo averages — the latter is a second, silently-diverging
    # arithmetic rule for the same question (#2096).
    all_completed_rows = [r for rs in completed_by_repo.values() for r in rs]
    totals = {
        **_scorecard_issue_stats(all_completed_rows, rounds_by_key, partial_by_key),
        "followups_spawned": sum(followups.get(r, 0) for r in all_repos),
        "fix_round_ceiling_hits": sum(ceiling_hits.get(r, 0) for r in all_repos),
        "blocked_parked_exits": sum(blocked_parked.get(r, 0) for r in all_repos),
        "operator_interventions": (
            SCORECARD_NO_DATA
            if intervention_counts is None
            else sum(intervention_counts.get(r, 0) for r in all_repos)
            + sum(operator_removed.get(r, 0) for r in all_repos)
        ),
    }

    # #3471: the standard coverage line every cost-bearing report appends —
    # `cost_mean`/`cost_median` is stamped with `basis` above, so
    # `assert_public_export_allowed` requires this note too (#2096: one
    # shared rule, not a report-by-report opt-in). Over the exact legs
    # behind the shown rows' `cost_mean`/`cost_median` — every repo this
    # report actually displays (`all_completed_rows`, already repo-filtered
    # above), never every leg ever fetched.
    shown_legs = [
        leg
        for r in all_completed_rows
        for leg in leg_rows_by_key.get((r["repo"], r["issue"]), ())
    ]
    coverage_note = _capture_coverage_note(shown_legs, pricing, cost_basis)
    if coverage_note:
        notes.append(coverage_note)

    if truncated:
        notes.append(
            f"TRUNCATED: the audit trail window {_iso(start)} → {_iso(end)} "
            "could not be fully fetched (page cap hit) — "
            "`fix_round_ceiling_hits`/`blocked_parked_exits`/"
            "`followups_spawned` are lower bounds, not the full count. "
            "Narrow `since` for a complete answer."
        )
    if intervention_events is None:
        notes.append(
            "`operator_interventions` reads `no_data`: this host has no "
            "block log at all (coord drive-queue log-intervention's own "
            "record store, see coord/block_log.py) — run this report on a "
            "host that has run `coord drive-queue tick`/`log-intervention` "
            "for a real count."
        )

    return ReportResult(
        report_id="scorecard",
        generated_at=generated_at,
        window=(start, end),
        columns=list(SCORECARD_COLUMNS),
        column_meta=_stamp_cost_basis(
            SCORECARD_COLUMN_META, cost_basis, frozenset({"cost_mean", "cost_median"})
        ),
        rows=rows,
        notes=notes,
        totals=totals,
    )


def _default_scorecard_board_source() -> tuple[list[dict], list[dict], list[dict]]:
    """``(issues, assignments, merge_queue)`` for :func:`fold_scorecard`.

    The SAME full-history, archive-aware read :func:`_default_issue_cost_
    source` already performs (every assignment row, including `type` and
    `completion_summary` — needed to classify a leg as work/fix/test/review
    and to read a worker's `ISSUE_RESOLUTION:` self-report), with `body`
    added to the `issues` SELECT for this report's own follow-up-issue
    detection.
    """
    try:
        from coord import sql  # noqa: PLC0415
        from coord.board_schema import decode_row  # noqa: PLC0415
        from coord.db import get_connection, rollback_after_driver_error  # noqa: PLC0415

        conn = get_connection()
        issues = [
            dict(r)
            for r in sql.execute(
                conn, "SELECT repo_name, number, title, body, state FROM issues"
            ).fetchall()
        ]
        assignments: list[dict] = []
        for table in ("assignments", "assignments_archive"):
            try:
                result = sql.execute(
                    conn, f"SELECT * FROM {table}"  # noqa: S608 — literal table name
                ).fetchall()
            except sql.driver_errors() as exc:
                rollback_after_driver_error(conn, exc)
                continue  # assignments_archive may not exist yet
            assignments.extend(decode_row("assignments", r) for r in result)
        merge_queue = [
            dict(r)
            for r in sql.execute(
                conn,
                "SELECT repo_name, issue_number, state, last_attempt FROM merge_queue",
            ).fetchall()
        ]
    except Exception:  # noqa: BLE001 — an unreadable board is an empty report
        return [], [], []
    return issues, assignments, merge_queue


def _default_scorecard_intervention_events() -> list[dict] | None:
    """Every #2540 ``log-intervention`` record on this host's block log, or
    ``None`` when the log file does not exist here at all.

    Same "refuse to invent a confident zero" posture :func:`run_queue_
    outcomes` already applies to its own block-log read, extended to
    `operator_interventions`: a host that has never run `coord drive-queue
    tick` has nothing to say about interventions, and must say so rather
    than report a reassuring `0`.
    """
    from coord.block_log import EVENT_INTERVENTION, log_location, read_events  # noqa: PLC0415

    where = log_location()
    if not where.get("exists"):
        return None
    try:
        events = read_events()
    except Exception:  # noqa: BLE001 — unreadable log reads the same as absent
        return None
    return [e for e in events if e.get("event") == EVENT_INTERVENTION]


def run_scorecard(
    *,
    since: str = "7d",
    until: str = "",
    repo: str = "",
    now: float | None = None,
    source: Callable[[], tuple[
        Sequence[Mapping[str, Any]],
        Sequence[Mapping[str, Any]],
        Sequence[Mapping[str, Any]],
    ]] | None = None,
    fetch: Callable[..., Mapping[str, Any]] | None = None,
    intervention_source: Callable[[], list[dict] | None] | None = None,
    pricing: Any = None,
    cost_basis: str | None = None,
) -> ReportResult:
    """Read the board, the audit trail, and this host's block log, and fold
    them.  ``now``/``source``/``fetch``/``intervention_source``/``pricing``/
    ``cost_basis`` are test seams; the report's own parameters are
    ``since``/``until``/``repo`` — the same three, same vocabulary, same
    validators every other windowed report here uses."""
    generated_at = time.time() if now is None else float(now)
    end = parse_timestamp(until) if until else generated_at
    start = end - parse_duration(since)

    source_fn = _default_scorecard_board_source if source is None else source
    issues, assignments, merge_queue = source_fn()

    extra_notes: list[str] = []
    if pricing is None or cost_basis is None:
        loaded_pricing, loaded_basis, extra_notes = _load_pricing()
        if pricing is None:
            pricing = loaded_pricing
        if cost_basis is None:
            cost_basis = loaded_basis

    fetch_fn = _default_fetch if fetch is None else fetch
    activity_entries, truncated = fetch_audit_window(
        since=start, until=end, repo=repo or None, fetch=fetch_fn
    )
    keys = {
        (str(e["repo"]), int(e["issue"]))
        for e in activity_entries
        if e.get("repo") and e.get("issue") is not None
    }
    prior_activity = detect_prior_activity(keys, until=start, fetch=fetch_fn)

    intervention_fn = (
        _default_scorecard_intervention_events
        if intervention_source is None
        else intervention_source
    )
    intervention_events = intervention_fn()

    return fold_scorecard(
        issues,
        assignments,
        merge_queue,
        activity_entries,
        intervention_events,
        (start, end),
        repo=repo,
        generated_at=generated_at,
        pricing=pricing,
        cost_basis=cost_basis,
        truncated=truncated,
        prior_activity=prior_activity,
        extra_notes=extra_notes,
    )


# ── deprecated-routes: evidence for RPC retirement (#1945) ────────────────
#
# A live snapshot, same posture as `drive-queue-status`: no window, no
# `repo` param — a deprecated *route* is not scoped to one repo the way an
# issue is. Folds `coord.deprecation_telemetry`'s audit rows (category
# "deprecation", written by the daemon's `_DeprecatedRouteTelemetryMiddleware`
# on every call to a route in `coord.serve_app.RPC_SUPERSEDED_BY_RESOURCE`)
# into one row per deprecated route: last call, distinct calling
# client+version pairs, and a total count.
#
# The one thing this report exists to get right that a log grep would not:
# telling "zero calls" (a real, actionable signal — safe to consider for
# retirement) apart from "no data collected" (telemetry not running for
# THIS route or ANY route — an old daemon build, `audit.level: business`
# dropping the operational-tier rows, or the audit table's own retention
# trim — which must never be read as "safe").  The distinction is made at
# the corpus level: if literally zero deprecation-category rows exist
# anywhere (any route), collection cannot be confirmed live, so EVERY route
# reads `no_data` rather than the misleadingly reassuring `zero_calls`.
#
# #1947's gate needs one more number this report didn't used to carry: NOT
# just "zero calls ever recorded" but "zero calls across a window of at
# least 30 days" — a route deprecated yesterday with zero calls so far is
# not evidence of anything yet. `observed_secs`/`eligible` below answer that
# without a second config read or a second place to get it wrong (#2085):
# `observed_secs` is seeded from the EARLIEST deprecation-category row across
# the whole corpus (a lower bound on how long telemetry has been live — it
# can only ever UNDERSTATE the true window, never overstate it, which is the
# safe direction for a retirement gate) and then capped at
# `audit.operational_retention_days` — resolved by `run_deprecated_routes`
# through `coord.audit.resolve_operational_retention_days`, the same cap that
# module's own sweep enforces, and passed DOWN into the pure fold rather than
# read inside it — because a row older than retention could have been swept
# without a trace, so claiming a window longer than retention allows would
# be exactly the "belief" #1945/#1947 exist to rule out.

DEPRECATED_ROUTES_COLUMNS = [
    "route",
    "replacement",
    "status",
    "last_call",
    "call_count",
    "clients",
    "observed_secs",
    "eligible",
]

# One entry per DEPRECATED_ROUTES_COLUMNS entry, same order (#1760).
DEPRECATED_ROUTES_COLUMN_META = [
    ColumnMeta(id="route", label="Route", kind="text", weight=1.5),
    ColumnMeta(id="replacement", label="Replacement", kind="text", weight=2.5),
    ColumnMeta(id="status", label="Status", kind="enum"),
    ColumnMeta(id="last_call", label="Last Call", kind="timestamp"),
    ColumnMeta(id="call_count", label="Calls", kind="int", align="right"),
    ColumnMeta(id="clients", label="Clients", kind="list"),
    ColumnMeta(id="observed_secs", label="Observed For", kind="duration", align="right"),
    ColumnMeta(id="eligible", label="Retirement", kind="enum"),
]

# `status` values.  `no_data` and `zero_calls` are BOTH "nothing seen for
# this route" — they differ only in whether that absence is trustworthy —
# so a client rendering this column must not collapse them to one meaning.
DEPRECATED_ROUTE_NO_DATA = "no_data"
DEPRECATED_ROUTE_ZERO_CALLS = "zero_calls"
DEPRECATED_ROUTE_IN_USE = "in_use"

# `eligible` values (#1947) — the gate's own verdict, never the belief of
# whoever is reading the table. `not_yet` covers every disqualifying case
# (in_use, no_data, or zero_calls but not observed long enough) on purpose:
# a reader who only checks for the literal string `eligible` can never be
# fooled by a value this report predates adding.
DEPRECATED_ROUTE_ELIGIBLE = "eligible"
DEPRECATED_ROUTE_NOT_ELIGIBLE = "not_yet"

# The gate's own number (issue #1947): "a window of at least 30 days".
# Named so it cannot silently drift between the report and anything that
# later re-checks its verdict.
DEPRECATION_RETIREMENT_WINDOW_DAYS = 30.0


def fold_deprecated_routes(
    entries: Iterable[Mapping[str, Any]],
    generated_at: float,
    *,
    routes: Mapping[str, str] | None = None,
    retention_days: float = 0.0,
) -> ReportResult:
    """Fold already-fetched deprecation-telemetry audit rows into a
    per-route snapshot.  **Pure** — no DB, no daemon, no clock.

    ``entries`` is whatever ``coord.audit.query_audit_log(category=
    "deprecation")`` (paginated by the caller — see :func:`run_deprecated_routes`)
    returned, newest-first.  ``routes`` defaults to
    ``coord.serve_app.RPC_SUPERSEDED_BY_RESOURCE`` so the set of routes this
    report covers can never drift from the set the daemon actually stamps
    ``deprecated: true`` on in the served OpenAPI spec (#1944) — there is
    exactly one source of truth for "which routes are deprecated", and this
    report reads it rather than redeclaring it (the ``routes=`` override
    exists purely so this stays a pure function a test can call without
    importing the daemon module).

    ``retention_days`` is a PLAIN NUMBER here, defaulting to ``0``
    (uncapped), and is deliberately NOT resolved from ``coordinator.yml`` by
    this function: reading the ambient config would make a function
    documented as pure answer differently on a machine that happens to have
    a ``coordinator.yml`` with a small ``audit.operational_retention_days``
    than on one that has none — the host-dependent-result class #2170 exists
    to keep out of this suite. :func:`run_deprecated_routes` (the impure
    runner, which already owns the clock and the DB walk) resolves it from
    :func:`coord.audit.resolve_operational_retention_days` and passes it
    down, exactly as ``run_drive_queue_status`` resolves ``queue_escalation``
    for ``fold_drive_queue_status``.
    """
    if routes is None:
        from coord.serve_app import RPC_SUPERSEDED_BY_RESOURCE  # noqa: PLC0415

        routes = RPC_SUPERSEDED_BY_RESOURCE

    entries = list(entries)
    any_data = bool(entries)
    # `or generated_at` would be wrong here: a `ts` of exactly `0.0` (epoch,
    # or a deliberately-zeroed test fixture) is falsy and must still count
    # as a real, very-old timestamp — not get silently replaced by "now".
    earliest_ts = (
        min(e.get("ts") if e.get("ts") is not None else generated_at for e in entries)
        if entries
        else None
    )

    by_route: dict[str, list[Mapping[str, Any]]] = {r: [] for r in routes}
    for entry in entries:
        details = entry.get("details") or {}
        route = details.get("route")
        if route in by_route:
            by_route[route].append(entry)

    rows: list[dict[str, Any]] = []
    for route in sorted(routes):
        calls = sorted(
            by_route.get(route, []), key=lambda e: e.get("ts") or 0, reverse=True
        )
        last_call = calls[0].get("ts") if calls else None
        clients: list[str] = []
        seen: set[tuple[str, str]] = set()
        for call in calls:
            details = call.get("details") or {}
            pair = (
                details.get("client") or "unknown",
                details.get("client_version") or "unknown",
            )
            if pair not in seen:
                seen.add(pair)
                clients.append(f"{pair[0]}@{pair[1]}")
        if calls:
            status = DEPRECATED_ROUTE_IN_USE
        elif any_data:
            status = DEPRECATED_ROUTE_ZERO_CALLS
        else:
            status = DEPRECATED_ROUTE_NO_DATA

        observed_secs: float | None = None
        eligible = DEPRECATED_ROUTE_NOT_ELIGIBLE
        if status == DEPRECATED_ROUTE_ZERO_CALLS and earliest_ts is not None:
            # `any_data` is True here, so `earliest_ts` is always set — the
            # `is not None` above is what lets a type checker see that too.
            observed_secs = max(0.0, generated_at - earliest_ts)
            if retention_days > 0:
                observed_secs = min(observed_secs, retention_days * 86400.0)
            if observed_secs >= DEPRECATION_RETIREMENT_WINDOW_DAYS * 86400.0:
                eligible = DEPRECATED_ROUTE_ELIGIBLE

        rows.append(
            {
                "route": route,
                "replacement": routes[route],
                "status": status,
                "last_call": last_call,
                "call_count": len(calls),
                "clients": clients,
                "observed_secs": observed_secs,
                "eligible": eligible,
            }
        )

    notes: list[str] = []
    if not any_data:
        notes.append(
            "No deprecation telemetry has been recorded at all, for any "
            "route — this may mean genuinely zero calls, or that capture "
            "is not running (an old daemon build predating #1945, "
            "`audit.level: business` dropping operational-tier rows, or "
            "the audit table's own retention trim). Every row above reads "
            "`no_data`, not `zero_calls` — treat it as UNKNOWN, never as "
            "evidence it is safe to retire."
        )
    if any_data and 0 < retention_days < DEPRECATION_RETIREMENT_WINDOW_DAYS:
        notes.append(
            f"audit.operational_retention_days is {retention_days:g}, below "
            f"the {DEPRECATION_RETIREMENT_WINDOW_DAYS:g}-day window #1947's "
            "retirement gate requires — a `zero_calls` route can never "
            "accumulate enough trustworthy observed time to read `eligible` "
            "until this is raised (or disabled with `0`)."
        )

    return ReportResult(
        report_id="deprecated-routes",
        generated_at=generated_at,
        window=(generated_at, generated_at),
        columns=list(DEPRECATED_ROUTES_COLUMNS),
        column_meta=list(DEPRECATED_ROUTES_COLUMN_META),
        rows=rows,
        notes=notes,
    )


def _default_fetch_deprecation_entries(
    generated_at: float,
) -> tuple[list[dict], bool]:
    return fetch_audit_window(since=0.0, until=generated_at, category="deprecation")


def run_deprecated_routes(
    *,
    now: float | None = None,
    fetch: Callable[[float], tuple[Sequence[Mapping[str, Any]], bool]] | None = None,
    routes: Mapping[str, str] | None = None,
    retention_days: float | None = None,
) -> ReportResult:
    """Fetch every recorded deprecated-RPC-route call and fold it (#1945).

    ``fetch``/``routes``/``retention_days`` are test seams (mirrors every
    other ``run_*``'s ``fetch=`` seam). Production always walks the FULL
    audit history (``since=0``), never a recent window — "this route has not
    been called in months" is exactly the number #1945 exists to produce,
    and a windowed report would silently hide the very evidence retirement
    needs. ``query_audit_log`` orders newest-first, so ``last_call`` is
    accurate even if the walk is truncated by the page cap; ``clients``/
    ``call_count``, and ``observed_secs``/``eligible`` (#1947) — which is
    seeded from the OLDEST entry in the walk — could then UNDERSTATE the
    true observed window (the oldest rows are exactly what truncation drops
    first), which is called out in a note exactly like every other truncated
    fold in this module. Understating is the safe direction for a
    retirement gate: it can only make `eligible` harder to earn, never
    easier.

    ``retention_days`` defaults to :func:`coord.audit.
    resolve_operational_retention_days` — the SAME number
    ``coord.audit.sweep_operational_retention`` caps itself to, read here
    (the impure runner that already owns the clock and the DB walk) rather
    than inside the pure fold, so a direct fold caller never gets a
    host-dependent answer. Passing it explicitly is the test seam.
    """
    generated_at = time.time() if now is None else float(now)
    if retention_days is None:
        from coord.audit import resolve_operational_retention_days  # noqa: PLC0415

        retention_days = resolve_operational_retention_days()
    fetch_fn = _default_fetch_deprecation_entries if fetch is None else fetch
    entries, truncated = fetch_fn(generated_at)
    result = fold_deprecated_routes(
        entries, generated_at, routes=routes, retention_days=retention_days
    )
    if truncated:
        result.notes.append(
            "Audit history walk hit its page cap before covering the full "
            "history — `clients`/`call_count` may be missing older calls, "
            "and `observed_secs` may understate the true window (the "
            "oldest rows are dropped first), though `last_call` "
            "(newest-first order) is still accurate."
        )
    return result


# ── the catalogue ──────────────────────────────────────────────────────────

SINCE_PRESETS = ("1h", "6h", "24h", "3d", "7d")


def _validate_since(value: str) -> None:
    if value in SINCE_PRESETS:
        return
    try:
        parse_duration(value)
    except ReportError as exc:
        raise ReportError(
            f"invalid value for 'since': {value!r} — allowed values: "
            f"{', '.join(SINCE_PRESETS)}, or any duration like '13h' "
            "(units: s, m, h, d, w)"
        ) from exc


def _validate_until(value: str) -> None:
    if not value:
        return
    try:
        parse_timestamp(value)
    except ReportError as exc:
        raise ReportError(
            f"invalid value for 'until': {value!r} — expected epoch seconds "
            "or an ISO-8601 timestamp (e.g. '2026-08-03T09:16:00Z'), or "
            "empty for 'now'"
        ) from exc


ISSUE_ACTIVITY = ReportDef(
    id="issue-activity",
    title="Issue Activity",
    description=(
        "What moved in this window and where did it end up — the audit trail "
        "folded into one row per issue: when it started, which machines "
        "touched it, how many fix iterations it took, its Test/Review "
        "verdicts in order, whether it merged, and how its driver exited."
    ),
    params=(
        ReportParam(
            id="since",
            label="Time range",
            kind="choice",
            choices=SINCE_PRESETS,
            default="24h",
            help="How far back the window reaches from `until`. Presets, or any duration (e.g. 13h).",
            free_form=True,
            validate=_validate_since,
        ),
        ReportParam(
            id="until",
            label="Window end",
            kind="text",
            default="",
            help="Epoch seconds or ISO-8601. Empty means now.",
            validate=_validate_until,
        ),
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
    ),
    run=run_issue_activity,
    # #2454: one row per issue, with `repo`/`issue` naming it — so a client
    # can offer per-row navigation here for free.
    row_identity=RowIdentity(repo_column="repo", issue_column="issue"),
    group="Activity",
)


COMPLETED = ReportDef(
    id="completed",
    title="Completed",
    description=(
        "Everything that left the pipeline inside a time range — one row per "
        "issue, with when it first started and when it ended. An issue counts "
        "as completed when it is closed, or when its merge_queue row says "
        "merged (the PR closed it before the brain synced the close). ENDED is "
        "the merge timestamp, falling back to the last assignment to finish; "
        "STARTED is the first dispatch. Issues with no end timestamp at all "
        "cannot be placed in a time range and are counted in a note instead. "
        "Each row also carries what it cost: LEGS is how many agent sessions "
        "(dispatches and retries) ran against the issue, and the token and "
        "dollar figures are the issue's WHOLE-LIFE spend — not just the part "
        "inside this window — so narrowing the range never shrinks them. Use "
        "the `usage` report for windowed spend or the captured/estimated split."
    ),
    params=(
        # The same three params, the same vocabulary and the same validators
        # as `issue-activity` above (#2270's rule: follow the existing
        # convention rather than inventing one) — which is also exactly the
        # control set #2405's Pipeline-local grid settled on.
        ReportParam(
            id="since",
            label="Time range",
            kind="choice",
            choices=SINCE_PRESETS,
            default="24h",
            help="How far back the window reaches from `until`. Presets, or any duration (e.g. 13h).",
            free_form=True,
            validate=_validate_since,
        ),
        ReportParam(
            id="until",
            label="Window end",
            kind="text",
            default="",
            help="Epoch seconds or ISO-8601. Empty means now.",
            validate=_validate_until,
        ),
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
    ),
    run=run_completed,
    row_identity=RowIdentity(repo_column="repo", issue_column="issue"),
    group="Activity",
)


DRIVE_QUEUE_STATUS = ReportDef(
    id="drive-queue-status",
    title="Drive Queue Status",
    description=(
        "A live snapshot of the drive queue — one row per queued entry, "
        "grouped by lifecycle band (terminal, then running, then pending in "
        "the order it will actually run), with its state, machine pin, "
        "attempts/deferrals and the tick's own last_reason. A snapshot, not "
        "a history: `drive_queue` has no `completed_at`, so this shows what "
        "is queued now, not what the queue has processed."
    ),
    params=(
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
    ),
    run=run_drive_queue_status,
    group="Queue",
)


DECISIONS = ReportDef(
    id="decisions",
    title="Decisions",
    description=(
        "Why is the fleet stuck, as option-based cards instead of raw infra "
        "text — one card per root cause, folding `coord escalate list`'s "
        "structured merge-gate escalations and `drive-queue list`'s "
        "blocked/failed rows into a plain-language `why`, 2-4 ready-to-run "
        "options (one recommended), and a downstream count for anything "
        "stuck only because this one is."
    ),
    params=(
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
    ),
    run=run_decisions,
    group="Activity",
)


USAGE = ReportDef(
    id="usage",
    title="Usage",
    description=(
        "Cost and token spend for a time window, one row per issue (or per "
        "repo): legs, tokens in/out, captured $, estimated ~$ for legs with "
        "no captured cost, and the total. Estimates use the daemon's own "
        "loaded `pricing:` block, so they agree with `coord usage` by "
        "construction."
    ),
    params=(
        ReportParam(
            id="window",
            label="Time window",
            kind="choice",
            choices=USAGE_WINDOW_CHOICES,
            default="today",
            help=(
                "today/week/month are local calendar periods; 7d/30d are "
                "rolling windows ending now."
            ),
        ),
        ReportParam(
            id="group_by",
            label="Group by",
            kind="choice",
            choices=USAGE_GROUP_BY_CHOICES,
            default="issue",
            help="One row per issue, or one row per repo.",
        ),
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
    ),
    run=run_usage,
    group="Cost and usage",
)


QUEUE_OUTCOMES = ReportDef(
    id="queue-outcomes",
    title="Queue Outcomes",
    description=(
        "What fraction of the queue got over the line without a human. Every "
        "entry that reached a terminal state in the window, bucketed as "
        "succeeded / auto_resolved_mechanism / auto_resolved_rescue / human / "
        "open, with the human bucket broken down by cause and split again by "
        "`by_design` (a Gate-A sign-off and a policy refusal are SUPPOSED to "
        "stop for a person). Folded from the drive-queue block log (#2235), "
        "which is per-host — run it where the tick runs, or let that host's "
        "daemon answer. `24h` is one bar per category; `7d`/`4w` are the same "
        "arithmetic in 7 daily / 4 weekly periods, so a client trends it by "
        "grouping rows on `period_start`."
    ),
    params=(
        ReportParam(
            id="window",
            label="Window",
            kind="choice",
            choices=QUEUE_OUTCOMES_WINDOW_CHOICES,
            default="24h",
            help=(
                "Span and bucket size together: 24h is a single period, 7d is "
                "7 daily periods, 4w is 4 weekly ones. Periods are aligned to "
                "`until`, not to the civil calendar."
            ),
        ),
        # Same name, same semantics and the same validator as
        # `issue-activity`'s (#2270: follow the existing convention rather
        # than inventing one). `since` is deliberately absent — `window` sets
        # the span, and two ways to say it would let them disagree.
        ReportParam(
            id="until",
            label="Window end",
            kind="text",
            default="",
            help="Epoch seconds or ISO-8601. Empty means now.",
            validate=_validate_until,
        ),
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
    ),
    run=run_queue_outcomes,
    group="Queue",
)


TREND = ReportDef(
    id="trend",
    title="Trend",
    description=(
        "Time-bucketed merge throughput + cost efficiency — one row per "
        "bucket, not per issue: MERGED (issues that finished in that bucket, "
        "the same ENDED definition `completed` uses) and a TRAILING-window "
        "mean cost/legs per merged issue (~5 buckets), never a per-bucket "
        "mean — an empty bucket's cost is undefined, not zero. Answers the "
        "one question none of the other reports can: does throughput rise "
        "while cost per merged issue falls? `1d`/`3d`/`7d`/`1m` trade bucket "
        "width for range, always ~24-30 points so the x-axis stays readable."
    ),
    params=(
        ReportParam(
            id="range",
            label="Range",
            kind="choice",
            choices=TREND_RANGE_CHOICES,
            default="7d",
            help=(
                "1d=hourly, 3d=3-hourly, 7d=6-hourly, 1m=daily buckets — "
                "~24-30 points either way."
            ),
        ),
        # Same name, same semantics and the same validator as
        # `queue-outcomes`'s `until` (#2270's rule: follow the existing
        # convention). `since` is deliberately absent — `range` sets the
        # span, and two ways to say it would let them disagree.
        ReportParam(
            id="until",
            label="Window end",
            kind="text",
            default="",
            help="Epoch seconds or ISO-8601. Empty means now.",
            validate=_validate_until,
        ),
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
    ),
    run=run_trend,
    group="Cost and usage",
)


ISSUE_COST = ReportDef(
    id="issue-cost",
    title="Issue Cost",
    description=(
        "Per-issue burn, full history — one row per issue, spanning "
        "`assignments` + `assignments_archive` so an issue's early legs "
        "never silently drop out of its cost as they age past the archive "
        "retention window. Beyond `completed`'s legs/tokens/whole-life cost: "
        "WALL-CLOCK (first dispatch → merge/close) vs AGENT TIME (summed leg "
        "runtime) as two separate numbers; legs/cost BY STAGE (work / test / "
        "review / fix-rounds) and the model mix; and cost-capture COVERAGE "
        "(#3158) — legs captured / estimated / unmeasured — so a partial "
        "number is never shown as a whole one. `status=merged` (default) "
        "only, `closed` adds hand-closed issues with no merge_queue row, "
        "`all` also includes issues still open/in-flight."
    ),
    params=(
        ReportParam(
            id="since",
            label="Time range",
            kind="choice",
            choices=ISSUE_COST_SINCE_CHOICES,
            default="30d",
            help=(
                "How far back the window reaches from `until`, by each "
                "issue's END time. Presets, 'all' for the whole history, or "
                "any duration (e.g. 13h)."
            ),
            free_form=True,
            validate=_validate_issue_cost_since,
        ),
        ReportParam(
            id="until",
            label="Window end",
            kind="text",
            default="",
            help="Epoch seconds or ISO-8601. Empty means now.",
            validate=_validate_until,
        ),
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
        ReportParam(
            id="status",
            label="Status",
            kind="choice",
            choices=ISSUE_COST_STATUS_CHOICES,
            default="merged",
            help=(
                "merged: only issues confirmed merged. closed: also issues "
                "closed by hand with no merge. all: also still-open issues "
                "(no end time yet)."
            ),
            validate=_validate_issue_cost_status,
        ),
    ),
    run=run_issue_cost,
    row_identity=RowIdentity(repo_column="repo", issue_column="issue"),
    group="Cost and usage",
)


SCORECARD = ReportDef(
    id="scorecard",
    title="Scorecard",
    description=(
        "Is the fleet meeting its own goal — issues mostly finishing without "
        "intervention, in under 3 work rounds, for under ~$20 each? One row "
        "per repo plus a fleet `totals` row, over issues COMPLETED in the "
        "window (`completed`'s own definition, reused). WORK ROUNDS counts "
        "work + fix-round legs only (never test/review legs) — mean, "
        "median, p90, and the % at <=3. $/ISSUE is lifetime spend (mean, "
        "median), the same number `completed`/`usage` show. PARTIAL % is "
        "the share of completed issues whose merged work leg self-reported "
        "ISSUE_RESOLUTION: partial or investigation (coord.drive_queue's "
        "own merged-partial reasoning, read off the same column). "
        "FOLLOW-UPS is issues new to this window whose title/body says "
        "'remainder of #N' or 'split from #N'. CEILING HITS is drive "
        "sessions that exhausted their OWN --max-fix-rounds budget and "
        "stopped (not the separate, cross-relaunch #2972 lifetime ceiling, "
        "which leaves no audit-trail record once a row is gone); "
        "BLOCKED/PARKED is every other loud (non-zero) driver exit — both "
        "are fleet-wide, not scoped to the completed set above, since a "
        "row that hit either did not complete. INTERVENTIONS sums "
        "`coord drive-queue log-intervention` records (per-host block log) "
        "plus the audit "
        "trail's own operator `drive-queue remove` rows; reads `no_data` "
        "(never a bare 0) on a host with no block log at all."
    ),
    params=(
        ReportParam(
            id="since",
            label="Time range",
            kind="choice",
            choices=SINCE_PRESETS,
            default="7d",
            help="How far back the window reaches from `until`. Presets, or any duration (e.g. 13h).",
            free_form=True,
            validate=_validate_since,
        ),
        ReportParam(
            id="until",
            label="Window end",
            kind="text",
            default="",
            help="Epoch seconds or ISO-8601. Empty means now.",
            validate=_validate_until,
        ),
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Restrict to one repo by name. Empty means all repos.",
        ),
    ),
    run=run_scorecard,
    # Rows are per-repo (plus a fleet total), never about one `(repo, issue)`
    # — same reasoning `usage`'s grouped rows and `trend`'s buckets declare
    # no row_identity.
    group="Quality and health",
)


DEPRECATED_ROUTES = ReportDef(
    id="deprecated-routes",
    title="Deprecated RPC Routes",
    description=(
        "Per deprecated RPC route (the #1944 superseded-by-resource table): "
        "last call, distinct calling client+version pairs, and a total "
        "count — evidence for retirement instead of belief (#1945). "
        "`status` distinguishes `in_use` from `zero_calls` (a real, "
        "actionable signal) from `no_data` (telemetry not confirmed live — "
        "never safe to read as `zero_calls`). `eligible` is #1947's own "
        "gate verdict: `eligible` only when `status` is `zero_calls` AND "
        "`observed_secs` (capped at `audit.operational_retention_days`, "
        "never a config-trusting guess) covers at least 30 days — `not_yet` "
        "otherwise. A route's own `eligible` reading is still only one of "
        "#1947's three gate conditions; `coord release verify` showing "
        "every lane past the client migration is the other, checked "
        "separately."
    ),
    params=(),
    run=run_deprecated_routes,
    group="Quality and health",
)


# ── CSV serialisation (#1765) ──────────────────────────────────────────────
#
# One serializer, server-side, for every surface: `coord report run --format
# csv`, `GET /report/{id}?format=csv`, and the coord-tui Reports panel's
# Export action (which fetches the route rather than formatting anything
# itself).  Doing it here is not incidental — the values on the wire are
# **raw** (`started_at` is an epoch float, `machines` is a list), and every
# renderer turns those into display strings (`13h ago`, `dellserver,
# precision`).  A client-side CSV would therefore export the *formatting*,
# not the data: an epoch would become a relative string no spreadsheet can
# sort, and the bytes would silently depend on when Export was clicked.
#
# Line terminator is `\n`, not RFC 4180's `\r\n`: this is a Unix tool whose
# output is piped and redirected, `csv.reader` accepts either, and every
# spreadsheet we care about does too.  Fixing it (rather than taking
# `csv.writer`'s platform-ish default) is what makes CLI and daemon bytes
# identical.
_CSV_LINE_TERMINATOR = "\n"


def _csv_scalar(value: Any) -> str:
    """One *raw* value → its CSV text.  Never a display string."""
    if value is None:
        return ""
    if isinstance(value, bool):
        # Before the int check — bool is an int in Python, and `true`/`false`
        # is what every consumer of this file expects to see.
        return "true" if value else "false"
    return str(value)


def format_option_cell(option: Mapping[str, Any]) -> str:
    """One ``{label, command_or_action, what_happens, recommended}`` option
    dict (the ``decisions`` report's ``options`` column shape, #2369) → its
    single-line display text.

    Shared by the CLI human table (:mod:`coord.commands.report`), this
    module's own CSV export, and the coord-tui Reports panel's Rust port of
    this same rule — so a ``kind: list`` column that happens to hold option
    dicts, rather than the far more common list of scalar strings every
    other report uses, renders as ``"<label>: <command>"`` on all three
    surfaces instead of a raw Python/JSON dict blob (#2369 review: every
    existing ``kind: list`` renderer only knew how to flatten a list of
    scalars). Falls back to ``key=value`` pairs for a dict that doesn't
    match the ``{label, command_or_action}`` shape, so an unrelated
    dict-valued list column — should one ever exist — still renders
    *something* readable rather than nothing.
    """
    label = option.get("label")
    command = option.get("command_or_action")
    if label and command:
        mark = "★ " if option.get("recommended") else ""
        return f"{mark}{label}: {command}"
    return ", ".join(f"{k}={v}" for k, v in option.items())


def _csv_cell(value: Any) -> str:
    """One row value → one CSV field.

    Composite values collapse into a single field rather than spilling into
    extra columns: lists (``machines``, ``test_verdicts``) join with ``"; "``,
    and dicts (``drive_exit``) render as ``key=value`` pairs joined the same
    way.  ``drive_exit.reason`` is embedded **verbatim** — commas, quotes and
    newlines and all — because `csv.writer` quotes and escapes it, and a
    round-trip through `csv.reader` has to return the original text (#1631's
    multi-line driver-exit reason is the regression fixture).  JSON-encoding
    the dict would have escaped that newline into a literal ``\\n`` and lost
    the round-trip.

    A list item that is itself a dict (the ``decisions`` report's
    ``options`` column, #2369) renders through :func:`format_option_cell`
    rather than ``_csv_scalar``'s ``str(value)`` fallback, which would emit
    a Python dict repr.
    """
    if isinstance(value, (list, tuple)):
        return "; ".join(
            format_option_cell(v) if isinstance(v, Mapping) else _csv_scalar(v)
            for v in value
        )
    if isinstance(value, Mapping):
        return "; ".join(f"{k}={_csv_scalar(v)}" for k, v in value.items())
    return _csv_scalar(value)


def _csv_comment(text: str) -> list[str]:
    """A note → its ``#``-prefixed line(s).  A note that itself spans lines
    gets one ``#`` per physical line, so no fragment can escape into the
    data and be parsed as a row."""
    lines = str(text).splitlines() or [""]
    return [f"# {line}" if line else "#" for line in lines]


def result_to_csv(result: "ReportResult | Mapping[str, Any]") -> str:
    """Serialise a :class:`ReportResult` (or its ``to_dict()`` form) as CSV.

    Shape:

    * leading ``#``-prefixed comment lines — the report id, the window, and
      **every** ``notes`` entry.  Notes are the derived anomalies and are the
      most valuable part of ``issue-activity``; they are not rows, and they
      must never silently vanish, so they ride along as comments that keep
      the file self-describing and still let it parse once ``#`` lines are
      skipped.
    * a header row, labelled from ``column_meta[].label`` (#1760) when
      present and from the raw column key otherwise.
    * one row per ``rows`` entry, raw values only.
    * ``totals`` (#1763), when the report has one, as a final row — flagged
      in the comments so nobody mistakes it for another data row.  Reports
      without a meaningful sum emit no such row and are unaffected.
    """
    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)

    columns = [str(c) for c in (data.get("columns") or [])]
    labels = {
        str(m.get("id")): str(m.get("label") or m.get("id"))
        for m in (data.get("column_meta") or [])
        if isinstance(m, Mapping)
    }
    window = data.get("window") or [None, None]

    comments: list[str] = [
        f"# report: {data.get('report_id')}",
        f"# window: {_iso(window[0])} to {_iso(window[1])}",
        f"# generated: {_iso(data.get('generated_at'))}",
    ]
    rows = list(data.get("rows") or [])
    comments.append(f"# rows: {len(rows)}")
    # The export is the report's own canonical row order — never a client's
    # transient sort (#1762), which is view state over one result set.
    comments.append("# order: the report's canonical row order")
    totals = data.get("totals")
    if isinstance(totals, Mapping):
        comments.append(
            "# totals: the final row is the grand total, not a data row "
            "(identity columns are blank)"
        )
    for note in data.get("notes") or []:
        comments.extend(_csv_comment(note))

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator=_CSV_LINE_TERMINATOR)
    writer.writerow([labels.get(c, c) for c in columns])
    for row in rows:
        row = row if isinstance(row, Mapping) else {}
        writer.writerow([_csv_cell(row.get(c)) for c in columns])
    if isinstance(totals, Mapping):
        writer.writerow([_csv_cell(totals.get(c)) for c in columns])

    header = "".join(line + _CSV_LINE_TERMINATOR for line in comments)
    return header + buf.getvalue()


def report_filename(result: "ReportResult | Mapping[str, Any]", ext: str) -> str:
    """``issue-activity-20260804-1130.<ext>`` — the suggested download name
    for *any* export format.

    Derived from the *result* (its window end), not from the wall clock, so
    the daemon's ``Content-Disposition`` and the panel's save-dialog
    suggestion agree for the same run — and shared by every
    ``<fmt>_filename`` below so ``csv``/``ndjson``/``md``/``xlsx`` name the
    same run identically apart from the extension.
    """
    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)
    window = data.get("window") or [None, None]
    stamp_at = window[1] if window[1] is not None else data.get("generated_at")
    try:
        stamp = datetime.fromtimestamp(float(stamp_at), tz=timezone.utc).strftime(
            "%Y%m%d-%H%M"
        )
    except (TypeError, ValueError):
        stamp = "unknown"
    report_id = re.sub(r"[^A-Za-z0-9._-]+", "-", str(data.get("report_id") or "report"))
    return f"{report_id}-{stamp}.{ext}"


def csv_filename(result: "ReportResult | Mapping[str, Any]") -> str:
    """``issue-activity-20260804-1130.csv`` — the suggested download name."""
    return report_filename(result, "csv")


# ── ndjson serialisation (#3472) ────────────────────────────────────────────
#
# One JSON object per line — the shape a downstream `jq`/`grep`/log-shipper
# pipeline wants, rather than one big array a consumer has to buffer whole.
# Meta lines (the report identity, notes, the totals row) are tagged with a
# leading-underscore key so a naive consumer that only wants data rows can
# filter them out (`jq 'select(has("_note") or has("_totals") or
# has("_meta") | not)'`) while a careful one can still recover them — the
# same "a note must never silently vanish" rule `result_to_csv` follows,
# applied to a format with no comment syntax of its own.
def _ndjson_line(obj: Mapping[str, Any]) -> str:
    return json.dumps(dict(obj), default=str, sort_keys=False)


def result_to_ndjson(result: "ReportResult | Mapping[str, Any]") -> str:
    """Serialise a :class:`ReportResult` as newline-delimited JSON.

    One line per data row (raw values, exactly the row dict the JSON
    encoding carries — never a display string), preceded by a ``_meta``
    line and any ``_note`` lines, and followed by a ``_totals`` line when
    the report has one.
    """
    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)
    window = data.get("window") or [None, None]
    lines = [
        _ndjson_line(
            {
                "_meta": True,
                "report_id": data.get("report_id"),
                "window": [window[0], window[1]],
                "generated_at": data.get("generated_at"),
            }
        )
    ]
    for note in data.get("notes") or []:
        lines.append(_ndjson_line({"_note": note}))
    for row in data.get("rows") or []:
        row = row if isinstance(row, Mapping) else {}
        lines.append(_ndjson_line(row))
    totals = data.get("totals")
    if isinstance(totals, Mapping):
        lines.append(_ndjson_line({"_totals": True, **dict(totals)}))
    return "".join(line + "\n" for line in lines)


def ndjson_filename(result: "ReportResult | Mapping[str, Any]") -> str:
    return report_filename(result, "ndjson")


# ── markdown serialisation (#3472) ──────────────────────────────────────────
#
# A table for pasting into a GitHub issue/PR comment or a chat post — the
# CLI already renders a *display* table (`coord.commands.report._render_table`)
# but that one calls `_relative_time`, which is a function of the wall clock
# at render time and would make the daemon's and the CLI's bytes disagree
# the moment they run a second apart. This renders the same *raw* values
# `result_to_csv` does, timestamps as absolute UTC, so two callers asking
# for the same result get byte-identical markdown.
def _md_escape(text: str) -> str:
    # Pipes and newlines would otherwise break out of the cell/table.
    return str(text).replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")


def _md_cell(value: Any, meta: Mapping[str, Any] | None = None) -> str:
    if value is None:
        return ""
    kind = (meta or {}).get("kind")
    if kind == "timestamp":
        return _md_escape(_iso(value))
    if kind == "money":
        try:
            return f"${float(value):.4f}"
        except (TypeError, ValueError):
            return _md_escape(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        if not value:
            return ""
        return _md_escape(
            "; ".join(
                format_option_cell(v) if isinstance(v, Mapping) else _csv_scalar(v)
                for v in value
            )
        )
    if isinstance(value, Mapping):
        return _md_escape(
            "; ".join(f"{k}={_csv_scalar(v)}" for k, v in value.items())
        )
    return _md_escape(_csv_scalar(value))


def result_to_md(result: "ReportResult | Mapping[str, Any]") -> str:
    """Serialise a :class:`ReportResult` as a markdown table plus notes.

    ``# <report_id>`` heading, the window as sub-text, a pipe table with
    ``column_meta[].label`` headers (falling back to the raw column key,
    same as :func:`result_to_csv`), an optional bolded totals row, and a
    trailing ``## Notes`` list — nothing here vanishes silently, same rule
    as the CSV comment block.
    """
    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)
    columns = [str(c) for c in (data.get("columns") or [])]
    meta_by_id = {
        str(m.get("id")): m
        for m in (data.get("column_meta") or [])
        if isinstance(m, Mapping)
    }
    labels = [
        str((meta_by_id.get(c) or {}).get("label") or c) for c in columns
    ]
    window = data.get("window") or [None, None]
    rows = list(data.get("rows") or [])
    totals = data.get("totals")

    lines = [
        f"# {data.get('report_id')}",
        "",
        f"Window: {_iso(window[0])} to {_iso(window[1])}  ",
        f"Generated: {_iso(data.get('generated_at'))}  ",
        f"Rows: {len(rows)}",
        "",
    ]
    if columns:
        lines.append("| " + " | ".join(_md_escape(h) for h in labels) + " |")
        lines.append("| " + " | ".join("---" for _ in columns) + " |")
        for row in rows:
            row = row if isinstance(row, Mapping) else {}
            lines.append(
                "| "
                + " | ".join(
                    _md_cell(row.get(c), meta_by_id.get(c)) for c in columns
                )
                + " |"
            )
        if isinstance(totals, Mapping):
            lines.append(
                "| "
                + " | ".join(
                    f"**{_md_cell(totals.get(c), meta_by_id.get(c)) or '&nbsp;'}**"
                    for c in columns
                )
                + " |"
            )
    else:
        lines.append("(no columns)")

    if data.get("notes"):
        lines.append("")
        lines.append("## Notes")
        for note in data["notes"]:
            lines.append(f"- {_md_escape(note)}")

    return "\n".join(lines) + "\n"


def md_filename(result: "ReportResult | Mapping[str, Any]") -> str:
    return report_filename(result, "md")


# ── xlsx serialisation (#3472) ──────────────────────────────────────────────
#
# The one export format with an optional dependency: `openpyxl` lives in the
# `reports-xlsx` extra (never base/server) so a caller who never asks for
# xlsx never pays for it. Cells are TYPED — a `money`/`int` column lands as
# an Excel number, a `timestamp` column as an Excel datetime, so a totals
# column can be SUM()'d and a date column sorted, rather than every cell
# landing as the same display string CSV would produce.
def _xlsx_cell(value: Any, meta: Mapping[str, Any] | None = None) -> Any:
    """One raw row value -> one openpyxl-writable cell value."""
    if value is None:
        return None
    kind = (meta or {}).get("kind")
    if kind == "timestamp":
        try:
            # openpyxl rejects timezone-aware datetimes outright — Excel's
            # datetime type has no timezone concept, so this is the UTC
            # wall-clock reading, not a silent shift.
            return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(
                tzinfo=None
            )
        except (TypeError, ValueError):
            return str(value)
    if kind == "money":
        try:
            return float(value)
        except (TypeError, ValueError):
            return str(value)
    if kind == "int":
        try:
            return int(value)
        except (TypeError, ValueError):
            return str(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, (list, tuple)):
        if not value:
            return ""
        return "; ".join(
            format_option_cell(v) if isinstance(v, Mapping) else _csv_scalar(v)
            for v in value
        )
    if isinstance(value, Mapping):
        return "; ".join(f"{k}={_csv_scalar(v)}" for k, v in value.items())
    return str(value)


#: Fixed stamp used in place of "now" everywhere `result_to_xlsx` would
#: otherwise embed a save-time timestamp: `openpyxl` stamps
#: `docProps/core.xml` (`created`/`modified`) and every zip entry's
#: `date_time` with the wall-clock time *at save*, at one-second
#: resolution — so two saves of the identical report that straddle a
#: second boundary produce different bytes (#3500). Pinning both to this
#: constant (the oldest timestamp the zip format can represent) makes
#: `result_to_xlsx` a pure function of its input: identical reports produce
#: byte-identical files, so they can be diffed.
_XLSX_FIXED_STAMP = datetime(1980, 1, 1, 0, 0, 0)


_XLSX_FIXED_STAMP_ISO = "1980-01-01T00:00:00Z"

# ISO 8601 datetime pattern used by openpyxl in docProps/core.xml.
_ISO_DATETIME_RE = re.compile(
    rb"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
)


def _zero_xlsx_zip_timestamps(data: bytes) -> bytes:
    """Rewrite every zip entry's `date_time` in a saved `.xlsx` to the fixed
    stamp, and normalise timestamps embedded in ``docProps/core.xml``.

    openpyxl ignores a pinned ``wb.properties.modified`` and writes
    ``datetime.now()`` at save time, so the zip-entry rewrite alone is not
    sufficient — the XML content itself must be normalised too (#3500)."""
    stamp = _XLSX_FIXED_STAMP.timetuple()[:6]
    fixed_iso = _XLSX_FIXED_STAMP_ISO.encode()
    src = io.BytesIO(data)
    dst = io.BytesIO()
    with (
        zipfile.ZipFile(src, "r") as zin,
        zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout,
    ):
        for item in zin.infolist():
            payload = zin.read(item.filename)
            if item.filename == "docProps/core.xml":
                payload = _ISO_DATETIME_RE.sub(fixed_iso, payload)
            info = zipfile.ZipInfo(item.filename, date_time=stamp)
            info.compress_type = item.compress_type
            info.external_attr = item.external_attr
            zout.writestr(info, payload)
    return dst.getvalue()


def result_to_xlsx(result: "ReportResult | Mapping[str, Any]") -> bytes:
    """Serialise a :class:`ReportResult` as an ``.xlsx`` workbook.

    One ``Report`` sheet: a header row (``column_meta[].label``, same
    fallback rule as CSV/markdown), one typed row per result row, and — when
    the report has one — a bolded totals row. A second ``Notes`` sheet
    carries the report id, window, generated-at stamp and every ``notes``
    entry, one per line, so nothing rides invisibly the way it would in a
    CSV comment a spreadsheet app hides by default.

    Raises :class:`XlsxExtraMissingError` — never a bare
    ``ModuleNotFoundError`` — when ``openpyxl`` (the ``reports-xlsx``
    extra) is not installed.
    """
    try:
        from openpyxl import Workbook  # noqa: PLC0415
        from openpyxl.styles import Font  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        raise XlsxExtraMissingError(
            "format=xlsx needs the 'reports-xlsx' extra, which is not "
            "installed (missing 'openpyxl').\n"
            "  Install it with:  pip install 'code-coordinator[reports-xlsx]'"
        ) from exc

    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)
    columns = [str(c) for c in (data.get("columns") or [])]
    meta_by_id = {
        str(m.get("id")): m
        for m in (data.get("column_meta") or [])
        if isinstance(m, Mapping)
    }
    labels = [
        str((meta_by_id.get(c) or {}).get("label") or c) for c in columns
    ]
    rows = list(data.get("rows") or [])
    totals = data.get("totals")

    wb = Workbook()
    # openpyxl otherwise stamps docProps/core.xml with wall-clock "now" at
    # save, which makes two saves of the same report byte-unequal whenever
    # they straddle a second boundary (#3500). Pin both to a fixed stamp so
    # `result_to_xlsx` is a pure function of `result`.
    wb.properties.created = _XLSX_FIXED_STAMP
    wb.properties.modified = _XLSX_FIXED_STAMP
    sheet = wb.active
    sheet.title = "Report"
    if columns:
        sheet.append(labels)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for row in rows:
            row = row if isinstance(row, Mapping) else {}
            sheet.append(
                [_xlsx_cell(row.get(c), meta_by_id.get(c)) for c in columns]
            )
        if isinstance(totals, Mapping):
            sheet.append(
                [_xlsx_cell(totals.get(c), meta_by_id.get(c)) for c in columns]
            )
            for cell in sheet[sheet.max_row]:
                cell.font = Font(bold=True)

    notes_sheet = wb.create_sheet("Notes")
    window = data.get("window") or [None, None]
    notes_sheet.append(["report_id", data.get("report_id")])
    notes_sheet.append(["window_start", _iso(window[0])])
    notes_sheet.append(["window_end", _iso(window[1])])
    notes_sheet.append(["generated_at", _iso(data.get("generated_at"))])
    notes_sheet.append([])
    notes_sheet.append(["notes"])
    for note in data.get("notes") or []:
        notes_sheet.append([note])

    buf = io.BytesIO()
    wb.save(buf)
    return _zero_xlsx_zip_timestamps(buf.getvalue())


def xlsx_filename(result: "ReportResult | Mapping[str, Any]") -> str:
    return report_filename(result, "xlsx")


@dataclass(frozen=True)
class ExportFormat:
    """One non-JSON export encoding — the CLI's ``--format`` and the
    daemon's / dashboard's ``?format=`` both dispatch through this single
    table (:data:`EXPORT_FORMATS`) rather than each hardcoding its own
    ``if fmt == "csv": ... elif fmt == "xlsx": ...`` chain, so a new format
    only ever gets added in one place and the two surfaces cannot drift on
    what formats exist or what each one is called.
    """

    id: str
    media_type: str
    binary: bool
    serialize: Callable[["ReportResult | Mapping[str, Any]"], "str | bytes"]
    filename: Callable[["ReportResult | Mapping[str, Any]"], str]


#: Every export encoding besides the default ``json``. Shared by
#: ``coord.commands.report`` (CLI) and every HTTP surface
#: (``coord/serve_app.py``, ``coord/dashboard/server.py``) so "what formats
#: exist, and what does each one need" is answered exactly once (#3472).
EXPORT_FORMATS: dict[str, ExportFormat] = {
    "csv": ExportFormat(
        id="csv",
        media_type="text/csv; charset=utf-8",
        binary=False,
        serialize=result_to_csv,
        filename=csv_filename,
    ),
    "ndjson": ExportFormat(
        id="ndjson",
        media_type="application/x-ndjson; charset=utf-8",
        binary=False,
        serialize=result_to_ndjson,
        filename=ndjson_filename,
    ),
    "md": ExportFormat(
        id="md",
        media_type="text/markdown; charset=utf-8",
        binary=False,
        serialize=result_to_md,
        filename=md_filename,
    ),
    "xlsx": ExportFormat(
        id="xlsx",
        media_type=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        binary=True,
        serialize=result_to_xlsx,
        filename=xlsx_filename,
    ),
}


# ── public export (#3474) ──────────────────────────────────────────────────
#
# "Public" means OUTSIDE the fleet: someone evaluating the tool, or marketing
# material quoting "cost per merged issue". That audience must never see a
# private repo's name, an issue title, or an issue number — only the repos an
# operator has explicitly named in `reporting.public.allowlist_repos`
# (:class:`coord.config.PublicReportingConfig`) may appear verbatim; every
# other repo's rows are redacted into one aggregate "private repo" row.
#
# Three pieces, same separation of concerns as the rest of this module:
# `redact_report_for_public` is the **pure** fold (a `ReportResult` + an
# allowlist in, a redacted `ReportResult` out — no config load, no I/O, unit
# tests against a fixture result); `run_public_export` is the runner (loads
# the allowlist off `coordinator.yml`, runs the report, redacts, and refuses
# to produce a cost-bearing number with no stated basis); `result_to_public_
# html` is the one new serialisation — a self-contained static HTML page,
# sibling to `result_to_csv`/`result_to_xlsx` but never fed an
# un-redacted result.

#: The one row every non-allowlisted repo's rows collapse into.
PUBLIC_PRIVATE_REPO_LABEL = "private repo"


class PublicExportError(ReportError):
    """A public export was refused — not a bad request against the report
    engine itself (the report ran fine), but a redaction-policy refusal:
    today, only "this report carries a cost figure but no basis/coverage
    note survived redaction" (#3474: "a public number with no stated basis
    is not produced"). The CLI and the daemon both turn this into a clean
    error, never a traceback — same convention as :class:`ReportError`,
    which this subclasses."""


def _public_row_identity_columns(
    report: ReportDef | None, columns: Sequence[str]
) -> tuple[str | None, str | None, str | None]:
    """Which of *columns* hold a row's repo / issue / title, for redaction.

    Prefers the report's own declared :class:`RowIdentity` (#2454) — the
    SAME per-row identity the coord-tui panel's "View on Board" navigation
    reads, per #2096's "one question, one answer": this must not grow a
    second, independently-drifting idea of which column is "the repo".
    Falls back to the ``repo``/``issue``/``title`` names every report in
    this module uses by convention, for a report that declares no
    ``row_identity`` at all (``drive-queue-status``, ``decisions``, ...) or
    when called with ``report=None`` (a bare ``ReportResult`` fixture).

    This identifies only the row's OWN ``(repo, issue)`` — it says nothing
    about ``"repo#issue"``-shaped cross-references a row may *embed* in a
    ``list``/``text`` column (``queue-outcomes``' ``issues``, ``decisions``'
    ``downstream``, ``drive-queue-status``'s ``after``). Those are scrubbed
    separately by :func:`_redact_repo_issue_refs`, run over every row
    regardless of whether this function found a repo column at all.
    """
    if report is not None and report.row_identity is not None:
        repo_col: str | None = report.row_identity.repo_column
        issue_col: str | None = report.row_identity.issue_column
    else:
        repo_col = "repo" if "repo" in columns else None
        issue_col = "issue" if "issue" in columns else None
    title_col = "title" if "title" in columns else None
    return repo_col, issue_col, title_col


def _redact_repo_issue_refs(value: Any, allowed: frozenset[str]) -> Any:
    """Scrub ``"repo#issue"``-shaped strings naming a non-allowlisted repo
    out of *value* (#3474 review).

    Targets exactly the shape :func:`coord.drive_queue.entry_key` produces
    and :func:`coord.drive_queue.parse_key` parses back — the cross-
    reference strings ``queue-outcomes``' ``issues``, ``decisions``'
    ``downstream`` and ``drive-queue-status``'s ``after`` columns embed for
    OTHER rows/entries, which a row's own ``(repo, issue)`` redaction (see
    :func:`_public_row_identity_columns`) never inspects. A list value has
    each matching, non-allowlisted element replaced with
    :data:`PUBLIC_PRIVATE_REPO_LABEL` (count preserved, identity dropped);
    every non-matching element (a plain machine name, an option dict, ...)
    passes through untouched so this never disturbs a column that merely
    happens to also be ``kind: list``. Anything other than a list (a lone
    string, ``None``, ...) passes through untouched — ``repo``/``issue``/
    ``title`` are already handled by the row-identity path, and a free-text
    column (``why``, ``last_reason``) can embed a private name in prose no
    regex here safely disambiguates from an unrelated word.
    """
    if not isinstance(value, list):
        return value
    from coord.drive_queue import parse_key  # noqa: PLC0415

    out: list[Any] = []
    for item in value:
        if isinstance(item, str):
            parsed = parse_key(item)
            if parsed is not None and parsed[0] not in allowed:
                out.append(PUBLIC_PRIVATE_REPO_LABEL)
                continue
        out.append(item)
    return out


def _redact_row_repo_issue_refs(
    row: Mapping[str, Any],
    columns: Sequence[str],
    column_meta: Mapping[str, Mapping[str, Any]],
    allowed: frozenset[str],
) -> dict[str, Any]:
    """Apply :func:`_redact_repo_issue_refs` to every ``kind: list`` column
    of *row*. Run over EVERY row — kept, dropped-into-the-private-bucket, or
    (when the report has no row identity at all) the only pass a row gets —
    so a cross-reference embedded in an otherwise-kept row can never survive
    redaction unscrubbed (#3474 review)."""
    out = dict(row)
    for c in columns:
        if (column_meta.get(c) or {}).get("kind") == "list":
            out[c] = _redact_repo_issue_refs(out.get(c), allowed)
    return out


def _accumulate_private_row(
    bucket: dict[str, Any],
    row: Mapping[str, Any],
    columns: Sequence[str],
    column_meta: Mapping[str, Mapping[str, Any]],
    skip: frozenset[str],
) -> None:
    """Fold one redacted row into the running "private repo" aggregate.

    ``int``/``money`` columns sum (a count or a dollar figure is still
    honest once aggregated); ``list`` columns union (so e.g. a redacted
    ``machines`` column still names real machines, which are fleet
    infrastructure, not private repo data); every other kind — ``title`` by
    construction, plus any ``text``/``enum``/``timestamp`` column this
    report happens to carry — blanks to ``None`` rather than guessing at a
    sane aggregate, since "first value wins" would silently pick one
    private repo's value to represent all of them.

    *column_meta* is the wire ``to_dict()`` shape (plain ``dict`` per
    column, keyed by ``id``), not :class:`ColumnMeta` instances — this fold
    runs identically whether the result came from an in-process
    :func:`run_report` or an already-JSON-decoded daemon response.
    """
    for c in columns:
        if c in skip:
            continue
        meta = column_meta.get(c) or {}
        kind = meta.get("kind")
        value = row.get(c)
        if kind in ("int", "money"):
            try:
                total = float(bucket.get(c) or 0.0) + float(value or 0.0)
            except (TypeError, ValueError):
                bucket.setdefault(c, None)
                continue
            bucket[c] = int(total) if kind == "int" else total
        elif kind == "list":
            existing = list(bucket.get(c) or [])
            for v in value or ():
                if v not in existing:
                    existing.append(v)
            bucket[c] = existing
        else:
            bucket.setdefault(c, None)


def _redact_notes(notes: Sequence[str], private_names: frozenset[str]) -> list[str]:
    """Drop any note that names one of *private_names* verbatim.

    Free-text notes (:func:`_derive_notes`'s anomalies are keyed
    ``f"{repo}#{issue}: ..."``) are the one place a redacted repo's name
    could otherwise leak straight back into a "redacted" export. The #3471
    cost-basis/coverage note names no repo at all, so it always survives
    this filter untouched — which is exactly the "carries the cost basis +
    coverage... verbatim" requirement.

    Over-redacting (dropping a note whose text merely CONTAINS a private
    repo's name, e.g. as a substring of an unrelated word) is the safe
    failure mode for a PUBLIC export — unlike every other report note,
    there is no second chance to catch a leak here.
    """
    if not private_names:
        return list(notes)
    return [
        note
        for note in notes
        if not any(name and name in note for name in private_names)
    ]


def redact_report_for_public(
    result: "ReportResult | Mapping[str, Any]",
    *,
    allowed_repos: Iterable[str],
    report: ReportDef | None = None,
) -> dict[str, Any]:
    """Redact *result* for sharing outside the fleet (#3474).

    **Pure** — no config load, no I/O; *allowed_repos* is the caller's
    already-resolved allowlist (:func:`run_public_export` loads it off
    ``coordinator.yml``). Accepts a :class:`ReportResult` OR its
    ``to_dict()`` shape (same convention as ``result_to_csv`` et al) and
    always returns the wire dict — this is what lets the SAME redaction run
    in-process (:func:`run_public_export`) or client-side over an
    already-fetched daemon response (``coord report export --public`` on a
    thin client never needs a second, DB-backed redaction path).

    Every row whose repo (per :func:`_public_row_identity_columns`) is not
    in *allowed_repos* is dropped from the output and folded into a single
    aggregate :data:`PUBLIC_PRIVATE_REPO_LABEL` row (see
    :func:`_accumulate_private_row`); its issue/title columns, when the
    report has them, are blanked to ``None``. Rows about an allowlisted
    repo pass through **restricted to the result's own declared
    ``columns``** — any extra per-row key (``first_event_at``, the raw
    ``session_name``, ...) is dropped unconditionally, allowlisted or not,
    so a field nobody has audited against this policy can never leak
    through it even for a named repo. EVERY row — kept, folded into the
    private bucket, or (no row identity) passed through as-is — also has
    :func:`_redact_row_repo_issue_refs` applied first, so a ``"repo#issue"``
    cross-reference embedded in a ``list`` column (``decisions``'
    ``downstream``, ``drive-queue-status``'s ``after``, ``queue-outcomes``'
    ``issues``) naming a different, non-allowlisted repo cannot ride along
    inside an otherwise-kept row (#3474 review).

    A report with no per-row repo identity at all (no declared
    ``row_identity`` and no conventional ``repo`` column — ``queue-
    outcomes``' period/bucket aggregates, or the release parity matrix,
    keyed by a single ``repo`` *parameter* rather than a per-row repo) has
    nothing a ROW-identity redaction can act on; its rows still get the
    same "``columns``-only" trim PLUS the :func:`_redact_row_repo_issue_refs`
    scrub below, and its notes are left untouched since nothing here can
    tell whether free text names a private repo.
    """
    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)
    allowed = frozenset(allowed_repos)
    columns = [str(c) for c in (data.get("columns") or [])]
    column_meta = {
        str(m.get("id")): m
        for m in (data.get("column_meta") or [])
        if isinstance(m, Mapping)
    }
    repo_col, issue_col, title_col = _public_row_identity_columns(report, columns)

    if repo_col is None or repo_col not in columns:
        rows = [
            _redact_row_repo_issue_refs(
                {c: (row or {}).get(c) for c in columns}, columns, column_meta, allowed
            )
            for row in (data.get("rows") or [])
        ]
        data["rows"] = rows
        return data

    skip = frozenset(c for c in (repo_col, issue_col, title_col) if c)
    kept_rows: list[dict[str, Any]] = []
    private_bucket: dict[str, Any] = {}
    private_names: set[str] = set()
    had_private = False
    for row in data.get("rows") or []:
        raw_row = {c: (row or {}).get(c) for c in columns}
        raw_row = _redact_row_repo_issue_refs(raw_row, columns, column_meta, allowed)
        repo_value = raw_row.get(repo_col)
        if repo_value in allowed:
            kept_rows.append(raw_row)
            continue
        had_private = True
        if repo_value:
            private_names.add(str(repo_value))
        _accumulate_private_row(private_bucket, raw_row, columns, column_meta, skip)

    if had_private:
        private_bucket[repo_col] = PUBLIC_PRIVATE_REPO_LABEL
        if issue_col:
            private_bucket[issue_col] = None
        if title_col:
            private_bucket[title_col] = None
        kept_rows.append(private_bucket)

    data["rows"] = kept_rows
    data["notes"] = _redact_notes(data.get("notes") or [], frozenset(private_names))
    return data


def load_public_allowlist() -> frozenset[str]:
    """The fleet's ``reporting.public.allowlist_repos``, best-effort.

    Inverse stance from :func:`_load_pricing`: THAT seam falls back to
    built-in pricing defaults when ``coordinator.yml`` cannot be loaded,
    because a wrong price estimate is recoverable. A public export has no
    such safe non-empty fallback — a config that fails to load returns the
    EMPTY allowlist, i.e. "redact everything", the only default a PUBLIC
    export can fail closed on.
    """
    try:
        from coord.config import load, resolve_config_path  # noqa: PLC0415

        cfg = load(resolve_config_path())
        return frozenset(cfg.reporting.public.allowlist_repos)
    except Exception:  # noqa: BLE001 — fail CLOSED: unreadable config => redact everything
        return frozenset()


def has_cost_columns(column_meta: Iterable[Mapping[str, Any]]) -> bool:
    """Does any entry of a wire ``column_meta`` list carry a non-empty
    ``basis`` (#3471) — i.e. is this result's dollar figure a cost column
    at all? Shared by :func:`run_public_export` and the CLI's client-side
    redaction path so both apply the exact same "refuse an unstated public
    cost number" rule (#2096: one question, one answer)."""
    return any((m.get("basis") or "") for m in column_meta)


def has_basis_note(notes: Iterable[str]) -> bool:
    """Did the #3471 standard cost-basis/coverage note survive redaction?
    Shared the same way as :func:`has_cost_columns`."""
    return any(str(n).startswith("Cost basis:") for n in notes)


def assert_public_export_allowed(redacted: Mapping[str, Any], report_id: str) -> None:
    """Raise :class:`PublicExportError` when *redacted* carries a cost
    column but no basis/coverage note survived redaction (#3474: "a public
    number with no stated basis is not produced"). The ONE place this rule
    is enforced — :func:`run_public_export` and ``coord report export
    --public``'s client-side path both call this, rather than each
    re-deriving the same check.
    """
    column_meta = redacted.get("column_meta") or []
    notes = redacted.get("notes") or []
    if has_cost_columns(column_meta) and not has_basis_note(notes):
        raise PublicExportError(
            f"report {report_id!r} carries a cost figure but no cost-basis/"
            "coverage note survived redaction — refusing to produce a public "
            "number with no stated basis (#3474)."
        )


def run_public_export(
    report_id: str,
    params: Mapping[str, Any] | None = None,
    *,
    allowed_repos: Iterable[str] | None = None,
    **injected: Any,
) -> dict[str, Any]:
    """Run *report_id*, then redact it for public sharing (#3474).

    ``allowed_repos`` is a test/caller seam; ``None`` (the normal case)
    resolves it off the loaded ``coordinator.yml`` via
    :func:`load_public_allowlist`. ``**injected`` passes straight through
    to :func:`run_report` (mirrors every ``run_*``'s own test seams, e.g.
    an injected ``fetch=``).

    Raises :class:`PublicExportError` via :func:`assert_public_export_allowed`
    when the report carries a cost column (``column_meta[].basis`` set,
    #3471) but no basis/coverage note survived redaction.
    """
    report = REPORTS.get(report_id)
    if report is None:
        raise UnknownReportError(
            f"unknown report {report_id!r} — known reports: "
            f"{', '.join(sorted(REPORTS))}"
        )
    result = run_report(report_id, params, **injected)
    allowed = load_public_allowlist() if allowed_repos is None else frozenset(allowed_repos)
    redacted = redact_report_for_public(result, allowed_repos=allowed, report=report)
    assert_public_export_allowed(redacted, report_id)
    return redacted


def _public_html_escape(value: Any) -> str:
    import html as _html  # noqa: PLC0415 — only this function needs it

    return _html.escape("" if value is None else str(value), quote=True)


#: Minimal, dependency-free port of ``reports.html``'s own
#: ``buildSeriesData``/``buildChartOption`` (#2271/#3473) — same two chart
#: shapes (`group_by is None`: one point per row; `group_by` set: a pivot,
#: cells summed, an empty cell is 0), kept in lockstep deliberately so a
#: screenshot of this page and of the live dashboard for the same
#: `ReportResult` never disagree. Reads the inlined `REPORT` blob this
#: module writes below — no fetch, no build step, so the page still renders
#: its chart offline once the (pinned, CDN) echarts script has loaded once.
_PUBLIC_CHART_JS = """
function buildSeriesData(chart, rows) {
  if (!chart.group_by) {
    const categories = rows.map((r) => r[chart.x]);
    const series = chart.series.map((s) => ({
      name: s.label,
      type: chart.kind === 'sparkline' ? 'line' : chart.kind,
      data: rows.map((r) => Number(r[s.column]) || 0),
      showSymbol: chart.kind !== 'sparkline',
    }));
    return { categories, series };
  }
  const categories = [];
  const seenX = new Set();
  for (const r of rows) {
    const x = r[chart.x];
    if (!seenX.has(x)) { seenX.add(x); categories.push(x); }
  }
  const groups = [];
  const seenG = new Set();
  for (const r of rows) {
    const g = r[chart.group_by];
    if (!seenG.has(g)) { seenG.add(g); groups.push(g); }
  }
  const template = chart.series[0];
  const series = groups.map((g) => {
    const data = categories.map((x) => {
      let sum = 0;
      for (const r of rows) {
        if (r[chart.group_by] === g && r[chart.x] === x) sum += Number(r[template.column]) || 0;
      }
      return sum;
    });
    return { name: String(g), type: chart.kind === 'sparkline' ? 'line' : chart.kind, data, showSymbol: chart.kind !== 'sparkline' };
  });
  return { categories, series };
}
(function () {
  const chart = REPORT.chart;
  const rows = REPORT.result.rows;
  const { categories, series } = buildSeriesData(chart, rows);
  const el = echarts.init(document.getElementById('chart'), null, { renderer: 'canvas' });
  el.setOption({
    backgroundColor: 'transparent',
    textStyle: { color: '#c9d1d9' },
    title: chart.title ? { text: chart.title, textStyle: { color: '#e6edf3', fontSize: 13 } } : undefined,
    legend: series.length > 1 ? { textStyle: { color: '#8b949e' } } : undefined,
    grid: { top: 36, bottom: 32, left: 48, right: 16 },
    xAxis: { type: 'category', data: categories, axisLabel: { color: '#8b949e' }, axisLine: { lineStyle: { color: '#30363d' } } },
    yAxis: { type: 'value', name: chart.y_label || undefined, axisLabel: { color: '#8b949e' }, axisLine: { lineStyle: { color: '#30363d' } }, splitLine: { lineStyle: { color: '#21262d' } } },
    series,
  });
})();
"""


def result_to_public_html(result: "ReportResult | Mapping[str, Any]") -> str:
    """Self-contained static HTML for a #3474 public export.

    Takes an ALREADY-REDACTED result (:func:`run_public_export`'s return,
    or a caller's own :func:`redact_report_for_public` call) — this
    function does no redaction itself; it only renders. The report id,
    window, table (``columns``/``column_meta``/``rows``/``totals``) and
    EVERY ``notes`` entry — the basis/coverage note included, verbatim —
    are inlined as plain HTML text, so the page is readable with no
    JavaScript at all. A declared ``chart`` (#2271) adds one further,
    OPTIONAL piece: a pinned-CDN ECharts ``<script>`` plus the minimal
    renderer in :data:`_PUBLIC_CHART_JS`, reading the SAME inlined data —
    never a second copy, and never required for the table/notes to render.
    """
    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)
    columns = [str(c) for c in (data.get("columns") or [])]
    meta_by_id = {
        str(m.get("id")): m
        for m in (data.get("column_meta") or [])
        if isinstance(m, Mapping)
    }
    labels = [str((meta_by_id.get(c) or {}).get("label") or c) for c in columns]
    rows = list(data.get("rows") or [])
    window = data.get("window") or [None, None]

    header_html = "".join(f"<th>{_public_html_escape(l)}</th>" for l in labels)
    body_rows_html = []
    for row in rows:
        row = row if isinstance(row, Mapping) else {}
        cells = "".join(
            f"<td>{_public_html_escape(_csv_cell(row.get(c)))}</td>" for c in columns
        )
        body_rows_html.append(f"<tr>{cells}</tr>")

    totals = data.get("totals")
    totals_html = ""
    if isinstance(totals, Mapping):
        cells = "".join(
            f"<td>{_public_html_escape(_csv_cell(totals.get(c)))}</td>" for c in columns
        )
        totals_html = f"<tfoot><tr>{cells}</tr></tfoot>"

    notes_html = "".join(
        f"<li>{_public_html_escape(n)}</li>" for n in (data.get("notes") or [])
    )

    chart = data.get("chart")
    chart_html = ""
    if isinstance(chart, Mapping) and chart.get("kind") in CHART_KINDS:
        payload = json.dumps(
            {"result": {"rows": rows}, "chart": dict(chart)},
            default=str,
            sort_keys=False,
        )
        # #3474 review: `json.dumps` does not escape `/`, so a row value
        # containing a literal `</script>` (an allowlisted repo's issue
        # title is attacker-/contributor-controlled and rendered here raw)
        # would otherwise break out of the inline `<script>` block below and
        # inject arbitrary markup into a page whose whole purpose is to be
        # handed to an audience OUTSIDE the trust boundary. Escaping every
        # `<` as its JS unicode escape is valid inside both a JS string
        # literal's source text and a bare numeric/object literal, and
        # un-does the ONE character that can open a new HTML tag — so this
        # also neutralises `<!--`/`<script`/`<style` breakouts, not just
        # `</script>`.
        payload = payload.replace("<", "\\u003c")
        chart_html = (
            '<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.1/'
            'dist/echarts.min.js"></script>\n'
            '<div id="chart" style="width:100%;height:360px"></div>\n'
            f"<script>\nconst REPORT = {payload};\n{_PUBLIC_CHART_JS}\n</script>\n"
        )

    report_id = _public_html_escape(data.get("report_id"))
    generated = _public_html_escape(_iso(data.get("generated_at")))
    window_html = _public_html_escape(f"{_iso(window[0])} to {_iso(window[1])}")

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        f"<title>coord public report — {report_id}</title>"
        "<style>"
        "body{font-family:-apple-system,system-ui,sans-serif;background:#0d1117;"
        "color:#c9d1d9;padding:16px;line-height:1.5}"
        "table{border-collapse:collapse;width:100%;font-size:0.9em}"
        "th,td{border-bottom:1px solid #30363d;padding:6px 8px;text-align:left}"
        "tfoot td{font-weight:600;border-top:2px solid #30363d}"
        "li{color:#d29922}"
        "</style></head><body>"
        f"<h1>coord public report — {report_id}</h1>"
        f"<p>window: {window_html} &middot; generated: {generated}</p>"
        + chart_html
        + "<table><thead><tr>" + header_html + "</tr></thead><tbody>"
        + "".join(body_rows_html) + "</tbody>" + totals_html + "</table>"
        + "<h2>Notes</h2><ul>" + notes_html + "</ul>"
        + "</body></html>\n"
    )


def public_html_filename(result: "ReportResult | Mapping[str, Any]") -> str:
    """``issue-cost-20260804-1130.public.html`` — the suggested download
    name, sharing :func:`report_filename`'s stamp logic with a ``.public``
    marker so it can never be confused with an un-redacted export of the
    same run."""
    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)
    return report_filename(data, "public.html")


def public_csv_filename(result: "ReportResult | Mapping[str, Any]") -> str:
    """Same ``.public`` marker as :func:`public_html_filename`, for the CSV
    half of the same export."""
    data = result.to_dict() if isinstance(result, ReportResult) else dict(result)
    return report_filename(data, "public.csv")


# ── release parity matrix (#3488) ──────────────────────────────────────────
#
# vimcode shipped Win-GUI with no visible menu bar and no window controls —
# a regression from two individually-correct fixes (quadraui#1199 plus
# #1200) — and nothing at release time looked. This report is the "looked":
# combine quadraui's Tier-1 conformance-runner matrix (per feature x
# platform, independent of any one release) with THIS release's Tier-2
# smoke-lane results (per platform, at one SHA — the same observations
# `coord release gate` grades) into one table, so "supported on platform X"
# reads as a generated fact rather than a belief.
#
# Reuses :class:`coord.release_gate.LaneResult` for the Tier-2 half rather
# than a second, independently-drifting lane-result shape (#2085 "one
# question, one answer") — this report and `coord release gate` can never
# quote a different verdict for the same lane observation.


@dataclass(frozen=True)
class Tier1FeatureSupport:
    """One quadraui conformance-runner verdict: does *platform* support
    *feature* at all — independent of any particular release SHA (Tier 1).
    Distinct from :class:`coord.release_gate.LaneResult` (Tier 2), which is
    pass/fail for a whole lane at one commit, not per-feature."""

    feature: str
    platform: str
    supported: bool
    detail: str = ""


def _tier1_cell(entry: "Tier1FeatureSupport | None") -> str:
    if entry is None:
        return "no Tier-1 data"
    return "supported" if entry.supported else "unsupported"


def _tier2_cell(entry: "ReleaseGateLaneResult | None") -> str:
    if entry is None:
        return "no Tier-2 data"
    if entry.unavailable:
        # #3510: a locked/absent GUI session or missing display — distinct
        # from an app-bug "fail", same label `coord release gate` itself
        # uses (one question, one answer, #2085).
        return "unavailable"
    return "pass" if entry.passed else "fail"


def fold_release_parity_matrix(
    repo: str,
    *,
    tier1: Sequence[Tier1FeatureSupport],
    lane_results: Sequence["ReleaseGateLaneResult"],
    generated_at: float,
) -> ReportResult:
    """Fold Tier-1 feature support + Tier-2 lane results into the #3488
    parity matrix for *repo*: one row per feature, one column per platform,
    each cell naming both tiers' verdict ("supported / pass").

    Pure — every input is already fetched; see :func:`run_release_parity_matrix`
    for the seam that supplies real data (today: both default to empty,
    since neither a quadraui Tier-1 feed nor a persisted Tier-2 lane-result
    store exists yet outside this report's own fixtures — a tracked
    follow-up, out of #3488's file scope. An empty feed degrades to a matrix
    that says so in ``notes``, never a crash or a silently-omitted half.
    """
    platforms = sorted({e.platform for e in tier1} | {lr.lane for lr in lane_results})
    features = sorted({e.feature for e in tier1})

    tier1_by = {(e.feature, e.platform): e for e in tier1}
    # #2096/#2085: pick the LATEST observation per lane, the exact rule
    # `coord.release_gate._lane_step` applies when grading the gate itself —
    # so this table can never show a different lane verdict than the gate
    # that just ran against the same *lane_results*.
    tier2_by_platform: dict[str, "ReleaseGateLaneResult"] = {}
    for lr in lane_results:
        current = tier2_by_platform.get(lr.lane)
        if current is None or (lr.checked_at or 0.0) >= (current.checked_at or 0.0):
            tier2_by_platform[lr.lane] = lr

    columns = ["feature", *platforms]
    column_meta = [ColumnMeta(id="feature", label="Feature", kind="text", weight=1.5)]
    column_meta += [ColumnMeta(id=p, label=p, kind="text") for p in platforms]

    rows: list[dict[str, Any]] = []
    for feature in features:
        row: dict[str, Any] = {"feature": feature}
        for platform in platforms:
            row[platform] = (
                f"{_tier1_cell(tier1_by.get((feature, platform)))} / "
                f"{_tier2_cell(tier2_by_platform.get(platform))}"
            )
        rows.append(row)

    notes: list[str] = []
    if not tier1:
        notes.append(
            "No Tier-1 (quadraui conformance-runner) data supplied — every "
            "cell's Tier-1 half reads 'no Tier-1 data' until that feed is "
            "wired (tracked follow-up, out of #3488's file scope)."
        )
    if not lane_results:
        notes.append(
            "No Tier-2 (release-gate lane) results supplied — every cell's "
            "Tier-2 half reads 'no Tier-2 data'."
        )
    else:
        missing_platforms = sorted(set(platforms) - set(tier2_by_platform))
        if missing_platforms:
            notes.append(
                "No Tier-2 lane result for: " + ", ".join(missing_platforms)
            )
    if not rows:
        notes.append(f"No Tier-1 feature rows for {repo!r} — matrix is empty.")

    return ReportResult(
        report_id=RELEASE_PARITY_MATRIX_ID,
        generated_at=generated_at,
        window=(generated_at, generated_at),
        columns=columns,
        rows=rows,
        notes=notes,
        column_meta=column_meta,
    )


def _default_tier1_fetch(repo: str) -> list[Tier1FeatureSupport]:  # noqa: ARG001
    """No production quadraui Tier-1 feed exists yet — degrades to empty so
    the report still renders its Tier-2-only half rather than failing
    outright (tracked follow-up, out of #3488's file scope)."""
    return []


def _default_lane_results_fetch(repo: str) -> list["ReleaseGateLaneResult"]:  # noqa: ARG001
    """No persisted Tier-2 lane-result store exists yet — degrades to empty,
    same stance as :func:`_default_tier1_fetch`."""
    return []


def _validate_release_parity_repo_param(value: str) -> None:
    if not value:
        raise ReportError("release-parity-matrix requires a 'repo' parameter")


def run_release_parity_matrix(
    repo: str,
    *,
    now: float | None = None,
    tier1_fetch: "Callable[[str], Sequence[Tier1FeatureSupport]] | None" = None,
    lane_results_fetch: "Callable[[str], Sequence[ReleaseGateLaneResult]] | None" = None,
) -> ReportResult:
    """Entry point registered in :data:`REPORTS`. ``tier1_fetch``/
    ``lane_results_fetch`` are test seams (mirrors every other ``run_*``'s
    own ``fetch=`` seam) — a caller with a fixture of lane results (#3488
    acceptance: "the parity matrix renders for vimcode from a fixture of
    lane results") passes ``lane_results_fetch=lambda repo: FIXTURE``
    directly rather than needing a real Tier-2 store wired up first.
    """
    _validate_release_parity_repo_param(repo)
    generated_at = time.time() if now is None else float(now)
    tier1 = list((tier1_fetch or _default_tier1_fetch)(repo))
    lane_results = list((lane_results_fetch or _default_lane_results_fetch)(repo))
    return fold_release_parity_matrix(
        repo, tier1=tier1, lane_results=lane_results, generated_at=generated_at,
    )


RELEASE_PARITY_MATRIX_ID = "release-parity-matrix"

RELEASE_PARITY_MATRIX = ReportDef(
    id=RELEASE_PARITY_MATRIX_ID,
    title="Release Parity Matrix",
    description=(
        "#3488: feature x platform support for a release, combining "
        "quadraui's Tier-1 conformance-runner matrix with this release's "
        "Tier-2 smoke-lane results (the same observations `coord release "
        "gate` grades) — so 'supported on platform X' is a generated fact, "
        "not a belief."
    ),
    params=(
        ReportParam(
            id="repo",
            label="Repo",
            kind="text",
            default="",
            help="Coord-local repo name (as declared under coordinator.yml's repos:).",
            validate=_validate_release_parity_repo_param,
        ),
    ),
    run=run_release_parity_matrix,
    group="Quality and health",
)


REPORTS: dict[str, ReportDef] = {
    ISSUE_ACTIVITY.id: ISSUE_ACTIVITY,
    COMPLETED.id: COMPLETED,
    DRIVE_QUEUE_STATUS.id: DRIVE_QUEUE_STATUS,
    DECISIONS.id: DECISIONS,
    USAGE.id: USAGE,
    QUEUE_OUTCOMES.id: QUEUE_OUTCOMES,
    TREND.id: TREND,
    ISSUE_COST.id: ISSUE_COST,
    SCORECARD.id: SCORECARD,
    DEPRECATED_ROUTES.id: DEPRECATED_ROUTES,
    RELEASE_PARITY_MATRIX.id: RELEASE_PARITY_MATRIX,
}


def catalogue() -> dict[str, Any]:
    """The wire shape of ``GET /report`` — everything #1741 needs to build a
    report picker and its parameter form without hardcoding anything."""
    return {"reports": [REPORTS[rid].to_dict() for rid in sorted(REPORTS)]}


def run_report(
    report_id: str,
    params: Mapping[str, Any] | None = None,
    **injected: Any,
) -> ReportResult:
    """Look up, validate, run.  Raises :class:`UnknownReportError` /
    :class:`ReportError` — never a traceback for a bad request."""
    report = REPORTS.get(report_id)
    if report is None:
        raise UnknownReportError(
            f"unknown report {report_id!r} — known reports: "
            f"{', '.join(sorted(REPORTS))}"
        )
    resolved = resolve_params(report, params)
    return report.run(**resolved, **injected)
