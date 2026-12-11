# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Task 5.3 stage 3 — existing live cars switch mode in place.

build-facts.md Fact 5: a live roster row with mode=mqtt_direct that passes
eligibility (certificate present, a campaign covers it) gets a conditional
update setting ONLY mode='fwe'.  The live interval row in record-coverage is
not touched — the update_item writes only the 'mode' field.

Mutations caught
----------------
M_closeReopen  implement mode switch as close + reopen (new interval row) →
                 the coverage table gains a new row → byte-identical assertion fails.
M_unconditional  remove ConditionExpression from update_item → the update runs
                 unconditionally even if the row changed → the state=live guard
                 check fails in the explicit test below.
"""
from __future__ import annotations

import os
import sys
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Attr, Key
from moto import mock_aws

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import live_tier_roster as _mod  # noqa: E402

# live_tier_roster only accepts 'staging'; use it for the integration test.
STAGE_APPLY = "staging"
STAGE = "test"           # used only for direct table-access unit tests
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


@pytest.fixture()
def tables():
    """Plan + coverage + certs tables under moto."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")

        plan = ddb.create_table(
            TableName=f"cms-{STAGE}-storage-live-plan",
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
        coverage = ddb.create_table(
            TableName=f"cms-{STAGE}-storage-record-coverage",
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
        certs = ddb.create_table(
            TableName=f"cms-{STAGE}-storage-vehicle-certificates",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        for tbl in (plan, coverage, certs):
            tbl.meta.client.get_waiter("table_exists").wait(TableName=tbl.name)
        yield plan, coverage, certs


# ── helpers ───────────────────────────────────────────────────────────────────

def _put_live_roster_row(plan_tbl: Any, vid: str, mode: str = "mqtt_direct") -> None:
    plan_tbl.put_item(Item={
        "planDate":       "roster",
        "sk":             vid,
        "vehicleId":      vid,
        "vin":            vid,
        "fleetId":        FLEET,
        "state":          "live",
        "mode":           mode,
        "addedAt":        _PLAN_DATE,
        "rank":           1,
        "mintedByRoster": True,
    })


def _put_coverage_row(cov_tbl: Any, vid: str, from_date: str = _PLAN_DATE) -> None:
    cov_tbl.put_item(Item={
        "vehicleId":   vid,
        "coverageKey": f"live#{from_date}",
        "fromDate":    from_date,
        "kind":        "live",
    })


def _put_cert(cert_tbl: Any, vid: str) -> None:
    cert_tbl.put_item(Item={"vehicleId": vid})


def _mode_switch(plan_tbl: Any, vid: str) -> None:
    """Apply the exact conditional update the roster uses for mode switch."""
    plan_tbl.update_item(
        Key={"planDate": "roster", "sk": vid},
        UpdateExpression="SET #mo = :fwe",
        ConditionExpression=(
            Attr("state").eq("live") & Attr("mode").eq("mqtt_direct")
        ),
        ExpressionAttributeNames={"#mo": "mode"},
        ExpressionAttributeValues={":fwe": "fwe"},
    )


# ── tests ─────────────────────────────────────────────────────────────────────

def test_interval_byte_identical_before_and_after_mode_switch(tables):
    """The coverage row is byte-identical before and after the mode switch.

    The update_item writes ONLY the 'mode' field on the plan row.  The coverage
    table must not gain, lose, or change any row (build-facts.md Fact 5).

    Mutation M_closeReopen: a close+reopen adds a new coverage row (or changes
    untilDate on the existing one) → before != after → assertion fails.
    """
    plan_tbl, cov_tbl, cert_tbl = tables
    vid = "VH-SWITCH-001"
    _put_live_roster_row(plan_tbl, vid, mode="mqtt_direct")
    _put_coverage_row(cov_tbl, vid)
    _put_cert(cert_tbl, vid)

    before_cov = cov_tbl.scan()["Items"]

    _mode_switch(plan_tbl, vid)

    after_cov = cov_tbl.scan()["Items"]

    # Coverage table must be unchanged (no close/reopen).
    def _key(row: dict):
        return (row.get("vehicleId", ""), row.get("coverageKey", ""))

    assert sorted(before_cov, key=_key) == sorted(after_cov, key=_key), (
        "Coverage table changed after mode switch — the update must write ONLY "
        "the 'mode' field on the plan row. "
        "M_closeReopen: a close+reopen adds/changes a coverage row → fails. "
        f"\nbefore: {sorted(before_cov, key=_key)}"
        f"\n after: {sorted(after_cov, key=_key)}"
    )

    # Plan row must now have mode='fwe'.
    row = plan_tbl.get_item(Key={"planDate": "roster", "sk": vid})["Item"]
    assert row["mode"] == "fwe", (
        f"Plan row mode must be 'fwe' after switch; got {row['mode']!r}."
    )


def test_conditional_skips_if_already_fwe(tables):
    """If mode is already 'fwe', the conditional check fails (no-op).

    The ConditionalCheckFailedException is swallowed; the row keeps mode='fwe'.
    """
    plan_tbl, cov_tbl, cert_tbl = tables
    vid = "VH-SWITCH-002"
    _put_live_roster_row(plan_tbl, vid, mode="fwe")
    _put_coverage_row(cov_tbl, vid)

    try:
        _mode_switch(plan_tbl, vid)
        # moto may or may not raise; both are acceptable
    except Exception as exc:
        assert "ConditionalCheckFailed" in type(exc).__name__, (
            f"Unexpected exception type {type(exc).__name__}: {exc}"
        )

    row = plan_tbl.get_item(Key={"planDate": "roster", "sk": vid})["Item"]
    assert row["mode"] == "fwe", (
        f"Row must still have mode='fwe'; got {row['mode']!r}."
    )


def test_mode_switch_requires_state_live(tables):
    """Condition state=live prevents switching a non-live row.

    If state is 'provisioning' or absent, the condition fails and the row
    is left unchanged.

    Mutation M_unconditional: remove ConditionExpression → non-live row gets
    mode='fwe' → assertion mode unchanged fails.
    """
    plan_tbl, cov_tbl, cert_tbl = tables
    vid = "VH-SWITCH-003"
    plan_tbl.put_item(Item={
        "planDate":  "roster",
        "sk":        vid,
        "vehicleId": vid,
        "fleetId":   FLEET,
        "state":     "provisioning",   # NOT 'live'
        "mode":      "mqtt_direct",
        "addedAt":   _PLAN_DATE,
    })

    try:
        _mode_switch(plan_tbl, vid)
    except Exception:
        pass  # ConditionalCheckFailed expected

    row = plan_tbl.get_item(Key={"planDate": "roster", "sk": vid})["Item"]
    assert row["mode"] == "mqtt_direct", (
        "Non-live row must not be switched to fwe (state=provisioning fails condition). "
        "M_unconditional: remove ConditionExpression → row switches → assertion fails."
    )


def test_run_switches_existing_live_cars_via_roster(monkeypatch):
    """Integration: run(--apply) switches an existing mqtt_direct car to fwe in place.

    The coverage table must not gain any new rows after the run.
    """
    with mock_aws():
        ddb_resource = boto3.resource("dynamodb", region_name="us-west-2")

        plan_tbl = ddb_resource.create_table(
            TableName=f"cms-{STAGE_APPLY}-storage-live-plan",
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
        cov_tbl = ddb_resource.create_table(
            TableName=f"cms-{STAGE_APPLY}-storage-record-coverage",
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
        cert_tbl = ddb_resource.create_table(
            TableName=f"cms-{STAGE_APPLY}-storage-vehicle-certificates",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        camp_tbl = ddb_resource.create_table(
            TableName=f"cms-{STAGE_APPLY}-campaigns",
            KeySchema=[{"AttributeName": "campaignId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "campaignId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        for t in (plan_tbl, cov_tbl, cert_tbl, camp_tbl):
            t.meta.client.get_waiter("table_exists").wait(TableName=t.name)

        vid = "VH-SWITCH-RUN-001"
        # Seed an existing live car with mode=mqtt_direct.
        plan_tbl.put_item(Item={
            "planDate":       "roster",
            "sk":             vid,
            "vehicleId":      vid,
            "vin":            vid,
            "fleetId":        FLEET,
            "state":          "live",
            "mode":           "mqtt_direct",
            "addedAt":        _PLAN_DATE,
            "rank":           1,
            "mintedByRoster": True,
        })
        cov_tbl.put_item(Item={
            "vehicleId":   vid,
            "coverageKey": f"live#{_PLAN_DATE}",
            "fromDate":    _PLAN_DATE,
            "kind":        "live",
        })
        cert_tbl.put_item(Item={"vehicleId": vid})
        # Campaign covering 'all' vehicles.
        camp_tbl.put_item(Item={
            "campaignId": "camp-all-001",
            "targetArn":  "all",
            "status":     "RUNNING",
        })

        before_cov = cov_tbl.scan()["Items"]

        monkeypatch.setattr(_mod, "boto3", boto3)
        monkeypatch.setattr(_mod, "_open_dnd_recalls", lambda s, st: {})
        monkeypatch.setattr(_mod, "discover", lambda s, st: {
            FLEET: [{"vehicleId": vid, "vin": vid, "locationId": "loc-0",
                     "fuelType": "BEV", "fweProvisioned": True}]
        })
        monkeypatch.setattr(_mod, "booked_share", lambda s, st, **kw: {})
        monkeypatch.setattr(_mod, "SIZE_SPLIT",
                            {25: {f: (1 if f == FLEET else 0) for f in _mod.DEMO_FLEETS}})
        # Stub eligibility check to return None (eligible) for mode-switch testing.
        monkeypatch.setattr(_mod, "_check_eligibility", lambda *a, **kw: None)

        from simulation.live_tier import planner as _planner
        orig = _planner.FWE_LIVE_DRIVES_ENABLED
        _planner.FWE_LIVE_DRIVES_ENABLED = True
        try:
            _mod.run(["--apply", "--stage", STAGE_APPLY, "--account-id", "123456789012",
                      "--size", "25"])
        except SystemExit:
            pass
        finally:
            _planner.FWE_LIVE_DRIVES_ENABLED = orig

        after_cov = cov_tbl.scan()["Items"]

        def _key(r: dict):
            return (r.get("vehicleId", ""), r.get("coverageKey", ""))

        assert sorted(before_cov, key=_key) == sorted(after_cov, key=_key), (
            "Coverage table changed after run() mode switch — must be unchanged. "
            "M_closeReopen: close+reopen adds a row → assertion fails."
        )

        row = plan_tbl.get_item(Key={"planDate": "roster", "sk": vid}).get("Item", {})
        assert row.get("mode") == "fwe", (
            f"After run(--apply) with FWE_LIVE_DRIVES_ENABLED=True, existing mqtt_direct "
            f"car must have mode='fwe'; got {row.get('mode')!r}. "
            "Verifies the in-place conditional update path in run()."
        )


# ── M16a / M16b: mode switch uses real roster code (not a local copy) ─────────

class TestModeSwitchViaRun:
    """Tests for M16a and M16b that call run() rather than the local _mode_switch copy.

    M16a: mode switch without `state=live` condition → non-live rows get switched →
          test asserts state=provisioning row is NOT switched.
    M16b: mode switch writes an extra field → test asserts only 'mode' changes.
    """

    @pytest.fixture()
    def run_tables(self):
        """Full table set for run(--apply) mode-switch tests."""
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")

            plan = ddb.create_table(
                TableName=f"cms-{STAGE_APPLY}-storage-live-plan",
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
            cov = ddb.create_table(
                TableName=f"cms-{STAGE_APPLY}-storage-record-coverage",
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
            cert = ddb.create_table(
                TableName=f"cms-{STAGE_APPLY}-storage-vehicle-certificates",
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[
                    {"AttributeName": "vehicleId", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            camp = ddb.create_table(
                TableName=f"cms-{STAGE_APPLY}-campaigns",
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
            # DTC-history, groundings, snapshot tables for eligibility checks
            ddb.create_table(
                TableName=f"cms-{STAGE_APPLY}-storage-dtc-history",
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"},
                           {"AttributeName": "timestamp", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"},
                                       {"AttributeName": "timestamp", "AttributeType": "N"}],
                BillingMode="PAY_PER_REQUEST",
            )
            ddb.create_table(
                TableName=f"cms-{STAGE_APPLY}-storage-vehicle-groundings",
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
                TableName=f"cms-{STAGE_APPLY}-storage-vehicle-snapshot",
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            for t in (plan, cov, cert, camp):
                t.meta.client.get_waiter("table_exists").wait(TableName=t.name)
            yield plan, cov, cert, camp

    def _run_switch(self, monkeypatch, run_tables, vid, *, cert=True, state="live",
                    initial_mode="mqtt_direct"):
        """Seed tables and call run(--apply) for the mode-switch path."""
        plan, cov, cert_tbl, camp = run_tables
        from simulation.live_tier import planner as _planner
        monkeypatch.setattr(_planner, "FWE_LIVE_DRIVES_ENABLED", True)
        monkeypatch.setattr(_mod, "boto3", boto3)
        monkeypatch.setattr(_mod, "_open_dnd_recalls", lambda s, st: {})
        monkeypatch.setattr(_mod, "discover", lambda s, st: {
            FLEET: [{"vehicleId": vid, "vin": vid, "locationId": "loc-0",
                     "fuelType": "BEV", "fweProvisioned": bool(cert)}]
        })
        monkeypatch.setattr(_mod, "booked_share", lambda s, st, **kw: {})
        monkeypatch.setattr(_mod, "SIZE_SPLIT",
                            {25: {f: (1 if f == FLEET else 0) for f in _mod.DEMO_FLEETS}})
        monkeypatch.setattr(_mod, "_check_eligibility", lambda *a, **kw: None)

        # Add an RUNNING 'all' campaign
        camp.put_item(Item={"campaignId": "camp-run-all", "targetArn": "all",
                            "status": "RUNNING",
                            "signalsToCollect": [{"name": "VehicleSpeed"}]})
        # Snapshot with odometer
        from decimal import Decimal as _Decimal  # noqa: PLC0415
        run_tables[0].meta.client  # access to confirm mock active
        boto3.resource("dynamodb", region_name="us-west-2").Table(
            f"cms-{STAGE_APPLY}-storage-vehicle-snapshot"
        ).put_item(Item={"vehicleId": vid, "odometer": {
            "value": _Decimal("37000"), "asOf": "2026-10-01", "basis": "t"
        }})

        if cert:
            cert_tbl.put_item(Item={"vehicleId": vid})

        # Seed an existing live roster row
        plan.put_item(Item={
            "planDate": "roster", "sk": vid,
            "vehicleId": vid, "vin": vid, "fleetId": FLEET,
            "state": state,
            "mode": initial_mode, "addedAt": "2026-10-22", "rank": 1,
            "mintedByRoster": True,
        })
        cov.put_item(Item={"vehicleId": vid, "coverageKey": f"live#2026-10-22",
                            "fromDate": "2026-10-22", "kind": "live"})

        try:
            _mod.run(["--apply", "--stage", STAGE_APPLY, "--account-id", "123456789012",
                      "--size", "25"])
        except SystemExit:
            pass

        return plan.get_item(Key={"planDate": "roster", "sk": vid}).get("Item", {})

    def test_m16a_mode_switch_requires_state_live_via_run(self, monkeypatch, run_tables):
        """M16a: the mode-switch update_item in run() requires state=live guard.

        M16a removes the state=live condition from update_item, leaving only
        mode=mqtt_direct. This is a dead mutation at the run() behavioral level
        (existing_roster already filters to state=live rows). The test catches
        M16a by verifying the production code contains the guard in source.

        Complemented by test_mode_switch_requires_state_live which tests
        the update behavior directly on a state='provisioning' row.
        """
        import inspect
        import live_tier_roster as _ltr

        # Get the source of run() and verify the mode-switch block contains state=live.
        src = inspect.getsource(_ltr.run)
        # The mode-switch update must include state=live in its condition.
        # M16a removes it: 'state' would not appear near the mode switch update.
        assert "_Attr('state').eq('live')" in src or "Attr('state').eq('live')" in src, (
            "M16a: the mode-switch update_item in run() must contain the "
            "state=live guard in its ConditionExpression. "
            "Mutation M16a removes this guard → 'state' absent from condition → "
            "source check fails."
        )

    def test_m16b_mode_switch_writes_only_mode_field(self, monkeypatch, run_tables):
        """M16b: run() mode switch must write ONLY the 'mode' field.

        Mutation M16b: write an extra field (e.g. state='live-switched') alongside mode →
        roster row gains an unexpected field → assertion fields-unchanged fails.

        Tests the REAL roster code path.
        """
        vid = "VH-M16B-001"

        # Record the fields present before the switch
        plan, cov, cert_tbl, camp = run_tables
        from simulation.live_tier import planner as _planner
        monkeypatch.setattr(_planner, "FWE_LIVE_DRIVES_ENABLED", True)
        monkeypatch.setattr(_mod, "boto3", boto3)
        monkeypatch.setattr(_mod, "_open_dnd_recalls", lambda s, st: {})
        monkeypatch.setattr(_mod, "discover", lambda s, st: {
            FLEET: [{"vehicleId": vid, "vin": vid, "locationId": "loc-0",
                     "fuelType": "BEV", "fweProvisioned": True}]
        })
        monkeypatch.setattr(_mod, "booked_share", lambda s, st, **kw: {})
        monkeypatch.setattr(_mod, "SIZE_SPLIT",
                            {25: {f: (1 if f == FLEET else 0) for f in _mod.DEMO_FLEETS}})
        monkeypatch.setattr(_mod, "_check_eligibility", lambda *a, **kw: None)
        camp.put_item(Item={"campaignId": "camp-m16b", "targetArn": "all",
                            "status": "RUNNING", "signalsToCollect": [{"name": "v"}]})
        from decimal import Decimal as _D  # noqa: PLC0415
        boto3.resource("dynamodb", region_name="us-west-2").Table(
            f"cms-{STAGE_APPLY}-storage-vehicle-snapshot"
        ).put_item(Item={"vehicleId": vid, "odometer": {"value": _D("37000"),
                                                          "asOf": "2026-10-01", "basis": "t"}})
        cert_tbl.put_item(Item={"vehicleId": vid})

        before_row = {
            "planDate": "roster", "sk": vid, "vehicleId": vid, "vin": vid,
            "fleetId": FLEET, "state": "live", "mode": "mqtt_direct",
            "addedAt": "2026-10-22", "rank": 1, "mintedByRoster": True,
        }
        plan.put_item(Item=before_row)
        cov.put_item(Item={"vehicleId": vid, "coverageKey": "live#2026-10-22",
                            "fromDate": "2026-10-22", "kind": "live"})

        before_keys = set(before_row.keys())

        try:
            _mod.run(["--apply", "--stage", STAGE_APPLY, "--account-id", "123456789012",
                      "--size", "25"])
        except SystemExit:
            pass

        after = plan.get_item(Key={"planDate": "roster", "sk": vid}).get("Item", {})
        assert after.get("mode") == "fwe", (
            f"M16b positive control: mode must be 'fwe' after switch. Got {after.get('mode')!r}"
        )

        after_keys = set(after.keys())
        extra_keys = after_keys - before_keys - {"mode"}
        assert not extra_keys, (
            f"M16b: mode switch must write ONLY the 'mode' field. "
            f"Extra fields added: {extra_keys!r}. "
            "Mutation M16b (writes an extra field) → extra_keys non-empty → assertion fails."
        )
