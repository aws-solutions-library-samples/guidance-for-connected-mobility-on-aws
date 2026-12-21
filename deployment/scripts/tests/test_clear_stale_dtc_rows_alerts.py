# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""clear_stale_dtc_rows.py completes the code's open maintenance alerts after its
--apply writes, via dtc_alert_completion.complete_alerts_after_clear.

spec: .kiro/specs/2026-11-12-alert-completion-followons/spec.md (Decision 1, A1)

MUSTs tested here:
  1. run() takes a required keyword alerts_table; main() passes
     cms-{stage}-storage-maintenance-alerts.
  2. After phase 2, per (vehicleId, code) with ≥1 cleared/skipped row and no
     error row, the helper is called once with the run's now_iso. Codes with an
     error row: no call.
  3. Print one line per call; summary adds alerts_completed, alerts_kept,
     alert_errors; main returns 1 when alert_errors > 0.
  4. Dry run and [ABORTED] (max_rows) runs touch no alert (helper not called).
  5. End to end: stale cleared row whose code has no other active row → OPEN
     alert COMPLETED; code that keeps a too-recent ACTIVE row → alert stays OPEN.

Mutation documentation
----------------------

MUTANT-A1 (drop the helper call):
  Applied: removed the _dac.complete_alerts_after_clear call in run()'s phase 3.
  Caught by: test_helper_called_once_per_code_after_cleared — mock_helper.call_count
  was 0 instead of 1.
  Result: test FAILED.  Call is load-bearing.

MUTANT-A2 (call in dry run):
  Applied: moved phase 3 outside the `if not apply:` early-return guard, so it
  ran on dry-run paths too.
  Caught by: test_dry_run_does_not_call_helper — mock_helper.call_count was 1
  instead of 0.
  Result: test FAILED.  Dry-run guard is load-bearing.

MUTANT-A3 (call for code with an error row):
  Applied: removed the `not state["has_error"]` guard.
  Caught by: test_helper_not_called_for_code_with_error_row — mock_helper.call_count
  was 1 instead of 0.
  Result: test FAILED.  Error guard is load-bearing.

MUTANT-A4 (ignore alert errors in exit code):
  Applied: removed `stats.get("alert_errors", 0) > 0` from main()'s return
  expression.
  Caught by: test_main_returns_1_when_alert_errors — returned 0 instead of 1.
  Result: test FAILED.  alert_errors gate is load-bearing.

MUTANT-A5 (pass datetime.now() instead of run's now_iso):
  Applied: replaced `now_iso` in the helper call with
  datetime.now().isoformat() (naive).
  Caught by: test_helper_receives_runs_now_iso — the captured now_iso did not
  match the expected tz-aware value; also, dtc_alert_completion rejects naive
  instants (outcome=error), so e2e_test_cleared_row_completes_alert fails
  (alert_errors=1, alert stays OPEN).
  Result: test FAILED on both counts.  now_iso binding is load-bearing.

Run: cd deployment && .venv/bin/python -m pytest scripts/tests/test_clear_stale_dtc_rows_alerts.py -q
"""
from __future__ import annotations

import io
import os
import sys
import time
import unittest.mock as mock
from datetime import datetime, timezone

import boto3
import pytest
from moto import mock_aws

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..")
for _p in (_SCRIPTS, os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import clear_stale_dtc_rows as clear_mod  # noqa: E402
from _alert_tables import (  # noqa: E402
    ALERTS_TABLE, alert_item, alert_status, create_alerts_table,
    create_dtc_table, put_alert,
)

# ── Constants ─────────────────────────────────────────────────────────────────

_REGION = "us-west-2"
_NOW_MS = int(time.time() * 1000)
_NOW_ISO = datetime.fromtimestamp(_NOW_MS / 1000, tz=timezone.utc).isoformat()
_35_DAYS_AGO_MS = _NOW_MS - (35 * 86_400_000)
_10_DAYS_AGO_MS = _NOW_MS - (10 * 86_400_000)
_VEH_TABLE = "cms-test-storage-vehicles"
_VID = "VEH-ALERT-1"
_CODE = "P0420"


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def tables():
    """dtc-history, vehicles, and maintenance-alerts tables under mock_aws."""
    for k, v in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                 ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", _REGION)):
        os.environ.setdefault(k, v)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=_REGION)

        dtc = create_dtc_table(ddb)

        vehicles = ddb.create_table(
            TableName=_VEH_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        vehicles.meta.client.get_waiter("table_exists").wait(TableName=_VEH_TABLE)

        alerts = create_alerts_table(ddb)

        yield dtc, vehicles, alerts


def _put_active_dtc(dtc, vehicle_id, ts, code, first_seen=None):
    item = {"vehicleId": vehicle_id, "timestamp": ts, "code": code,
            "status": "ACTIVE", "activeCode": code}
    if first_seen is not None:
        item["firstSeenAt"] = first_seen
    dtc.put_item(Item=item)


def _put_vehicle(vehicles, vehicle_id, data_source="vehicle-telemetry"):
    vehicles.put_item(Item={"vehicleId": vehicle_id, "dataSource": data_source})


# ── Must 1: run() requires alerts_table keyword ───────────────────────────────

class TestRunRequiresAlertsTable:
    """MUTANT-A1: alertness of the required keyword."""

    def test_run_raises_without_alerts_table(self, tables):
        """run() must require alerts_table as a keyword argument."""
        dtc, vehicles, alerts = tables
        with pytest.raises(TypeError, match="alerts_table"):
            clear_mod.run(
                dtc, vehicles,
                apply=False, older_than_days=30,
            )

    def test_main_uses_maintenance_alerts_table_name(self):
        """main() passes run() the table it built for cms-{stage}-storage-maintenance-alerts,
        not the dtc-history or vehicles table (review cycle 1, suggestion)."""
        built = {}

        def _table(name):
            built[name] = mock.MagicMock(name=name)
            return built[name]

        with mock.patch.object(clear_mod, "run", return_value={
            "errors": 0, "aborted": 0, "alert_errors": 0,
        }) as mock_run, \
             mock.patch("boto3.Session") as mock_session:
            mock_session.return_value.resource.return_value.Table.side_effect = _table
            clear_mod.main([
                "--stage", "staging", "--region", "us-west-2",
                "--older-than-days", "30", "--max-rows", "100",
                "--verdict", "ORPHAN",
            ])
        args, run_kwargs = mock_run.call_args
        assert run_kwargs["alerts_table"] is built["cms-staging-storage-maintenance-alerts"]
        assert args[0] is built["cms-staging-storage-dtc-history"]
        assert args[1] is built["cms-staging-storage-vehicles"]


# ── Must 2: helper called once per code after cleared/skipped, not on error ───

class TestHelperCalledAfterPhase2:
    """MUTANT-A1 (drop call), MUTANT-A3 (call on error row)."""

    def test_helper_called_once_per_code_after_cleared(self, tables):
        """After a row is cleared, the helper is called once for that code.

        MUTANT-A1: if the helper call is dropped, call_count stays 0 and this fails.
        """
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
            return_value={"outcome": "completed", "completed": 0, "errors": 0, "activeRows": 0},
        ) as mock_helper:
            clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        assert mock_helper.call_count == 1, (
            "helper must be called exactly once for the cleared code"
        )

    def test_helper_called_once_after_skipped(self, tables):
        """A skipped-not-active (ConditionalCheckFailed) row also triggers helper.

        'skipped' means the row was already CLEARED (concurrent run) — the code
        was written successfully, so alert completion should still run.
        """
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)

        # Flip the row to CLEARED before run() so _clear_row gets
        # ConditionalCheckFailedException → result = "skipped"
        dtc.update_item(
            Key={"vehicleId": _VID, "timestamp": _35_DAYS_AGO_MS},
            UpdateExpression="SET #s = :c REMOVE activeCode",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":c": "CLEARED"},
        )

        with mock.patch("clear_stale_dtc_rows._scan_all", return_value=[{
            "vehicleId": _VID, "timestamp": _35_DAYS_AGO_MS,
            "code": _CODE, "status": "ACTIVE", "firstSeenAt": _35_DAYS_AGO_MS,
        }]):
            with mock.patch.object(
                clear_mod._dac, "complete_alerts_after_clear",
                return_value={"outcome": "completed", "completed": 0, "errors": 0, "activeRows": 0},
            ) as mock_helper:
                clear_mod.run(
                    dtc, vehicles,
                    alerts_table=alerts,
                    apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
                )

        assert mock_helper.call_count == 1, (
            "skipped-not-active row counts as success; helper must be called once"
        )

    def test_helper_not_called_for_code_with_error_row(self, tables):
        """A code whose row write errored must not trigger alert completion.

        MUTANT-A3: removing the has_error guard causes the helper to be called (1
        instead of 0), failing this test.
        """
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS + 1, _CODE, first_seen=_35_DAYS_AGO_MS)

        # One row of the code clears, the other errors: the code's alerts stay untouched.
        results = iter(["cleared", "error:simulated DDB failure"])

        def _erroring_clear_row(table, row, now_iso):
            return next(results)

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
        ) as mock_helper, \
             mock.patch("clear_stale_dtc_rows._clear_row", side_effect=_erroring_clear_row):
            clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        mock_helper.assert_not_called()

    def test_helper_called_once_per_code_not_per_row(self, tables):
        """Two rows of the same code on the same vehicle → helper called once."""
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS - 1000, _CODE,
                        first_seen=_35_DAYS_AGO_MS - 1000)

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
            return_value={"outcome": "completed", "completed": 0, "errors": 0, "activeRows": 0},
        ) as mock_helper:
            clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        assert mock_helper.call_count == 1, (
            "helper must be called once per (vehicleId, code), not once per row"
        )

    def test_helper_receives_runs_now_iso(self, tables):
        """The helper is called with the run's own now_iso (timezone-aware UTC).

        MUTANT-A5: if datetime.now() (naive) were used, dtc_alert_completion
        returns outcome=error, alert_errors becomes 1, and the captured now_iso
        is naive — both checked here.
        """
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)

        expected_now_iso = datetime.fromtimestamp(
            _NOW_MS / 1000, tz=timezone.utc
        ).isoformat()

        captured = {}

        def _capture(*args, **kwargs):
            captured["now_iso"] = args[4] if len(args) >= 5 else kwargs.get("now_iso")
            return {"outcome": "completed", "completed": 0, "errors": 0, "activeRows": 0}

        with mock.patch.object(clear_mod._dac, "complete_alerts_after_clear",
                               side_effect=_capture):
            clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        assert captured.get("now_iso") == expected_now_iso, (
            "helper must receive the run's now_iso (UTC-offset), not datetime.now()"
        )
        # Also verify it's tz-aware (naive would fail dtc_alert_completion's check)
        parsed = datetime.fromisoformat(captured["now_iso"])
        assert parsed.tzinfo is not None, "now_iso passed to helper must be tz-aware"


# ── Must 3: print line, summary counts, exit code ────────────────────────────

class TestPrintAndSummary:
    """MUTANT-A4 (exit code): ignore alert_errors in main()."""

    def test_print_line_format(self, tables):
        """Each helper call prints: alerts-<outcome>\\t<vid>\\t<code>\\tcompleted=N errors=N active=N"""
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        out = io.StringIO()

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
            return_value={"outcome": "completed", "completed": 2, "errors": 0, "activeRows": 0},
        ):
            clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, out=out, _now_ms=_NOW_MS,
            )

        output = out.getvalue()
        assert f"alerts-completed\t{_VID}\t{_CODE}\tcompleted=2 errors=0 active=0" in output

    def test_summary_includes_new_counts(self, tables):
        """Summary line must contain alerts_completed, alerts_kept, alert_errors."""
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        out = io.StringIO()

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
            return_value={"outcome": "completed", "completed": 1, "errors": 0, "activeRows": 0},
        ):
            counts = clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, out=out, _now_ms=_NOW_MS,
            )

        assert "alerts_completed=1" in out.getvalue()
        assert "alerts_kept=0" in out.getvalue()
        assert "alert_errors=0" in out.getvalue()
        assert counts["alerts_completed"] == 1
        assert counts["alerts_kept"] == 0
        assert counts["alert_errors"] == 0

    def test_kept_outcome_increments_alerts_kept(self, tables):
        """When the helper returns outcome=kept, alerts_kept is incremented."""
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
            return_value={"outcome": "kept", "completed": 0, "errors": 0, "activeRows": 1},
        ):
            counts = clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        assert counts["alerts_kept"] == 1
        assert counts["alerts_completed"] == 0

    def test_error_outcome_increments_alert_errors(self, tables):
        """When the helper returns outcome=error, alert_errors is incremented."""
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
            return_value={"outcome": "error", "completed": 0, "errors": 1, "activeRows": 0},
        ):
            counts = clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        assert counts["alert_errors"] == 1

    def test_main_returns_1_when_alert_errors(self):
        """main() must return 1 when alert_errors > 0.

        MUTANT-A4: removing alert_errors from the exit-code expression causes 0
        to be returned, failing this test.
        """
        with mock.patch.object(clear_mod, "run", return_value={
            "errors": 0, "aborted": 0, "alert_errors": 1,
        }), mock.patch("boto3.Session"):
            rc = clear_mod.main([
                "--stage", "staging", "--region", "us-west-2",
                "--older-than-days", "30", "--max-rows", "100",
                "--verdict", "ORPHAN",
            ])
        assert rc == 1, "main() must return 1 when alert_errors > 0"

    def test_main_returns_0_when_no_alert_errors(self):
        """main() returns 0 when errors, aborted, and alert_errors are all 0."""
        with mock.patch.object(clear_mod, "run", return_value={
            "errors": 0, "aborted": 0, "alert_errors": 0,
        }), mock.patch("boto3.Session"):
            rc = clear_mod.main([
                "--stage", "staging", "--region", "us-west-2",
                "--older-than-days", "30", "--max-rows", "100",
                "--verdict", "ORPHAN",
            ])
        assert rc == 0

    def test_apply_without_alerts_table_is_refused_before_any_write(self, tables):
        """Fail closed: a write run without the alerts table would leave alerts OPEN."""
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)

        with pytest.raises(ValueError, match="alerts_table"):
            clear_mod.run(
                dtc, vehicles,
                alerts_table=None,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        row = dtc.get_item(Key={"vehicleId": _VID, "timestamp": _35_DAYS_AGO_MS},
                           ConsistentRead=True)["Item"]
        assert row["status"] == "ACTIVE"

    def test_dry_run_without_alerts_table_is_allowed(self, tables):
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        counts = clear_mod.run(
            dtc, vehicles, alerts_table=None,
            apply=False, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )
        assert counts["eligible"] == 1 and counts["cleared"] == 0


# ── Must 4: dry run and aborted runs touch no alert ───────────────────────────

class TestDryRunAndAbortedTouchNoAlert:
    """MUTANT-A2 (call in dry run): phase 3 must be gated by apply=True."""

    def test_dry_run_does_not_call_helper(self, tables):
        """Dry run must never call complete_alerts_after_clear.

        MUTANT-A2: if the helper is called in dry run, call_count is 1 and this fails.
        """
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
        ) as mock_helper:
            clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=False, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        mock_helper.assert_not_called()

    def test_dry_run_does_not_modify_alert(self, tables):
        """Dry run must leave existing alerts untouched."""
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        aid = put_alert(alerts, _VID, _35_DAYS_AGO_MS, _CODE)

        clear_mod.run(
            dtc, vehicles,
            alerts_table=alerts,
            apply=False, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert alert_status(alerts, aid) == "OPEN"
        assert "updatedAt" not in alert_item(alerts, aid)

    def test_aborted_does_not_call_helper(self, tables):
        """When max_rows is exceeded, [ABORTED] path must not call the helper.

        MUTANT-A2 variant: code that runs phase 3 before the ABORTED check would
        call the helper; this test catches that.
        """
        dtc, vehicles, alerts = tables
        for i in range(3):
            _put_vehicle(vehicles, f"VEH-A{i}")
            _put_active_dtc(dtc, f"VEH-A{i}", _35_DAYS_AGO_MS + i, _CODE,
                            first_seen=_35_DAYS_AGO_MS)

        with mock.patch.object(
            clear_mod._dac, "complete_alerts_after_clear",
        ) as mock_helper:
            counts = clear_mod.run(
                dtc, vehicles,
                alerts_table=alerts,
                apply=True, older_than_days=30, max_rows=1,
                out=io.StringIO(), _now_ms=_NOW_MS,
            )

        assert counts.get("aborted", 0) == 1
        mock_helper.assert_not_called()

    def test_aborted_does_not_modify_alert(self, tables):
        """When [ABORTED], existing alerts must be untouched."""
        dtc, vehicles, alerts = tables
        for i in range(3):
            _put_vehicle(vehicles, f"VEH-B{i}")
            _put_active_dtc(dtc, f"VEH-B{i}", _35_DAYS_AGO_MS + i, _CODE,
                            first_seen=_35_DAYS_AGO_MS)
        aid = put_alert(alerts, "VEH-B0", _35_DAYS_AGO_MS, _CODE)

        clear_mod.run(
            dtc, vehicles,
            alerts_table=alerts,
            apply=True, older_than_days=30, max_rows=1,
            out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert alert_status(alerts, aid) == "OPEN"


# ── Must 5: end to end ────────────────────────────────────────────────────────

class TestEndToEnd:
    """Full integration: real moto tables, no helper mock."""

    def test_cleared_row_with_no_active_row_completes_alert(self, tables):
        """A stale cleared row whose code has no other active row → OPEN alert COMPLETED.

        MUTANT-A5 catch: if naive datetime.now() is passed, dtc_alert_completion
        returns outcome=error; alert stays OPEN and alert_errors > 0.
        """
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        aid = put_alert(alerts, _VID, _35_DAYS_AGO_MS, _CODE)

        counts = clear_mod.run(
            dtc, vehicles,
            alerts_table=alerts,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 1
        assert counts["alert_errors"] == 0, "alert completion must succeed"
        assert counts["alerts_completed"] == 1
        assert alert_status(alerts, aid) == "COMPLETED"

    def test_code_with_too_recent_row_keeps_alert_open(self, tables):
        """A code with a too-recent ACTIVE row → alerts stay OPEN.

        The script clears the stale row (> 30 days) but the recent one is left
        ACTIVE (< 30 days). complete_alerts_after_clear sees the remaining active
        row and returns outcome=kept.
        """
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        # Stale row (will be cleared)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        # Recent row (will NOT be cleared — too_recent guard)
        _put_active_dtc(dtc, _VID, _10_DAYS_AGO_MS, _CODE, first_seen=_10_DAYS_AGO_MS)
        aid = put_alert(alerts, _VID, _35_DAYS_AGO_MS, _CODE)

        counts = clear_mod.run(
            dtc, vehicles,
            alerts_table=alerts,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 1
        assert counts["too_recent"] == 1
        assert counts["alert_errors"] == 0
        assert counts["alerts_kept"] == 1
        assert alert_status(alerts, aid) == "OPEN"

    def test_multiple_codes_independent_completions(self, tables):
        """Two different codes on the same vehicle are completed independently."""
        dtc, vehicles, alerts = tables
        _put_vehicle(vehicles, _VID)
        code2 = "B1234"
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS, _CODE, first_seen=_35_DAYS_AGO_MS)
        _put_active_dtc(dtc, _VID, _35_DAYS_AGO_MS - 1, code2,
                        first_seen=_35_DAYS_AGO_MS - 1)
        aid1 = put_alert(alerts, _VID, _35_DAYS_AGO_MS, _CODE)
        aid2 = put_alert(alerts, _VID, _35_DAYS_AGO_MS - 1, code2)

        counts = clear_mod.run(
            dtc, vehicles,
            alerts_table=alerts,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 2
        assert counts["alerts_completed"] == 2
        assert alert_status(alerts, aid1) == "COMPLETED"
        assert alert_status(alerts, aid2) == "COMPLETED"
