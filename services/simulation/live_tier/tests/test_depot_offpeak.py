"""Depot charging starts after the evening peak ADP prices (CMS issue 2026-11-02-depot-charging-at-peak).

ADP's cost generator prices a depot session ``peak`` when at least half of it lies inside the local
16:00-21:00 window, in the fleet's zone from the shared duty-cycle table
(``fleet_cost_events/generator.py``: ``_DEPOT_PEAK_WINDOW_LOCAL``, ``_session_tariff_band_depot``;
``_shared/duty_cycle.py``: ``timezone_for``). The planner starts a depot session at the later of
(last trip end + ``DEPOT_DELAY_MIN``) and 21:00 on the duty day in that same zone, unless the charge
would then end after the car's next duty start (in the zone its trips are placed in), reach the next
peak window or end too late for the dispatcher: then it keeps the old start and the item says why.

The ADP-parity tests read ADP ``main`` with ``git show`` (``ADP_REPO_ROOT``, default
``~/automotive-data-platform-on-aws``) and skip when that repo is not on disk.
"""
from __future__ import annotations

import ast
import datetime
import importlib.util
import os
import subprocess
import sys
import types
from typing import Optional
from zoneinfo import ZoneInfo

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVICES = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_REPO_ROOT = os.path.dirname(_SERVICES)
for _p in (_SERVICES,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from simulation.live_tier import planner  # noqa: E402

_UTC = datetime.timezone.utc
_ADP_REPO = os.environ.get(
    "ADP_REPO_ROOT", os.path.join(os.path.expanduser("~"), "automotive-data-platform-on-aws"))
_ADP_GENERATOR = "platform-foundation/source/data-products/fleet_cost_events/generator.py"
_ADP_DUTY_CYCLE_PY = "platform-foundation/source/data-products/_shared/duty_cycle.py"
_CMS_DUTY_CYCLE_YAML = os.path.join(_REPO_ROOT, "deployment", "config", "duty_cycle.yaml")

_LOC = {
    "chicago": {"locationId": "loc-chi", "latitude": 41.881, "longitude": -87.623,
                "timeZone": "America/Chicago"},
    "la": {"locationId": "loc-la", "latitude": 34.052, "longitude": -118.244,
           "timeZone": "America/Los_Angeles"},
    # A Phoenix depot in a Chicago-zoned fleet: the planner places trips in Phoenix time,
    # ADP prices the session in the fleet's (Chicago) zone.
    "phoenix": {"locationId": "loc-phx", "latitude": 33.448, "longitude": -112.074,
                "timeZone": "America/Phoenix"},
}
_FLEET_LOC = {
    "demo-lastmile-delivery": "chicago",
    "demo-field-service": "phoenix",
    "demo-city-public": "la",
}
_TUE_CST = "2026-11-03"   # after 2026-11-01: Chicago UTC-6, LA UTC-8
_TUE_CDT = "2026-10-27"   # before: Chicago UTC-5, LA UTC-7


def _ts(s: str) -> datetime.datetime:
    return planner._parse_ts(s)


def _vehicles(fleet: str, n: int = 12) -> list:
    return [{"vehicleId": f"VH-{fleet[5:9].upper()}-{i:03d}", "vin": f"VIN{fleet[5:9].upper()}{i:011d}",
             "fleetId": fleet, "fuelType": "electric", "batteryCapacityKwh": 75.0} for i in range(n)]


def _depots_vehicle_day(fleet: str, plan_date: str, duty: dict) -> list:
    out = []
    for v in _vehicles(fleet):
        items = planner.plan_vehicle_day(v, plan_date, location=_LOC[_FLEET_LOC[fleet]], is_fwe=True,
                                         duty_cycle=duty)
        out += [(v, items, it) for it in items if it["kind"] == "depot_session"]
    return out


def _depots_live_tier_day(plan_date: str, duty: dict) -> list:
    vehicles = [v for f in _FLEET_LOC for v in _vehicles(f, 6)]
    locs = {v["vehicleId"]: _LOC[_FLEET_LOC[v["fleetId"]]] for v in vehicles}
    items = planner.plan_live_tier_day(vehicles, plan_date, n_non_live_tier=1, snapshot_fn=None,
                                       duty_cycle=duty, locations=locs)
    return [it for it in items if it["kind"] == "depot_session"], items


@pytest.fixture(scope="module")
def duty() -> dict:
    return planner.load_duty_cycle(_CMS_DUTY_CYCLE_YAML)


# ── The rule, end to end ──────────────────────────────────────────────────────

_EXPECTED_START = {
    # 21:00 in the FLEET's zone (Chicago for field-service, whose depot is in Phoenix).
    ("demo-lastmile-delivery", _TUE_CST): "2026-11-04T03:00:00Z",
    ("demo-field-service", _TUE_CST): "2026-11-04T03:00:00Z",
    ("demo-city-public", _TUE_CST): "2026-11-04T05:00:00Z",
    ("demo-lastmile-delivery", _TUE_CDT): "2026-10-28T02:00:00Z",
    ("demo-field-service", _TUE_CDT): "2026-10-28T02:00:00Z",
    ("demo-city-public", _TUE_CDT): "2026-10-28T04:00:00Z",
}


@pytest.mark.parametrize("fleet,plan_date", sorted(_EXPECTED_START))
def test_depot_session_starts_when_the_fleet_zone_peak_ends(duty, fleet, plan_date):
    depots = _depots_vehicle_day(fleet, plan_date, duty)
    assert len(depots) >= 3, f"fixture planned only {len(depots)} depot sessions for {fleet}"
    for v, items, dep in depots:
        last_drive_end = max(_ts(i["endAt"]) for i in items if i["kind"] == "drive")
        assert dep["startAt"] == _EXPECTED_START[(fleet, plan_date)], (v["vehicleId"], dep["startAt"])
        assert dep["depotStartRule"] == "after_peak"
        assert "depotStartReason" not in dep
        assert _ts(dep["startAt"]) >= last_drive_end + datetime.timedelta(minutes=planner.DEPOT_DELAY_MIN)
        dur = (_ts(dep["endAt"]) - _ts(dep["startAt"])).total_seconds()
        assert dur == int(dep["kwh"] / planner.DEPOT_CHARGE_KW * 3600.0) or abs(
            dur - dep["kwh"] / planner.DEPOT_CHARGE_KW * 3600.0) < 2
        assert dep["planHash"] == planner.plan_hash(dep)


@pytest.mark.parametrize("plan_date", [_TUE_CST, _TUE_CDT])
def test_production_path_keeps_the_after_peak_start_after_the_stagger(duty, plan_date):
    """plan_live_tier_day moves each depot session behind its car's last (staggered) drive; the move
    must apply the same rule, or every FleetWise car's session goes back to the peak."""
    depots, items = _depots_live_tier_day(plan_date, duty)
    assert len(depots) >= 6
    for dep in depots:
        assert dep["startAt"] == _EXPECTED_START[(dep["fleetId"], plan_date)], (dep["sk"], dep["startAt"])
        assert dep["depotStartRule"] == "after_peak"
        last = max(_ts(i["endAt"]) for i in items
                   if i["kind"] == "drive" and i["vehicleId"] == dep["vehicleId"])
        assert _ts(dep["startAt"]) >= last + datetime.timedelta(minutes=planner.DEPOT_DELAY_MIN)
        assert dep["planHash"] == planner.plan_hash(dep)


@pytest.mark.parametrize("plan_date", [_TUE_CST, _TUE_CDT])
def test_no_planned_depot_session_touches_the_local_peak(duty, plan_date):
    """Model of ADP's band without ADP on disk: zero overlap with [16:00, 21:00) in the fleet zone."""
    lo, hi = planner.DEPOT_PEAK_WINDOW_LOCAL
    depots, _ = _depots_live_tier_day(plan_date, duty)
    for dep in depots:
        zone = ZoneInfo(duty[dep["fleetId"]]["timezone"])
        s, e = _ts(dep["startAt"]), _ts(dep["endAt"])
        d = s.astimezone(zone).date() - datetime.timedelta(days=1)
        while d <= e.astimezone(zone).date():
            w0 = datetime.datetime.combine(d, datetime.time(lo), tzinfo=zone)
            w1 = datetime.datetime.combine(d, datetime.time(0), tzinfo=zone) + datetime.timedelta(hours=hi)
            assert not (s < w1 and e > w0), (dep["sk"], dep["startAt"], dep["endAt"], w0, w1)
            d += datetime.timedelta(days=1)


def test_a_charge_that_cannot_fit_keeps_the_old_start_and_says_why(duty, monkeypatch):
    """At 0.1 kW a charge of more than ~1 kWh runs past the next duty start: such a car keeps the
    start 15 minutes after its last drive (today's behaviour), and the item records why."""
    monkeypatch.setattr(planner, "DEPOT_CHARGE_KW", 0.1)
    depots = _depots_vehicle_day("demo-lastmile-delivery", _TUE_CST, duty)
    no_fit = [(v, items, d) for v, items, d in depots if d["depotStartRule"] == "peak_no_fit"]
    assert no_fit, "no session long enough to miss the next duty start"
    nxt = "2026-11-04T13:00:00Z"   # Wednesday 07:00 CST, the delivery fleet's next duty start
    for v, items, dep in no_fit:
        last_drive_end = max(_ts(i["endAt"]) for i in items if i["kind"] == "drive")
        assert _ts(dep["startAt"]) == last_drive_end + datetime.timedelta(minutes=planner.DEPOT_DELAY_MIN)
        assert nxt in dep["depotStartReason"] and "2026-11-04T03:00:00Z" in dep["depotStartReason"]
    for v, items, dep in depots:
        if dep["depotStartRule"] == "after_peak":
            assert _ts(dep["endAt"]) <= _ts(nxt)


def test_the_stagger_move_keeps_a_no_fit_session_on_the_old_rule(duty, monkeypatch):
    monkeypatch.setattr(planner, "DEPOT_CHARGE_KW", 0.1)
    depots, items = _depots_live_tier_day(_TUE_CST, duty)
    no_fit = [d for d in depots if d["depotStartRule"] == "peak_no_fit"]
    assert no_fit
    for dep in no_fit:
        last = max(_ts(i["endAt"]) for i in items
                   if i["kind"] == "drive" and i["vehicleId"] == dep["vehicleId"])
        assert _ts(dep["startAt"]) == last + datetime.timedelta(minutes=planner.DEPOT_DELAY_MIN)
        assert "next duty start" in dep["depotStartReason"]


# ── The helpers ───────────────────────────────────────────────────────────────

_CHI = ZoneInfo("America/Chicago")


def _local(y, m, d, h, mi=0, zone=_CHI):
    return datetime.datetime(y, m, d, h, mi, tzinfo=zone).astimezone(_UTC)


def test_the_start_is_the_later_of_the_candidate_and_the_duty_days_peak_end(duty):
    row = duty["demo-lastmile-delivery"]
    two_h = datetime.timedelta(hours=2)
    nine_pm = _local(2026, 11, 3, 21)
    for cand in (_local(2026, 11, 3, 10), _local(2026, 11, 3, 14), _local(2026, 11, 3, 15, 30),
                 _local(2026, 11, 3, 18, 15), _local(2026, 11, 3, 20, 59)):
        assert planner.depot_start(cand, two_h, plan_date=_TUE_CST, row=row, peak_zone=_CHI,
                                   duty_tz=_CHI) == (nine_pm, "after_peak", None), cand
    for cand in (nine_pm, _local(2026, 11, 3, 21, 30), _local(2026, 11, 4, 0, 30)):
        assert planner.depot_start(cand, two_h, plan_date=_TUE_CST, row=row, peak_zone=_CHI,
                                   duty_tz=_CHI) == (cand, "after_peak", None), cand


def test_next_duty_start_skips_the_fleets_days_off(duty):
    fs = duty["demo-field-service"]          # weekdays Mon-Fri, 08:00 local
    assert planner.next_duty_start("2026-11-06", fs, _CHI) == _local(2026, 11, 9, 8)    # Fri -> Mon
    assert planner.next_duty_start("2026-11-03", fs, _CHI) == _local(2026, 11, 4, 8)
    dl = duty["demo-lastmile-delivery"]      # Mon-Sat, 07:00 local
    assert planner.next_duty_start("2026-11-06", dl, _CHI) == _local(2026, 11, 7, 7)    # Fri -> Sat
    rent = duty["demo-rental-carshare"]      # days_per_week: the next day
    assert planner.next_duty_start("2026-11-07", rent, _CHI) == _local(2026, 11, 8, 8)
    # Booked trips sit in bookings clipped to the UTC day: the next can start at 00:00Z.
    assert planner.next_duty_start("2026-11-07", rent, _CHI, booked=True) == datetime.datetime(
        2026, 11, 8, tzinfo=_UTC)


def _rental_booking(day: str, start_h: float, end_h: float, vid: str) -> dict:
    base = datetime.datetime.fromisoformat(day).replace(tzinfo=_UTC)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {"start_at": iso(base + datetime.timedelta(hours=start_h)),
            "end_at": iso(base + datetime.timedelta(hours=end_h)),
            "outcome": "fulfilled", "vehicle_id": vid, "location_id": "loc-chi"}


def test_a_rental_is_never_promised_an_after_peak_start(duty):
    """Review c1 W2: D+1's booked drive can start at 00:00Z; the after-peak start (03:00Z) cannot be
    promised, so a rental keeps the old start and says why."""
    checked = 0
    for i in range(40):
        vid = f"VH-RENT-{i:03d}"
        v = {"vehicleId": vid, "vin": f"VINRENT{i:010d}", "fleetId": "demo-rental-carshare",
             "fuelType": "electric", "batteryCapacityKwh": 75.0}
        day1 = planner.plan_vehicle_day(v, _TUE_CST, location=_LOC["chicago"], is_fwe=False, duty_cycle=duty,
                                        bookings=[_rental_booking(_TUE_CST, 14, 23, vid)])
        day2 = planner.plan_vehicle_day(v, "2026-11-04", location=_LOC["chicago"], is_fwe=False, duty_cycle=duty,
                                        bookings=[_rental_booking("2026-11-04", 2 + 40 / 60, 3 + 40 / 60, vid)])
        dep = [it for it in day1 if it["kind"] == "depot_session"]
        drives2 = [it for it in day2 if it["kind"] == "drive"]
        if not dep or not drives2:
            continue
        dep = dep[0]
        assert dep["depotStartRule"] == "peak_no_fit"
        assert "next duty start 2026-11-04T00:00:00Z" in dep["depotStartReason"]
        s, e = _ts(dep["startAt"]), _ts(dep["endAt"])
        for d in drives2:
            assert not (s < _ts(d["endAt"]) and e > _ts(d["startAt"])), (vid, dep["startAt"], d["startAt"])
        checked += 1
    assert checked >= 3, f"only {checked} rental cars planned a depot session and a next-day drive"


_NY = {"locationId": "loc-nyc", "latitude": 40.713, "longitude": -74.006, "timeZone": "America/New_York"}


@pytest.mark.parametrize("path", ["plan_vehicle_day", "plan_live_tier_day"])
def test_the_next_duty_start_is_in_the_trip_zone_not_the_pricing_zone(duty, monkeypatch, path):
    """Review c1 W3: a New York depot in the Chicago-zoned delivery fleet starts Wednesday's duty at
    07:00 EST = 12:00Z, an hour before 07:00 CST. A charge from 03:00Z that ends between 12:00Z
    and 13:00Z does not fit."""
    nxt = _ts("2026-11-04T12:00:00Z")
    in_gap, seen = 0, 0
    for kw in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0):
        monkeypatch.setattr(planner, "DEPOT_CHARGE_KW", kw)
        vehicles = _vehicles("demo-lastmile-delivery", 12)
        if path == "plan_vehicle_day":
            items = [it for v in vehicles for it in planner.plan_vehicle_day(
                v, _TUE_CST, location=_NY, is_fwe=True, duty_cycle=duty)]
        else:
            items = planner.plan_live_tier_day(vehicles, _TUE_CST, n_non_live_tier=1, snapshot_fn=None,
                                               duty_cycle=duty, locations={v["vehicleId"]: _NY for v in vehicles})
        for dep in (it for it in items if it["kind"] == "depot_session"):
            seen += 1
            after_end = _ts("2026-11-04T03:00:00Z") + (_ts(dep["endAt"]) - _ts(dep["startAt"]))
            if after_end > nxt:
                assert dep["depotStartRule"] == "peak_no_fit", (kw, dep["sk"], dep["endAt"])
                assert "next duty start 2026-11-04T12:00:00Z" in dep["depotStartReason"]
                in_gap += after_end <= nxt + datetime.timedelta(hours=1)
            else:
                assert (dep["depotStartRule"], dep["startAt"]) == ("after_peak", "2026-11-04T03:00:00Z")
    assert seen and in_gap, f"{seen} depot sessions, {in_gap} ending between 12:00Z and 13:00Z after peak"


def test_a_charge_the_dispatcher_could_no_longer_write_does_not_fit():
    """Review c1 S3. Honolulu (UTC-10): the peak ends 07:00Z on D+1 and Saturday's opens 02:00Z on
    D+2, after the dispatcher stops reading plan day D (00:00Z on D+2); the next duty is Monday."""
    hnl = ZoneInfo("Pacific/Honolulu")
    row = {"weekdays": [0, 1, 2, 3, 4], "operating_hours": [8, 17], "timezone": "Pacific/Honolulu"}
    cand = datetime.datetime(2026, 11, 6, 17, 15, tzinfo=hnl).astimezone(_UTC)      # Friday
    start, rule, reason = planner.depot_start(cand, datetime.timedelta(hours=17), plan_date="2026-11-06",
                                              row=row, peak_zone=hnl, duty_tz=hnl)
    assert (start, rule) == (cand, "peak_no_fit") and "too late for the dispatcher" in reason
    assert planner.depot_start(cand, datetime.timedelta(hours=16), plan_date="2026-11-06", row=row,
                               peak_zone=hnl, duty_tz=hnl)[:2] == (
        datetime.datetime(2026, 11, 7, 7, tzinfo=_UTC), "after_peak")


def test_a_charge_ending_exactly_at_the_next_duty_start_fits(duty):
    row = duty["demo-lastmile-delivery"]
    cand = _local(2026, 11, 3, 18, 15)
    nxt = _local(2026, 11, 4, 7)
    exact = nxt - _local(2026, 11, 3, 21)
    assert planner.depot_start(cand, exact, plan_date=_TUE_CST, row=row, peak_zone=_CHI,
                               duty_tz=_CHI)[:2] == (_local(2026, 11, 3, 21), "after_peak")
    start, rule, reason = planner.depot_start(cand, exact + datetime.timedelta(seconds=1),
                                              plan_date=_TUE_CST, row=row, peak_zone=_CHI, duty_tz=_CHI)
    assert (start, rule) == (cand, "peak_no_fit") and reason


def test_a_charge_reaching_the_next_days_peak_does_not_fit():
    """A fleet whose duty starts at 18:00: a 20 h charge from 21:00 ends 17:00 next day, before the
    next duty start but inside the next day's peak window."""
    row = {"weekdays": [0, 1, 2, 3, 4, 5, 6], "operating_hours": [18, 23], "timezone": "America/Chicago"}
    cand = _local(2026, 11, 3, 18, 15)
    start, rule, reason = planner.depot_start(cand, datetime.timedelta(hours=20), plan_date=_TUE_CST,
                                              row=row, peak_zone=_CHI, duty_tz=_CHI)
    assert (start, rule) == (cand, "peak_no_fit") and "next peak window" in reason
    assert planner.depot_start(cand, datetime.timedelta(hours=18), plan_date=_TUE_CST, row=row,
                               peak_zone=_CHI, duty_tz=_CHI)[:2] == (_local(2026, 11, 3, 21), "after_peak")


def test_peak_zone_is_the_fleet_rows_zone_else_default(duty):
    assert planner.depot_peak_zone(duty, "demo-field-service") == ZoneInfo("America/Chicago")
    assert planner.depot_peak_zone(duty, "demo-city-public") == ZoneInfo("America/Los_Angeles")
    assert planner.depot_peak_zone(duty, "no-such-fleet") == ZoneInfo(duty["default"]["timezone"])


# ── Parity with ADP main ──────────────────────────────────────────────────────

def _adp_main(path: str) -> str:
    if not os.path.isdir(_ADP_REPO):
        pytest.skip(f"ADP repo not found at {_ADP_REPO!r} (set ADP_REPO_ROOT)")
    r = subprocess.run(["git", "-C", _ADP_REPO, "show", f"main:{path}"], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"git show main:{path} failed: {r.stderr.strip()!r}")
    return r.stdout


def _adp_nodes(src: str, names: set) -> dict:
    found = {}
    for node in ast.parse(src).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in names:
            found[node.target.id] = node
        elif isinstance(node, ast.FunctionDef) and node.name in names:
            found[node.name] = node
    missing = names - set(found)
    assert not missing, f"not found in ADP main {_ADP_GENERATOR}: {sorted(missing)}"
    return found


def test_peak_window_is_adps():
    node = _adp_nodes(_adp_main(_ADP_GENERATOR), {"_DEPOT_PEAK_WINDOW_LOCAL"})["_DEPOT_PEAK_WINDOW_LOCAL"]
    assert tuple(ast.literal_eval(node.value)) == planner.DEPOT_PEAK_WINDOW_LOCAL


def test_peak_window_value_is_pinned():
    """Runs without ADP on disk (CI, the public mirror): a local edit must also edit ADP."""
    assert planner.DEPOT_PEAK_WINDOW_LOCAL == (16, 21)


def test_peak_zone_is_adps_timezone_for(duty):
    src = _adp_main(_ADP_DUTY_CYCLE_PY)
    mod = types.ModuleType("_adp_duty_cycle_main")
    mod.__file__ = os.path.join(_ADP_REPO, _ADP_DUTY_CYCLE_PY)   # its TABLE_PATH default; unused here
    sys.modules[mod.__name__] = mod          # dataclasses look the module up while building the class
    try:
        exec(compile(src, _ADP_DUTY_CYCLE_PY, "exec"), mod.__dict__)  # noqa: S102 - pure module, ADP main
        table = mod.load(_CMS_DUTY_CYCLE_YAML)
    finally:
        sys.modules.pop(mod.__name__, None)
    for fleet in sorted(duty) + ["no-such-fleet"]:
        assert str(planner.depot_peak_zone(duty, fleet)) == str(mod.timezone_for(table, fleet)), fleet


@pytest.mark.parametrize("plan_date", [_TUE_CST, _TUE_CDT, "2026-11-06", "2026-11-07"])
def test_adps_own_band_rule_prices_every_planned_depot_session_off_peak(duty, plan_date):
    nodes = _adp_nodes(_adp_main(_ADP_GENERATOR), {"_DEPOT_PEAK_WINDOW_LOCAL", "_session_tariff_band_depot"})
    ns = {"datetime": datetime, "Optional": Optional}
    exec(compile(ast.Module(body=[nodes["_DEPOT_PEAK_WINDOW_LOCAL"], nodes["_session_tariff_band_depot"]],
                            type_ignores=[]), _ADP_GENERATOR, "exec"), ns)  # noqa: S102
    band = ns["_session_tariff_band_depot"]
    depots, _ = _depots_live_tier_day(plan_date, duty)
    if plan_date == "2026-11-07":
        assert all(d["fleetId"] == "demo-lastmile-delivery" for d in depots)
    assert depots
    for dep in depots:
        zone = ZoneInfo(duty[dep["fleetId"]]["timezone"])
        assert band(_ts(dep["startAt"]), _ts(dep["endAt"]), zone) == "off_peak", (dep["sk"], dep["startAt"])
