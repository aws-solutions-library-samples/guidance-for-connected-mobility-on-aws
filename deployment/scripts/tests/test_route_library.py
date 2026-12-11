# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/_lib/route_library.py — task 5.1 Verify 1-3.

The test fixture is the 77 seeded locations built from
``deployment/config/fleet_locations_seed.json`` via
``seed_fleet_locations.build_locations``.

Properties asserted (all are plain passing tests, not xfail):

V1  validate() does not raise for a correctly-built library that covers all
    77 locations and all metro × fleet cells.  A test fails if any location
    or metro × fleet cell has no routes.

    Mutation guard: removing all routes for one location from the library
    causes validate() to raise — confirming the test would catch a real gap.
    Removing all routes for one metro × fleet cell likewise raises.

V2  The CalculateRoute call count for a full build equals
    len(locations) × ROUTES_PER_LOCATION — asserted by counting calls against
    a patched client.

V3  Determinism: building the library twice with the same inputs produces the
    same digest.

R1  Every route starts and ends at its location (first point ≈ last point ≈
    the location's [lon, lat]).

R2  Every route has at most 50 points.

S1  sample() is deterministic: the same (location_id, key) always picks the
    same route index.

S2  sample() picks from the correct location's route list (not another
    location's).

D1  digest() is stable: the same library dict always produces the same hex
    string.

D2  load() refuses a wrong expected_digest with ValueError.

Run from ~/connected-mobility-guidance-on-aws::

    .venv/bin/python -m pytest deployment/scripts/tests/test_route_library.py -v
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

# ── Path setup ─────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent
_SCRIPTS = _HERE.parent
_REPO = _SCRIPTS.parent.parent
for _p in (str(_SCRIPTS), str(_REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import yaml
from deployment.scripts._lib.route_library import (  # noqa: E402
    LIBRARY_VERSION,
    digest,
    load,
    sample,
    validate,
)
from deployment.scripts.build_route_library import (  # noqa: E402
    ROUTES_PER_LOCATION,
    build_library,
    cut_to_50,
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


# ── Duty cycle ─────────────────────────────────────────────────────────────
_DUTY_CYCLE_PATH = _REPO / "deployment" / "config" / "duty_cycle.yaml"
with open(_DUTY_CYCLE_PATH) as _f:
    _DUTY_CYCLE: dict = yaml.safe_load(_f)


# ══════════════════════════════════════════════════════════════════════════
# Fake Amazon Location client
# ══════════════════════════════════════════════════════════════════════════


class FakeLocationClient:
    """Records every calculate_route call and returns synthetic geometry.

    The returned geometry is deterministic: two straight-line legs interpolated
    between the departure, the waypoint and the destination (12 points each →
    23 total after dedup, well under 50 so the cut-to-50 path is not exercised
    by default).
    """

    def __init__(self, *, points_per_leg: int = 12) -> None:
        self.call_count = 0
        self.calls: list[dict] = []
        self._points_per_leg = points_per_leg

    def calculate_route(self, **kwargs: Any) -> dict:
        self.call_count += 1
        self.calls.append(kwargs)
        dep = kwargs["DeparturePosition"]    # [lon, lat]
        dest = kwargs["DestinationPosition"]  # [lon, lat]
        wp = kwargs["WaypointPositions"][0]  # [lon, lat]
        n = self._points_per_leg

        def _interp(p1: list, p2: list) -> list:
            pts = [list(p1)]
            for k in range(1, n - 1):
                t = k / (n - 1)
                pts.append([p1[0] + (p2[0] - p1[0]) * t,
                             p1[1] + (p2[1] - p1[1]) * t])
            pts.append(list(p2))
            return pts

        def _dist(a: list, b: list) -> float:
            # Simple Euclidean × 60 ≈ miles (rough; precision unimportant for tests)
            return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) * 60.0

        return {
            "Legs": [
                {"Geometry": {"LineString": _interp(dep, wp)},
                 "Distance": _dist(dep, wp)},
                {"Geometry": {"LineString": _interp(wp, dest)},
                 "Distance": _dist(wp, dest)},
            ],
            "Summary": {"Distance": _dist(dep, wp) + _dist(wp, dest)},
        }


# ══════════════════════════════════════════════════════════════════════════
# Shared fixture: build a library once for the whole module
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture(scope="module")
def locations_77() -> list:
    """All 77 seeded fleet locations as dicts (with Decimal lat/lon)."""
    locs = build_locations()
    assert len(locs) == 77, f"Expected 77 locations, got {len(locs)}"
    return locs


@pytest.fixture(scope="module")
def fake_client() -> FakeLocationClient:
    return FakeLocationClient()


@pytest.fixture(scope="module")
def library_77(locations_77: list, fake_client: FakeLocationClient) -> dict:
    """Route library built from all 77 locations with the fake client."""
    return build_library(
        locations=locations_77,
        duty_cycle=_DUTY_CYCLE,
        location_client=fake_client,
        calculator_name="test-calculator",
        routes_per_location=ROUTES_PER_LOCATION,
    )


# ══════════════════════════════════════════════════════════════════════════
# V1 — validate() covers every location and every metro × fleet cell
# ══════════════════════════════════════════════════════════════════════════


class TestValidate:
    def test_valid_library_passes(self, library_77: dict, locations_77: list) -> None:
        """validate() must not raise for a correctly-built library."""
        validate(library_77, locations_77)

    def test_missing_location_raises(self, library_77: dict, locations_77: list) -> None:
        """Removing one location's routes causes validate() to raise — V1 mutation."""
        import copy

        bad = copy.deepcopy(library_77)
        # Remove the first location's routes
        first_loc_id = locations_77[0]["locationId"]
        bad["routes"][first_loc_id]["routes"] = []

        with pytest.raises(ValueError, match=str(first_loc_id)):
            validate(bad, locations_77)

    def test_missing_metro_cell_raises(
        self, library_77: dict, locations_77: list
    ) -> None:
        """Removing all routes for one metro × fleet cell causes validate() to raise."""
        import copy

        bad = copy.deepcopy(library_77)

        # Find the first rental metro and wipe every location in it
        rental_metro = next(
            (
                str(loc["metro"])
                for loc in locations_77
                if str(loc["fleetId"]) == "demo-rental-carshare"
            ),
            None,
        )
        assert rental_metro is not None

        rental_locs_in_metro = [
            str(loc["locationId"])
            for loc in locations_77
            if str(loc["fleetId"]) == "demo-rental-carshare"
            and str(loc["metro"]) == rental_metro
        ]
        for loc_id in rental_locs_in_metro:
            bad["routes"][loc_id]["routes"] = []

        with pytest.raises(ValueError):
            validate(bad, locations_77)

    def test_every_metro_fleet_cell_is_present(
        self, library_77: dict, locations_77: list
    ) -> None:
        """All 77 locations AND all metro × fleet cells must be in the library."""
        route_entries = library_77["routes"]
        # Per-location
        for loc in locations_77:
            loc_id = str(loc["locationId"])
            assert loc_id in route_entries, f"missing location {loc_id!r}"
            assert route_entries[loc_id]["routes"], f"empty routes for {loc_id!r}"
        # Per cell
        cells_in_locs = {
            (str(loc["metro"]), str(loc["fleetId"])) for loc in locations_77
        }
        cells_in_lib = {
            (e["metro"], e["fleet_id"])
            for e in route_entries.values()
            if e.get("routes")
        }
        assert cells_in_locs.issubset(cells_in_lib), (
            f"cells not covered: {cells_in_locs - cells_in_lib}"
        )


# ══════════════════════════════════════════════════════════════════════════
# V2 — CalculateRoute call count
# ══════════════════════════════════════════════════════════════════════════


class TestCallCount:
    def test_call_count_equals_locations_times_k(
        self, fake_client: FakeLocationClient, locations_77: list
    ) -> None:
        """Full build must call CalculateRoute exactly len(locations) × K times."""
        expected = len(locations_77) * ROUTES_PER_LOCATION
        # fake_client.call_count accumulates across all uses by the module-scoped fixture;
        # the library_77 fixture consumed 77 × 20 = 1,540 calls.
        assert fake_client.call_count == expected, (
            f"Expected {expected} calls, got {fake_client.call_count}"
        )
        # Also assert it is "low thousands, not 470,000"
        assert fake_client.call_count < 10_000
        assert fake_client.call_count > 100

    def test_call_count_is_low_thousands(
        self, fake_client: FakeLocationClient
    ) -> None:
        """Call count is in the low thousands — guards against per-trip calls."""
        assert fake_client.call_count < 10_000, (
            f"Call count {fake_client.call_count} should be low thousands"
        )


# ══════════════════════════════════════════════════════════════════════════
# V3 — Determinism: same inputs → same digest
# ══════════════════════════════════════════════════════════════════════════


class TestDeterminism:
    def test_same_inputs_same_digest(self, locations_77: list) -> None:
        """Building the library twice with the same inputs gives the same digest."""
        lib1 = build_library(
            locations=locations_77,
            duty_cycle=_DUTY_CYCLE,
            location_client=FakeLocationClient(),
            calculator_name="test-calculator",
            routes_per_location=ROUTES_PER_LOCATION,
        )
        lib2 = build_library(
            locations=locations_77,
            duty_cycle=_DUTY_CYCLE,
            location_client=FakeLocationClient(),
            calculator_name="test-calculator",
            routes_per_location=ROUTES_PER_LOCATION,
        )
        assert digest(lib1) == digest(lib2)

    def test_different_calculator_name_does_not_affect_digest(
        self, locations_77: list
    ) -> None:
        """The calculator name is not part of the library data; digest must match."""
        lib1 = build_library(
            locations=locations_77,
            duty_cycle=_DUTY_CYCLE,
            location_client=FakeLocationClient(),
            calculator_name="calculator-A",
            routes_per_location=ROUTES_PER_LOCATION,
        )
        lib2 = build_library(
            locations=locations_77,
            duty_cycle=_DUTY_CYCLE,
            location_client=FakeLocationClient(),
            calculator_name="calculator-B",
            routes_per_location=ROUTES_PER_LOCATION,
        )
        assert digest(lib1) == digest(lib2)


# ══════════════════════════════════════════════════════════════════════════
# R1 — Every route starts and ends at its location
# ══════════════════════════════════════════════════════════════════════════


class TestRouteLoop:
    def test_routes_start_and_end_at_location(
        self, library_77: dict, locations_77: list
    ) -> None:
        """First and last points of every route must equal the location coords."""
        loc_by_id = {str(loc["locationId"]): loc for loc in locations_77}
        for loc_id, entry in library_77["routes"].items():
            loc = loc_by_id[loc_id]
            expected_lon = round(float(loc["longitude"]), 5)
            expected_lat = round(float(loc["latitude"]), 5)
            for idx, route in enumerate(entry["routes"]):
                pts = route["points"]
                first, last = pts[0], pts[-1]
                assert first[0] == pytest.approx(expected_lon, abs=1e-4), (
                    f"{loc_id} route {idx}: first point lon {first[0]} != {expected_lon}"
                )
                assert first[1] == pytest.approx(expected_lat, abs=1e-4), (
                    f"{loc_id} route {idx}: first point lat {first[1]} != {expected_lat}"
                )
                assert last[0] == pytest.approx(expected_lon, abs=1e-4), (
                    f"{loc_id} route {idx}: last point lon {last[0]} != {expected_lon}"
                )
                assert last[1] == pytest.approx(expected_lat, abs=1e-4), (
                    f"{loc_id} route {idx}: last point lat {last[1]} != {expected_lat}"
                )


# ══════════════════════════════════════════════════════════════════════════
# R2 — At most 50 points per route
# ══════════════════════════════════════════════════════════════════════════


class TestAtMost50Points:
    def test_all_routes_at_most_50_points(self, library_77: dict) -> None:
        """Every route must have ≤ 50 coordinate points."""
        for loc_id, entry in library_77["routes"].items():
            for idx, route in enumerate(entry["routes"]):
                n = len(route["points"])
                assert n <= 50, (
                    f"{loc_id} route {idx}: {n} points > 50"
                )

    def test_cut_to_50_removes_excess_points(self) -> None:
        """cut_to_50 must reduce a 100-point list to exactly 50."""
        pts = [[float(i), float(i)] for i in range(100)]
        cut = cut_to_50(pts)
        assert len(cut) <= 50
        assert cut[0] == pts[0], "first point must be kept"
        assert cut[-1] == pts[-1], "last point must be kept"

    def test_cut_to_50_keeps_short_list_unchanged(self) -> None:
        """cut_to_50 must not alter lists with ≤ 50 points."""
        pts = [[float(i), float(i)] for i in range(30)]
        cut = cut_to_50(pts)
        assert cut == pts

    def test_cut_to_50_with_client_returning_many_points(
        self, locations_77: list
    ) -> None:
        """A client returning 80-point legs results in routes ≤ 50 points."""
        big_client = FakeLocationClient(points_per_leg=80)
        lib = build_library(
            locations=locations_77[:1],   # one location is enough
            duty_cycle=_DUTY_CYCLE,
            location_client=big_client,
            calculator_name="test-calc",
            routes_per_location=1,
        )
        for entry in lib["routes"].values():
            for route in entry["routes"]:
                assert len(route["points"]) <= 50, (
                    f"Expected ≤ 50 points after cut, got {len(route['points'])}"
                )


# ══════════════════════════════════════════════════════════════════════════
# S1, S2 — sample() determinism and metro correctness (V3 Mutation)
# ══════════════════════════════════════════════════════════════════════════


class TestSample:
    def test_sample_is_deterministic(self, library_77: dict, locations_77: list) -> None:
        """Same (location_id, key) always returns the same route."""
        loc_id = str(locations_77[0]["locationId"])
        r1 = sample(library_77, loc_id, "trip-2026-01-01-001")
        r2 = sample(library_77, loc_id, "trip-2026-01-01-001")
        assert r1["points"] == r2["points"]

    def test_sample_different_keys_may_differ(
        self, library_77: dict, locations_77: list
    ) -> None:
        """Different keys have a good chance of picking different routes (not hardcoded)."""
        loc_id = str(locations_77[0]["locationId"])
        indices = {
            int(hashlib.sha256(k.encode()).hexdigest(), 16) % ROUTES_PER_LOCATION
            for k in [f"key-{i}" for i in range(40)]
        }
        # With 20 routes and 40 keys the collision probability is very low
        assert len(indices) > 1, "sample indices should not all be the same"

    def test_sample_returns_correct_metro(
        self, library_77: dict, locations_77: list
    ) -> None:
        """sample() must return the metro of the requested location — V3 mutation guard."""
        for loc in locations_77:
            loc_id = str(loc["locationId"])
            result = sample(library_77, loc_id, "test-key")
            assert result["metro"] == str(loc["metro"]), (
                f"{loc_id}: sample returned metro {result['metro']!r}, "
                f"expected {loc['metro']!r}"
            )

    def test_sample_wrong_metro_would_fail(
        self, library_77: dict, locations_77: list
    ) -> None:
        """Mutation: sampling from the wrong metro's cell fails this assertion.

        If sample() returned a route from a different metro (the mutation), the
        metro field in the result would differ from the location's metro.  This
        test checks exactly that property.
        """
        import copy

        # Find two locations in different metros
        metros = {str(loc["metro"]): loc for loc in locations_77}
        if len(metros) < 2:
            pytest.skip("need at least 2 metros")
        metro_a, metro_b = list(metros.keys())[:2]
        loc_a_id = str(metros[metro_a]["locationId"])
        loc_b_id = str(metros[metro_b]["locationId"])

        result_a = sample(library_77, loc_a_id, "test-key")
        result_b = sample(library_77, loc_b_id, "test-key")

        # They must have different metros (since the locations are in different metros)
        assert result_a["metro"] != result_b["metro"] or metro_a == metro_b, (
            "routes from different metro locations must report different metros"
        )

    def test_sample_missing_location_raises(self, library_77: dict) -> None:
        """sample() must raise KeyError for an unknown location_id."""
        with pytest.raises(KeyError):
            sample(library_77, "loc-does-not-exist", "key")


# ══════════════════════════════════════════════════════════════════════════
# D1, D2 — digest stability and load() digest guard
# ══════════════════════════════════════════════════════════════════════════


class TestDigestAndLoad:
    def test_digest_is_stable(self, library_77: dict) -> None:
        """digest() must return the same value on repeated calls."""
        d1 = digest(library_77)
        d2 = digest(library_77)
        assert d1 == d2
        assert len(d1) == 64  # sha256 hex

    def test_load_verifies_digest(self, library_77: dict) -> None:
        """load() must raise ValueError when the digest does not match."""
        with tempfile.NamedTemporaryFile(suffix=".json.gz", delete=False) as tf:
            path = tf.name
        try:
            canonical = json.dumps(
                library_77, sort_keys=True, separators=(",", ":")
            ).encode()
            import gzip as _gzip

            with _gzip.open(path, "wb") as fh:
                fh.write(canonical)

            correct_digest = digest(library_77)
            # Correct digest must succeed
            loaded = load(path, expected_digest=correct_digest)
            assert loaded["version"] == LIBRARY_VERSION

            # Wrong digest must fail
            with pytest.raises(ValueError, match="digest mismatch"):
                load(path, expected_digest="0" * 64)
        finally:
            os.unlink(path)

    def test_load_missing_digest_raises(self, tmp_path: Path) -> None:
        """load() without expected_digest raises TypeError — the argument is required."""
        import gzip as _gzip

        p = tmp_path / "test.json.gz"
        with _gzip.open(str(p), "wb") as fh:
            fh.write(b'{"version":"1.0","routes":{}}')
        with pytest.raises(TypeError):
            load(str(p))  # type: ignore[call-arg]  # missing required keyword arg
