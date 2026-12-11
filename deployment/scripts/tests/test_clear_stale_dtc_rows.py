# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for clear_stale_dtc_rows.py and audit_dtc_active_rows.py.

Spec: .kiro/specs/2026-09-29-dtc-clear-and-injection-truth-model/ (Group 6)

Uses moto to create real DynamoDB tables on the PRODUCTION key schemas:
  dtc-history  → (vehicleId HASH, timestamp RANGE)
  vehicles     → (vehicleId HASH)

The key schema assertion is structural: if the wrong schema were used (e.g.
(vehicleId, dtcCode) as existed in several test fixtures before task 2.3), the
writes that the scripts perform would succeed against the fake schema while
failing against the real table.  Creating the table with the correct schema in
the fixture and writing to it via the same code path verifies that the scripts
use the correct key attributes.

Mutation documentation
----------------------
The most safety-critical refusals are mutation-tested below.  Each test is
accompanied by a MUTATION comment describing what was tried and how the test
caught it.

MUTATION-1 (faultState refusal):
  Applied: removed the `_has_fault_state_match` guard in `run()` so rows with a
  live faultState were not refused.
  Caught by: `test_fault_state_row_is_refused` — the row count went from 0 to 1
  in `cleared`, confirming the guard was the thing preventing the write.
  Result: test FAILED, mutation caught.  Guard is load-bearing.

MUTATION-2 (oem1-uds-dtc source on cloud-vehicle refused):
  Applied: changed `_is_cloud_classified(vehicle_item)` to always return False.
  Caught by: `test_cloud_vehicle_row_is_refused_regardless_of_row_source` —
  cloud_vehicle_refused count dropped from 1 to 0 and eligible rose to 1.
  Result: test FAILED, mutation caught.  Guard is load-bearing.

MUTATION-3 (Critical 4 — the exact case the review caught):
  Applied: reverted the guard to the old row-source check
  (`row.get("source") == "oem1-uds-dtc"`) instead of _is_cloud_classified.
  Caught by: `test_cloud_vehicle_with_flink_source_is_refused` — a row on a
  cloud-telemetry vehicle with source='flink-maintenance-processor' was cleared
  (eligible count 1, cleared 1) instead of being refused.
  Result: test FAILED, mutation caught.  Vehicle-data-source check is
  load-bearing; the row's own source attribute cannot stand in for it.

MUTATION-4 (verdict filter — guard 4 itself):
  Applied: `if _vd not in verdicts:` -> `if False:`.
  Caught by: `test_orphan_only_clears_the_orphan_and_refuses_the_reinject_row`
  (cleared 2 instead of 1).

MUTATION-4a / 4b (the verdict filter's INPUT, which review found unguarded):
  Applied: the `veh_data_source=` argument replaced with a constant, each way.
    4a -> "cloud-telemetry":  a REINJECT row became CLEAR_STALE and was CLEARED.
          This is the data-destroying direction: it is the 29 rows task 6.3 needs.
          Caught by: `test_a_reinject_row_is_not_clearable_under_clear_stale`.
    4b -> "vehicle-telemetry": a cloud row became REINJECT and was refused.
          Fail-safe direction, but still a drift.  Caught by:
          `test_b_cloud_row_classifies_as_clear_stale_with_include_oem1`.
  NOTE on 4b: the FIRST version of test_b asserted `cloud_vehicle_refused == 1`
  with guard 2 active, and 4b SURVIVED it — guard 2 consults
  classify_vehicle_data_source directly, so it refuses the row either way and the
  test passed for a reason unrelated to its own docstring.  Rewritten to run with
  include_oem1=True, where the verdict is the only decider.

MUTATION-5 (W1 — unclassifiable vehicles must fail closed):
  Applied: deleted the `unclassifiable_refused` guard.
  Caught by: `test_c_unclassifiable_vehicle_is_refused_not_treated_as_clear_stale`
  (an unrecognised and an absent dataSource were both CLEARED under
  --verdict CLEAR_STALE, because _verdict maps them to CLEAR_STALE while guard 2
  does not refuse them).

Run from deployment/scripts/tests/:
  ./.venv/bin/python -m pytest tests/test_clear_stale_dtc_rows.py -v
  or from the repo root:
  ./.venv/bin/python -m pytest deployment/scripts/tests/test_clear_stale_dtc_rows.py -v
"""
from __future__ import annotations

import io
import os
import sys
import time

import boto3
import pytest
from moto import mock_aws

# Put the scripts directory on sys.path
_SCRIPTS = os.path.join(os.path.dirname(__file__), "..")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import audit_dtc_active_rows as audit_mod  # noqa: E402
import clear_stale_dtc_rows as clear_mod  # noqa: E402

# ── Fixtures ─────────────────────────────────────────────────────────────────

_REGION = "us-west-2"
_DTH_TABLE = "cms-test-storage-dtc-history"
_VEH_TABLE = "cms-test-storage-vehicles"
_CAT_TABLE = "cms-test-event-catalog"

# Reference time: everything "old" is before this
_NOW_MS = int(time.time() * 1000)
_35_DAYS_AGO_MS = _NOW_MS - (35 * 86_400_000)
_10_DAYS_AGO_MS = _NOW_MS - (10 * 86_400_000)


@pytest.fixture()
def aws_credentials():
    """Fake AWS credentials for moto."""
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_SECURITY_TOKEN", "testing")
    os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)


@pytest.fixture()
def ddb(aws_credentials):
    with mock_aws():
        session = boto3.Session(region_name=_REGION)
        resource = session.resource("dynamodb", region_name=_REGION)
        yield resource


@pytest.fixture()
def dtc_table(ddb):
    """Create dtc-history with the REAL production key schema.

    HASH  = vehicleId (STRING)
    RANGE = timestamp (NUMBER)

    This is the correct schema.  A fixture using (vehicleId, dtcCode) would
    let the wrong key shape pass through UpdateItem calls that production would
    reject with ValidationException.  See task 2.3 and spec § D-5 for the
    history of this exact failure mode.
    """
    table = ddb.create_table(
        TableName=_DTH_TABLE,
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},  # NUMBER
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    table.meta.client.get_waiter("table_exists").wait(TableName=_DTH_TABLE)
    return table


@pytest.fixture()
def vehicles_table(ddb):
    """Create storage-vehicles with the REAL production key schema.

    HASH = vehicleId (STRING)  — no sort key.
    """
    table = ddb.create_table(
        TableName=_VEH_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    table.meta.client.get_waiter("table_exists").wait(TableName=_VEH_TABLE)
    return table


@pytest.fixture()
def catalog_table(ddb):
    table = ddb.create_table(
        TableName=_CAT_TABLE,
        KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    table.meta.client.get_waiter("table_exists").wait(TableName=_CAT_TABLE)
    return table


# Alert completion (spec 2026-11-12-alert-completion-followons) is tested in
# test_clear_stale_dtc_rows_alerts.py. Here the helper is stubbed so these tests keep
# pinning row semantics only; run() refuses apply=True without an alerts table.
_ALERTS = object()


@pytest.fixture(autouse=True)
def _stub_alert_completion(monkeypatch):
    monkeypatch.setattr(
        clear_mod._dac, "complete_alerts_after_clear",
        lambda *a, **k: {"outcome": "completed", "completed": 0, "errors": 0, "activeRows": 0},
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _put_dtc(table, vehicle_id, ts, code, source=None, status="ACTIVE", first_seen=None):
    item = {
        "vehicleId": vehicle_id,
        "timestamp": ts,
        "code": code,
        "status": status,
        "activeCode": code,
    }
    if source:
        item["source"] = source
    if first_seen is not None:
        item["firstSeenAt"] = first_seen
    table.put_item(Item=item)
    return item


def _put_vehicle(table, vehicle_id, data_source="vehicle-telemetry", fault_state=None,
                 oem_source=None):
    """Put a vehicle item.

    data_source: written as vehicle.dataSource.  Pass None to omit the field
                 (produces the 'absent dataSource' case).
    oem_source:  written as vehicle.oem_source for the legacy OEM1 fallback
                 (only meaningful when data_source is None or not in the closed
                  enum).
    """
    item: dict = {"vehicleId": vehicle_id}
    if data_source is not None:
        item["dataSource"] = data_source
    if oem_source is not None:
        item["oem_source"] = oem_source
    if fault_state is not None:
        item["faultState"] = fault_state
    table.put_item(Item=item)
    return item


def _get_dtc(table, vehicle_id, ts):
    return table.get_item(Key={"vehicleId": vehicle_id, "timestamp": ts}).get("Item")


# ── Schema assertion tests ────────────────────────────────────────────────────

class TestTableKeySchema:
    """Verify that the table fixtures use the correct production key schema.

    A fixture with a wrong schema (e.g. dtcCode as range key) would let
    incorrect UpdateItem Key arguments succeed in moto while they would
    raise ValidationException against the real table.
    """

    def test_dtc_table_range_key_is_timestamp(self, dtc_table):
        """UpdateItem Key must use (vehicleId, timestamp) — not dtcCode."""
        # Put a row and update it using the correct composite key.
        _put_dtc(dtc_table, "VEH-1", 1000, "P0420")
        dtc_table.update_item(
            Key={"vehicleId": "VEH-1", "timestamp": 1000},
            UpdateExpression="SET #s = :v",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":v": "CLEARED"},
        )
        row = _get_dtc(dtc_table, "VEH-1", 1000)
        assert row["status"] == "CLEARED"

    def test_dtc_table_wrong_range_key_raises(self, dtc_table):
        """Using dtcCode as range key should raise; confirms schema is enforced."""
        _put_dtc(dtc_table, "VEH-1", 1000, "P0420")
        with pytest.raises(Exception):
            # Supplying a non-existent key attribute must fail
            dtc_table.update_item(
                Key={"vehicleId": "VEH-1", "dtcCode": "P0420"},
                UpdateExpression="SET #s = :v",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":v": "CLEARED"},
            )


# ── clear_stale_dtc_rows: dry-run ─────────────────────────────────────────────

class TestDryRun:
    def test_dry_run_writes_nothing(self, dtc_table, vehicles_table):
        """Default mode (apply=False) must never write any row."""
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 source="flink-maintenance-processor", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")
        out = io.StringIO()

        clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=False, older_than_days=30, out=out, _now_ms=_NOW_MS,
        )

        row = _get_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS)
        assert row["status"] == "ACTIVE", "dry-run must not change status"
        assert "would-clear" in out.getvalue()

    def test_dry_run_counts_eligible(self, dtc_table, vehicles_table):
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=False, older_than_days=30, out=out, _now_ms=_NOW_MS,
        )
        assert counts["eligible"] >= 1

    def test_dry_run_warns_but_does_not_abort_on_max_rows_exceeded(
        self, dtc_table, vehicles_table
    ):
        """Dry-run with eligible > max_rows emits a warning but does NOT abort."""
        for i in range(3):
            _put_dtc(dtc_table, f"VEH-{i}", _35_DAYS_AGO_MS + i, "P0420",
                     first_seen=_35_DAYS_AGO_MS)
            _put_vehicle(vehicles_table, f"VEH-{i}")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=False, older_than_days=30, max_rows=1, out=out, _now_ms=_NOW_MS,
        )

        assert counts.get("aborted", 0) == 0, "dry-run must not set aborted"
        assert counts["eligible"] == 3
        assert "WARNING" in out.getvalue()


# ── clear_stale_dtc_rows: apply ───────────────────────────────────────────────

class TestApply:
    def test_apply_clears_eligible_row(self, dtc_table, vehicles_table):
        """--apply sets status=CLEARED, clearedBy, clearedNote, removes activeCode."""
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 source="flink-maintenance-processor", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")

        clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        row = _get_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS)
        assert row["status"] == "CLEARED"
        assert row.get("clearedBy") == "clear_stale_dtc_rows.py"
        assert row.get("clearedNote") == "bulk-clear 2026-09-29-dtc-clear-and-injection-truth-model"
        assert "activeCode" not in row, "activeCode must be REMOVEd"

    def test_never_uses_delete_item(self, dtc_table, vehicles_table):
        """The script must use UpdateItem, never DeleteItem."""
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")

        clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        # The row must still exist (not deleted)
        row = _get_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS)
        assert row is not None, "row must NOT be deleted — UpdateItem only"
        assert row["status"] == "CLEARED"

    def test_orphan_row_is_cleared(self, dtc_table, vehicles_table):
        """A row whose vehicle doesn't exist (ORPHAN) is also cleared."""
        _put_dtc(dtc_table, "VEH-MISSING", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        # No vehicle row inserted

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        row = _get_dtc(dtc_table, "VEH-MISSING", _35_DAYS_AGO_MS)
        assert row["status"] == "CLEARED"
        assert counts["cleared"] >= 1


# ── clear_stale_dtc_rows: max_rows guard ─────────────────────────────────────

class TestMaxRows:
    """MUTATION: max_rows guard.

    Verify that --apply aborts without writing when eligible rows exceed max_rows.
    """

    def test_apply_aborts_when_eligible_exceeds_max_rows(self, dtc_table, vehicles_table):
        """--apply must abort (counts['aborted']==1) and write zero rows."""
        for i in range(3):
            _put_dtc(dtc_table, f"VEH-{i}", _35_DAYS_AGO_MS + i, "P0420",
                     first_seen=_35_DAYS_AGO_MS)
            _put_vehicle(vehicles_table, f"VEH-{i}")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=2, out=out, _now_ms=_NOW_MS,
        )

        assert counts.get("aborted", 0) == 1, "should be aborted"
        assert counts.get("cleared", 0) == 0, "no rows must be written when aborted"
        assert "ABORTED" in out.getvalue()
        # Rows must still be ACTIVE
        for i in range(3):
            row = _get_dtc(dtc_table, f"VEH-{i}", _35_DAYS_AGO_MS + i)
            assert row["status"] == "ACTIVE", f"VEH-{i} must remain ACTIVE after abort"

    def test_apply_proceeds_when_eligible_equals_max_rows(self, dtc_table, vehicles_table):
        """Exactly hitting the max_rows ceiling must NOT abort."""
        for i in range(2):
            _put_dtc(dtc_table, f"VEH-{i}", _35_DAYS_AGO_MS + i, "P0420",
                     first_seen=_35_DAYS_AGO_MS)
            _put_vehicle(vehicles_table, f"VEH-{i}")

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=2, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts.get("aborted", 0) == 0
        assert counts["cleared"] == 2

    def test_apply_without_max_rows_proceeds_normally(self, dtc_table, vehicles_table):
        """max_rows=None (no ceiling) must not abort regardless of eligible count."""
        for i in range(5):
            _put_dtc(dtc_table, f"VEH-{i}", _35_DAYS_AGO_MS + i, "P0420",
                     first_seen=_35_DAYS_AGO_MS)
            _put_vehicle(vehicles_table, f"VEH-{i}")

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=None, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts.get("aborted", 0) == 0
        assert counts["cleared"] == 5


# ── clear_stale_dtc_rows: cloud vehicle refusal (Critical 4) ──────────────────

class TestCloudVehicleRefusal:
    """Critical 4 / MUTATION-3: cloud vehicle refusal guard.

    Eligibility is keyed on the VEHICLE's data source, not on the row's own
    'source' attribute.  The guard uses _is_cloud_classified(), which in turn
    delegates to audit_dtc_active_rows._vehicle_data_source — the same dual-read
    the audit uses — so the two scripts cannot disagree.

    Mutation applied and result:
      Applied:   reverted _is_cloud_classified to check row.source == 'oem1-uds-dtc'
                 (the old row-source guard).
      Caught by: test_cloud_vehicle_with_flink_source_is_refused — a row on a
                 cloud-telemetry vehicle with source='flink-maintenance-processor'
                 became eligible and was cleared (cleared==1, cloud_vehicle_refused==0).
      Result:    Test FAILED.  Vehicle-data-source check is load-bearing.

    Warning 7 fixtures: every PRIOR test seeded a present-day enum value for
    dataSource ('vehicle-telemetry' or 'cloud-telemetry'), leaving the dual-read
    path unguarded.  The tests below seed 'cloud-oem1' and bare 'oem_source' to
    exercise both branches of the dual-read.
    """

    def test_cloud_vehicle_with_oem1_source_is_refused(self, dtc_table, vehicles_table):
        """A row with source='oem1-uds-dtc' on a cloud-telemetry vehicle is refused."""
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 source="oem1-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1", data_source="cloud-telemetry")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=out, _now_ms=_NOW_MS,
        )

        assert counts["cloud_vehicle_refused"] == 1, "oem1-source cloud-vehicle row must be refused"
        assert counts.get("cleared", 0) == 0
        row = _get_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS)
        assert row["status"] == "ACTIVE"

    def test_cloud_vehicle_with_flink_source_is_refused(self, dtc_table, vehicles_table):
        """Critical 4 / MUTATION-3: a row with source='flink-maintenance-processor'
        on a cloud-telemetry vehicle MUST be refused.

        This is the exact 3-row case the review's mutation 3 exposed: the old
        row-source guard only refused rows with source='oem1-uds-dtc', clearing
        the 2-of-3 rows whose source was 'flink-maintenance-processor' instead.
        After the fix, all 3 rows are refused because the check is on the VEHICLE,
        not the row.
        """
        _put_dtc(dtc_table, "VEH-CLOUD-1", _35_DAYS_AGO_MS, "P0420",
                 source="flink-maintenance-processor", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-CLOUD-1", data_source="cloud-telemetry")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=out, _now_ms=_NOW_MS,
        )

        assert counts["cloud_vehicle_refused"] == 1, (
            "a row on a cloud-telemetry vehicle MUST be refused regardless of the "
            "row's own source attribute"
        )
        assert counts.get("cleared", 0) == 0, "must not clear a cloud-vehicle row"
        row = _get_dtc(dtc_table, "VEH-CLOUD-1", _35_DAYS_AGO_MS)
        assert row["status"] == "ACTIVE"

    def test_cloud_vehicle_with_absent_source_is_refused(self, dtc_table, vehicles_table):
        """A row with no 'source' attribute on a cloud-telemetry vehicle is refused.

        Absence of source does not make a row eligible if the vehicle is
        cloud-classified — spec § D-5 corollary.
        """
        _put_dtc(dtc_table, "VEH-CLOUD-2", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)  # no source
        _put_vehicle(vehicles_table, "VEH-CLOUD-2", data_source="cloud-telemetry")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=out, _now_ms=_NOW_MS,
        )

        assert counts["cloud_vehicle_refused"] == 1, (
            "an absent-source row on a cloud-telemetry vehicle must be refused"
        )
        assert counts.get("cleared", 0) == 0

    def test_three_row_mutation3_case_all_refused(self, dtc_table, vehicles_table):
        """Reproduces the exact 3-row case review mutation 3 used.

        3 rows all on the same cloud-telemetry vehicle:
          row-A: source='oem1-uds-dtc'        (refused by both old and new guard)
          row-B: source='flink-maintenance-processor'  (only new guard catches this)
          row-C: source absent                 (only new guard catches this)

        Before fix: row-B and row-C were cleared (2 of 3 cleared, 1 refused).
        After fix:  all 3 refused (0 cleared, 3 refused).
        """
        vehicle_id = "VEH-CLOUD-TRIPLE"
        _put_vehicle(vehicles_table, vehicle_id, data_source="cloud-telemetry")

        _put_dtc(dtc_table, vehicle_id, _35_DAYS_AGO_MS + 0, "P0420",
                 source="oem1-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_dtc(dtc_table, vehicle_id, _35_DAYS_AGO_MS + 1, "P0300",
                 source="flink-maintenance-processor", first_seen=_35_DAYS_AGO_MS)
        _put_dtc(dtc_table, vehicle_id, _35_DAYS_AGO_MS + 2, "P0171",
                 first_seen=_35_DAYS_AGO_MS)  # no source

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts["cloud_vehicle_refused"] == 3, (
            "all 3 rows on a cloud-telemetry vehicle must be refused, "
            "regardless of each row's source attribute"
        )
        assert counts.get("cleared", 0) == 0

    # Warning 7: dual-read fixtures — these guard the oem_source and cloud-oem1 paths

    def test_cloud_oem1_data_source_vehicle_is_refused(self, dtc_table, vehicles_table):
        """Warning 7 dual-read: vehicle with dataSource='cloud-oem1' is refused.

        'cloud-oem1' is a legacy enum that maps to 'cloud-telemetry' via the
        dual-read (audit_dtc_active_rows._OEM1_DATA_SOURCES).  The prior test
        suite only seeded 'cloud-telemetry', leaving this branch unguarded.
        """
        _put_dtc(dtc_table, "VEH-OEM1-LEGACY", _35_DAYS_AGO_MS, "P0420",
                 source="flink-maintenance-processor", first_seen=_35_DAYS_AGO_MS)
        # Key fixture: dataSource='cloud-oem1', NOT 'cloud-telemetry'
        _put_vehicle(vehicles_table, "VEH-OEM1-LEGACY", data_source="cloud-oem1")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=out, _now_ms=_NOW_MS,
        )

        assert counts["cloud_vehicle_refused"] == 1, (
            "a vehicle with dataSource='cloud-oem1' is cloud-classified and "
            "must be refused"
        )
        assert counts.get("cleared", 0) == 0

    def test_oem_source_fallback_vehicle_is_refused(self, dtc_table, vehicles_table):
        """Warning 7 dual-read: vehicle with oem_source='oem1' (no dataSource) is refused.

        The legacy fallback in _vehicle_data_source:
          if vehicle.oem_source == 'oem1' → cloud-telemetry
        The prior test suite never seeded this path, so it was structurally
        unguarded in clear_stale_dtc_rows.
        """
        _put_dtc(dtc_table, "VEH-OEM1-BARE", _35_DAYS_AGO_MS, "P0420",
                 source="flink-maintenance-processor", first_seen=_35_DAYS_AGO_MS)
        # Key fixture: NO dataSource, but oem_source='oem1'
        _put_vehicle(vehicles_table, "VEH-OEM1-BARE",
                     data_source=None, oem_source="oem1")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=out, _now_ms=_NOW_MS,
        )

        assert counts["cloud_vehicle_refused"] == 1, (
            "a vehicle with oem_source='oem1' (no dataSource) is cloud-classified "
            "via the legacy fallback and must be refused"
        )
        assert counts.get("cleared", 0) == 0

    def test_cloud_vehicle_included_with_flag(self, dtc_table, vehicles_table):
        """With --include-oem1, cloud-classified vehicle rows ARE eligible for clearing."""
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 source="oem1-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1", data_source="cloud-telemetry")

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, include_oem1=True,
            out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts.get("cloud_vehicle_refused", 0) == 0
        assert counts["cleared"] == 1

    def test_cloud_vehicle_refusal_is_independent_of_age(self, dtc_table, vehicles_table):
        """Cloud vehicle rows are refused even when they meet the age threshold."""
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 source="oem1-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1", data_source="cloud-telemetry")

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )
        assert counts["cloud_vehicle_refused"] == 1
        assert counts.get("cleared", 0) == 0

    def test_vehicle_telemetry_vehicle_row_is_eligible(self, dtc_table, vehicles_table):
        """Sanity: a vehicle-telemetry vehicle's row IS eligible (not cloud-refused)."""
        _put_dtc(dtc_table, "VEH-FWE-1", _35_DAYS_AGO_MS, "P0420",
                 source="fwe-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-FWE-1", data_source="vehicle-telemetry")

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts.get("cloud_vehicle_refused", 0) == 0, (
            "vehicle-telemetry vehicle must NOT trigger the cloud-vehicle guard"
        )
        assert counts["cleared"] == 1


# ── clear_stale_dtc_rows: faultState refusal ─────────────────────────────────

class TestFaultStateRefusal:
    """MUTATION-1: faultState refusal guard.

    The test verifies that rows whose vehicle has a live faultState entry
    carrying the matching code are refused.

    The mutation that was applied to confirm the guard is load-bearing:

      Applied:   Removed the `_has_fault_state_match` guard in `run()` (the
                 `if vehicle_item is not None and _has_fault_state_match(...):`
                 block was replaced with a pass).
      Caught by: `test_fault_state_row_is_refused` — cleared count rose from
                 0 to 1 (the row was cleared instead of refused).
      Result:    Test FAILED.  Guard is load-bearing.

    Why this matters (spec § D-1): a faultState-backed row is vehicle-owned.
    Bulk-clearing it leaves the vehicle still asserting the fault — PresenceLoop
    re-asserts it on the next idle tick.  The row then reappears as ACTIVE via
    the SOVD observing path, defeating the clear.
    """

    def _fault_state_for(self, code: str, ecu_key: str = "2") -> dict:
        """Build a minimal faultState with the given code under the given ECU key."""
        return {"ecus": {ecu_key: {"dtcs": [code], "req": 0x18, "resp": 0x19}}}

    def test_fault_state_row_is_refused(self, dtc_table, vehicles_table):
        """A row whose vehicle has live faultState for the matching code is refused."""
        vehicle_id = "MRDN0000000000014"
        code = "P0420"
        _put_dtc(dtc_table, vehicle_id, _35_DAYS_AGO_MS, code,
                 source="fwe-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        # Vehicle holds this fault in its faultState
        _put_vehicle(
            vehicles_table, vehicle_id, data_source="vehicle-telemetry",
            fault_state=self._fault_state_for(code),
        )

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts["fault_state_refused"] == 1, "row with live faultState must be refused"
        assert counts.get("cleared", 0) == 0, "must NOT clear a vehicle-backed fault"
        # Row must still be ACTIVE
        row = _get_dtc(dtc_table, vehicle_id, _35_DAYS_AGO_MS)
        assert row["status"] == "ACTIVE"

    def test_different_code_not_refused(self, dtc_table, vehicles_table):
        """faultState for code X must NOT block clearing of code Y on the same vehicle."""
        vehicle_id = "VEH-1"
        _put_dtc(dtc_table, vehicle_id, _35_DAYS_AGO_MS, "P0300",
                 source="fwe-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        # Vehicle has P0420 in faultState — different code
        _put_vehicle(
            vehicles_table, vehicle_id, data_source="vehicle-telemetry",
            fault_state=self._fault_state_for("P0420"),
        )

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts["fault_state_refused"] == 0
        assert counts["cleared"] == 1

    def test_fault_state_label_key_also_refused(self, dtc_table, vehicles_table):
        """faultState keyed by 'ECU2' (label spelling) is also a live fault.

        decisions.md § FG8.1: MRDN0000000000014 held ecus={'ECU2': ...} in staging.
        The resolver must handle both '2' and 'ECU2' — and so must the refusal.
        """
        vehicle_id = "MRDN0000000000014"
        code = "P0420"
        _put_dtc(dtc_table, vehicle_id, _35_DAYS_AGO_MS, code,
                 source="fwe-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        # faultState uses the label spelling
        _put_vehicle(
            vehicles_table, vehicle_id, data_source="vehicle-telemetry",
            fault_state=self._fault_state_for(code, ecu_key="ECU2"),
        )

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts["fault_state_refused"] == 1, (
            "ECU2-keyed faultState must also trigger the refusal"
        )
        assert counts.get("cleared", 0) == 0

    def test_no_fault_state_vehicle_is_cleared(self, dtc_table, vehicles_table):
        """A vehicle-telemetry vehicle without faultState IS eligible for clearing."""
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 source="fwe-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        # Vehicle exists but has no faultState
        _put_vehicle(vehicles_table, "VEH-1", data_source="vehicle-telemetry")

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts["fault_state_refused"] == 0
        assert counts["cleared"] == 1


# ── clear_stale_dtc_rows: staleness cutoff ────────────────────────────────────

class TestStalenessCutoff:
    def test_recent_row_is_not_cleared(self, dtc_table, vehicles_table):
        """A row newer than --older-than-days must NOT be cleared."""
        _put_dtc(dtc_table, "VEH-1", _10_DAYS_AGO_MS, "P0420",
                 first_seen=_10_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert counts.get("cleared", 0) == 0
        assert counts["too_recent"] == 1
        row = _get_dtc(dtc_table, "VEH-1", _10_DAYS_AGO_MS)
        assert row["status"] == "ACTIVE"

    def test_row_without_first_seen_uses_timestamp(self, dtc_table, vehicles_table):
        """A row with no firstSeenAt uses timestamp as the age reference."""
        # No firstSeenAt — only timestamp, which is 35 days old
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420")
        _put_vehicle(vehicles_table, "VEH-1")

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )
        assert counts["cleared"] == 1


# ── clear_stale_dtc_rows: idempotency ─────────────────────────────────────────

class TestIdempotency:
    def test_second_apply_writes_zero(self, dtc_table, vehicles_table):
        """Second --apply run writes zero rows (idempotent).

        Mechanism: the scan filters on status==ACTIVE, so after the first run
        the row is CLEARED and never enters the loop.  For concurrent runs
        racing on the same row, the ConditionalExpression (#s = :active) is the
        additional guard — a row cleared concurrently would land in
        skipped_not_active.  Both paths are zero-write for the second run.
        """
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")

        def _run():
            return clear_mod.run(
                dtc_table, vehicles_table,
                alerts_table=_ALERTS,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        counts1 = _run()
        counts2 = _run()

        assert counts1["cleared"] == 1
        assert counts2.get("cleared", 0) == 0, "second apply must write zero rows"
        # After the first run the row is CLEARED, so the scan finds 0 ACTIVE rows;
        # the eligible count is 0 and skipped_not_active is also 0.
        assert counts2.get("scanned", 0) == 0, (
            "second scan should find no ACTIVE rows — all rows were CLEARED"
        )

    def test_conditional_check_skips_concurrent_clear(self, dtc_table, vehicles_table):
        """ConditionalCheckFailedException on an already-CLEARED row is counted as skipped.

        This covers the concurrent case: two runs racing on the same row.
        The second writer's ConditionalExpression fires and the row ends in
        skipped_not_active (not errors).
        """
        _put_dtc(dtc_table, "VEH-1", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")

        # Manually flip the row to CLEARED to simulate the concurrent clear
        dtc_table.update_item(
            Key={"vehicleId": "VEH-1", "timestamp": _35_DAYS_AGO_MS},
            UpdateExpression="SET #s = :c",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":c": "CLEARED"},
        )

        # Now run with apply=True; the scan still yields status=ACTIVE on rows
        # fetched before the out-of-band update, but the row is now CLEARED so
        # to exercise this path we patch _scan_all to return the stale row.
        import unittest.mock as mock

        original_scan = clear_mod._scan_all
        # Build the stale ACTIVE row to simulate a concurrent-race scenario
        stale_row = {
            "vehicleId": "VEH-1",
            "timestamp": _35_DAYS_AGO_MS,
            "code": "P0420",
            "status": "ACTIVE",
            "activeCode": "P0420",
            "firstSeenAt": _35_DAYS_AGO_MS,
        }
        with mock.patch("clear_stale_dtc_rows._scan_all", return_value=[stale_row]):
            counts = clear_mod.run(
                dtc_table, vehicles_table,
                alerts_table=_ALERTS,
                apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
            )

        assert counts.get("skipped_not_active", 0) == 1, (
            "ConditionalCheckFailed on an already-CLEARED row must land in skipped_not_active"
        )
        assert counts.get("cleared", 0) == 0


# ── Verdict reconciliation: clear script and audit must agree ─────────────────

class TestVerdictReconciliation:
    """Verify that this script's refusal guards agree with the audit's verdicts.

    This script RE-DERIVES eligibility (does not consume the audit's verdict file).
    The guarantee: what the audit marks KEEP must never be cleared by this script.
    The deliberate divergence: the audit marks cloud-telemetry rows as CLEAR_STALE
    (they can eventually be cleared) while this script refuses them by default
    (via the cloud-vehicle guard).  See the module docstring for the full mapping.
    """

    def _fault_state_for(self, code: str) -> dict:
        return {"ecus": {"2": {"dtcs": [code]}}}

    def test_keep_rows_are_never_cleared(self, dtc_table, vehicles_table, catalog_table):
        """The audit's KEEP verdict and the clear script's faultState guard agree.

        A row classified KEEP by the audit (vehicle has live faultState for this code)
        must also be refused by the clear script (fault_state_refused > 0, cleared == 0).
        """
        vid, code = "MRDN0000000000014", "P0420"
        _put_dtc(dtc_table, vid, _35_DAYS_AGO_MS, code,
                 source="fwe-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(
            vehicles_table, vid, data_source="vehicle-telemetry",
            fault_state=self._fault_state_for(code),
        )

        audit_counts = audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=io.StringIO(), _now_ms=_NOW_MS,
        )
        clear_counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert audit_counts.get("KEEP", 0) == 1, "audit must classify row as KEEP"
        assert clear_counts.get("fault_state_refused", 0) == 1, (
            "clear script must refuse the KEEP row via the faultState guard"
        )
        assert clear_counts.get("cleared", 0) == 0

    def test_orphan_rows_are_cleared_and_audit_also_marks_orphan(
        self, dtc_table, vehicles_table, catalog_table
    ):
        """Both scripts agree on ORPHAN rows: clear script clears, audit marks ORPHAN."""
        _put_dtc(dtc_table, "VEH-MISSING", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        # No vehicle row

        audit_counts = audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=io.StringIO(), _now_ms=_NOW_MS,
        )
        clear_counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert audit_counts.get("ORPHAN", 0) == 1, "audit must classify row as ORPHAN"
        assert clear_counts["cleared"] == 1, "clear script must clear ORPHAN rows"

    def test_clear_stale_rows_are_refused_by_cloud_vehicle_guard(
        self, dtc_table, vehicles_table, catalog_table
    ):
        """Deliberate divergence: audit marks cloud-vehicle rows as CLEAR_STALE,
        clear script refuses them (cloud_vehicle_refused > 0, cleared == 0).

        This disagreement is by design — see module docstring § 'Eligibility vs.
        audit verdict'.  The test documents that the scripts disagree intentionally,
        not by accident.
        """
        _put_dtc(dtc_table, "VEH-OEM1-1", _35_DAYS_AGO_MS, "P0420",
                 source="oem1-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-OEM1-1", data_source="cloud-telemetry")

        audit_counts = audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=io.StringIO(), _now_ms=_NOW_MS,
        )
        clear_counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, out=io.StringIO(), _now_ms=_NOW_MS,
        )

        assert audit_counts.get("CLEAR_STALE", 0) == 1, (
            "audit must classify cloud-vehicle row as CLEAR_STALE"
        )
        assert clear_counts.get("cloud_vehicle_refused", 0) == 1, (
            "clear script must refuse cloud-vehicle rows (by design, requires --include-oem1)"
        )
        assert clear_counts.get("cleared", 0) == 0


# ── audit_dtc_active_rows: verdict classification ─────────────────────────────

class TestAuditVerdicts:
    """Basic smoke tests for the audit script's verdict logic."""

    def test_orphan_verdict_for_missing_vehicle(self, dtc_table, vehicles_table, catalog_table):
        _put_dtc(dtc_table, "VEH-MISSING", 1000, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        out = io.StringIO()

        counts = audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=out, _now_ms=_NOW_MS,
        )
        assert counts.get("ORPHAN", 0) == 1
        assert "ORPHAN" in out.getvalue()

    def test_keep_verdict_for_fault_state_match(self, dtc_table, vehicles_table, catalog_table):
        vid, code = "MRDN0000000000014", "P0420"
        _put_dtc(dtc_table, vid, 1000, code, source="fwe-uds-dtc",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(
            vehicles_table, vid, data_source="vehicle-telemetry",
            fault_state={"ecus": {"2": {"dtcs": [code]}}},
        )
        out = io.StringIO()

        counts = audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=out, _now_ms=_NOW_MS,
        )
        assert counts.get("KEEP", 0) == 1

    def test_reinject_verdict_for_fwe_no_fault_state(self, dtc_table, vehicles_table, catalog_table):
        _put_dtc(dtc_table, "VEH-FWE-1", 1000, "P0420",
                 source="fwe-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-FWE-1", data_source="vehicle-telemetry")
        out = io.StringIO()

        counts = audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=out, _now_ms=_NOW_MS,
        )
        assert counts.get("REINJECT", 0) == 1

    def test_clear_stale_verdict_for_oem1_vehicle(self, dtc_table, vehicles_table, catalog_table):
        _put_dtc(dtc_table, "VEH-OEM1-1", 1000, "P0420",
                 source="oem1-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-OEM1-1", data_source="cloud-telemetry")
        out = io.StringIO()

        counts = audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=out, _now_ms=_NOW_MS,
        )
        assert counts.get("CLEAR_STALE", 0) == 1

    def test_totals_reconcile_to_active_count(self, dtc_table, vehicles_table, catalog_table):
        """Sum of verdict buckets must equal total_active."""
        _put_dtc(dtc_table, "VEH-1", 1001, "P0420", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")
        _put_dtc(dtc_table, "VEH-MISSING", 1002, "P0300",
                 first_seen=_35_DAYS_AGO_MS)
        _put_dtc(dtc_table, "VEH-OEM1", 1003, "P0420",
                 source="oem1-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-OEM1", data_source="cloud-telemetry")
        # One CLEARED row — must be excluded from totals
        _put_dtc(dtc_table, "VEH-1", 9999, "P0001", status="CLEARED")

        counts = audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=io.StringIO(), _now_ms=_NOW_MS,
        )
        total = counts["total_active"]
        bucket_sum = sum(counts.get(v, 0) for v in ("KEEP", "REINJECT", "CLEAR_STALE", "ORPHAN"))
        assert bucket_sum == total, (
            f"verdict buckets ({bucket_sum}) must reconcile to total_active ({total})"
        )

    def test_read_only_no_writes(self, dtc_table, vehicles_table, catalog_table):
        """audit_dtc_active_rows must make no writes to any table."""
        _put_dtc(dtc_table, "VEH-1", 1000, "P0420",
                 source="fwe-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-1")

        audit_mod.run(
            dtc_table, vehicles_table, catalog_table,
            out=io.StringIO(), _now_ms=_NOW_MS,
        )

        # Row must be unchanged
        row = _get_dtc(dtc_table, "VEH-1", 1000)
        assert row["status"] == "ACTIVE"
        assert "clearedDate" not in row



class TestVerdictFilter:
    """Guard 4: the audit-verdict filter (review Cycle 1's second divergence).

    Guards 1-3 happened to exclude KEEP (faultState) and CLEAR_STALE (cloud vehicle),
    but nothing separated REINJECT from ORPHAN. A row on an EXISTING
    vehicle-telemetry vehicle with no faultState entry is REINJECT to the audit and
    was silently eligible here — which is the 29 rows task 6.3 exists to re-inject.
    The 2026-10-01 staging dry run made it concrete: 39 eligible where the audit said
    13 ORPHAN.

    The PO scoped the live run to ORPHAN only, so these tests pin that
    ``--verdict ORPHAN`` clears orphans and refuses REINJECT rows.
    """

    def _two_row_population(self, dtc_table, vehicles_table):
        """One ORPHAN row (vehicle absent) and one REINJECT row (FWE, no faultState).

        Both are stale, both survive guards 1-3, and they differ ONLY in whether the
        vehicle exists — so the verdict filter is the only thing that can separate
        them. A fixture where they also differed in age or data source would let a
        test pass for the wrong reason.
        """
        _put_dtc(dtc_table, "VEH-GONE", _35_DAYS_AGO_MS, "B124D",
                 source="oem1-uds-dtc", first_seen=_35_DAYS_AGO_MS)
        # No _put_vehicle for VEH-GONE -> ORPHAN

        _put_dtc(dtc_table, "VEH-FWE", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-FWE", data_source="vehicle-telemetry")

    def test_orphan_only_clears_the_orphan_and_refuses_the_reinject_row(
        self, dtc_table, vehicles_table
    ):
        self._two_row_population(dtc_table, vehicles_table)
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            verdicts=frozenset({"ORPHAN"}),
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 1, (
            f"only the ORPHAN row may be cleared; got {dict(counts)}"
        )
        assert counts["verdict_refused"] == 1, (
            f"the REINJECT row must be verdict-refused; got {dict(counts)}"
        )
        assert _get_dtc(dtc_table, "VEH-GONE", _35_DAYS_AGO_MS)["status"] == "CLEARED"
        assert _get_dtc(dtc_table, "VEH-FWE", _35_DAYS_AGO_MS)["status"] == "ACTIVE", (
            "the REINJECT row is task 6.3's input and must survive the bulk clear"
        )

    def test_no_verdict_filter_preserves_the_old_broader_behaviour(
        self, dtc_table, vehicles_table
    ):
        """verdicts=None is the library default and must not change.

        This is the behaviour the CLI now forbids (``--verdict`` is required), kept
        available to callers so the 37 pre-existing tests keep meaning what they did.
        It is also the non-vacuity control for the test above: it proves the REINJECT
        row IS otherwise eligible, so the refusal above is the filter working rather
        than the row being excluded by some other guard.
        """
        self._two_row_population(dtc_table, vehicles_table)
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 2, (
            f"without a verdict filter both rows are eligible; got {dict(counts)}"
        )
        assert counts["verdict_refused"] == 0

    def test_clear_stale_verdict_still_needs_include_oem1(self, dtc_table, vehicles_table):
        """CLEAR_STALE rows are on cloud vehicles, so guard 2 refuses them first.

        Naming the verdict does NOT bypass the cloud-vehicle guard — the two are
        independent, and the 137 staging rows need an explicit --include-oem1 plus the
        § D-5 decision. A reader might reasonably assume --verdict CLEAR_STALE is
        sufficient; it is not, and that is deliberate.
        """
        _put_dtc(dtc_table, "VEH-CLOUD", _35_DAYS_AGO_MS, "P0420",
                 source="flink-maintenance-processor", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-CLOUD", data_source="cloud-telemetry")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            verdicts=frozenset({"CLEAR_STALE"}),
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 0
        assert counts["cloud_vehicle_refused"] == 1
        assert _get_dtc(dtc_table, "VEH-CLOUD", _35_DAYS_AGO_MS)["status"] == "ACTIVE"

    def test_keep_is_not_reachable_through_the_verdict_filter(
        self, dtc_table, vehicles_table
    ):
        """A faultState-backed row must survive even if KEEP is requested.

        KEEP is not an argparse choice, but the library parameter accepts any set, so
        the guard ordering is what actually protects the row. Guard 3 runs before the
        verdict filter, so a caller passing {'KEEP'} still cannot clear it.
        """
        _put_dtc(dtc_table, "VEH-REAL", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-REAL", data_source="vehicle-telemetry",
                     fault_state={"ecus": {"2": {"dtcs": ["P0420"],
                                              "req": 0x18, "resp": 0x19}}})
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            verdicts=frozenset({"KEEP", "ORPHAN", "CLEAR_STALE"}),
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 0
        assert counts["fault_state_refused"] == 1
        assert _get_dtc(dtc_table, "VEH-REAL", _35_DAYS_AGO_MS)["status"] == "ACTIVE"



class TestVerdictFilterInputIsGuarded:
    """Review of the verdict filter, C1 and W1.

    Importing ``_verdict`` from the audit secured the verdict FUNCTION, but the
    ``veh_data_source`` argument was still computed locally — "the fork moved one
    function upstream". Mutating that local mapping to a constant ``'cloud-telemetry'``
    SURVIVED the whole suite, and the consequence was a REINJECT row cleared under
    ``--verdict CLEAR_STALE``: precisely the 29-row destruction the filter exists to
    prevent, with a green test run.

    MUTATION-4 (recorded here because the module header's MUTATION-1..3 list made the
    earlier guards look covered and this one was not):
      * ``veh_data_source=`` → constant ``"cloud-telemetry"``  → test_a fails
      * ``veh_data_source=`` → constant ``"vehicle-telemetry"`` → test_b fails
      * delete the ``unclassifiable_refused`` guard               → test_c fails
    """

    def test_a_reinject_row_is_not_clearable_under_clear_stale(
        self, dtc_table, vehicles_table
    ):
        """The direction that DESTROYS data: a REINJECT row must never be CLEAR_STALE.

        A stale row on an existing vehicle-telemetry vehicle with no faultState is
        REINJECT. Requesting CLEAR_STALE must not touch it. A mapping that reports
        every vehicle as cloud-telemetry makes _verdict say CLEAR_STALE and clears it.
        """
        _put_dtc(dtc_table, "VEH-FWE-R", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-FWE-R", data_source="vehicle-telemetry")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            verdicts=frozenset({"CLEAR_STALE"}),
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 0, (
            "a REINJECT row must not be cleared under --verdict CLEAR_STALE; "
            f"got {dict(counts)}"
        )
        assert counts["verdict_refused"] == 1, dict(counts)
        assert _get_dtc(dtc_table, "VEH-FWE-R", _35_DAYS_AGO_MS)["status"] == "ACTIVE"

    def test_b_cloud_row_classifies_as_clear_stale_with_include_oem1(
        self, dtc_table, vehicles_table
    ):
        """The opposite mapping direction, pinned where it is actually observable.

        First attempt at this test asserted ``cloud_vehicle_refused == 1`` with guard 2
        active — and MUTATION-4b (mapping → constant ``"vehicle-telemetry"``) SURVIVED
        it, because guard 2 consults ``classify_vehicle_data_source`` directly rather
        than the mapping, so it refuses the row either way. The test passed for a reason
        unrelated to what its docstring claimed.

        ``--include-oem1`` is what makes the mapping observable: with guard 2 bypassed,
        the verdict is the only decider. Correct mapping → CLEAR_STALE → cleared.
        Mutated to ``vehicle-telemetry`` → REINJECT → verdict-refused.

        This is also exactly the next planned live run
        (``--verdict CLEAR_STALE --include-oem1`` over the 137 cloud-telemetry rows),
        so the scenario is worth pinning on its own merits.
        """
        _put_dtc(dtc_table, "VEH-CLOUD-R", _35_DAYS_AGO_MS, "P0420",
                 source="flink-maintenance-processor", first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-CLOUD-R", data_source="cloud-telemetry")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            include_oem1=True,
            verdicts=frozenset({"CLEAR_STALE"}),
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 1, (
            "a cloud-telemetry row IS CLEAR_STALE; with --include-oem1 it must clear. "
            f"got {dict(counts)}"
        )
        assert counts["verdict_refused"] == 0, dict(counts)
        assert _get_dtc(dtc_table, "VEH-CLOUD-R", _35_DAYS_AGO_MS)["status"] == "CLEARED"

    def test_c_unclassifiable_vehicle_is_refused_not_treated_as_clear_stale(
        self, dtc_table, vehicles_table
    ):
        """W1: an unrecognised dataSource must fail closed, not fall into CLEAR_STALE.

        _verdict maps unknown/absent to CLEAR_STALE, and classify_vehicle_data_source
        returns None for those, so _is_cloud_classified is False and guard 2 passes the
        row. Without the explicit guard, --verdict CLEAR_STALE cleared it — a fail-open
        against the shared module's "caller MUST fail closed on None" contract.
        """
        for vid, ds in (("VEH-UNK-1", "not-a-real-source"), ("VEH-UNK-2", None)):
            _put_dtc(dtc_table, vid, _35_DAYS_AGO_MS, "P0420",
                     first_seen=_35_DAYS_AGO_MS)
            _put_vehicle(vehicles_table, vid, data_source=ds)
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            verdicts=frozenset({"ORPHAN", "CLEAR_STALE"}),
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 0, (
            f"unclassifiable vehicles must be refused, not cleared; got {dict(counts)}"
        )
        assert counts["unclassifiable_refused"] == 2, dict(counts)
        for vid in ("VEH-UNK-1", "VEH-UNK-2"):
            assert _get_dtc(dtc_table, vid, _35_DAYS_AGO_MS)["status"] == "ACTIVE"

    def test_d_orphan_path_does_not_depend_on_the_data_source_mapping(
        self, dtc_table, vehicles_table
    ):
        """Why the completed 2026-10-01 live run was unaffected by C1.

        _verdict short-circuits on veh_exists=False before veh_data_source is read, so
        --verdict ORPHAN could not have been influenced by the mapping even had it been
        wrong. Pinning this keeps the live run's 13-row result defensible.
        """
        _put_dtc(dtc_table, "VEH-ABSENT", _35_DAYS_AGO_MS, "B124D",
                 first_seen=_35_DAYS_AGO_MS)
        # no vehicle row -> ORPHAN
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            verdicts=frozenset({"ORPHAN"}),
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 1, dict(counts)
        assert counts["unclassifiable_refused"] == 0, (
            "an absent vehicle is ORPHAN, not unclassifiable — the W1 guard must not "
            f"swallow it; got {dict(counts)}"
        )



class TestUnclassifiableGuardAppliesOnTheLibraryPath:
    """Review Suggestion S1: the fail-closed guard must not be nested in the filter.

    The W1 guard was first written inside ``if verdicts is not None:``, so the
    fail-closed behaviour was absent whenever a caller passed ``verdicts=None`` — the
    library default. Unreachable from the CLI, which requires ``--verdict``, but it is
    the "fail-open kept alive for the library/tests" shape this spec has found four
    separate times, and it is the shape that has shipped real defects here.

    Whether a vehicle can be classified is a property of the VEHICLE, not of the
    verdict filter, so the guard belongs above the block. These tests hold it there:
    re-nesting it makes ``test_library_path`` fail.
    """

    def test_library_path_refuses_an_unclassifiable_vehicle(
        self, dtc_table, vehicles_table
    ):
        """verdicts=None must still fail closed on a vehicle we cannot classify."""
        _put_dtc(dtc_table, "VEH-UNK-LIB", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-UNK-LIB", data_source="not-a-real-source")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            out=out, _now_ms=_NOW_MS,   # verdicts omitted -> library path
        )

        assert counts["cleared"] == 0, (
            "an unclassifiable vehicle must be refused even with no verdict filter; "
            f"got {dict(counts)}"
        )
        assert counts["unclassifiable_refused"] == 1, dict(counts)
        assert _get_dtc(dtc_table, "VEH-UNK-LIB", _35_DAYS_AGO_MS)["status"] == "ACTIVE"

    def test_library_path_still_clears_a_classifiable_fwe_row(
        self, dtc_table, vehicles_table
    ):
        """Non-vacuity: the hoisted guard must not refuse everything.

        Without this, the test above would pass against a guard that refused every row
        on the library path.
        """
        _put_dtc(dtc_table, "VEH-FWE-LIB", _35_DAYS_AGO_MS, "P0420",
                 first_seen=_35_DAYS_AGO_MS)
        _put_vehicle(vehicles_table, "VEH-FWE-LIB", data_source="vehicle-telemetry")
        out = io.StringIO()

        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=True, older_than_days=30, max_rows=10,
            out=out, _now_ms=_NOW_MS,
        )

        assert counts["cleared"] == 1, dict(counts)
        assert counts["unclassifiable_refused"] == 0, dict(counts)

    def test_counters_are_seeded_so_a_zero_assertion_is_real(
        self, dtc_table, vehicles_table
    ):
        """Review Suggestion S2.

        With a bare defaultdict, `counts["unclassifiable_refused"] == 0` passed only
        because _print_summary materialised the key as a side effect — the assertion
        proved nothing. Every counter the function can report is now seeded, so a zero
        is a measurement.
        """
        out = io.StringIO()
        counts = clear_mod.run(
            dtc_table, vehicles_table,
            alerts_table=_ALERTS,
            apply=False, older_than_days=30, max_rows=10,
            out=out, _now_ms=_NOW_MS,
        )
        for key in (
            "scanned", "too_recent", "cloud_vehicle_refused", "fault_state_refused",
            "unclassifiable_refused", "verdict_refused", "eligible", "cleared",
            "skipped_not_active", "errors",
        ):
            assert key in counts, f"{key} must be present even on an empty run"
