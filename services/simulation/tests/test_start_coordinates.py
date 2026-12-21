"""The CLI run's start coordinates: --city-lat/--city-lng win over --city when both are given.

Prompt 303 (review c1 S3/S4): the trip task now gets the car's location as
--city-lat/--city-lng. `main()` used to test them by truthiness, so a location with one axis
exactly 0.0 fell back to --city (Seattle) silently, and trip-start logs named --city's city
even when the run routed from custom coordinates.
"""
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_SIM_DIR, '..', '..'))
for _p in (_SIM_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-west-2')

import realtime_telemetry_simulator as rts  # noqa: E402


@pytest.mark.parametrize("lat,lng", [(45.49, -122.66), (0.0, 32.58), (51.48, 0.0)])
def test_custom_coordinates_win_over_city(lat, lng):
    got_lat, got_lng, label = rts.start_coordinates("seattle", lat, lng)
    assert (got_lat, got_lng) == (lat, lng)
    assert label == f"{lat:.4f},{lng:.4f}"
    assert "SEATTLE" not in label


@pytest.mark.parametrize("lat,lng", [(None, None), (45.49, None), (None, -122.66), (0.0, 0.0)])
def test_missing_or_zero_zero_coordinates_use_the_city(lat, lng):
    got_lat, got_lng, label = rts.start_coordinates("seattle", lat, lng)
    assert (got_lat, got_lng) == rts.CITY_COORDINATES["seattle"]
    assert label == "SEATTLE"


def test_main_routes_from_start_coordinates():
    """main() takes its coordinates and log label from start_coordinates (source pin)."""
    import inspect
    src = inspect.getsource(rts.main)
    assert "start_coordinates(args.city, args.city_lat, args.city_lng)" in src
    assert "simulator.current_city = city_label" in src
    assert "args.city_lat and args.city_lng" not in src
