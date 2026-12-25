# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for live_tier/planner_run.py — task 6.2 (planner runner).

Mutation log (recorded in /tmp/2026-10-04-cms-adp-convergence-stage2-g6-a4mut/):
  M1  skip the live-interval check              → test_no_live_interval_skips_and_counts
  M2  treat pending bookings as settled         → test_rental_unsettled_counts_bookings_unavailable
"""
from __future__ import annotations

import os
import sys
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

# ── path setup ────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)         # …/live_tier
_SIM = os.path.dirname(_LIVE_TIER)          # …/simulation
_SERVICES = os.path.dirname(_SIM)           # …/services

if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

from simulation.live_tier.planner_run import run_planner  # noqa: E402

# ── Test constants ─────────────────────────────────────────────────────────────

# Tuesday — active for weekdays=[0,1,2,3,4,5] and weekdays=[0,1,2,3,4].
_PLAN_DATE = "2026-10-06"

# Minimal duty cycle: only what the tests exercise, bypassing SHA256 check.
_DUTY_CYCLE = {
    "demo-lastmile-delivery": {
        "weekdays": [0, 1, 2, 3, 4, 5],
        "trips_per_day": 2,
        "miles_per_trip": 8.5,
        "operating_hours": [7, 19],
        "timezone": "America/Chicago",
        "avg_speed_mph": 18,
        "safety_event_rate": 0.02,
    },
    "demo-field-service": {
        "weekdays": [0, 1, 2, 3, 4],
        "trips_per_day": 2,
        "miles_per_trip": 12.5,
        "operating_hours": [8, 17],
        "timezone": "America/Chicago",
        "avg_speed_mph": 28,
        "safety_event_rate": 0.015,
    },
    "demo-rental-carshare": {
        "days_per_week": 5,
        "trips_per_day": 2,
        "miles_per_trip": 25,
        "operating_hours": [8, 22],
        "timezone": "America/Chicago",
        "avg_speed_mph": 30,
        "safety_event_rate": 0.03,
    },
}


# ── Stub booking source ────────────────────────────────────────────────────────

class _StubBookings:
    """Controllable booking stub; never issues any Athena query."""

    def __init__(self, return_value=None) -> None:
        self.prefetch_calls: list[tuple] = []
        self._return = return_value

    def prefetch(self, fleet_id, plan_date) -> None:
        self.prefetch_calls.append((fleet_id, plan_date))

    def bookings_for(self, vin, plan_date):
        return self._return


# ── DynamoDB fixtures ─────────────────────────────────────────────────────────

@pytest.fixture()
def fake_creds(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture()
def tables(fake_creds):
    """Create all four DynamoDB tables inside a single moto context."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")

        plan_t = ddb.create_table(
            TableName="cms-test-live-plan",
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
        cov_t = ddb.create_table(
            TableName="cms-test-coverage",
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "coverageKey", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "coverageKey", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        veh_t = ddb.create_table(
            TableName="cms-test-vehicles",
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"}
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        loc_t = ddb.create_table(
            TableName="cms-test-locations",
            KeySchema=[
                {"AttributeName": "fleetId", "KeyType": "HASH"},
                {"AttributeName": "locationId", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "fleetId", "AttributeType": "S"},
                {"AttributeName": "locationId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield plan_t, cov_t, veh_t, loc_t


# ── Table helpers ─────────────────────────────────────────────────────────────

def _roster(plan_t, vehicle_id, vin, fleet_id, mode):
    plan_t.put_item(Item={
        "planDate": "roster",
        "sk": vehicle_id,
        "vehicleId": vehicle_id,
        "vin": vin,
        "fleetId": fleet_id,
        "mode": mode,
    })


def _coverage(cov_t, vehicle_id, from_date="2026-10-01"):
    cov_t.put_item(Item={
        "vehicleId": vehicle_id,
        "coverageKey": f"live#{from_date}",
        "fromDate": from_date,
        # No untilDate → open interval
    })


def _vehicle(veh_t, vehicle_id, vin, fleet_id, location_id,
             fuel_type="electric", kwh=Decimal("75")):
    veh_t.put_item(Item={
        "vehicleId": vehicle_id,
        "vin": vin,
        "fleetId": fleet_id,
        "locationId": location_id,
        "fuelType": fuel_type,
        "batteryCapacityKwh": kwh,
    })


def _location(loc_t, fleet_id, location_id):
    loc_t.put_item(Item={
        "fleetId": fleet_id,
        "locationId": location_id,
        "latitude": Decimal("41.88"),
        "longitude": Decimal("-87.63"),
        "timeZone": "America/Chicago",
    })


def _run(tables, bookings_source=None, emit=None):
    plan_t, cov_t, veh_t, loc_t = tables
    return run_planner(
        _PLAN_DATE,
        plan_table=plan_t,
        coverage_table=cov_t,
        vehicles_table=veh_t,
        locations_table=loc_t,
        bookings_source=bookings_source or _StubBookings(),
        duty_cycle=_DUTY_CYCLE,
        emit=emit or (lambda _: None),
    )


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_two_live_vehicles_produce_items(tables):
    """FWE and MQTT-direct vehicles (vehicleId != vin) each produce plan items."""
    plan_t, cov_t, veh_t, loc_t = tables

    # FWE vehicle: vehicleId ≠ vin
    _roster(plan_t, "V-001", "VIN-001", "demo-lastmile-delivery", "fwe")
    _coverage(cov_t, "V-001")
    _vehicle(veh_t, "V-001", "VIN-001", "demo-lastmile-delivery", "loc-lm")
    _location(loc_t, "demo-lastmile-delivery", "loc-lm")

    # MQTT-direct vehicle: vehicleId ≠ vin
    _roster(plan_t, "V-002", "VIN-002", "demo-field-service", "mqtt_direct")
    _coverage(cov_t, "V-002")
    _vehicle(veh_t, "V-002", "VIN-002", "demo-field-service", "loc-fs")
    _location(loc_t, "demo-field-service", "loc-fs")

    summary = _run(tables)

    assert summary["vehicles_planned"] == 2
    assert summary["items"] > 0, "expected at least one written plan item"
    assert summary["plan_errors"] == 0


def test_rerun_writes_zero_new_items(tables):
    """Re-planning an already-written day writes 0 new items (idempotent)."""
    plan_t, cov_t, veh_t, loc_t = tables

    _roster(plan_t, "V-001", "VIN-001", "demo-lastmile-delivery", "mqtt_direct")
    _coverage(cov_t, "V-001")
    _vehicle(veh_t, "V-001", "VIN-001", "demo-lastmile-delivery", "loc-lm")
    _location(loc_t, "demo-lastmile-delivery", "loc-lm")

    first = _run(tables)
    assert first["items"] > 0, "first run must produce items"

    second = _run(tables)
    # All items already exist with same planHash → written == 0.
    assert second["items"] == 0, "second run must write 0 new items"
    assert second["vehicles_planned"] == 1


def test_no_live_interval_skips_and_counts(tables):
    """Mutation caught: skip the coverage check → not_live remains 0.
    A roster entry with no live-coverage row is counted as not_live."""
    plan_t, cov_t, veh_t, loc_t = tables

    # Vehicle in roster but NO coverage row → not_live.
    _roster(plan_t, "V-NO-COV", "VIN-NO-COV", "demo-lastmile-delivery", "mqtt_direct")
    _vehicle(veh_t, "V-NO-COV", "VIN-NO-COV", "demo-lastmile-delivery", "loc-lm")
    _location(loc_t, "demo-lastmile-delivery", "loc-lm")

    # Live vehicle for comparison (confirms loop continues).
    _roster(plan_t, "V-LIVE", "VIN-LIVE", "demo-lastmile-delivery", "mqtt_direct")
    _coverage(cov_t, "V-LIVE")
    _vehicle(veh_t, "V-LIVE", "VIN-LIVE", "demo-lastmile-delivery", "loc-lm")

    summary = _run(tables)

    assert summary["not_live"] == 1
    assert summary["vehicles_planned"] == 1, "the live vehicle still planned"


def test_rental_unsettled_bookings_counts_bookings_unavailable(tables):
    """Mutation caught: pass None bookings as settled → no BookingsUnavailable raised.
    bookings_for returning None → BookingsUnavailable → counted, loop continues."""
    plan_t, cov_t, veh_t, loc_t = tables

    _roster(plan_t, "V-RENTAL", "VIN-RENTAL", "demo-rental-carshare", "mqtt_direct")
    _coverage(cov_t, "V-RENTAL")
    _vehicle(veh_t, "V-RENTAL", "VIN-RENTAL", "demo-rental-carshare", "loc-rs")
    _location(loc_t, "demo-rental-carshare", "loc-rs")

    # _StubBookings(None) → bookings_for returns None → unsettled day.
    summary = _run(tables, bookings_source=_StubBookings(return_value=None))

    assert summary["bookings_unavailable"] == 1
    assert summary["items"] == 0
    assert summary["vehicles_planned"] == 0


def test_missing_location_does_not_stop_other_vehicle(tables):
    """A vehicle whose location row is absent is counted no_location;
    the other vehicle in the roster is still planned."""
    plan_t, cov_t, veh_t, loc_t = tables

    # Vehicle 1: location row absent → no_location.
    _roster(plan_t, "V-NO-LOC", "VIN-NO-LOC", "demo-lastmile-delivery", "mqtt_direct")
    _coverage(cov_t, "V-NO-LOC")
    _vehicle(veh_t, "V-NO-LOC", "VIN-NO-LOC", "demo-lastmile-delivery", "loc-MISSING")
    # Intentionally: no location row for "loc-MISSING".

    # Vehicle 2: fully set up → planned successfully.
    _roster(plan_t, "V-OK", "VIN-OK", "demo-field-service", "mqtt_direct")
    _coverage(cov_t, "V-OK")
    _vehicle(veh_t, "V-OK", "VIN-OK", "demo-field-service", "loc-fs")
    _location(loc_t, "demo-field-service", "loc-fs")

    summary = _run(tables)

    assert summary["no_location"] == 1
    assert summary["vehicles_planned"] == 1
    assert summary["items"] > 0


def test_emf_line_contains_required_metrics(tables):
    """run_planner emits a single valid EMF JSON line with the required metrics."""
    plan_t, cov_t, veh_t, loc_t = tables

    _roster(plan_t, "V-001", "VIN-001", "demo-lastmile-delivery", "mqtt_direct")
    _coverage(cov_t, "V-001")
    _vehicle(veh_t, "V-001", "VIN-001", "demo-lastmile-delivery", "loc-lm")
    _location(loc_t, "demo-lastmile-delivery", "loc-lm")

    lines: list[str] = []
    _run(tables, emit=lines.append)

    assert len(lines) == 1, "exactly one EMF line"
    import json
    emf = json.loads(lines[0])

    assert emf["PlannerRuns"] == 1
    assert "VehiclesPlanned" in emf
    assert "Items" in emf
    assert "Drift" in emf
    assert "PlanErrors" in emf

    ns = emf["_aws"]["CloudWatchMetrics"][0]["Namespace"]
    assert ns == "CMS/LiveTier"
    dims = emf["_aws"]["CloudWatchMetrics"][0]["Dimensions"]
    assert dims == [["Stage"]]


# ── architect addition (review c1 A-W7) ──────────────────────────────────────

class _ExplodingBookings:
    def prefetch(self, fleet_id, plan_date):
        raise RuntimeError("ThrottlingException from Athena")

    def bookings_for(self, vin, plan_date):
        return None


def test_bookings_read_error_does_not_stop_depot_fleets(tables):
    """A rental prefetch error is counted; the depot vehicle is still planned."""
    plan_t, cov_t, veh_t, loc_t = tables
    _roster(plan_t, "V-DEP", "VIN-DEP", "demo-lastmile-delivery", "mqtt_direct")
    _coverage(cov_t, "V-DEP")
    _vehicle(veh_t, "V-DEP", "VIN-DEP", "demo-lastmile-delivery", "loc-lm")
    _location(loc_t, "demo-lastmile-delivery", "loc-lm")
    _roster(plan_t, "V-REN", "VIN-REN", "demo-rental-carshare", "mqtt_direct")
    _coverage(cov_t, "V-REN")
    _vehicle(veh_t, "V-REN", "VIN-REN", "demo-rental-carshare", "loc-rt")
    _location(loc_t, "demo-rental-carshare", "loc-rt")
    emitted = []
    summary = _run(tables, bookings_source=_ExplodingBookings(), emit=emitted.append)
    assert summary["vehicles_planned"] >= 1, summary
    assert summary["bookings_unavailable"] >= 1, summary
    import json
    emf = [json.loads(x) for x in emitted if '"CloudWatchMetrics"' in x][-1]
    assert emf["BookingsReadErrors"] == 1, emf


class _AwayBookings:
    def prefetch(self, fleet_id, plan_date):
        pass

    def bookings_for(self, vin, plan_date):
        return [{"start_at": f"{plan_date}T15:00:00Z", "end_at": f"{plan_date}T18:00:00Z",
                 "outcome": "fulfilled", "location_id": "loc-away"}]


def test_rental_trip_uses_the_booking_location_from_the_locations_table(tables):
    """Review c1 A-W3 (runner half): the runner resolves the booking's location row."""
    plan_t, cov_t, veh_t, loc_t = tables
    _roster(plan_t, "V-REN", "VIN-REN", "demo-rental-carshare", "mqtt_direct")
    _coverage(cov_t, "V-REN")
    _vehicle(veh_t, "V-REN", "VIN-REN", "demo-rental-carshare", "loc-rt")
    _location(loc_t, "demo-rental-carshare", "loc-rt")
    _location(loc_t, "demo-rental-carshare", "loc-away")
    _run(tables, bookings_source=_AwayBookings())
    from boto3.dynamodb.conditions import Key
    rows = plan_t.query(KeyConditionExpression=Key("planDate").eq(_PLAN_DATE))["Items"]
    drives = [r for r in rows if r.get("kind") == "drive"]
    assert drives and all(d["locationId"] == "loc-away" for d in drives), drives



def test_fwe_items_carry_mode_fwe_and_mqtt_direct_drives_carry_their_mode(tables):
    """FWE vehicles produce drive items with mode='fwe'; MQTT-direct drives carry 'mqtt_direct'.

    With FWE_LIVE_DRIVES_ENABLED=True (L3-C1), FWE vehicles now go through the
    staggered plan_live_tier_day batch and produce both drive and agent items.
    The old assertion (kinds=={'agent'}) was valid while the flag was False; it
    is updated here to reflect the new behaviour.

    Mutations caught (A3-3)
    -----------------------
    A3-3: is_fwe=False → FWE vehicle planned as mqtt_direct → mode='mqtt_direct'
    on drive items → assertion fails.
    """
    plan_t, cov_t, veh_t, loc_t = tables

    _roster(plan_t, "V-001", "VIN-001", "demo-lastmile-delivery", "fwe")
    _coverage(cov_t, "V-001")
    _vehicle(veh_t, "V-001", "VIN-001", "demo-lastmile-delivery", "loc-lm")
    _location(loc_t, "demo-lastmile-delivery", "loc-lm")

    _roster(plan_t, "V-002", "VIN-002", "demo-field-service", "mqtt_direct")
    _coverage(cov_t, "V-002")
    _vehicle(veh_t, "V-002", "VIN-002", "demo-field-service", "loc-fs")
    _location(loc_t, "demo-field-service", "loc-fs")

    _run(tables)

    from boto3.dynamodb.conditions import Key
    rows = plan_t.query(KeyConditionExpression=Key("planDate").eq(_PLAN_DATE))["Items"]

    # FWE vehicle V-001 now produces both drive and agent items (L3-C1)
    v001_items = [r for r in rows if r.get("sk", "").startswith("V-001#")]
    assert v001_items, "FWE vehicle V-001 must produce plan items"
    v001_drives = [r for r in v001_items if r.get("kind") == "drive"]
    assert v001_drives, "FWE vehicle V-001 must produce drive items with FWE_LIVE_DRIVES_ENABLED=True"
    bad_fwe_modes = [d.get("mode") for d in v001_drives if d.get("mode") != "fwe"]
    assert not bad_fwe_modes, (
        f"V-001 drive items must carry mode='fwe', got {bad_fwe_modes!r}. "
        "A3-3 mutation: is_fwe=False → mode='mqtt_direct' → fails."
    )

    # MQTT-direct vehicle V-002: drive items carry mode='mqtt_direct'
    v002_items = [r for r in rows if r.get("sk", "").startswith("V-002#")]
    v002_drives = [r for r in v002_items if r.get("kind") == "drive"]
    assert v002_drives, "MQTT-direct vehicle V-002 must produce at least one drive item"
    bad_modes = [d.get("mode") for d in v002_drives if d.get("mode") != "mqtt_direct"]
    assert not bad_modes, (
        f"V-002 drive items must carry mode='mqtt_direct', got {bad_modes!r}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# W-N4: skipped FWE cars count in PlanErrors, not VehiclesPlanned
# ─────────────────────────────────────────────────────────────────────────────

def test_fwe_car_skipped_inside_plan_live_tier_day_counts_in_plan_errors(tables):
    """W-N4: a FWE car skipped by plan_live_tier_day (PlanInputError) goes to
    PlanErrors, not VehiclesPlanned.

    V-SKIP is in fleet 'demo-no-dc' which has no duty-cycle entry.
    plan_live_tier_day raises PlanInputError for it internally → skipped_count += 1.
    VehiclesPlanned must be 1 (V-OK only) and PlanErrors must be 1 (V-SKIP).

    Mutation (W-N4): count all FWE vehicles as vehicles_planned before the batch call →
    vehicles_planned=2, plan_errors=0 → fails on plan_errors==1.
    """
    plan_t, cov_t, veh_t, loc_t = tables

    # V-OK: valid fleet with duty cycle
    _roster(plan_t, "V-OK",   "VIN-OK",   "demo-field-service", "fwe")
    _coverage(cov_t, "V-OK")
    _vehicle(veh_t, "V-OK", "VIN-OK", "demo-field-service", "loc-fs")
    _location(loc_t, "demo-field-service", "loc-fs")

    # V-SKIP: fleet with no duty-cycle entry → PlanInputError inside plan_live_tier_day
    _roster(plan_t, "V-SKIP", "VIN-SKIP", "demo-no-dc", "fwe")
    _coverage(cov_t, "V-SKIP")
    _vehicle(veh_t, "V-SKIP", "VIN-SKIP", "demo-no-dc", "loc-skip")
    _location(loc_t, "demo-no-dc", "loc-skip")

    summary = _run(tables)

    assert summary["vehicles_planned"] == 1, (
        f"Only V-OK should be planned; got vehicles_planned={summary['vehicles_planned']}. "
        "W-N4 mutation: count all FWE cars up front → vehicles_planned=2 → fails."
    )
    assert summary["plan_errors"] == 1, (
        f"V-SKIP must count in plan_errors; got plan_errors={summary['plan_errors']}. "
        "W-N4 mutation: premature count → plan_errors=0 → fails."
    )


def test_fwe_car_with_no_duty_day_counts_in_vehicles_planned_not_plan_errors(tables):
    """W-R3-1: a FWE car with no duty on plan_date (e.g. a Mon-Fri fleet on Saturday)
    is planned with zero drives and counts in VehiclesPlanned, not PlanErrors.

    2026-10-11 is a Saturday; demo-field-service weekdays=[0,1,2,3,4].  The car
    succeeds through plan_vehicle_day (no exception), produces no drive items, and
    must NOT be treated as an error.

    Mutation (W-R3-1): count every car without a drive item as plan_safety_error →
    VehiclesPlanned=0, PlanErrors=1 → fails.
    """
    import json as _json

    plan_t, cov_t, veh_t, loc_t = tables
    _SATURDAY = "2026-10-11"  # Saturday — no duty for demo-field-service

    _roster(plan_t, "V-SAT", "VIN-SAT", "demo-field-service", "fwe")
    _coverage(cov_t, "V-SAT")
    _vehicle(veh_t, "V-SAT", "VIN-SAT", "demo-field-service", "loc-fs")
    _location(loc_t, "demo-field-service", "loc-fs")

    emitted: list = []
    summary = run_planner(
        _SATURDAY,
        plan_table=plan_t, coverage_table=cov_t, vehicles_table=veh_t,
        locations_table=loc_t, bookings_source=_StubBookings(),
        duty_cycle=_DUTY_CYCLE, n_non_live_tier=1,
        snapshot_fn=lambda v: None,
        emit=emitted.append,
    )
    emf = _json.loads(emitted[-1])

    assert emf["VehiclesPlanned"] == 1, (
        f"A zero-drive non-duty day must count in VehiclesPlanned, got {emf['VehiclesPlanned']}. "
        "W-R3-1 mutation: count every drive-less car as plan_safety_error → VehiclesPlanned=0 "
        "→ fails."
    )
    assert emf["PlanErrors"] == 0, (
        f"A zero-drive non-duty day must NOT count in PlanErrors, got {emf['PlanErrors']}. "
        "W-R3-1 mutation: count every drive-less car as plan_safety_error → PlanErrors=1 "
        "→ fails."
    )


def test_unplaceable_fwe_drive_emits_nonzero_unplaceable_in_emf(tables):
    """W-N4 / W3: capOverflow drives must emit Unplaceable > 0 in the EMF.

    Set n_non_live_tier=9 → cap=10-1-9=0 → all drives are capOverflow.
    The EMF line must carry Unplaceable ≥ 1.

    Mutation W3-unplaceable-emf-0: fwe_unplaceable += 0 → Unplaceable=0 → fails.
    """
    import json as _json

    plan_t, cov_t, veh_t, loc_t = tables

    _roster(plan_t, "V-UPLACE", "VIN-U", "demo-field-service", "fwe")
    _coverage(cov_t, "V-UPLACE")
    _vehicle(veh_t, "V-UPLACE", "VIN-U", "demo-field-service", "loc-fs")
    _location(loc_t, "demo-field-service", "loc-fs")

    emitted: list = []

    run_planner(
        _PLAN_DATE,
        plan_table=plan_t, coverage_table=cov_t, vehicles_table=veh_t,
        locations_table=loc_t, bookings_source=_StubBookings(),
        duty_cycle=_DUTY_CYCLE, n_non_live_tier=9,
        emit=emitted.append,
    )

    emf_lines = [ln for ln in emitted if "Unplaceable" in ln and "CloudWatchMetrics" in ln]
    assert emf_lines, "run_planner must emit an EMF line containing 'Unplaceable'"
    emf = _json.loads(emf_lines[-1])
    assert emf["Unplaceable"] >= 1, (
        f"Unplaceable must be ≥ 1 when all drives overflow cap=0; got {emf['Unplaceable']}. "
        "Mutation W3-unplaceable-emf-0: fwe_unplaceable=0 → Unplaceable=0 → fails."
    )


# ─────────────────────────────────────────────────────────────────────────────
# C-N4 (third bullet): run_planner with ECS client counts non-live-tier agents
# ─────────────────────────────────────────────────────────────────────────────

def test_run_planner_ecs_client_non_live_tier_count_reaches_cap(tables, monkeypatch):
    """C-N4: when ecs_client is provided, _make_count_non_live_tier is used and its
    result (not 0) is passed to plan_live_tier_day as n_non_live_tier.

    Stub: 2 running tasks, 1 with startedBy=LIVE_TIER_STARTED_BY (skip), 1 without (count).
    Expected n_non_live_tier = 1.

    Mutation M2a (third bullet, run_planner path): _n_non = 0 instead of _count_fn() →
    captured_n_non[0] == 0 ≠ 1 → fails.
    Mutation M2b (wrong cluster/family): Stubber raises → exception propagated → fails.
    """
    import json as _json
    import boto3 as _boto3
    from botocore.stub import Stubber
    from simulation.live_tier.planner import LIVE_TIER_STARTED_BY
    from simulation.live_tier import planner as _planner_mod
    import simulation.live_tier.planner_run as _planner_run

    monkeypatch.setattr(_planner_mod, "FWE_LIVE_DRIVES_ENABLED", True)
    monkeypatch.setenv("DEPLOYMENT_STAGE", "ecs-test")

    plan_t, cov_t, veh_t, loc_t = tables

    _roster(plan_t, "V-ECS-001", "VIN-ECS-001", "demo-field-service", "fwe")
    _coverage(cov_t, "V-ECS-001")
    _vehicle(veh_t, "V-ECS-001", "VIN-ECS-001", "demo-field-service", "loc-fs")
    _location(loc_t, "demo-field-service", "loc-fs")

    # Stub ECS: 2 running tasks (stage "ecs-test")
    cluster = "cms-ecs-test-simulation"
    family = "cms-ecs-test-fwe-agent"
    task1 = "arn:aws:ecs:us-east-1:123456789012:task/cluster/task-live-tier"
    task2 = "arn:aws:ecs:us-east-1:123456789012:task/cluster/task-non-live"

    ecs = _boto3.client("ecs", region_name="us-east-1")
    with Stubber(ecs) as stubber:
        stubber.add_response(
            "list_tasks",
            {"taskArns": [task1, task2]},
            {"cluster": cluster, "family": family, "desiredStatus": "RUNNING"},
        )
        stubber.add_response(
            "describe_tasks",
            {"tasks": [
                {"taskArn": task1, "startedBy": LIVE_TIER_STARTED_BY},  # live-tier: skip
                {"taskArn": task2, "startedBy": "manual-start"},         # non-live: count
            ]},
            {"cluster": cluster, "tasks": [task1, task2]},
        )

        # Capture n_non_live_tier passed to plan_live_tier_day
        captured_n_non: list = []
        original_pld = _planner_run.plan_live_tier_day

        def _capturing_pld(vehicles, plan_date, *, n_non_live_tier, **kw):
            captured_n_non.append(n_non_live_tier)
            return original_pld(vehicles, plan_date, n_non_live_tier=n_non_live_tier, **kw)

        monkeypatch.setattr(_planner_run, "plan_live_tier_day", _capturing_pld)

        run_planner(
            _PLAN_DATE,
            plan_table=plan_t, coverage_table=cov_t, vehicles_table=veh_t,
            locations_table=loc_t, bookings_source=_StubBookings(),
            duty_cycle=_DUTY_CYCLE,
            ecs_client=ecs,
            snapshot_fn=lambda _: None,  # bypass real DynamoDB in test
            emit=lambda _: None,
        )

    assert captured_n_non, "plan_live_tier_day must be called when FWE vehicles exist"
    assert captured_n_non[0] == 1, (
        f"n_non_live_tier must be 1 (one non-live-tier task); got {captured_n_non[0]}. "
        "C-N4 mutation M2a: _n_non = 0 instead of _count_fn() → 0 ≠ 1 → fails."
    )


# ── Lane L cycle 2 (architect): run_planner's own start-value wiring ─────────

def _fwe_car(tables, vid="V-W-001"):
    plan_t, cov_t, veh_t, loc_t = tables
    _roster(plan_t, vid, f"VIN-{vid}", "demo-field-service", "fwe")
    _coverage(cov_t, vid)
    _vehicle(veh_t, vid, f"VIN-{vid}", "demo-field-service", "loc-fs")
    _location(loc_t, "demo-field-service", "loc-fs")


def _done_drive(plan_t, plan_date, vid, seq, miles):
    plan_t.put_item(Item={"planDate": plan_date, "sk": f"{vid}#{seq:03d}", "vehicleId": vid,
                          "kind": "drive", "status": "DONE", "plannedMiles": Decimal(miles)})


def _written_drives(plan_t, vid):
    from boto3.dynamodb.conditions import Key
    items = plan_t.query(KeyConditionExpression=Key("planDate").eq(_PLAN_DATE))["Items"]
    return sorted((it for it in items if it.get("vehicleId") == vid and it.get("kind") == "drive"),
                  key=lambda it: it["startAt"])


def test_run_planner_wires_snapshot_and_done_miles_into_written_drives(tables, monkeypatch):
    """R2-x10/R2-x11: run_planner passes its snapshot reader and its done-miles reader to
    plan_live_tier_day. Lane S shape: the 05:30Z planner on D reads the item with
    asOf = D-2, whose value already holds D-2's miles; D-1's DONE miles are added."""
    from simulation.live_tier import planner as _planner_mod
    monkeypatch.setattr(_planner_mod, "FWE_LIVE_DRIVES_ENABLED", True)
    plan_t = tables[0]
    _fwe_car(tables)
    _done_drive(plan_t, "2026-10-04", "V-W-001", 0, "40")   # asOf day: already in the value
    _done_drive(plan_t, "2026-10-05", "V-W-001", 0, "12")   # D-1: must be added
    snap = {"startOdometer": {"value": 37000.0, "asOf": "2026-10-04", "basis": "history"},
            "startSoc": {"value": 70.0, "asOf": "2026-10-04", "basis": "history"}}
    run_planner(_PLAN_DATE, plan_table=plan_t, coverage_table=tables[1], vehicles_table=tables[2],
                locations_table=tables[3], bookings_source=_StubBookings(),
                duty_cycle=_DUTY_CYCLE, n_non_live_tier=1,
                snapshot_fn=lambda vid: snap if vid == "V-W-001" else None,
                emit=lambda _: None)
    drives = _written_drives(plan_t, "V-W-001")
    assert len(drives) == 2, drives
    first = drives[0]["startOdometer"]
    assert first.get("value") is not None and float(first["value"]) == 37012.0, (
        f"first drive must start at snapshot 37000 + D-1's 12 DONE miles, got {first}")
    assert float(drives[1]["startOdometer"]["value"]) == 37012.0 + float(drives[0]["plannedMiles"])


def test_done_miles_read_error_is_emitted_and_the_car_is_not_planned(tables, monkeypatch):
    """W-N5: a done-miles read error emits livePlannerDoneMilesReadError, the car gets no
    drive from a wrong start, and it counts in PlanErrors, not VehiclesPlanned."""
    import json as _json
    from simulation.live_tier import planner as _planner_mod
    monkeypatch.setattr(_planner_mod, "FWE_LIVE_DRIVES_ENABLED", True)
    plan_t = tables[0]
    _fwe_car(tables)
    real_query = plan_t.query

    class _Plan:
        """The real moto plan table, except per-day DONE-miles reads fail."""
        def __getattr__(self, name):
            return getattr(plan_t, name)

        def query(self, **kw):
            if "FilterExpression" in kw:
                raise RuntimeError("throttled")
            return real_query(**kw)

    emitted: list = []
    snap = {"startOdometer": {"value": 37000.0, "asOf": "2026-10-04", "basis": "history"}}
    result = run_planner(_PLAN_DATE, plan_table=_Plan(), coverage_table=tables[1],
                         vehicles_table=tables[2], locations_table=tables[3],
                         bookings_source=_StubBookings(), duty_cycle=_DUTY_CYCLE,
                         n_non_live_tier=1, snapshot_fn=lambda vid: snap,
                         emit=emitted.append)
    events = [_json.loads(e) for e in emitted if e.startswith("{")]
    assert any(e.get("livePlannerDoneMilesReadError") == "RuntimeError"
               and e.get("vehicleId") == "V-W-001" for e in events), emitted
    assert _written_drives(plan_t, "V-W-001") == [], "no drive from a wrong start"
    assert result is not None
    # W-R3-4: assert the PlanErrors counter (not just the emit)
    assert result["plan_errors"] == 1, (
        f"done-miles read error must count in plan_errors; got {result['plan_errors']}. "
        "R3-x3: skipping via error_collector must register in the error counter, "
        "not just suppress the drive items."
    )


def test_done_miles_counts_only_drives_that_ran(tables, monkeypatch):
    """R3-x4 (cycle 3): only DONE drives' miles move the start odometer. A MISSED,
    FAILED or SKIPPED drive on D-1 never ran, so its plannedMiles stay out."""
    from simulation.live_tier import planner as _planner_mod
    monkeypatch.setattr(_planner_mod, "FWE_LIVE_DRIVES_ENABLED", True)
    plan_t = tables[0]
    _fwe_car(tables, "V-W-002")
    _done_drive(plan_t, "2026-10-05", "V-W-002", 0, "12")
    for seq, status in ((1, "MISSED"), (2, "FAILED"), (3, "SKIPPED")):
        plan_t.put_item(Item={"planDate": "2026-10-05", "sk": f"V-W-002#{seq:03d}",
                              "vehicleId": "V-W-002", "kind": "drive", "status": status,
                              "plannedMiles": Decimal("100")})
    snap = {"startOdometer": {"value": 37000.0, "asOf": "2026-10-04", "basis": "history"}}
    run_planner(_PLAN_DATE, plan_table=plan_t, coverage_table=tables[1], vehicles_table=tables[2],
                locations_table=tables[3], bookings_source=_StubBookings(),
                duty_cycle=_DUTY_CYCLE, n_non_live_tier=1, snapshot_fn=lambda vid: snap,
                emit=lambda _: None)
    first = _written_drives(plan_t, "V-W-002")[0]["startOdometer"]
    assert first.get("value") is not None and float(first["value"]) == 37012.0, first
