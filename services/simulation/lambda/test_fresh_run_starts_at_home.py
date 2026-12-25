"""A fresh FWE run that names no city drives from the car's assigned location.

Prompt 303 (from handbacks/p292-0052Z.md Q1, PO default yes). Before, a fresh run with no
`city` drove in Seattle on both fresh paths: `_sidecar_trip_config` wrote `city: seattle`
into the sidecar's trip intent, and the separate trip task got `--city seattle`. With the
sidecar no longer masking the trip task's frames (issue 2026-12-14-fwe-scenario-drive-
reads-parked), the car showed in Seattle for the run and idled at its Seattle route end
until /stop.

Now both paths start at the location the car's new sidecar idles at (the vehicle row's
`fleetId` + `locationId`, `_vehicle_location_coords`). A request that names a city keeps
it. A multi-car trip task keeps the fallback city (one task drives every car from one
place), logged.

Run from services/simulation/lambda:
    ../../../deployment/.venv/bin/python -m pytest -q test_fresh_run_starts_at_home.py
"""
from __future__ import annotations

from decimal import Decimal

import pytest

import test_start_home_location as hl
import test_fresh_start_single_writer as fs

sl = hl.sl
NO_CITY = {k: v for k, v in hl.RUN.items() if k != "city"}
PDX = ("45.49", "-122.66")          # hl.PORTLAND, the car's assigned location
SEATTLE = "seattle"


def _intent_coords(intent):
    cfg = intent["config"]
    return str(cfg.get("cityLat")), str(cfg.get("cityLng"))


def _argv_city(cmd):
    return cmd[cmd.index("--city") + 1]


# ── Sidecar path (single car, no argv-only option) ───────────────────────────

@pytest.mark.parametrize("city", [None, "", "absent"])
def test_sidecar_trip_with_no_city_drives_from_the_cars_location(monkeypatch, city):
    _, writes, _ = fs._wire(monkeypatch)
    run = dict(NO_CITY) if city == "absent" else dict(NO_CITY, city=city)
    assert sl._start(run)["statusCode"] == 200
    (intent,) = fs._intents(writes)
    assert _intent_coords(intent) == PDX
    assert not intent["config"].get("city")


def test_sidecar_trip_that_names_a_city_keeps_it(monkeypatch):
    _, writes, _ = fs._wire(monkeypatch)
    assert sl._start(dict(NO_CITY, city="munich"))["statusCode"] == 200
    (intent,) = fs._intents(writes)
    assert intent["config"]["city"] == "munich"
    assert intent["config"].get("cityLat") is None
    assert intent["config"].get("cityLng") is None


def test_sidecar_trip_uses_the_location_of_the_cars_own_fleet(monkeypatch):
    """The coordinates come from the vehicle row's fleet, not another fleet's same id."""
    from decimal import Decimal
    ecs, vehicles, locs, writes = hl._wire(monkeypatch, vehicle=hl._vehicle(), locations={
        ("demo-city-public", hl.LOCATION): {"latitude": Decimal("30.27"),
                                            "longitude": Decimal("-97.74")},
        (hl.FLEET, hl.LOCATION): hl.PORTLAND,
    })
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: None)
    assert sl._start(dict(NO_CITY))["statusCode"] == 200
    (intent,) = [kw for kind, kw in writes if kind == "intent"]
    assert _intent_coords(intent) == PDX


# ── Trip-task path (argv-only option or more than one car) ───────────────────

@pytest.mark.parametrize("extra", [{"critical_scenario": "charging_system_failed"},
                                   {"force_brake_failure": True}])
def test_trip_task_with_no_city_drives_from_the_cars_location(monkeypatch, extra):
    ecs, _, _ = fs._wire(monkeypatch)
    assert sl._start(dict(NO_CITY, **extra))["statusCode"] == 200
    trip, ecu = fs._trip_and_ecu(ecs)
    assert hl._city(trip["command"]) == PDX
    # Same place the sidecar idles, so the car doesn't jump when the trip task stops.
    assert hl._city(ecu["command"]) == PDX
    # --city stays a valid argparse choice; the simulator's --city-lat/--city-lng win.
    assert _argv_city(trip["command"]) == SEATTLE


def test_trip_task_with_an_empty_city_drives_from_the_cars_location(monkeypatch):
    """`city: ""` used to reach the argv as `--city ""` (argparse rejects it)."""
    ecs, _, _ = fs._wire(monkeypatch)
    assert sl._start(dict(NO_CITY, city="", force_brake_failure=True))["statusCode"] == 200
    trip, _ = fs._trip_and_ecu(ecs)
    assert _argv_city(trip["command"]) == SEATTLE
    assert hl._city(trip["command"]) == PDX


def test_trip_task_that_names_a_city_keeps_it(monkeypatch):
    ecs, _, _ = fs._wire(monkeypatch)
    assert sl._start(dict(NO_CITY, city="munich", force_brake_failure=True))["statusCode"] == 200
    trip, _ = fs._trip_and_ecu(ecs)
    assert _argv_city(trip["command"]) == "munich"
    assert hl._city(trip["command"]) is None


def test_multi_car_trip_task_keeps_the_fallback_city(monkeypatch, capsys):
    """One trip task drives every car from one place; only the first car's location is
    known, so a multi-car run keeps the fallback city and says so."""
    ecs, _, _ = fs._wire(monkeypatch)
    run = dict(NO_CITY, vehicles=[{"vehicleId": hl.VEHICLE_ID, "vin": hl.VIN},
                                  {"vehicleId": "VEH-TEST-LOC-003", "vin": "VINTEST0003"}])
    assert sl._start(run)["statusCode"] == 200
    trip, _ = fs._trip_and_ecu(ecs)
    assert _argv_city(trip["command"]) == SEATTLE
    assert hl._city(trip["command"]) is None
    assert "more than one car" in capsys.readouterr().out


# ── Helpers: the fallback when the car has no location ──────────────────────

def test_sidecar_config_falls_back_to_seattle_only_without_home_coords(capsys):
    out = sl._sidecar_trip_config({"trips": 1})
    assert out["city"] == SEATTLE and out.get("cityLat") is None
    assert "fallback" in capsys.readouterr().out
    out = sl._sidecar_trip_config({"trips": 1}, home_coords=(45.49, -122.66))
    assert (out["cityLat"], out["cityLng"]) == (45.49, -122.66)
    assert not out.get("city")
    assert "fallback" not in capsys.readouterr().out


def test_sidecar_config_keeps_caller_coordinates():
    out = sl._sidecar_trip_config({"cityLat": 1.5, "cityLng": 2.5}, home_coords=(45.49, -122.66))
    assert (out["cityLat"], out["cityLng"]) == (1.5, 2.5)


def test_trip_task_args_fall_back_without_home_coords(capsys):
    args = ["python3", "x.py", "--city", SEATTLE]
    assert sl._trip_task_args_from_home(args, {}, None, one_car=True) == args
    assert "has no location" in capsys.readouterr().out
    assert sl._trip_task_args_from_home(args, {}, (45.49, -122.66), one_car=True) == (
        args + ["--city-lat", "45.49", "--city-lng", "-122.66"])
    # The caller's list is not changed.
    assert args == ["python3", "x.py", "--city", SEATTLE]


# ── Caller coordinates with no city (review c1 S2) ───────────────────────────

def test_trip_task_args_route_from_caller_coordinates():
    args = ["python3", "x.py", "--city", SEATTLE]
    cfg = {"city": "", "cityLat": 30.27, "cityLng": -97.74}
    assert sl._trip_task_args_from_home(args, cfg, (45.49, -122.66), one_car=True) == (
        args + ["--city-lat", "30.27", "--city-lng", "-97.74"])
    # Also for a multi-car run: the caller chose one place for every car.
    assert sl._trip_task_args_from_home(args, cfg, None, one_car=False) == (
        args + ["--city-lat", "30.27", "--city-lng", "-97.74"])


@pytest.mark.parametrize("lat,lng", [(30.27, None), (95.0, 10.0), (0, 0), ("x", 1)])
def test_trip_task_args_unusable_caller_coordinates_fall_back(capsys, lat, lng):
    args = ["python3", "x.py", "--city", SEATTLE]
    out = sl._trip_task_args_from_home(args, {"cityLat": lat, "cityLng": lng},
                                       (45.49, -122.66), one_car=True)
    assert out == args
    assert "not usable" in capsys.readouterr().out


def test_trip_task_with_caller_coordinates_routes_from_them(monkeypatch):
    ecs, _, _ = fs._wire(monkeypatch)
    assert sl._start(dict(NO_CITY, cityLat=30.27, cityLng=-97.74,
                          force_brake_failure=True))["statusCode"] == 200
    trip, ecu = fs._trip_and_ecu(ecs)
    assert hl._city(trip["command"]) == ("30.27", "-97.74")
    assert hl._city(ecu["command"]) == PDX      # the sidecar still idles at the car's location


# ── Coordinates reach argv in fixed-point form (security review c1 S1) ───────

@pytest.mark.parametrize("v,want", [(45.49, "45.49"), (-122.66, "-122.66"), (-0.00001, "-0.00001"),
                                    (1e-05, "0.00001"), (10.0, "10"), (0.0, "0"),
                                    (-179.999999, "-179.999999")])
def test_argv_coord_is_fixed_point(v, want):
    assert sl._argv_coord(v) == want


def test_a_tiny_negative_coordinate_parses_as_a_value_not_a_flag():
    """argparse takes `-1e-05` for an option and exits; the fixed-point form parses."""
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--city-lat", type=float)
    p.add_argument("--city-lng", type=float)
    with pytest.raises(SystemExit):
        p.parse_args(["--city-lat", "1.0", "--city-lng", str(-0.00001)])
    args = p.parse_args(["--city-lat", "1.0", "--city-lng", sl._argv_coord(-0.00001)])
    assert args.city_lng == -0.00001


def test_trip_task_with_a_tiny_negative_caller_coordinate(monkeypatch):
    ecs, _, _ = fs._wire(monkeypatch)
    assert sl._start(dict(NO_CITY, cityLat=1.5, cityLng=-0.00001,
                          force_brake_failure=True))["statusCode"] == 200
    trip, _ = fs._trip_and_ecu(ecs)
    assert hl._city(trip["command"]) == ("1.5", "-0.00001")


def _parses(cmd):
    """The command's --city-lat/--city-lng through a parser shaped like the simulator's."""
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--city-lat", type=float)
    p.add_argument("--city-lng", type=float)
    lat, lng = hl._city(cmd)
    got = p.parse_args(["--city-lat", lat, "--city-lng", lng])
    return got.city_lat, got.city_lng


@pytest.mark.parametrize("lat,lng,want", [
    (Decimal("51.4769"), Decimal("-0.00001"), ("51.4769", "-0.00001")),
    (Decimal("-0.00001"), Decimal("32.58"), ("-0.00001", "32.58")),
])
def test_a_tiny_negative_home_location_reaches_both_fresh_commands_as_values(monkeypatch, lat, lng, want):
    """Review c2 W1: the car's own location (DynamoDB) takes the fixed-point form on the
    trip task's argv and on the new sidecar's argv, so a fleet location just west of the
    prime meridian doesn't make either container exit at argparse."""
    ecs, _, _, _ = hl._wire(monkeypatch, vehicle=hl._vehicle(), locations={
        (hl.FLEET, hl.LOCATION): {"latitude": lat, "longitude": lng},
    })
    monkeypatch.setattr(sl, "_resolve_assigned_driver", lambda vehicle_id: None)
    monkeypatch.setattr(sl, "_suspend_uds_campaigns_for_sim", lambda sim_id: None)
    assert sl._start(dict(NO_CITY, force_brake_failure=True))["statusCode"] == 200
    trip, ecu = fs._trip_and_ecu(ecs)
    assert hl._city(trip["command"]) == want == hl._city(ecu["command"])
    assert _parses(trip["command"]) == (float(lat), float(lng)) == _parses(ecu["command"])


def test_the_sidecar_override_formats_its_idle_coordinates_fixed_point():
    """The shared builder (used by _start and _agent_start) for every fresh agent."""
    _, ecu = sl._build_fwe_container_overrides("V", "VIN", "vcan1", idle_coords=(-0.00001, 32.58))
    assert hl._city(ecu["command"]) == ("-0.00001", "32.58")
    assert _parses(ecu["command"]) == (-0.00001, 32.58)
