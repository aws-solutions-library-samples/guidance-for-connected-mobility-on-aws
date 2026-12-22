# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""F2.2 + F3.2 fix — C7, W11 (roster side), A4 caller, and 1.6 suggestion.

Review Cycle 2 changes (F2.2)
------------------------------
C7 harness fixed:
  - Original tests called _add_vehicle(mode='fwe') directly, bypassing the per-car
    mode decision at live_tier_roster.py:912 ('fwe' if fweProvisioned and fwe_count
    < FWE_CAP else 'mqtt_direct').  A mutant that leaves :912 as-is while adding
    ROSTER_DRIVE_MODE='fwe' survived both existing tests.
  - Fixed by running the roster's real main add loop (via run()) with three cars;
    the loop computes mode from fweProvisioned at :912 before calling _add_vehicle.
  - rc=_mod (roster module) → rc=_lib.record_coverage (has read_intervals).

Campaigns table fixed:
  - Old: cms-{stage}-storage-fleetwise-campaigns, status range key on
    targetArn-index, ARN-shaped targetArn values.
  - Fixed: cms-{stage}-campaigns, no range key on targetArn-index,
    real targetArn format (vehicle:<vin>, fleet:<fleet_id>, all).

Campaign-check failure (A4 pattern):
  - Old: _check_eligibility returned None (fail-open) on throttle -- admitted a new
    car unverified, against A4.
  - Fixed: _check_eligibility must RAISE on campaign-table errors so the main loop's
    A4 handler keeps an existing car but refuses a new one.

Import path for covers_vin in the roster
-----------------------------------------
live_tier_roster.py inserts _HANDLER_DIR (handlers/main_api/) at sys.path[0] at
module import time.  When task 5.3 creates handlers/main_api/_lib/campaign_coverage.py
the roster's 'from _lib.campaign_coverage import covers_vin' resolves there.
If task 5.3 places it at deployment/scripts/_lib/campaign_coverage.py instead, the
existing deployment/scripts/_lib/__init__.py makes it importable as a fallback.

Three-car scenario (run() path)
---------------------------------
  car A -- FWE-provisioned (pre-existing cert, fweProvisioned=True):
           mode at :912 = 'fwe'; task 5.3 writes it with mode='fwe'.
  car B -- roster-minted MQTT (existing roster row, mintedByRoster=True,
           fweProvisioned=False): already on roster -> kept; no new write.
  car C -- no certificate (fweProvisioned=False):
           current code: no A3 check -> admitted with mode='mqtt_direct' (xfail).
           task 5.3: A3 check rejects it because no campaign covers it.

Review Cycle 3 changes (F3.2)
------------------------------
C7 four-car scenario:
  - Added fourth car (D): roster-minted certificate, new to the roster, fweProvisioned=False
    in discover().  Post-5.3 the mode decision must give D 'fwe' because it has a certificate;
    current code uses fweProvisioned=False at :912 → 'mqtt_direct'.  This is the surviving
    mutant from Cycle 3 ("refuses no-cert cars but leaves :912 as is").
  - Added RUNNING fleet campaign covering cars A, B and D (same fleet, _FLEET_ID).
  - Stubbed Secrets Manager (created moto secret for car C) so car C's provisioning
    completes without crashing.  Car C is still admitted in the current code (xfail), and
    will be refused by A3 (no certificate) after 5.3.
  - SIZE_SPLIT raised to 4: car B (existing) is always processed and kept regardless of
    whether C takes a slot in the current code.  Loop order is [A, D, C, B] (by rank_key).
  - roster_tables fixture now includes _make_eligibility_tables (dtc-history and groundings)
    so _check_eligibility's A2a/A2b queries don't raise ResourceNotFoundException.
  - W11 test extended with VIN and 'all' campaign targets (previously only fleet).
  - _ThrottledTable updated to raise ClientError on all DynamoDB operations (not just query),
    so a scan/get_item-based implementation gets ClientError, not AttributeError.
  - New passing test test_a4_caller_keeps_existing_refuses_new: patches _check_eligibility to
    raise for both an existing car and a new car; asserts the loop keeps the existing car
    (A4 fail-safe) and refuses the new car.

Run::

    cd ~/cms-wt-vehicle-data
    python -m pytest deployment/scripts/tests/test_roster_add_path_fwe.py -q
    # -> 3 xfailed, 1 passed

    python -m pytest deployment/scripts/tests/test_roster_add_path_fwe.py -q \\
        --runxfail
    # -> 3 FAILED (each on the named new behaviour), 1 passed
"""
from __future__ import annotations

import os
import sys
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import boto3
import pytest
from boto3.dynamodb.conditions import Key as _K
from moto import mock_aws

# ── path setup ────────────────────────────────────────────────────────────────
_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPTS, "..", ".."))
_SERVICES_ROOT = os.path.join(_REPO_ROOT, "services")
for _p in (_REPO_ROOT, _SERVICES_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import live_tier_roster as _mod  # noqa: E402
from simulation.live_tier import planner as _planner   # noqa: E402

_STAGE = "staging"
_ADD_DATE = "2026-10-22"
_FLEET_ID = "demo-field-service"
# Account ID returned by moto STS get_caller_identity() with AKID "testing".
_ACCT = "123456789012"


# ── Credential isolation ───────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("DEPLOYMENT_STAGE", _STAGE)


# ── moto table builders (real key schemas) ────────────────────────────────────

def _make_plan_table(ddb: Any) -> Any:
    return ddb.create_table(
        TableName=f"cms-{_STAGE}-storage-live-plan",
        KeySchema=[
            {"AttributeName": "planDate", "KeyType": "HASH"},
            {"AttributeName": "sk",       "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "planDate", "AttributeType": "S"},
            {"AttributeName": "sk",       "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _make_rec_table(ddb: Any) -> Any:
    return ddb.create_table(
        TableName=f"cms-{_STAGE}-storage-record-coverage",
        KeySchema=[
            {"AttributeName": "vehicleId",   "KeyType": "HASH"},
            {"AttributeName": "coverageKey", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId",   "AttributeType": "S"},
            {"AttributeName": "coverageKey", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _make_cert_table(ddb: Any) -> Any:
    return ddb.create_table(
        TableName=f"cms-{_STAGE}-storage-vehicle-certificates",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _make_campaigns_table(ddb: Any) -> Any:
    """FleetWise campaigns table with correct real schema.

    Real schema from data_processing_stack.py lines 141-166:
      PK  campaignId (HASH STRING)
      GSI status-index:    PK status (HASH, no range key)
      GSI targetArn-index: PK targetArn (HASH, no range key)

    Real targetArn format (simulation_lambda.py:2405-2421 and
    main_api/tests/test_campaign_coverage.py):
      'vehicle:<vin>'   'fleet:<fleet_id>'   'all'
    NOT ARN-shaped values; no status range key on targetArn-index.

    Cycle 2 fix: old table was named cms-{stage}-storage-fleetwise-campaigns
    and used a status RANGE key on targetArn-index -- both invented.
    """
    return ddb.create_table(
        TableName=f"cms-{_STAGE}-campaigns",
        KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "campaignId", "AttributeType": "S"},
            {"AttributeName": "status",     "AttributeType": "S"},
            {"AttributeName": "targetArn",  "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "status-index",
                "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "targetArn-index",
                "KeySchema": [{"AttributeName": "targetArn", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _make_eligibility_tables(ddb: Any) -> None:
    """DTC-history, groundings, and vehicle-snapshot tables needed by _check_eligibility."""
    ddb.create_table(
        TableName=f"cms-{_STAGE}-storage-dtc-history",
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "timestamp",  "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp",  "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=f"cms-{_STAGE}-storage-vehicle-groundings",
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "actionId",  "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId",   "AttributeType": "S"},
            {"AttributeName": "actionId",    "AttributeType": "S"},
            {"AttributeName": "openFleetId", "AttributeType": "S"},
            {"AttributeName": "groundedAt",  "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "open-groundings-index",
            "KeySchema": [
                {"AttributeName": "openFleetId", "KeyType": "HASH"},
                {"AttributeName": "groundedAt",  "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    # A5: vehicle-snapshot table needed by _check_eligibility (no-odometer guard).
    # Tests that need snapshot items should write them directly to this table.
    ddb.create_table(
        TableName=f"cms-{_STAGE}-storage-vehicle-snapshot",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    # A2a reads the stored faultState (issue 2026-10-30-uds-dtc-path, F2).
    ddb.create_table(
        TableName=f"cms-{_STAGE}-storage-vehicles",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture()
def roster_tables():
    """plan + rec + cert + campaigns + eligibility tables under moto mock_aws.

    F3.2: _make_eligibility_tables (dtc-history and groundings) added so
    _check_eligibility's A2a/A2b queries don't raise ResourceNotFoundException
    when W11 and A4 caller tests invoke _check_eligibility directly or via run().
    """
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        plan  = _make_plan_table(ddb)
        rec   = _make_rec_table(ddb)
        cert  = _make_cert_table(ddb)
        camp  = _make_campaigns_table(ddb)
        _make_eligibility_tables(ddb)
        for tbl in (plan, rec, cert, camp):
            tbl.meta.client.get_waiter("table_exists").wait(TableName=tbl.name)
        yield plan, rec, cert, camp


# ═══════════════════════════════════════════════════════════════════════════════
# C7 -- three-car add-loop test via run()
# ═══════════════════════════════════════════════════════════════════════════════

def test_add_loop_four_car_scenario(monkeypatch):
    """C7: the real add loop (run() path, :912 mode decision) handles four cars correctly.

    Four cars, loop order [A, D, C, B] (by rank_key: fwe_not=False first, then SHA digest):
      A  FWE-provisioned (pre-existing cert, fweProvisioned=True)
         -> written with mode='fwe' (from :912 'fwe' if fweProvisioned).
      D  Roster-minted cert, NEW to the roster (fweProvisioned=False in discover(),
         because discover() sees mintedByRoster=True on an existing plan row for D, or
         equivalently: the test passes fweProvisioned=False directly in the discover mock).
         Post-5.3: mode='fwe' (has a certificate, even if roster-minted).
         Current code: mode='mqtt_direct' (:912 uses fweProvisioned) → XFAIL TRIGGER 2.
      C  No certificate (fweProvisioned=False, no cert row)
         Post-5.3: refused before provisioning (A3 cert check).
         Current code: no A3 check → admitted with mode='mqtt_direct' → XFAIL TRIGGER 1
                       (assert not rows_c fails first, since C ranks before B).
      B  Roster-minted MQTT (existing roster row, mintedByRoster=True, fweProvisioned=False)
         -> KEPT (existing_roster path, no new write).
         SIZE_SPLIT=4 ensures B is processed as existing regardless of C's fate.

    Why SIZE_SPLIT=4
    ----------------
    With 4 slots and discover() returning [A, D, C, B] (rank order), B is encountered
    after C regardless of whether C takes a slot.  For existing cars, the loop always
    appends to kept immediately (after eligibility check), so B occupies slot 4.
    With SIZE_SPLIT=3, C (rank 3) took the last slot before B (rank 4) was seen,
    sending B to the removal path and making 'assert rows_b' unreliable.

    Surviving mutant (Cycle 3)
    ---------------------------
    A mutant that: refuses no-cert cars (passes assert not rows_c) + leaves :912 as is
    (fweProvisioned check) → car D gets mode='mqtt_direct' → 'assert rows_d[0]["mode"] == "fwe"'
    FAILS.  This is the mutation the Cycle 2 three-car test could NOT catch (car B was the
    roster-minted car, already existing, never taking the :912 path for a NEW car).

    Mutations caught
    ----------------
    M_mqtt (surviving mutant): :912 unchanged, refuses no-cert → D mode='mqtt_direct' →
                                rows_d[0]["mode"]=='fwe' assertion fails.
    M_addC:  no A3 cert check → car C admitted → rows_c non-empty → fails (CURRENT TRIGGER).
    M_removeB: B removal not suppressed → rows_b empty → fails.
    """
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        plan_t = _make_plan_table(ddb)
        rec_t  = _make_rec_table(ddb)
        cert_t = _make_cert_table(ddb)
        camp_t = _make_campaigns_table(ddb)
        _make_eligibility_tables(ddb)
        ddb.create_table(  # EV closing-session path
            TableName=f"cms-{_STAGE}-storage-charging-sessions",
            KeySchema=[
                {"AttributeName": "vehicleId",        "KeyType": "HASH"},
                {"AttributeName": "sessionStartTime", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId",        "AttributeType": "S"},
                {"AttributeName": "sessionStartTime", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # -- RUNNING fleet campaign covering all cars in _FLEET_ID (A, B, D share fleet).
        # Required by post-5.3 A3 check; ignored by current code.
        # signalsToCollect needed per W5 review finding (empty-signal campaigns fail).
        camp_t.put_item(Item={
            "campaignId": "camp-field-001",
            "targetArn":  f"fleet:{_FLEET_ID}",
            "status":     "RUNNING",
            "signalsToCollect": [{"name": "Vehicle.Powertrain.TractionBattery.StateOfCharge.Current"}],
        })

        # -- Car A: FWE-provisioned (pre-existing cert -> fweProvisioned=True)
        _VID_A = "MRDAZ01S0RCA001"
        cert_t.put_item(Item={
            "vehicleId":      _VID_A,
            "certificateId":  "cid-pre-A",
            "certificateArn": f"arn:aws:iot:us-west-2:{_ACCT}:cert/preA",
            "createdAt":      "2026-09-01T00:00:00",
        })

        # -- Car B: roster-minted cert, already on roster with mode='mqtt_direct'
        _VID_B = "MRDAZ01S0RCB001"
        cert_t.put_item(Item={
            "vehicleId":      _VID_B,
            "certificateId":  "cid-minted-B",
            "certificateArn": f"arn:aws:iot:us-west-2:{_ACCT}:cert/mintedB",
            "createdAt":      "2026-09-15T00:00:00",
        })
        plan_t.put_item(Item={
            "planDate": "roster", "sk": _VID_B,
            "vehicleId": _VID_B, "vin": _VID_B,
            "fleetId": _FLEET_ID, "mode": "mqtt_direct", "rank": 2,
            "mintedByRoster": True, "mintedCertificateId": "cid-minted-B",
            "addedAt": "2026-09-15",
            "batteryCapacityKwh": Decimal("65"),
            "locationId": f"loc-{_FLEET_ID}", "fuelType": "electric",
            "state": "live",
        })
        rec_t.put_item(Item={
            "vehicleId": _VID_B, "coverageKey": "live#2026-09-15",
            "fromDate": "2026-09-15", "source": "live",
            "writer": "live_tier_roster", "writerVersion": "1.0",
            "updatedAt": "2026-09-15T00:00:00Z",
        })

        # -- Car C: no certificate (fweProvisioned=False)
        _VID_C = "MRDAZ01S0RCC001"
        # (deliberately no cert_t row for car C)
        # Stub Secrets Manager: create the secret so sm.tag_resource(C) succeeds in the
        # current (pre-5.3) code, allowing the loop to complete without crashing.
        # Post-5.3: C is refused by A3 before _add_vehicle is called; SM never touched.
        boto3.client("secretsmanager", region_name="us-west-2").create_secret(
            Name=f"cms/{_STAGE}/vehicle-cert/{_VID_C}",
            SecretString="{}",
        )

        # -- Car D: roster-minted cert, NEW to the roster.
        # fweProvisioned=False in discover() — the real-world case where discover()
        # sees a prior roster row with mintedByRoster=True (or is passed explicitly).
        # Post-5.3: mode='fwe' (has a cert regardless of who minted it).
        # Current code: mode='mqtt_direct' (:912 checks fweProvisioned=False) → XFAIL TRIGGER 2.
        _VID_D = "MRDAZ01S0RCD001"
        cert_t.put_item(Item={
            "vehicleId":      _VID_D,
            "certificateId":  "cid-minted-D",
            "certificateArn": f"arn:aws:iot:us-west-2:{_ACCT}:cert/mintedD",
            "createdAt":      "2026-09-20T00:00:00",
        })
        # (no plan_t row for D — it is new to the roster this run)

        # -- A5: snapshot rows for cert-carrying cars (A, B, D).
        # VID_C has no cert -> refused by A3 before A5 runs.
        snap_tbl = ddb.Table(f"cms-{_STAGE}-storage-vehicle-snapshot")
        for _vid_snap in (_VID_A, _VID_B, _VID_D):
            from decimal import Decimal as _Decimal  # noqa: PLC0415
            snap_tbl.put_item(Item={
                "vehicleId": _vid_snap,
                "odometer": {"value": _Decimal("37000"), "asOf": "2026-10-01", "basis": "telematics"},
            })

        # discover() returns our four cars for _FLEET_ID.
        # rank_key sorts by (fwe_not, share, digest); with fwe_not:
        #   A fweProvisioned=True  -> fwe_not=False -> ranked 1st
        #   D fweProvisioned=False -> fwe_not=True  -> digest 34d37b8b... -> ranked 2nd
        #   C fweProvisioned=False -> fwe_not=True  -> digest 954e02f7... -> ranked 3rd
        #   B fweProvisioned=False -> fwe_not=True  -> digest d45a9062... -> ranked 4th
        # Loop order: A, D, C, B.
        monkeypatch.setattr(
            _mod, "discover",
            lambda s, st: {_FLEET_ID: [
                {"vehicleId": _VID_A, "vin": _VID_A, "fleetId": _FLEET_ID,
                 "locationId": f"loc-{_FLEET_ID}", "fuelType": "electric",
                 "batteryCapacityKwh": 65.0, "fweProvisioned": True},
                {"vehicleId": _VID_B, "vin": _VID_B, "fleetId": _FLEET_ID,
                 "locationId": f"loc-{_FLEET_ID}", "fuelType": "electric",
                 "batteryCapacityKwh": 65.0, "fweProvisioned": False},
                {"vehicleId": _VID_C, "vin": _VID_C, "fleetId": _FLEET_ID,
                 "locationId": f"loc-{_FLEET_ID}", "fuelType": "electric",
                 "batteryCapacityKwh": 65.0, "fweProvisioned": False},
                {"vehicleId": _VID_D, "vin": _VID_D, "fleetId": _FLEET_ID,
                 "locationId": f"loc-{_FLEET_ID}", "fuelType": "electric",
                 "batteryCapacityKwh": 65.0, "fweProvisioned": False},
            ]},
        )
        monkeypatch.setattr(_mod, "_open_dnd_recalls", lambda s, st: {})
        monkeypatch.setattr(_mod, "RENTAL_IN_STEP1", False)
        # SIZE_SPLIT=4 for _FLEET_ID: A(slot1) D(slot2) C(slot3, current) B(slot4, existing).
        # post-5.3: C refused, B at slot3, fleet short at 3/4 (ok; short printed, no error).
        monkeypatch.setattr(
            _mod, "SIZE_SPLIT",
            {25: {_FLEET_ID: 4, "demo-rental-carshare": 0,
                  "demo-lastmile-delivery": 0, "demo-city-public": 0}},
        )
        monkeypatch.setattr(_planner, "FWE_LIVE_DRIVES_ENABLED", True)

        # provision_for_operator: called only for car C (no cert, mode='mqtt_direct').
        # Car A uses mode='fwe' path (no provision call).
        # Car D has cert_id='cid-minted-D' → cert_id is not None → no provision call.
        import vehicle_cert_provision as vcp
        monkeypatch.setattr(
            vcp, "provision_for_operator",
            lambda s, **kw: {
                "vehicleId": kw["vehicle_id"],
                "hasCertificate": True,
                "certificateId": f"cid-new-{kw['vehicle_id']}",
                "modelManifestAssigned": None,
            },
        )

        # Patch _mod.boto3: STS returns _ACCT; DDB uses the real moto session.
        session = boto3.session.Session(region_name="us-west-2")
        sts_mock = MagicMock()
        sts_mock.get_caller_identity.return_value = {"Account": _ACCT}
        fake_boto3 = MagicMock()
        fake_boto3.Session.return_value = session
        fake_boto3.client.return_value = sts_mock
        monkeypatch.setattr(_mod, "boto3", fake_boto3)

        try:
            _mod.run(["--apply", "--account-id", _ACCT,
                      "--stage", _STAGE, "--date", _ADD_DATE])
        except SystemExit:
            pass

        # -- Assertions on the plan table --

        # Car A: must appear with mode='fwe'.
        rows_a = plan_t.query(
            KeyConditionExpression=_K("planDate").eq("roster") & _K("sk").eq(_VID_A),
        )["Items"]
        assert rows_a, (
            f"Car A ({_VID_A}) FWE-provisioned must be added to the roster."
        )
        assert rows_a[0].get("mode") == "fwe", (
            f"Car A mode={rows_a[0].get('mode')!r}; expected 'fwe'. "
            "M_mqtt: if :912 gives mode='mqtt_direct' for a FWE car → fails."
        )

        # Car C (no cert): must NOT be in the plan table.
        # XFAIL TRIGGER 1: current code (no A3 cert check) admits C with mode='mqtt_direct'.
        rows_c = plan_t.query(
            KeyConditionExpression=_K("planDate").eq("roster") & _K("sk").eq(_VID_C),
        )["Items"]
        assert not rows_c, (
            f"Car C ({_VID_C}) (no certificate) must NOT be on the roster. "
            "A3 check must refuse a car with no certificate before provisioning. "
            f"M_addC (current xfail trigger): A3 absent → C admitted → rows_c non-empty. "
            f"Found: {rows_c}"
        )

        # Car D (roster-minted cert, new to roster): must appear with mode='fwe'.
        # XFAIL TRIGGER 2 (surviving mutant from Cycle 3): a mutant that refuses no-cert
        # cars (passes assert not rows_c above) but leaves :912 as is
        # ('fwe' if fweProvisioned else 'mqtt_direct') writes D as 'mqtt_direct' because
        # D has fweProvisioned=False.  This assertion catches that mutant.
        rows_d = plan_t.query(
            KeyConditionExpression=_K("planDate").eq("roster") & _K("sk").eq(_VID_D),
        )["Items"]
        assert rows_d, (
            f"Car D ({_VID_D}) roster-minted cert (new to roster) must be added. "
            "D8: roster-minted certificates stay for FleetWise."
        )
        assert rows_d[0].get("mode") == "fwe", (
            f"Car D mode={rows_d[0].get('mode')!r}; expected 'fwe'. "
            "D has a certificate (even though roster-minted, fweProvisioned=False); "
            "post-5.3 the mode decision must detect the cert and write 'fwe'. "
            "M_mqtt (surviving mutant): ':912 fweProvisioned-only check' → 'mqtt_direct' → fails."
        )

        # Car B: must still be present with state='live' (existing car kept).
        # SIZE_SPLIT=4 ensures B always gets processed as an existing car (slot 4).
        rows_b = plan_t.query(
            KeyConditionExpression=_K("planDate").eq("roster") & _K("sk").eq(_VID_B),
        )["Items"]
        assert rows_b, (
            f"Car B ({_VID_B}) roster-minted must be KEPT on the roster. "
            "M_removeB: if B is removed → rows_b empty → fails."
        )
        assert rows_b[0].get("state") == "live", (
            f"Car B state={rows_b[0].get('state')!r}; expected 'live'. "
            "Existing cars are kept without state change."
        )


# ═══════════════════════════════════════════════════════════════════════════════
# W11 -- campaign check uses shared VIN/fleet/all coverage rule
# ═══════════════════════════════════════════════════════════════════════════════

def test_campaign_check_uses_vin_fleet_and_all(roster_tables, monkeypatch):
    """W11 (F3.2): _check_eligibility's A3 check queries VIN, fleet, AND 'all' targets.

    F3.2 adds:
      - VIN target: vehicle:<vin> covers a specific car.
      - 'all' target: covers any car regardless of fleet.
      - roster_tables now includes _make_eligibility_tables so A2a/A2b don't raise
        ResourceNotFoundException when _check_eligibility is called directly.

    Real targetArn format (simulation_lambda.py:2405-2421):
      'vehicle:<vin>'   'fleet:<fleet_id>'   'all'
    NOT ARN-shaped values ('arn:aws:iotfleetwise:...' was invented).

    Real GSI: targetArn-index has only a HASH key (targetArn), no RANGE key.

    Mutations caught
    ----------------
    M_vinOnly:  A3 checks only 'vehicle:<vin>' -> fleet and 'all' campaigns invisible ->
                fleet-covered and all-covered cars appear ineligible -> assertions fail.
    M_fleetOnly: A3 checks only 'fleet:<id>' -> VIN and 'all' campaigns invisible ->
                 VIN-covered and all-covered cars appear ineligible -> assertions fail.
    M_noCheck:  A3 absent -> reason==None for no-campaign car -> fails.
    """
    monkeypatch.setattr(_planner, "FWE_LIVE_DRIVES_ENABLED", True)

    plan_t, rec_t, cert_t, camp_t = roster_tables
    session = boto3.session.Session(region_name="us-west-2")

    # Fleet campaign (targetArn = 'fleet:<fleet_id>').
    camp_t.put_item(Item={
        "campaignId": "camp-fleet-001",
        "targetArn":  f"fleet:{_FLEET_ID}",
        "status":     "RUNNING",
        "signalsToCollect": [{"name": "Vehicle.Powertrain.TractionBattery.StateOfCharge.Current"}],
    })
    # VIN campaign (targetArn = 'vehicle:<vin>').
    _VID_VIN_COVERED = "MRDAZ01S0RCVINC1"
    camp_t.put_item(Item={
        "campaignId": "camp-vin-001",
        "targetArn":  f"vehicle:{_VID_VIN_COVERED}",
        "status":     "RUNNING",
        "signalsToCollect": [{"name": "Vehicle.Powertrain.TractionBattery.StateOfCharge.Current"}],
    })
    # 'all' campaign (targetArn = 'all').
    camp_t.put_item(Item={
        "campaignId": "camp-all-001",
        "targetArn":  "all",
        "status":     "RUNNING",
        "signalsToCollect": [{"name": "Vehicle.Powertrain.TractionBattery.StateOfCharge.Current"}],
    })

    check_fn = getattr(_mod, "_check_eligibility", None)
    assert check_fn is not None, "live_tier_roster._check_eligibility must exist."

    # A5: add snapshot rows for all fweProvisioned cars used in this test.
    snap_tbl = boto3.resource("dynamodb", region_name="us-west-2").Table(
        f"cms-{_STAGE}-storage-vehicle-snapshot"
    )
    from decimal import Decimal as _Decimal  # noqa: PLC0415
    for _snap_vid in ("MRDAZ01S0RCCAMP1", _VID_VIN_COVERED, "MRDAZ01S0RCALLC1", "MRDAZ01S0RCNOCAMP"):
        snap_tbl.put_item(Item={
            "vehicleId": _snap_vid,
            "odometer": {"value": _Decimal("37000"), "asOf": "2026-10-01", "basis": "telematics"},
        })

    # ── fleet target ──────────────────────────────────────────────────────────
    # Car whose fleet has a RUNNING campaign -> eligible (reason == None).
    # AttributeError / TypeError raised here pre-5.3 because campaigns_table is absent.
    car_fleet = {
        "vehicleId": "MRDAZ01S0RCCAMP1", "vin": "MRDAZ01S0RCCAMP1",
        "fleetId": _FLEET_ID, "fweProvisioned": True,
    }
    reason_fleet = check_fn(
        session, _STAGE, car_fleet,
        dnd_recalls={},
        campaigns_table=camp_t,
    )
    assert reason_fleet is None, (
        f"_check_eligibility must return None for a car whose fleet has a RUNNING "
        f"campaign (targetArn='fleet:{_FLEET_ID}'). "
        "M_vinOnly / M_allOnly: if fleet target ignored → reason!=None → fails. "
        f"Got: {reason_fleet!r}"
    )

    # ── VIN target ────────────────────────────────────────────────────────────
    # Car covered by a VIN-specific campaign (different fleet, no fleet campaign).
    car_vin = {
        "vehicleId": _VID_VIN_COVERED, "vin": _VID_VIN_COVERED,
        "fleetId": "demo-unknown-fleet",  # no fleet campaign
        "fweProvisioned": True,
    }
    reason_vin = check_fn(
        session, _STAGE, car_vin,
        dnd_recalls={},
        campaigns_table=camp_t,
    )
    assert reason_vin is None, (
        f"_check_eligibility must return None for a car covered by a VIN campaign "
        f"(targetArn='vehicle:{_VID_VIN_COVERED}'). "
        "M_fleetOnly: if VIN target ignored → reason!=None → fails. "
        f"Got: {reason_vin!r}"
    )

    # ── 'all' target ─────────────────────────────────────────────────────────
    # Car in an uncampaigned fleet, but the 'all' campaign covers every car.
    car_all = {
        "vehicleId": "MRDAZ01S0RCALLC1", "vin": "MRDAZ01S0RCALLC1",
        "fleetId": "demo-another-fleet",  # no fleet campaign, no VIN campaign
        "fweProvisioned": True,
    }
    reason_all = check_fn(
        session, _STAGE, car_all,
        dnd_recalls={},
        campaigns_table=camp_t,
    )
    assert reason_all is None, (
        "_check_eligibility must return None for a car covered by the 'all' campaign "
        "(targetArn='all'). "
        "M_fleetOnly / M_vinOnly: if 'all' target ignored → reason!=None → fails. "
        f"Got: {reason_all!r}"
    )

    # ── no covering campaign ──────────────────────────────────────────────────
    # Car with no VIN, fleet, or 'all' campaign -> ineligible.
    # Remove the 'all' campaign from the table: it was only added for the car_all
    # case above, but since the table persists across the test's cases, leaving it
    # would make car_no_camp covered too (test design: the 'all' campaign must be
    # absent when testing the "no coverage" path).
    camp_t.delete_item(Key={"campaignId": "camp-all-001"})
    car_no_camp = {
        "vehicleId": "MRDAZ01S0RCNOCAMP", "vin": "MRDAZ01S0RCNOCAMP",
        "fleetId": "demo-uncovered-fleet",
        "fweProvisioned": True,
    }
    reason_no = check_fn(
        session, _STAGE, car_no_camp,
        dnd_recalls={},
        campaigns_table=camp_t,
    )
    assert reason_no is not None, (
        "_check_eligibility must return a reason string when no RUNNING campaign "
        "covers the car (VIN, fleet, or 'all'). "
        "M_noCheck: A3 absent → reason==None → fails."
    )
    assert "campaign" in reason_no.lower(), (
        f"Reason {reason_no!r} should mention 'campaign' for operator clarity."
    )


# ═══════════════════════════════════════════════════════════════════════════════
# 1.6 suggestion -- campaign-check failure uses A4 (raise, not fail-open)
# ═══════════════════════════════════════════════════════════════════════════════

def test_roster_campaign_check_failure_raises_a4(roster_tables, monkeypatch):
    """1.6 suggestion (A4 pattern): _check_eligibility RAISES on campaign-table error.

    Cycle 2 fix -- old test returned None (fail-open) on a throttled read,
    which would admit a new car unverified.  This contradicts A4.

    A4 main-loop pattern (live_tier_roster.py):
        try:
            reason = _check_eligibility(...)
        except Exception:
            # A4: keep EXISTING car; refuse NEW car
            _had_error = True
            continue

    So _check_eligibility must RAISE on campaign-table errors.

    xfail structure
    ---------------
    * Pre-5.3: check_fn raises AttributeError/TypeError (no campaigns_table param)
               -> re-raised inside the try block -> xfail with raises=(AT,TE) ✓
    * Post-5.3 correct: check_fn calls _ThrottledTable.query() -> ClientError
               -> NOT in raises=() -> propagates out of try -> raised_from_campaign=True
               -> assert passes -> test PASSES -> XPASS (developer removes xfail)
    * Post-5.3 M_failOpen: check_fn swallows ClientError, returns None
               -> except never reached -> raised_from_campaign=False
               -> assert fails with AssertionError (not in raises=) -> test FAILS ✓

    Mutations caught
    ----------------
    M_failOpen: exception swallowed, returns None -> raised=False -> fails.
    """
    monkeypatch.setattr(_planner, "FWE_LIVE_DRIVES_ENABLED", True)

    plan_t, rec_t, cert_t, camp_t = roster_tables
    session = boto3.session.Session(region_name="us-west-2")

    check_fn = getattr(_mod, "_check_eligibility", None)
    assert check_fn is not None, "live_tier_roster._check_eligibility must exist."

    car = {
        "vehicleId": "MRDAZ01S0RCTHROTTLE", "vin": "MRDAZ01S0RCTHROTTLE",
        "fleetId": _FLEET_ID, "fweProvisioned": True,
    }

    class _ThrottledTable:
        """Raises ProvisionedThroughputExceededException on every DynamoDB operation.

        F3.2: all DynamoDB methods raise ClientError (not just query).  This prevents
        a scan/get_item-based implementation from getting AttributeError (which
        raises=(AttributeError, TypeError) would silently absorb).
        """
        def _throttle(self, **kwargs):
            from botocore.exceptions import ClientError
            raise ClientError(
                {"Error": {"Code": "ProvisionedThroughputExceededException",
                           "Message": "throttled"}},
                "Query",
            )
        query      = _throttle
        scan       = _throttle
        get_item   = _throttle
        put_item   = _throttle
        update_item = _throttle
        delete_item = _throttle

    raised_from_campaign = False
    try:
        check_fn(
            session, _STAGE, car,
            dnd_recalls={},
            campaigns_table=_ThrottledTable(),   # NEW: task 5.3
        )
    except (AttributeError, TypeError):
        # Pre-5.3: missing campaigns_table param -> re-raise so xfail catches it.
        raise
    except Exception:
        # Post-5.3 correct: ClientError (or similar) propagated from _ThrottledTable.
        raised_from_campaign = True

    # Post-5.3 only. raised_from_campaign=True means check_fn propagated the error (correct).
    # raised_from_campaign=False means check_fn swallowed it and returned None (M_failOpen).
    assert raised_from_campaign, (
        "_check_eligibility must RAISE (not return None) when the campaign table "
        "throws a ClientError.  A4: the caller keeps an existing car and refuses "
        "a new one on any eligibility-check exception. "
        "M_failOpen: if the exception is swallowed and None is returned, "
        "a new unverified car would be admitted."
    )


# ═══════════════════════════════════════════════════════════════════════════════
# F3.2 — A4 caller: loop keeps existing car and refuses new car on error
# ═══════════════════════════════════════════════════════════════════════════════

def test_a4_caller_keeps_existing_refuses_new(roster_tables, monkeypatch):
    """A4 caller (F3.2): on an eligibility-check exception the loop keeps an existing
    car and refuses a new car.  Tests the loop's A4 handler directly by patching
    _check_eligibility to raise, rather than relying on a live throttled campaign table.

    This is a PASSING test that verifies currently-correct loop behaviour.
    The spec's A4 comments in live_tier_roster.py:
      - existing car: ``except Exception: kept.append(vid); continue``
      - new car:      ``except Exception: _had_error=True; if prior is not None: ...; continue``
                      (prior is None for a new car → not added to kept)

    Mutation caught
    ---------------
    M_a4_admit_new:  removing the 'if prior is not None' guard → new car kept too →
                     ``assert not rows_new`` fails.
    M_a4_drop_exist: removing 'kept.append' in the existing-car branch → existing car
                     sent to removal → rows_exist empty → assertion fails.
    """
    monkeypatch.setattr(_planner, "FWE_LIVE_DRIVES_ENABLED", True)

    plan_t, rec_t, cert_t, camp_t = roster_tables

    # ── Set up one existing car (on roster, live) ──────────────────────────────
    _VID_EXIST = "MRDAZ01S0RCE001"
    cert_t.put_item(Item={
        "vehicleId":      _VID_EXIST,
        "certificateId":  "cid-exist-E",
        "certificateArn": f"arn:aws:iot:us-west-2:{_ACCT}:cert/existE",
        "createdAt":      "2026-08-01T00:00:00",
    })
    plan_t.put_item(Item={
        "planDate": "roster", "sk": _VID_EXIST,
        "vehicleId": _VID_EXIST, "vin": _VID_EXIST,
        "fleetId": _FLEET_ID, "mode": "fwe", "rank": 1,
        "mintedByRoster": False,
        "addedAt": "2026-08-01",
        "batteryCapacityKwh": Decimal("65"),
        "locationId": f"loc-{_FLEET_ID}", "fuelType": "electric",
        "state": "live",
    })
    rec_t.put_item(Item={
        "vehicleId": _VID_EXIST, "coverageKey": "live#2026-08-01",
        "fromDate": "2026-08-01", "source": "live",
        "writer": "live_tier_roster", "writerVersion": "1.0",
        "updatedAt": "2026-08-01T00:00:00Z",
    })

    # ── Set up one new car (not on roster, has FWE cert) ──────────────────────
    _VID_NEW = "MRDAZ01S0RCN001"
    cert_t.put_item(Item={
        "vehicleId":      _VID_NEW,
        "certificateId":  "cid-new-N",
        "certificateArn": f"arn:aws:iot:us-west-2:{_ACCT}:cert/newN",
        "createdAt":      "2026-10-01T00:00:00",
    })

    # Patch _check_eligibility to raise for both cars (simulates throttled campaign table).
    # This exercises the A4 exception handler in the loop directly, without needing 5.3's
    # campaign-table integration.
    from botocore.exceptions import ClientError
    _throttle_exc = ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException",
                   "Message": "throttled"}},
        "Query",
    )

    def _raising_check(session, stage, vehicle, *, dnd_recalls, **kwargs):
        raise _throttle_exc

    monkeypatch.setattr(_mod, "_check_eligibility", _raising_check)

    monkeypatch.setattr(
        _mod, "discover",
        lambda s, st: {_FLEET_ID: [
            {"vehicleId": _VID_EXIST, "vin": _VID_EXIST, "fleetId": _FLEET_ID,
             "locationId": f"loc-{_FLEET_ID}", "fuelType": "electric",
             "batteryCapacityKwh": 65.0, "fweProvisioned": True},
            {"vehicleId": _VID_NEW,   "vin": _VID_NEW,   "fleetId": _FLEET_ID,
             "locationId": f"loc-{_FLEET_ID}", "fuelType": "electric",
             "batteryCapacityKwh": 65.0, "fweProvisioned": True},
        ]},
    )
    monkeypatch.setattr(_mod, "_open_dnd_recalls", lambda s, st: {})
    monkeypatch.setattr(_mod, "RENTAL_IN_STEP1", False)
    monkeypatch.setattr(
        _mod, "SIZE_SPLIT",
        {25: {_FLEET_ID: 2, "demo-rental-carshare": 0,
              "demo-lastmile-delivery": 0, "demo-city-public": 0}},
    )

    session = boto3.session.Session(region_name="us-west-2")
    sts_mock = MagicMock()
    sts_mock.get_caller_identity.return_value = {"Account": _ACCT}
    fake_boto3 = MagicMock()
    fake_boto3.Session.return_value = session
    fake_boto3.client.return_value = sts_mock
    monkeypatch.setattr(_mod, "boto3", fake_boto3)

    try:
        _mod.run(["--apply", "--account-id", _ACCT,
                  "--stage", _STAGE, "--date", _ADD_DATE])
    except SystemExit:
        pass  # _had_error=True triggers sys.exit(1); that is expected.

    # A4 existing-car branch: exception → kept.append → existing car's row unchanged.
    rows_exist = plan_t.query(
        KeyConditionExpression=_K("planDate").eq("roster") & _K("sk").eq(_VID_EXIST),
    )["Items"]
    assert rows_exist, (
        f"Existing car ({_VID_EXIST}) must be KEPT when _check_eligibility raises (A4). "
        "M_a4_drop_exist: if 'kept.append' is removed for existing car → sent to "
        "removal → row deleted → assertion fails."
    )
    assert rows_exist[0].get("state") == "live", (
        f"Existing car state={rows_exist[0].get('state')!r}; expected 'live'. "
        "A4 keeps the existing car unchanged."
    )

    # A4 new-car branch: exception → _had_error=True → prior is None → NOT added to kept.
    rows_new = plan_t.query(
        KeyConditionExpression=_K("planDate").eq("roster") & _K("sk").eq(_VID_NEW),
    )["Items"]
    assert not rows_new, (
        f"New car ({_VID_NEW}) must NOT be admitted when _check_eligibility raises (A4). "
        "A4 refuses a new car on eligibility-check exception (prior is None → not kept). "
        "M_a4_admit_new: if the 'if prior is not None' guard is removed → new car kept → "
        "rows_new non-empty → assertion fails."
    )
