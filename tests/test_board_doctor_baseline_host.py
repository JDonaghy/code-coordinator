"""#4312: a baseline-red streak confined to ONE host must not read as a
repo-wide red base.

A capability-routed Test leg that happens to land on a host whose
environment disagrees with the rest of the fleet (macmini running the
full suite on macOS while every Linux host stays green on the identical
commit, #4312's own motivating incident) burns fix rounds against a base
that is not actually broken. ``host_env_baseline_red_host`` is the
detector; ``baseline_red_rows`` mints ``CAUSE_HOST_ENV_BASELINE_RED``
instead of the plain ``CAUSE_BASELINE_RED`` whenever it names a host, so
the alert tells a human where to look first.

``record_test_verdict`` always writes the verdict onto the PARENT
``type="work"`` row (``coord.notify``'s ``review_of_assignment_id`` fold)
— that row's own ``machine_name`` is the WORK host, never the Test leg's,
since capability routing routinely sends the Test leg to a different
machine (``coord.smoke.rank_smoke_machines``). ``_verdict`` below models
that shape explicitly: a ``type="work"`` parent carrying the verdict
fields, plus a separate ``type="smoke"`` child (``review_of_assignment_id``
pointing back at the parent) carrying the REAL Test-leg host as its own
``machine_name``. Every test in this module deliberately gives the parent
a DIFFERENT ``machine_name`` from the smoke child, so a detector that
(wrongly) reads the parent's own ``machine_name`` would name the wrong
host or disagree with a fixture that swaps hosts around.
"""

from __future__ import annotations

from coord.board_doctor import (
    CAUSE_BASELINE_RED,
    CAUSE_HOST_ENV_BASELINE_RED,
    baseline_red_rows,
    host_env_baseline_red_host,
)
from coord.models import Assignment, Board


def _verdict(
    *,
    machine: str,
    repo: str,
    issue: int,
    test_state: str,
    test_confirmation: str | None = None,
    test_base_sha: str | None = None,
    finished_at: float = 0.0,
) -> tuple[Assignment, Assignment]:
    """A ``type="work"`` parent carrying the verdict + its ``type="smoke"``
    Test-leg child carrying *machine* as its own real host (#4312).

    The parent's own ``machine_name`` is a fixed, deliberately-different
    "worker-host" — never *machine* — so a test asserting on *machine*
    only passes when the detector reads the CHILD's host, not the
    parent's.
    """
    parent_id = f"work-{machine}-{issue}"
    parent = Assignment(
        machine_name="worker-host",
        repo_name=repo,
        issue_number=issue,
        issue_title=f"issue-{issue}",
        assignment_id=parent_id,
        status="done",
        type="work",
        test_state=test_state,
        test_confirmation=test_confirmation,
        test_base_sha=test_base_sha,
        finished_at=finished_at,
    )
    smoke_child = Assignment(
        machine_name=machine,
        repo_name=repo,
        issue_number=issue,
        issue_title=f"[test] issue-{issue}",
        assignment_id=f"smoke-{machine}-{issue}",
        status="done",
        type="smoke",
        review_of_assignment_id=parent_id,
        finished_at=finished_at,
    )
    return parent, smoke_child


def _board(*verdicts: tuple[Assignment, Assignment]) -> Board:
    completed: list[Assignment] = []
    for parent, smoke_child in verdicts:
        completed.extend((parent, smoke_child))
    return Board(completed=completed)


class TestHostEnvBaselineRedHost:
    """``host_env_baseline_red_host`` — the per-repo host-specific detector."""

    def test_one_host_red_another_host_green_on_the_same_base_names_the_host(self) -> None:
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
            _verdict(
                machine="macmini", repo="acme/widgets", issue=2,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=200.0,
            ),
            _verdict(
                machine="macmini", repo="acme/widgets", issue=3,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=100.0,
            ),
            _verdict(
                machine="precision", repo="acme/widgets", issue=4,
                test_state="passed", test_base_sha="deadbeef", finished_at=250.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") == "macmini"

    def test_every_host_red_is_not_host_specific(self) -> None:
        # Both hosts contributed to the window -- a repo-wide red base, not
        # one disagreeing host.
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
            _verdict(
                machine="precision", repo="acme/widgets", issue=2,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=200.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_no_other_host_has_run_at_all_is_not_host_specific(self) -> None:
        # Nothing contradicts the redness -- there is no positive evidence
        # the base itself is clean anywhere, so this must not guess a host.
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_other_hosts_green_run_was_on_a_different_base_does_not_count(self) -> None:
        # precision's passed verdict predates the commit that actually
        # broke the base -- it is not evidence THIS base is clean anywhere.
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
            _verdict(
                machine="precision", repo="acme/widgets", issue=2,
                test_state="passed", test_base_sha="oldsha", finished_at=100.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_a_genuine_pass_closes_the_window_so_an_older_red_run_is_ignored(self) -> None:
        # The repo's CURRENT streak is zero (the most recent verdict is a
        # genuine pass) -- an older red run from before that must not leak
        # into the window.
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="passed", test_base_sha="newsha", finished_at=300.0,
            ),
            _verdict(
                machine="macmini", repo="acme/widgets", issue=2,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="oldsha", finished_at=100.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_a_failed_verdict_in_between_is_skipped_not_treated_as_closing(self) -> None:
        # Mirrors coord.state._record_test_verdict_local: only a genuine
        # `passed` clears the streak -- a `failed` verdict neither extends
        # nor breaks the window.
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
            _verdict(
                machine="macmini", repo="acme/widgets", issue=2,
                test_state="failed", finished_at=250.0,
            ),
            _verdict(
                machine="macmini", repo="acme/widgets", issue=3,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=200.0,
            ),
            _verdict(
                machine="precision", repo="acme/widgets", issue=4,
                test_state="passed", test_base_sha="deadbeef", finished_at=150.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") == "macmini"

    def test_an_unconfirmed_pass_on_the_red_host_does_not_count_as_other_host_green(self) -> None:
        # Only a genuine (non-unconfirmed) pass from ANOTHER machine counts
        # -- this scenario has exactly one host in play at all, so there is
        # nothing to contrast the redness against.
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
            _verdict(
                machine="macmini", repo="acme/widgets", issue=2,
                test_state="passed", test_confirmation="unconfirmed",
                test_base_sha="deadbeef", finished_at=350.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_an_unconfirmed_pass_on_a_different_host_does_not_count_as_green(self) -> None:
        # #4312 review: an unconfirmed pass never ran an independent
        # re-run (missing toolchain, a confirmation timeout) -- it is zero
        # evidence the base is clean, even from a host that otherwise
        # disagrees with the red one. Must stay None, not wrongly name
        # macmini.
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
            _verdict(
                machine="precision", repo="acme/widgets", issue=2,
                test_state="passed", test_confirmation="unconfirmed",
                test_base_sha="deadbeef", finished_at=350.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_no_verdicts_at_all_is_not_host_specific(self) -> None:
        assert host_env_baseline_red_host(Board(), "acme/widgets") is None

    def test_a_different_repos_verdicts_are_not_mixed_in(self) -> None:
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
            _verdict(
                machine="precision", repo="acme/other", issue=2,
                test_state="passed", test_base_sha="deadbeef", finished_at=250.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_the_work_hosts_own_machine_name_is_never_the_answer(self) -> None:
        # The motivating incident (#4310): the WORK leg ran on a Linux
        # host, the Test leg macmini. A detector reading the parent row's
        # own `machine_name` would answer the Linux host (or `None`,
        # across several different work hosts) -- wrong either way, since
        # every red run actually happened on macmini.
        board = _board(
            _verdict(
                machine="macmini", repo="acme/widgets", issue=1,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=300.0,
            ),
            _verdict(
                machine="macmini", repo="acme/widgets", issue=2,
                test_state="skipped", test_confirmation="baseline_red",
                test_base_sha="deadbeef", finished_at=200.0,
            ),
            _verdict(
                machine="precision", repo="acme/widgets", issue=3,
                test_state="passed", test_base_sha="deadbeef", finished_at=250.0,
            ),
        )

        assert host_env_baseline_red_host(board, "acme/widgets") == "macmini"

    def test_a_fanout_legs_own_verdict_is_not_double_counted_via_the_parents_fold(
        self,
    ) -> None:
        # #3182: a fan-out leg self-records its own verdict onto its OWN
        # `type="smoke"` row before `finalize_smoke_fanout` folds the
        # worst-wins aggregate onto the parent. The parent's folded
        # aggregate must not ALSO be counted as a second, separate verdict
        # for the same Test round -- that would double the window and
        # could disagree with the persisted streak.
        parent_id = "work-fanout-1"
        parent = Assignment(
            machine_name="worker-host",
            repo_name="acme/widgets",
            issue_number=1,
            issue_title="issue-1",
            assignment_id=parent_id,
            status="done",
            type="work",
            test_state="skipped",
            test_confirmation="baseline_red",
            test_base_sha="deadbeef",
            finished_at=300.0,
        )
        leg = Assignment(
            machine_name="macmini",
            repo_name="acme/widgets",
            issue_number=1,
            issue_title="[test] issue-1 (macos)",
            assignment_id="smoke-fanout-1-macos",
            status="done",
            type="smoke",
            review_of_assignment_id=parent_id,
            test_state="skipped",
            test_confirmation="baseline_red",
            test_base_sha="deadbeef",
            finished_at=300.0,
        )
        other_parent, other_child = _verdict(
            machine="precision", repo="acme/widgets", issue=2,
            test_state="passed", test_base_sha="deadbeef", finished_at=250.0,
        )
        board = Board(completed=[parent, leg, other_parent, other_child])

        assert host_env_baseline_red_host(board, "acme/widgets") == "macmini"


class TestBaselineRedRowsHostEnvClassification:
    """``baseline_red_rows`` mints the sharper cause once a host is named."""

    def test_a_named_host_gets_the_host_env_cause_and_evidence(self) -> None:
        [row] = baseline_red_rows(
            {"acme/widgets": 3}, host_env_red_hosts={"acme/widgets": "macmini"},
        )

        assert row.cause == CAUSE_HOST_ENV_BASELINE_RED
        assert row.evidence == ("baseline_red_streak=3", "host=macmini")

    def test_no_named_host_keeps_the_plain_repo_wide_cause(self) -> None:
        [row] = baseline_red_rows({"acme/widgets": 3}, host_env_red_hosts={})

        assert row.cause == CAUSE_BASELINE_RED
        assert row.evidence == ("baseline_red_streak=3",)

    def test_omitting_the_parameter_entirely_keeps_the_pre_4312_behavior(self) -> None:
        [row] = baseline_red_rows({"acme/widgets": 3})

        assert row.cause == CAUSE_BASELINE_RED
        assert row.evidence == ("baseline_red_streak=3",)

    def test_a_host_named_for_an_unrelated_repo_does_not_leak_across(self) -> None:
        rows = baseline_red_rows(
            {"acme/widgets": 3, "acme/gadgets": 5},
            host_env_red_hosts={"acme/gadgets": "macmini"},
        )
        by_key = {row.key: row for row in rows}

        assert by_key["acme/widgets#0"].cause == CAUSE_BASELINE_RED
        assert by_key["acme/gadgets#0"].cause == CAUSE_HOST_ENV_BASELINE_RED
        assert by_key["acme/gadgets#0"].evidence == ("baseline_red_streak=5", "host=macmini")
