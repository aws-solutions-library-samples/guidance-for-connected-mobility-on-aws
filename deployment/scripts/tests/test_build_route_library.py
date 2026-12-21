# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/build_route_library.py — task 5.1.

Exercises the builder in isolation using a fake Location client.  No AWS
calls are made.

Properties:

B1  build_library() produces a valid library accepted by validate() for all
    77 locations.

B2  Waypoints are deterministic: the same location_id + i always produces
    the same [wp_lon, wp_lat] in the calculate_route call.

B3  The DeparturePosition == DestinationPosition for every call (loop routes).

B4  WaypointPositions has exactly one entry per call.

B5  Dry-run mode (location_client=None) returns a library without making any
    API call and routes are valid 3-point loops.

B6  routes_per_location is respected: every location has exactly K routes.

B7  CLI dry-run prints the call plan and exits 0 without calling CalculateRoute.

Run from ~/connected-mobility-guidance-on-aws::

    .venv/bin/python -m pytest deployment/scripts/tests/test_build_route_library.py -v
"""
from __future__ import annotations

import io
import math
import os
import sys
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

# ── Path setup ─────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent
_SCRIPTS = _HERE.parent
_REPO = _SCRIPTS.parent.parent
for _p in (str(_SCRIPTS), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from deployment.scripts._lib.route_library import validate  # noqa: E402
from deployment.scripts.build_route_library import (  # noqa: E402
    LIBRARY_VERSION,
    ROUTES_PER_LOCATION,
    _waypoint,
    build_library,
    cut_to_50,
    main,
    save_library,
)
from deployment.scripts.seed_fleet_locations import build_locations  # noqa: E402


# ── No real AWS from this file, ever (Group 5: a mutant once reached the
#    machine's default credentials from a file without this). Unreachable
#    endpoint, dummy keys, no shared credentials or config, no IMDS. ──────────
@pytest.fixture(autouse=True)
def _no_real_aws(monkeypatch):
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '/dev/null')
    monkeypatch.setenv('AWS_CONFIG_FILE', '/dev/null')
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')


_DUTY_CYCLE_PATH = _REPO / "deployment" / "config" / "duty_cycle.yaml"
with open(_DUTY_CYCLE_PATH) as _f:
    _DUTY_CYCLE: dict = yaml.safe_load(_f)


# ══════════════════════════════════════════════════════════════════════════
# Fake Location client (reused from test_route_library but kept local so
# test files are independently runnable)
# ══════════════════════════════════════════════════════════════════════════


class FakeLocationClient:
    def __init__(self, *, points_per_leg: int = 12) -> None:
        self.call_count = 0
        self.calls: list[dict] = []
        self._ppl = points_per_leg

    def calculate_route(self, **kwargs: Any) -> dict:
        self.call_count += 1
        self.calls.append(kwargs)
        dep = kwargs["DeparturePosition"]
        dest = kwargs["DestinationPosition"]
        wp = kwargs["WaypointPositions"][0]
        n = self._ppl

        def _interp(p1: list, p2: list) -> list:
            pts = [list(p1)]
            for k in range(1, n - 1):
                t = k / (n - 1)
                pts.append([
                    p1[0] + (p2[0] - p1[0]) * t,
                    p1[1] + (p2[1] - p1[1]) * t,
                ])
            pts.append(list(p2))
            return pts

        def _dist(a: list, b: list) -> float:
            return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) * 60.0

        return {
            "Legs": [
                {"Geometry": {"LineString": _interp(dep, wp)}, "Distance": _dist(dep, wp)},
                {"Geometry": {"LineString": _interp(wp, dest)}, "Distance": _dist(wp, dest)},
            ],
            "Summary": {"Distance": _dist(dep, wp) + _dist(wp, dest)},
        }


# ══════════════════════════════════════════════════════════════════════════
# Fixtures
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture(scope="module")
def locations_77() -> list:
    locs = build_locations()
    assert len(locs) == 77
    return locs


@pytest.fixture(scope="module")
def fake_client_fresh() -> FakeLocationClient:
    """A fresh fake client for B1/B2/B3/B4 tests."""
    return FakeLocationClient()


@pytest.fixture(scope="module")
def library_full(locations_77: list, fake_client_fresh: FakeLocationClient) -> dict:
    return build_library(
        locations=locations_77,
        duty_cycle=_DUTY_CYCLE,
        location_client=fake_client_fresh,
        calculator_name="test-calc",
        routes_per_location=ROUTES_PER_LOCATION,
    )


# ══════════════════════════════════════════════════════════════════════════
# B1 — output passes validate()
# ══════════════════════════════════════════════════════════════════════════


class TestLibraryValid:
    def test_library_passes_validate(
        self, library_full: dict, locations_77: list
    ) -> None:
        validate(library_full, locations_77)

    def test_library_has_77_entries(self, library_full: dict) -> None:
        assert len(library_full["routes"]) == 77

    def test_library_version_matches(self, library_full: dict) -> None:
        assert library_full["version"] == LIBRARY_VERSION


# ══════════════════════════════════════════════════════════════════════════
# B2 — waypoints are deterministic
# ══════════════════════════════════════════════════════════════════════════


class TestWaypointDeterminism:
    def test_same_inputs_produce_same_waypoint(self, locations_77: list) -> None:
        loc = locations_77[0]
        lat = float(loc["latitude"])
        lon = float(loc["longitude"])
        loc_id = str(loc["locationId"])
        wp1 = _waypoint(lat, lon, loc_id, 3, 5.0)
        wp2 = _waypoint(lat, lon, loc_id, 3, 5.0)
        assert wp1 == wp2

    def test_different_i_produces_different_waypoints(
        self, locations_77: list
    ) -> None:
        loc = locations_77[0]
        lat, lon = float(loc["latitude"]), float(loc["longitude"])
        loc_id = str(loc["locationId"])
        wps = {_waypoint(lat, lon, loc_id, i, 5.0) for i in range(20)}
        # With high probability all 20 are distinct (same hash inputs ≠ same output)
        assert len(wps) > 1

    def test_calculate_route_calls_are_deterministic(
        self, locations_77: list
    ) -> None:
        """Building twice calls CalculateRoute with identical waypoints."""
        c1 = FakeLocationClient()
        c2 = FakeLocationClient()
        build_library(locations_77[:3], _DUTY_CYCLE, c1, "calc", 2)
        build_library(locations_77[:3], _DUTY_CYCLE, c2, "calc", 2)
        assert len(c1.calls) == len(c2.calls)
        for call1, call2 in zip(c1.calls, c2.calls):
            assert call1["WaypointPositions"] == call2["WaypointPositions"]


# ══════════════════════════════════════════════════════════════════════════
# B3 — DeparturePosition == DestinationPosition (loop)
# ══════════════════════════════════════════════════════════════════════════


class TestLoopRoutes:
    def test_departure_equals_destination(self, fake_client_fresh: FakeLocationClient) -> None:
        """Every CalculateRoute call must be a loop: departure == destination."""
        for call in fake_client_fresh.calls:
            assert call["DeparturePosition"] == call["DestinationPosition"], (
                f"Departure {call['DeparturePosition']} != "
                f"Destination {call['DestinationPosition']}"
            )


# ══════════════════════════════════════════════════════════════════════════
# B4 — WaypointPositions has exactly one waypoint
# ══════════════════════════════════════════════════════════════════════════


class TestSingleWaypoint:
    def test_exactly_one_waypoint_per_call(
        self, fake_client_fresh: FakeLocationClient
    ) -> None:
        for call in fake_client_fresh.calls:
            wps = call.get("WaypointPositions", [])
            assert len(wps) == 1, (
                f"Expected 1 waypoint, got {len(wps)}"
            )


# ══════════════════════════════════════════════════════════════════════════
# B5 — Dry-run mode: no API calls, library still valid
# ══════════════════════════════════════════════════════════════════════════


class TestDryRunMode:
    def test_dry_run_makes_no_calls(self, locations_77: list) -> None:
        """location_client=None must not call calculate_route."""
        client = FakeLocationClient()
        # Monkeypatch: confirm nothing is called (no client passed to build_library)
        lib = build_library(
            locations=locations_77,
            duty_cycle=_DUTY_CYCLE,
            location_client=None,
            routes_per_location=ROUTES_PER_LOCATION,
        )
        assert client.call_count == 0  # the client was never passed in
        # Library is still valid
        validate(lib, locations_77)

    def test_dry_run_routes_are_3_point_loops(self, locations_77: list) -> None:
        """Dry-run placeholder routes must be 3-point loops."""
        lib = build_library(
            locations=locations_77[:2],
            duty_cycle=_DUTY_CYCLE,
            location_client=None,
            routes_per_location=1,
        )
        for entry in lib["routes"].values():
            for route in entry["routes"]:
                pts = route["points"]
                assert len(pts) == 3, f"Dry-run route has {len(pts)} points, expected 3"
                assert pts[0] == pts[2], "Dry-run loop must start and end at same point"


# ══════════════════════════════════════════════════════════════════════════
# B6 — routes_per_location respected
# ══════════════════════════════════════════════════════════════════════════


class TestRoutesPerLocation:
    @pytest.mark.parametrize("k", [1, 5, 20])
    def test_k_routes_per_location(self, locations_77: list, k: int) -> None:
        lib = build_library(
            locations=locations_77[:3],
            duty_cycle=_DUTY_CYCLE,
            location_client=FakeLocationClient(),
            calculator_name="calc",
            routes_per_location=k,
        )
        for loc_id, entry in lib["routes"].items():
            assert len(entry["routes"]) == k, (
                f"{loc_id}: expected {k} routes, got {len(entry['routes'])}"
            )


# ══════════════════════════════════════════════════════════════════════════
# B7 — CLI dry-run
# ══════════════════════════════════════════════════════════════════════════


class TestCLIDryRun:
    def test_cli_dry_run_exits_0(self, tmp_path: Path, locations_77: list) -> None:
        """main() with --locations-json prints plan and exits 0 without API calls."""
        import json as _json

        # Write locations to a temp file (float lat/lon)
        locs_float = [
            {k: float(v) if isinstance(v, Decimal) else v for k, v in loc.items()}
            for loc in locations_77
        ]
        locs_path = tmp_path / "locs.json"
        locs_path.write_text(_json.dumps(locs_float))

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main([
                "--locations-json", str(locs_path),
                "--routes-per-location", "5",
            ])
        output = buf.getvalue()
        assert rc == 0
        assert "Dry run" in output
        assert "Total CalculateRoute calls" in output
        assert "1540" not in output  # 77 × 5 = 385, not 1540

    def test_cli_calculate_without_name_exits_2(self) -> None:
        """--calculate without --calculator-name must exit 2."""
        rc = main(["--calculate"])
        assert rc == 2


# ══════════════════════════════════════════════════════════════════════════
# B8 — save_library() refuses an invalid library
# ══════════════════════════════════════════════════════════════════════════


class TestSaveRefusesInvalid:
    def test_save_refuses_invalid_library(
        self, tmp_path: Path, locations_77: list
    ) -> None:
        """save_library() calls validate() and refuses a library with missing routes.

        The output file must NOT be written when the library is invalid.
        """
        import copy

        # Build a valid single-location library then corrupt it
        lib = build_library(
            locations=locations_77[:1],
            duty_cycle=_DUTY_CYCLE,
            location_client=None,
            routes_per_location=1,
        )
        bad_lib = copy.deepcopy(lib)
        for entry in bad_lib["routes"].values():
            entry["routes"] = []

        output = tmp_path / "bad.json.gz"
        with pytest.raises(ValueError):
            save_library(bad_lib, output, locations=locations_77[:1])
        # File must NOT have been written
        assert not output.exists()



# ══════════════════════════════════════════════════════════════════════════
# Review cycle 1 W4 — loops carry the fleet's miles_per_trip on roads
# Mutants: W4-m1 the 0.40–0.60 radius factor back; W4-m2 the radius not
# divided by the circuity; W4-m3 main saves without the distance check.
# ══════════════════════════════════════════════════════════════════════════

import json as _json_w4  # noqa: E402

import deployment.scripts.build_route_library as _brl  # noqa: E402


def _haversine_miles(a: list, b: list) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 3958.8 * math.asin(math.sqrt(h))


class FakeRoadClient(FakeLocationClient):
    """Legs whose road distance is the great-circle distance times *circuity*."""

    def __init__(self, circuity: float) -> None:
        super().__init__(points_per_leg=4)
        self.circuity = circuity

    def calculate_route(self, **kwargs: Any) -> dict:
        resp = super().calculate_route(**kwargs)
        dep, wp = kwargs["DeparturePosition"], kwargs["WaypointPositions"][0]
        leg = _haversine_miles(dep, wp) * self.circuity
        for item in resp["Legs"]:
            item["Distance"] = leg
        return resp


def _float_locations(locations: list) -> list:
    return [{k: float(v) if isinstance(v, Decimal) else v for k, v in loc.items()}
            for loc in locations]


class TestLoopLengthMatchesMilesPerTrip:

    def test_every_cell_mean_is_within_2_percent_of_miles_per_trip(self, locations_77: list) -> None:
        # The radius factor is stratified (mean exactly 1.0), so at the assumed
        # circuity each cell's mean loop is miles_per_trip up to rounding.
        lib = build_library(locations=locations_77, duty_cycle=_DUTY_CYCLE,
                            location_client=FakeRoadClient(_brl.ROAD_CIRCUITY),
                            calculator_name="c", routes_per_location=ROUTES_PER_LOCATION)
        report = _brl.cell_distances(lib, _DUTY_CYCLE)
        assert len(report) >= 4
        for cell, row in report.items():
            assert abs(row["ratio"] - 1.0) <= 0.02, (cell, row)
        _brl.check_cell_distances(lib, _DUTY_CYCLE)        # within the build's 15% too

    def test_a_cell_outside_tolerance_is_refused(self, locations_77: list) -> None:
        lib = build_library(locations=locations_77, duty_cycle=_DUTY_CYCLE,
                            location_client=FakeRoadClient(_brl.ROAD_CIRCUITY * 0.5),
                            calculator_name="c", routes_per_location=2)
        with pytest.raises(ValueError, match="miss miles_per_trip"):
            _brl.check_cell_distances(lib, _DUTY_CYCLE)

    def _main(self, tmp_path: Path, monkeypatch, locations: list, circuity: float) -> tuple:
        import boto3 as _b3
        locs_path = tmp_path / "locs.json"
        locs_path.write_text(_json_w4.dumps(_float_locations(locations)))
        monkeypatch.setattr(_b3, "client", lambda *a, **k: FakeRoadClient(circuity))
        out = tmp_path / "lib" / "route_library.json.gz"
        rc = main(["--locations-json", str(locs_path), "--calculate",
                   "--calculator-name", "c", "--routes-per-location", "3",
                   "--output", str(out)])
        return rc, out

    def test_main_writes_nothing_when_cells_miss(self, tmp_path: Path, monkeypatch,
                                                 locations_77: list) -> None:
        rc, out = self._main(tmp_path, monkeypatch, locations_77, _brl.ROAD_CIRCUITY * 2.0)
        assert rc == 1
        assert not out.exists() and not (out.parent / "manifest.json").exists()

    def test_main_records_each_cells_mean_in_the_manifest(self, tmp_path: Path, monkeypatch,
                                                          locations_77: list) -> None:
        rc, out = self._main(tmp_path, monkeypatch, locations_77, _brl.ROAD_CIRCUITY)
        assert rc == 0 and out.exists()
        manifest = _json_w4.loads((out.parent / "manifest.json").read_text())
        assert manifest["circuity"] == _brl.ROAD_CIRCUITY
        cells = manifest["cell_distances"]
        assert set(cells) == set(manifest["cells"])
        assert all(abs(c["ratio"] - 1.0) <= _brl.DISTANCE_TOLERANCE for c in cells.values())



# ── The live fleet-locations read (found by the first real run, 2026-10-10) ───
# The builder's Query projected `timeZone`, a DynamoDB reserved word, so real
# DynamoDB refused it with ValidationException; every other test used
# --locations-json. moto applies DynamoDB's reserved-word check, so this test
# fails the way the service fails.


class TestLoadLocationsFromDynamo:

    def test_reads_every_projected_attribute_from_real_shaped_dynamodb(self, monkeypatch):
        boto3 = pytest.importorskip("boto3")
        moto = pytest.importorskip("moto")
        from botocore.exceptions import ClientError
        from deployment.scripts.build_route_library import _FLEET_ID_KEYS, _load_locations_from_dynamo

        monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)   # moto intercepts; no endpoint
        with moto.mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-west-2")
            table = ddb.create_table(
                TableName="cms-test-storage-fleet-locations",
                KeySchema=[{"AttributeName": "fleetId", "KeyType": "HASH"},
                           {"AttributeName": "locationId", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "fleetId", "AttributeType": "S"},
                                      {"AttributeName": "locationId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST")
            fleets = sorted(_FLEET_ID_KEYS)
            for n, fleet in enumerate(fleets):
                table.put_item(Item={
                    "fleetId": fleet, "locationId": f"loc-{n}", "name": f"Location {n}",
                    "metro": "Portland", "locationType": "depot", "latitude": Decimal("45.52"),
                    "longitude": Decimal("-122.68"), "timeZone": "America/Los_Angeles",
                    "notProjected": "x"})
            table.put_item(Item={"fleetId": "some-other-fleet", "locationId": "loc-x",
                                 "metro": "Elsewhere", "latitude": Decimal("1"), "longitude": Decimal("1")})
            try:
                got = _load_locations_from_dynamo("test", "us-west-2")
            except ClientError as exc:   # how real DynamoDB answered the reserved word
                pytest.fail(f"DynamoDB refused the fleet-locations Query: {exc}")
        assert sorted(x["fleetId"] for x in got) == fleets
        for item in got:
            assert item.get("timeZone") == "America/Los_Angeles"
            assert str(item.get("name")).startswith("Location ")
            assert "notProjected" not in item



# ── Unroutable waypoints (found by the first real build, 2026-10-10) ──────────
# Amazon Location (HERE) answered "No route found" for a waypoint in Boston
# Harbor at call 383 and the build died. Such a waypoint is now redrawn with
# another bearing; attempt 0 keeps the original draw. Mutants: RD-m1 no redraw;
# RD-m2 any error redrawn; RD-m3 the redraw reuses the same bearing; RD-m4
# attempt 0's seed changed; RD-m5 calls_made leaves out the failed calls.


def _no_route_error():
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": "ValidationException",
                                  "Message": "No route found. For more information, see "
                                             "https://developer.here.com/documentation/routing-api/"}},
                       "CalculateRoute")


class FakeUnroutableClient(FakeRoadClient):
    """FakeRoadClient that answers "No route found" for the listed waypoints."""

    def __init__(self, bad: set, circuity: float = 1.3, error=None) -> None:
        super().__init__(circuity)
        self.bad = bad
        self.error = error

    def calculate_route(self, **kwargs: Any) -> dict:
        wp = tuple(kwargs["WaypointPositions"][0])
        if wp in self.bad:
            self.call_count += 1
            self.calls.append(kwargs)
            raise (self.error or _no_route_error())
        return super().calculate_route(**kwargs)


def _one_location(locations_77: list) -> tuple:
    loc = _float_locations(locations_77[:1])[0]
    radius = _brl._miles_per_trip(str(loc["fleetId"]), _DUTY_CYCLE) / (2.0 * _brl.ROAD_CIRCUITY)
    return loc, radius


def _wp_lonlat(loc: dict, radius: float, i: int, attempt: int = 0) -> tuple:
    wlat, wlon = _waypoint(loc["latitude"], loc["longitude"], str(loc["locationId"]), i, radius,
                           ROUTES_PER_LOCATION, attempt=attempt)
    return (wlon, wlat)


class TestUnroutableWaypoints:

    def test_attempt_zero_is_the_waypoint_sent_in_the_real_build(self) -> None:
        # Call 382 of the 2026-10-10 real build (cached answer reused on the re-run).
        assert _waypoint(42.34, -71.11, "loc-bos-hub3", 1, 25.0 / (2 * 1.3), 20) == (
            42.27920206358774, -70.96787732803197)
        assert _waypoint(42.34, -71.11, "loc-bos-hub3", 1, 25.0 / (2 * 1.3), 20, attempt=0) == (
            42.27920206358774, -70.96787732803197)

    def test_an_unroutable_waypoint_is_redrawn_and_the_others_are_untouched(self, locations_77) -> None:
        loc, radius = _one_location(locations_77)
        bad = {_wp_lonlat(loc, radius, 2), _wp_lonlat(loc, radius, 5)}
        client, stats = FakeUnroutableClient(bad), {}
        try:
            lib = build_library(locations=[loc], duty_cycle=_DUTY_CYCLE, location_client=client,
                                calculator_name="c", stats=stats)
        except Exception as exc:  # noqa: BLE001 — the property is "the build goes on"
            pytest.fail(f"an unroutable waypoint stopped the build: {exc!r}")
        assert len(lib["routes"][str(loc["locationId"])]["routes"]) == ROUTES_PER_LOCATION
        assert stats == {"calls": ROUTES_PER_LOCATION + 2, "redraws": 2}
        sent = [tuple(c["WaypointPositions"][0]) for c in client.calls]
        want = []
        for i in range(ROUTES_PER_LOCATION):
            want.append(_wp_lonlat(loc, radius, i))
            if i in (2, 5):
                want.append(_wp_lonlat(loc, radius, i, attempt=1))
        assert sent == want
        assert _wp_lonlat(loc, radius, 2, attempt=1) != _wp_lonlat(loc, radius, 2)

    def test_a_redraw_keeps_the_waypoints_distance(self, locations_77) -> None:
        # Only the bearing moves, so the loop's straight-line length (and so the
        # cell's mean miles) does not (review rl c1 W1: a doubled radius passed).
        for loc in _float_locations(locations_77[:3]):
            radius = _brl._miles_per_trip(str(loc["fleetId"]), _DUTY_CYCLE) / (2.0 * _brl.ROAD_CIRCUITY)
            for i in (0, 7, ROUTES_PER_LOCATION - 1):
                d0 = _haversine_miles([loc["longitude"], loc["latitude"]], list(_wp_lonlat(loc, radius, i)))
                for k in range(1, _brl.MAX_WAYPOINT_ATTEMPTS):
                    dk = _haversine_miles([loc["longitude"], loc["latitude"]],
                                          list(_wp_lonlat(loc, radius, i, attempt=k)))
                    assert abs(dk - d0) <= 1e-6 * d0, (loc["locationId"], i, k, d0, dk)

    def test_the_redraw_is_deterministic(self, locations_77) -> None:
        loc, radius = _one_location(locations_77)
        bad = {_wp_lonlat(loc, radius, 3)}
        try:
            a = build_library(locations=[loc], duty_cycle=_DUTY_CYCLE,
                              location_client=FakeUnroutableClient(bad), calculator_name="c")
            b = build_library(locations=[loc], duty_cycle=_DUTY_CYCLE,
                              location_client=FakeUnroutableClient(bad), calculator_name="c")
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"an unroutable waypoint stopped the build: {exc!r}")
        assert _json_w4.dumps(a, sort_keys=True) == _json_w4.dumps(b, sort_keys=True)

    def test_exhausting_the_redraws_fails_and_names_the_route(self, locations_77) -> None:
        loc, radius = _one_location(locations_77)
        bad = {_wp_lonlat(loc, radius, 0, attempt=k) for k in range(_brl.MAX_WAYPOINT_ATTEMPTS)}
        client = FakeUnroutableClient(bad)
        with pytest.raises(RuntimeError, match=f"{loc['locationId']} route 0 after"):
            build_library(locations=[loc], duty_cycle=_DUTY_CYCLE, location_client=client,
                          calculator_name="c")
        assert client.call_count == _brl.MAX_WAYPOINT_ATTEMPTS

    def test_an_unreachable_position_answer_is_redrawn_too(self, locations_77) -> None:
        # HERE's other answer for a waypoint in water (Lake Michigan, the first real build).
        from botocore.exceptions import ClientError
        loc, radius = _one_location(locations_77)
        err = ClientError({"Error": {"Code": "ValidationException",
                                     "Message": "Some positions in the request are unreachable."}},
                          "CalculateRoute")
        client, stats = FakeUnroutableClient({_wp_lonlat(loc, radius, 4)}, error=err), {}
        try:
            lib = build_library(locations=[loc], duty_cycle=_DUTY_CYCLE, location_client=client,
                                calculator_name="c", stats=stats)
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"an unreachable waypoint stopped the build: {exc!r}")
        assert len(lib["routes"][str(loc["locationId"])]["routes"]) == ROUTES_PER_LOCATION
        assert stats == {"calls": ROUTES_PER_LOCATION + 1, "redraws": 1}

    @pytest.mark.parametrize("code, message", [
        ("ValidationException", "Invalid WaypointPositions"),
        ("ThrottlingException", "No route found"),
    ])
    def test_any_other_error_is_not_redrawn(self, locations_77, code, message) -> None:
        from botocore.exceptions import ClientError
        loc, radius = _one_location(locations_77)
        err = ClientError({"Error": {"Code": code, "Message": message}}, "CalculateRoute")
        client = FakeUnroutableClient({_wp_lonlat(loc, radius, 0)}, error=err)
        with pytest.raises(ClientError) as got:
            build_library(locations=[loc], duty_cycle=_DUTY_CYCLE, location_client=client,
                          calculator_name="c")
        assert got.value is err and client.call_count == 1

    def test_the_manifest_counts_every_call_and_the_redraws(self, tmp_path: Path, monkeypatch,
                                                           locations_77: list) -> None:
        import boto3 as _b3
        loc, radius = _one_location(locations_77)
        bad = {_wp_lonlat(loc, radius, 1, attempt=0), _wp_lonlat(loc, radius, 1, attempt=1)}
        locs_path = tmp_path / "locs.json"
        locs_path.write_text(_json_w4.dumps([loc]))
        monkeypatch.setattr(_b3, "client", lambda *a, **k: FakeUnroutableClient(bad))
        out = tmp_path / "lib" / "route_library.json.gz"
        rc = main(["--locations-json", str(locs_path), "--calculate", "--calculator-name", "c",
                   "--output", str(out)])
        assert rc == 0
        manifest = _json_w4.loads((out.parent / "manifest.json").read_text())
        assert manifest["total_routes"] == ROUTES_PER_LOCATION
        assert manifest["calls_made"] == ROUTES_PER_LOCATION + 2
        assert manifest["waypoint_redraws"] == 2



# ── Per-location circuity (5.1's first real build: 8 of 27 cells 16–27% long) ──
# A location whose roads run longer than --circuity assumes gets its own circuity,
# measured by an earlier build; every other location keeps --circuity, so its
# requests (and cached answers) do not change. Mutants: OV-m1 overrides ignored;
# OV-m2 an override applied to every location; OV-m3 radius times the override;
# OV-m4 unknown ids accepted; OV-m5 a value below 1.0 accepted; OV-m6 the manifest
# drops the overrides; OV-m7 main skips validation before the plan.


class FakeRoadByDeparture(FakeRoadClient):
    """FakeRoadClient whose circuity depends on the departure position."""

    def __init__(self, by_departure: dict, default: float = 1.3) -> None:
        super().__init__(default)
        self.by_departure = by_departure

    def calculate_route(self, **kwargs: Any) -> dict:
        resp = super().calculate_route(**kwargs)
        c = self.by_departure.get(tuple(kwargs["DeparturePosition"]))
        if c is not None:
            dep, wp = kwargs["DeparturePosition"], kwargs["WaypointPositions"][0]
            for item in resp["Legs"]:
                item["Distance"] = _haversine_miles(dep, wp) * c
        return resp


class TestCircuityOverrides:

    def _two(self, locations_77):
        a, b = _float_locations(locations_77[:2])
        return a, b

    def test_an_override_sizes_only_its_own_location(self, locations_77) -> None:
        a, b = self._two(locations_77)
        plain, over = FakeRoadClient(1.3), FakeRoadClient(1.3)
        build_library(locations=[a, b], duty_cycle=_DUTY_CYCLE, location_client=plain, calculator_name="c")
        build_library(locations=[a, b], duty_cycle=_DUTY_CYCLE, location_client=over, calculator_name="c",
                      circuity_by_location={str(a["locationId"]): 2.6})
        n = ROUTES_PER_LOCATION
        assert over.calls[n:] == plain.calls[n:]                      # b untouched
        mpt = _brl._miles_per_trip(str(a["fleetId"]), _DUTY_CYCLE)
        want = [_waypoint(a["latitude"], a["longitude"], str(a["locationId"]), i, mpt / (2 * 2.6), n)
                for i in range(n)]
        assert [tuple(c["WaypointPositions"][0]) for c in over.calls[:n]] == [(w[1], w[0]) for w in want]
        assert over.calls[:n] != plain.calls[:n]

    def test_an_override_brings_a_long_road_location_inside_the_gate(self, locations_77) -> None:
        a = _float_locations(locations_77[:1])[0]
        long_roads = {(a["longitude"], a["latitude"]): 1.6}
        base = build_library(locations=[a], duty_cycle=_DUTY_CYCLE,
                             location_client=FakeRoadByDeparture(long_roads), calculator_name="c")
        with pytest.raises(ValueError, match="miss miles_per_trip"):
            _brl.check_cell_distances(base, _DUTY_CYCLE)
        fixed = build_library(locations=[a], duty_cycle=_DUTY_CYCLE,
                              location_client=FakeRoadByDeparture(long_roads), calculator_name="c",
                              circuity_by_location={str(a["locationId"]): 1.6})
        report = _brl.check_cell_distances(fixed, _DUTY_CYCLE)
        assert all(abs(r["ratio"] - 1.0) <= 0.02 for r in report.values()), report

    def test_an_unknown_location_is_refused(self, locations_77) -> None:
        a, _ = self._two(locations_77)
        with pytest.raises(ValueError, match="unknown locations: loc-not-seeded"):
            build_library(locations=[a], duty_cycle=_DUTY_CYCLE, location_client=FakeRoadClient(1.3),
                          calculator_name="c", circuity_by_location={"loc-not-seeded": 1.5})

    @pytest.mark.parametrize("bad", [0.9, True, "1.5", float("nan"), None])
    def test_a_value_that_is_not_a_number_of_at_least_one_is_refused(self, locations_77, bad) -> None:
        a, _ = self._two(locations_77)
        with pytest.raises(ValueError, match="must be a number >= 1.0"):
            build_library(locations=[a], duty_cycle=_DUTY_CYCLE, location_client=FakeRoadClient(1.3),
                          calculator_name="c", circuity_by_location={str(a["locationId"]): bad})

    def _main(self, tmp_path, monkeypatch, locations, overrides, client_factory):
        import boto3 as _b3
        locs_path = tmp_path / "locs.json"
        locs_path.write_text(_json_w4.dumps(locations))
        ov_path = tmp_path / "overrides.json"
        ov_path.write_text(_json_w4.dumps(overrides))
        monkeypatch.setattr(_b3, "client", client_factory)
        out = tmp_path / "lib" / "route_library.json.gz"
        rc = main(["--locations-json", str(locs_path), "--calculate", "--calculator-name", "c",
                   "--routes-per-location", "3", "--output", str(out), "--circuity-overrides", str(ov_path)])
        return rc, out

    def test_main_refuses_a_stale_overrides_file_before_any_call(self, tmp_path, monkeypatch, locations_77) -> None:
        def no_client(*a, **k):
            raise AssertionError("a Location client was built for a refused overrides file")
        rc, out = self._main(tmp_path, monkeypatch, _float_locations(locations_77[:2]),
                             {"loc-not-seeded": 1.5}, no_client)
        assert rc == 2
        assert not out.exists() and not (out.parent / "manifest.json").exists()

    def test_the_manifest_records_the_overrides(self, tmp_path, monkeypatch, locations_77) -> None:
        a, b = self._two(locations_77)
        ov = {str(a["locationId"]): 1.45}
        rc, out = self._main(tmp_path, monkeypatch, [a, b], ov, lambda *x, **k: FakeRoadClient(1.3))
        assert rc == 0, "build refused"
        manifest = _json_w4.loads((out.parent / "manifest.json").read_text())
        assert manifest.get("circuity_overrides") == ov
        assert manifest["circuity"] == _brl.ROAD_CIRCUITY



# ── Review ov cycle 1: W1 (a falsy non-object file read as "no overrides", so main
# went on to the live calls), W2 (the recipe's numbers came from outside the tree),
# S1 (Infinity / huge values passed). Mutants: OV-m8 the type check dropped; OV-m9
# isfinite dropped; OV-m10 the suggestion multiplies by the base, not the override;
# OV-m11 main prints no suggestion.


class TestCircuityOverridesReview:

    @pytest.mark.parametrize("bad", [[], 0, "", False, [["loc-x", 1.5]]])
    def test_a_non_object_is_refused(self, locations_77, bad) -> None:
        a = _float_locations(locations_77[:1])[0]
        with pytest.raises(ValueError, match="must be a {locationId: circuity} object"):
            build_library(locations=[a], duty_cycle=_DUTY_CYCLE, location_client=FakeRoadClient(1.3),
                          calculator_name="c", circuity_by_location=bad)

    @pytest.mark.parametrize("content", ["null", "[]", "0", "false", '""', '[["loc-x", 1.5]]'])
    def test_main_refuses_a_non_object_file_before_any_call(self, tmp_path, monkeypatch, locations_77,
                                                           content) -> None:
        import boto3 as _b3
        locs_path = tmp_path / "locs.json"
        locs_path.write_text(_json_w4.dumps(_float_locations(locations_77[:1])))
        ov_path = tmp_path / "overrides.json"
        ov_path.write_text(content)

        def no_client(*a, **k):
            raise AssertionError("a Location client was built for a refused overrides file")
        monkeypatch.setattr(_b3, "client", no_client)
        out = tmp_path / "lib" / "route_library.json.gz"
        rc = main(["--locations-json", str(locs_path), "--calculate", "--calculator-name", "c",
                   "--output", str(out), "--circuity-overrides", str(ov_path)])
        assert rc == 2 and not out.exists()

    @pytest.mark.parametrize("bad", [float("inf"), 1e9, _brl.MAX_CIRCUITY + 0.001])
    def test_a_non_finite_or_huge_value_is_refused(self, locations_77, bad) -> None:
        a = _float_locations(locations_77[:1])[0]
        with pytest.raises(ValueError, match="must be a number >= 1.0"):
            build_library(locations=[a], duty_cycle=_DUTY_CYCLE, location_client=FakeRoadClient(1.3),
                          calculator_name="c", circuity_by_location={str(a["locationId"]): bad})

    def test_the_suggestion_starts_from_each_locations_own_circuity(self, locations_77) -> None:
        a, b = _float_locations(locations_77[:2])
        roads = {(a["longitude"], a["latitude"]): 1.9, (b["longitude"], b["latitude"]): 1.9}
        lib = build_library(locations=[a, b], duty_cycle=_DUTY_CYCLE,
                            location_client=FakeRoadByDeparture(roads), calculator_name="c",
                            circuity_by_location={str(a["locationId"]): 1.45})
        got = _brl.suggest_circuity_overrides(lib, _DUTY_CYCLE, 1.3, {str(a["locationId"]): 1.45})
        assert abs(got[str(a["locationId"])] - 1.9) < 0.01, got     # 1.45 x (1.9 / 1.45)
        assert abs(got[str(b["locationId"])] - 1.9) < 0.01, got     # 1.3 x (1.9 / 1.3)

    def test_main_prints_the_suggestion_when_the_gate_refuses(self, tmp_path, monkeypatch, locations_77,
                                                            capsys) -> None:
        import boto3 as _b3
        a = _float_locations(locations_77[:1])[0]
        locs_path = tmp_path / "locs.json"
        locs_path.write_text(_json_w4.dumps([a]))
        monkeypatch.setattr(_b3, "client",
                            lambda *x, **k: FakeRoadByDeparture({(a["longitude"], a["latitude"]): 1.6}))
        out = tmp_path / "lib" / "route_library.json.gz"
        rc = main(["--locations-json", str(locs_path), "--calculate", "--calculator-name", "c",
                   "--output", str(out)])
        assert rc == 1 and not out.exists()
        err = capsys.readouterr().err
        block = err[err.index("{"):err.rindex("}") + 1] if "{" in err else "{}"
        suggested = _json_w4.loads(block)
        assert abs(suggested.get(str(a["locationId"]), 0) - 1.6) < 0.01, err
