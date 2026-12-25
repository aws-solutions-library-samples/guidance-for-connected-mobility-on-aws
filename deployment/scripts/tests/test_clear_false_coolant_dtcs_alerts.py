# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""clear_false_coolant_dtcs.run() completes the code's open alerts after row writes.

spec: .kiro/specs/2026-11-12-alert-completion-followons/spec.md (Decision 1)

Run: cd deployment && .venv/bin/python -m pytest scripts/tests/test_clear_false_coolant_dtcs_alerts.py -q
"""
from __future__ import annotations

import io
import os
import sys
from datetime import datetime, timezone
from unittest import mock

import boto3
import pytest
from moto import mock_aws

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..")
for _p in (_SCRIPTS, os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import clear_false_coolant_dtcs as mod  # noqa: E402
from _alert_tables import (  # noqa: E402
    ALERTS_TABLE, alert_item, alert_status, create_alerts_table, create_dtc_table, put_alert,
)

_REGION = "us-west-2"
_STAGE = "test"
_DTC_TABLE = f"cms-{_STAGE}-storage-dtc-history"
_ALERTS_TABLE = f"cms-{_STAGE}-storage-maintenance-alerts"
_NOW = datetime(2026, 11, 13, 1, 0, 0, tzinfo=timezone.utc)
_NOW_ISO = _NOW.isoformat()
_NOW_MS = int(_NOW.timestamp() * 1000)
_VID = "VEH-C-1"

OVERHEAT = "maintenance.coolant_critical_overheat"


@pytest.fixture()
def tables():
    for k, v in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                 ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", _REGION)):
        os.environ.setdefault(k, v)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=_REGION)
        yield create_dtc_table(ddb, _DTC_TABLE), create_alerts_table(ddb, _ALERTS_TABLE)


def _dtc_row(dtc, vid=_VID, ts=None, code="P0217", status="ACTIVE",
             actual=185.1, trigger=OVERHEAT):
    ts = ts if ts is not None else _NOW_MS - 5000
    desc = f"Engine coolant critically overheated (actual: {actual:.1f})"
    item = {
        "vehicleId": vid, "timestamp": ts, "code": code, "status": status,
        "description": desc, "triggerEventId": trigger,
    }
    dtc.put_item(Item=item)
    return item


# ── end-to-end: apply clears rows and completes alerts ───────────────────────

# MUTANT: drop helper call → alert stays OPEN, counts show 0 alerts_completed
def test_apply_completes_open_alert_after_clearing_row(tables):
    dtc, alerts = tables
    _dtc_row(dtc)
    aid = put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")

    counts = mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                     out=io.StringIO(), now_iso=_NOW_ISO)

    assert counts["cleared"] == 1
    assert counts["alerts_completed"] == 1
    assert counts["alert_errors"] == 0
    assert alert_status(alerts, aid) == "COMPLETED"
    assert alert_item(alerts, aid)["updatedAt"] == _NOW_ISO


# MUTANT: call per row instead of per code (assert call count = 1 for 2 rows)
def test_two_rows_same_code_calls_helper_once(tables):
    dtc, alerts = tables
    _dtc_row(dtc, ts=_NOW_MS - 10_000, code="P0217")
    _dtc_row(dtc, ts=_NOW_MS - 5_000, code="P0217")
    aid = put_alert(alerts, _VID, _NOW_MS - 10_000, "P0217")

    import dtc_alert_completion as _dac
    with mock.patch.object(_dac, "complete_alerts_after_clear",
                           wraps=_dac.complete_alerts_after_clear) as spy:
        mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                out=io.StringIO(), now_iso=_NOW_ISO)

    # exactly one call per unique (vehicleId, code) pair, not one per row
    assert spy.call_count == 1
    assert alert_status(alerts, aid) == "COMPLETED"


def test_two_codes_two_helper_calls(tables):
    dtc, alerts = tables
    _dtc_row(dtc, ts=_NOW_MS - 9000, code="P0217")
    _dtc_row(dtc, ts=_NOW_MS - 8000, code="B0001_FIRE",
             trigger="maintenance.thermal_runaway", actual=200.0)
    aid_p = put_alert(alerts, _VID, _NOW_MS - 9000, "P0217")
    aid_b = put_alert(alerts, _VID, _NOW_MS - 8000, "B0001_FIRE")

    import dtc_alert_completion as _dac
    with mock.patch.object(_dac, "complete_alerts_after_clear",
                           wraps=_dac.complete_alerts_after_clear) as spy:
        counts = mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                         out=io.StringIO(), now_iso=_NOW_ISO)

    assert spy.call_count == 2
    assert counts["alerts_completed"] == 2
    assert alert_status(alerts, aid_p) == "COMPLETED"
    assert alert_status(alerts, aid_b) == "COMPLETED"


def test_skipped_not_active_still_triggers_helper(tables):
    """Race: row already CLEARED by someone else → skipped-not-active → helper still called."""
    dtc, alerts = tables
    _dtc_row(dtc)  # row is ACTIVE
    aid = put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")

    class _Cond(Exception):
        response = {"Error": {"Code": "ConditionalCheckFailedException"}}

    with mock.patch.object(dtc, "update_item", side_effect=_Cond()):
        # simulate: clear_row returns False (skipped-not-active), not True
        # but code_rows will now see the ACTIVE row (we didn't actually clear it)
        # For this test, patch code_rows to return no active rows so the helper completes
        import dtc_clear as dc
        with mock.patch.object(dc, "code_rows", return_value=[]):
            counts = mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                             out=io.StringIO(), now_iso=_NOW_ISO)

    assert counts["skipped"] == 1
    assert counts["alerts_completed"] == 1
    assert alert_status(alerts, aid) == "COMPLETED"


def test_output_line_printed_per_code(tables):
    dtc, alerts = tables
    _dtc_row(dtc)
    put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")

    out = io.StringIO()
    mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
            out=out, now_iso=_NOW_ISO)
    text = out.getvalue()

    assert "alerts-completed\t" in text
    assert f"\t{_VID}\t" in text
    assert "completed=1" in text
    assert "errors=0" in text
    assert "active=0" in text


# ── dry run: helper never called ─────────────────────────────────────────────

# MUTANT: call helper in dry run → spy.call_count becomes 1, assertion fails
def test_dry_run_does_not_call_helper(tables):
    dtc, alerts = tables
    _dtc_row(dtc)

    import dtc_alert_completion as _dac
    with mock.patch.object(_dac, "complete_alerts_after_clear") as spy:
        counts = mod.run(dtc, apply=False, include_residue=False, alerts_table=alerts,
                         out=io.StringIO(), now_iso=_NOW_ISO)

    spy.assert_not_called()
    assert counts.get("alerts_completed", 0) == 0
    assert counts.get("alert_errors", 0) == 0


# ── alert errors surfaced in counts and main() return code ───────────────────

# MUTANT: ignore alert_errors in counts / main() returns 0 → assertion fails
def test_main_returns_1_on_alert_errors(tables):
    dtc, alerts = tables
    _dtc_row(dtc)

    import dtc_alert_completion as _dac

    # patch helper to report an error outcome
    def _error_helper(*args, **kwargs):
        return {"outcome": "error", "completed": 0, "errors": 1, "activeRows": 0}

    with mock.patch.object(_dac, "complete_alerts_after_clear", side_effect=_error_helper):
        rc = mod.main(
            ["--stage", _STAGE, "--region", _REGION, "--apply"],
            table_factory=lambda s, r: (dtc, alerts),
        )

    assert rc == 1


def test_main_returns_0_when_no_alert_errors(tables):
    dtc, alerts = tables
    _dtc_row(dtc)
    put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")

    rc = mod.main(
        ["--stage", _STAGE, "--region", _REGION, "--apply"],
        table_factory=lambda s, r: (dtc, alerts),
    )

    assert rc == 0


def test_alert_error_count_in_counts(tables):
    dtc, alerts = tables
    _dtc_row(dtc)

    import dtc_alert_completion as _dac

    with mock.patch.object(_dac, "complete_alerts_after_clear",
                           return_value={"outcome": "error", "completed": 0, "errors": 1, "activeRows": 0}):
        counts = mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                         out=io.StringIO(), now_iso=_NOW_ISO)

    assert counts["alert_errors"] == 1


# ── alerts_kept count ─────────────────────────────────────────────────────────

def test_active_row_left_keeps_alert_and_records_count(tables):
    dtc, alerts = tables
    # false row to clear
    _dtc_row(dtc, ts=_NOW_MS - 90_000)
    # a recent ACTIVE row of the same code (not in COOLANT_RULES scan because it
    # has no matching description — but code_rows will see it)
    dtc.put_item(Item={"vehicleId": _VID, "timestamp": _NOW_MS - 100,
                       "code": "P0217", "status": "ACTIVE"})
    aid = put_alert(alerts, _VID, _NOW_MS - 90_000, "P0217")

    counts = mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                     out=io.StringIO(), now_iso=_NOW_ISO)

    # the row was cleared (action=cleared), cleared_codes gets the pair,
    # but code_rows sees an ACTIVE row → outcome=kept
    assert counts["alert_errors"] == 0
    assert counts["alerts_kept"] == 1
    assert alert_status(alerts, aid) == "OPEN"


def test_a_correct_rules_p0217_left_active_keeps_the_alert_open(tables):
    """The coolant fix never selects a P0217 raised by maintenance.high_engine_temp; that
    row stays ACTIVE, so the code's alert must stay OPEN even though a false row cleared."""
    dtc, alerts = tables
    _dtc_row(dtc, ts=_NOW_MS - 90_000)
    _dtc_row(dtc, ts=_NOW_MS - 1000, actual=262.0, trigger="maintenance.high_engine_temp")
    aid = put_alert(alerts, _VID, _NOW_MS - 90_000, "P0217")

    counts = mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                     out=io.StringIO(), now_iso=_NOW_ISO)

    assert counts["cleared"] == 1
    assert counts["alerts_kept"] == 1 and counts["alerts_completed"] == 0
    assert alert_status(alerts, aid) == "OPEN"


def test_apply_without_alerts_table_is_refused_before_any_write(tables):
    dtc, alerts = tables
    _dtc_row(dtc, ts=_NOW_MS - 5000)
    with pytest.raises(ValueError, match="alerts_table"):
        mod.run(dtc, apply=True, include_residue=False, alerts_table=None,
                out=io.StringIO(), now_iso=_NOW_ISO)
    row = dtc.get_item(Key={"vehicleId": _VID, "timestamp": _NOW_MS - 5000},
                       ConsistentRead=True)["Item"]
    assert row["status"] == "ACTIVE"


def test_the_summary_line_carries_the_alert_counts(tables):
    dtc, alerts = tables
    _dtc_row(dtc, ts=_NOW_MS - 5000)
    put_alert(alerts, _VID, _NOW_MS - 5000, "P0217")
    out = io.StringIO()
    mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts, out=out, now_iso=_NOW_ISO)
    assert "alerts_completed=1 alerts_kept=0 alert_errors=0" in out.getvalue()


# ── A failed row write: that code's alerts stay alone, the others still complete (review c1 W5) ──

class _WriteFailure(Exception):
    response = {"Error": {"Code": "ProvisionedThroughputExceededException"}}

    def __init__(self):
        super().__init__("SECRET-ISH exception message with row detail")


def _failing_on(dtc, failing_vid):
    real = dtc.update_item

    def update_item(**kw):
        if kw["Key"]["vehicleId"] == failing_vid:
            raise _WriteFailure()
        return real(**kw)
    return update_item


def test_a_failed_write_on_one_code_still_completes_the_other_codes_alerts(tables):
    dtc, alerts = tables
    _dtc_row(dtc, vid="VEH-OK", ts=_NOW_MS - 9000)
    _dtc_row(dtc, vid="VEH-BAD", ts=_NOW_MS - 8000)
    ok = put_alert(alerts, "VEH-OK", _NOW_MS - 9000, "P0217")
    bad = put_alert(alerts, "VEH-BAD", _NOW_MS - 8000, "P0217")
    out = io.StringIO()

    with mock.patch.object(dtc, "update_item", side_effect=_failing_on(dtc, "VEH-BAD")):
        counts = mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                         out=out, now_iso=_NOW_ISO)

    assert counts["errors"] == 1 and counts["cleared"] == 1
    assert alert_status(alerts, ok) == "COMPLETED"
    assert alert_status(alerts, bad) == "OPEN"
    assert "error\tVEH-BAD\tP0217" in out.getvalue()
    assert "_WriteFailure" in out.getvalue()
    # The error line names the exception class only: no message, no description text.
    assert "SECRET-ISH" not in out.getvalue()
    assert "critically overheated" not in out.getvalue()
    assert "alerts-completed\tVEH-OK\tP0217" in out.getvalue()
    assert "VEH-BAD\tP0217\tcompleted=" not in out.getvalue()


def test_a_code_with_one_cleared_and_one_failed_row_keeps_its_alerts(tables):
    dtc, alerts = tables
    _dtc_row(dtc, ts=_NOW_MS - 9000)
    _dtc_row(dtc, ts=_NOW_MS - 8000)
    aid = put_alert(alerts, _VID, _NOW_MS - 9000, "P0217")
    real = dtc.update_item

    def update_item(**kw):
        if kw["Key"]["timestamp"] == _NOW_MS - 8000:
            raise _WriteFailure()
        return real(**kw)

    with mock.patch.object(dtc, "update_item", side_effect=update_item), \
            mock.patch.object(mod._dac, "complete_alerts_after_clear") as helper:
        counts = mod.run(dtc, apply=True, include_residue=False, alerts_table=alerts,
                         out=io.StringIO(), now_iso=_NOW_ISO)

    assert counts["errors"] == 1 and counts["cleared"] == 1
    helper.assert_not_called()
    assert alert_status(alerts, aid) == "OPEN"


def test_main_exits_1_on_a_row_write_error(tables):
    dtc, alerts = tables
    _dtc_row(dtc, vid="VEH-BAD", ts=_NOW_MS - 8000)
    with mock.patch.object(dtc, "update_item", side_effect=_failing_on(dtc, "VEH-BAD")):
        rc = mod.main(["--stage", "staging", "--region", "us-west-2", "--apply"],
                      table_factory=lambda s, r: (dtc, alerts))
    assert rc == 1
