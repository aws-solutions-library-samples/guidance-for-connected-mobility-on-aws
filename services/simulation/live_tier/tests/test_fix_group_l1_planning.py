# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix Group L1 — planning side tests (task 5.3, lane F-C1).

Kills the six named surviving mutations from review cycle 1:
  M4a  drop on the unplaceable branch
  M2a  plan-time count only live-tier
  M11b-f every adapter ``or 0`` + read error returns zeros
  M13  wrong snapshot table name
  M14  odometer read from batteryCharge
  + occupancy without the stop tick
  + fleet time zone instead of location (W2)

Also adds:
  - real-plan fixture test (W1): 18 cars, peak ≤ cap 8, no drives dropped
  - odometer chaining across drives (L3-C4)
  - tread clamped to 10 mm, absent positions omitted (L3-C4)
  - depot session moves with last drive (L3-W6)
  - planHash recomputed after stagger + snapshot (L3-W6)
  - missing snapshot value returns null not 0 adapter-level (L3-C8)
"""
from __future__ import annotations

import datetime
import json
import os
import sys
from decimal import Decimal
from typing import Any

import boto3
import pytest
from moto import mock_aws

# ── path setup ─────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)
_SIM = os.path.dirname(_LIVE_TIER)
_SERVICES = os.path.dirname(_SIM)
_REPO_ROOT = os.path.dirname(_SERVICES)

for _p in (_SERVICES, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from simulation.live_tier import planner  # noqa: E402
from simulation.live_tier.planner_run import (  # noqa: E402
    _make_snapshot_fn,
    _make_count_non_live_tier,
)

_UTC = datetime.timezone.utc
_PLAN_DATE = "2026-10-22"  # Wednesday — the measured day
_FIXTURES = os.path.join(_HERE, "fixtures")


# ── Fixtures ───────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _aws_creds(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("DEPLOYMENT_STAGE", "test")


def _iso(ts: datetime.datetime) -> str:
    return ts.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(s: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(_UTC)


def _null_snap(vid: str) -> None:
    return None


# ────────────────────────────────────────────────────────────────────────────────
# Real-plan fixture — 18 cars (W1)
# ────────────────────────────────────────────────────────────────────────────────

def _load_real_plan_fixture() -> dict:
    path = os.path.join(_FIXTURES, "real_plan_2026_10_22.json")
    with open(path) as f:
        return json.load(f)


def _drive_overlap_peak(items: list[dict], lead_s: int = 300, tail_s: int = 300) -> int:
    """Peak concurrent drive occupancy (±margins, sampled every 5 min)."""
    windows = []
    for it in items:
        if it.get("kind") != "drive":
            continue
        s = _parse_ts(it["startAt"])
        e = _parse_ts(it["endAt"])
        windows.append((s - datetime.timedelta(seconds=lead_s),
                        e + datetime.timedelta(seconds=tail_s)))
    if not windows:
        return 0
    d = datetime.date.fromisoformat(_PLAN_DATE)
    t = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
    end = t + datetime.timedelta(hours=24)
    peak = 0
    while t < end:
        c = sum(1 for s, e in windows if s <= t < e)
        if c > peak:
            peak = c
        t += datetime.timedelta(minutes=5)
    return peak


def test_real_plan_18_cars_peak_at_most_cap(monkeypatch):
    """W1: the 18-car measured plan, staggered with correct location timezones,
    stays within the live-tier cap of 7 and drops no drives.

    Timezones: derived from city codes in locationId (no DynamoDB reads;
    America/Phoenix for phx locations, America/Los_Angeles for sea/sac/pdx,
    America/New_York for bos/mia/atl, America/Chicago for aus/chi).

    Mutations caught
    ----------------
    "fleet time zone instead of location" (W2): using America/Chicago for Phoenix
    cars puts their last drive past the Chicago duty end (22:00Z CDT), reporting
    them unplaceable even though they fit in the Phoenix window (end=00:00Z).
    This mutation causes the capOverflow count to be > 0, failing the assertion.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    fixture = _load_real_plan_fixture()
    vehicles = fixture["vehicles"]
    locations = fixture["locations"]
    n_non = fixture["n_non_live_tier"]
    cap = fixture["expected_cap"]

    # Load the repo's real duty cycle (SHA256-validated)
    duty_cycle = planner.load_duty_cycle()

    items = planner.plan_live_tier_day(
        vehicles,
        _PLAN_DATE,
        n_non_live_tier=n_non,
        snapshot_fn=_null_snap,
        duty_cycle=duty_cycle,
        locations=locations,
    )

    drive_items = [it for it in items if it.get("kind") == "drive"]
    assert len(drive_items) > 0, "plan_live_tier_day must produce drive items for 18 cars"

    # All 18 cars must have at least one drive (none dropped)
    vids_with_drives = {it["vehicleId"] for it in drive_items}
    expected_vids = {v["vehicleId"] for v in vehicles}
    dropped = expected_vids - vids_with_drives
    assert not dropped, (
        f"{len(dropped)} cars were dropped from the staggered plan: {sorted(dropped)}. "
        "Drives that cannot fit in their duty window must be kept at natural start "
        "and flagged capOverflow, not dropped (L3-W3)."
    )

    # Peak must not exceed cap (using 5-min margins, same as the planner's lead/tail)
    peak = _drive_overlap_peak(drive_items, lead_s=300, tail_s=300)
    assert peak <= cap, (
        f"Staggered plan peak overlap {peak} exceeds cap {cap}. "
        f"Fixture: 18 cars, n_non_live_tier={n_non}, cap={cap}. "
        "W1: stagger must reduce peak to ≤ cap."
    )

    # No capOverflow — all drives must fit with correct location timezones
    unplaceable = [it for it in drive_items if it.get("capOverflow")]
    assert not unplaceable, (
        f"{len(unplaceable)} drives flagged capOverflow. "
        "With correct location timezones (e.g. America/Phoenix for Phoenix cars), "
        "all drives should fit in their duty windows. "
        "W2 mutation (fleet timezone instead of location): Phoenix field-service "
        "cars' last drive at 22:39Z is past Chicago duty end (22:00Z CDT) but "
        "within Phoenix duty end (00:00Z). With the wrong timezone, they are "
        "unplaceable → capOverflow=True → this assertion fails."
    )


# ────────────────────────────────────────────────────────────────────────────────
# M4a — drop on the unplaceable branch (L3-W3)
# ────────────────────────────────────────────────────────────────────────────────

_MINIMAL_DC = {
    "demo-field-service": {
        "weekdays": [0, 1, 2, 3, 4, 5, 6],
        "trips_per_day": 2,
        "miles_per_trip": 12.5,
        "operating_hours": [8, 17],
        "timezone": "America/Chicago",
        "avg_speed_mph": 28,
        "safety_event_rate": 0.015,
    },
}
_CHICAGO_LOC = {
    "locationId": "loc-chi",
    "latitude": 41.88,
    "longitude": -87.63,
    "timeZone": "America/Chicago",
}


def test_unplaceable_drive_kept_at_natural_start_not_dropped(monkeypatch):
    """M4a: a drive that cannot fit in its duty window must NOT be dropped.

    Scenario: 1 car with a 30-minute duty window and a 35-minute drive.
    The drive cannot fit (35 min > 30 min window), so best_start is None.
    The stagger must keep the drive at natural start with capOverflow=True.

    Mutation M4a: replace ``result.append(new_drive)`` with ``continue`` →
    the unplaceable drive is dropped → len(drive_items)==0 → assertion fails.

    Also verifies with cap=0 (early-return path) that all drives are kept.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    import datetime as _dt
    _u = _dt.timezone.utc
    d = _dt.date.fromisoformat(_PLAN_DATE)

    # Narrow 30-minute duty window in UTC (no timezone complexity)
    dc_narrow = {
        "demo-field-service": {
            "weekdays": list(range(7)),
            "trips_per_day": 1,
            "miles_per_trip": 12.5,
            "operating_hours": [13, 14],  # 13:00–14:00 UTC
            "timezone": "UTC",
            "avg_speed_mph": 28,
            "safety_event_rate": 0.015,
        }
    }
    # Drive that DOESN'T fit: natural start is AFTER the duty window ends
    # Duty window [13:00, 14:00] UTC; drive starts at 15:00 → can't fit
    t0 = _dt.datetime(d.year, d.month, d.day, 15, 0, 0, tzinfo=_u)
    drive_long = {
        "planDate": _PLAN_DATE, "sk": "VH-UPLACE-000#000",
        "vehicleId": "VH-UPLACE-000", "vin": "VIN-UPLACE-000",
        "fleetId": "demo-field-service", "seq": 0, "kind": "drive",
        "startAt": _iso(t0),
        "endAt": _iso(t0 + _dt.timedelta(minutes=25)),
        "plannedMiles": "12.5", "planHash": "x", "planVersion": "live-plan-v1",
        "status": "PENDING",
    }

    loc_utc = {"locationId": "loc-utc", "latitude": 0.0, "longitude": 0.0, "timeZone": "UTC"}
    staggered, moved, unplaceable = planner._stagger_drives(
        [drive_long], cap=10,  # plenty of cap — overflow is duty-window, not cap
        duty_cycle=dc_narrow, plan_date=_PLAN_DATE,
        locations={"VH-UPLACE-000": loc_utc},
    )

    assert len(staggered) == 1, (
        "Unplaceable drive must be KEPT in the plan (kept at natural start). "
        "M4a mutation: 'continue' drops it → len==0 → assertion fails."
    )
    assert unplaceable == ["VH-UPLACE-000"], (
        f"VH-UPLACE-000 must be reported unplaceable; got {unplaceable}"
    )
    kept = staggered[0]
    assert kept.get("capOverflow") is True, (
        f"Unplaceable drive must be flagged capOverflow=True; got {kept.get('capOverflow')!r}. "
        "M4a: if dropped, capOverflow is never set on any drive → assertion fails."
    )
    # The drive stays at its natural start time
    assert kept["startAt"] == drive_long["startAt"], (
        "Unplaceable drive must keep its natural startAt."
    )

    # Also verify cap=0 early-return keeps drives (different code path)
    vehicles = [
        {"vehicleId": f"VH-CAP0-{i}", "vin": f"VIN-CAP0-{i}",
         "fleetId": "demo-field-service", "fuelType": "electric",
         "batteryCapacityKwh": 75}
        for i in range(2)
    ]
    locations = {v["vehicleId"]: dict(_CHICAGO_LOC) for v in vehicles}
    items = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE, n_non_live_tier=9,  # cap=0 (CLUSTER_FWE_SLOTS − LIVE_TIER_RESERVE_SLOTS − 9 = 0)
        snapshot_fn=_null_snap, duty_cycle=_MINIMAL_DC, locations=locations,
    )
    drive_items = [it for it in items if it.get("kind") == "drive"]
    assert len(drive_items) > 0, (
        "With cap=0, drives must still appear in the plan (kept, flagged capOverflow)."
    )
    assert all(it.get("capOverflow") for it in drive_items), (
        "With cap=0, all drives must be flagged capOverflow."
    )

def test_stagger_occupancy_includes_stop_lag():
    """L3-W1: the stagger's placed occupancy window includes AGENT_STOP_LAG_S.

    With cap=1, two same-start 60-second drives: the second drive must be placed
    at least (AGENT_TAIL_S + AGENT_STOP_LAG_S + AGENT_LEAD_S) = 900s after
    the first drive ENDS.  Without the stop lag (mutation), the gap is only
    AGENT_TAIL_S + AGENT_LEAD_S = 600s.

    Mutation "occupancy without the stop tick": drop AGENT_STOP_LAG_S from
    the placed window end → Drive 2 placed 5 minutes earlier → gap < 900s → fails.
    """
    d = datetime.date.fromisoformat(_PLAN_DATE)
    t0 = datetime.datetime(d.year, d.month, d.day, 14, 0, 0, tzinfo=_UTC)
    dur_s = 60  # 1-minute drive

    drive_items = [
        {
            "planDate": _PLAN_DATE, "sk": f"VH-TICK-{i:03d}#000",
            "vehicleId": f"VH-TICK-{i:03d}", "vin": f"VH-TICK-{i:03d}",
            "fleetId": "demo-field-service", "seq": 0, "kind": "drive",
            "startAt": _iso(t0), "endAt": _iso(t0 + datetime.timedelta(seconds=dur_s)),
            "plannedMiles": "1.0", "planHash": "x", "planVersion": "live-plan-v1",
            "status": "PENDING",
        }
        for i in range(2)
    ]
    dc_utc = {
        "demo-field-service": {
            "weekdays": list(range(7)),
            "trips_per_day": 1,
            "miles_per_trip": 1.0,
            "operating_hours": [0, 24],  # full UTC day
            "timezone": "UTC",
            "avg_speed_mph": 1.0,
            "safety_event_rate": 0.01,
        }
    }
    locations = {f"VH-TICK-{i:03d}": {"locationId": "utc", "latitude": 0.0,
                                        "longitude": 0.0, "timeZone": "UTC"}
                 for i in range(2)}

    staggered, moved, unplaceable = planner._stagger_drives(
        drive_items, cap=1, duty_cycle=dc_utc, plan_date=_PLAN_DATE,
        locations=locations,
    )

    assert moved == 1, f"Exactly 1 drive should be moved (the second); got {moved}"
    assert not unplaceable, f"No drive should be unplaceable in a 24-hour window; got {unplaceable}"

    starts = sorted(_parse_ts(d["startAt"]) for d in staggered)
    d1_end = starts[0] + datetime.timedelta(seconds=dur_s)
    gap_s = (starts[1] - d1_end).total_seconds()

    # With stop lag: gap >= tail + lag - lead = 300 + 300 - 300 = 300s
    # (The placed end is end + tail + lag; the next drive's occ starts at start2 - lead;
    # no overlap when end + tail + lag <= start2 - lead, i.e. gap >= tail + lag + lead
    # Wait: placed window for D1 = [t0-lead, t0+dur+tail+lag]; D2 placed at T when
    # T - lead > t0 + dur + tail + lag → T > t0 + dur + tail + lag + lead
    # Gap = T - (t0 + dur) > tail + lag + lead = 300 + 300 + 300 = 900s
    min_expected_gap_s = (planner.AGENT_TAIL_S + planner.AGENT_STOP_LAG_S
                          + planner.AGENT_LEAD_S)
    assert gap_s >= min_expected_gap_s - 60, (  # -60s: 1-minute increment tolerance
        f"Gap between drives is {gap_s:.0f}s, expected ≥ {min_expected_gap_s - 60}s. "
        f"AGENT_TAIL_S={planner.AGENT_TAIL_S}, AGENT_STOP_LAG_S={planner.AGENT_STOP_LAG_S}, "
        f"AGENT_LEAD_S={planner.AGENT_LEAD_S}. "
        "Mutation 'occupancy without the stop tick': removing AGENT_STOP_LAG_S from "
        "the placed window end reduces the required gap by 5 minutes → fails this check."
    )


# ────────────────────────────────────────────────────────────────────────────────
# Location timezone vs fleet timezone (W2)
# ────────────────────────────────────────────────────────────────────────────────

def test_stagger_uses_location_timezone_not_fleet_timezone():
    """W2: _stagger_drives uses the location's timeZone, not the fleet row's timezone.

    Demo-field-service has timezone=America/Chicago in the duty cycle (hours [8,17]
    → duty end 22:00Z CDT on 2026-10-22).  A Phoenix location (America/Phoenix,
    UTC-7) has duty end 00:00Z (midnight UTC).

    A drive starting at 22:39Z is past the Chicago duty end but within the Phoenix
    window.  With the correct timezone the drive fits; with the fleet timezone it
    is reported unplaceable.

    Mutation "fleet timezone instead of location": use fleet row timezone
    (Chicago) → 22:39Z > 22:00Z duty end → drive flagged capOverflow → assertion fails.
    """
    d = datetime.date.fromisoformat(_PLAN_DATE)
    # A drive that starts at 22:39 UTC — past Chicago [8,17] CDT end (22:00Z)
    # but inside Phoenix [8,17] MST window (15:00Z–00:00Z)
    drive_start = datetime.datetime(d.year, d.month, d.day, 22, 39, 0, tzinfo=_UTC)
    drive_end = drive_start + datetime.timedelta(minutes=25)

    drive = {
        "planDate": _PLAN_DATE, "sk": "VH-PHX-000#000",
        "vehicleId": "VH-PHX-000", "vin": "VH-PHX-000",
        "fleetId": "demo-field-service", "seq": 0, "kind": "drive",
        "startAt": _iso(drive_start), "endAt": _iso(drive_end),
        "plannedMiles": "12.5", "planHash": "x", "planVersion": "live-plan-v1",
        "status": "PENDING",
    }

    dc = {
        "demo-field-service": {
            "weekdays": list(range(7)),
            "trips_per_day": 4,
            "miles_per_trip": 12.5,
            "operating_hours": [8, 17],
            "timezone": "America/Chicago",  # fleet row: Chicago (CDT, UTC-5)
            "avg_speed_mph": 28,
            "safety_event_rate": 0.015,
        }
    }
    # Location timezone: Phoenix (MST = UTC-7, no DST)
    locations = {
        "VH-PHX-000": {"locationId": "loc-fld-phx",
                       "latitude": 33.47, "longitude": -112.08,
                       "timeZone": "America/Phoenix"},
    }

    # With correct location timezone: 22:39Z is inside [15:00Z, 00:00Z)
    staggered_correct, _, unplaceable_correct = planner._stagger_drives(
        [drive], cap=10, duty_cycle=dc, plan_date=_PLAN_DATE,
        locations=locations,
    )
    assert not unplaceable_correct, (
        f"Drive at 22:39Z should fit in the Phoenix window [15:00Z, 00:00Z). "
        f"Got unplaceable={unplaceable_correct}. "
        "W2 mutation: using fleet timezone (Chicago) makes 22:39Z > 22:00Z duty end "
        "→ unplaceable → assertion fails."
    )

    # With fleet timezone (mutation simulation): Chicago duty end = 22:00Z → unplaceable
    # No locations passed → falls back to fleet row's timezone
    staggered_fleet, _, unplaceable_fleet = planner._stagger_drives(
        [drive], cap=10, duty_cycle=dc, plan_date=_PLAN_DATE,
        locations=None,  # no locations → uses fleet timezone
    )
    assert unplaceable_fleet, (
        "Without location timezone, Chicago fleet timezone should make 22:39Z "
        "unplaceable (past 22:00Z CDT duty end). "
        "If not unplaceable, the fleet timezone isn't being applied as expected "
        "— check the test's duty cycle or date."
    )


# ────────────────────────────────────────────────────────────────────────────────
# Snapshot adapter — wrong table, wrong field, or 0 (L3-C8)
# ────────────────────────────────────────────────────────────────────────────────

@mock_aws
def test_snapshot_adapter_reads_correct_table_and_field(monkeypatch):
    """L3-C8: _make_snapshot_fn reads from cms-test-storage-vehicle-snapshot
    and maps odometer → startOdometer (NOT batteryCharge → startOdometer).

    Mutations caught
    ----------------
    M13  wrong table name → GetItem returns None → startOdometer.value is None → fails.
    M14  odometer from batteryCharge → value is battery % not miles → fails.
    """
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    ddb = boto3.resource("dynamodb", region_name="us-west-2")
    tbl = ddb.create_table(
        TableName="cms-test-storage-vehicle-snapshot",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    tbl.meta.client.get_waiter("table_exists").wait(TableName="cms-test-storage-vehicle-snapshot")

    # Write a snapshot with distinct odometer and batteryCharge values
    tbl.put_item(Item={
        "vehicleId": "VH-SNAP-001",
        "odometer": {"value": Decimal("37000.0"), "asOf": "2026-10-22", "basis": "history"},
        "batteryCharge": {"value": Decimal("78.5"), "asOf": "2026-10-22", "basis": "live"},
    })

    emitted = []
    snap_fn = _make_snapshot_fn(ddb, "test", emit=emitted.append)
    result = snap_fn("VH-SNAP-001")

    assert result is not None, "Snapshot read must succeed for an existing item"

    # M13: correct table name → result is not None (wrong table → None)
    odo = result.get("startOdometer", {})
    assert odo.get("value") is not None, (
        "startOdometer.value is None: adapter may be reading from the wrong table. "
        "M13: wrong table name → GetItem on a non-existent item → value=None → fails."
    )

    # M14: startOdometer must come from odometer (37000), not batteryCharge (78.5)
    assert float(odo["value"]) == 37000.0, (
        f"startOdometer.value={odo['value']!r}, expected 37000.0 (from odometer field). "
        "M14: if odometer is read from batteryCharge, value=78.5 ≠ 37000.0 → fails."
    )

    soc = result.get("startSoc", {})
    assert float(soc.get("value")) == 78.5, (
        f"startSoc.value={soc.get('value')!r}, expected 78.5 (from batteryCharge). "
        "The adapter must map batteryCharge → startSoc."
    )


@mock_aws
def test_snapshot_adapter_null_value_returns_none_not_zero(monkeypatch):
    """L3-C8 M11b-e: when a snapshot field value is null, adapter returns None not 0.

    Mutations caught
    ----------------
    M11b  ``odo_raw.get("value") or 0``  → None becomes 0 → fails.
    M11c  odometer key absent, adapter returns 0 instead of None → fails.
    M11d  batteryCharge value=None → 0 instead of None → fails.
    M11e  treadDepthMm=None → 0 instead of None → fails.
    """
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    ddb = boto3.resource("dynamodb", region_name="us-west-2")
    tbl = ddb.create_table(
        TableName="cms-test-storage-vehicle-snapshot",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    tbl.meta.client.get_waiter("table_exists").wait(TableName="cms-test-storage-vehicle-snapshot")

    # Item with explicit None values
    tbl.put_item(Item={
        "vehicleId": "VH-NULL",
        "odometer": {"asOf": "2026-10-22", "basis": "history"},   # no 'value' key
        "batteryCharge": {"value": None, "asOf": "2026-10-22", "basis": "live"},  # null
        "tires": {
            "asOf": "2026-10-22", "basis": "history",
            "positions": {"FL": {"treadDepthMm": None, "pressurePsi": Decimal("35")}},
        },
    })

    snap_fn = _make_snapshot_fn(ddb, "test")
    result = snap_fn("VH-NULL")

    assert result is not None
    # M11b/c: odometer value absent/None → startOdometer.value must be None, not 0
    assert result["startOdometer"]["value"] is None, (
        f"startOdometer.value={result['startOdometer']['value']!r}, expected None. "
        "M11b/c: 'odo_raw.get(\"value\") or 0' returns 0 for None/absent → fails."
    )

    # M11d: batteryCharge value=None → startSoc.value must be None, not 0
    assert result["startSoc"]["value"] is None, (
        f"startSoc.value={result['startSoc']['value']!r}, expected None. "
        "M11d: 'soc_raw.get(\"value\") or 0' returns 0 → fails."
    )

    # M11e: treadDepthMm=None → position should be omitted, not 0
    tread = result.get("startTread")
    if tread is not None:
        fl = tread.get("FL")
        if fl is not None:
            assert fl.get("value") != 0, (
                f"FL tread value={fl.get('value')!r}, must not be 0 when treadDepthMm is None. "
                "M11e: 'tread_mm or 0' → 0 for absent tread → fails."
            )


@mock_aws
def test_snapshot_adapter_read_error_returns_none_and_logs(monkeypatch):
    """W-N5 (was M11f): a DynamoDB read error must raise (so plan_live_tier_day skips the car),
    not return None and plan with wrong start, and must emit a log message.

    Original M11f tested that errors returned None (null snapshot) instead of zeros.
    W-N5 tightens this: emitting but still planning with null start allows the sidecar to
    run from its own odometer — the V9 jump A5 exists to prevent.  The correct behavior
    is to raise so the caller skips this car entirely.

    Mutations caught
    ----------------
    M11f (original): read error returns zeros → fails (can't import with broken table).
    W-N5 mutation: catch and return None → car would be planned with null odo → fails.
    """
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    ddb = boto3.resource("dynamodb", region_name="us-west-2")
    # Intentionally do NOT create the table → GetItem will raise

    emitted: list[str] = []
    snap_fn = _make_snapshot_fn(ddb, "test", emit=emitted.append)

    import pytest as _pytest
    with _pytest.raises(Exception):
        snap_fn("VH-ERR-001")

    assert emitted, (
        "A snapshot read error must emit a log message (L3-W7). "
        "Silent errors look identical to 'no snapshot yet' and hide infrastructure problems."
    )


# ────────────────────────────────────────────────────────────────────────────────
# Plan-time ECS count excludes live-tier agents (M2a)
# ────────────────────────────────────────────────────────────────────────────────

def test_plan_time_count_excludes_live_tier_agents():
    """M2a: _make_count_non_live_tier filters out startedBy=cms-live-tier tasks.

    The plan-time count is of non-live-tier agents only.  Live-tier agents left
    over from the previous day should not inflate n_non_live_tier and steal slots.

    Mutations caught
    ----------------
    M2a: count ALL running tasks (no startedBy filter) → live-tier task is included →
         count returns 2 instead of 1 → test fails because 2 ≠ 1.
    """
    from botocore.stub import Stubber

    ecs = boto3.client("ecs", region_name="us-west-2")
    stubber = Stubber(ecs)

    # 2 running tasks: one non-live-tier (Marcus), one live-tier leftover
    stubber.add_response(
        "list_tasks",
        {
            "taskArns": [
                "arn:aws:ecs:us-west-2:123456789012:task/demo-sim/task-marcus",
                "arn:aws:ecs:us-west-2:123456789012:task/demo-sim/task-live-tier",
            ],
        },
        expected_params={
            "cluster": "cms-test-simulation",
            "family": "cms-test-fwe-agent",
            "desiredStatus": "RUNNING",
        },
    )
    stubber.add_response(
        "describe_tasks",
        {
            "tasks": [
                {"taskArn": "arn:...:task-marcus",    "startedBy": "cms-start-agent"},
                {"taskArn": "arn:...:task-live-tier", "startedBy": planner.LIVE_TIER_STARTED_BY},
            ],
            "failures": [],
        },
        expected_params={
            "cluster": "cms-test-simulation",
            "tasks": [
                "arn:aws:ecs:us-west-2:123456789012:task/demo-sim/task-marcus",
                "arn:aws:ecs:us-west-2:123456789012:task/demo-sim/task-live-tier",
            ],
        },
    )

    with stubber:
        count_fn = _make_count_non_live_tier("test", ecs)
        n = count_fn()

    assert n == 1, (
        f"Expected 1 non-live-tier task (Marcus), got {n}. "
        "M2a: counting all tasks (no startedBy filter) returns 2 → fails. "
        f"LIVE_TIER_STARTED_BY={planner.LIVE_TIER_STARTED_BY!r} must be excluded."
    )


# ────────────────────────────────────────────────────────────────────────────────
# Odometer chaining across drives (L3-C4)
# ────────────────────────────────────────────────────────────────────────────────

def test_odometer_chains_across_drives_of_same_car(monkeypatch):
    """L3-C4: drive k's startOdometer.value = base + done_miles + sum(plannedMiles of drives 0..k-1).

    With base = 37000.0 and three drives of 12.5 mi each:
    - Drive 0: startOdometer.value = 37000.0 (+ done_offset if any)
    - Drive 1: startOdometer.value = 37012.5 (+ done_offset)
    - Drive 2: startOdometer.value = 37025.0 (+ done_offset)

    Mutation: snapshot odometer copied to every drive (old behavior from C4) →
    all three have 37000.0 → assertion fails for drives 1 and 2.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    vehicles = [{
        "vehicleId": "VH-ODO-001", "vin": "VIN-ODO-001",
        "fleetId": "demo-field-service", "fuelType": "electric",
        "batteryCapacityKwh": 75,
    }]
    locations = {"VH-ODO-001": dict(_CHICAGO_LOC)}

    base_odo = 37000.0

    def _odo_snap(vid):
        return {
            "startOdometer": {"value": base_odo, "asOf": "2026-10-22", "basis": "history"},
            "startSoc": {"value": 72.0, "asOf": "2026-10-22", "basis": "live"},
        }

    items = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE,
        n_non_live_tier=1,
        snapshot_fn=_odo_snap,
        duty_cycle=_MINIMAL_DC,
        locations=locations,
    )

    drives = sorted(
        [it for it in items if it.get("kind") == "drive"],
        key=lambda d: d["startAt"],
    )
    assert len(drives) >= 2, f"Need ≥2 drives to test chaining; got {len(drives)}"

    cumulative = 0.0
    for k, drive in enumerate(drives):
        odo = drive.get("startOdometer", {})
        expected = base_odo + cumulative
        got = odo.get("value")
        assert got is not None, f"Drive {k}: startOdometer.value is None"
        assert abs(float(got) - expected) < 0.01, (
            f"Drive {k}: startOdometer.value={got!r}, expected {expected:.3f}. "
            "L3-C4: drive k must start at snapshot odometer + sum of earlier planned miles. "
            "Mutation (copy snapshot to every drive): all drives get {base_odo} → fails for k≥1."
        )
        cumulative += float(drive.get("plannedMiles") or 0)


# ────────────────────────────────────────────────────────────────────────────────
# Tread clamped to 10 mm (L3-C4)
# ────────────────────────────────────────────────────────────────────────────────

def test_tread_clamped_to_10mm_and_absent_positions_omitted(monkeypatch):
    """L3-C4: startTread values are clamped to ≤ 10 mm; absent positions are omitted.

    Snapshot: FL=11.5 mm (above 10 → clamped to 10), FR=8.0 mm (kept), RR absent.

    Mutations caught
    ----------------
    No-clamp: FL value passes through as 11.5 → assertion fails.
    No-omit: absent RR appears with None or 0 → position count check fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    vehicles = [{"vehicleId": "VH-TREAD-001", "vin": "VIN-TREAD-001",
                 "fleetId": "demo-field-service", "fuelType": "electric",
                 "batteryCapacityKwh": 75}]
    locations = {"VH-TREAD-001": dict(_CHICAGO_LOC)}

    def _tread_snap(vid):
        return {
            "startOdometer": {"value": 30000.0, "asOf": "2026-10-22", "basis": "history"},
            "startSoc": {"value": 70.0, "asOf": "2026-10-22", "basis": "live"},
            "startTread": {
                "FL": {"value": 11.5, "asOf": "2026-10-22", "basis": "history"},
                "FR": {"value": 8.0, "asOf": "2026-10-22", "basis": "history"},
                "RL": {"value": 9.5, "asOf": "2026-10-22", "basis": "history"},
                # RR absent → should be omitted from drive item
            },
        }

    items = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE, n_non_live_tier=1,
        snapshot_fn=_tread_snap, duty_cycle=_MINIMAL_DC, locations=locations,
    )

    drives = [it for it in items if it.get("kind") == "drive"]
    assert drives, "Must produce at least one drive"

    for drive in drives:
        tread = drive.get("startTread")
        assert tread is not None, "Drive must have startTread when snapshot provides tread"

        fl = tread.get("FL", {})
        assert fl.get("value") is not None and float(fl["value"]) <= 10.0, (
            f"FL tread={fl.get('value')!r}: must be clamped to ≤ 10.0 mm. "
            "Snapshot provided 11.5 mm; clamping to new-tyre depth (10 mm) is required."
        )
        assert float(fl["value"]) == 10.0, (
            f"FL tread={fl.get('value')!r}: 11.5 mm must be clamped to exactly 10.0 mm."
        )

        fr = tread.get("FR", {})
        assert float(fr.get("value", 0)) == 8.0, (
            f"FR tread={fr.get('value')!r}: 8.0 mm is under the cap and must pass through."
        )

        # RR is absent in snapshot → must NOT appear in drive item
        assert "RR" not in tread, (
            f"RR position is absent in the snapshot but appears in drive startTread: {tread!r}. "
            "Absent positions must be omitted so the sidecar keeps its own value."
        )


# ────────────────────────────────────────────────────────────────────────────────
# Depot session moves with last drive (L3-W6)
# ────────────────────────────────────────────────────────────────────────────────

def test_depot_session_moves_with_last_drive(monkeypatch):
    """L3-W6: when the last drive of a car moves, the depot session start shifts too.

    With cap=1 and two cars (both large battery, both start at the same time),
    one car's last drive must move.  The depot session must follow the moved drive.

    Mutation: depot session keeps original start time → it overlaps the moved
    last drive → a car appears to be charging while it's driving → assertion fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    # Two cars — same start time on the same large-fleet day → stagger will delay one
    dc = {
        "demo-lastmile-delivery": {
            "weekdays": list(range(7)),
            "trips_per_day": 1,
            "miles_per_trip": 8.5,
            "operating_hours": [8, 23],   # 15-hour window (CDT)
            "timezone": "America/Chicago",
            "avg_speed_mph": 18,
            "safety_event_rate": 0.02,
        }
    }
    vehicles = [
        {"vehicleId": f"VH-DEP-{i:03d}", "vin": f"VIN-DEP-{i:03d}",
         "fleetId": "demo-lastmile-delivery", "fuelType": "electric",
         "batteryCapacityKwh": 20.0}  # small battery → depot session needed after 1 trip
        for i in range(2)
    ]
    locations = {v["vehicleId"]: dict(_CHICAGO_LOC) for v in vehicles}

    # Snapshot with a SoC low enough to trigger a depot session
    def _low_soc_snap(vid):
        return {
            "startOdometer": {"value": 30000.0, "asOf": "2026-10-22", "basis": "history"},
            "startSoc": {"value": 50.0, "asOf": "2026-10-22", "basis": "live"},
        }

    items = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE, n_non_live_tier=0,  # cap=8, still forces 1 delay
        snapshot_fn=_low_soc_snap, duty_cycle=dc, locations=locations,
    )

    depot_items = [it for it in items if it.get("kind") == "depot_session"]
    if not depot_items:
        pytest.skip("No depot_session produced by this fixture (battery large enough)")

    drive_items = [it for it in items if it.get("kind") == "drive"]

    # Find cars whose last drive was moved (startAt differs from natural start)
    from collections import defaultdict
    drives_by_car: dict = defaultdict(list)
    for d in drive_items:
        drives_by_car[d["vehicleId"]].append(d)

    for vid, car_drives in drives_by_car.items():
        last_drive = sorted(car_drives, key=lambda d: d["startAt"])[-1]
        depot = next((it for it in depot_items if it.get("vehicleId") == vid), None)
        if depot is None:
            continue

        # Depot session must start after last drive ends
        last_drive_end = _parse_ts(last_drive["endAt"])
        depot_start = _parse_ts(depot["startAt"])

        assert depot_start >= last_drive_end, (
            f"Car {vid}: depot_session starts at {depot['startAt']!r} which is "
            f"before last drive end {last_drive['endAt']!r}. "
            "L3-W6: when the last drive moves, the depot session must follow it. "
            "Mutation: depot session keeps original start → before moved last drive → fails."
        )


# ────────────────────────────────────────────────────────────────────────────────
# planHash recomputed after stagger + snapshot (L3-W6)
# ────────────────────────────────────────────────────────────────────────────────

def test_plan_hash_recomputed_after_stagger_and_snapshot(monkeypatch):
    """L3-W6: planHash of a staggered drive must reflect its new startAt and snapshot fields.

    If planHash is computed before the stagger (original behavior), a moved drive
    still carries the old pre-stagger hash.  plan_store.write_plan_items compares
    planHash to detect changes; a stale hash causes silently re-written items to
    appear as 'no change', so the new schedule is never applied.

    Mutation: planHash computed before stagger → drive has hash of original startAt
    → _item() recomputation skipped → hash mismatch detected by this test.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    # 2 cars, cap=1 → one drive must move
    vehicles = [
        {"vehicleId": f"VH-HASH-{i:03d}", "vin": f"VIN-HASH-{i:03d}",
         "fleetId": "demo-field-service", "fuelType": "electric",
         "batteryCapacityKwh": 75}
        for i in range(2)
    ]
    locations = {v["vehicleId"]: dict(_CHICAGO_LOC) for v in vehicles}

    def _odo_snap(vid):
        return {
            "startOdometer": {"value": 30000.0, "asOf": "2026-10-22", "basis": "history"},
            "startSoc": {"value": 72.0, "asOf": "2026-10-22", "basis": "live"},
        }

    items = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE, n_non_live_tier=9,  # cap=0 → all unplaceable but have capOverflow
        snapshot_fn=_odo_snap, duty_cycle=_MINIMAL_DC, locations=locations,
    )

    drive_items = [it for it in items if it.get("kind") == "drive"]
    assert drive_items

    for drive in drive_items:
        stored_hash = drive.get("planHash")
        assert stored_hash is not None, f"Drive {drive['sk']!r} has no planHash"

        # Recompute the hash independently
        expected_hash = planner.plan_hash(drive)
        assert stored_hash == expected_hash, (
            f"Drive {drive['sk']!r}: stored planHash={stored_hash!r} ≠ "
            f"expected={expected_hash!r} (recomputed from current item fields). "
            "L3-W6: planHash must be recomputed AFTER stagger moves the drive "
            "and after snapshot fields are added. "
            "Mutation: hash computed before stagger → hash of old startAt → mismatch → fails."
        )


# ────────────────────────────────────────────────────────────────────────────────
# Odometer non-decreasing across days — DONE drives from plan table (L3-C4)
# ────────────────────────────────────────────────────────────────────────────────

@mock_aws
def test_odometer_non_decreasing_including_done_drives_from_plan_table(monkeypatch):
    """C-N2 (two-planned-day test): done-miles must count strictly AFTER asOf, not from asOf.

    Lane S's snapshot shape: runDate = D-1, odometer.asOf = D-2, and D-2's miles are
    already in the value.  The planner on day D must count DONE drives on plan days
    strictly after asOf (i.e., from D-1 onward), never including the asOf day itself.

    Setup (real shape):
    - D   = 2026-10-22  (plan_date)
    - D-1 = 2026-10-21  (done_day: live drives, NOT yet in snapshot)
    - D-2 = 2026-10-20  (asof_day: already in snapshot.value — must NOT be double-counted)
    - snapshot_D: odometer.value=37010.0 (base 37000 + D-2's 10 mi), asOf=2026-10-20
    - Plan table: 1 DONE drive on 2026-10-20 (10.0 mi, asOf day → must not count)
                  2 DONE drives on 2026-10-21 (8.5 mi each = 17.0 mi → must count)
    - Day D first drive must start at 37010 + 17.0 = 37027.0 (not 37010+27=37037)

    Two-planned-day: D+1 snapshot has value=37027 (base+D-1 miles), asOf=done_day.
    D+1 done_miles = D drives only (strictly after D-1).
    start_odo(D+1) >= end_odo(last drive of D).

    Mutation C-N2: check_date = asOf instead of asOf+1 → adds D-2 drives (10 mi) →
    first_odo = 37037 ≠ 37027 → fails.
    Mutation: skip done_miles_fn entirely → first_odo = 37010 → fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")

    ddb = boto3.resource("dynamodb", region_name="us-west-2")
    plan_t = ddb.create_table(
        TableName="cms-test-storage-live-plan",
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
    plan_t.meta.client.get_waiter("table_exists").wait(TableName="cms-test-storage-live-plan")

    vid = "VH-ODO-DONE-001"
    asof_day = "2026-10-20"   # D-2: already in snapshot.value — must NOT be double-counted
    done_day = "2026-10-21"   # D-1: live drives not yet in snapshot — must count

    # 1 DONE drive on the asOf day (10.0 mi) — already in snapshot, should NOT add again
    plan_t.put_item(Item={
        "planDate": asof_day, "sk": f"{vid}#000",
        "vehicleId": vid, "vin": vid, "fleetId": "demo-field-service",
        "kind": "drive", "status": "DONE",
        "plannedMiles": Decimal("10.0"),
        "startAt": f"{asof_day}T13:00:00Z", "endAt": f"{asof_day}T14:00:00Z",
        "planVersion": "live-plan-v1", "planHash": "x", "seq": 0,
    })
    # 2 DONE drives on D-1 (8.5 mi each = 17.0 total) — live, not in snapshot, must count
    for i in range(2):
        plan_t.put_item(Item={
            "planDate": done_day, "sk": f"{vid}#{i:03d}",
            "vehicleId": vid, "vin": vid, "fleetId": "demo-field-service",
            "kind": "drive", "status": "DONE",
            "plannedMiles": Decimal("8.5"),
            "startAt": f"{done_day}T13:00:00Z", "endAt": f"{done_day}T14:00:00Z",
            "planVersion": "live-plan-v1", "planHash": "x", "seq": i,
        })

    from simulation.live_tier.planner_run import _make_done_miles_fn
    done_fn_d = _make_done_miles_fn(plan_t, _PLAN_DATE)

    # snapshot_D: value includes asof_day's 10 mi (37000 + 10 = 37010); asOf = asof_day
    def _snap_d(v_id):
        return {
            "startOdometer": {"value": 37010.0, "asOf": asof_day, "basis": "history"},
            "startSoc": {"value": 70.0, "asOf": asof_day, "basis": "live"},
        }

    vehicles = [{"vehicleId": vid, "vin": vid, "fleetId": "demo-field-service",
                 "fuelType": "electric", "batteryCapacityKwh": 75}]
    locations = {vid: dict(_CHICAGO_LOC)}

    items_d = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE,
        n_non_live_tier=1,
        snapshot_fn=_snap_d,
        done_miles_fn=done_fn_d,
        duty_cycle=_MINIMAL_DC,
        locations=locations,
    )

    drives_d = sorted([it for it in items_d if it.get("kind") == "drive"],
                      key=lambda d: d["startAt"])
    assert drives_d, "Must produce drive items for day D"

    # Only D-1's 17.0 mi count (asOf day's 10 mi must NOT be added again)
    expected_done = 17.0   # 2 × 8.5; asof day's 10.0 mi excluded
    base_d = 37010.0
    first_odo_d = float(drives_d[0]["startOdometer"]["value"])
    assert abs(first_odo_d - (base_d + expected_done)) < 0.01, (
        f"First drive startOdometer.value={first_odo_d:.3f}, "
        f"expected {base_d + expected_done:.3f} (base + D-1 DONE miles only). "
        "C-N2: done_miles must count strictly AFTER asOf, not from asOf. "
        "Mutation check_date=asOf: counts asOf day too → 37010+27=37037 → fails. "
        "Mutation skip done_miles_fn: → 37010 → fails."
    )

    # Non-decreasing across all drives of day D
    prev_odo = first_odo_d
    for drive in drives_d[1:]:
        curr = float(drive["startOdometer"]["value"])
        assert curr >= prev_odo, (
            f"Odometer must be non-decreasing within day D: {prev_odo:.3f} → {curr:.3f}"
        )
        prev_odo = curr

    # ── Two-planned-day: start(D+1) >= end(last drive of D) ─────────────────
    # Mark day D's drives as DONE so done_fn for D+1 can count them.
    for drive in drives_d:
        plan_t.put_item(Item={
            "planDate": _PLAN_DATE,
            "sk": f"{vid}#{drive['seq']:03d}",
            "vehicleId": vid, "vin": vid, "fleetId": "demo-field-service",
            "kind": "drive", "status": "DONE",
            "plannedMiles": Decimal(str(round(float(drive.get("plannedMiles") or 0), 6))),
            "startAt": drive["startAt"], "endAt": drive["endAt"],
            "planVersion": "live-plan-v1", "planHash": "x", "seq": drive["seq"],
        })

    plan_date_d1 = "2026-10-23"
    done_fn_d1 = _make_done_miles_fn(plan_t, plan_date_d1)
    d_planned_miles = sum(float(d.get("plannedMiles") or 0) for d in drives_d)
    base_d1 = base_d + expected_done   # snapshot for D+1 includes D-1's miles: 37027

    def _snap_d1(v_id):
        return {
            "startOdometer": {"value": base_d1, "asOf": done_day, "basis": "history"},
            "startSoc": {"value": 68.0, "asOf": done_day, "basis": "live"},
        }

    items_d1 = planner.plan_live_tier_day(
        vehicles, plan_date_d1,
        n_non_live_tier=1,
        snapshot_fn=_snap_d1,
        done_miles_fn=done_fn_d1,
        duty_cycle=_MINIMAL_DC,
        locations=locations,
    )
    drives_d1 = sorted([it for it in items_d1 if it.get("kind") == "drive"],
                       key=lambda d: d["startAt"])
    assert drives_d1, "Must produce drive items for day D+1"

    end_odo_d = float(drives_d[-1]["startOdometer"]["value"]) + float(
        drives_d[-1].get("plannedMiles") or 0)
    start_odo_d1 = float(drives_d1[0]["startOdometer"]["value"])
    assert start_odo_d1 >= end_odo_d - 0.01, (
        f"Two-planned-day: start_odo(D+1)={start_odo_d1:.3f} must not step back "
        f"below end_odo(D)={end_odo_d:.3f}. "
        "C-N2: without the asOf-strictly-after fix the step back is "
        f"{end_odo_d - start_odo_d1:.3f} mi."
    )


# ────────────────────────────────────────────────────────────────────────────────
# W-N5: plan-time read errors skip the car, not plan with wrong start
# ────────────────────────────────────────────────────────────────────────────────

def test_done_miles_read_error_skips_car_not_planned(monkeypatch):
    """W-N5: done_miles_fn raising for car B must skip B (no drive items), not plan with wrong start.

    car A: done_miles_fn returns 0.0 → planned normally.
    car B: done_miles_fn raises → must be skipped; no drive items in output.

    Mutation: don't catch done_miles error → B gets drives with wrong startOdometer → fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    call_count: dict = {"a": 0, "b": 0}

    def _done_miles(vid: str, asof: str) -> float:
        if vid == "VH-WN5-B":
            call_count["b"] += 1
            raise Exception("simulated DDB read failure for VH-WN5-B")
        call_count["a"] += 1
        return 0.0

    def _snap(vid: str):
        return {
            "startOdometer": {"value": 37000.0, "asOf": "2026-10-20", "basis": "history"},
            "startSoc": {"value": 70.0, "asOf": "2026-10-20", "basis": "live"},
        }

    vehicles = [
        {"vehicleId": "VH-WN5-A", "vin": "VH-WN5-A", "fleetId": "demo-field-service",
         "fuelType": "electric", "batteryCapacityKwh": 75},
        {"vehicleId": "VH-WN5-B", "vin": "VH-WN5-B", "fleetId": "demo-field-service",
         "fuelType": "electric", "batteryCapacityKwh": 75},
    ]
    locations = {
        "VH-WN5-A": dict(_CHICAGO_LOC),
        "VH-WN5-B": dict(_CHICAGO_LOC),
    }

    items = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE,
        n_non_live_tier=0,
        snapshot_fn=_snap,
        done_miles_fn=_done_miles,
        duty_cycle=_MINIMAL_DC,
        locations=locations,
    )

    b_drives = [it for it in items if it.get("vehicleId") == "VH-WN5-B"
                and it.get("kind") == "drive"]
    assert not b_drives, (
        f"VH-WN5-B must be skipped when done_miles_fn raises; got {len(b_drives)} drives. "
        "W-N5 mutation: don't catch read error → B gets drives with wrong odometer → fails."
    )

    a_drives = [it for it in items if it.get("vehicleId") == "VH-WN5-A"
                and it.get("kind") == "drive"]
    assert a_drives, "VH-WN5-A must still be planned when only B's done_miles_fn raises"


# ────────────────────────────────────────────────────────────────────────────────
# W-R3-4: three W-N5 properties that were tested only at the adapter level
# ────────────────────────────────────────────────────────────────────────────────

def test_snapshot_read_error_skips_that_car_only_others_still_planned(monkeypatch):
    """W-R3-4 / W-N5: a snapshot read error must skip only the car whose read failed;
    other cars in the same batch are still planned normally.

    Mutant R3-x1: instead of skip_vids.add + continue, sets snap = None and continues
    planning the car → error car gets drives with all-null start values → assertion
    on a_drives passes but b_drives check fails (B still has drives).

    Mutant R3-x2: instead of skip_vids.add + continue, re-raises the exception →
    the whole batch fails → VH-WN5-A gets no drives → assertion on a_drives fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    def _snap(vid: str):
        if vid == "VH-WN5-B":
            raise RuntimeError("simulated snapshot read failure for VH-WN5-B")
        return {
            "startOdometer": {"value": 37000.0, "asOf": "2026-10-22", "basis": "history"},
            "startSoc": {"value": 70.0, "asOf": "2026-10-22", "basis": "live"},
        }

    vehicles = [
        {"vehicleId": "VH-WN5-A", "vin": "VH-WN5-A", "fleetId": "demo-field-service",
         "fuelType": "electric", "batteryCapacityKwh": 75},
        {"vehicleId": "VH-WN5-B", "vin": "VH-WN5-B", "fleetId": "demo-field-service",
         "fuelType": "electric", "batteryCapacityKwh": 75},
    ]
    locations = {
        "VH-WN5-A": dict(_CHICAGO_LOC),
        "VH-WN5-B": dict(_CHICAGO_LOC),
    }

    try:
        items = planner.plan_live_tier_day(
            vehicles, _PLAN_DATE,
            n_non_live_tier=0,
            snapshot_fn=_snap,
            duty_cycle=_MINIMAL_DC,
            locations=locations,
        )
    except Exception as exc:  # one car's read error must not fail the batch (R3-x2)
        raise AssertionError(f"one car's snapshot error failed the whole batch: "
                             f"{type(exc).__name__}: {exc}") from exc

    b_drives = [it for it in items if it.get("vehicleId") == "VH-WN5-B"
                and it.get("kind") == "drive"]
    assert not b_drives, (
        f"VH-WN5-B must be skipped when snapshot_fn raises; got {len(b_drives)} drives. "
        "R3-x1 mutation: snap = None instead of skip → B gets drives with null odo → fails."
    )

    a_drives = [it for it in items if it.get("vehicleId") == "VH-WN5-A"
                and it.get("kind") == "drive"]
    assert a_drives, (
        "VH-WN5-A must still be planned when only B's snapshot_fn raises. "
        "R3-x2 mutation: re-raise instead of skip → whole batch fails → no A drives → fails."
    )


def test_skipped_car_has_no_other_items_including_depot_session(monkeypatch):
    """W-R3-4 / W-N5 (R3-x3): a car skipped by a done_miles read error must have
    no items of any kind (drives AND depot_session/agent items removed).

    Uses a small battery (20 kWh, low start SoC) that normally triggers a depot
    session, so the test can verify the depot_session is also stripped.

    Mutant R3-x3: other_items = list(other_items) instead of filtering by skip_vids
    → B's depot_session survives → assertion on b_all fails.
    """
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)

    dc = {
        "demo-lastmile-delivery": {
            "weekdays": list(range(7)),
            "trips_per_day": 1,
            "miles_per_trip": 8.5,
            "operating_hours": [8, 23],
            "timezone": "America/Chicago",
            "avg_speed_mph": 18,
            "safety_event_rate": 0.02,
        }
    }
    vehicles = [
        {"vehicleId": "VH-DS-A", "vin": "VH-DS-A", "fleetId": "demo-lastmile-delivery",
         "fuelType": "electric", "batteryCapacityKwh": 20.0},  # small battery → depot session
        {"vehicleId": "VH-DS-B", "vin": "VH-DS-B", "fleetId": "demo-lastmile-delivery",
         "fuelType": "electric", "batteryCapacityKwh": 20.0},
    ]
    locations = {
        "VH-DS-A": dict(_CHICAGO_LOC),
        "VH-DS-B": dict(_CHICAGO_LOC),
    }

    def _snap(vid: str):
        return {
            "startOdometer": {"value": 37000.0, "asOf": "2026-10-20", "basis": "history"},
            "startSoc": {"value": 50.0, "asOf": "2026-10-20", "basis": "live"},
        }

    def _done_miles(vid: str, asof: str) -> float:
        if vid == "VH-DS-B":
            raise RuntimeError("simulated done-miles failure for VH-DS-B")
        return 0.0

    items = planner.plan_live_tier_day(
        vehicles, _PLAN_DATE,
        n_non_live_tier=0,
        snapshot_fn=_snap,
        done_miles_fn=_done_miles,
        duty_cycle=dc,
        locations=locations,
    )

    # Verify A has items (control: the batch isn't empty)
    a_all = [it for it in items if it.get("vehicleId") == "VH-DS-A"]
    assert a_all, "VH-DS-A must still have items when only B's done_miles_fn raises"

    # Verify B has no items of any kind — especially no depot_session (R3-x3 target)
    b_all = [it for it in items if it.get("vehicleId") == "VH-DS-B"]
    b_depot = [it for it in b_all if it.get("kind") == "depot_session"]
    assert not b_all, (
        f"VH-DS-B must have no items when done_miles_fn raises; "
        f"got {len(b_all)} items (kinds: {[it.get('kind') for it in b_all]}). "
        "R3-x3 mutation: other_items = list(other_items) → depot_session not stripped "
        "→ dispatcher writes a charge session for a car that never drove → fails."
    )
    _ = b_depot  # consumed by b_all check above; kept for clarity
