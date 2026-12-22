# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""F25.7 tests for live_vehicle_campaign.py period change (30 s → 15 s)
and addition of Vehicle.CMS.Chassis.Tire.TemperatureMax (signal 211) to
D8_LIVE_CAMPAIGN_SIGNALS.

All tests use moto with dummy credentials.  This file is NEW and must not
be confused with test_live_vehicle_campaign.py (another lane).

Properties tested
-----------------
P1  ``test_period_ms_is_15000``
    The collectionScheme in every written campaign item equals
    {"type": "TIME_BASED", "periodMs": 15000} exactly.
    Mutation M-P1a: revert periodMs to 30000 → assertion fails.
    Mutation M-P1b (M3): "CONDITION_BASED" in type → assertion fails (W2 fix).

P2  ``test_vehicle_chassis_tire_temp_in_d8_signals``
    Vehicle.CMS.Chassis.Tire.TemperatureMax is present in D8_LIVE_CAMPAIGN_SIGNALS.
    Mutation M-P2: remove the FQN → assertion fails.

P3  ``test_42_signals_written_after_apply``
    After apply, each campaign item's signalsToCollect has exactly 42
    entries (34: 30 + 4 per-wheel tire temperatures, + 6 critical events stage 2 inputs, + crash 1407,
    + wheel vibration 1401).
    Mutation M-P3: keep only the 30-signal D8 set (old count) → assertion fails.

P4  ``test_chassis_tire_temp_signal_id_in_campaign``
    The catalog signal_id for Vehicle.CMS.Chassis.Tire.TemperatureMax (211) is
    present in every written signalsToCollect list.
    Mutation M-P4: drop the FQN from D8_LIVE_CAMPAIGN_SIGNALS before the
    build → signal id 211 is absent → assertion fails.

P5  ``test_d8_signals_count_is_30``
    D8_LIVE_CAMPAIGN_SIGNALS has exactly 30 entries.
    Mutation M-P5: revert d8_signals.py to 29 entries → assertion fails.
"""
from __future__ import annotations

import importlib
import io
import json
import os
import sys
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

# ── sys.path setup ─────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_LIB = os.path.join(_SCRIPTS, "_lib")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

_MAIN_API_DIR = os.path.abspath(os.path.join(
    _HERE, "..", "..", "..", "modules", "cms_ui", "source", "handlers", "main_api"
))
if _MAIN_API_DIR not in sys.path:
    sys.path.insert(0, _MAIN_API_DIR)

_STAGE = "test"
_REGION = "us-west-2"
_PLAN_TABLE = f"cms-{_STAGE}-storage-live-plan"
_CAMPAIGNS_TABLE = f"cms-{_STAGE}-campaigns"
_CATALOG_TABLE = f"cms-{_STAGE}-signal-catalog"

# Expected new period (F25.7 requirement).
_EXPECTED_PERIOD_MS = 15_000
# Previous period — used as the mutation target.
_OLD_PERIOD_MS = 30_000

# Expected signal count after adding Vehicle.CMS.Chassis.Tire.TemperatureMax (F25.7)
# per-wheel tire temperatures FL/FR/RL/RR (spec 2026-12-08-critical-events-engine D10)
# and the six critical events stage 2 inputs 139, 45, 55, 279, 255, 64 (spec 2026-12-10, Q-F),
# plus the crash input 1407 (spec 2026-12-10 D10, T6.1) and wheel vibration 1401 (fix group B2).
_EXPECTED_SIGNAL_COUNT = 42


# ── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def aws_creds(monkeypatch):
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", _REGION)


@pytest.fixture
def _mod():
    """Fresh import of live_vehicle_campaign for each test."""
    sys.modules.pop("live_vehicle_campaign", None)
    return importlib.import_module("live_vehicle_campaign")


def _make_live_row(i: int) -> dict:
    vin = f"MRDTEST15{i:04d}"
    vid = f"VEH-TEST15-{i:04d}"
    return {
        "planDate": "roster",
        "sk": vid,
        "vehicleId": vid,
        "vin": vin,
        "fleetId": "demo-fleet-15s",
        "mode": "fwe",
        "rank": Decimal(str(i)),
        "state": "live",
        "addedAt": "2026-10-30",
        "fuelType": "electric",
    }


def _catalog_rows() -> list[dict]:
    """Return the full signal catalog seed so _build_signal_ids resolves all FQNs."""
    seed_path = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
    with open(seed_path) as f:
        seed = json.load(f)
    return [it for it in seed if "vss_path" in it and "signal_id" in it]


@pytest.fixture
def tables():
    """Moto DynamoDB tables for the test stage."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=_REGION)

        ddb.create_table(
            TableName=_PLAN_TABLE,
            KeySchema=[
                {"AttributeName": "planDate", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "planDate", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName=_CAMPAIGNS_TABLE,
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
        ddb.create_table(
            TableName=_CATALOG_TABLE,
            KeySchema=[{"AttributeName": "vss_path", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vss_path", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        catalog_tbl = ddb.Table(_CATALOG_TABLE)
        for row in _catalog_rows():
            catalog_tbl.put_item(Item={
                "vss_path": row["vss_path"],
                "signal_id": Decimal(str(row["signal_id"])),
                "json_field": row.get("json_field", ""),
            })
        yield ddb


def _populate_roster(ddb, rows: list[dict]) -> None:
    plan_tbl = ddb.Table(_PLAN_TABLE)
    for row in rows:
        plan_tbl.put_item(Item=row)


def _run(mod, ddb, apply: bool) -> tuple[list[str], str]:
    session = boto3.Session(region_name=_REGION)
    output = io.StringIO()
    vins = mod.run(
        stage=_STAGE,
        apply=apply,
        session=session,
        print_fn=lambda *args: print(*args, file=output),
    )
    return vins, output.getvalue()


# ── P1: collectionScheme is TIME_BASED with periodMs 15000 ──────────────────

def test_period_ms_is_15000(_mod, tables):
    """Each written campaign item's collectionScheme must equal exactly
    {"type": "TIME_BASED", "periodMs": 15000}.

    Mutation M-P1a: revert periodMs = 30000
    → collectionScheme.periodMs is 30000 → assertion fails.
    Mutation M-P1b (M3): type = "CONDITION_BASED"
    → collectionScheme does not equal the expected dict → assertion fails (W2).
    """
    _populate_roster(tables, [_make_live_row(0), _make_live_row(1)])

    _run(_mod, tables, apply=True)

    _EXPECTED_SCHEME = {"type": "TIME_BASED", "periodMs": _EXPECTED_PERIOD_MS}
    items = tables.Table(_CAMPAIGNS_TABLE).scan()["Items"]
    assert items, "No campaign items were written."
    for item in items:
        scheme = item.get("collectionScheme") or {}
        # Normalise DynamoDB Decimal to int before comparison
        normalised = {
            k: int(v) if hasattr(v, "__class__") and v.__class__.__name__ == "Decimal" else v
            for k, v in scheme.items()
        }
        assert normalised == _EXPECTED_SCHEME, (
            f"Campaign {item['campaignId']!r} has collectionScheme={normalised!r}; "
            f"expected {_EXPECTED_SCHEME!r}. "
            f"Must be TIME_BASED (not CONDITION_BASED) with periodMs={_EXPECTED_PERIOD_MS}."
        )


# ── P2: Vehicle.CMS.Chassis.Tire.TemperatureMax is in D8_LIVE_CAMPAIGN_SIGNALS ──

def test_vehicle_chassis_tire_temp_in_d8_signals():
    """Vehicle.CMS.Chassis.Tire.TemperatureMax must be in D8_LIVE_CAMPAIGN_SIGNALS.

    The S3 decoder manifest maps CAN 0x1B9 TireTemperatureMax to signal 211,
    and the drive path fills 0x1B9 from tireTempMaxExp on every tick
    (realtime_telemetry_simulator.py:5281).  FleetWise writes the value under
    json_field 'tire_temp_max' (signal_catalog_seed.json, signal_id=211).
    No alias in vehicle_values.py is needed under option (a).

    Mutation M-P2: remove Vehicle.CMS.Chassis.Tire.TemperatureMax from
    D8_LIVE_CAMPAIGN_SIGNALS → FQN is absent → assertion fails.
    """
    import d8_signals  # noqa: PLC0415
    importlib.reload(d8_signals)
    assert "Vehicle.CMS.Chassis.Tire.TemperatureMax" in d8_signals.D8_LIVE_CAMPAIGN_SIGNALS, (
        "Vehicle.CMS.Chassis.Tire.TemperatureMax is not in D8_LIVE_CAMPAIGN_SIGNALS. "
        "The decoder manifest decodes CAN 0x1B9 TireTemperatureMax → signal 211 "
        "→ json_field 'tire_temp_max'.  This FQN must be in the campaign signal set "
        "so FleetWise collects tire temperature every 15 s."
    )


# ── P3: 30 signals written after apply ──────────────────────────────────────

def test_42_signals_written_after_apply(_mod, tables):
    """Each written campaign item must have exactly 42 signals.

    Mutation M-P3: keep only the 30-signal D8 set (old, without
    the four per-wheel tire temperatures) → signalsToCollect has 30 entries
    → assertion fails.
    """
    _populate_roster(tables, [_make_live_row(0)])

    _run(_mod, tables, apply=True)

    items = tables.Table(_CAMPAIGNS_TABLE).scan()["Items"]
    assert items, "No campaign items were written."
    for item in items:
        signals = item.get("signalsToCollect", [])
        assert len(signals) == _EXPECTED_SIGNAL_COUNT, (
            f"Campaign {item['campaignId']!r} has {len(signals)} signals; "
            f"expected {_EXPECTED_SIGNAL_COUNT} (34 existing + "
            f"6 stage 2 inputs + crash 1407 + wheel vibration 1401, spec 2026-12-10-critical-events-stage-2)."
        )
        count = item.get("signalCount")
        assert int(count) == _EXPECTED_SIGNAL_COUNT, (
            f"signalCount={count}; expected {_EXPECTED_SIGNAL_COUNT}."
        )


# ── P4: catalog signal_id for Vehicle.CMS.Chassis.Tire.TemperatureMax in every campaign ──

def test_chassis_tire_temp_signal_id_in_campaign(_mod, tables):
    """The catalog signal_id for Vehicle.CMS.Chassis.Tire.TemperatureMax (211) must
    appear in each written campaign's signalsToCollect.

    Mutation M-P4: remove Vehicle.CMS.Chassis.Tire.TemperatureMax from
    D8_LIVE_CAMPAIGN_SIGNALS → signal_id 211 is absent from
    signalsToCollect → assertion fails.
    """
    # Find the expected signal_id from the seed.
    seed_path = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
    with open(seed_path) as f:
        seed = json.load(f)
    chassis_temp_entry = next(
        (r for r in seed if r.get("vss_path") == "Vehicle.CMS.Chassis.Tire.TemperatureMax"),
        None,
    )
    assert chassis_temp_entry, (
        "Vehicle.CMS.Chassis.Tire.TemperatureMax not found in signal_catalog_seed.json — "
        "this test's premise is incorrect."
    )
    expected_sig_id = int(chassis_temp_entry["signal_id"])
    # Guard: this test pins signal 211; if the seed changes, investigate before updating.
    assert expected_sig_id == 211, (
        f"Expected Vehicle.CMS.Chassis.Tire.TemperatureMax signal_id=211 in seed, "
        f"got {expected_sig_id}.  Review before updating this assertion."
    )

    _populate_roster(tables, [_make_live_row(0)])
    _run(_mod, tables, apply=True)

    items = tables.Table(_CAMPAIGNS_TABLE).scan()["Items"]
    assert items, "No campaign items were written."
    for item in items:
        actual_ids = {int(s) for s in item.get("signalsToCollect", [])}
        assert expected_sig_id in actual_ids, (
            f"Campaign {item['campaignId']!r}: signal_id {expected_sig_id} "
            f"(Vehicle.CMS.Chassis.Tire.TemperatureMax) is absent from signalsToCollect. "
            f"IDs present: {sorted(actual_ids)}"
        )


# ── P5: D8_LIVE_CAMPAIGN_SIGNALS has exactly 42 entries ─────────────────────

def test_d8_signals_count_is_42():
    """D8_LIVE_CAMPAIGN_SIGNALS must have exactly 42 entries.

    Mutation M-P5 / T2.4 M1 / T6.1 M1: drop one of the per-wheel tire temperatures, one of the
    six stage 2 inputs, crash 1407 or wheel vibration 1401 → assertion fails (count becomes 41).
    """
    import d8_signals  # noqa: PLC0415
    importlib.reload(d8_signals)
    count = len(d8_signals.D8_LIVE_CAMPAIGN_SIGNALS)
    assert count == _EXPECTED_SIGNAL_COUNT, (
        f"D8_LIVE_CAMPAIGN_SIGNALS has {count} entries; "
        f"expected {_EXPECTED_SIGNAL_COUNT} "
        f"(34 existing + 6 stage 2 inputs + crash 1407 + wheel vibration 1401, spec 2026-12-10-critical-events-stage-2)."
    )
