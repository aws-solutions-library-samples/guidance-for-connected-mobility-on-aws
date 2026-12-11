"""The refresh's metrics record, which the refresh alarms read.

Issue: issues/2026-10-06-fi-refresh-has-no-alarm/.

Pins:
  1. Every scheduled refresh run prints exactly ONE CloudWatch embedded-metric
     (EMF) record to stdout, on success and on failure, and the line is the JSON
     object alone (a `logging` line carries a prefix and CloudWatch ignores it).
  2. The namespace, metric names and the `Stage` dimension are the ones the
     alarms in deployment/stacks/ui_stack.py read. Written out here, never read
     from `index`, so a rename on either side fails a test
     (deployment/stacks/tests/test_ui_stack_fi_refresh_alarms.py restates the
     same literals for the stack).
  3. Values: succeeded/failed are 1/0 and complementary; scopes-not-computed is
     the count of scopes the run could not compute, including on a run that
     failed afterwards; seconds is measured from the handler's start.
  4. A metrics failure never changes the refresh's outcome.
  5. Requests never print a record.
"""
from __future__ import annotations

import datetime
import json
import logging
from unittest.mock import patch

import pytest

from services.fleet_intelligence import index, lifecycle_cache
from services.fleet_intelligence.tests._views import FakeS3, FakeVehiclesDDB

_NOW = datetime.datetime(2026, 10, 6, 16, 0, tzinfo=datetime.timezone.utc)
_OUTPUT_LOC = "s3://cms-staging-athena-results-111111111111-us-east-1/fleet-intelligence/"
_REFRESH_EVENT = {"fleetIntelligenceTask": "refresh-lifecycle-cache"}

# The contract with the alarms, restated (see module docstring, pin 2).
_NAMESPACE = "CMS/FleetIntelligence"
_SUCCEEDED = "LifecycleRefreshSucceeded"
_FAILED = "LifecycleRefreshFailed"
_NOT_COMPUTED = "LifecycleScopesNotComputed"
_SECONDS = "LifecycleRefreshSeconds"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUTPUT_LOC)
    monkeypatch.setenv("ADP_REGION", "us-east-1")
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("FI_WINDOW_MONTHS", "12")
    monkeypatch.setenv("FI_LIFECYCLE_WINDOW_MONTHS", "36")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
    monkeypatch.setattr(lifecycle_cache, "utcnow", lambda: _NOW)


def _row(vid: str, fleet: str, month: str, cost) -> dict:
    return {
        "vehicleId": vid, "vin": f"VIN-{vid}", "fleetId": fleet, "yearMonth": month,
        "maintenanceCost": cost, "fuelCost": 10.0, "totalMiles": 1000.0,
        "provenance": "simulated", "make": "Meridian",
    }


def _good(vid: str, fleet: str) -> list[dict]:
    return [_row(vid, fleet, m, 100.0 + i) for i, m in enumerate(("2025-10", "2025-11", "2025-12"))]


def _bad(vid: str, fleet: str) -> list[dict]:
    rows = _good(vid, fleet)
    rows[1]["maintenanceCost"] = None   # the lifecycle analysis refuses this vehicle
    return rows


def _refresh(rows, failure=None, s3=None, clock=None):
    """Run the scheduled refresh through handler() with the Athena reads stubbed.
    G6-D2: also pre-populates the cost snapshot so _rebuild_views doesn't try
    to refresh it via Athena.
    """
    from services.fleet_intelligence.tests._views import put_snapshot, _snapshot_from_rows
    from services.fleet_intelligence import cost_views as _cost_views
    import boto3 as _real_boto3

    s3 = s3 or FakeS3()
    ticks = iter(clock or [100.0, 142.5])

    # Pre-populate snapshot so no Athena call is needed for CPM.
    snap_rows = rows.get("cost") or rows.get("lifecycle") or []
    snap = _snapshot_from_rows(snap_rows, _NOW, index._window_months())
    put_snapshot(s3, snap, index._window_months())

    with (
        patch.object(index, "_read_portal_rows", lambda **_kw: (
            {k: v for k, v in rows.items() if k != "cost"}, failure
        )),
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(_cost_views, "_utcnow", lambda: _NOW),
        patch.object(_real_boto3, "resource", lambda *_a, **_k: FakeVehiclesDDB()),
        patch.object(index, "_monotonic", lambda: next(ticks, 142.5)),
    ):
        return index.handler(dict(_REFRESH_EVENT), None)


def _records(captured: str) -> list[dict]:
    """Every stdout line that is an EMF record, each parsed as the WHOLE line."""
    out = []
    for line in captured.splitlines():
        if "CloudWatchMetrics" in line:
            out.append(json.loads(line))   # raises if anything but the JSON is on the line
    return out


def _assert_shape(record: dict) -> None:
    meta = record["_aws"]
    assert isinstance(meta["Timestamp"], int) and not isinstance(meta["Timestamp"], bool)
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    assert abs(meta["Timestamp"] - now_ms) < 60_000, "Timestamp must be epoch milliseconds, now"
    assert meta["CloudWatchMetrics"] == [{
        "Namespace": _NAMESPACE,
        "Dimensions": [["Stage"]],
        "Metrics": [
            {"Name": _SUCCEEDED, "Unit": "Count"},
            {"Name": _FAILED, "Unit": "Count"},
            {"Name": _NOT_COMPUTED, "Unit": "Count"},
            {"Name": _SECONDS, "Unit": "Seconds"},
        ],
    }]
    assert set(record) == {"_aws", "Stage", _SUCCEEDED, _FAILED, _NOT_COMPUTED, _SECONDS}
    assert record["Stage"] == "staging"


# --------------------------------------------------------------------------- #
# 1-3. One record per run, with the values the alarms read
# --------------------------------------------------------------------------- #
def test_a_successful_refresh_prints_one_success_record(env, capsys):
    out = _refresh({"lifecycle": _good("VEH-A", "flt-a"), "tire": []})
    assert out["status"] == "refreshed"
    records = _records(capsys.readouterr().out)
    assert len(records) == 1, records
    _assert_shape(records[0])
    assert records[0][_SUCCEEDED] == 1
    assert records[0][_FAILED] == 0
    assert records[0][_NOT_COMPUTED] == 0
    assert records[0][_SECONDS] == pytest.approx(42.5)


def test_a_failed_refresh_prints_one_failure_record_and_still_raises(env, capsys):
    with pytest.raises(RuntimeError) as err:
        _refresh({}, failure=TimeoutError("query 'abc' timed out"))
    assert str(err.value) == "lifecycle cache refresh failed: TimeoutError"
    records = _records(capsys.readouterr().out)
    assert len(records) == 1, records
    _assert_shape(records[0])
    assert records[0][_SUCCEEDED] == 0
    assert records[0][_FAILED] == 1


def test_scopes_not_computed_are_counted(env, capsys):
    rows = _good("VEH-A", "flt-a") + _bad("VEH-BAD", "flt-b")
    out = _refresh({"lifecycle": rows, "tire": []})
    assert set(out["notComputed"]) == {"lifecycle:all", "lifecycle:flt-b"}
    (record,) = _records(capsys.readouterr().out)
    assert record[_NOT_COMPUTED] == 2
    assert record[_SUCCEEDED] == 1


def test_a_failed_refresh_still_counts_what_it_could_not_compute(env, capsys):
    """The lifecycle window publishes with 2 scopes not computed, then the cost
    window's read has failed: the run fails, and the record carries both facts."""
    rows = _good("VEH-A", "flt-a") + _bad("VEH-BAD", "flt-b")
    with pytest.raises(RuntimeError):
        _refresh({"lifecycle": rows, "tire": []}, failure=ConnectionError("cost read"))
    (record,) = _records(capsys.readouterr().out)
    assert record[_FAILED] == 1
    assert record[_NOT_COMPUTED] == 2


def test_the_record_goes_to_stdout_not_through_logging(env, capsys, caplog):
    with caplog.at_level(logging.DEBUG):
        _refresh({"lifecycle": _good("VEH-A", "flt-a"), "tire": []})
    assert "CloudWatchMetrics" not in caplog.text
    assert len(_records(capsys.readouterr().out)) == 1


# --------------------------------------------------------------------------- #
# 4. A metrics failure never changes the outcome
# --------------------------------------------------------------------------- #
def test_a_metrics_failure_does_not_fail_a_good_refresh(env, capsys):
    with patch("builtins.print", side_effect=OSError("stdout closed")):
        out = _refresh({"lifecycle": _good("VEH-A", "flt-a"), "tire": []})
    assert out["status"] == "refreshed"


def test_a_metrics_failure_does_not_mask_a_failed_refresh(env):
    with patch("builtins.print", side_effect=OSError("stdout closed")):
        with pytest.raises(RuntimeError) as err:
            _refresh({}, failure=TimeoutError("x"))
    assert str(err.value) == "lifecycle cache refresh failed: TimeoutError"


def test_a_missing_stage_still_emits_a_record(env, capsys, monkeypatch):
    monkeypatch.delenv("ADP_STAGE")
    _refresh({"lifecycle": _good("VEH-A", "flt-a"), "tire": []})
    (record,) = _records(capsys.readouterr().out)
    assert record["Stage"] == "unknown"


# --------------------------------------------------------------------------- #
# 5. Requests never print a record
# --------------------------------------------------------------------------- #
def test_a_request_prints_no_record(env, capsys):
    s3 = FakeS3()
    _refresh({"lifecycle": _good("VEH-A", "flt-a"), "tire": []}, s3=s3)
    capsys.readouterr()
    with patch.object(lifecycle_cache, "_client", lambda _c: s3):
        resp = index.handler({
            "httpMethod": "GET", "resource": "/api/v1/fleet-intelligence/lifecycle",
            "queryStringParameters": None, "pathParameters": None,
        }, None)
    assert resp["statusCode"] == 200, resp["body"]
    assert _records(capsys.readouterr().out) == []
