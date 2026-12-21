#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for reinject_demo_dtcs.py.

Critical properties tested:

  C5 — faultState merge is real: a vehicle already holding N faults ends
       with N+1 faults after injection, not 1.
       /faults is a full-replacement write; the script must union the
       vehicle's current faultState.eventIds with the new event before
       calling it.  Passing only [event_id] silently drops existing faults.

  W6 — poll correlation: a dtc-history row from a PRIOR run (whose
       sovdLastSeenAt pre-dates the current injection) does NOT satisfy the
       poll.  Only rows touched after inject_start_ms qualify.

Mutation documentation
----------------------
MUTATION-C5 (merge removed — only the new event is passed to /faults):
  Applied: in inject_vehicle, replace ``merged_event_ids`` with ``[event_id]``.
  Caught by: test_merge_unions_existing_and_new_events — lambda.invoke receives
             maintenance_scenarios=["event.c"] (len 1) instead of
             ["event.a", "event.b", "event.c"] (len 3).
  Specifically NOT caught by: test_merge_empty_fault_state — that vehicle has no
             existing faults, so both the correct and broken code produce
             maintenance_scenarios=["event.a"] (len 1).  The empty-faultState
             test can never see this defect; the two-fault fixture is mandatory.

MUTATION-W6 (time-floor removed from poll — stale row satisfies the poll):
  Applied: in _poll_for_sovd_row, remove ``AND sovdLastSeenAt >= :min_ts`` and
           its ``:min_ts`` value from attr_vals.
  Caught by: test_poll_rejects_stale_sovd_row — the row with
             sovdLastSeenAt < min_sovd_seen_ms is returned instead of None.

Run:
  ./.venv/bin/python -m pytest deployment/scripts/tests/test_reinject_demo_dtcs.py -v
"""
from __future__ import annotations

import io
import json
import os
import sys
import time

import boto3
import pytest
from moto import mock_aws

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import reinject_demo_dtcs as mod  # noqa: E402

# ── Table / region constants ─────────────────────────────────────────────────

_REGION = "us-west-2"
_VEH_TABLE = "cms-test-storage-vehicles"
_CAT_TABLE = "cms-test-event-catalog"
_DTH_TABLE = "cms-test-storage-dtc-history"
_STAGE = "test"

# Reference epoch-ms for time-based assertions
_NOW_MS = int(time.time() * 1000)
_1S_AGO_MS = _NOW_MS - 1_000
_1S_AHEAD_MS = _NOW_MS + 1_000


# ── AWS credential fixtures ───────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _aws_credentials():
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_SECURITY_TOKEN", "testing")
    os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)


# ── DynamoDB table fixtures ───────────────────────────────────────────────────

@pytest.fixture()
def ddb():
    with mock_aws():
        session = boto3.Session(region_name=_REGION)
        yield session.resource("dynamodb", region_name=_REGION)


@pytest.fixture()
def vehicles_table(ddb):
    """Vehicles table — HASH vehicleId (STRING), no range key."""
    t = ddb.create_table(
        TableName=_VEH_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    t.meta.client.get_waiter("table_exists").wait(TableName=_VEH_TABLE)
    return t


@pytest.fixture()
def catalog_table(ddb):
    """Event catalog — HASH event_id (STRING)."""
    t = ddb.create_table(
        TableName=_CAT_TABLE,
        KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    t.meta.client.get_waiter("table_exists").wait(TableName=_CAT_TABLE)
    return t


@pytest.fixture()
def dtc_table(ddb):
    """dtc-history — HASH vehicleId (STRING), RANGE timestamp (NUMBER).

    Using the real production key schema so UpdateItem calls that target the
    wrong key attributes fail here just as they would in production.
    """
    t = ddb.create_table(
        TableName=_DTH_TABLE,
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    t.meta.client.get_waiter("table_exists").wait(TableName=_DTH_TABLE)
    return t


# ── Helpers ───────────────────────────────────────────────────────────────────

def _put_vehicle(table, vehicle_id, data_source="vehicle-telemetry", fault_state=None):
    item = {"vehicleId": vehicle_id, "dataSource": data_source}
    if fault_state is not None:
        item["faultState"] = fault_state
    table.put_item(Item=item)


def _put_catalog(table, event_id, dtc_code="P0420"):
    table.put_item(Item={"event_id": event_id, "dtc_code": dtc_code})


def _put_dtc_row(table, vehicle_id, ts, code, source="sovd", status="ACTIVE",
                 ecu="ECU_ENGINE", sovd_last_seen=None):
    item = {
        "vehicleId": vehicle_id,
        "timestamp": ts,
        "code": code,
        "source": source,
        "status": status,
        "activeCode": code,
        "ecu": ecu,
    }
    if sovd_last_seen is not None:
        item["sovdLastSeenAt"] = sovd_last_seen
    table.put_item(Item=item)


def _fake_lambda_200(captured: dict | None = None):
    """Returns a fake lambda client whose invoke() captures the event and returns 200."""
    class _FakeLambda:
        def invoke(self, *, FunctionName, InvocationType, Payload, **_):  # noqa: N803
            evt = json.loads(Payload)
            if captured is not None:
                captured["FunctionName"] = FunctionName
                captured["event"] = evt
            body = json.dumps({"success": True, "appliesWithinSeconds": 30})
            payload_bytes = json.dumps({"statusCode": 200, "body": body}).encode()
            return {"Payload": io.BytesIO(payload_bytes)}
    return _FakeLambda()


def _fake_lambda_status(status_code: int):
    """Returns a fake lambda client that always returns the given status code."""
    class _FakeLambda:
        def invoke(self, *, FunctionName, InvocationType, Payload, **_):  # noqa: N803
            body = json.dumps({"error": "simulated error"})
            payload_bytes = json.dumps({"statusCode": status_code, "body": body}).encode()
            return {"Payload": io.BytesIO(payload_bytes)}
    return _FakeLambda()


def _seed_sovd_row_for_poll(dtc_table, vehicle_id: str, code: str):
    """Seed a qualifying sovd dtc-history row so the poll succeeds immediately.

    sovdLastSeenAt is set well into the future (60s) so it is always
    >= inject_start_ms recorded inside inject_vehicle, regardless of when the
    test executes.
    """
    future_ms = int(time.time() * 1000) + 60_000
    _put_dtc_row(
        dtc_table,
        vehicle_id,
        ts=int(time.time() * 1000),
        code=code,
        source="sovd",
        status="ACTIVE",
        ecu="ECU_ENGINE",
        sovd_last_seen=future_ms,
    )


# ── Unit tests for _existing_event_ids ───────────────────────────────────────

class TestExistingEventIds:
    def test_returns_empty_when_no_fault_state(self):
        vehicle = {"vehicleId": "V1", "dataSource": "vehicle-telemetry"}
        assert mod._existing_event_ids(vehicle) == []

    def test_returns_empty_when_fault_state_has_no_event_ids(self):
        vehicle = {
            "vehicleId": "V1",
            "faultState": {"ecus": {"2": {"dtcs": ["P0420"]}}, "setAt": "2026-01-01"},
        }
        assert mod._existing_event_ids(vehicle) == []

    def test_returns_event_ids_list(self):
        vehicle = {
            "vehicleId": "V1",
            "faultState": {
                "ecus": {},
                "eventIds": ["maintenance.event_a", "maintenance.event_b"],
            },
        }
        assert mod._existing_event_ids(vehicle) == ["maintenance.event_a", "maintenance.event_b"]

    def test_returns_copy_not_original_list(self):
        """Mutation of the returned list must not alter vehicle_item."""
        original = ["maintenance.event_a"]
        vehicle = {"vehicleId": "V1", "faultState": {"eventIds": original}}
        result = mod._existing_event_ids(vehicle)
        result.append("maintenance.event_b")
        # original in the vehicle dict must be unchanged
        assert vehicle["faultState"]["eventIds"] == ["maintenance.event_a"]

    def test_tolerates_none_event_ids(self):
        vehicle = {"vehicleId": "V1", "faultState": {"eventIds": None}}
        assert mod._existing_event_ids(vehicle) == []

    def test_fault_state_not_a_dict_returns_empty(self):
        vehicle = {"vehicleId": "V1", "faultState": "garbage"}
        assert mod._existing_event_ids(vehicle) == []


# ── Mutation test for C5: merge is real ──────────────────────────────────────

class TestMergeIsReal:
    """C5: a vehicle already holding N faults ends with N+1, not 1.

    MUTATION target: if inject_vehicle passes [event_id] to _invoke_faults instead
    of merged_event_ids, test_merge_unions_existing_and_new_events fails because
    maintenance_scenarios has len 1 instead of 3.

    test_merge_empty_fault_state intentionally CANNOT catch this mutation — that is
    why the two-fault fixture is mandatory to prove the property.
    """

    def test_merge_unions_existing_and_new_events(
        self, vehicles_table, catalog_table, dtc_table, monkeypatch
    ):
        """Vehicle with 2 existing events + 1 new → /faults receives all 3.

        This is the load-bearing test for C5.  A vehicle already holding
        ["event.a", "event.b"] must end up with all three after injecting
        "event.c".  An implementation that passes only ["event.c"] drops the
        existing faults and this test fails.
        """
        _put_vehicle(
            vehicles_table,
            "VEH-C5-1",
            fault_state={
                "ecus": {"2": {"req": "0x7E0", "resp": "0x7E8", "dtcs": ["P0420"]}},
                "eventIds": ["event.a", "event.b"],
            },
        )
        _put_catalog(catalog_table, "event.c", dtc_code="C0035")
        # Pre-seed a qualifying sovd row so the poll succeeds without sleeping
        _seed_sovd_row_for_poll(dtc_table, "VEH-C5-1", "C0035")
        monkeypatch.setattr(mod.time, "sleep", lambda _: None)

        captured: dict = {}
        lam = _fake_lambda_200(captured)

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            lam,
            stage=_STAGE,
            vehicle_id="VEH-C5-1",
            event_id="event.c",
            dry_run=False,
            poll_timeout_s=5,
            out=io.StringIO(),
        )

        assert ok is True
        # The request body must carry all three event IDs
        evt = captured.get("event", {})
        body = json.loads(evt.get("body", "{}"))
        scenarios = body.get("maintenance_scenarios", [])
        assert set(scenarios) == {"event.a", "event.b", "event.c"}, (
            f"Expected 3 event IDs (merge) but got {scenarios!r}. "
            "If this asserts [\"event.c\"] only, the merge is not happening."
        )
        assert len(scenarios) == 3, (
            f"Expected exactly 3 items (no duplicates) but got {len(scenarios)}"
        )

    def test_merge_skips_duplicate_event(
        self, vehicles_table, catalog_table, dtc_table, monkeypatch
    ):
        """Re-injecting an event already in faultState must not duplicate it."""
        _put_vehicle(
            vehicles_table,
            "VEH-C5-2",
            fault_state={"eventIds": ["event.a"]},
        )
        _put_catalog(catalog_table, "event.a", dtc_code="P0420")
        _seed_sovd_row_for_poll(dtc_table, "VEH-C5-2", "P0420")
        monkeypatch.setattr(mod.time, "sleep", lambda _: None)

        captured: dict = {}
        lam = _fake_lambda_200(captured)

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            lam,
            stage=_STAGE,
            vehicle_id="VEH-C5-2",
            event_id="event.a",
            dry_run=False,
            poll_timeout_s=5,
            out=io.StringIO(),
        )

        assert ok is True
        body = json.loads(captured["event"]["body"])
        assert body["maintenance_scenarios"] == ["event.a"]

    def test_merge_empty_fault_state(
        self, vehicles_table, catalog_table, dtc_table, monkeypatch
    ):
        """Vehicle with no faultState: inject one event → [event_id] sent.

        This test CANNOT distinguish the correct merge from a broken version that
        passes [event_id] directly — an empty faultState produces the same result
        either way.  It exists to confirm the baseline (no crash, correct event
        passed), not to prove C5.
        """
        _put_vehicle(vehicles_table, "VEH-C5-3")  # no faultState
        _put_catalog(catalog_table, "event.a", dtc_code="P0420")
        _seed_sovd_row_for_poll(dtc_table, "VEH-C5-3", "P0420")
        monkeypatch.setattr(mod.time, "sleep", lambda _: None)

        captured: dict = {}
        lam = _fake_lambda_200(captured)

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            lam,
            stage=_STAGE,
            vehicle_id="VEH-C5-3",
            event_id="event.a",
            dry_run=False,
            poll_timeout_s=5,
            out=io.StringIO(),
        )

        assert ok is True
        body = json.loads(captured["event"]["body"])
        assert body["maintenance_scenarios"] == ["event.a"]

    def test_merge_fault_state_without_event_ids_key(
        self, vehicles_table, catalog_table, dtc_table, monkeypatch
    ):
        """faultState present but no eventIds field: only the new event is sent."""
        _put_vehicle(
            vehicles_table,
            "VEH-C5-4",
            fault_state={
                "ecus": {"2": {"dtcs": ["P0420"]}},
                # no eventIds key — older write format
            },
        )
        _put_catalog(catalog_table, "event.new", dtc_code="B0001")
        _seed_sovd_row_for_poll(dtc_table, "VEH-C5-4", "B0001")
        monkeypatch.setattr(mod.time, "sleep", lambda _: None)

        captured: dict = {}
        lam = _fake_lambda_200(captured)

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            lam,
            stage=_STAGE,
            vehicle_id="VEH-C5-4",
            event_id="event.new",
            dry_run=False,
            poll_timeout_s=5,
            out=io.StringIO(),
        )

        assert ok is True
        body = json.loads(captured["event"]["body"])
        assert body["maintenance_scenarios"] == ["event.new"]


# ── Mutation test for W6: poll rejects stale rows ────────────────────────────

class TestPollCorrelation:
    """W6: the poll must not be satisfied by a row from a prior run.

    MUTATION target: remove ``AND sovdLastSeenAt >= :min_ts`` from the
    FilterExpression in _poll_for_sovd_row.  test_poll_rejects_stale_sovd_row then
    returns the row (its assertions on "row is None" fail).
    """

    def test_poll_rejects_stale_sovd_row(self, dtc_table):
        """A row whose sovdLastSeenAt pre-dates the injection is ignored.

        This is the load-bearing test for W6.  A row written by a prior run
        carries an older sovdLastSeenAt; passing min_sovd_seen_ms=_NOW_MS means
        only rows written/updated AFTER _NOW_MS are returned.  Removing the time
        filter from the query causes this test to return the stale row and fail.
        """
        # Row from a prior run: sovdLastSeenAt is before our inject_start_ms
        _put_dtc_row(
            dtc_table,
            "VEH-W6-1",
            ts=_NOW_MS - 5000,
            code="P0420",
            source="sovd",
            status="ACTIVE",
            ecu="ECU_ENGINE",
            sovd_last_seen=_1S_AGO_MS,
        )

        row = mod._poll_for_sovd_row(
            dtc_table,
            vehicle_id="VEH-W6-1",
            dtc_code="P0420",
            poll_timeout_s=1,           # short timeout so the test is fast
            min_sovd_seen_ms=_NOW_MS,   # row's sovdLastSeenAt is < this
        )

        assert row is None, (
            "Stale row (sovdLastSeenAt before inject_start_ms) must not satisfy "
            "the poll.  If this fails, the time-floor filter is missing."
        )

    def test_poll_accepts_fresh_sovd_row(self, dtc_table):
        """A row whose sovdLastSeenAt is >= min_sovd_seen_ms is returned."""
        # Row written/updated by this invocation: sovdLastSeenAt is after inject_start_ms
        _put_dtc_row(
            dtc_table,
            "VEH-W6-2",
            ts=_NOW_MS,
            code="P0420",
            source="sovd",
            status="ACTIVE",
            ecu="ECU_ENGINE",
            sovd_last_seen=_1S_AHEAD_MS,
        )

        row = mod._poll_for_sovd_row(
            dtc_table,
            vehicle_id="VEH-W6-2",
            dtc_code="P0420",
            poll_timeout_s=5,
            min_sovd_seen_ms=_NOW_MS,   # row's sovdLastSeenAt = _1S_AHEAD_MS > _NOW_MS
        )

        assert row is not None, "Fresh row (sovdLastSeenAt >= min_sovd_seen_ms) must be found"
        assert row["code"] == "P0420"
        assert row["ecu"] == "ECU_ENGINE"

    def test_poll_ignores_non_sovd_rows(self, dtc_table):
        """Rows with source != 'sovd' are ignored regardless of timestamp."""
        _put_dtc_row(
            dtc_table,
            "VEH-W6-3",
            ts=_NOW_MS,
            code="P0420",
            source="fwe-uds-dtc",        # not sovd
            status="ACTIVE",
            ecu="ECU_ENGINE",
            sovd_last_seen=_1S_AHEAD_MS,
        )

        row = mod._poll_for_sovd_row(
            dtc_table,
            vehicle_id="VEH-W6-3",
            dtc_code="P0420",
            poll_timeout_s=1,
            min_sovd_seen_ms=_1S_AGO_MS,
        )

        assert row is None

    def test_poll_ignores_cleared_rows(self, dtc_table):
        """A row that has been cleared (status != ACTIVE) is not returned."""
        _put_dtc_row(
            dtc_table,
            "VEH-W6-4",
            ts=_NOW_MS,
            code="P0420",
            source="sovd",
            status="CLEARED_REMOTE",
            ecu="ECU_ENGINE",
            sovd_last_seen=_1S_AHEAD_MS,
        )

        row = mod._poll_for_sovd_row(
            dtc_table,
            vehicle_id="VEH-W6-4",
            dtc_code="P0420",
            poll_timeout_s=1,
            min_sovd_seen_ms=_1S_AGO_MS,
        )

        assert row is None


# ── Guard-path tests for inject_vehicle ──────────────────────────────────────

class TestInjectVehicleGuards:
    """inject_vehicle must return False immediately for invalid inputs."""

    def test_vehicle_not_found(self, vehicles_table, catalog_table, dtc_table):
        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            _fake_lambda_200(),
            stage=_STAGE,
            vehicle_id="VEH-MISSING",
            event_id="event.a",
            dry_run=False,
            poll_timeout_s=1,
            out=io.StringIO(),
        )
        assert ok is False

    def test_cloud_telemetry_vehicle_rejected(self, vehicles_table, catalog_table, dtc_table):
        _put_vehicle(vehicles_table, "VEH-OEM1", data_source="cloud-telemetry")
        _put_catalog(catalog_table, "event.a", dtc_code="P0420")

        out = io.StringIO()
        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            _fake_lambda_200(),
            stage=_STAGE,
            vehicle_id="VEH-OEM1",
            event_id="event.a",
            dry_run=False,
            poll_timeout_s=1,
            out=out,
        )
        assert ok is False
        assert "not FWE-class" in out.getvalue()

    def test_cloud_oem1_vehicle_rejected(self, vehicles_table, catalog_table, dtc_table):
        _put_vehicle(vehicles_table, "VEH-OEM1-B", data_source="cloud-oem1")
        _put_catalog(catalog_table, "event.a")

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            _fake_lambda_200(),
            stage=_STAGE,
            vehicle_id="VEH-OEM1-B",
            event_id="event.a",
            dry_run=False,
            poll_timeout_s=1,
            out=io.StringIO(),
        )
        assert ok is False

    def test_unknown_event_id_rejected(self, vehicles_table, catalog_table, dtc_table):
        _put_vehicle(vehicles_table, "VEH-FWE")
        # catalog is empty — event.unknown does not exist

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            _fake_lambda_200(),
            stage=_STAGE,
            vehicle_id="VEH-FWE",
            event_id="event.unknown",
            dry_run=False,
            poll_timeout_s=1,
            out=io.StringIO(),
        )
        assert ok is False

    def test_event_without_dtc_code_rejected(self, vehicles_table, catalog_table, dtc_table):
        _put_vehicle(vehicles_table, "VEH-FWE-2")
        catalog_table.put_item(Item={"event_id": "event.no_dtc"})  # no dtc_code field

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            _fake_lambda_200(),
            stage=_STAGE,
            vehicle_id="VEH-FWE-2",
            event_id="event.no_dtc",
            dry_run=False,
            poll_timeout_s=1,
            out=io.StringIO(),
        )
        assert ok is False

    def test_lambda_409_returns_false(self, vehicles_table, catalog_table, dtc_table):
        _put_vehicle(vehicles_table, "VEH-FWE-3")
        _put_catalog(catalog_table, "event.x")

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            _fake_lambda_status(409),
            stage=_STAGE,
            vehicle_id="VEH-FWE-3",
            event_id="event.x",
            dry_run=False,
            poll_timeout_s=1,
            out=io.StringIO(),
        )
        assert ok is False

    def test_lambda_400_returns_false(self, vehicles_table, catalog_table, dtc_table):
        _put_vehicle(vehicles_table, "VEH-FWE-4")
        _put_catalog(catalog_table, "event.y")

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            _fake_lambda_status(400),
            stage=_STAGE,
            vehicle_id="VEH-FWE-4",
            event_id="event.y",
            dry_run=False,
            poll_timeout_s=1,
            out=io.StringIO(),
        )
        assert ok is False


# ── Dry-run skips the poll ────────────────────────────────────────────────────

class TestDryRun:
    def test_dry_run_returns_true_without_polling(self, vehicles_table, catalog_table, dtc_table):
        """Dry-run mode must return True without touching dtc-history."""
        _put_vehicle(vehicles_table, "VEH-DRY")
        _put_catalog(catalog_table, "event.dry")

        ok = mod.inject_vehicle(
            vehicles_table,
            catalog_table,
            dtc_table,
            _fake_lambda_200(),
            stage=_STAGE,
            vehicle_id="VEH-DRY",
            event_id="event.dry",
            dry_run=True,
            poll_timeout_s=1,
            out=io.StringIO(),
        )
        assert ok is True
