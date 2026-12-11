"""A started FWE agent idles at the car's own location, never at the sidecar's New York default.

issues/2026-11-04-hand-started-agent-idles-in-new-york

`_agent_start` passed `--city-lat/--city-lng` to the vehicle-ecu sidecar only when the
request carried `cityLat`/`cityLng`. The Start agent button, the CS portal, the 08:00Z host
refresh and the cert-rotation script never do, so those cars idled at the sidecar's argparse
default, 40.7128, -74.0060. Now, when the request has no usable pair, the start reads the
location its vehicle row names (`fleetId` + `locationId` in `cms-{stage}-storage-fleet-locations`,
the table the live-tier planner starts drives from) and refuses the start, before stopping
any running agent, when there is none.

Run from services/simulation/lambda:
    ../../../.venv/bin/python -m pytest -q test_agent_start_home_location.py
"""
from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

import test_cert_delivery as tcd

sl = tcd.sl

VIN = "VINTEST0001"
# Not a real id: the vehicleId = VIN migration retires MRDN0000000000014 and friends.
VEHICLE_ID = "VEH-TEST-LOC-001"
FLEET = "demo-city-public"
LOCATION = "loc-city-pdx-south"
RUNNING = "arn:aws:ecs:us-west-2:111:task/cl/agent-running"
PORTLAND = {"latitude": Decimal("45.49"), "longitude": Decimal("-122.66")}
NEW_YORK = ("40.7128", "-74.006")


class _Table:
    """A DynamoDB Table with boto3's keyword-only get_item and an exact key schema."""

    def __init__(self, key_names, items=None, error=None):
        self.key_names = tuple(key_names)
        self.items = dict(items or {})
        self.error = error
        self.calls = []

    def get_item(self, *, Key, **kwargs):
        assert set(Key) == set(self.key_names), f"key {sorted(Key)} != {sorted(self.key_names)}"
        self.calls.append(dict(Key))
        if self.error is not None:
            raise self.error
        item = self.items.get(tuple(Key[k] for k in self.key_names))
        return {"Item": dict(item)} if item is not None else {}


def _vehicle(**overrides):
    # lastLatitude/lastLongitude are a valid position somewhere else (Seattle): the start
    # must use the assigned location, never these (review cycle 1 W1).
    row = {"vehicleId": VEHICLE_ID, "vin": VIN, "fleetId": FLEET, "locationId": LOCATION,
           "fuelType": "electric", "lastLatitude": Decimal("47.61"),
           "lastLongitude": Decimal("-122.33")}
    row.update(overrides)
    return {k: v for k, v in row.items() if v is not None}


def _wire(monkeypatch, *, vehicle=None, locations=None, vehicles_error=None,
          locations_error=None, running=RUNNING):
    """_agent_start with a running agent for the VIN, and the given vehicle and location rows.

    Returns (ecs mock, vehicles table, locations table).
    """
    ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, ecs, tcd._MIGRATED_ROW)
    cert_table = MagicMock()
    cert_table.get_item.return_value = {"Item": tcd._MIGRATED_ROW}
    vehicles = _Table(("vehicleId",), {(VEHICLE_ID,): vehicle} if vehicle is not None else {},
                      error=vehicles_error)
    loc_items = {(FLEET, LOCATION): PORTLAND} if locations is None else locations
    locs = _Table(("fleetId", "locationId"), loc_items, error=locations_error)

    def _table(name):
        if name == f"cms-{sl.STAGE}-storage-vehicle-certificates":
            return cert_table
        if name == f"cms-{sl.STAGE}-storage-vehicles":
            return vehicles
        if name == f"cms-{sl.STAGE}-storage-fleet-locations":
            return locs
        return MagicMock(**{"get_item.return_value": {}})

    monkeypatch.setattr(sl.ddb, "Table", _table)
    monkeypatch.setattr(sl, "SIM_TABLE", MagicMock())
    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin: running)
    return ecs, vehicles, locs


def _sidecar_command(ecs) -> list[str]:
    overrides = ecs.run_task.call_args.kwargs["overrides"]["containerOverrides"]
    ecu = [o for o in overrides if o.get("name") == "vehicle-ecu"]
    assert len(ecu) == 1, overrides
    return ecu[0]["command"]


def _city(cmd: list[str]) -> tuple[str, str] | None:
    """The single --city-lat/--city-lng pair on the command, or None if neither is there."""
    lats = [i for i, a in enumerate(cmd) if a == "--city-lat"]
    lngs = [i for i, a in enumerate(cmd) if a == "--city-lng"]
    if not lats and not lngs:
        return None
    assert len(lats) == 1 and len(lngs) == 1, cmd
    return cmd[lats[0] + 1], cmd[lngs[0] + 1]


def _start(config=None, **kw):
    return sl._agent_start({"vin": VIN, "vehicleId": VEHICLE_ID, **(config or {})}, **kw)


# ── No coordinates passed: the car's own location ────────────────────────────

def test_no_coordinates_start_the_sidecar_at_the_vehicles_location(monkeypatch):
    ecs, vehicles, locs = _wire(monkeypatch, vehicle=_vehicle())
    resp = _start(started_by=sl.START_AGENT_STARTED_BY)
    assert resp["statusCode"] == 200, resp
    cmd = _sidecar_command(ecs)
    assert _city(cmd) == ("45.49", "-122.66")
    assert locs.calls == [{"fleetId": FLEET, "locationId": LOCATION}]
    # One vehicle-row read serves both the location and the sidecar's fuelType.
    assert vehicles.calls == [{"vehicleId": VEHICLE_ID}]
    vc = json.loads(cmd[cmd.index("--vehicle-config") + 1])
    assert [v.get("fuelType") for v in vc] == ["electric"], vc


def test_the_location_is_the_one_in_the_vehicles_own_fleet(monkeypatch):
    """Location ids repeat across fleets; the row's fleetId picks which one."""
    ecs, _, _ = _wire(monkeypatch, vehicle=_vehicle(), locations={
        ("demo-other-fleet", LOCATION): {"latitude": Decimal("30.27"), "longitude": Decimal("-97.74")},
        (FLEET, LOCATION): PORTLAND,
    })
    assert _start()["statusCode"] == 200
    assert _city(_sidecar_command(ecs)) == ("45.49", "-122.66")


def test_the_sidecar_never_gets_the_new_york_default_when_a_location_exists(monkeypatch):
    ecs, _, _ = _wire(monkeypatch, vehicle=_vehicle())
    assert _start()["statusCode"] == 200
    assert _city(_sidecar_command(ecs)) not in (None, NEW_YORK)


def test_the_host_refresh_path_gets_the_location_too(monkeypatch):
    """fwe_host_refresh relaunches with {vin, vehicleId} and the marker, nothing else."""
    import fwe_host_refresh as fhr
    ecs, _, _ = _wire(monkeypatch, vehicle=_vehicle(), running=None)
    monkeypatch.setattr(fhr, "sl", sl)
    monkeypatch.setattr(fhr, "_wait_for_task_visible", lambda vin: True)
    results = fhr._restart([{"vin": VIN, "vehicleId": VEHICLE_ID,
                             "started_by": sl.START_AGENT_STARTED_BY}])
    assert [r["status"] for r in results] == [200], results
    assert _city(_sidecar_command(ecs)) == ("45.49", "-122.66")


def test_a_live_tier_agent_item_without_coordinates_gets_the_vehicles_location(monkeypatch):
    """Agent-only plan items (FWE_LIVE_DRIVES_ENABLED = False) carry no cityLat/cityLng;
    the dispatcher's GetItem grant on fleet-locations exists for this path (review S3)."""
    import live_tier_handlers as lth
    ecs, _, locs = _wire(monkeypatch, vehicle=_vehicle(), running=None)
    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin, strict=False: None)
    out = lth.LiveTierStarter().ensure_agent(
        {"vin": VIN, "vehicleId": VEHICLE_ID, "planDate": "2026-11-05", "sk": f"{VEHICLE_ID}#000"})
    assert out["ok"] is True, out
    assert _city(_sidecar_command(ecs)) == ("45.49", "-122.66")
    assert locs.calls == [{"fleetId": FLEET, "locationId": LOCATION}]


def test_a_live_tier_start_with_an_unreadable_location_is_retried_not_failed(monkeypatch):
    """The dispatcher releases a retryable refusal for its next tick (review S2)."""
    import live_tier_handlers as lth
    err = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "GetItem")
    ecs, _, _ = _wire(monkeypatch, vehicle=_vehicle(), locations_error=err, running=None)
    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin, strict=False: None)
    out = lth.LiveTierStarter().ensure_agent(
        {"vin": VIN, "vehicleId": VEHICLE_ID, "planDate": "2026-11-05", "sk": f"{VEHICLE_ID}#000"})
    assert out == {"ok": False, "retryable": True, "reason": out["reason"]}, out
    ecs.run_task.assert_not_called()


def test_a_live_tier_start_whose_location_read_is_denied_fails_not_retries(monkeypatch):
    """A missing grant never clears; the item fails (lt-failed pages) rather than being
    deferred every tick for the whole day (review cycle 2)."""
    import live_tier_handlers as lth
    err = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetItem")
    ecs, _, _ = _wire(monkeypatch, vehicle=_vehicle(), locations_error=err, running=None)
    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin, strict=False: None)
    out = lth.LiveTierStarter().ensure_agent(
        {"vin": VIN, "vehicleId": VEHICLE_ID, "planDate": "2026-11-05", "sk": f"{VEHICLE_ID}#000"})
    assert out == {"ok": False, "retryable": False, "reason": out["reason"]}, out
    ecs.run_task.assert_not_called()


# ── Coordinates passed: they win ─────────────────────────────────────────────

def test_passed_coordinates_win_and_the_location_is_not_read(monkeypatch):
    ecs, _, locs = _wire(monkeypatch, vehicle=_vehicle())
    resp = _start({"cityLat": 30.27, "cityLng": -97.74},
                  live_tier={"plan_item": f"2026-11-05#{VEHICLE_ID}#900", "extra_args": []})
    assert resp["statusCode"] == 200, resp
    assert _city(_sidecar_command(ecs)) == ("30.27", "-97.74")
    assert locs.calls == []


def test_passed_coordinates_start_even_when_the_vehicle_row_cannot_be_read(monkeypatch):
    """The live tier's starts must not depend on the new read; fuelType stays optional."""
    err = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException",
                                 "Message": "slow down"}}, "GetItem")
    ecs, _, locs = _wire(monkeypatch, vehicle=_vehicle(), vehicles_error=err)
    assert _start({"cityLat": "30.27", "cityLng": "-97.74"})["statusCode"] == 200
    assert _city(_sidecar_command(ecs)) == ("30.27", "-97.74")
    assert locs.calls == []


@pytest.mark.parametrize("coords", [
    {"cityLat": 30.27},
    {"cityLng": -97.74},
    {"cityLat": None, "cityLng": None},
    {"cityLat": "nan", "cityLng": -97.74},
    {"cityLat": 30.27, "cityLng": "inf"},
    {"cityLat": "abc", "cityLng": -97.74},
    {"cityLat": 95.0, "cityLng": -97.74},
    {"cityLat": 30.27, "cityLng": -197.74},
    {"cityLat": True, "cityLng": True},
    {"cityLat": 0, "cityLng": 0},
    {"cityLat": [30.27], "cityLng": -97.74},
], ids=["lat-only", "lng-only", "nulls", "nan", "inf", "text", "lat-range", "lng-range",
        "bools", "zero-zero", "list"])
def test_an_unusable_pair_counts_as_none_and_the_location_is_used(monkeypatch, coords):
    ecs, _, _ = _wire(monkeypatch, vehicle=_vehicle())
    assert _start(coords)["statusCode"] == 200
    assert _city(_sidecar_command(ecs)) == ("45.49", "-122.66")


# ── No location: refuse, and leave the running agent alone ───────────────────

@pytest.mark.parametrize("vehicle,locations,why", [
    (None, None, "no vehicle row"),
    (_vehicle(locationId=None), None, "no locationId (lastLatitude set)"),
    (_vehicle(fleetId=None), None, "no fleetId (lastLatitude set)"),
    (_vehicle(locationId=""), None, "empty locationId"),
    (_vehicle(locationId=7), None, "non-string locationId"),
    (_vehicle(), {}, "location row missing"),
    (_vehicle(), {(FLEET, LOCATION): {"longitude": Decimal("-122.66")}}, "no latitude"),
    (_vehicle(), {(FLEET, LOCATION): {"latitude": Decimal("45.49")}}, "no longitude"),
    (_vehicle(), {(FLEET, LOCATION): {"latitude": Decimal("0"), "longitude": Decimal("0")}},
     "zero-zero"),
    (_vehicle(), {(FLEET, LOCATION): {"latitude": Decimal("145.49"), "longitude": Decimal("-122.66")}},
     "out of range"),
    (_vehicle(), {(FLEET, LOCATION): {"latitude": "north", "longitude": Decimal("-122.66")}},
     "not a number"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_no_location_refuses_before_the_running_agent_is_stopped(monkeypatch, vehicle, locations, why):
    ecs, _, _ = _wire(monkeypatch, vehicle=vehicle, locations=locations)
    resp = _start(started_by=sl.START_AGENT_STARTED_BY)
    body = json.loads(resp["body"])
    assert resp["statusCode"] == 409, (why, resp)
    assert body["reason"] == "vehicle_location_unknown", body
    assert VEHICLE_ID in body["error"] and "cityLat" in body["error"], body["error"]
    ecs.stop_task.assert_not_called()
    ecs.run_task.assert_not_called()


def _client_error(code, message="arn:aws:sts::111:assumed-role/r is not authorized"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "GetItem")


@pytest.mark.parametrize("error,status,retryable", [
    (_client_error("AccessDeniedException"), 500, False),
    (_client_error("ResourceNotFoundException"), 500, False),
    (_client_error("ThrottlingException"), 503, True),
    (_client_error("ProvisionedThroughputExceededException"), 503, True),
    (_client_error("InternalServerError"), 503, True),
    (ConnectionError("endpoint unreachable arn:aws:x"), 503, True),
], ids=["access-denied", "not-found", "throttled", "throughput", "5xx", "no-connection"])
@pytest.mark.parametrize("which", ["location", "vehicle"])
def test_an_unreadable_location_refuses_without_leaking_the_error(monkeypatch, which, error,
                                                                 status, retryable):
    """Transient read errors are retryable (the dispatcher retries next tick); permanent
    ones (a missing grant, a missing table) are not, so the item fails and `lt-failed`
    pages instead of the start being deferred every tick (review cycle 2)."""
    errors = {"locations_error": error} if which == "location" else {"vehicles_error": error}
    ecs, _, locs = _wire(monkeypatch, vehicle=_vehicle(), **errors)
    resp = _start()
    body = json.loads(resp["body"])
    assert resp["statusCode"] == status, resp
    assert body["reason"] == "vehicle_location_unreadable", body
    assert body.get("retryable", False) is retryable, body
    assert "arn:" not in resp["body"] and "assumed-role" not in resp["body"]
    if which == "vehicle":
        assert locs.calls == []
    ecs.stop_task.assert_not_called()
    ecs.run_task.assert_not_called()


def test_an_accepted_start_still_stops_the_old_agent_then_runs_the_new_one(monkeypatch):
    ecs, _, _ = _wire(monkeypatch, vehicle=_vehicle())
    assert _start()["statusCode"] == 200
    names = [c[0] for c in ecs.mock_calls if c[0] in ("stop_task", "run_task")]
    assert names == ["stop_task", "run_task"], names
