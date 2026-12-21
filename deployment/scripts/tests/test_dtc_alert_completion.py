# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A script's clear completes the code's open alerts only when no row of the code is active.

spec: .kiro/specs/2026-11-12-alert-completion-followons/spec.md (Decision 1)

Run: cd deployment && .venv/bin/python -m pytest scripts/tests/test_dtc_alert_completion.py -q
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import boto3
import pytest
from moto import mock_aws

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..")
for _p in (_SCRIPTS, os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dtc_alert_completion as dac  # noqa: E402
from _alert_tables import (  # noqa: E402
    alert_item, alert_status, create_alerts_table, create_dtc_table, put_alert,
)

_REGION = "us-west-2"
_NOW = datetime(2026, 11, 13, 1, 0, 0, tzinfo=timezone.utc)
_NOW_ISO = _NOW.isoformat()
_NOW_MS = int(_NOW.timestamp() * 1000)
_VID = "VEH-T-1"


@pytest.fixture()
def tables():
    for k, v in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                 ("AWS_SESSION_TOKEN", "testing"), ("AWS_DEFAULT_REGION", _REGION)):
        os.environ.setdefault(k, v)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=_REGION)
        yield create_dtc_table(ddb), create_alerts_table(ddb)


def _row(dtc, ts, code="B1000", status="CLEARED", **extra):
    item = {"vehicleId": _VID, "timestamp": ts, "code": code, "status": status}
    if status == "CLEARED":
        item["clearedDate"] = _NOW_ISO
    item.update(extra)
    dtc.put_item(Item=item)


# ── The gate ──────────────────────────────────────────────────────────────────

def test_completes_the_codes_open_alert_when_every_row_is_cleared(tables):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000)
    aid = put_alert(alerts, _VID, _NOW_MS - 5000, "B1000")

    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out == {"outcome": "completed", "completed": 1, "errors": 0, "activeRows": 0}
    item = alert_item(alerts, aid)
    assert item["status"] == "COMPLETED"
    assert item["updatedAt"] == _NOW_ISO


@pytest.mark.parametrize("status", ["SCHEDULED", "IN_PROGRESS"])
def test_completes_scheduled_and_in_progress_alerts_too(tables, status):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000)
    aid = put_alert(alerts, _VID, _NOW_MS - 5000, "B1000", status=status)

    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out["outcome"] == "completed"
    assert alert_status(alerts, aid) == "COMPLETED"


def test_an_active_row_of_the_code_keeps_its_alerts_open(tables):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 90_000)                       # the row the script cleared
    _row(dtc, _NOW_MS - 5000, status="ACTIVE", activeCode="B1000")   # a recent one it left
    aid = put_alert(alerts, _VID, _NOW_MS - 90_000, "B1000")

    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out == {"outcome": "kept", "completed": 0, "errors": 0, "activeRows": 1}
    assert alert_status(alerts, aid) == "OPEN"
    assert "updatedAt" not in alert_item(alerts, aid)


def test_active_means_the_readers_rule_not_status_active(tables):
    """A row with no status and no clear marker is active to every reader."""
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 90_000)
    dtc.put_item(Item={"vehicleId": _VID, "timestamp": _NOW_MS - 1000, "code": "B1000"})
    aid = put_alert(alerts, _VID, _NOW_MS - 90_000, "B1000")

    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out["outcome"] == "kept"
    assert out["activeRows"] == 1
    assert alert_status(alerts, aid) == "OPEN"


def test_a_row_cleared_by_marker_alone_does_not_hold_the_alerts(tables):
    """status ACTIVE but clearedAt set (the readers' rule says cleared)."""
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000, status="ACTIVE", clearedAt=_NOW_MS - 100)
    aid = put_alert(alerts, _VID, _NOW_MS - 5000, "B1000")

    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out["outcome"] == "completed"
    assert alert_status(alerts, aid) == "COMPLETED"


def test_other_codes_and_other_vehicles_are_untouched(tables):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000)
    other_code = put_alert(alerts, _VID, _NOW_MS - 4000, "P0420")
    other_vehicle = put_alert(alerts, "VEH-T-2", _NOW_MS - 4000, "B1000")
    no_code = put_alert(alerts, _VID, _NOW_MS - 3000, None)

    dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert alert_status(alerts, other_code) == "OPEN"
    assert alert_status(alerts, other_vehicle) == "OPEN"
    assert alert_status(alerts, no_code) == "OPEN"


def test_an_alert_raised_after_the_clear_instant_stays_open(tables):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000)
    before = put_alert(alerts, _VID, _NOW_MS - 5000, "B1000")
    after = put_alert(alerts, _VID, _NOW_MS + 60_000, "B1000", severity="HIGH")

    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out["completed"] == 1
    assert alert_status(alerts, before) == "COMPLETED"
    assert alert_status(alerts, after) == "OPEN"


def test_an_active_row_on_a_later_page_keeps_the_alerts():
    """The rows read follows LastEvaluatedKey (dtc_clear.code_rows), not one page."""
    pages = [
        {"Items": [{"vehicleId": _VID, "timestamp": 1, "code": "B1000", "status": "CLEARED"}],
         "LastEvaluatedKey": {"vehicleId": _VID, "timestamp": 1}},
        {"Items": [{"vehicleId": _VID, "timestamp": 2, "code": "B1000", "status": "ACTIVE"}]},
    ]
    dtc = mock.Mock()
    dtc.query.side_effect = pages
    alerts = mock.Mock()

    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out["outcome"] == "kept"
    assert out["activeRows"] == 1
    assert dtc.query.call_args_list[0].kwargs["ConsistentRead"] is True
    assert dtc.query.call_args_list[1].kwargs["ExclusiveStartKey"] == {"vehicleId": _VID, "timestamp": 1}
    alerts.query.assert_not_called()
    alerts.update_item.assert_not_called()


# ── Failures never raise and never touch alerts after a failed rows read ─────

def test_a_failed_rows_read_is_an_error_and_touches_no_alert():
    dtc = mock.Mock()
    dtc.query.side_effect = RuntimeError("throttled")
    alerts = mock.Mock()

    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out == {"outcome": "error", "completed": 0, "errors": 1, "activeRows": 0}
    alerts.query.assert_not_called()
    alerts.update_item.assert_not_called()


def test_a_failed_alert_write_is_an_error_with_the_count(tables):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000)
    put_alert(alerts, _VID, _NOW_MS - 5000, "B1000")
    put_alert(alerts, _VID, _NOW_MS - 4000, "B1000", severity="HIGH")

    class _Boom(Exception):
        response = {"Error": {"Code": "ProvisionedThroughputExceededException"}}

    real_update = alerts.update_item
    calls = []

    def flaky_update(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise _Boom()
        return real_update(**kw)

    with mock.patch.object(alerts, "update_item", side_effect=flaky_update):
        out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)

    assert out == {"outcome": "error", "completed": 1, "errors": 1, "activeRows": 0}


def test_a_raising_completion_helper_is_an_error_not_an_exception(tables):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000)
    with mock.patch.object(dac.dtc_clear, "complete_code_alerts", side_effect=RuntimeError("x")):
        out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)
    assert out["outcome"] == "error"
    assert out["errors"] == 1


@pytest.mark.parametrize("code", [None, "", 123])
def test_a_row_without_a_string_code_is_skipped(code):
    dtc, alerts = mock.Mock(), mock.Mock()
    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, code, _NOW_ISO)
    assert out == {"outcome": "skipped", "completed": 0, "errors": 0, "activeRows": 0}
    dtc.query.assert_not_called()
    alerts.update_item.assert_not_called()


# ── Reuse, not a copy ─────────────────────────────────────────────────────────

def test_the_rule_is_main_apis_dtc_clear_not_a_copy():
    expected = os.path.realpath(os.path.join(
        os.path.dirname(__file__), "..", "..", "..",
        "modules", "cms_ui", "source", "handlers", "main_api", "dtc_clear.py",
    ))
    assert os.path.realpath(dac.dtc_clear.__file__) == expected


def test_it_passes_the_clear_instant_to_main_apis_helper(tables):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000)
    with mock.patch.object(dac.dtc_clear, "complete_code_alerts", return_value=(2, 0)) as cca:
        out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", _NOW_ISO)
    cca.assert_called_once_with(alerts, _VID, "B1000", _NOW_ISO)
    assert out == {"outcome": "completed", "completed": 2, "errors": 0, "activeRows": 0}


@pytest.mark.parametrize("bad", ["2026-11-13T01:00:00", "not-a-time", None])
def test_a_naive_or_unparseable_instant_is_an_error_before_any_read(bad):
    """The instant bounds the alerts (`timestamp <=`) and becomes their updatedAt. A naive
    time would be read as local time by .timestamp() and shift the bound by hours."""
    dtc, alerts = mock.Mock(), mock.Mock()
    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", bad)
    assert out == {"outcome": "error", "completed": 0, "errors": 1, "activeRows": 0}
    dtc.query.assert_not_called()
    alerts.update_item.assert_not_called()


def test_an_offset_instant_other_than_utc_is_accepted(tables):
    dtc, alerts = tables
    _row(dtc, _NOW_MS - 5000)
    aid = put_alert(alerts, _VID, _NOW_MS - 5000, "B1000")
    est = _NOW.astimezone(timezone(timedelta(hours=-5))).isoformat()
    out = dac.complete_alerts_after_clear(dtc, alerts, _VID, "B1000", est)
    assert out["outcome"] == "completed"
    assert alert_status(alerts, aid) == "COMPLETED"
