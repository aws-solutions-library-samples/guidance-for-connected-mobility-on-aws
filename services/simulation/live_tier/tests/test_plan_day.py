# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for planner.plan_vehicle_day — task 6.2 Verify 2 and 3.

Eight behaviour tests covering idempotency, SoC envelope, drive-item constants,
rental rules, FWE refresh-window avoidance, fault-gate, backfill slot-rule
parity, and depot-session accounting.

Mutation log
------------
Each test's guarded property is named in a *Mutation caught:* docstring note.
Mutation results are recorded in /tmp/2026-10-04-.../mutants.md after the
mutation run (run via `make mutate` or the verification script in the task).
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import sys

import pytest

# ---------------------------------------------------------------------------
# Path setup — works from both repo root and the tests/ directory itself
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)   # .../live_tier
_SIM = os.path.dirname(_LIVE_TIER)     # .../simulation
_REPO_ROOT = os.path.dirname(os.path.dirname(_SIM))  # repo root

for _p in (_LIVE_TIER, _SIM):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import planner  # noqa: E402  (live_tier/planner.py)

_UTC = datetime.timezone.utc

# ---------------------------------------------------------------------------
# Shared fixture helpers
# ---------------------------------------------------------------------------

_FLEET_TYPES = (
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
)

_LOCATIONS: dict[str, dict] = {
    "demo-lastmile-delivery": {
        "locationId": "loc-chicago-lm",
        "latitude": 41.8781,
        "longitude": -87.6298,
        "timeZone": "America/Chicago",
    },
    "demo-field-service": {
        "locationId": "loc-chicago-fs",
        "latitude": 41.8500,
        "longitude": -87.6500,
        "timeZone": "America/Chicago",
    },
    "demo-city-public": {
        "locationId": "loc-la-cp",
        "latitude": 34.0522,
        "longitude": -118.2437,
        "timeZone": "America/Los_Angeles",
    },
    "demo-rental-carshare": {
        "locationId": "loc-chicago-rs",
        "latitude": 41.8800,
        "longitude": -87.6400,
        "timeZone": "America/Chicago",
    },
}


def _make_vehicle(fleet: str, i: int) -> dict:
    """Vehicle with vehicleId != vin, fuelType='electric', batteryCapacityKwh=75."""
    return {
        "vehicleId": f"veh-{fleet[:8].rstrip('-')}-{i:03d}",
        "vin": f"1HGB{fleet[:4].upper().replace('-', '')}{i:08d}",
        "fleetId": fleet,
        "fuelType": "electric",
        "batteryCapacityKwh": 75.0,
    }


def _vehicles_for_fleet(fleet: str, n: int = 5) -> list:
    return [_make_vehicle(fleet, i) for i in range(n)]


def _date_range(start: str, n: int) -> list:
    d = datetime.date.fromisoformat(start)
    return [(d + datetime.timedelta(days=k)).isoformat() for k in range(n)]


# Monday 2025-10-06 — start of a week that covers non-weekend operating days.
_BASE_DATE = "2025-10-06"
_14_DATES = _date_range(_BASE_DATE, 14)
_60_DATES = _date_range(_BASE_DATE, 60)


def _fulfilled_booking(plan_date: str, vehicle_id: str) -> dict:
    """One fulfilled booking 10:00-18:00 America/Chicago on plan_date."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/Chicago")
    d = datetime.date.fromisoformat(plan_date)
    s = datetime.datetime(d.year, d.month, d.day, 10, 0, tzinfo=tz).astimezone(_UTC)
    e = datetime.datetime(d.year, d.month, d.day, 18, 0, tzinfo=tz).astimezone(_UTC)
    return {
        "start_at": s.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_at": e.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "outcome": "fulfilled",
        "vehicle_id": vehicle_id,
    }


def _plan(vehicle: dict, plan_date: str, *,
          is_fwe: bool = False,
          bookings=None,
          duty_cycle=None) -> list:
    """Wrapper: auto-provides location; provides one booking for rental when not given."""
    fleet = vehicle["fleetId"]
    loc = _LOCATIONS.get(fleet, _LOCATIONS["demo-lastmile-delivery"])
    if fleet == "demo-rental-carshare" and bookings is None:
        bookings = [_fulfilled_booking(plan_date, vehicle["vehicleId"])]
    return planner.plan_vehicle_day(
        vehicle, plan_date, location=loc, is_fwe=is_fwe,
        bookings=bookings, duty_cycle=duty_cycle,
    )


# ---------------------------------------------------------------------------
# Test 1: Idempotency — byte-identical re-planning (I5)
# ---------------------------------------------------------------------------

class TestIdempotency:
    """Re-planning is byte-identical: two calls on same inputs produce equal JSON.

    Spec I5: plan_vehicle_day is a pure function of its inputs.
    Mutation caught: any clock read, random draw, or mutable global inside the
    planner would produce differing JSON between the two calls.
    """

    @pytest.mark.parametrize("fleet", _FLEET_TYPES)
    def test_replanning_byte_identical_over_14_dates(self, fleet: str) -> None:
        """Two plan_vehicle_day calls for each of 5 vehicles * 14 dates produce
        identical json.dumps(sort_keys=True) output.
        """
        for vehicle in _vehicles_for_fleet(fleet, 5):
            for plan_date in _14_DATES:
                a = _plan(vehicle, plan_date)
                b = _plan(vehicle, plan_date)
                sa = json.dumps(a, sort_keys=True, default=str)
                sb = json.dumps(b, sort_keys=True, default=str)
                assert sa == sb, (
                    f"plan_vehicle_day is not idempotent for "
                    f"vehicle={vehicle['vehicleId']!r} date={plan_date!r}.\n"
                    f"  Call 1 items: {len(a)}, call 2 items: {len(b)}"
                )

    # ------------------------------------------------------------------
    # Golden-sha256 pin: the exact JSON for one fixed input never changes.
    # Mutation caught (m5): per-process salted hash() differs across runs
    # and across processes — the golden value diverges.
    # ------------------------------------------------------------------

    #: sha256 of json.dumps(plan, sort_keys=True, separators=(',',':'), default=str)
    #: for the fixed vehicle / date / location below.  Update together with
    #: plan_vehicle_day whenever its output contract changes.
    _GOLDEN_SHA256 = "8f5904b68e8cf831addc453311282cc0e13c1e8e37c76d255bf71f8d680eef27"
    _GOLDEN_VEHICLE: dict = {
        "vehicleId": "golden-veh-001",
        "vin": "1GOLDEN0000001",
        "fleetId": "demo-field-service",
        "fuelType": "electric",
        "batteryCapacityKwh": 75.0,
    }
    _GOLDEN_LOC: dict = {
        "locationId": "loc-golden",
        "latitude": 41.8781,
        "longitude": -87.6298,
        "timeZone": "America/Chicago",
    }
    _GOLDEN_DATE = "2025-10-06"

    def test_golden_plan_sha256(self) -> None:
        """plan_vehicle_day on the fixed input matches the pinned sha256.

        Mutation caught (m5): using per-process salted hash() instead of sha256
        gives a different day_start_soc (74.96 vs 65.2 across processes) and
        breaks the golden pin.
        """
        import hashlib
        plan = planner.plan_vehicle_day(
            self._GOLDEN_VEHICLE, self._GOLDEN_DATE,
            location=self._GOLDEN_LOC, is_fwe=False,
        )
        digest = hashlib.sha256(
            json.dumps(plan, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        assert digest == self._GOLDEN_SHA256, (
            f"Golden plan sha256 changed.\n"
            f"  Expected : {self._GOLDEN_SHA256}\n"
            f"  Got      : {digest}\n"
            f"Update _GOLDEN_SHA256 and _GOLDEN_VEHICLE/_GOLDEN_DATE if the plan contract changed."
        )

    def test_subprocess_replan_matches_current_process(self) -> None:
        """Re-planning in a subprocess with a different PYTHONHASHSEED gives the same sha256.

        Mutation caught (m5): per-process salted hash() produces 74.96 in one
        process and 65.2 in another for the same vehicle/date, so the two sha256s
        diverge.  The shipped sha256(_draw) is hash-seed-independent.
        """
        import hashlib
        import subprocess

        plan_here = planner.plan_vehicle_day(
            self._GOLDEN_VEHICLE, self._GOLDEN_DATE,
            location=self._GOLDEN_LOC, is_fwe=False,
        )
        sha_here = hashlib.sha256(
            json.dumps(plan_here, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()

        script = (
            "import sys, json, hashlib\n"
            f"sys.path.insert(0, {_LIVE_TIER!r})\n"
            "import planner\n"
            f"v = {self._GOLDEN_VEHICLE!r}\n"
            f"loc = {self._GOLDEN_LOC!r}\n"
            f"plan = planner.plan_vehicle_day(v, {self._GOLDEN_DATE!r}, "
            "location=loc, is_fwe=False)\n"
            "print(json.dumps(plan, sort_keys=True, separators=(',', ':'), default=str))"
        )
        env_diff = os.environ.copy()
        # Force a different hash seed so that hash()-based draws would diverge
        env_diff["PYTHONHASHSEED"] = "999999" if os.environ.get("PYTHONHASHSEED") != "999999" else "1"
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, env=env_diff, timeout=30,
        )
        assert result.returncode == 0, (
            f"Subprocess failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
        sha_sub = hashlib.sha256(result.stdout.strip().encode()).hexdigest()
        assert sha_here == sha_sub, (
            f"Plan sha256 differs between processes (PYTHONHASHSEED={env_diff['PYTHONHASHSEED']!r}).\n"
            f"  This process : {sha_here}\n"
            f"  Subprocess   : {sha_sub}\n"
            f"The planner is not deterministic across Python processes."
        )


# ---------------------------------------------------------------------------
# Test 2: SoC envelope property (4 fleets × 60 dates × 5 vehicles)
# ---------------------------------------------------------------------------

class TestSocEnvelope:
    """Every drive item's SoC values stay above MIN_BATTERY_SOC_PCT.

    Properties checked:
      • startSocPct ≥ MIN_BATTERY_SOC_PCT
      • startSocPct - miles * EFFICIENCY / cap * 100 ≥ MIN (after-trip SoC)
      • chargeAfter.socBeforePct ≥ MIN_BATTERY_SOC_PCT
      • At least one chargeAfter occurs across the whole sample

    Mutation caught: removing the MIN_BATTERY_SOC_PCT floor check in the planner
    (the PlanSafetyError raise) allows SoC to fall below MIN. The startSocPct
    assertion catches that. The chargeAfter.socBeforePct assertion catches a stub
    that sets socBeforePct to 0.
    """

    def _collect_drives(self) -> list:
        """Collect all drive items from 4 fleets × 60 dates × 5 vehicles."""
        drives = []
        for fleet in _FLEET_TYPES:
            vehicles = _vehicles_for_fleet(fleet, 5)
            for vehicle in vehicles:
                for plan_date in _60_DATES:
                    items = _plan(vehicle, plan_date)
                    drives.extend(x for x in items if x["kind"] == "drive")
        return drives

    def test_start_soc_above_min(self) -> None:
        """Every drive item's startSocPct ≥ MIN_BATTERY_SOC_PCT."""
        drives = self._collect_drives()
        violations = [
            (d["vehicleId"], d["planDate"], d["startSocPct"])
            for d in drives
            if d.get("startSocPct") is not None
            and d["startSocPct"] < planner.MIN_BATTERY_SOC_PCT
        ]
        assert not violations, (
            f"Drives with startSocPct < {planner.MIN_BATTERY_SOC_PCT}%:\n"
            + "\n".join(f"  {v}" for v in violations[:5])
        )

    def test_after_trip_soc_above_min(self) -> None:
        """Planned SoC after each trip (startSocPct - tripPct) ≥ MIN_BATTERY_SOC_PCT."""
        drives = self._collect_drives()
        violations = []
        for d in drives:
            soc_start = d.get("startSocPct")
            if soc_start is None:
                continue
            miles = d["plannedMiles"]
            cap = 75.0  # matches fixture batteryCapacityKwh
            trip_pct = miles * planner.EFFICIENCY_KWH_PER_MILE / cap * 100.0
            soc_after = soc_start - trip_pct
            if soc_after < planner.MIN_BATTERY_SOC_PCT:
                violations.append((d["vehicleId"], d["planDate"], round(soc_after, 2)))
        assert not violations, (
            f"Drives where after-trip SoC < {planner.MIN_BATTERY_SOC_PCT}%:\n"
            + "\n".join(f"  {v}" for v in violations[:5])
        )

    def test_charge_after_soc_before_above_min(self) -> None:
        """chargeAfter.socBeforePct ≥ MIN_BATTERY_SOC_PCT for every charge stop."""
        drives = self._collect_drives()
        violations = [
            (d["vehicleId"], d["planDate"], ca["socBeforePct"])
            for d in drives
            if d.get("chargeAfter")
            for ca in [d["chargeAfter"]]
            if ca["socBeforePct"] < planner.MIN_BATTERY_SOC_PCT
        ]
        assert not violations, (
            f"chargeAfter entries with socBeforePct < {planner.MIN_BATTERY_SOC_PCT}%:\n"
            + "\n".join(f"  {v}" for v in violations[:5])
        )

    def test_at_least_one_charge_after_in_sample(self) -> None:
        """At least one chargeAfter occurs in the 4 × 60 × 5 sample (stop path ran)."""
        drives = self._collect_drives()
        charge_stops = [d for d in drives if d.get("chargeAfter")]
        assert charge_stops, (
            "No chargeAfter entries found across 4 fleets × 60 dates × 5 vehicles. "
            "The mid-day charge-stop code path did not execute."
        )


# ---------------------------------------------------------------------------
# Test 3: Drive-item constants
# ---------------------------------------------------------------------------

class TestDriveItemConstants:
    """Every drive item carries the required constant fields.

    Mutation caught:
      • randomMaintenanceRate = 0.05 → assertion on 0.0 fails
      • progressiveDegradation = True → assertion on False fails
      • safetyRate = 1.0 → assertion on duty-cycle row value fails
      • maxCoolantC raised above 115 → fails the < 115 check
      • maxOilC raised above 140 → fails the < 140 check
    """

    def _collect_drives_with_fleet(self) -> list:
        drives = []
        for fleet in _FLEET_TYPES:
            for vehicle in _vehicles_for_fleet(fleet, 5):
                for plan_date in _60_DATES:
                    items = _plan(vehicle, plan_date)
                    for item in items:
                        if item["kind"] == "drive":
                            drives.append((fleet, item))
        return drives

    def test_random_maintenance_rate_zero(self) -> None:
        """randomMaintenanceRate must be 0.0 on every drive item."""
        for fleet, d in self._collect_drives_with_fleet():
            assert d["randomMaintenanceRate"] == 0.0, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} has "
                f"randomMaintenanceRate={d['randomMaintenanceRate']!r}, expected 0.0"
            )

    def test_progressive_degradation_false(self) -> None:
        """progressiveDegradation must be False on every drive item."""
        for fleet, d in self._collect_drives_with_fleet():
            assert d["progressiveDegradation"] is False, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} has "
                f"progressiveDegradation={d['progressiveDegradation']!r}, expected False"
            )

    def test_safety_rate_matches_duty_cycle(self) -> None:
        """safetyRate must equal the duty-cycle row's safety_event_rate (never None, never 1.0)."""
        import yaml
        duty_cycle_path = os.path.join(_REPO_ROOT, "deployment", "config", "duty_cycle.yaml")
        with open(duty_cycle_path, encoding="utf-8") as fh:
            table = yaml.safe_load(fh)

        for fleet, d in self._collect_drives_with_fleet():
            expected = table[fleet]["safety_event_rate"]
            actual = d["safetyRate"]
            assert actual is not None, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} "
                f"has safetyRate=None"
            )
            assert actual != 1.0, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} "
                f"has safetyRate=1.0 (forces unsafe driving on every message)"
            )
            assert actual == expected, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} "
                f"has safetyRate={actual!r}, expected {expected!r} from duty-cycle table"
            )

    def test_max_coolant_below_115(self) -> None:
        """maxCoolantC must be < 115 °C on every drive item (below AVX P1 band floor)."""
        for fleet, d in self._collect_drives_with_fleet():
            assert d["maxCoolantC"] < 115.0, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} has "
                f"maxCoolantC={d['maxCoolantC']!r} >= 115 °C "
                f"(predictive escalator raises P1 to P0 for Meridian tenants)"
            )

    def test_max_oil_below_140(self) -> None:
        """maxOilC must be < 140 °C on every drive item (below AVX P1 band floor)."""
        for fleet, d in self._collect_drives_with_fleet():
            assert d["maxOilC"] < 140.0, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} has "
                f"maxOilC={d['maxOilC']!r} >= 140 °C "
                f"(predictive escalator raises P1 to P0 for Meridian tenants)"
            )

    def test_drive_item_has_battery_capacity_kwh(self) -> None:
        """Every drive item must carry batteryCapacityKwh == vehicle capacity.

        Mutation caught: removing batteryCapacityKwh from run_fields means
        LiveTierStarter.start_drive raises KeyError when chargeAfter is set.
        """
        for fleet, d in self._collect_drives_with_fleet():
            assert "batteryCapacityKwh" in d, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} "
                f"is missing batteryCapacityKwh (required by LiveTierStarter.start_drive)"
            )
            assert d["batteryCapacityKwh"] == 75.0, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} has "
                f"batteryCapacityKwh={d['batteryCapacityKwh']!r}, expected 75.0"
            )

    def test_min_soc_pct_at_least_p0_plus_margin(self) -> None:
        """Every drive item's minSocPct >= 5+10 (P0 threshold + safety margin)
        and equals planner.MIN_BATTERY_SOC_PCT (the planner constant).

        Mutation caught (m2): minSocPct = 5.0 fails the >= 15 check since
        5.0 >= 5+10 is False; also 5.0 != planner.MIN_BATTERY_SOC_PCT (20.0).
        """
        _BATTERY_SOC_P0_PCT = 5.0          # AVX P0 threshold, TenantThresholds fa4fb46
        _SOC_P0_SAFETY_MARGIN_PTS = 10.0   # spec 1.7: planner min >= P0 + 10 pts
        for fleet, d in self._collect_drives_with_fleet():
            v = d["minSocPct"]
            assert v >= _BATTERY_SOC_P0_PCT + _SOC_P0_SAFETY_MARGIN_PTS, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} has "
                f"minSocPct={v!r} < {_BATTERY_SOC_P0_PCT + _SOC_P0_SAFETY_MARGIN_PTS} "
                f"(P0 threshold {_BATTERY_SOC_P0_PCT} + margin {_SOC_P0_SAFETY_MARGIN_PTS})"
            )
            assert v == planner.MIN_BATTERY_SOC_PCT, (
                f"Drive item for fleet={fleet!r} date={d['planDate']!r} has "
                f"minSocPct={v!r} != planner.MIN_BATTERY_SOC_PCT={planner.MIN_BATTERY_SOC_PCT!r}"
            )


# ---------------------------------------------------------------------------
# Test 4: Rental rules
# ---------------------------------------------------------------------------

class TestRentalRules:
    """Rental booking constraints.

    Mutation caught:
      • Using the duty-window instead of the booking window allows trips outside
        a booking → the [startAt, endAt) ⊆ booking check fails.
    """

    _VEHICLE = _make_vehicle("demo-rental-carshare", 0)
    _LOC = _LOCATIONS["demo-rental-carshare"]
    _PLAN_DATE = "2025-10-06"  # Monday, CDT (UTC-5)

    def test_no_drive_items_when_bookings_empty(self) -> None:
        """bookings=[] produces zero drive items (no fulfilled segments → no trips)."""
        items = planner.plan_vehicle_day(
            self._VEHICLE, self._PLAN_DATE,
            location=self._LOC, is_fwe=False, bookings=[],
        )
        drives = [i for i in items if i["kind"] == "drive"]
        assert drives == [], (
            f"Expected no drive items with bookings=[], got {len(drives)}"
        )

    def test_bookings_none_raises_bookings_unavailable(self) -> None:
        """bookings=None raises BookingsUnavailable (U4: no booking → no trip)."""
        with pytest.raises(planner.BookingsUnavailable):
            planner.plan_vehicle_day(
                self._VEHICLE, self._PLAN_DATE,
                location=self._LOC, is_fwe=False, bookings=None,
            )

    def test_rental_drive_lies_inside_fulfilled_booking(self) -> None:
        """Every rental drive's [startAt, startAt+trip_duration) is inside a fulfilled booking."""
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Chicago")
        d = datetime.date.fromisoformat(self._PLAN_DATE)
        # Fulfilled booking 10:00-18:00 CDT
        s_local = datetime.datetime(d.year, d.month, d.day, 10, 0, tzinfo=tz)
        e_local = datetime.datetime(d.year, d.month, d.day, 18, 0, tzinfo=tz)
        booking = {
            "start_at": s_local.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_at": e_local.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "outcome": "fulfilled",
        }
        items = planner.plan_vehicle_day(
            self._VEHICLE, self._PLAN_DATE,
            location=self._LOC, is_fwe=False, bookings=[booking],
        )
        drives = [i for i in items if i["kind"] == "drive"]
        assert drives, "Expected at least one drive item with a fulfilled booking"

        import yaml
        duty_cycle_path = os.path.join(_REPO_ROOT, "deployment", "config", "duty_cycle.yaml")
        with open(duty_cycle_path, encoding="utf-8") as fh:
            table = yaml.safe_load(fh)
        row = table["demo-rental-carshare"]
        dur_s = row["miles_per_trip"] / row["avg_speed_mph"] * 3600.0

        bk_start = datetime.datetime.fromisoformat(booking["start_at"].replace("Z", "+00:00"))
        bk_end = datetime.datetime.fromisoformat(booking["end_at"].replace("Z", "+00:00"))

        for dr in drives:
            trip_start = datetime.datetime.fromisoformat(dr["startAt"].replace("Z", "+00:00"))
            # endAt includes any chargeAfter; use dur_s for the trip itself
            trip_end = trip_start + datetime.timedelta(seconds=dur_s)
            assert trip_start >= bk_start, (
                f"Rental drive startAt {dr['startAt']} is before booking start {booking['start_at']}"
            )
            assert trip_end <= bk_end, (
                f"Rental drive end ({trip_end.isoformat()}) is after booking end {booking['end_at']}"
            )

    def test_turned_away_booking_produces_no_trip(self) -> None:
        """A 'turned_away' outcome booking produces zero drive items."""
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Chicago")
        d = datetime.date.fromisoformat(self._PLAN_DATE)
        s = datetime.datetime(d.year, d.month, d.day, 10, 0, tzinfo=tz).astimezone(_UTC)
        e = datetime.datetime(d.year, d.month, d.day, 18, 0, tzinfo=tz).astimezone(_UTC)
        turned_away = [{
            "start_at": s.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_at": e.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "outcome": "turned_away",
        }]
        items = planner.plan_vehicle_day(
            self._VEHICLE, self._PLAN_DATE,
            location=self._LOC, is_fwe=False, bookings=turned_away,
        )
        drives = [i for i in items if i["kind"] == "drive"]
        assert drives == [], (
            f"Expected no drive items for turned_away booking, got {len(drives)}"
        )

    def _make_booking(self, plan_date: str, start_h: float, end_h: float,
                      tz_name: str = "UTC") -> dict:
        """Build a fulfilled booking at start_h..end_h UTC hours on plan_date."""
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
        d = datetime.date.fromisoformat(plan_date)
        s = datetime.datetime(d.year, d.month, d.day, tzinfo=tz) + datetime.timedelta(hours=start_h)
        e = datetime.datetime(d.year, d.month, d.day, tzinfo=tz) + datetime.timedelta(hours=end_h)
        return {
            "start_at": s.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_at": e.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "outcome": "fulfilled",
        }

    def test_rental_containment_bookings_not_at_duty_window_centres(self) -> None:
        """Drives inside bookings that do NOT contain the duty-window slot centres.

        Duty-window slot centres: 15:20Z and 20:50Z on 2025-10-06 CDT.
        Booking 1: 08:00-09:30 CDT = 13:00-14:30Z (does not contain 15:20Z).
        Booking 2: 17:00-19:00 CDT = 22:00-00:00Z (does not contain 20:50Z).

        Mutation caught (m1a): a planner that places trips in the duty window
        instead of the booking puts trips at 15:20Z and 20:50Z — both outside
        the two bookings — so the containment assert fires.
        """
        import yaml
        duty_cycle_path = os.path.join(_REPO_ROOT, "deployment", "config", "duty_cycle.yaml")
        with open(duty_cycle_path, encoding="utf-8") as fh:
            table = yaml.safe_load(fh)
        row = table["demo-rental-carshare"]
        dur_s = row["miles_per_trip"] / row["avg_speed_mph"] * 3600.0

        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Chicago")
        d = datetime.date.fromisoformat(self._PLAN_DATE)
        # Booking 1: 08:00-09:30 CDT (13:00-14:30Z) — before duty-window slot centre 15:20Z
        b1 = self._make_booking(self._PLAN_DATE, 8.0, 9.5, "America/Chicago")
        # Booking 2: 17:00-19:00 CDT (22:00-00:00Z) — after duty-window slot centre 20:50Z
        b2 = self._make_booking(self._PLAN_DATE, 17.0, 19.0, "America/Chicago")

        items = planner.plan_vehicle_day(
            self._VEHICLE, self._PLAN_DATE,
            location=self._LOC, is_fwe=False, bookings=[b1, b2],
        )
        drives = [i for i in items if i["kind"] == "drive"]
        assert drives, "Expected at least one drive with two fulfilled bookings"

        bookings_utc = []
        for bk in (b1, b2):
            bs = datetime.datetime.fromisoformat(bk["start_at"].replace("Z", "+00:00"))
            be = datetime.datetime.fromisoformat(bk["end_at"].replace("Z", "+00:00"))
            # clip to UTC day
            ds, de = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC), \
                     datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC) + datetime.timedelta(days=1)
            cs, ce = max(bs, ds), min(be, de)
            if ce > cs:
                bookings_utc.append((cs, ce))

        for dr in drives:
            trip_start = datetime.datetime.fromisoformat(dr["startAt"].replace("Z", "+00:00"))
            trip_end = trip_start + datetime.timedelta(seconds=dur_s)
            inside = any(bs <= trip_start and trip_end <= be for bs, be in bookings_utc)
            assert inside, (
                f"Rental drive [{dr['startAt']}, {trip_end.strftime('%Y-%m-%dT%H:%M:%SZ')}] "
                f"lies outside all fulfilled bookings "
                f"{[(bs.isoformat(), be.isoformat()) for bs, be in bookings_utc]}"
            )

    def test_rental_containment_property(self) -> None:
        """Property: every rental drive lies inside a fulfilled booking;
        every booking long enough for one trip gets at least one drive.

        Mutation caught (m1a): trips placed in the duty window rather than the
        booking escape the booking spans and the first assertion fires.
        """
        import yaml
        duty_cycle_path = os.path.join(_REPO_ROOT, "deployment", "config", "duty_cycle.yaml")
        with open(duty_cycle_path, encoding="utf-8") as fh:
            table = yaml.safe_load(fh)
        row = table["demo-rental-carshare"]
        dur_s = row["miles_per_trip"] / row["avg_speed_mph"] * 3600.0

        # Deterministic booking sets: vary window and count
        booking_scenarios = [
            # (start_h_utc, end_h_utc) pairs — express directly in UTC offsets
            [(13.0, 14.5)],                         # one short booking before slot centre
            [(15.5, 23.0)],                         # one booking after slot centre 1
            [(13.0, 14.5), (22.0, 24.0)],           # two bookings, neither at slot centres
            [(13.5, 16.0)],                         # one booking spanning slot centre 1
            [(14.0, 23.5)],                         # long booking spanning both centres
            [(13.0, 14.0), (18.0, 20.0), (22.0, 24.0)],  # three bookings
        ]

        d = datetime.date.fromisoformat(self._PLAN_DATE)
        ds = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)

        for scenario in booking_scenarios:
            bkgs = []
            for s_h, e_h in scenario:
                bs = ds + datetime.timedelta(hours=s_h)
                be = ds + datetime.timedelta(hours=e_h)
                bkgs.append({
                    "start_at": bs.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "end_at": be.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "outcome": "fulfilled",
                })

            items = planner.plan_vehicle_day(
                self._VEHICLE, self._PLAN_DATE,
                location=self._LOC, is_fwe=False, bookings=bkgs,
            )
            drives = [i for i in items if i["kind"] == "drive"]

            # Property 1: every drive lies inside some fulfilled booking
            bk_spans = [
                (datetime.datetime.fromisoformat(bk["start_at"].replace("Z", "+00:00")),
                 datetime.datetime.fromisoformat(bk["end_at"].replace("Z", "+00:00")))
                for bk in bkgs
            ]
            for dr in drives:
                trip_start = datetime.datetime.fromisoformat(dr["startAt"].replace("Z", "+00:00"))
                # Each trip's own duration: rental miles follow the segment's booked
                # share (review c1 A-W4), so not every trip is miles_per_trip long.
                trip_end = trip_start + datetime.timedelta(
                    seconds=dr["plannedMiles"] / row["avg_speed_mph"] * 3600.0)
                inside = any(bs <= trip_start and trip_end <= be for bs, be in bk_spans)
                assert inside, (
                    f"scenario={scenario!r}: rental drive "
                    f"[{dr['startAt']}, {trip_end.isoformat()}] is outside every booking "
                    f"{[(bs.isoformat(), be.isoformat()) for bs, be in bk_spans]}"
                )

            # Property 2: every booking long enough for a trip gets ≥ 1 drive
            for bs, be in bk_spans:
                if (be - bs).total_seconds() >= dur_s:
                    has_trip = any(
                        datetime.datetime.fromisoformat(dr["startAt"].replace("Z", "+00:00")) >= bs
                        and datetime.datetime.fromisoformat(dr["startAt"].replace("Z", "+00:00"))
                            + datetime.timedelta(seconds=dr["plannedMiles"] / row["avg_speed_mph"] * 3600.0) <= be
                        for dr in drives
                    )
                    assert has_trip, (
                        f"scenario={scenario!r}: booking [{bs.isoformat()}, {be.isoformat()}] "
                        f"is long enough for a trip (dur_s={dur_s}) but got no drive inside it"
                    )


# ---------------------------------------------------------------------------
# Test 5: FWE refresh-window avoidance
# ---------------------------------------------------------------------------

class TestFWERefreshWindow:
    """FWE mode avoids [07:45, 08:30) UTC; non-FWE mode puts a trip there (control).

    Custom duty_cycle with UTC timezone and operating_hours=[7, 10]:
    the single trip is placed at 08:15 UTC by _place_in_window (slot centre).
    FWE mode calls _clear_of_refresh and moves the start to 08:30.
    Non-FWE mode leaves it at 08:15 (inside the window).

    Mutation caught: _clear_of_refresh returning `start` instead of `we`
    means FWE mode no longer avoids the window → the overlap assertion fires.
    """

    _CUSTOM_DC: dict = {
        "fwe-test-fleet": {
            "weekdays": [0, 1, 2, 3, 4, 5, 6],
            "trips_per_day": 1,
            "miles_per_trip": 5.0,
            "operating_hours": [7, 10],
            "timezone": "UTC",
            "avg_speed_mph": 10.0,
            "safety_event_rate": 0.02,
        }
    }
    _VEHICLE = {
        "vehicleId": "fwe-veh-001",
        "vin": "fwe-vin-001A",
        "fleetId": "fwe-test-fleet",
        "fuelType": "electric",
        "batteryCapacityKwh": 75.0,
    }
    _LOC = {
        "locationId": "loc-utc",
        "latitude": 51.5074,
        "longitude": -0.1278,
        "timeZone": "UTC",
    }
    _PLAN_DATE = "2025-10-06"

    def _refresh_start(self, plan_date: str) -> datetime.datetime:
        d = datetime.date.fromisoformat(plan_date)
        (sh, sm), _ = planner.FWE_REFRESH_WINDOW_UTC
        base = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
        return base + datetime.timedelta(hours=sh, minutes=sm)

    def _refresh_end(self, plan_date: str) -> datetime.datetime:
        d = datetime.date.fromisoformat(plan_date)
        _, (eh, em) = planner.FWE_REFRESH_WINDOW_UTC
        base = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
        return base + datetime.timedelta(hours=eh, minutes=em)

    def _overlaps_refresh(self, start: datetime.datetime, end: datetime.datetime,
                          plan_date: str) -> bool:
        ws = self._refresh_start(plan_date)
        we = self._refresh_end(plan_date)
        return start < we and end > ws

    def test_fwe_mode_no_drive_overlaps_refresh_window(self, monkeypatch) -> None:
        """No drive item in the FWE plan overlaps [07:45, 08:30) UTC."""
        monkeypatch.setattr(planner, 'FWE_LIVE_DRIVES_ENABLED', True)
        items = planner.plan_vehicle_day(
            self._VEHICLE, self._PLAN_DATE,
            location=self._LOC, is_fwe=True,
            duty_cycle=self._CUSTOM_DC,
        )
        drives = [i for i in items if i["kind"] == "drive"]
        for dr in drives:
            s = datetime.datetime.fromisoformat(dr["startAt"].replace("Z", "+00:00"))
            e = datetime.datetime.fromisoformat(dr["endAt"].replace("Z", "+00:00"))
            assert not self._overlaps_refresh(s, e, self._PLAN_DATE), (
                f"FWE drive [{dr['startAt']}, {dr['endAt']}] overlaps "
                f"refresh window [{dr['planDate']} 07:45, 08:30) UTC"
            )

    def test_non_fwe_control_does_overlap_refresh_window(self) -> None:
        """is_fwe=False control: at least one drive overlaps [07:45, 08:30) UTC."""
        items = planner.plan_vehicle_day(
            self._VEHICLE, self._PLAN_DATE,
            location=self._LOC, is_fwe=False,
            duty_cycle=self._CUSTOM_DC,
        )
        drives = [i for i in items if i["kind"] == "drive"]
        assert any(
            self._overlaps_refresh(
                datetime.datetime.fromisoformat(dr["startAt"].replace("Z", "+00:00")),
                datetime.datetime.fromisoformat(dr["endAt"].replace("Z", "+00:00")),
                self._PLAN_DATE,
            )
            for dr in drives
        ), (
            "Expected the non-FWE control to place a drive in [07:45, 08:30) UTC, "
            "but no drive overlapped. Drives: "
            + str([f"[{d['startAt']}, {d['endAt']}]" for d in drives])
        )

    def test_fwe_plan_starts_with_agent_item_covering_utc_day(self, monkeypatch) -> None:
        """FWE plans (flag=False gate) start with one 'agent' item covering the whole UTC day.

        L3-C1 (Fix Group L1): FWE_LIVE_DRIVES_ENABLED is now True at module level;
        the gate-closed agent-only result is tested by explicitly patching False.
        """
        monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", False)
        items = planner.plan_vehicle_day(
            self._VEHICLE, self._PLAN_DATE,
            location=self._LOC, is_fwe=True,
            duty_cycle=self._CUSTOM_DC,
        )
        assert items, "FWE plan is empty"
        agent = items[0]
        assert agent["kind"] == "agent", (
            f"First FWE item kind={agent['kind']!r}, expected 'agent'"
        )
        d = datetime.date.fromisoformat(self._PLAN_DATE)
        expected_start = datetime.datetime(d.year, d.month, d.day, tzinfo=_UTC)
        expected_end = expected_start + datetime.timedelta(days=1)
        actual_start = datetime.datetime.fromisoformat(agent["startAt"].replace("Z", "+00:00"))
        actual_end = datetime.datetime.fromisoformat(agent["endAt"].replace("Z", "+00:00"))
        assert actual_start == expected_start, (
            f"Agent item startAt={agent['startAt']!r}, expected UTC midnight {expected_start.isoformat()!r}"
        )
        assert actual_end == expected_end, (
            f"Agent item endAt={agent['endAt']!r}, expected next UTC midnight {expected_end.isoformat()!r}"
        )


# ---------------------------------------------------------------------------
# Test 6: Fault gate and select_fault safety
# ---------------------------------------------------------------------------

class TestFaultGate:
    """fault_rate > 0 raises PlanInputError while FAULTS_ENABLED is False.
    select_fault never returns a P0 code or planted-family prefix.

    Mutation caught:
      • FAULTS_ENABLED = True → PlanInputError is not raised → first assertion fails
      • select_fault returning a P0 code → second assertion fires
      • select_fault returning a planted-family prefix → third assertion fires
    """

    _VEHICLE = _make_vehicle("demo-field-service", 0)
    _LOC = _LOCATIONS["demo-field-service"]
    _PLAN_DATE = "2025-10-06"

    def test_positive_fault_rate_raises_when_faults_disabled(self) -> None:
        """fault_rate > 0 must raise PlanInputError while FAULTS_ENABLED is False."""
        assert not planner.FAULTS_ENABLED, (
            "FAULTS_ENABLED is True; this test assumes it is False at step 1 (G6-D7)"
        )
        with pytest.raises(planner.PlanInputError):
            planner.plan_vehicle_day(
                self._VEHICLE, self._PLAN_DATE,
                location=self._LOC, is_fwe=False, fault_rate=0.1,
            )

    def test_select_fault_never_returns_p0_code_at_rate_1(self) -> None:
        """select_fault at rate=1.0 over 2000 draws never returns a P0 code.

        Mutation caught: FAULT_ALLOWLIST containing a P0 code would eventually
        return it, causing an AssertionError here.
        """
        p0_codes = planner.P0_EXCLUDED_CODES
        seen_non_none = 0
        # With FAULTS_ENABLED=False, select_fault can still be called directly.
        for i in range(2000):
            vid = f"fault-test-{i:04d}"
            pd = f"2025-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}"
            code = planner.select_fault(vid, pd, planner.PLAN_VERSION, fault_rate=1.0)
            if code is not None:
                seen_non_none += 1
                assert code not in p0_codes, (
                    f"select_fault returned P0 code {code!r} on draw {i}; "
                    f"P0_EXCLUDED_CODES={sorted(p0_codes)!r}"
                )
        # Rate=1.0 means every draw fires; confirm we got codes (not all None)
        assert seen_non_none > 0, (
            "select_fault returned None for all 2000 draws at rate=1.0"
        )

    def test_select_fault_never_returns_planted_family_prefix_at_rate_1(self) -> None:
        """select_fault at rate=1.0 over 2000 draws never returns a planted-family prefix.

        Mutation caught: adding a PLANTED_FAMILY_PREFIX-matching code to FAULT_ALLOWLIST
        would eventually return it, causing an AssertionError here.
        """
        planted_prefixes = planner.PLANTED_FAMILY_PREFIXES
        for i in range(2000):
            vid = f"planted-test-{i:04d}"
            pd = f"2025-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}"
            code = planner.select_fault(vid, pd, planner.PLAN_VERSION, fault_rate=1.0)
            if code is not None:
                prefix4 = code[:4]
                assert prefix4 not in planted_prefixes, (
                    f"select_fault returned code {code!r} with planted prefix {prefix4!r} "
                    f"on draw {i}; PLANTED_FAMILY_PREFIXES={planted_prefixes!r}"
                )


# ---------------------------------------------------------------------------
# Test 6b: FWE_LIVE_DRIVES_ENABLED gate (C-L1)
# ---------------------------------------------------------------------------

class TestFweLiveDrivesGate:
    """C-L1: FWE_LIVE_DRIVES_ENABLED = False gates out drive/depot items.

    plan_vehicle_day(is_fwe=True) must return ONLY the agent item while
    FWE_LIVE_DRIVES_ENABLED is False (the module default at step 1).

    Mutation caught: setting FWE_LIVE_DRIVES_ENABLED = True causes drive and
    depot_session items to appear in the result, so 'kinds == {"agent"}' fails.
    """

    _PLAN_DATE = _BASE_DATE  # 2025-10-06 Monday

    @pytest.mark.parametrize("fleet", _FLEET_TYPES)
    def test_fwe_yields_only_agent_item_at_module_default(self, fleet: str, monkeypatch) -> None:
        """FWE day returns only the agent item when FWE_LIVE_DRIVES_ENABLED is False.

        L3-C1 (Fix Group L1): FWE_LIVE_DRIVES_ENABLED is now True at module level.
        This test explicitly patches it to False to verify the gate-closed behaviour
        is still reachable and correct.  The mutation M_enabledAlways (flag=True when
        called here) now changes the assertion: drive items appear instead of just
        the agent item → 'kinds == {"agent"}' fails.
        """
        monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", False)
        vehicle = _make_vehicle(fleet, 0)
        loc = _LOCATIONS[fleet]
        # bookings=None is intentional: the gate must fire before the rental
        # bookings check so rental fleets in FWE mode also return only agent.
        items = planner.plan_vehicle_day(
            vehicle, self._PLAN_DATE,
            location=loc, is_fwe=True,
        )
        kinds = {i["kind"] for i in items}
        assert kinds == {"agent"}, (
            f"fleet={fleet!r}: expected only {{'agent'}} but got {kinds!r}; "
            "while FWE_LIVE_DRIVES_ENABLED=False no drive/depot_session/fault may appear"
        )


# ---------------------------------------------------------------------------
# Test 7: Backfill parity — slot and rental-count rules
# ---------------------------------------------------------------------------

_BACKFILL_PATH = os.path.join(
    _REPO_ROOT, "deployment", "scripts", "backfill_managed_fleet_history.py"
)
_backfill = None
_BACKFILL_AVAILABLE = False
try:
    _bf_spec = importlib.util.spec_from_file_location(
        "_backfill_managed_fleet_history_g62_parity", _BACKFILL_PATH
    )
    _backfill = importlib.util.module_from_spec(_bf_spec)
    _bf_spec.loader.exec_module(_backfill)
    _BACKFILL_AVAILABLE = True
except Exception as _bf_err:
    _BACKFILL_ERROR = str(_bf_err)


@pytest.mark.skipif(
    not _BACKFILL_AVAILABLE,
    reason=f"backfill module not importable from {_BACKFILL_PATH}",
)
class TestBackfillParity:
    """Planner helpers mirror backfill helpers on shared inputs.

    The planner's _place_in_window, _rental_trip_count, and _split_across_segments
    must produce the same results as the backfill's versions when given equivalent
    inputs.

    Differences in types are bridged in the test:
      • Backfill _place_in_window takes a list[float] for duration_s;
        planner takes a scalar float. A uniform list is passed to backfill.
      • Backfill _booked_segments and helpers return/consume 3-tuples
        (s, e, location_id); planner uses 2-tuples (s, e).
        Conversion is done before comparison.

    Mutation caught: altering _place_in_window's slot calculation or centring
    formula makes the planner deviate from backfill on the shared inputs.
    """

    _WS = datetime.datetime(2025, 10, 6, 8, 0, tzinfo=_UTC)
    _WE = datetime.datetime(2025, 10, 6, 22, 0, tzinfo=_UTC)
    _DUR_S = 3000.0  # 50 min — matches demo-rental-carshare row
    _N = 4

    def test_place_in_window_matches_backfill(self) -> None:
        """_place_in_window gives same starts as backfill version with uniform durations."""
        planner_starts = planner._place_in_window(
            self._WS, self._WE, self._N, self._DUR_S
        )
        backfill_starts = _backfill._place_in_window(
            self._WS, self._WE, self._N, [self._DUR_S] * self._N
        )
        assert planner_starts == backfill_starts, (
            f"planner._place_in_window mismatch with backfill:\n"
            f"  planner : {planner_starts}\n"
            f"  backfill: {backfill_starts}"
        )

    def test_rental_trip_count_matches_backfill(self) -> None:
        """_rental_trip_count matches backfill on two-segment input."""
        seg1_s = datetime.datetime(2025, 10, 6, 15, 0, tzinfo=_UTC)
        seg1_e = datetime.datetime(2025, 10, 6, 18, 0, tzinfo=_UTC)
        seg2_s = datetime.datetime(2025, 10, 6, 19, 0, tzinfo=_UTC)
        seg2_e = datetime.datetime(2025, 10, 6, 23, 0, tzinfo=_UTC)

        # Planner uses 2-tuples; backfill uses 3-tuples
        planner_segs = [(seg1_s, seg1_e), (seg2_s, seg2_e)]
        backfill_segs = [(seg1_s, seg1_e, "loc-1"), (seg2_s, seg2_e, "loc-2")]

        trips_per_day = 2
        window_h = 14.0  # 08:00-22:00

        p = planner._rental_trip_count(planner_segs, trips_per_day, window_h)
        b = _backfill._rental_trip_count(backfill_segs, trips_per_day, window_h)
        assert p == b, (
            f"planner._rental_trip_count={p} != backfill._rental_trip_count={b} "
            f"on trips_per_day={trips_per_day} window_h={window_h}"
        )

    def test_split_across_segments_matches_backfill(self) -> None:
        """_split_across_segments matches backfill on multi-segment input."""
        seg1_s = datetime.datetime(2025, 10, 6, 15, 0, tzinfo=_UTC)
        seg1_e = datetime.datetime(2025, 10, 6, 17, 0, tzinfo=_UTC)   # 2 h
        seg2_s = datetime.datetime(2025, 10, 6, 18, 0, tzinfo=_UTC)
        seg2_e = datetime.datetime(2025, 10, 6, 22, 0, tzinfo=_UTC)   # 4 h
        seg3_s = datetime.datetime(2025, 10, 6, 22, 30, tzinfo=_UTC)
        seg3_e = datetime.datetime(2025, 10, 6, 23, 30, tzinfo=_UTC)  # 1 h

        planner_segs = [(seg1_s, seg1_e), (seg2_s, seg2_e), (seg3_s, seg3_e)]
        backfill_segs = [(s, e, "loc") for s, e in planner_segs]
        n = 7

        p = planner._split_across_segments(n, planner_segs)
        b = _backfill._split_across_segments(n, backfill_segs)
        assert p == b, (
            f"planner._split_across_segments={p} != backfill._split_across_segments={b} "
            f"for n={n} over 3 segments"
        )

    def test_split_across_segments_sum_equals_n(self) -> None:
        """_split_across_segments outputs always sum to n (sanity for both impls)."""
        for n in range(2, 12):
            for k in range(1, n + 1):
                segs = [
                    (
                        datetime.datetime(2025, 10, 6, h, 0, tzinfo=_UTC),
                        datetime.datetime(2025, 10, 6, h + 1, 0, tzinfo=_UTC),
                    )
                    for h in range(k)
                ]
                p = planner._split_across_segments(n, segs)
                assert sum(p) == n, f"split sum mismatch: n={n} k={k} got {p}"


# ---------------------------------------------------------------------------
# Test 8: Depot session energy accounting
# ---------------------------------------------------------------------------

class TestMQTTDirectDutyWindow:
    """U3: MQTT-direct vehicles have no 'agent' item and all drives inside the duty window.

    Mutation caught (m3): giving every vehicle a 24-hour agent item fires the
    'no agent item' assertion for is_fwe=False vehicles.
    """

    @pytest.mark.parametrize("fleet", [
        "demo-lastmile-delivery",
        "demo-field-service",
        "demo-city-public",
    ])
    def test_no_agent_item_for_mqtt_direct(self, fleet: str) -> None:
        """No 'agent' item appears in a plan produced with is_fwe=False."""
        for vehicle in _vehicles_for_fleet(fleet, 3):
            for plan_date in _14_DATES:
                items = _plan(vehicle, plan_date, is_fwe=False)
                agent_items = [i for i in items if i["kind"] == "agent"]
                assert agent_items == [], (
                    f"is_fwe=False plan for fleet={fleet!r} vehicle={vehicle['vehicleId']!r} "
                    f"date={plan_date!r} contains {len(agent_items)} 'agent' item(s); "
                    f"MQTT-direct vehicles must not get an agent item"
                )

    @pytest.mark.parametrize("fleet", [
        "demo-lastmile-delivery",
        "demo-field-service",
        "demo-city-public",
    ])
    def test_drives_inside_local_duty_window(self, fleet: str) -> None:
        """Every drive [startAt, startAt+dur) lies inside the fleet's local duty window.

        Mutation caught (m3, m8): trips outside the duty window fire this assertion.
        """
        import yaml
        from zoneinfo import ZoneInfo
        duty_cycle_path = os.path.join(_REPO_ROOT, "deployment", "config", "duty_cycle.yaml")
        with open(duty_cycle_path, encoding="utf-8") as fh:
            table = yaml.safe_load(fh)
        row = table[fleet]
        dur_s = row["miles_per_trip"] / row["avg_speed_mph"] * 3600.0
        tz = ZoneInfo(row["timezone"])
        oh = row["operating_hours"]

        for vehicle in _vehicles_for_fleet(fleet, 3):
            for plan_date in _14_DATES:
                items = _plan(vehicle, plan_date, is_fwe=False)
                ws, we = planner._duty_window_utc(plan_date, oh, tz) or (None, None)
                if ws is None:
                    continue
                for item in items:
                    if item["kind"] != "drive":
                        continue
                    s = datetime.datetime.fromisoformat(item["startAt"].replace("Z", "+00:00"))
                    e = s + datetime.timedelta(seconds=dur_s)
                    assert s >= ws, (
                        f"MQTT-direct drive for fleet={fleet!r} on {plan_date!r} "
                        f"starts at {item['startAt']} before duty window start {ws.isoformat()}"
                    )
                    assert e <= we, (
                        f"MQTT-direct drive for fleet={fleet!r} on {plan_date!r} "
                        f"ends at {e.isoformat()} after duty window end {we.isoformat()}"
                    )
    """Depot session kwh and socAfterPct are internally consistent.

    Checks:
      • kwh == (socAfterPct - socBeforePct) / 100 * cap within 0.01 kWh
      • socAfterPct == planner.day_start_soc(vehicleId, next_day)

    Mutation caught: a stub that sets kwh=0 or socAfterPct=socBeforePct
    violates the energy equation and the day_start_soc assertion.
    """

    def _collect_depot_sessions(self) -> list:
        """Gather depot_session items from field-service and lastmile across 60 dates."""
        results = []
        for fleet in ("demo-field-service", "demo-lastmile-delivery"):
            for vehicle in _vehicles_for_fleet(fleet, 5):
                loc = _LOCATIONS[fleet]
                for plan_date in _60_DATES:
                    items = planner.plan_vehicle_day(
                        vehicle, plan_date, location=loc, is_fwe=False
                    )
                    for item in items:
                        if item["kind"] == "depot_session":
                            results.append((vehicle, plan_date, item))
        return results

    def test_at_least_one_depot_session_found(self) -> None:
        """At least one depot session exists in the sample (non-vacuous test)."""
        sessions = self._collect_depot_sessions()
        assert sessions, (
            "No depot_session items found across field-service + lastmile × 60 dates × 5 vehicles"
        )

    def test_depot_kwh_equals_soc_delta_times_cap(self) -> None:
        """depot.kwh == (socAfterPct - socBeforePct) / 100 * batteryCapacityKwh within 0.01."""
        sessions = self._collect_depot_sessions()
        for vehicle, plan_date, ds in sessions:
            cap = vehicle["batteryCapacityKwh"]
            before = ds["socBeforePct"]
            after = ds["socAfterPct"]
            expected_kwh = (after - before) / 100.0 * cap
            actual_kwh = ds["kwh"]
            assert abs(actual_kwh - expected_kwh) <= 0.01, (
                f"Depot kwh mismatch for {vehicle['vehicleId']!r} {plan_date!r}:\n"
                f"  actual kwh  : {actual_kwh}\n"
                f"  expected kwh: {expected_kwh:.3f} "
                f"(= ({after} - {before}) / 100 * {cap})"
            )

    def test_depot_soc_after_equals_next_day_start_soc(self) -> None:
        """depot.socAfterPct == planner.day_start_soc(vehicleId, next_day).

        Mutation caught: a depot session that charges to a hardcoded value instead
        of the deterministic next-day draw would differ here.
        """
        sessions = self._collect_depot_sessions()
        for vehicle, plan_date, ds in sessions:
            vid = vehicle["vehicleId"]
            next_date = (
                datetime.date.fromisoformat(plan_date) + datetime.timedelta(days=1)
            ).isoformat()
            expected = planner.day_start_soc(vid, next_date)
            actual = ds["socAfterPct"]
            assert actual == expected, (
                f"Depot socAfterPct={actual!r} != day_start_soc({vid!r}, {next_date!r})={expected!r}"
            )



# ── architect additions (2026-10-10): review cycle 1 A-W1, A-W3, A-W4, A-W5 ──────

_HOME = {"locationId": "LOC-HOME", "latitude": 41.881, "longitude": -87.63, "timeZone": "America/Chicago"}
_AWAY = {"locationId": "LOC-AWAY", "latitude": 41.95, "longitude": -87.70, "timeZone": "America/Chicago"}


def _ts(v):
    return datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))


def _rental(vid="R-4"):
    # R-4 is a vehicle the rental drive-day draw admits on 2026-10-12, the date these
    # tests plan (5.5 (a), 2026-10-17; R-1 is skipped that day). The draw's own tests are
    # at the end of this file.
    return {"vehicleId": vid, "vin": "MRD" + vid, "fleetId": "demo-rental-carshare", "fuelType": "electric"}


def _book(s, e, loc="LOC-HOME", outcome="fulfilled"):
    return {"start_at": s, "end_at": e, "outcome": outcome, "location_id": loc}


def test_rental_trip_runs_at_the_bookings_location():
    """A-W3: a booking at another location puts the trip there (U4), not at home."""
    items = planner.plan_vehicle_day(
        _rental(), "2026-10-12", location=_HOME, is_fwe=False,
        bookings=[_book("2026-10-12T15:00:00Z", "2026-10-12T18:00:00Z", loc="LOC-AWAY")],
        locations={"LOC-AWAY": _AWAY})
    drives = [i for i in items if i["kind"] == "drive"]
    assert drives and all(d["locationId"] == "LOC-AWAY" for d in drives), drives
    assert drives[0]["cityLat"] == round(_AWAY["latitude"], 3)


def test_rental_booking_at_an_unknown_location_is_skipped():
    items = planner.plan_vehicle_day(
        _rental(), "2026-10-12", location=_HOME, is_fwe=False,
        bookings=[_book("2026-10-12T15:00:00Z", "2026-10-12T18:00:00Z", loc="LOC-NOWHERE")])
    assert [i for i in items if i["kind"] == "drive"] == []


def test_rental_trip_miles_follow_the_segment_share():
    """A-W4: a 3-hour booking gives trips_per_day x miles_per_trip x 3/14 miles (2 x 25 x 3/14)."""
    items = planner.plan_vehicle_day(
        _rental(), "2026-10-12", location=_HOME, is_fwe=False,
        bookings=[_book("2026-10-12T15:00:00Z", "2026-10-12T18:00:00Z")])
    drives = [i for i in items if i["kind"] == "drive"]
    assert sum(d["plannedMiles"] for d in drives) == pytest.approx(2 * 25 * 3 / 14, abs=0.01)


def test_rental_depot_session_starts_after_the_booking_ends():
    """A-W5: the car is with a customer until its booking ends; no depot charge before then."""
    for d in ("2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15", "2026-10-16"):
        items = planner.plan_vehicle_day(
            _rental(), d, location=_HOME, is_fwe=False,
            bookings=[_book(f"{d}T15:00:00Z", f"{d}T23:30:00Z")])
        for it in items:
            if it["kind"] == "depot_session":
                assert _ts(it["startAt"]) >= _ts(f"{d}T23:30:00Z"), it
                return
    pytest.fail("no depot session in five days: the fixture no longer exercises A-W5")


_FWE_WINDOW_TABLE = {
    "demo-field-service": {
        "weekdays": [0, 1, 2, 3, 4, 5, 6], "trips_per_day": 1, "miles_per_trip": 25,
        "operating_hours": [7, 8], "timezone": "UTC", "avg_speed_mph": 30, "safety_event_rate": 0.015,
    },
}


def test_fwe_trip_starting_before_the_refresh_window_is_moved_out_of_it(monkeypatch):
    """A-W1: a 50-minute trip planned at 07:05 UTC would run through 08:00; FWE moves it to 08:30."""
    monkeypatch.setattr(planner, 'FWE_LIVE_DRIVES_ENABLED', True)
    loc = dict(_HOME, timeZone="UTC")
    v = {"vehicleId": "F-1", "vin": "MRDF1", "fleetId": "demo-field-service", "fuelType": "electric"}
    items = planner.plan_vehicle_day(v, "2026-10-12", location=loc, is_fwe=True, duty_cycle=_FWE_WINDOW_TABLE)
    ws, we = _ts("2026-10-12T07:45:00Z"), _ts("2026-10-12T08:30:00Z")
    for d in (i for i in items if i["kind"] == "drive"):
        assert not (_ts(d["startAt"]) < we and _ts(d["endAt"]) > ws), d
    control = planner.plan_vehicle_day(dict(v, vehicleId="F-2"), "2026-10-12", location=loc, is_fwe=False,
                                       duty_cycle=_FWE_WINDOW_TABLE)
    assert any(_ts(d["startAt"]) < we and _ts(d["endAt"]) > ws for d in control if d["kind"] == "drive"), \
        "control: the same trip without FWE must touch the window, else this test proves nothing"


def test_fwe_rental_trip_shifted_out_of_its_booking_is_dropped(monkeypatch):
    """A-W1 (U4 half): an FWE rental booking 07:00-08:40 cannot hold a trip moved to 08:30."""
    monkeypatch.setattr(planner, 'FWE_LIVE_DRIVES_ENABLED', True)
    v = _rental("RF-1")
    items = planner.plan_vehicle_day(
        v, "2026-10-12", location=_HOME, is_fwe=True,
        bookings=[_book("2026-10-12T07:00:00Z", "2026-10-12T08:40:00Z")])
    for d in (i for i in items if i["kind"] == "drive"):
        assert _ts(d["endAt"]) <= _ts("2026-10-12T08:40:00Z"), d
        assert not (_ts(d["startAt"]) < _ts("2026-10-12T08:30:00Z") and _ts(d["endAt"]) > _ts("2026-10-12T07:45:00Z")), d



def test_booking_with_no_outcome_key_is_skipped():
    """S-L5: a booking dict without an 'outcome' key is not treated as fulfilled.

    On unchanged code: b.get("outcome", "fulfilled") returns "fulfilled" when
    the key is absent, so the booking is processed and a drive is planned.
    Fix: b.get("outcome") != "fulfilled" — a missing key returns None, which
    != "fulfilled", so the booking is skipped and no drive is produced.

    Mutation caught: reverting to b.get("outcome", "fulfilled") causes the
    booking to be treated as fulfilled again and a drive to appear.
    """
    v = _rental("S5-2")   # admitted on 2026-10-12 (S5-1 is skipped: the test would be vacuous)
    booking_no_outcome = {
        "start_at": "2026-10-12T15:00:00Z",
        "end_at": "2026-10-12T18:00:00Z",
        # intentionally omit 'outcome' key
        "vehicle_id": v["vehicleId"],
    }
    items = planner.plan_vehicle_day(
        v, "2026-10-12", location=_HOME, is_fwe=False,
        bookings=[booking_no_outcome],
    )
    drives = [i for i in items if i["kind"] == "drive"]
    assert drives == [], (
        "a booking with no 'outcome' key must be skipped (treated as non-fulfilled); "
        f"got {len(drives)} drive(s) — b.get('outcome', 'fulfilled') default is still active (S-L5)"
    )



def test_fwe_gated_agent_item_matches_drives_enabled_agent(monkeypatch):
    """S-1: the all-day gated agent (FWE_LIVE_DRIVES_ENABLED=False) has no extra mode field.
    Stage 3 extension: plan_vehicle_day with FWE_LIVE_DRIVES_ENABLED=True emits NO
    agent items — plan_live_tier_day adds per-drive-window agents instead.

    Mutation caught (A3-2): adding mode='fwe' to the gated return adds a spurious
    field that distinguishes it from the standard _item() output.
    Mutation caught (M_allDay): if plan_vehicle_day re-emits the all-day agent when
    FWE_LIVE_DRIVES_ENABLED=True, agent_items_on will be non-empty → assertion fails.
    """
    vehicle = _make_vehicle("demo-lastmile-delivery", 0)
    loc = _LOCATIONS["demo-lastmile-delivery"]

    # Gate off — explicitly patch to False (L3-C1: module default is now True)
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", False)
    off = planner.plan_vehicle_day(vehicle, _BASE_DATE, location=loc, is_fwe=True)

    # The gated return must be a single all-day agent item with no mode field.
    assert len(off) == 1 and off[0]["kind"] == "agent", (
        "FWE_LIVE_DRIVES_ENABLED=False must return exactly one agent item; "
        f"got {len(off)} items: {[i['kind'] for i in off]}"
    )
    assert "mode" not in off[0], (
        "A3-2 mutation caught: gated agent must have no 'mode' field. "
        f"Got off[0]={off[0]!r}"
    )

    # Gate on: plan_vehicle_day must emit NO agent items (plan_live_tier_day adds them).
    monkeypatch.setattr(planner, "FWE_LIVE_DRIVES_ENABLED", True)
    on = planner.plan_vehicle_day(vehicle, _BASE_DATE, location=loc, is_fwe=True)

    agent_items_on = [i for i in on if i.get("kind") == "agent"]
    assert not agent_items_on, (
        "Stage 3: plan_vehicle_day must emit NO agent items when FWE_LIVE_DRIVES_ENABLED=True. "
        "plan_live_tier_day emits per-drive-window agent items instead. "
        "M_allDay mutation: if plan_vehicle_day restores the all-day agent, "
        "agent_items_on is non-empty → fails. "
        f"Got {len(agent_items_on)} agent item(s): {agent_items_on}"
    )



# ── rental drive-day draw (stage 2 task 5.5, the user's (a), 2026-10-17) ──────
#
# A rental vehicle drives on a UTC day iff it has a fulfilled booking segment that day
# AND sha256("rental-drive-day|<vehicleId>|<YYYY-MM-DD>")[:8] / 2**64 < days_per_week / 7.
# The backfill and top-up take the same draw (deployment/scripts/tests/
# test_backfill_rental_drive_days.py); no plan version in the key, so every writer agrees.

def _reference_drive_draw(vehicle_id: str, day: str) -> float:
    h = __import__("hashlib").sha256(f"rental-drive-day|{vehicle_id}|{day}".encode()).digest()
    return int.from_bytes(h[:8], "big") / float(1 << 64)


def _find_rental(prefix: str, day: str, drives: bool) -> str:
    for k in range(200):
        vid = f"{prefix}-{k:03d}"
        if (_reference_drive_draw(vid, day) < 5 / 7) is drives:
            return vid
    raise AssertionError(f"no {'driving' if drives else 'skipped'} vehicle on {day}")


def _full_day(day: str) -> list:
    return [_book(f"{day}T13:00:00Z", f"{day}T23:00:00Z")]


def test_planner_drive_day_draw_matches_the_reference_key():
    """Mutations caught: another key prefix, the VIN or plan_version in the key, a flipped comparison."""
    seen = {True: 0, False: 0}
    for k in range(40):
        vid = f"R-KEY-{k:03d}"
        for day in _date_range("2026-07-14", 30):
            want = _reference_drive_draw(vid, day) < 5 / 7
            assert planner._rental_drives_on_day(vid, day, 5) is want, (vid, day)
            seen[want] += 1
    assert seen[True] and seen[False], seen


def test_planner_drive_day_share_follows_days_per_week():
    vids = [f"R-SHARE-{k:03d}" for k in range(120)]
    days = _date_range("2026-07-14", 90)

    def share(dpw):
        return sum(planner._rental_drives_on_day(v, d, dpw) for v in vids for d in days) / (len(vids) * len(days))

    assert share(5) == pytest.approx(5 / 7, abs=0.015)
    assert share(2) == pytest.approx(2 / 7, abs=0.015)
    assert share(7) == 1.0
    for bad in (0, -1, 7.5):
        with pytest.raises(planner.PlanInputError):
            planner._rental_drives_on_day("R-BAD-001", "2026-08-01", bad)


def test_planner_booked_day_the_draw_skips_has_no_drive_and_no_depot_session():
    """Positive control: the same bookings on a driving vehicle give drives.

    Mutation caught: the draw ignored in the planner (every booked day drives).
    """
    day = "2026-10-12"
    skip = _rental(_find_rental("R-SKIP", day, drives=False))
    drive = _rental(_find_rental("R-DRIVE", day, drives=True))
    items = planner.plan_vehicle_day(skip, day, location=_HOME, is_fwe=False, bookings=_full_day(day))
    assert [i["kind"] for i in items] == [], items
    control = planner.plan_vehicle_day(drive, day, location=_HOME, is_fwe=False, bookings=_full_day(day))
    assert any(i["kind"] == "drive" for i in control)


def test_planner_rental_drive_days_are_exactly_the_draws_set():
    """Over 60 booked days, the planner drives on the draw's days and no other."""
    days = _date_range("2026-08-01", 60)
    for k in range(3):
        v = _rental(f"R-WIN-{k:03d}")
        got = {d for d in days if any(i["kind"] == "drive" for i in planner.plan_vehicle_day(
            v, d, location=_HOME, is_fwe=False, bookings=_full_day(d)))}
        want = {d for d in days if _reference_drive_draw(v["vehicleId"], d) < 5 / 7}
        assert got == want, v["vehicleId"]
        assert 0.5 < len(want) / len(days) < 0.9


@pytest.mark.parametrize("dpw", [7, 2])
def test_planner_share_is_read_from_the_rental_row(dpw):
    """The planner takes days_per_week from the duty row it is given, not a hardcoded 5."""
    import yaml
    with open(os.path.join(_REPO_ROOT, "deployment", "config", "duty_cycle.yaml"), encoding="utf-8") as fh:
        table = yaml.safe_load(fh)
    table["demo-rental-carshare"] = dict(table["demo-rental-carshare"], days_per_week=dpw)
    days = _date_range("2026-08-01", 30)
    v = _rental("R-ROWDPW-001")
    got = {d for d in days if any(i["kind"] == "drive" for i in planner.plan_vehicle_day(
        v, d, location=_HOME, is_fwe=False, bookings=_full_day(d), duty_cycle=table))}
    want = {d for d in days if _reference_drive_draw(v["vehicleId"], d) < dpw / 7}
    assert got == want
    assert want != {d for d in days if _reference_drive_draw(v["vehicleId"], d) < 5 / 7}


def test_planner_unsettled_bookings_still_raise_on_a_day_the_draw_skips():
    """The draw does not turn unreadable bookings into an empty plan (U4)."""
    day = "2026-10-12"
    v = _rental(_find_rental("R-UNSET", day, drives=False))
    with pytest.raises(planner.BookingsUnavailable):
        planner.plan_vehicle_day(v, day, location=_HOME, is_fwe=False, bookings=None)


def test_planner_rental_row_without_days_per_week_is_refused():
    import yaml
    with open(os.path.join(_REPO_ROOT, "deployment", "config", "duty_cycle.yaml"), encoding="utf-8") as fh:
        table = yaml.safe_load(fh)
    row = dict(table["demo-rental-carshare"])
    row.pop("days_per_week")
    row["weekdays"] = [0, 1, 2, 3, 4]
    table["demo-rental-carshare"] = row
    with pytest.raises(planner.PlanInputError, match="days_per_week"):
        planner.plan_vehicle_day(_rental(), "2026-10-12", location=_HOME, is_fwe=False,
                                 bookings=_full_day("2026-10-12"), duty_cycle=table)


@pytest.mark.skipif(not _BACKFILL_AVAILABLE, reason="backfill module not importable")
@pytest.mark.parametrize("dpw", [5, 2, 7])
def test_planner_drive_day_draw_matches_backfill(dpw):
    """The live planner and the backfill/top-up agree on every (vehicle, day) (no plan version)."""
    for k in range(30):
        vid = f"MRDN-PARITY-{k:03d}"
        for day in _date_range("2026-07-14", 40):
            assert planner._rental_drives_on_day(vid, day, dpw) is \
                _backfill.rental_drives_on_day(vid, day, dpw), (vid, day, dpw)


@pytest.mark.parametrize("vid, day", [
    ("veh-demo-ren-000", "2025-10-06"),   # TestRentalRules
    ("R-4", "2026-10-12"),                # the _rental() default
    ("RF-1", "2026-10-12"),               # test_fwe_rental_trip_shifted_out_of_its_booking_is_dropped
    ("S5-2", "2026-10-12"),               # test_booking_with_no_outcome_key_is_skipped
    ("veh-rt-demo-r", "2026-10-06"),      # test_dispatcher.py round trip (f"veh-rt-{fleet[:6]}")
])
def test_older_rental_test_fixtures_are_driving_days(vid, day):
    """Negative rental tests ("no drive") on a skipped day would pass vacuously."""
    assert planner._rental_drives_on_day(vid, day, 5), (vid, day)
