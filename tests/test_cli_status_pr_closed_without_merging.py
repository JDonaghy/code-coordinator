"""#4351: `coord status` proactively surfaces the "approved + tested work,
no open PR" shape — `coord.entry_truth.reconcile_entry`'s own
`next_action=escalate ("PR closed without merging")` — instead of leaving
it discoverable only by an operator who already knows to run `coord gates
<repo> <issue>` directly (the vimcode#1810 gap).

`coord.board_doctor.escalate_pr_closed_rows` is unit-tested in isolation
(`tests/test_board_doctor.py`); this only pins that `coord status` reads
the persisted cause it writes and renders a labeled, actionable line for
it — never a live `gh` probe of its own.
"""

from __future__ import annotations

import coord.network as network_mod
from click.testing import CliRunner

from coord.board_doctor import CAUSE_PR_CLOSED_WITHOUT_MERGING
from coord.commands.status import status as status_cmd
from coord.state import record_board_doctor_observation


def _run_status(valid_config_path, monkeypatch) -> str:
    monkeypatch.setattr(network_mod, "check_all", lambda *a, **k: [])
    runner = CliRunner()
    result = runner.invoke(
        status_cmd, ["--config", str(valid_config_path)], catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    return result.output


def test_pr_closed_without_merging_row_is_surfaced(
    valid_config_path, monkeypatch, coord_db,
) -> None:
    record_board_doctor_observation("drive-queue", "api#4351", CAUSE_PR_CLOSED_WITHOUT_MERGING)

    output = _run_status(valid_config_path, monkeypatch)

    assert "Approved + tested, PR closed without merging" in output, output
    assert "api#4351" in output, output
    assert "coord gates api 4351" in output, output


def test_an_unrelated_cause_is_not_surfaced_as_pr_closed(
    valid_config_path, monkeypatch, coord_db,
) -> None:
    record_board_doctor_observation("drive-queue", "api#4352", "merge-conflict")

    output = _run_status(valid_config_path, monkeypatch)

    assert "Approved + tested, PR closed without merging" not in output, output
    assert "api#4352" not in output, output


def test_no_tracked_rows_prints_nothing_for_this_cause(
    valid_config_path, monkeypatch, coord_db,
) -> None:
    output = _run_status(valid_config_path, monkeypatch)

    assert "Approved + tested, PR closed without merging" not in output, output
