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
) -> Assignment:
    return Assignment(
        machine_name=machine,
        repo_name=repo,
        issue_number=issue,
        issue_title=f"issue-{issue}",
        assignment_id=f"aid-{machine}-{issue}",
        status="done",
        type="work",
        test_state=test_state,
        test_confirmation=test_confirmation,
        test_base_sha=test_base_sha,
        finished_at=finished_at,
    )


class TestHostEnvBaselineRedHost:
    """``host_env_baseline_red_host`` — the per-repo host-specific detector."""

    def test_one_host_red_another_host_green_on_the_same_base_names_the_host(self) -> None:
        board = Board(
            completed=[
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
            ]
        )

        assert host_env_baseline_red_host(board, "acme/widgets") == "macmini"

    def test_every_host_red_is_not_host_specific(self) -> None:
        # Both hosts contributed to the window -- a repo-wide red base, not
        # one disagreeing host.
        board = Board(
            completed=[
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
            ]
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_no_other_host_has_run_at_all_is_not_host_specific(self) -> None:
        # Nothing contradicts the redness -- there is no positive evidence
        # the base itself is clean anywhere, so this must not guess a host.
        board = Board(
            completed=[
                _verdict(
                    machine="macmini", repo="acme/widgets", issue=1,
                    test_state="skipped", test_confirmation="baseline_red",
                    test_base_sha="deadbeef", finished_at=300.0,
                ),
            ]
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_other_hosts_green_run_was_on_a_different_base_does_not_count(self) -> None:
        # precision's passed verdict predates the commit that actually
        # broke the base -- it is not evidence THIS base is clean anywhere.
        board = Board(
            completed=[
                _verdict(
                    machine="macmini", repo="acme/widgets", issue=1,
                    test_state="skipped", test_confirmation="baseline_red",
                    test_base_sha="deadbeef", finished_at=300.0,
                ),
                _verdict(
                    machine="precision", repo="acme/widgets", issue=2,
                    test_state="passed", test_base_sha="oldsha", finished_at=100.0,
                ),
            ]
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_a_genuine_pass_closes_the_window_so_an_older_red_run_is_ignored(self) -> None:
        # The repo's CURRENT streak is zero (the most recent verdict is a
        # genuine pass) -- an older red run from before that must not leak
        # into the window.
        board = Board(
            completed=[
                _verdict(
                    machine="macmini", repo="acme/widgets", issue=1,
                    test_state="passed", test_base_sha="newsha", finished_at=300.0,
                ),
                _verdict(
                    machine="macmini", repo="acme/widgets", issue=2,
                    test_state="skipped", test_confirmation="baseline_red",
                    test_base_sha="oldsha", finished_at=100.0,
                ),
            ]
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_a_failed_verdict_in_between_is_skipped_not_treated_as_closing(self) -> None:
        # Mirrors coord.state._record_test_verdict_local: only a genuine
        # `passed` clears the streak -- a `failed` verdict neither extends
        # nor breaks the window.
        board = Board(
            completed=[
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
            ]
        )

        assert host_env_baseline_red_host(board, "acme/widgets") == "macmini"

    def test_an_unconfirmed_pass_on_the_red_host_does_not_count_as_other_host_green(self) -> None:
        # Only a genuine (non-baseline_red) pass from ANOTHER machine counts
        # -- this scenario has exactly one host in play at all, so there is
        # nothing to contrast the redness against.
        board = Board(
            completed=[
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
            ]
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None

    def test_no_verdicts_at_all_is_not_host_specific(self) -> None:
        assert host_env_baseline_red_host(Board(), "acme/widgets") is None

    def test_a_different_repos_verdicts_are_not_mixed_in(self) -> None:
        board = Board(
            completed=[
                _verdict(
                    machine="macmini", repo="acme/widgets", issue=1,
                    test_state="skipped", test_confirmation="baseline_red",
                    test_base_sha="deadbeef", finished_at=300.0,
                ),
                _verdict(
                    machine="precision", repo="acme/other", issue=2,
                    test_state="passed", test_base_sha="deadbeef", finished_at=250.0,
                ),
            ]
        )

        assert host_env_baseline_red_host(board, "acme/widgets") is None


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
