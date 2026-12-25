# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Task 5.3 stage 3 — fail-open campaigns-table probe.

run() probes the campaigns table with describe_table before the main loop.
When the probe fails (table absent, permissions error, or MagicMock), it passes
campaigns_table=None to _check_eligibility, which skips A3 (fail-open).

Fail-open semantics:
  - Probe fails → A3 skipped → new car admitted if A1/A2 pass (no campaign needed).
  - _DRY_RUN_OPS admits DescribeTable so the probe works in dry-run mode too.
  - An eligibility FAILURE (A4) still refuses new cars and keeps existing ones.

Mutations caught
----------------
M_probePassThrough  probe fails but campaigns_table is NOT set to None →
                      A3 runs with an inaccessible table → _covers_vin raises →
                      new car refused → test fails.
M_describeTableMissing  remove DescribeTable from _DRY_RUN_OPS →
                          dry-run probe raises ReadOnlyViolation → swallowed →
                          A3 skipped regardless of table state → test fails.
"""
from __future__ import annotations

import os
import sys
from typing import Any
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import live_tier_roster as _mod  # noqa: E402

STAGE = "staging"
FLEET = "demo-field-service"
_PLAN_DATE = "2026-10-22"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("DEPLOYMENT_STAGE", STAGE)


# ── _DRY_RUN_OPS test ─────────────────────────────────────────────────────────

def test_dry_run_ops_refuses_describe_table():
    """_DRY_RUN_OPS must NOT include ('dynamodb', 'DescribeTable').

    Changed in lane L cycle 2: DescribeTable was admitted for the campaigns-table probe →
    DescribeTable is now refused (no probe; A3 reads cms-{stage}-campaigns directly).

    Mutation M_describeTableAdded: adding DescribeTable back to _DRY_RUN_OPS would make
    the guard allow it — test fails.
    """
    assert ("dynamodb", "DescribeTable") not in _mod._DRY_RUN_OPS, (
        "_DRY_RUN_OPS must NOT include ('dynamodb', 'DescribeTable'). "
        "Changed in lane L cycle 2: the campaigns probe is removed; A3 reads directly. "
        "DescribeTable moves to the guard's refuses list."
    )


def test_dry_run_guard_refuses_describe_table_call(monkeypatch):
    """describe_table is blocked by the dry-run guard (raises ReadOnlyViolation).

    Changed in lane L cycle 2: describe_table was admitted for the campaigns probe →
    now it is refused (no probe; DescribeTable not in _DRY_RUN_OPS).

    Mutation M_describeTableAdded: adding DescribeTable to _DRY_RUN_OPS would make the
    guard allow it → ReadOnlyViolation not raised → test fails.
    """
    from readonly_guard import ReadOnlyViolation

    session = boto3.Session(region_name="us-west-2")
    _mod._install_dry_run_guard(session, STAGE)
    client = session.client("dynamodb")
    with pytest.raises(ReadOnlyViolation):
        client.describe_table(TableName=f"cms-{STAGE}-campaigns")


# ── Probe behavior tests ──────────────────────────────────────────────────────

def test_campaigns_table_missing_refuses_new_car(monkeypatch):
    """When the campaigns table is absent (ResourceNotFoundException on query),
    A3 raises (covers_vin returns None → RuntimeError), and A4 applies:
    a new vehicle is refused (not admitted).

    Changed in lane L cycle 2: fail-open (probe failure → campaigns_table=None →
    A3 skipped → car admitted) → fail-closed (missing table → covers_vin None →
    A3 raises → new car refused per A4).

    Mutation M_failClosedA3: if A3 were skipped (campaigns_table=None or
    covers_vin→False treated as True), the vehicle would be admitted → test fails.
    """
    admitted: list = []

    monkeypatch.setattr(_mod, "_open_dnd_recalls", lambda s, st: {})
    monkeypatch.setattr(_mod, "discover", lambda s, st: {
        FLEET: [{"vehicleId": "VH-PROBE-001", "vin": "VIN-PROBE-001",
                 "locationId": "loc-0", "fuelType": "BEV",
                 "fweProvisioned": True, "fleetId": FLEET}]
    })
    monkeypatch.setattr(_mod, "booked_share", lambda s, st, **kw: {})
    monkeypatch.setattr(_mod, "SIZE_SPLIT",
                        {25: {f: (1 if f == FLEET else 0) for f in _mod.DEMO_FLEETS}})

    with mock_aws():
        ddb_r = boto3.resource("dynamodb", region_name="us-west-2")
        # Create plan, cert, dtc, groundings — but NOT campaigns (missing = test subject)
        for tbl_name, ks, attrs in [
            (f"cms-{STAGE}-storage-live-plan",
             [{"AttributeName": "planDate", "KeyType": "HASH"},
              {"AttributeName": "sk", "KeyType": "RANGE"}],
             [{"AttributeName": "planDate", "AttributeType": "S"},
              {"AttributeName": "sk", "AttributeType": "S"}]),
            (f"cms-{STAGE}-storage-vehicle-certificates",
             [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
             [{"AttributeName": "vehicleId", "AttributeType": "S"}]),
            (f"cms-{STAGE}-storage-dtc-history",
             [{"AttributeName": "vehicleId", "KeyType": "HASH"},
              {"AttributeName": "timestamp", "KeyType": "RANGE"}],
             [{"AttributeName": "vehicleId", "AttributeType": "S"},
              {"AttributeName": "timestamp", "AttributeType": "N"}]),
            (f"cms-{STAGE}-storage-vehicle-groundings",
             [{"AttributeName": "vehicleId", "KeyType": "HASH"},
              {"AttributeName": "actionId", "KeyType": "RANGE"}],
             [{"AttributeName": "vehicleId", "AttributeType": "S"},
              {"AttributeName": "actionId", "AttributeType": "S"}]),
            # A2a reads the stored faultState (issue 2026-10-30-uds-dtc-path, F2).
            (f"cms-{STAGE}-storage-vehicles",
             [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
             [{"AttributeName": "vehicleId", "AttributeType": "S"}]),
        ]:
            t = ddb_r.create_table(
                TableName=tbl_name, KeySchema=ks,
                AttributeDefinitions=attrs, BillingMode="PAY_PER_REQUEST",
            )
            t.meta.client.get_waiter("table_exists").wait(TableName=tbl_name)

        monkeypatch.setattr(_mod, "boto3", boto3)
        import _lib.record_coverage as _rc
        monkeypatch.setattr(_rc, "put_interval",
                            lambda *a, **kw: admitted.append(kw.get("vehicle_id")),
                            raising=False)

        try:
            _mod.run(["--apply", "--stage", STAGE, "--account-id", "123456789012",
                      "--size", "25"])
        except (SystemExit, Exception):
            pass

    assert "VH-PROBE-001" not in admitted, (
        "A3 must refuse new vehicle when campaigns table is missing (fail-closed). "
        "Changed in lane L cycle 2: fail-open probe → fail-closed A3 direct read. "
        "M_failClosedA3: if A3 were skipped, the vehicle would be admitted."
    )


def test_probe_success_passes_table_to_check(monkeypatch):
    """When the probe succeeds (table exists), campaigns_table is non-None.

    This is the positive control: fail-open does NOT mean 'always skip A3'.
    """
    eligibility_calls: list[dict] = []

    def _fake_check(session, stage, vehicle, *, dnd_recalls, campaigns_table=None):
        eligibility_calls.append({"campaigns_table": campaigns_table})
        return None

    monkeypatch.setattr(_mod, "_check_eligibility", _fake_check)
    monkeypatch.setattr(_mod, "_open_dnd_recalls", lambda s, st: {})
    monkeypatch.setattr(_mod, "discover", lambda s, st: {
        FLEET: [{"vehicleId": "VH-PROBE-002", "vin": "VIN-PROBE-002",
                 "locationId": "loc-0", "fuelType": "BEV", "fweProvisioned": True}]
    })
    monkeypatch.setattr(_mod, "booked_share", lambda s, st, **kw: {})
    monkeypatch.setattr(_mod, "SIZE_SPLIT",
                        {25: {f: (1 if f == FLEET else 0) for f in _mod.DEMO_FLEETS}})

    with mock_aws():
        ddb_resource = boto3.resource("dynamodb", region_name="us-west-2")
        for tbl_name, keys, attrs in [
            (f"cms-{STAGE}-storage-live-plan",
             [{"AttributeName": "planDate", "KeyType": "HASH"},
              {"AttributeName": "sk", "KeyType": "RANGE"}],
             [{"AttributeName": "planDate", "AttributeType": "S"},
              {"AttributeName": "sk", "AttributeType": "S"}]),
            (f"cms-{STAGE}-storage-record-coverage",
             [{"AttributeName": "vehicleId", "KeyType": "HASH"},
              {"AttributeName": "coverageKey", "KeyType": "RANGE"}],
             [{"AttributeName": "vehicleId", "AttributeType": "S"},
              {"AttributeName": "coverageKey", "AttributeType": "S"}]),
            (f"cms-{STAGE}-storage-vehicle-certificates",
             [{"AttributeName": "vehicleId", "KeyType": "HASH"}],
             [{"AttributeName": "vehicleId", "AttributeType": "S"}]),
            # campaigns table EXISTS this time → probe succeeds.
            (f"cms-{STAGE}-campaigns",
             [{"AttributeName": "campaignId", "KeyType": "HASH"}],
             [{"AttributeName": "campaignId", "AttributeType": "S"}]),
        ]:
            t = ddb_resource.create_table(
                TableName=tbl_name, KeySchema=keys,
                AttributeDefinitions=attrs, BillingMode="PAY_PER_REQUEST",
            )
            t.meta.client.get_waiter("table_exists").wait(TableName=tbl_name)

        ddb_resource.Table(f"cms-{STAGE}-storage-vehicle-certificates").put_item(
            Item={"vehicleId": "VH-PROBE-002"}
        )

        monkeypatch.setattr(_mod, "boto3", boto3)
        monkeypatch.setattr(_mod, "_add_vehicle", lambda **kw: None)

        try:
            _mod.run(["--apply", "--stage", STAGE, "--account-id", "123456789012",
                      "--size", "25"])
        except (SystemExit, Exception):
            pass

    assert eligibility_calls, "_check_eligibility was never called."
    for call in eligibility_calls:
        assert call["campaigns_table"] is not None, (
            "When the campaigns-table probe succeeds, _check_eligibility must receive "
            "a non-None campaigns_table (A3 runs). "
            "Positive control: fail-open ≠ always-skip-A3."
        )


def test_campaigns_table_always_passed_to_check(monkeypatch):
    """campaigns_table is always passed to _check_eligibility (never None).

    Changed in lane L cycle 2: probe failure set campaigns_table=None (fail-open) →
    campaigns_table is now always the DDB table object (never None when FWE is on).

    Mutation M_alwaysPassed: if campaigns_table were set to None, A3 would be skipped
    → vehicle admitted regardless of campaign state → test fails.
    """
    eligibility_calls: list = []

    def _fake_check(session, stage, vehicle, *, dnd_recalls, campaigns_table=None):
        eligibility_calls.append({"campaigns_table": campaigns_table})
        return None  # admit all for this test's purpose

    monkeypatch.setattr(_mod, "_check_eligibility", _fake_check)
    monkeypatch.setattr(_mod, "_open_dnd_recalls", lambda s, st: {})
    monkeypatch.setattr(_mod, "discover", lambda s, st: {
        FLEET: [{"vehicleId": "VH-PROBE-003", "vin": "VIN-003",
                 "locationId": "loc-0", "fuelType": "BEV",
                 "fweProvisioned": True, "fleetId": FLEET}]
    })
    monkeypatch.setattr(_mod, "booked_share", lambda s, st, **kw: {})
    monkeypatch.setattr(_mod, "SIZE_SPLIT",
                        {25: {f: (1 if f == FLEET else 0) for f in _mod.DEMO_FLEETS}})

    plan_mock = MagicMock()
    plan_mock.query.return_value = {"Items": []}
    plan_mock.meta.client.describe_table.return_value = MagicMock()  # NOT a dict
    ddb_mock = MagicMock()
    ddb_mock.Table.return_value = plan_mock
    session_mock = MagicMock()
    session_mock.resource.return_value = ddb_mock
    boto_mock = MagicMock()
    boto_mock.Session.return_value = session_mock
    boto_mock.client.return_value = MagicMock(
        get_caller_identity=lambda: {"Account": "123456789012"}
    )
    monkeypatch.setattr(_mod, "boto3", boto_mock)
    monkeypatch.setattr(_mod, "_add_vehicle", lambda **kw: None)

    try:
        _mod.run(["--stage", STAGE, "--account-id", "123456789012", "--size", "25"])
    except (SystemExit, Exception):
        pass

    assert eligibility_calls, "_check_eligibility must be called."
    for call in eligibility_calls:
        assert call["campaigns_table"] is not None, (
            "campaigns_table must always be the DDB table object (never None). "
            "Changed in lane L cycle 2: probe-based None → always the actual table. "
            "M_alwaysPassed: if campaigns_table were None, A3 would be skipped."
        )


# ── M15c / M15d: certificate-table read error is fail-closed (raise, not has-cert) ──

class TestCertReadErrorFailClosed:
    """M15c / M15d: a certificate-table read error must raise (A4 pattern).

    M15c mutation: cert read error → treat as has-cert (True) → new car admitted
                   with fwe mode → test catches it because a car without cert is
                   admitted while it should be refused.
    M15d mutation: cert read error → raise (this is the correct behavior) → pinned
                   by this test, so both directions are tested.

    The correct A4 behavior: raise → the caller's try/except keeps existing cars
    and refuses new ones (_had_error=True).
    """

    def _make_tables(self, ddb, with_campaigns=True):
        """Create plan, cert, dtc-history, groundings, snapshot tables.
        Optionally create the campaigns table (for A3 to run)."""
        plan = ddb.create_table(
            TableName=f"cms-{STAGE}-storage-live-plan",
            KeySchema=[{"AttributeName": "planDate", "KeyType": "HASH"},
                       {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "planDate", "AttributeType": "S"},
                                   {"AttributeName": "sk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        cert = ddb.create_table(
            TableName=f"cms-{STAGE}-storage-vehicle-certificates",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName=f"cms-{STAGE}-storage-dtc-history",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                       {"AttributeName": "timestamp", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"},
                                   {"AttributeName": "timestamp", "AttributeType": "N"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName=f"cms-{STAGE}-storage-vehicle-groundings",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                       {"AttributeName": "actionId", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "actionId", "AttributeType": "S"},
                {"AttributeName": "openFleetId", "AttributeType": "S"},
                {"AttributeName": "groundedAt", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "open-groundings-index",
                "KeySchema": [{"AttributeName": "openFleetId", "KeyType": "HASH"},
                               {"AttributeName": "groundedAt", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName=f"cms-{STAGE}-storage-vehicle-snapshot",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # A2a reads the stored faultState (issue 2026-10-30-uds-dtc-path, F2).
        ddb.create_table(
            TableName=f"cms-{STAGE}-storage-vehicles",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        if with_campaigns:
            ddb.create_table(
                TableName=f"cms-{STAGE}-campaigns",
                KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
                AttributeDefinitions=[
                    {"AttributeName": "campaignId", "AttributeType": "S"},
                    {"AttributeName": "targetArn", "AttributeType": "S"},
                ],
                GlobalSecondaryIndexes=[{
                    "IndexName": "targetArn-index",
                    "KeySchema": [{"AttributeName": "targetArn", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }],
                BillingMode="PAY_PER_REQUEST",
            )
        return plan, cert

    def test_m15c_cert_read_error_raises_not_has_cert(self, monkeypatch):
        """M15c: cert read error must RAISE (not treat as has-cert).

        A car that would get fweProvisioned=False but whose cert table read fails
        must cause _check_eligibility to raise.  If it treated the error as
        has-cert=True (M15c mutation), the car would be admitted as fwe when it
        might have no cert — undermining A3.

        Test: make the cert table UnreadableTable (raises on get_item), then call
        _check_eligibility. Asserts that RuntimeError is raised.
        """
        from simulation.live_tier import planner as _planner
        monkeypatch.setattr(_planner, "FWE_LIVE_DRIVES_ENABLED", True)

        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            plan, cert = self._make_tables(ddb, with_campaigns=True)
            for t in (plan, cert): t.meta.client.get_waiter("table_exists").wait(TableName=t.name)

            # Add a RUNNING 'all' campaign and a snapshot with odometer
            # so A3 runs past campaign check and reaches the cert check.
            ddb.Table(f"cms-{STAGE}-campaigns").put_item(Item={
                "campaignId": "camp-all-m15",
                "targetArn": "all",
                "status": "RUNNING",
                "signalsToCollect": [{"name": "VehicleSpeed"}],
            })
            from decimal import Decimal as _Decimal  # noqa: PLC0415
            ddb.Table(f"cms-{STAGE}-storage-vehicle-snapshot").put_item(Item={
                "vehicleId": "VH-M15C-001",
                "odometer": {"value": _Decimal("37000"), "asOf": "2026-10-01", "basis": "t"},
            })

            session = boto3.session.Session(region_name="us-west-2")
            camp_tbl = ddb.Table(f"cms-{STAGE}-campaigns")

            # Patch the cert table to raise on get_item (simulates AccessDenied/throttle)
            class _UnreadableCertTable:
                def get_item(self, **_kw):
                    raise RuntimeError("simulated cert table read error (M15c/d test)")

            # Inject the unreadable cert table by patching the Table constructor
            original_table = ddb.Table

            def _patched_table(name):
                if "vehicle-certificates" in name:
                    return _UnreadableCertTable()
                return original_table(name)

            monkeypatch.setattr(ddb, "Table", _patched_table)
            # Patch session.resource to return our modified ddb
            monkeypatch.setattr(session, "resource", lambda _svc, **_kw: ddb)

            vehicle = {"vehicleId": "VH-M15C-001", "vin": "VIN-M15C-001",
                       "fleetId": FLEET, "fweProvisioned": False}
            with pytest.raises(RuntimeError, match="certificate table unreadable"):
                _mod._check_eligibility(session, STAGE, vehicle,
                                        dnd_recalls={}, campaigns_table=camp_tbl)

    def test_m15d_cert_read_error_raises_not_silent(self, monkeypatch):
        """M15d pins the raise direction: cert read error → RuntimeError raised.

        Companion to M15c: together they pin BOTH directions of the two-way
        ambiguity. M15c tests that has-cert=True is wrong; this test confirms
        the raise is what actually happens (preventing a silent has-cert=False
        that would return "no certificate" rather than raising for A4).

        Test: same setup as M15c. Asserts RuntimeError raised with the expected
        message.  Any silent path (return reason-string or return None) would
        fail this test, so the A4 raise-and-keep behavior is fully pinned.
        """
        from simulation.live_tier import planner as _planner
        monkeypatch.setattr(_planner, "FWE_LIVE_DRIVES_ENABLED", True)

        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            plan, cert = self._make_tables(ddb, with_campaigns=True)
            for t in (plan, cert): t.meta.client.get_waiter("table_exists").wait(TableName=t.name)

            ddb.Table(f"cms-{STAGE}-campaigns").put_item(Item={
                "campaignId": "camp-all-m15d",
                "targetArn": "all",
                "status": "RUNNING",
                "signalsToCollect": [{"name": "VehicleSpeed"}],
            })
            from decimal import Decimal as _D  # noqa: PLC0415
            ddb.Table(f"cms-{STAGE}-storage-vehicle-snapshot").put_item(Item={
                "vehicleId": "VH-M15D-001",
                "odometer": {"value": _D("37000"), "asOf": "2026-10-01", "basis": "t"},
            })

            session = boto3.session.Session(region_name="us-west-2")
            camp_tbl = ddb.Table(f"cms-{STAGE}-campaigns")

            class _UnreadableCertTable:
                def get_item(self, **_kw):
                    raise RuntimeError("table inaccessible")

            original_table = ddb.Table

            def _patched_table(name):
                if "vehicle-certificates" in name:
                    return _UnreadableCertTable()
                return original_table(name)

            monkeypatch.setattr(ddb, "Table", _patched_table)
            monkeypatch.setattr(session, "resource", lambda _svc, **_kw: ddb)

            vehicle = {"vehicleId": "VH-M15D-001", "vin": "VIN-M15D-001",
                       "fleetId": FLEET, "fweProvisioned": False}

            # Must raise — not return a reason string, not return None
            raised = False
            try:
                result = _mod._check_eligibility(session, STAGE, vehicle,
                                                  dnd_recalls={}, campaigns_table=camp_tbl)
                assert False, (
                    f"M15d: _check_eligibility must raise on cert read error, "
                    f"not return {result!r}. "
                    "A silent return (None or reason string) means A4 is not applied."
                )
            except RuntimeError as exc:
                raised = True
                assert "certificate table unreadable" in str(exc), (
                    f"M15d: raise must mention 'certificate table unreadable', got {exc!r}"
                )
            assert raised, "M15d: RuntimeError must be raised"
