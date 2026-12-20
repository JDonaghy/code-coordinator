"""Tests for the merged-partial follow-through disposition."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from coord import board_doctor_followthrough as ft
from coord.config import ConfigError, _parse_board_doctor, _parse_board_doctor_repo_config
from coord.drive_queue import QueueEntry
from coord.models import BoardDoctorRepoConfig, Machine
from coord.milestone_order import parse_work_order

EPIC_BODY = """Epic body.

## Work order
- #100
- #101  {after: #100}

## Notes
keep me
"""


def _partial(**overrides) -> ft.PartialMerge:
    base = dict(
        repo_name="claude-coordinator",
        issue_number=101,
        title="Do A and B",
        body="Do A. Do B.",
        resolution_text="partial — B remains",
        review_findings="none",
        merged_diff="+a",
        pr_number=900,
        epic_number=50,
        epic_body=EPIC_BODY,
        milestone="M1",
        claude_md="rules",
    )
    base.update(overrides)
    return ft.PartialMerge(**base)


class FakeWriter:
    def __init__(self, epic_body: str = EPIC_BODY) -> None:
        self.next_number = 200
        self.created: list[dict] = []
        self.children: list[tuple[int, int, tuple[int, ...]]] = []
        self.bodies: dict[int, str] = {50: epic_body}
        self.closed: list[tuple[int, str]] = []
        self.comments: list[tuple[int, str]] = []

    def create_issue(self, repo_name, *, title, body, milestone):
        number = self.next_number
        self.next_number += 1
        self.created.append(dict(number=number, title=title, body=body, milestone=milestone))
        return number

    def add_child(self, repo_name, *, epic, child, after):
        self.children.append((epic, child, tuple(after)))

    def get_issue_body(self, repo_name, number):
        return self.bodies[number]

    def set_issue_body(self, repo_name, number, body):
        self.bodies[number] = body

    def close_issue(self, repo_name, number, *, comment):
        self.closed.append((number, comment))

    def comment_issue(self, repo_name, number, *, body):
        self.comments.append((number, body))

    @property
    def wrote_anything(self) -> bool:
        return (
            bool(self.created or self.children or self.closed or self.comments)
            or self.bodies[50] != EPIC_BODY
        )


class Sinks:
    def __init__(self) -> None:
        self.alerts: list[tuple[str, str]] = []
        self.pages: list[tuple[str, str]] = []
        self.records: list[dict] = []
        self.prompts: list[str] = []


def _plan_leg(sinks: Sinks, plan: dict | str):
    def leg(prompt: str) -> ft.PlanLegResult:
        sinks.prompts.append(prompt)
        out = plan if isinstance(plan, str) else f"Here is the plan:\n```json\n{json.dumps(plan)}\n```"
        return ft.PlanLegResult(assignment_id="plan-abc", output=out)
    return leg


def _run(partial, plan, writer=None, sinks=None, **kw):
    sinks = sinks or Sinks()
    writer = writer or FakeWriter()
    disp = ft.run_followthrough(
        partial,
        plan_leg=_plan_leg(sinks, plan),
        writer=writer,
        alert=lambda s, b: sinks.alerts.append((s, b)),
        page=lambda s, b: sinks.pages.append((s, b)),
        record=sinks.records.append,
        **kw,
    )
    return disp, writer, sinks


HAPPY_PLAN = {
    "items": [
        {"item": "A", "verified_still_missing": False, "evidence": "coord/a.py:10"},
        {"item": "B", "verified_still_missing": True, "evidence": "no b() anywhere"},
    ],
    "follow_ups": [
        {"key": "b1", "title": "Implement B core", "body": "Core of B.",
         "after": ["#100"], "files": ["coord/b.py"], "capability": "gtk"},
        {"key": "b2", "title": "Wire B into CLI", "body": "CLI.", "after": ["b1"],
         "milestone": "M2"},
    ],
}


def test_happy_path_writes_links_orders_and_closes() -> None:
    disp, writer, sinks = _run(_partial(), HAPPY_PLAN)

    assert disp.action == ft.ACTION_FILED
    assert disp.follow_ups == [200, 201]
    assert disp.plan_leg_assignment_id == "plan-abc"
    # Issues created with the follow-through marker and milestone fallback.
    assert [c["title"] for c in writer.created] == ["Implement B core", "Wire B into CLI"]
    assert writer.created[0]["milestone"] == "M1"
    assert writer.created[1]["milestone"] == "M2"
    assert all(ft.is_followthrough_product(c["body"]) for c in writer.created)
    assert "coord/b.py" in writer.created[0]["body"]
    assert "capability: gtk" in writer.created[0]["body"]
    # Linked under the epic with resolved `after` edges.
    assert writer.children == [(50, 200, (100,)), (50, 201, (200,))]
    # Work order regenerated, existing rows and other sections preserved.
    wo = parse_work_order(writer.bodies[50])
    assert wo.issue_numbers == (100, 101, 200, 201)
    assert wo.node(101).after == (100,)
    assert wo.node(201).after == (200,)
    assert "keep me" in writer.bodies[50]
    # Original closed with what landed and each successor.
    [(closed, comment)] = writer.closed
    assert closed == 101
    assert "A — coord/a.py:10" in comment
    assert "#200 — Implement B core" in comment and "#201 — Wire B into CLI" in comment
    # Recorded once, with the plan-leg id and follow-ups.
    [rec] = sinks.records
    assert rec["action"] == ft.ACTION_FILED
    assert rec["follow_ups"] == [200, 201]
    assert rec["plan_leg_assignment_id"] == "plan-abc"
    assert rec["key"] == "claude-coordinator#101"
    assert not sinks.alerts and not sinks.pages


def test_plan_leg_prompt_carries_every_input() -> None:
    _, _, sinks = _run(_partial(), HAPPY_PLAN)
    [prompt] = sinks.prompts
    for needle in ("Do A. Do B.", "partial — B remains", "+a", "Parent epic #50", "rules",
                   "READ-ONLY"):
        assert needle in prompt


def test_over_cap_plan_alerts_and_writes_nothing() -> None:
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [{"key": str(i), "title": f"t{i}", "body": ""} for i in range(3)],
    }
    disp, writer, sinks = _run(_partial(), plan, cap=2)
    assert disp.action == ft.ACTION_REJECTED
    assert any("over the per-issue cap of 2" in r for r in disp.reasons)
    assert not writer.wrote_anything
    assert len(sinks.alerts) == 1 and "rejected" in sinks.alerts[0][0]
    assert sinks.records[0]["action"] == ft.ACTION_REJECTED


def test_cross_backend_plan_alerts_and_writes_nothing() -> None:
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [{"key": "x", "title": "Port B to gtk and tui", "body": "both"}],
    }
    disp, writer, sinks = _run(_partial(), plan, backends=("gtk", "tui", "cocoa"))
    assert disp.action == ft.ACTION_REJECTED
    assert any("crosses backends (gtk, tui)" in r for r in disp.reasons)
    assert not writer.wrote_anything
    assert len(sinks.alerts) == 1


def test_after_declared_in_work_order_but_not_sub_issues_rejects_before_any_write() -> None:
    """#3945 review: `_splice_epic_checklists` would later splice the SAME
    `after` edge into `## Sub-issues` too, and `parse_sub_issues` requires
    it declared WITHIN that section — rejecting here, before any follow-up
    issue is created, beats hard-failing mid-write and orphaning one."""
    body = (
        "## Sub-issues\n"
        "- #100\n\n"
        "## Work order\n"
        "- #100\n"
        "- #101  {after: #100}\n"
    )
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "New piece", "body": "Do it.", "after": ["#101"]},
        ],
    }
    # `issue_number` overridden away from the default 101 so the `after`
    # target under test (`#101`, declared in `## Work order` but not
    # `## Sub-issues`) doesn't also collide with the parent's own self-
    # pointing check (#4079a) — the two are deliberately different hazards.
    disp, writer, sinks = _run(
        _partial(issue_number=902, epic_body=body), plan, writer=FakeWriter(body),
    )

    assert disp.action == ft.ACTION_REJECTED
    assert any(
        "not its ## Sub-issues section" in r for r in disp.reasons
    ), disp.reasons
    # Nothing was created/linked/closed — rejected before any write, not
    # mid-write after orphaning a follow-up (`wrote_anything` isn't used
    # here: it compares against the module-level `EPIC_BODY` fixture,
    # which this test's custom *body* deliberately is not).
    assert writer.created == [] and writer.children == [] and writer.closed == []
    assert len(sinks.alerts) == 1


def test_after_declared_in_both_sections_is_accepted() -> None:
    body = (
        "## Sub-issues\n"
        "- #100\n\n"
        "## Work order\n"
        "- #100\n"
    )
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "New piece", "body": "Do it.", "after": ["#100"]},
        ],
    }
    disp, writer, _ = _run(_partial(epic_body=body), plan, writer=FakeWriter(body))

    assert disp.action == ft.ACTION_FILED
    from coord.milestone_order import parse_sub_issues

    new_body = writer.bodies[50]
    assert parse_sub_issues(new_body).issue_numbers == (100, 200)
    assert parse_work_order(new_body).issue_numbers == (100, 200)


def test_after_edge_to_closed_issue_is_dropped_not_rejected() -> None:
    """#4293 (claude-coordinator#4282's own shape): an `after` target that
    is CLOSED is already satisfied — :func:`drop_satisfied_after_edges` drops
    it from every follow-up before `validate_plan` ever runs, so the plan
    files instead of the whole thing being rejected over #4270 not being
    declared in the epic's `## Work order`."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "Piece A", "body": "A.", "after": ["#4270"]},
            {"key": "b", "title": "Piece B", "body": "B.", "after": ["#4270"]},
            {"key": "c", "title": "Piece C", "body": "C.", "after": ["#4270"]},
        ],
    }
    disp, writer, sinks = _run(
        _partial(), plan, issue_closed=lambda n: n == 4270,
    )

    assert disp.action == ft.ACTION_FILED
    assert len(writer.created) == 3
    # The dropped edge never reaches the writer at all.
    assert all(after == () for _epic, _child, after in writer.children)
    assert any(
        "4270" in r and "dropped" in r for r in disp.reasons
    ), disp.reasons
    assert not sinks.alerts


def test_after_edge_to_open_undeclared_issue_still_rejects() -> None:
    """The #4293 drop is specific to CLOSED targets — an edge to an issue
    `issue_closed` reports as still open is left for `validate_plan` to
    require declared, exactly as before."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "Piece A", "body": "A.", "after": ["#999"]},
        ],
    }
    disp, writer, sinks = _run(
        _partial(), plan, issue_closed=lambda n: False,
    )

    assert disp.action == ft.ACTION_REJECTED
    assert any("not declared" in r for r in disp.reasons), disp.reasons
    assert not writer.wrote_anything
    # A genuinely rejected plan still escalates with the plan text (#4293).
    assert len(sinks.alerts) == 1
    assert "[still missing] B" in sinks.alerts[0][1]


def test_cross_backend_check_inert_without_backend_rule() -> None:
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [{"key": "x", "title": "Port B to gtk and tui", "body": "both"}],
    }
    disp, _, _ = _run(_partial(), plan)
    assert disp.action == ft.ACTION_FILED


@pytest.mark.parametrize(
    ("follow_up", "needle"),
    [
        ({"key": "x", "title": "t", "body": "", "after": ["#999"]}, "not declared"),
        ({"key": "x", "title": "t", "body": "", "after": ["later"]}, "earlier follow-up key"),
        ({"key": "x", "title": "t", "body": "", "epic": 77}, "epic #77 does not exist"),
        ({"key": "x", "title": "t", "body": "", "milestone": "Nope"}, "milestone 'Nope'"),
    ],
)
def test_invalid_references_reject(follow_up, needle) -> None:
    plan = {"items": [{"item": "B", "verified_still_missing": True}], "follow_ups": [follow_up]}
    disp, writer, sinks = _run(
        _partial(), plan,
        epic_exists=lambda n: n == 50, milestone_exists=lambda m: m in {"M1", "M2"},
    )
    assert disp.action == ft.ACTION_REJECTED
    assert any(needle in r for r in disp.reasons), disp.reasons
    assert not writer.wrote_anything and len(sinks.alerts) == 1


def test_all_landed_closes_with_no_follow_ups() -> None:
    plan = {"items": [{"item": "B", "verified_still_missing": False, "evidence": "b.py:3"}],
            "follow_ups": []}
    disp, writer, sinks = _run(_partial(), plan)
    assert disp.action == ft.ACTION_ALL_LANDED
    assert writer.created == [] and writer.children == []
    assert writer.bodies[50] == EPIC_BODY
    [(closed, comment)] = writer.closed
    assert closed == 101 and "B — b.py:3" in comment
    assert sinks.records[0]["action"] == ft.ACTION_ALL_LANDED
    assert not sinks.alerts


def test_missing_items_without_follow_ups_reject() -> None:
    plan = {"items": [{"item": "B", "verified_still_missing": True}], "follow_ups": []}
    disp, writer, _ = _run(_partial(), plan)
    assert disp.action == ft.ACTION_REJECTED
    assert not writer.wrote_anything


def test_depth_limit_pages_and_never_dispatches_plan_leg() -> None:
    body = "Remainder.\n\n" + ft.FOLLOWTHROUGH_MARKER.format(issue=42)
    disp, writer, sinks = _run(_partial(body=body), HAPPY_PLAN)
    assert disp.action == ft.ACTION_DEPTH_PAGED
    assert sinks.prompts == []
    assert len(sinks.pages) == 1 and not sinks.alerts
    assert not writer.wrote_anything
    assert sinks.records[0]["action"] == ft.ACTION_DEPTH_PAGED


def test_dry_run_renders_plan_without_writing_or_recording() -> None:
    disp, writer, sinks = _run(_partial(), HAPPY_PLAN, dry_run=True)
    assert disp.dry_run and disp.action == ft.ACTION_FILED
    assert "[still missing] B" in disp.rendered_plan
    assert "[b2] Wire B into CLI" in disp.rendered_plan
    assert not writer.wrote_anything
    assert sinks.records == [] and sinks.alerts == [] and sinks.pages == []


def test_dry_run_rejected_plan_does_not_alert() -> None:
    plan = {"items": [{"item": "B", "verified_still_missing": True}],
            "follow_ups": [{"key": str(i), "title": f"t{i}", "body": ""} for i in range(3)]}
    disp, _, sinks = _run(_partial(), plan, cap=1, dry_run=True)
    assert disp.action == ft.ACTION_REJECTED
    assert sinks.alerts == [] and sinks.records == []


def test_unparseable_plan_alerts() -> None:
    disp, writer, sinks = _run(_partial(), "I could not decide.")
    assert disp.action == ft.ACTION_PLAN_FAILED
    assert not writer.wrote_anything and len(sinks.alerts) == 1


def test_malformed_epic_work_order_rejects() -> None:
    bad = "## Work order\n- #100 {bogus: 1}\n"
    disp, writer, _ = _run(_partial(epic_body=bad), HAPPY_PLAN, writer=FakeWriter(bad))
    assert disp.action == ft.ACTION_REJECTED
    assert any("does not parse" in r for r in disp.reasons)
    assert writer.created == []


def test_write_failure_alerts_with_partial_progress() -> None:
    class Boom(FakeWriter):
        def add_child(self, repo_name, *, epic, child, after):
            raise RuntimeError("gh down")

    disp, writer, sinks = _run(_partial(), HAPPY_PLAN, writer=Boom())
    assert disp.action == ft.ACTION_WRITE_FAILED
    assert disp.follow_ups == [200]
    assert writer.closed == []
    assert "#200" in sinks.alerts[0][1]


# ── Idempotent resume / dedupe (#4007) ──────────────────────────────────────

_SINGLE_PLAN = {
    "items": [{"item": "B", "verified_still_missing": True, "evidence": "no b()"}],
    "follow_ups": [
        {"key": "b1", "title": "Implement B core", "body": "Core of B.", "after": ["#100"]},
    ],
}


def test_write_failed_disposition_records_resumable_evidence() -> None:
    """The very scenario from the quadraui#2419 incident: `create_issue`
    confirms but `add_child`'s link never does. The write-failed
    disposition's recorded evidence must carry enough to resume without
    asking the plan leg again or re-creating #200."""
    class Boom(FakeWriter):
        def add_child(self, repo_name, *, epic, child, after):
            raise RuntimeError("add_sub_issue returned without error but parent reads None")

    disp, writer, sinks = _run(_partial(), _SINGLE_PLAN, writer=Boom())
    assert disp.action == ft.ACTION_WRITE_FAILED
    assert disp.follow_up_keys == {"b1": 200}
    [rec] = sinks.records
    [evidence_item] = [
        e for e in rec["evidence"] if e.startswith(ft.PENDING_FOLLOWTHROUGH_EVIDENCE_PREFIX)
    ]
    payload = json.loads(evidence_item[len(ft.PENDING_FOLLOWTHROUGH_EVIDENCE_PREFIX):])
    resumed_plan = ft.plan_from_jsonable(payload["plan"])
    assert [fu.key for fu in resumed_plan.follow_ups] == ["b1"]
    assert payload["follow_up_keys"] == {"b1": 200}


def test_resumed_write_failure_alert_reports_reused_child_not_none() -> None:
    """A resumed attempt that fails writing AGAIN must not claim "Filed so
    far: none" — #200 is already confirmed via the recorded resume state,
    not freshly created THIS run, so the alert has to read it off
    `follow_up_keys`, not `follow_ups`."""
    class StillBoom(FakeWriter):
        def add_child(self, repo_name, *, epic, child, after):
            raise RuntimeError("gh down again")

    plan = ft.parse_plan(json.dumps(_SINGLE_PLAN))
    coverage = ft.FollowThroughCoverage(
        pending=ft.PendingFollowThrough(plan=plan, follow_up_keys={"b1": 200}),
    )
    disp, writer, sinks = _run(
        _partial(), _SINGLE_PLAN, writer=StillBoom(), coverage=coverage,
    )
    assert disp.action == ft.ACTION_WRITE_FAILED
    assert disp.follow_ups == []  # nothing freshly created this run
    assert disp.follow_up_keys == {"b1": 200}
    assert "#200" in sinks.alerts[0][1]
    assert "none" not in sinks.alerts[0][1]


def test_resume_reuses_recorded_child_retries_link_and_closes() -> None:
    """The next sweep, given the recorded state from the test above: no new
    plan leg dispatch, no new `create_issue` — only the link retried, then
    close (#4007 acceptance)."""
    plan = ft.parse_plan(json.dumps(_SINGLE_PLAN))
    coverage = ft.FollowThroughCoverage(
        pending=ft.PendingFollowThrough(plan=plan, follow_up_keys={"b1": 200}),
    )
    disp, writer, sinks = _run(_partial(), _SINGLE_PLAN, coverage=coverage)

    assert sinks.prompts == []  # plan leg never dispatched on resume
    assert writer.created == []  # #200 is reused, never re-created
    assert disp.action == ft.ACTION_FILED
    assert disp.follow_up_keys == {"b1": 200}
    assert writer.children == [(50, 200, (100,))]
    [(closed, comment)] = writer.closed
    assert closed == 101
    assert "#200 — Implement B core" in comment
    assert sinks.records[0]["action"] == ft.ACTION_FILED


def test_covering_open_pr_short_circuits_before_planning() -> None:
    """An open PR already carrying a closing keyword for the parent: file
    nothing, don't even dispatch a plan leg (#4007 acceptance)."""
    coverage = ft.FollowThroughCoverage(covering_pr=2439)
    disp, writer, sinks = _run(_partial(), HAPPY_PLAN, coverage=coverage)

    assert disp.action == ft.ACTION_ALREADY_COVERED
    assert sinks.prompts == []
    assert not writer.wrote_anything
    assert any("#2439" in r for r in disp.reasons)
    assert sinks.records[0]["action"] == ft.ACTION_ALREADY_COVERED
    assert not sinks.alerts and not sinks.pages


def test_covering_pr_takes_priority_over_pending() -> None:
    """A covering PR wins even when a pending resume state also exists —
    remediation already in flight beats resuming a stale attempt."""
    plan = ft.parse_plan(json.dumps(_SINGLE_PLAN))
    coverage = ft.FollowThroughCoverage(
        covering_pr=2439,
        pending=ft.PendingFollowThrough(plan=plan, follow_up_keys={"b1": 200}),
    )
    disp, writer, sinks = _run(_partial(), _SINGLE_PLAN, coverage=coverage)
    assert disp.action == ft.ACTION_ALREADY_COVERED
    assert not writer.wrote_anything


def test_already_covered_by_dedupes_without_creating() -> None:
    """The plan leg naming an existing issue as already covering a slice
    (quadraui#2443's own body said so in prose; this is the structured
    counterpart the writer actually honors) links/orders that issue
    instead of filing a duplicate."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "Implement B core", "body": "Core of B.",
             "after": ["#100"], "already_covered_by": "#2440"},
        ],
    }
    disp, writer, sinks = _run(_partial(), plan)

    assert disp.action == ft.ACTION_FILED
    assert writer.created == []
    assert disp.deduped == {"a": 2440}
    assert disp.follow_up_keys == {"a": 2440}
    assert writer.children == [(50, 2440, (100,))]
    [(closed, comment)] = writer.closed
    assert "#2440 — Implement B core" in comment
    assert not sinks.alerts


def test_malformed_already_covered_by_rejects_before_any_write() -> None:
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [{"key": "a", "title": "t", "body": "", "already_covered_by": "nope"}],
    }
    disp, writer, sinks = _run(_partial(), plan)
    assert disp.action == ft.ACTION_REJECTED
    assert any("already_covered_by" in r for r in disp.reasons)
    assert writer.created == []


def test_already_covered_by_int_is_accepted() -> None:
    """The plan leg's own schema documents `epic` as a bare int; a plan
    leg spelling `already_covered_by` the same way must not hard-fail the
    whole plan into `ACTION_PLAN_FAILED`."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [{"key": "a", "title": "t", "body": "", "already_covered_by": 2440}],
    }
    disp, writer, sinks = _run(_partial(), plan)
    assert disp.action == ft.ACTION_FILED
    assert disp.deduped == {"a": 2440}


def test_already_covered_by_closed_issue_rejects_before_any_write() -> None:
    """A syntactically valid `already_covered_by` reference is not honoured
    on the plan leg's word alone — the referenced issue must independently
    read as open (quadraui#2440/#2443's own failure mode: a stale or wrong
    reference must not silently drop the remainder on the floor)."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [{"key": "a", "title": "t", "body": "", "already_covered_by": "#2440"}],
    }
    disp, writer, sinks = _run(_partial(), plan, covering_issue_open=lambda _n: False)
    assert disp.action == ft.ACTION_REJECTED
    assert any(
        "already_covered_by" in r and "open" in r for r in disp.reasons
    )
    assert writer.created == []


def test_fully_deduped_plan_filed_with_explicit_reason() -> None:
    """When every follow-up resolves via `already_covered_by`, nothing new
    is filed — `ACTION_FILED` still closes the parent (the remainder has
    somewhere to live), but the decision log must say so explicitly rather
    than reading like a bare "something was filed" claim."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "t", "body": "", "already_covered_by": "#2440"},
        ],
    }
    disp, writer, sinks = _run(_partial(), plan)
    assert disp.action == ft.ACTION_FILED
    assert disp.follow_ups == []
    assert any("already covered" in r for r in disp.reasons)


def test_deduped_follow_up_is_not_auto_queued(monkeypatch) -> None:
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    enqueue = Enqueue()
    ctx = ft.AutoQueueContext(machines=FLEET, enqueue=enqueue)
    plan = {
        "items": [{"item": "X", "verified_still_missing": True}],
        "follow_ups": [{"key": "a", "title": "t", "body": "", "already_covered_by": "#2440"}],
    }
    disp, writer, sinks = _run(_partial(), plan, auto_queue=ctx)
    assert disp.action == ft.ACTION_FILED
    assert enqueue.calls == []


def test_enabled_requires_env_fleet_and_repo(monkeypatch) -> None:
    repo = SimpleNamespace(board_doctor=SimpleNamespace(followthrough=True))
    cfg = SimpleNamespace(
        board_doctor=SimpleNamespace(followthrough=True), repo=lambda name: repo,
    )
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    assert ft.followthrough_enabled("r", cfg)
    monkeypatch.setenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, "1")
    assert not ft.followthrough_enabled("r", cfg)
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR)
    cfg.board_doctor.followthrough = False
    assert not ft.followthrough_enabled("r", cfg)
    cfg.board_doctor.followthrough = True
    repo.board_doctor.followthrough = False
    assert not ft.followthrough_enabled("r", cfg)


def test_config_parses_followthrough_switches() -> None:
    assert _parse_board_doctor(None).followthrough is True
    assert _parse_board_doctor(None).followthrough_cap == 5
    cfg = _parse_board_doctor({"followthrough": False, "followthrough_cap": 2})
    assert cfg.followthrough is False and cfg.followthrough_cap == 2
    with pytest.raises(ConfigError):
        _parse_board_doctor({"followthrough_cap": 0})
    with pytest.raises(ConfigError):
        _parse_board_doctor({"followthrough": "yes"})
    assert _parse_board_doctor_repo_config(None, 0).followthrough is True
    assert _parse_board_doctor_repo_config({"followthrough": False}, 0).followthrough is False
    with pytest.raises(ConfigError):
        _parse_board_doctor_repo_config({"followthrough": 1}, 0)


# ── Auto-queue ───────────────────────────────────────────────────────────────

REPO = "claude-coordinator"


def _machine(name: str, caps: list[str], *, repo_path: bool = True) -> Machine:
    return Machine(
        name=name, host=name, capabilities=caps, repos=[REPO],
        repo_paths={REPO: f"/src/{name}"} if repo_path else {},
    )


FLEET = [
    _machine("linuxbox", ["python", "rust"]),
    _machine("gtkbox", ["python", "gtk"]),
    _machine("macmini", ["python", "macos"]),
    _machine("winbox", ["python", "windows"]),
    _machine("macnopath", ["macos"], repo_path=False),
]


class Enqueue:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, repo_name, issue_number, **kwargs):
        self.calls.append(dict(repo=repo_name, issue=issue_number, **kwargs))
        return len(self.calls)


def _cfg(*, auto_queue: bool, followthrough: bool = True):
    repo = SimpleNamespace(board_doctor=BoardDoctorRepoConfig(
        followthrough=followthrough, followthrough_auto_queue=auto_queue,
    ))
    return SimpleNamespace(
        board_doctor=SimpleNamespace(followthrough=True),
        repo=lambda name: repo, machines=FLEET,
    )


def _single_follow_up_plan(capability: str | None, **extra) -> dict:
    fu = {"key": "a", "title": "Platform piece", "body": "Do it.", "after": ["#100"]}
    if capability is not None:
        fu["capability"] = capability
    fu.update(extra)
    return {
        "items": [{"item": "X", "verified_still_missing": True, "evidence": "none"}],
        "follow_ups": [fu],
    }


@pytest.mark.parametrize("capability, machine", [
    ("[gtk]", "gtkbox"), ("macos", "macmini"), ("[win]", "winbox"), ("windows", "winbox"),
])
def test_platform_follow_up_is_pinned_to_capable_machine(
    monkeypatch, capability, machine,
) -> None:
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    enqueue = Enqueue()
    ctx = ft.build_auto_queue_context(REPO, _cfg(auto_queue=True), enqueue=enqueue)
    assert ctx is not None
    disp, writer, sinks = _run(_partial(), _single_follow_up_plan(capability), auto_queue=ctx)
    assert disp.action == ft.ACTION_FILED
    assert enqueue.calls == [dict(
        repo=REPO, issue=200, machine=machine, after=[f"{REPO}#100"], position=None,
    )]
    assert disp.queued == {200: machine}
    assert sinks.records[-1]["queued"] == {"200": machine}
    assert not sinks.alerts


def test_unroutable_capability_alerts_and_is_not_queued(monkeypatch) -> None:
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    enqueue = Enqueue()
    ctx = ft.build_auto_queue_context(REPO, _cfg(auto_queue=True), enqueue=enqueue)
    disp, writer, sinks = _run(_partial(), _single_follow_up_plan("fpga"), auto_queue=ctx)
    # Still filed and the original still closed — only the queueing is refused.
    assert [c["number"] for c in writer.created] == [200]
    assert writer.closed and writer.closed[0][0] == 101
    assert enqueue.calls == []
    assert len(sinks.alerts) == 1
    assert "unroutable" in sinks.alerts[0][0]
    assert "'fpga'" in sinks.alerts[0][1]
    assert any("not queued" in r for r in sinks.records[-1]["reasons"])


def test_capability_machine_without_repo_checkout_is_not_capable() -> None:
    assert ft.capable_machines("macos", REPO, FLEET) == ["macmini"]
    assert ft.capable_machines("macos", "other-repo", FLEET) == []


def test_upstream_followup_after_edge_reaches_drive_queue_not_epic(monkeypatch) -> None:
    """#4457: the cross-repo ref `run_followthrough` injects into the
    follow-up's own `after` lands in the drive-queue `after=` list
    `auto_queue_follow_ups` builds (so the follow-up actually waits on it)
    but never in the epic's own Work order/`add_child` splice, which only
    ever records same-repo issue numbers."""
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    enqueue = Enqueue()
    ctx = ft.build_auto_queue_context(REPO, _cfg(auto_queue=True), enqueue=enqueue)
    assert ctx is not None

    def fake_process(final_message, *, repo_name, issue_number):
        return [_fake_upstream_outcome(number=9001, repo="quadraui")]

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        _UPSTREAM_PLAN,
        process_upstream_gaps=fake_process,
        auto_queue=ctx,
    )
    assert disp.action == ft.ACTION_FILED
    assert enqueue.calls == [dict(
        repo=REPO, issue=200, machine=None, after=["quadraui#9001"], position=None,
    )]
    assert writer.children == [(50, 200, ())]


def test_upstream_followup_after_edge_needs_no_epic() -> None:
    """A follow-up whose ONLY `after` edge is the injected cross-repo
    upstream ref is not rejected for "declares `after` edges but has no
    epic to record them in" (#4457) — that check exists for a same-repo
    edge, which DOES need an epic's Work order to record it in; a
    cross-repo ref is never spliced into any epic checklist at all (see
    `_write_follow_ups`), so it needs no epic either."""
    def fake_process(final_message, *, repo_name, issue_number):
        return [_fake_upstream_outcome(number=9001, repo="quadraui")]

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION, epic_number=None, epic_body=""),
        _UPSTREAM_PLAN,
        process_upstream_gaps=fake_process,
    )
    assert disp.action == ft.ACTION_FILED
    assert not any("no epic to record" in r for r in disp.reasons)
    assert writer.children == []


def test_auto_queue_off_files_but_never_queues(monkeypatch) -> None:
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    enqueue = Enqueue()
    ctx = ft.build_auto_queue_context(REPO, _cfg(auto_queue=False), enqueue=enqueue)
    assert ctx is None
    disp, writer, sinks = _run(_partial(), HAPPY_PLAN, auto_queue=ctx)
    assert [c["number"] for c in writer.created] == [200, 201]
    assert enqueue.calls == []
    assert disp.queued == {}


def test_auto_queue_requires_followthrough_itself(monkeypatch) -> None:
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    cfg = _cfg(auto_queue=True, followthrough=False)
    assert ft.build_auto_queue_context(REPO, cfg) is None


def test_after_edges_follow_the_plan_and_tail_append(monkeypatch) -> None:
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    enqueue = Enqueue()
    entries = [QueueEntry(repo=REPO, issue=101, position=3)]
    # The original's epic (50) is not the one draining → tail.
    ctx = ft.build_auto_queue_context(
        REPO, _cfg(auto_queue=True), entries=entries, draining_epic=77, enqueue=enqueue,
    )
    _run(_partial(), HAPPY_PLAN, auto_queue=ctx)
    assert enqueue.calls == [
        dict(repo=REPO, issue=200, machine="gtkbox", after=[f"{REPO}#100"], position=None),
        dict(repo=REPO, issue=201, machine=None, after=[f"{REPO}#200"], position=None),
    ]


def test_draining_epic_queues_at_original_position(monkeypatch) -> None:
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    enqueue = Enqueue()
    entries = [QueueEntry(repo=REPO, issue=101, position=3)]
    ctx = ft.build_auto_queue_context(
        REPO, _cfg(auto_queue=True), entries=entries, draining_epic=50, enqueue=enqueue,
    )
    _run(_partial(), HAPPY_PLAN, auto_queue=ctx)
    assert [c["position"] for c in enqueue.calls] == [3, 4]


def test_declared_capable_machine_is_preferred(monkeypatch) -> None:
    monkeypatch.delenv(ft.NO_FOLLOWTHROUGH_ENV_VAR, raising=False)
    fleet = FLEET + [_machine("gtkbox2", ["gtk"])]
    enqueue = Enqueue()
    ctx = ft.AutoQueueContext(machines=fleet, enqueue=enqueue)
    _run(_partial(), _single_follow_up_plan("gtk", machine="gtkbox2"), auto_queue=ctx)
    assert enqueue.calls[0]["machine"] == "gtkbox2"
    # A declared machine lacking the capability is overridden.
    enqueue2 = Enqueue()
    ctx2 = ft.AutoQueueContext(machines=fleet, enqueue=enqueue2)
    _run(_partial(), _single_follow_up_plan("gtk", machine="macmini"), auto_queue=ctx2)
    assert enqueue2.calls[0]["machine"] == "gtkbox"


def test_enqueue_failure_alerts_without_failing_disposition(monkeypatch) -> None:
    def boom(*_a, **_k):
        raise RuntimeError("daemon down")

    ctx = ft.AutoQueueContext(machines=FLEET, enqueue=boom)
    disp, writer, sinks = _run(_partial(), HAPPY_PLAN, auto_queue=ctx)
    assert disp.action == ft.ACTION_FILED
    assert writer.closed
    assert any("auto-queue failed" in s for s, _ in sinks.alerts)


def test_config_parses_followthrough_auto_queue() -> None:
    assert _parse_board_doctor_repo_config(None, 0).followthrough_auto_queue is False
    parsed = _parse_board_doctor_repo_config({"followthrough_auto_queue": True}, 0)
    assert parsed.followthrough_auto_queue is True
    with pytest.raises(ConfigError):
        _parse_board_doctor_repo_config({"followthrough_auto_queue": "yes"}, 0)


# ── Prose-preserving epic splice (#3945) ────────────────────────────────────


def test_splice_preserves_existing_row_prose_in_work_order() -> None:
    body = (
        "Epic body.\n\n"
        "## Work order\n"
        "- #100 — tranche 1 of #99: do the first half\n"
        "- #101  {after: #100} — tranche 2: do the rest\n\n"
        "## Notes\nkeep me\n"
    )
    disp, writer, _ = _run(_partial(epic_body=body), HAPPY_PLAN, writer=FakeWriter(body))

    assert disp.action == ft.ACTION_FILED
    new_body = writer.bodies[50]
    # Every pre-existing line survives byte-for-byte.
    assert "- #100 — tranche 1 of #99: do the first half" in new_body
    assert "- #101  {after: #100} — tranche 2: do the rest" in new_body
    assert "keep me" in new_body
    # The new rows are still structurally present and parse correctly.
    wo = parse_work_order(new_body)
    assert wo.issue_numbers == (100, 101, 200, 201)
    assert wo.node(201).after == (200,)


def test_splice_preserves_existing_checkbox_row_prose_in_work_order() -> None:
    """Same as the checkbox-free variant above, but for the `- [ ] #N —
    prose` shape `coord milestone add-child` actually writes today
    (#1061's checkbox is optional, not retired) — the splice must not
    require the epic to already be in the checkbox-free grammar."""
    body = (
        "Epic body.\n\n"
        "## Work order\n"
        "- [ ] #100 — tranche 1 of #99: do the first half\n"
        "- [x] #101  {after: #100} — tranche 2: do the rest\n\n"
        "## Notes\nkeep me\n"
    )
    disp, writer, _ = _run(_partial(epic_body=body), HAPPY_PLAN, writer=FakeWriter(body))

    assert disp.action == ft.ACTION_FILED
    new_body = writer.bodies[50]
    # Every pre-existing line survives byte-for-byte.
    assert "- [ ] #100 — tranche 1 of #99: do the first half" in new_body
    assert "- [x] #101  {after: #100} — tranche 2: do the rest" in new_body
    assert "keep me" in new_body
    wo = parse_work_order(new_body)
    assert wo.issue_numbers == (100, 101, 200, 201)
    assert wo.node(201).after == (200,)


def test_splice_preserves_prose_in_both_work_order_and_sub_issues() -> None:
    body = (
        "## Sub-issues\n"
        "- #100 — prose for the sub-issues list\n\n"
        "## Work order\n"
        "- #100 — different prose for the work order\n\n"
        "## Notes\nkeep me\n"
    )
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [{"key": "a", "title": "New piece", "body": "Do it.", "after": ["#100"]}],
    }
    disp, writer, _ = _run(_partial(epic_body=body), plan, writer=FakeWriter(body))

    assert disp.action == ft.ACTION_FILED
    new_body = writer.bodies[50]
    assert "- #100 — prose for the sub-issues list" in new_body
    assert "- #100 — different prose for the work order" in new_body
    assert "keep me" in new_body
    from coord.milestone_order import parse_sub_issues

    assert parse_sub_issues(new_body).issue_numbers == (100, 200)
    assert parse_work_order(new_body).issue_numbers == (100, 200)


def test_splice_is_idempotent_for_an_already_linked_node() -> None:
    body = "## Work order\n- #100 — keep this exact row\n- #200\n"
    disp, writer, _ = _run(_partial(epic_body=body), HAPPY_PLAN, writer=FakeWriter(body))
    assert disp.action == ft.ACTION_FILED
    new_body = writer.bodies[50]
    assert new_body.count("- #200") == 1
    assert "- #100 — keep this exact row" in new_body


def test_splice_appends_fresh_work_order_when_epic_has_neither_section() -> None:
    body = "Epic body with no checklist at all.\n"
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [{"key": "a", "title": "New piece", "body": "Do it."}],
    }
    disp, writer, _ = _run(_partial(epic_body=body), plan, writer=FakeWriter(body))
    assert disp.action == ft.ACTION_FILED
    wo = parse_work_order(writer.bodies[50])
    assert wo.issue_numbers == (200,)


def test_splice_preserves_trailing_newline() -> None:
    """`body.splitlines()` drops whether *body* ended in `\\n` — the splice
    must restore it rather than silently trimming a trailing newline on
    every write (#3945 review)."""
    from coord.board_doctor_followthrough import _splice_epic_checklists
    from coord.milestone_order import WorkOrderNode

    with_trailing = "## Work order\n- #100\n"
    result = _splice_epic_checklists(with_trailing, [WorkOrderNode(issue_number=200)])
    assert result.endswith("\n")

    without_trailing = "## Work order\n- #100"
    result = _splice_epic_checklists(without_trailing, [WorkOrderNode(issue_number=200)])
    assert not result.endswith("\n")


def test_splice_raises_on_a_cycle_introduced_by_the_new_rows() -> None:
    from coord.board_doctor_followthrough import _splice_epic_checklists
    from coord.milestone_order import WorkOrderError, WorkOrderNode

    # Two new rows that mutually depend on each other — the existing
    # section (just #100, no `after` at all) is fine on its own; the
    # cycle is entirely in the two spliced-in nodes.
    with pytest.raises(WorkOrderError):
        _splice_epic_checklists(
            "## Work order\n- #100\n",
            [
                WorkOrderNode(issue_number=300, after=(400,)),
                WorkOrderNode(issue_number=400, after=(300,)),
            ],
        )


# ── Real GitHub-backed writer (#3945) ───────────────────────────────────────


class _FakeGithubOps:
    """Records every call a :class:`ft.GitHubFollowThroughWriter` makes,
    standing in for :mod:`coord.github_ops` (never a real `gh` call)."""

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.sub_issues: list[tuple[str, int, int]] = []
        self.parents: dict[int, int] = {}
        #: #4378: the GraphQL fallback's own view of parentage — defaults
        #: to mirroring `parents` (an absent override), but a test can set
        #: an entry here to make the two sources disagree.
        self.bodies: dict[int, str] = {}
        self.closed: list[tuple[int, str]] = []
        self.states: dict[int, str] = {}
        self.next_number = 500

    def create_issue(self, repo, title, body, labels=None, milestone=None):
        number = self.next_number
        self.next_number += 1
        self.created.append(dict(
            repo=repo, number=number, title=title, body=body, milestone=milestone,
        ))
        self.bodies[number] = body
        self.states[number] = "open"
        return {"number": number, "url": f"https://x/{number}"}

    def add_sub_issue(self, repo, parent_number, child_number):
        self.sub_issues.append((repo, parent_number, child_number))
        self.parents[child_number] = parent_number

    def get_issue(self, repo, number):
        return {"number": number, "body": self.bodies.get(number, "")}

    def get_issue_parent(self, repo, number):
        parent = self.parents.get(number)
        return {"number": parent} if parent is not None else None

    def get_issue_state(self, repo, number):
        return self.states.get(number, "open")

    def update_issue_body(self, repo, number, body):
        self.bodies[number] = body

    def close_issue(self, repo, number, comment=None, force=False):
        self.closed.append((number, comment))
        self.states[number] = "closed"


def test_github_writer_routes_every_method_through_github_ops(monkeypatch) -> None:
    fake = _FakeGithubOps()
    monkeypatch.setattr("coord.github_ops.create_issue", fake.create_issue)
    monkeypatch.setattr("coord.github_ops.add_sub_issue", fake.add_sub_issue)
    monkeypatch.setattr("coord.github_ops.get_issue", fake.get_issue)
    monkeypatch.setattr("coord.github_ops.get_issue_parent", fake.get_issue_parent)
    monkeypatch.setattr("coord.github_ops.get_issue_state", fake.get_issue_state)
    monkeypatch.setattr("coord.github_ops.update_issue_body", fake.update_issue_body)
    monkeypatch.setattr("coord.github_ops.close_issue", fake.close_issue)

    writer = ft.GitHubFollowThroughWriter()
    fake.bodies[50] = "## Work order\n- #100\n"

    number = writer.create_issue(
        "acme/api", title="New piece", body="Do it.", milestone=None,
    )
    assert number == 500
    assert fake.created[0]["title"] == "New piece"

    writer.add_child("acme/api", epic=50, child=number, after=(100,))
    assert fake.sub_issues == [("acme/api", 50, 500)]

    assert writer.get_issue_body("acme/api", 50) == "## Work order\n- #100\n"
    writer.set_issue_body("acme/api", 50, "## Work order\n- #100\n- #500\n")
    assert fake.bodies[50] == "## Work order\n- #100\n- #500\n"

    writer.close_issue("acme/api", 101, comment="done")
    assert fake.closed == [(101, "done")]


class TestGitHubFollowThroughWriterReadBack:
    """Every write on :class:`ft.GitHubFollowThroughWriter` confirms its own
    result by reading it back and raises when the read disagrees — a clean
    `gh`/REST return only proves the request was issued, not that it
    landed (#3945 review)."""

    @staticmethod
    def _writer_and_fake(monkeypatch) -> tuple["ft.GitHubFollowThroughWriter", _FakeGithubOps]:
        fake = _FakeGithubOps()
        monkeypatch.setattr("coord.github_ops.add_sub_issue", fake.add_sub_issue)
        monkeypatch.setattr("coord.github_ops.get_issue", fake.get_issue)
        monkeypatch.setattr("coord.github_ops.get_issue_parent", fake.get_issue_parent)
        monkeypatch.setattr("coord.github_ops.get_issue_state", fake.get_issue_state)
        monkeypatch.setattr("coord.github_ops.update_issue_body", fake.update_issue_body)
        monkeypatch.setattr("coord.github_ops.close_issue", fake.close_issue)
        # No-op sleep: these tests aren't about the backoff timing itself
        # (see the dedicated retry tests below), just the confirm/raise
        # contract, so a real `time.sleep` must not slow every run of them.
        return ft.GitHubFollowThroughWriter(sleep=lambda _seconds: None), fake

    def test_add_child_confirmed_does_not_raise(self, monkeypatch) -> None:
        writer, fake = self._writer_and_fake(monkeypatch)
        writer.add_child("acme/api", epic=50, child=500, after=())
        assert fake.parents[500] == 50

    def test_add_child_unconfirmed_raises(self, monkeypatch) -> None:
        writer, fake = self._writer_and_fake(monkeypatch)
        # `add_sub_issue` "succeeds" but the parent never actually took.
        monkeypatch.setattr(
            "coord.github_ops.add_sub_issue", lambda repo, parent_number, child_number: None,
        )
        with pytest.raises(RuntimeError, match="not 50"):
            writer.add_child("acme/api", epic=50, child=500, after=())

    def test_add_child_readback_retries_a_lagging_read_before_succeeding(
        self, monkeypatch,
    ) -> None:
        """#4007 incident: `add_sub_issue` returned without error but the
        immediate read-back saw the parent still unset — read-after-write
        lag, not a real failure. A read that lags once and then confirms
        within the retry window must not be reported as `write-failed`."""
        fake = _FakeGithubOps()
        monkeypatch.setattr("coord.github_ops.add_sub_issue", fake.add_sub_issue)
        calls = {"n": 0}

        def lagging_get_parent(repo, number):
            calls["n"] += 1
            if calls["n"] < 2:
                return None
            return fake.get_issue_parent(repo, number)

        monkeypatch.setattr("coord.github_ops.get_issue_parent", lagging_get_parent)
        sleeps: list[float] = []
        writer = ft.GitHubFollowThroughWriter(sleep=sleeps.append)

        writer.add_child("acme/api", epic=50, child=500, after=())

        assert fake.parents[500] == 50
        assert sleeps == [1.0]  # one backoff, then the second read confirmed

    def test_add_child_readback_exhausts_retries_then_raises(self, monkeypatch) -> None:
        fake = _FakeGithubOps()
        monkeypatch.setattr("coord.github_ops.add_sub_issue", fake.add_sub_issue)
        monkeypatch.setattr("coord.github_ops.get_issue_parent", lambda repo, number: None)
        sleeps: list[float] = []
        # Final long-shot confirm disabled (#4368) — this test is about the
        # fast loop's own exhaustion, covered separately below.
        writer = ft.GitHubFollowThroughWriter(
            sleep=sleeps.append, final_confirm_delay_seconds=0,
        )

        # #4215: 5 attempts (was 3) — the live incident this guards against
        # still read unlinked after 3.
        with pytest.raises(RuntimeError, match="after 5 read-back attempts"):
            writer.add_child("acme/api", epic=50, child=500, after=())

        assert sleeps == [1.0, 2.0, 3.0, 4.0]

    def test_add_child_final_confirm_catches_a_slow_link_after_fast_loop_exhausts(
        self, monkeypatch,
    ) -> None:
        """#4368 incident: the fast read-back loop (~10s) exhausts without
        seeing the link, but the write genuinely succeeded — confirmed
        correct minutes later. One more fresh read after a much longer
        pause must catch it instead of reporting `write-failed`."""
        fake = _FakeGithubOps()
        monkeypatch.setattr("coord.github_ops.add_sub_issue", fake.add_sub_issue)
        calls = {"n": 0}

        def slow_get_parent(repo, number):
            calls["n"] += 1
            # Unlinked for every fast-loop attempt (5), confirmed only on
            # the final long-shot read.
            if calls["n"] <= 5:
                return None
            return fake.get_issue_parent(repo, number)

        monkeypatch.setattr("coord.github_ops.get_issue_parent", slow_get_parent)
        sleeps: list[float] = []
        writer = ft.GitHubFollowThroughWriter(
            sleep=sleeps.append, final_confirm_delay_seconds=120.0,
        )

        writer.add_child("acme/api", epic=50, child=500, after=())

        assert fake.parents[500] == 50
        assert sleeps == [1.0, 2.0, 3.0, 4.0, 120.0]

    def test_add_child_final_confirm_also_exhausted_raises_with_detail(
        self, monkeypatch,
    ) -> None:
        fake = _FakeGithubOps()
        monkeypatch.setattr("coord.github_ops.add_sub_issue", fake.add_sub_issue)
        monkeypatch.setattr("coord.github_ops.get_issue_parent", lambda repo, number: None)
        sleeps: list[float] = []
        writer = ft.GitHubFollowThroughWriter(
            sleep=sleeps.append, final_confirm_delay_seconds=120.0,
        )

        with pytest.raises(RuntimeError, match=r"after 5 read-back attempts.*120s pause"):
            writer.add_child("acme/api", epic=50, child=500, after=())

        assert sleeps == [1.0, 2.0, 3.0, 4.0, 120.0]

    def test_add_child_duplicate_link_error_with_a_confirmed_link_is_success(
        self, monkeypatch,
    ) -> None:
        """#4215 incident: a RESUMED write retries `add_child` for a
        follow-up whose link already landed on an EARLIER attempt whose
        own read-back merely lagged. GitHub then rejects the repeat POST
        ("Issue may not contain duplicate sub-issues and Sub issue may
        only have one parent") — not a real failure, since the link is
        already correct. Must not raise."""
        fake = _FakeGithubOps()
        fake.parents[500] = 50  # the link from the earlier attempt already took

        def duplicate_add_sub_issue(repo, parent_number, child_number):
            raise RuntimeError(
                "gh: Issue may not contain duplicate sub-issues and Sub "
                "issue may only have one parent"
            )

        monkeypatch.setattr("coord.github_ops.add_sub_issue", duplicate_add_sub_issue)
        monkeypatch.setattr("coord.github_ops.get_issue_parent", fake.get_issue_parent)
        writer = ft.GitHubFollowThroughWriter(sleep=lambda _seconds: None)

        writer.add_child("acme/api", epic=50, child=500, after=())  # must not raise

        assert fake.parents[500] == 50

    def test_add_child_duplicate_link_error_with_a_different_parent_still_raises(
        self, monkeypatch,
    ) -> None:
        """The same GitHub error, but the read-back shows a DIFFERENT (or
        no) parent — a real failure, not a benign duplicate; must still
        raise rather than silently swallow it."""
        fake = _FakeGithubOps()
        fake.parents[500] = 51  # linked to the WRONG epic

        def duplicate_add_sub_issue(repo, parent_number, child_number):
            raise RuntimeError(
                "gh: Issue may not contain duplicate sub-issues and Sub "
                "issue may only have one parent"
            )

        monkeypatch.setattr("coord.github_ops.add_sub_issue", duplicate_add_sub_issue)
        monkeypatch.setattr("coord.github_ops.get_issue_parent", fake.get_issue_parent)
        writer = ft.GitHubFollowThroughWriter(sleep=lambda _seconds: None)

        with pytest.raises(RuntimeError, match="duplicate sub-issues"):
            writer.add_child("acme/api", epic=50, child=500, after=())

    def test_add_child_post_write_readback_sees_a_graphql_only_parent(
        self, monkeypatch,
    ) -> None:
        """#4378: GitHub's REST ``GET /issues/{n}`` never actually carries
        a ``parent`` field (confirmed live against a real sub-issue — it
        has ``parent_issue_url``/``sub_issues_summary`` instead), so
        ``get_issue_parent`` reads GraphQL's ``parent { number }`` field
        instead. The read-back after a successful ``add_sub_issue`` must
        see that GraphQL-shaped answer immediately, with no retry needed —
        unlike a REST-based read, which would read `None` for every link,
        forever."""
        fake = _FakeGithubOps()

        def realistic_get_issue_parent(repo, number):
            # Mirrors the real REST response shape (no `parent` key at
            # all) by routing straight to the GraphQL-only answer the fix
            # actually reads, rather than a REST field that doesn't exist.
            return fake.get_issue_parent(repo, number)

        monkeypatch.setattr("coord.github_ops.add_sub_issue", fake.add_sub_issue)
        monkeypatch.setattr("coord.github_ops.get_issue_parent", realistic_get_issue_parent)
        writer = ft.GitHubFollowThroughWriter(sleep=lambda _seconds: None)

        writer.add_child("acme/api", epic=50, child=500, after=())

        assert fake.parents[500] == 50

    def test_set_issue_body_confirmed_does_not_raise(self, monkeypatch) -> None:
        writer, fake = self._writer_and_fake(monkeypatch)
        writer.set_issue_body("acme/api", 50, "new body")
        assert fake.bodies[50] == "new body"

    def test_set_issue_body_unconfirmed_raises(self, monkeypatch) -> None:
        writer, fake = self._writer_and_fake(monkeypatch)
        # `update_issue_body` "succeeds" but never actually writes.
        monkeypatch.setattr(
            "coord.github_ops.update_issue_body", lambda repo, number, body: None,
        )
        with pytest.raises(RuntimeError, match="does not match"):
            writer.set_issue_body("acme/api", 50, "new body")

    def test_close_issue_confirmed_does_not_raise(self, monkeypatch) -> None:
        writer, fake = self._writer_and_fake(monkeypatch)
        writer.close_issue("acme/api", 101, comment="done")
        assert fake.closed == [(101, "done")]

    def test_close_issue_unconfirmed_raises(self, monkeypatch) -> None:
        writer, fake = self._writer_and_fake(monkeypatch)
        # `close_issue` "succeeds" but the issue still reads open.
        monkeypatch.setattr(
            "coord.github_ops.close_issue", lambda repo, number, comment=None, force=False: None,
        )
        with pytest.raises(RuntimeError, match="not confirmed closed"):
            writer.close_issue("acme/api", 101, comment="done")


# ── #4079: self-pointing remainder / coordinator-owned remainder ───────────


def test_already_covered_by_pointing_at_parent_rejects_without_closing() -> None:
    """quadraui#2806's own failure mode: the plan leg named the follow-up
    `already_covered_by` the PARENT issue itself. `covering_issue_open`
    alone can't catch this — the parent is still open at validation time —
    so this must be checked directly."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "Rewrite CLAUDE.md", "body": "...",
             "already_covered_by": "#101"},
        ],
    }
    disp, writer, sinks = _run(_partial(), plan)  # _partial()'s issue_number is 101

    assert disp.action == ft.ACTION_REJECTED
    assert any(
        "already_covered_by" in r and "parent issue #101" in r for r in disp.reasons
    )
    assert not writer.wrote_anything


def test_follow_up_naming_coordinator_owned_doc_rejects_without_closing() -> None:
    """A follow-up whose own `files` names a coordinator-owned doc
    (CLAUDE.md) can never actually be finished by an ordinary worker
    dispatch — writing it and closing the parent on the strength of it
    would silently lose the remainder (quadraui#2806)."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "Rewrite CLAUDE.md", "body": "...",
             "files": ["CLAUDE.md"]},
        ],
    }
    disp, writer, sinks = _run(
        _partial(), plan, coordinator_owned_docs=("CLAUDE.md",),
    )

    assert disp.action == ft.ACTION_REJECTED
    assert any("CLAUDE.md" in r and "coordinator-owned" in r for r in disp.reasons)
    assert not writer.wrote_anything


def test_coordinator_owned_doc_check_inert_without_configured_paths() -> None:
    """Without any `coordinator_owned_docs` configured (the default), a
    follow-up naming CLAUDE.md in `files` is not rejected on that basis —
    mirrors `detect_cross_backend_scope`'s own "inert without configured
    backends" contract."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "t", "body": "...", "files": ["CLAUDE.md"]},
        ],
    }
    disp, writer, sinks = _run(_partial(), plan)
    assert disp.action == ft.ACTION_FILED


def test_follow_up_naming_file_under_coordinator_owned_directory_rejects() -> None:
    """A `coordinator_only_files` entry ending in `/` is a directory prefix
    (`coord.models.path_is_sealed_entry`) — a follow-up naming a file
    beneath it must be caught the same way a single named file is, via the
    shared `coord.models.coordinator_doc_overlap` matcher."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "Rewrite the operator guide", "body": "...",
             "files": ["docs/OPERATOR_GUIDES.md"]},
        ],
    }
    disp, writer, sinks = _run(
        _partial(), plan, coordinator_owned_docs=("docs/",),
    )

    assert disp.action == ft.ACTION_REJECTED
    assert any("docs/" in r and "coordinator-owned" in r for r in disp.reasons)
    assert not writer.wrote_anything


def test_after_target_pointing_at_parent_dropped_and_filed() -> None:
    """#4319: a plan leg sometimes writes an `after` edge naming the very
    parent issue it is replacing, despite `build_plan_leg_prompt` telling it
    never to — the follow-ups ARE the parent's own remainder, and this
    disposition is about to close it, so the edge is already satisfied the
    moment it does. Dropping it (like `drop_satisfied_after_edges` already
    does for a closed target) must let an otherwise-correct plan file,
    not reject the whole plan over a hazard the rest of this disposition
    already handles."""
    plan = {
        "items": [{"item": "B", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "t", "body": "...", "after": ["#101"]},
        ],
    }
    disp, writer, sinks = _run(_partial(), plan)  # _partial()'s issue_number is 101

    assert disp.action == ft.ACTION_FILED
    assert any(
        "dropped" in r and "after" in r and "parent issue #101" in r
        for r in disp.reasons
    )
    assert writer.children == [(50, 200, ())]


# ── #4079b: every named leftover must be addressed, not just claimed ───────


_TWO_LEFTOVER_RESOLUTION = (
    "ISSUE_RESOLUTION: partial — the menu-bar scenario needs covering; "
    "and the cut leg of copy/cut/paste is not actually exercised."
)


def test_resolution_leftover_silently_dropped_rejects() -> None:
    """quadracalc#27's own shape: the resolution text names TWO leftovers
    but the plan only has an item for one of them — `validate_plan` must
    not let the other vanish silently."""
    plan = {
        "items": [
            {"item": "menu-bar scenario", "verified_still_missing": False,
             "evidence": "tests/test_menu.py:42 drives File > Open via the menu bar"},
        ],
        "follow_ups": [],
    }
    disp, writer, sinks = _run(
        _partial(resolution_text=_TWO_LEFTOVER_RESOLUTION), plan,
    )
    assert disp.action == ft.ACTION_REJECTED
    assert any(
        "leftover" in r and "copy/cut/paste" in r for r in disp.reasons
    )
    assert not writer.wrote_anything


def test_resolution_leftover_verified_by_name_only_rejects() -> None:
    """Same shape, but BOTH leftovers get a plan item — the second one's
    "evidence" is just the scenario's name, not a quoted line showing the
    `Ctrl+X` keypress actually ran. A name existing is not evidence."""
    plan = {
        "items": [
            {"item": "menu-bar scenario", "verified_still_missing": False,
             "evidence": "tests/test_menu.py:42 drives File > Open via the menu bar"},
            {"item": "cut leg of copy/cut/paste", "verified_still_missing": False,
             "evidence": "copy_cut_paste"},
        ],
        "follow_ups": [],
    }
    disp, writer, sinks = _run(
        _partial(resolution_text=_TWO_LEFTOVER_RESOLUTION), plan,
    )
    assert disp.action == ft.ACTION_REJECTED
    assert any(
        "copy_cut_paste" in r and "not a quoted line" in r for r in disp.reasons
    )
    assert not writer.wrote_anything
    # The leftover-coverage check itself is satisfied (there IS an item
    # naming the cut leg) — only the bare-symbol-evidence check fires.
    assert not any("leftover" in r for r in disp.reasons)


def test_resolution_leftover_with_quoted_behaviour_passes() -> None:
    """The positive case: both leftovers get an item, and the second's
    evidence actually quotes the behaviour — nothing to reject."""
    plan = {
        "items": [
            {"item": "menu-bar scenario", "verified_still_missing": False,
             "evidence": "tests/test_menu.py:42 drives File > Open via the menu bar"},
            {"item": "cut leg of copy/cut/paste", "verified_still_missing": False,
             "evidence": "tests/test_clipboard.py:88 presses Ctrl+X and asserts "
                         "the selection is removed and placed on the clipboard"},
        ],
        "follow_ups": [],
    }
    disp, writer, sinks = _run(
        _partial(resolution_text=_TWO_LEFTOVER_RESOLUTION), plan,
    )
    assert disp.action == ft.ACTION_ALL_LANDED
    assert len(writer.closed) == 1


def test_single_short_resolution_text_leftover_check_inert() -> None:
    """A single, short resolution ("partial — B remains") has nothing for
    the leftover-coverage check to usefully compare — it must not reject a
    plan on the strength of a weak one-phrase match."""
    disp, writer, sinks = _run(_partial(), HAPPY_PLAN)
    assert disp.action == ft.ACTION_FILED


# ── #4293: a clause claiming the remainder is DONE isn't a leftover ───────

_THREE_CLAUSE_RESOLUTION_WITH_NEGATED_LEFTOVER = (
    "ISSUE_RESOLUTION: partial — the menu-bar scenario needs covering; "
    "and the cut leg of copy/cut/paste is not actually exercised; "
    "and everything else in the blocking findings is fixed and tested."
)


def test_resolved_leftover_clause_does_not_require_a_plan_item() -> None:
    """claude-coordinator#4282's own shape: among several `;`-separated
    clauses, one that CLAIMS the remainder is already fixed/tested must
    not itself be treated as an unaddressed leftover — only the two
    clauses naming something actually missing may be."""
    plan = {
        "items": [
            {"item": "menu-bar scenario", "verified_still_missing": False,
             "evidence": "tests/test_menu.py:42 drives File > Open via the menu bar"},
            {"item": "cut leg of copy/cut/paste", "verified_still_missing": False,
             "evidence": "tests/test_clipboard.py:88 presses Ctrl+X and asserts "
                         "the selection is removed and placed on the clipboard"},
        ],
        "follow_ups": [],
    }
    disp, writer, sinks = _run(
        _partial(resolution_text=_THREE_CLAUSE_RESOLUTION_WITH_NEGATED_LEFTOVER), plan,
    )
    assert disp.action == ft.ACTION_ALL_LANDED
    assert not any("leftover" in r for r in disp.reasons)
    assert len(writer.closed) == 1


def test_extract_resolution_leftovers_drops_resolved_clause() -> None:
    assert ft.extract_resolution_leftovers(
        "ISSUE_RESOLUTION: partial — A remains; "
        "everything else in the blocking findings is fixed and tested."
    ) == ["A remains"]


def test_extract_resolution_leftovers_keeps_not_fixed_clause() -> None:
    """"is NOT fixed" names a genuine leftover — the negation must not be
    swallowed by the #4293 resolved-clause filter."""
    assert ft.extract_resolution_leftovers(
        "ISSUE_RESOLUTION: partial — the retry path is not fixed yet."
    ) == ["the retry path is not fixed yet"]


def test_extract_resolution_leftovers_wholly_resolved_text_returns_nothing() -> None:
    """A single-clause description (no `;`, no bullets) that is ITSELF a
    resolved claim must return `[]`, not fall back to treating the whole
    claim as one unaddressed leftover."""
    assert ft.extract_resolution_leftovers(
        "ISSUE_RESOLUTION: partial — everything else is already fixed and tested."
    ) == []


# ── #4079c: an upstream-blocked partial is filed/linked, not ignored ───────


_UPSTREAM_RESOLUTION = """\
ISSUE_RESOLUTION: partial — blocked on upstream (BLOCKED_ON_UPSTREAM above)

BLOCKED_ON_UPSTREAM: quadraui: Expose per-pane scroll offsets
quadracalc's minimap needs the f32 scroll offset of a pane; today only the
integer line index is public.
"""


def _fake_upstream_outcome(repo="quadraui", title="Expose per-pane scroll offsets",
                            number=9001, status="filed", detail="", parked=False,
                            upstream_repo=None):
    gap = SimpleNamespace(repo=repo, title=title)
    # `upstream_repo` (`process_upstream_gaps`'s own RESOLVED coord repo
    # name) defaults to `repo` — every real "filed"/"already-filed"/
    # "deduped" outcome sets both to the same resolved name; a test that
    # wants to exercise the "as written by the worker" vs. resolved-name
    # distinction passes them separately.
    resolved = upstream_repo if upstream_repo is not None else (repo if number is not None else None)
    return SimpleNamespace(gap=gap, status=status, number=number, detail=detail,
                            parked=parked, upstream_repo=resolved)


_UPSTREAM_PLAN = {
    "items": [{"item": "f32 scroll offset", "verified_still_missing": True,
               "evidence": "no f32 getter anywhere"}],
    "follow_ups": [{"key": "f1", "title": "Expose f32 scroll offset consumer",
                     "body": "Wire the new quadraui API in.", "files": ["coord/x.py"]}],
}


def test_upstream_blocked_partial_files_followup_after_upstream_and_closes() -> None:
    """quadracalc#48's own shape, reworked (#4457): the worker's final
    message carries a `BLOCKED_ON_UPSTREAM` marker. Follow-through files/
    links the upstream gap, then plans and files an ORDINARY follow-up
    whose own `after` carries the upstream ref — and closes the parent,
    same as any other remainder, rather than leaving it open forever."""
    calls: list[tuple[str, str, int]] = []

    def fake_process(final_message, *, repo_name, issue_number):
        calls.append((final_message, repo_name, issue_number))
        return [_fake_upstream_outcome()]

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan=_UPSTREAM_PLAN,
        process_upstream_gaps=fake_process,
    )

    assert disp.action == ft.ACTION_FILED
    assert len(calls) == 1
    assert calls[0][1:] == ("claude-coordinator", 101)
    # #4457: the upstream-gap note is folded into the SAME close comment,
    # not posted as its own `comment_issue` call — it is only true once
    # the parent actually closes, and must not re-post on a sweep that
    # leaves the row open.
    assert writer.comments == []
    assert sinks.prompts  # the plan leg WAS dispatched this time
    # #4457: the plan leg is told about the confirmed upstream ref before
    # it ever runs, so it knows not to report the remainder `all_landed`.
    assert "quadraui#9001" in sinks.prompts[0]
    [closed_number, close_comment] = writer.closed[0]
    assert closed_number == 101
    assert "quadraui#9001" in close_comment
    [created] = writer.created
    assert disp.plan is not None
    [fu] = disp.plan.follow_ups
    assert fu.after == ("quadraui#9001",)
    assert f"#{created['number']} —" in close_comment
    # Non-blocking review concern: with `followthrough_auto_queue` off (as
    # here — no `auto_queue` kwarg), nothing else records the cross-repo
    # `after` edge anywhere the filed follow-up's own issue page shows —
    # the body names it directly.
    assert "Waits on: quadraui#9001" in created["body"]


def test_upstream_blocked_partial_all_landed_plan_is_rejected_not_closed() -> None:
    """#4457 review: a confirmed `BLOCKED_ON_UPSTREAM` gap means the
    remainder is NOT fully landed. A plan leg that nonetheless reports
    every item landed (so files no follow-up at all) must not be allowed
    to close the parent — that would drop the just-confirmed upstream
    dependency on the floor, with nothing left waiting on it. The upstream
    gap itself still gets filed/linked (idempotent either way), but the
    parent stays open, rejected, for the next sweep (or an operator) to
    resolve."""
    def fake_process(final_message, *, repo_name, issue_number):
        return [_fake_upstream_outcome()]

    all_landed_plan = {
        "items": [{"item": "f32 scroll offset", "verified_still_missing": False,
                   "evidence": "coord/x.py:1"}],
        "follow_ups": [],
    }

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan=all_landed_plan,
        process_upstream_gaps=fake_process,
    )

    assert disp.action == ft.ACTION_REJECTED
    assert any("quadraui#9001" in r for r in disp.reasons)
    assert writer.closed == []
    assert writer.comments == []
    assert sinks.alerts


def test_upstream_blocked_partial_fully_deduped_plan_is_rejected_not_closed() -> None:
    """A confirmed upstream gap plus a plan whose every follow-up is
    `already_covered_by` an existing issue: nothing is filed or queued, so
    the upstream wait would be recorded nowhere. The parent must stay open."""
    def fake_process(final_message, *, repo_name, issue_number):
        return [_fake_upstream_outcome()]

    deduped_plan = {
        "items": [{"item": "f32 scroll offset", "verified_still_missing": True}],
        "follow_ups": [
            {"key": "a", "title": "t", "body": "", "already_covered_by": "#2440"},
        ],
    }

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan=deduped_plan,
        process_upstream_gaps=fake_process,
    )

    assert disp.action == ft.ACTION_REJECTED
    assert any("quadraui#9001" in r and "already_covered_by" in r for r in disp.reasons)
    assert writer.closed == []
    assert writer.created == []
    assert writer.comments == []
    assert sinks.alerts


def test_upstream_blocked_partial_dry_run_does_not_write() -> None:
    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan={},
        process_upstream_gaps=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("must not be called in dry_run")
        ),
        dry_run=True,
    )
    assert disp.action == ft.ACTION_UPSTREAM_PARKED
    assert not writer.wrote_anything
    assert not sinks.records


def test_upstream_blocked_partial_write_failure_alerts() -> None:
    """The write failure this covers is now downstream of the upstream-gap
    filing (#4457, comment folded into the close) — a `close_issue` that
    fails still alerts and reports `ACTION_WRITE_FAILED`, the same as any
    other follow-through write failure."""
    def fake_process(final_message, *, repo_name, issue_number):
        return [_fake_upstream_outcome()]

    class BrokenCloseWriter(FakeWriter):
        def close_issue(self, repo_name, number, *, comment):
            raise RuntimeError("boom")

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan=_UPSTREAM_PLAN,
        writer=BrokenCloseWriter(),
        process_upstream_gaps=fake_process,
    )
    assert disp.action == ft.ACTION_WRITE_FAILED
    assert sinks.alerts


def test_upstream_blocked_partial_has_no_already_parked_skip_param() -> None:
    """#4457: there is no more `already_upstream_parked` re-entry guard —
    a row whose latest decision-log entry already reads
    `ACTION_UPSTREAM_PARKED` (recorded before this rework) is migrated by
    simply running this same flow again on the next sweep, not skipped
    forever. `coord.board_doctor.run_followthrough_sweep` no longer reads
    `upstream_parked_keys` or passes any such argument here — confirmed by
    `run_followthrough` accepting no keyword of that name at all."""
    import inspect

    assert "already_upstream_parked" not in inspect.signature(ft.run_followthrough).parameters
    assert not hasattr(ft, "ACTION_UPSTREAM_ALREADY_PARKED")


def test_upstream_gap_unresolved_is_not_claimed_parked() -> None:
    """A per-gap failure (`status="unknown-repo"`, no exception raised) must
    not be reported as filed/linked, must alert, and must not be recorded
    as `ACTION_UPSTREAM_PARKED` — the next sweep needs to retry it."""
    def fake_process(final_message, *, repo_name, issue_number):
        return [_fake_upstream_outcome(status="unknown-repo", number=None)]

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan={},
        process_upstream_gaps=fake_process,
    )
    assert disp.action == ft.ACTION_UPSTREAM_PARK_FAILED
    assert writer.comments == []
    assert writer.closed == []
    assert sinks.alerts
    assert sinks.records and sinks.records[0]["action"] == ft.ACTION_UPSTREAM_PARK_FAILED


def test_upstream_gap_not_a_gap_parked_counts_as_resolved() -> None:
    """A `"not-a-gap"` outcome that parked the downstream row directly
    (#3930/#3977) has no upstream issue number and is still a legitimate
    resolution — not a failure. With nothing to name, the follow-up's own
    `after` gets no injected ref and the parent still closes normally."""
    gap = SimpleNamespace(repo="quadraui", title="Expose per-pane scroll offsets")
    outcome = SimpleNamespace(gap=gap, status="not-a-gap", number=None, detail="",
                               parked=True, upstream_repo=None)

    def fake_process(final_message, *, repo_name, issue_number):
        return [outcome]

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan=_UPSTREAM_PLAN,
        process_upstream_gaps=fake_process,
    )
    assert disp.action == ft.ACTION_FILED
    assert writer.comments == []
    [(number, close_comment)] = writer.closed
    assert number == 101
    assert "not-a-gap" in close_comment
    assert disp.plan is not None
    [fu] = disp.plan.follow_ups
    assert fu.after == ()


def test_upstream_gap_not_a_gap_unparked_still_counts_as_resolved() -> None:
    """quadrafiles#73 (#4367): a `"not-a-gap"` outcome whose SEPARATE
    drive-queue park came back ``parked=False`` is still a legitimate
    resolution, not a failure. ``parked`` reflects
    `coord.upstream_gaps._park_queue_row`'s own no-op for a row that is
    already `merged-partial` — the only shape `run_followthrough` ever
    calls this for — not whether the gap was actually verified not real.
    Requiring it here previously reported `ACTION_UPSTREAM_PARK_FAILED`
    forever for a gap verified not-a-gap (already on quadraui@develop,
    unreleased) with nothing left to file or link."""
    outcome = _fake_upstream_outcome(status="not-a-gap", number=None,
                                      detail="already on quadraui@develop, unreleased",
                                      parked=False)

    def fake_process(final_message, *, repo_name, issue_number):
        return [outcome]

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan=_UPSTREAM_PLAN,
        process_upstream_gaps=fake_process,
    )
    assert disp.action == ft.ACTION_FILED
    assert writer.comments == []
    [(number, close_comment)] = writer.closed
    assert number == 101
    assert "not-a-gap" in close_comment
    assert sinks.records and sinks.records[0]["action"] == ft.ACTION_FILED


def test_upstream_blocked_partial_already_filed_injects_parked_ref_into_followup() -> None:
    """#4450's own repro shape, reworked for #4457: `process_upstream_gaps`
    reports the gap `"already-filed"` (a previous pass, or the transition-
    time capture, already filed it) rather than `"filed"` fresh — this
    still carries the upstream ref, both into the filed follow-up's own
    `after` AND into the recorded evidence, exactly like a fresh `"filed"`
    outcome does."""
    def fake_process(final_message, *, repo_name, issue_number):
        return [_fake_upstream_outcome(status="already-filed", number=3536,
                                        repo="quadraui")]

    disp, writer, sinks = _run(
        _partial(resolution_text=_UPSTREAM_RESOLUTION),
        plan=_UPSTREAM_PLAN,
        process_upstream_gaps=fake_process,
    )
    assert disp.action == ft.ACTION_FILED
    assert sinks.records and sinks.records[0]["action"] == ft.ACTION_FILED
    assert f"{ft.UPSTREAM_PARKED_REF_PREFIX}quadraui#3536" in sinks.records[0]["evidence"]
    assert disp.plan is not None
    [fu] = disp.plan.follow_ups
    assert fu.after == ("quadraui#3536",)
    assert writer.comments == []
    [(number, close_comment)] = writer.closed
    assert number == 101
    assert "quadraui#3536" in close_comment and "already-filed" in close_comment


class TestUpstreamParkedKeys:
    """:func:`coord.board_doctor_followthrough.upstream_parked_keys`."""

    def test_latest_parked_entry_is_a_key(self) -> None:
        decisions = [
            {"key": "quadraui#48", "action": ft.ACTION_UPSTREAM_PARKED},
        ]
        assert ft.upstream_parked_keys(decisions) == {"quadraui#48"}

    def test_a_later_non_parked_entry_for_the_same_key_wins(self) -> None:
        """An operator reopening the row with a fresh resolution records a
        different action afterward — that key must no longer read as
        parked."""
        decisions = [
            {"key": "quadraui#48", "action": ft.ACTION_UPSTREAM_PARKED},
            {"key": "quadraui#48", "action": ft.ACTION_FILED},
        ]
        assert ft.upstream_parked_keys(decisions) == set()

    def test_unrelated_action_is_not_a_key(self) -> None:
        decisions = [{"key": "quadraui#48", "action": ft.ACTION_ALREADY_COVERED}]
        assert ft.upstream_parked_keys(decisions) == set()


class TestUpstreamParkedRefs:
    """:func:`coord.board_doctor_followthrough.upstream_parked_refs` (#4450)."""

    def test_named_ref_is_read_back(self) -> None:
        decisions = [{
            "key": "quadpad#32",
            "action": ft.ACTION_UPSTREAM_PARKED,
            "evidence": [
                "1 BLOCKED_ON_UPSTREAM marker(s) filed/linked; parent left "
                "open as the tracker",
                f"{ft.UPSTREAM_PARKED_REF_PREFIX}quadraui#3536",
            ],
        }]
        assert ft.upstream_parked_refs(decisions) == {"quadpad#32": "quadraui#3536"}

    def test_not_a_gap_park_names_nothing(self) -> None:
        """A `"not-a-gap"` park has no real upstream issue to name — the
        key is parked (`upstream_parked_keys`) but absent here."""
        decisions = [{
            "key": "quadpad#32",
            "action": ft.ACTION_UPSTREAM_PARKED,
            "evidence": ["1 BLOCKED_ON_UPSTREAM marker(s) filed/linked; "
                         "parent left open as the tracker"],
        }]
        assert ft.upstream_parked_keys(decisions) == {"quadpad#32"}
        assert ft.upstream_parked_refs(decisions) == {}

    def test_a_later_non_parked_entry_for_the_same_key_wins(self) -> None:
        decisions = [
            {
                "key": "quadpad#32",
                "action": ft.ACTION_UPSTREAM_PARKED,
                "evidence": [f"{ft.UPSTREAM_PARKED_REF_PREFIX}quadraui#3536"],
            },
            {"key": "quadpad#32", "action": ft.ACTION_FILED, "evidence": []},
        ]
        assert ft.upstream_parked_refs(decisions) == {}


class TestFollowthroughSignature:
    """:func:`ft.followthrough_signature` — the pure content hash
    `run_followthrough`'s own ``already_rejected_unchanged`` check
    compares across sweeps (#4215)."""

    def test_identical_content_is_the_same_signature(self) -> None:
        a = _partial()
        b = _partial()
        assert ft.followthrough_signature(a) == ft.followthrough_signature(b)

    def test_a_changed_resolution_text_changes_the_signature(self) -> None:
        a = _partial()
        b = _partial(resolution_text="partial — something else remains")
        assert ft.followthrough_signature(a) != ft.followthrough_signature(b)

    def test_merged_diff_and_review_findings_do_not_affect_the_signature(self) -> None:
        # Neither field is ever populated by the only production builder
        # (`build_partial_merge` leaves both unset by design), so hashing
        # them would add nothing and could only mislead about what was
        # actually compared (#4215 review).
        a = _partial()
        b = _partial(merged_diff="+a\n+b", review_findings="looks good")
        assert ft.followthrough_signature(a) == ft.followthrough_signature(b)

    def test_milestone_and_epic_body_do_not_affect_the_signature(self) -> None:
        # Neither describes the remainder itself — a milestone rename or an
        # epic checklist edit must not re-open a stale rejection.
        a = _partial()
        b = _partial(milestone="M9", epic_body="totally different epic body")
        assert ft.followthrough_signature(a) == ft.followthrough_signature(b)


# ── #4319: after-edge-to-parent, missing parent epic, progress leftover ────
#
# Replays the shapes a real `merged-partial` follow-through run for
# claude-coordinator#4314 rejected on 2026-12-04: a plan leg that wrote an
# `after` edge naming the parent itself, a parent whose epic the native
# sub-issue lookup never found (even though it is the milestone's sole
# tracking epic and already lists the parent in its own `## Sub-issues`),
# and a resolution sentence that reports progress rather than naming
# anything left to do.

_EPIC_4040_BODY = """Epic body for milestone 85.

## Sub-issues
- #4300
- #4314

## Work order
- #4300
- #4314  {after: #4300}
"""


class TestResolveParentEpic:
    """:func:`ft.resolve_parent_epic`."""

    def test_epic_number_already_set_is_unchanged(self) -> None:
        partial = _partial(
            epic_number=50, epic_candidates=(ft.EpicCandidate(number=4040, body=_EPIC_4040_BODY),),
        )
        assert ft.resolve_parent_epic(partial) is partial

    def test_no_candidates_is_unchanged(self) -> None:
        partial = _partial(epic_number=None, epic_body="")
        assert ft.resolve_parent_epic(partial) is partial

    def test_sub_issues_membership_resolves_the_epic(self) -> None:
        """#4314 is named in #4040's own `## Sub-issues` checklist — that
        membership alone is enough to resolve it as the parent epic, with
        no native sub-issue relation involved."""
        partial = _partial(
            issue_number=4314, epic_number=None, epic_body="",
            epic_candidates=(ft.EpicCandidate(number=4040, body=_EPIC_4040_BODY),),
        )
        resolved = ft.resolve_parent_epic(partial)
        assert resolved.epic_number == 4040
        assert resolved.epic_body == _EPIC_4040_BODY

    def test_falls_back_to_the_sole_candidate_when_membership_does_not_match(self) -> None:
        """No candidate's checklist names the parent — fall back to "the
        milestone's tracking epic", i.e. the (normally sole) candidate the
        caller already narrowed down to that milestone."""
        other_body = "Epic body.\n\n## Work order\n- #1\n- #2\n"
        partial = _partial(
            issue_number=4314, epic_number=None, epic_body="",
            epic_candidates=(ft.EpicCandidate(number=4040, body=other_body),),
        )
        resolved = ft.resolve_parent_epic(partial)
        assert resolved.epic_number == 4040
        assert resolved.epic_body == other_body

    def test_several_ambiguous_candidates_do_not_fall_back(self) -> None:
        """Two candidates, neither's checklist naming the parent — which
        one is actually the parent's epic is ambiguous, so this must keep
        the old no-epic behaviour rather than silently picking
        `epic_candidates[0]`."""
        body_a = "Epic A.\n\n## Work order\n- #1\n- #2\n"
        body_b = "Epic B.\n\n## Work order\n- #3\n- #4\n"
        partial = _partial(
            issue_number=4314, epic_number=None, epic_body="",
            epic_candidates=(
                ft.EpicCandidate(number=4040, body=body_a),
                ft.EpicCandidate(number=4041, body=body_b),
            ),
        )
        assert ft.resolve_parent_epic(partial) is partial


_PROGRESS_LEFTOVER_RESOLUTION = (
    "ISSUE_RESOLUTION: partial — audit re-derived and worked down 51→12 "
    "real failures (+1 environment artifact); the macOS pid probe fix is "
    "still outstanding; and the venv rollback script needs fixing."
)


def test_extract_resolution_leftovers_drops_progress_report() -> None:
    """The exact #4314 shape: a clause reporting progress toward a fix is
    neither a completion claim nor a named leftover — it must not come
    back as either of the genuine ones."""
    leftovers = ft.extract_resolution_leftovers(_PROGRESS_LEFTOVER_RESOLUTION)
    assert leftovers == [
        "the macOS pid probe fix is still outstanding",
        "the venv rollback script needs fixing",
    ]


def test_extract_resolution_leftovers_wholly_progress_text_returns_nothing() -> None:
    """A single-clause description that only reports progress (no bullets,
    no `;`) must return `[]`, not fall back to treating the progress report
    itself as the one leftover."""
    assert ft.extract_resolution_leftovers(
        "ISSUE_RESOLUTION: partial — audit re-derived and worked down "
        "51→12 real failures."
    ) == []


def test_progress_leftover_not_required_to_be_addressed() -> None:
    """A plan that addresses both genuine leftovers, but says nothing
    about the progress-report clause, must not be rejected over it."""
    plan = {
        "items": [
            {"item": "macOS pid probe fix", "verified_still_missing": True,
             "evidence": "coord/agent.py:140 has no macOS branch"},
            {"item": "venv rollback script", "verified_still_missing": True,
             "evidence": "scripts/coord-venv-rollback.sh:174 uses GNU mv -T"},
        ],
        "follow_ups": [
            {"key": "a", "title": "Fix macOS pid probe", "body": "..."},
            {"key": "b", "title": "Fix venv rollback script", "body": "..."},
        ],
    }
    disp, writer, sinks = _run(
        _partial(resolution_text=_PROGRESS_LEFTOVER_RESOLUTION), plan,
    )
    assert disp.action == ft.ACTION_FILED
    assert not any("leftover" in r for r in disp.reasons)


def test_genuine_unaddressed_outstanding_leftover_still_rejects() -> None:
    """The flip side: a genuine "is still outstanding" leftover that no
    plan item addresses must still be rejected — #4319 only narrows what
    counts as a leftover, it does not weaken the #4079b coverage check."""
    plan = {
        "items": [
            {"item": "macOS pid probe fix", "verified_still_missing": True,
             "evidence": "coord/agent.py:140 has no macOS branch"},
        ],
        "follow_ups": [
            {"key": "a", "title": "Fix macOS pid probe", "body": "..."},
        ],
    }
    disp, writer, sinks = _run(
        _partial(resolution_text=_PROGRESS_LEFTOVER_RESOLUTION), plan,
    )
    assert disp.action == ft.ACTION_REJECTED
    assert any(
        "leftover" in r and "venv rollback script needs fixing" in r
        for r in disp.reasons
    )
    assert not writer.wrote_anything


def test_bulleted_remaining_header_leftovers_still_reject_when_uncovered() -> None:
    """A "Remaining:" lead-in followed by plain bullets — neither bullet
    itself uses a "work word" like "remains"/"outstanding" — must still
    come back as two genuine leftovers and still reject a plan that
    addresses neither. #4319 only excludes completion claims and progress
    reports; it is not an allow-list a plain bullet must match."""
    resolution = (
        "ISSUE_RESOLUTION: partial — Remaining:\n"
        "- macOS CI gate\n"
        "- venv rollback script"
    )
    assert ft.extract_resolution_leftovers(resolution) == [
        "macOS CI gate",
        "venv rollback script",
    ]
    disp, writer, sinks = _run(
        _partial(resolution_text=resolution), {"items": [], "follow_ups": []},
    )
    assert disp.action == ft.ACTION_REJECTED
    assert any("leftover" in r and "macOS CI gate" in r for r in disp.reasons)
    assert not writer.wrote_anything


def test_bare_single_clause_remainder_still_rejects_when_uncovered() -> None:
    """Bare `;`-separated clauses with no bullets and no "work word" of
    their own ("the Windows port", "the Linux port") are still genuine
    leftovers under the default rule — only a completion claim or a
    progress report is excluded. A single such clause alone is exempt
    from the coverage check by the pre-existing #4079b "needs 2+ distinct
    leftovers" rule (see `test_single_short_resolution_text_leftover_check
    _inert`), so this uses two to actually exercise rejection."""
    resolution = "ISSUE_RESOLUTION: partial — the Windows port; the Linux port."
    assert ft.extract_resolution_leftovers(resolution) == [
        "the Windows port", "the Linux port",
    ]
    disp, writer, sinks = _run(
        _partial(resolution_text=resolution), {"items": [], "follow_ups": []},
    )
    assert disp.action == ft.ACTION_REJECTED
    assert any("leftover" in r and "the Windows port" in r for r in disp.reasons)
    assert not writer.wrote_anything


def test_4314_plan_replay_drops_self_edge_resolves_epic_ignores_progress() -> None:
    """End-to-end replay of the #4314 07:19 UTC plan (#4319): follow-up
    `a`'s `after` edge names the parent itself (dropped, not rejected),
    the parent's epic #4040 is only discoverable through its own
    `## Sub-issues` membership (the native sub-issue relation found
    nothing), and the resolution text's progress sentence must not block
    anything. `c after a, b` must land in #4040's own `## Work order`."""
    partial = _partial(
        repo_name="claude-coordinator", issue_number=4314,
        title="fix real macOS portability bugs",
        body="Fix the macOS pid probe and the venv rollback script.",
        resolution_text=_PROGRESS_LEFTOVER_RESOLUTION,
        epic_number=None, epic_body="", milestone="milestone 85",
        epic_candidates=(ft.EpicCandidate(number=4040, body=_EPIC_4040_BODY),),
    )
    plan = {
        "items": [
            {"item": "macOS pid probe fix", "verified_still_missing": True,
             "evidence": "coord/agent.py:140 has no macOS branch"},
            {"item": "venv rollback script", "verified_still_missing": True,
             "evidence": "scripts/coord-venv-rollback.sh:174 uses GNU mv -T"},
        ],
        "follow_ups": [
            {"key": "a", "title": "Fix macOS pid probe", "body": "...",
             "after": ["#4314"]},
            {"key": "b", "title": "Fix venv rollback script", "body": "..."},
            {"key": "c", "title": "Gate macOS CI on both", "body": "...",
             "after": ["a", "b"]},
        ],
    }
    writer = FakeWriter()
    writer.bodies[4040] = _EPIC_4040_BODY
    disp, writer, sinks = _run(partial, plan, writer=writer)

    assert disp.action == ft.ACTION_FILED
    assert any(
        "dropped" in r and "parent issue #4314" in r for r in disp.reasons
    )
    assert not any("leftover" in r for r in disp.reasons)
    # All three follow-ups filed under the epic resolved via `## Sub-issues`
    # membership, #4040 — not the (unset) `partial.epic_number` itself.
    assert {epic for epic, _child, _after in writer.children} == {4040}
    a_number, b_number, c_number = (
        disp.follow_up_keys["a"], disp.follow_up_keys["b"], disp.follow_up_keys["c"],
    )
    [c_after] = [after for _epic, child, after in writer.children if child == c_number]
    assert c_after == (a_number, b_number)
    wo = parse_work_order(writer.bodies[4040])
    assert wo.node(c_number).after == (a_number, b_number)
    assert not sinks.pages


class TestRunFollowthroughSweepRobustness:
    """:func:`coord.board_doctor.run_followthrough_sweep` (#4215): one
    row's own failure costs only that row, and a row whose last recorded
    disposition was a rejection against unchanged content is never
    re-planned."""

    @staticmethod
    def _config(*, opted_in: bool = True):
        from coord.config import Config
        from coord.models import Repo

        repo = Repo(
            name="quadraui", github="acme/quadraui",
            board_doctor=BoardDoctorRepoConfig(followthrough=opted_in),
        )
        return Config(repos=[repo], machines=[])

    @staticmethod
    def _row(issue: int) -> "StuckRow":
        from coord.board_doctor import CAUSE_MERGED_PARTIAL, StuckRow

        return StuckRow(
            queue="drive-queue", key=f"quadraui#{issue}", state="merged-partial",
            cause=CAUSE_MERGED_PARTIAL, confidence="high",
        )

    def _stub_build_partial_merge(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "coord.board_doctor.build_partial_merge",
            lambda repo_name, issue_number, *, config, board: _partial(
                repo_name=repo_name, issue_number=issue_number,
            ),
        )

    def test_one_rows_plan_leg_timeout_does_not_sink_the_rest_of_the_sweep(
        self, monkeypatch,
    ) -> None:
        from coord.board_doctor import run_followthrough_sweep
        from coord.models import Board

        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())

        def flaky_plan_leg(prompt, *, partial, config):
            if partial.issue_number == 100:
                raise RuntimeError(
                    "follow-through plan leg abc123 did not reach a "
                    "terminal state within 1200s"
                )
            return ft.PlanLegResult(
                assignment_id="plan-2",
                output=(
                    '```json\n{"items": [{"item": "A", "verified_still_missing": '
                    'false, "evidence": "a.py:1"}], "follow_ups": []}\n```'
                ),
            )

        rows = [self._row(100), self._row(101)]
        dispositions = run_followthrough_sweep(
            rows,
            config=self._config(),
            plan_leg_dispatcher=flaky_plan_leg,
            writer=FakeWriter(),
            issue_open=lambda repo, number: True,
            covering_pr_check=lambda repo, number: None,
            pending_loader=lambda repo, number: None,
            rejected_signature_loader=lambda repo, number: None,
        )

        # The timed-out row (#100) produced no disposition at all — it is
        # simply left for the next sweep, no exception escaped — while the
        # healthy row (#101) still ran to completion in the SAME call.
        assert [d.issue_number for d in dispositions] == [101]
        assert dispositions[0].action == ft.ACTION_ALL_LANDED

    def test_a_rows_failed_dispatch_still_counts_toward_max_rows(
        self, monkeypatch,
    ) -> None:
        """A row whose dispatch raises (e.g. the plan-leg timeout above)
        already spent its share of the sweep's agent-time budget, so it
        must still consume one of `max_rows`' slots — otherwise N eligible
        rows that all fail the same way block the sweep for N plan-leg
        timeouts instead of `max_rows` of them (#4215)."""
        from coord.board_doctor import run_followthrough_sweep
        from coord.models import Board

        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())

        def always_times_out(prompt, *, partial, config):
            raise RuntimeError(
                "follow-through plan leg abc123 did not reach a terminal "
                "state within 1200s"
            )

        rows = [self._row(100), self._row(101)]
        dispositions = run_followthrough_sweep(
            rows,
            max_rows=1,
            config=self._config(),
            plan_leg_dispatcher=always_times_out,
            writer=FakeWriter(),
            issue_open=lambda repo, number: True,
            covering_pr_check=lambda repo, number: None,
            pending_loader=lambda repo, number: None,
            rejected_signature_loader=lambda repo, number: None,
        )

        # Row #100's failed dispatch already consumed the one `max_rows`
        # slot — row #101 is never even attempted this sweep.
        assert dispositions == []

    def test_rejected_row_with_unchanged_content_is_not_replanned(
        self, monkeypatch,
    ) -> None:
        from coord.board_doctor import run_followthrough_sweep
        from coord.models import Board

        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())

        same_signature = ft.followthrough_signature(_partial(repo_name="quadraui", issue_number=200))

        def must_not_dispatch(prompt, *, partial, config):
            raise AssertionError("must not dispatch a fresh plan leg")

        dispositions = run_followthrough_sweep(
            [self._row(200)],
            config=self._config(),
            plan_leg_dispatcher=must_not_dispatch,
            writer=FakeWriter(),
            issue_open=lambda repo, number: True,
            covering_pr_check=lambda repo, number: None,
            pending_loader=lambda repo, number: None,
            rejected_signature_loader=lambda repo, number: same_signature,
        )

        assert len(dispositions) == 1
        assert dispositions[0].action == ft.ACTION_REJECTED_UNCHANGED

    def test_rejected_row_with_changed_content_is_replanned(self, monkeypatch) -> None:
        from coord.board_doctor import run_followthrough_sweep
        from coord.models import Board

        self._stub_build_partial_merge(monkeypatch)
        monkeypatch.setattr("coord.state.build_board", lambda: Board())

        # A signature from a DIFFERENT issue body — the row's own current
        # content no longer matches what was rejected, so this must plan
        # fresh instead of skipping.
        stale_signature = ft.followthrough_signature(
            _partial(repo_name="quadraui", issue_number=201, body="an older body"),
        )
        dispatched: list[int] = []

        def fake_plan_leg(prompt, *, partial, config):
            dispatched.append(partial.issue_number)
            return ft.PlanLegResult(
                assignment_id="plan-3",
                output=(
                    '```json\n{"items": [{"item": "A", "verified_still_missing": '
                    'false, "evidence": "a.py:1"}], "follow_ups": []}\n```'
                ),
            )

        dispositions = run_followthrough_sweep(
            [self._row(201)],
            config=self._config(),
            plan_leg_dispatcher=fake_plan_leg,
            writer=FakeWriter(),
            issue_open=lambda repo, number: True,
            covering_pr_check=lambda repo, number: None,
            pending_loader=lambda repo, number: None,
            rejected_signature_loader=lambda repo, number: stale_signature,
        )

        assert dispatched == [201]
        assert dispositions[0].action == ft.ACTION_ALL_LANDED
