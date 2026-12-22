"""Seeded trip rows: miles → km conversion and the seed scripts' output units.

issues/2026-10-01-cms-ig-capture-defects/
"""
import json
import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import convert_seeded_trip_miles_to_km as conv  # noqa: E402
from trip_units import KM_PER_MILE  # noqa: E402


def _row(trip_id, miles=10, mph=30, unit=None):
    r = {"tripId": trip_id, "createdBy": "MeridianDemoSeeder",
         "distance": Decimal(str(miles)), "totalDistance": Decimal(str(miles)),
         "averageSpeed": Decimal(str(mph)), "avgSpeed": Decimal(str(mph)),
         "maxSpeed": Decimal(str(mph + 10)), "currentSpeed": Decimal("0")}
    if unit:
        r["distanceUnit"] = unit
    return r


def test_converted_values_are_km():
    v = conv.converted_values(_row("t", miles=10, mph=50))
    assert v["totalDistance"] == Decimal("16.09")
    assert v["distance"] == Decimal("16.09")
    assert v["averageSpeed"] == Decimal("80.5")
    assert v["maxSpeed"] == Decimal("96.6")
    assert "odometerAtEnd" not in v


def _written(call):
    """{field: value} from one update_item call."""
    kw = call.kwargs
    names, values = kw["ExpressionAttributeNames"], kw["ExpressionAttributeValues"]
    out = {}
    for clause in kw["UpdateExpression"][len("SET "):].split(", "):
        n, v = clause.split(" = ")
        out[names[n]] = values[v]
    return out


def test_convert_writes_km_values_and_is_conditional():
    table = MagicMock()
    rows = [_row("a", miles=10, mph=50), _row("b", unit="km")]
    done, skipped = conv.convert(table, rows)
    assert (done, skipped) == (1, 1)
    call = table.update_item.call_args
    assert call.kwargs["Key"] == {"tripId": "a"}
    assert call.kwargs["ConditionExpression"] == "attribute_not_exists(#u)"
    w = _written(call)
    # The values written are the converted ones, not the miles ones.
    assert w["totalDistance"] == Decimal("16.09")
    assert w["distance"] == Decimal("16.09")
    assert w["averageSpeed"] == Decimal("80.5")
    assert w["avgSpeed"] == Decimal("80.5")
    assert w["maxSpeed"] == Decimal("96.6")
    assert w["distanceUnit"] == "km"


def test_counts():
    assert conv.counts([_row("a"), _row("b", unit="km")]) == {"matched": 2, "km": 1, "miles": 1}


def test_scan_pages_to_the_end():
    table = MagicMock()
    table.scan.side_effect = [{"Items": [_row("a")], "LastEvaluatedKey": {"tripId": "a"}},
                              {"Items": [_row("b")]}]
    assert [i["tripId"] for i in conv.scan_seeded(table)] == ["a", "b"]


def test_backup_round_trips(tmp_path):
    path = conv.write_backup([_row("a"), _row("b")], str(tmp_path), "staging")
    assert len(json.load(open(path))) == 2


def test_meridian_seed_writes_km(monkeypatch):
    """Exact: each stored value is the generator's miles value times 1.609344.

    Building the same trips with the conversion replaced by identity gives the
    miles values from the same RNG stream, so a seed that wrote miles under a
    "km" stamp fails here.
    """
    import seed_meridian_owner_data as seed

    now = 1_790_000_000_000
    km_rows = seed._build_trips(now)
    monkeypatch.setattr(seed, "mi_to_km", lambda x: float(x))
    monkeypatch.setattr(seed, "mph_to_kmh", lambda x: float(x))
    mi_rows = seed._build_trips(now)
    assert len(km_rows) == len(mi_rows) == 56
    for km, mi in zip(km_rows, mi_rows):
        assert km["distanceUnit"] == "km"
        # Both sides are rounded (2 dp / 1 dp), and the miles side's rounding
        # error is scaled by 1.609344, hence the tolerances.
        for f in ("totalDistance", "distance"):
            assert abs(km[f] - mi[f] * KM_PER_MILE) <= 0.014, (f, km[f], mi[f])
        for f in ("averageSpeed", "avgSpeed", "maxSpeed"):
            assert abs(km[f] - mi[f] * KM_PER_MILE) <= 0.14, (f, km[f], mi[f])
        assert km["averageSpeed"] <= km["maxSpeed"]



def test_seed_trip_history_writes_km(monkeypatch):
    """Each trip's km distance equals its miles odometer delta * 1.609344.

    The odometer fields stay in miles, so they give an exact miles reference
    for the same trip: a row written in miles under a "km" stamp fails here.
    """
    import seed_trip_history as sth

    written = []
    vehicles = MagicMock()
    vehicles.scan.return_value = {"Items": [{
        "vehicleId": "VEH-T-1", "purchaseDate": "2026-06-01",
        "purchaseOdometer": Decimal("1000"), "mileage": Decimal("3000"),
        "registrationCity": "Dallas",
    }]}
    trips = MagicMock()
    trips.put_item.side_effect = lambda Item: written.append(Item)
    fake_ddb = MagicMock()
    fake_ddb.Table.side_effect = lambda name: vehicles if name == sth.VEHICLES_TABLE else trips
    monkeypatch.setattr(sth, "ddb", fake_ddb)

    sth.main()

    assert written, "seed wrote no trips"
    for t in written:
        assert t["distanceUnit"] == "km"
        miles = float(t["odometerAtEnd"]) - float(t["odometerAtStart"])
        assert abs(float(t["totalDistance"]) - miles * KM_PER_MILE) <= 0.2, t["tripId"]
        hours = t["durationMs"] / 3_600_000
        if hours > 0:
            # avg was computed from miles / hours, so km/h = that * 1.609344.
            mph = (float(t["odometerAtEnd"]) - float(t["odometerAtStart"])) / hours
            assert abs(float(t["averageSpeed"]) - mph * KM_PER_MILE) <= max(1.0, 0.02 * mph * KM_PER_MILE)


def test_refuses_a_stage_it_was_not_allowed(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x", "--stage", "prod", "--apply"])
    assert conv.main() == 2
    assert "refusing stage" in capsys.readouterr().err
