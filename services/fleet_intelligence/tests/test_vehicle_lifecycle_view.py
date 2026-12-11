"""The per-vehicle lifecycle route reads its purchase price from the published view.

Issue: issues/2026-10-06-fi-vehicle-lifecycle-price-disagrees/.

Pins:
  1. ``GET /lifecycle/{vehicleId}`` takes the purchase price and provenance from
     the series shard of the manifest's generation, never from DynamoDB, so it
     agrees with the landing page's row for that vehicle, before and after a
     live price change, until the next refresh moves both.
  2. Same defaults as before: a vehicle with no vehicle row is priced 60000 and
     provenance ``simulated``; a row without a field gets that field's default.
  3. Each shard carries metadata for exactly its own vehicles, and only
     ``purchasePrice`` and ``provenance``; the route reads its own vehicle's.
  4. A shard published before shards carried metadata is 503 ``not_computed``;
     malformed metadata is 503 ``unexpected_shape``.
  5. Scope is unchanged: a vehicle outside the requested fleet is a 404.
"""
from __future__ import annotations

import datetime
import json
from decimal import Decimal
from unittest.mock import patch

import pytest

from services.fleet_intelligence import adp_source, index, lifecycle_cache
from services.fleet_intelligence.tests._views import FakeS3, FakeVehiclesDDB, publish_views

_NOW = datetime.datetime(2026, 10, 6, 16, 0, tzinfo=datetime.timezone.utc)
_OUTPUT_LOC = "s3://cms-staging-athena-results-111111111111-us-east-1/fleet-intelligence/"
_VEHICLE = "/api/v1/fleet-intelligence/lifecycle/{vehicleId}"
_FLEET = "/api/v1/fleet-intelligence/lifecycle"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUTPUT_LOC)
    monkeypatch.setenv("ADP_REGION", "us-east-1")
    monkeypatch.setenv("FI_WINDOW_MONTHS", "12")
    monkeypatch.setenv("FI_LIFECYCLE_WINDOW_MONTHS", "36")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
    monkeypatch.setattr(lifecycle_cache, "utcnow", lambda: _NOW)


def _rows(vid: str, fleet: str, provenance: str = "simulated") -> list[dict]:
    # Rising maintenance, so the crossover month depends on the price.
    return [
        {"vehicleId": vid, "vin": f"VIN-{vid}", "fleetId": fleet,
         "yearMonth": f"2025-{m:02d}", "maintenanceCost": 100.0 + 10.0 * m,
         "fuelCost": 10.0, "totalMiles": 1000.0, "provenance": provenance, "make": "Meridian"}
        for m in range(1, 13)
    ]


def _same_shard_pair() -> tuple[str, str]:
    first = "VEH-P0"
    for i in range(1, 500):
        other = f"VEH-P{i}"
        if lifecycle_cache.series_shard(other) == lifecycle_cache.series_shard(first):
            return first, other
    raise AssertionError("no same-shard pair")


class _KnownOnlyDDB(FakeVehiclesDDB):
    """BatchGetItem returns only the vehicles it was given (no default row)."""

    def batch_get_item(self, RequestItems):
        table = next(iter(RequestItems))
        keys = [k["vehicleId"] for k in RequestItems[table]["Keys"]]
        self.calls.append(keys)
        return {"Responses": {table: [self.vehicles[k] for k in keys if k in self.vehicles]}}


class _LiveDDB:
    """What a request would see if it read DynamoDB: every read is recorded and refused."""

    def __init__(self):
        self.reads: list = []

    def Table(self, name):  # noqa: N802
        outer = self

        class _T:
            def get_item(self, **kw):
                outer.reads.append(("get_item", kw))
                return {"Item": {"vehicleId": kw.get("Key", {}).get("vehicleId"),
                                 "purchasePrice": Decimal("99999")}}

        return _T()

    def batch_get_item(self, **kw):
        self.reads.append(("batch_get_item", kw))
        raise AssertionError("no request may BatchGetItem")


def _route(s3: FakeS3, resource: str, qs: dict | None, path: dict | None = None):
    import boto3 as _real_boto3

    live = _LiveDDB()
    with (
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(adp_source, "run_query", side_effect=AssertionError("no Athena")),
        patch.object(_real_boto3, "resource", lambda *_a, **_k: live),
    ):
        resp = index.handler({
            "httpMethod": "GET", "resource": resource,
            "queryStringParameters": qs, "pathParameters": path,
        }, None)
    assert live.reads == [], f"a request read DynamoDB: {live.reads}"
    return resp


def _publish(s3: FakeS3, rows: list[dict], vehicles: dict[str, dict], at=_NOW) -> None:
    publish_views(s3, rows, [], computed_at=at, ddb=_KnownOnlyDDB(vehicles))


def _vehicle_body(s3, vid, qs=None):
    resp = _route(s3, _VEHICLE, {"horizonMonths": "600", **(qs or {})}, {"vehicleId": vid})
    assert resp["statusCode"] == 200, resp["body"]
    return json.loads(resp["body"])


def _fleet_row(s3, vid):
    resp = _route(s3, _FLEET, {"horizonMonths": "600"})
    assert resp["statusCode"] == 200, resp["body"]
    (row,) = [r for r in json.loads(resp["body"])["rows"] if r["vehicleId"] == vid]
    return row


# --------------------------------------------------------------------------- #
# 1. Price from the view, agreeing with the landing page
# --------------------------------------------------------------------------- #
def test_the_route_prices_from_the_view_not_dynamodb(env):
    s3 = FakeS3()
    _publish(s3, _rows("VEH-A", "flt-a"),
             {"VEH-A": {"vehicleId": "VEH-A", "purchasePrice": Decimal("45000")}})
    body = _vehicle_body(s3, "VEH-A")
    assert body["depreciation_params"]["purchase_price"] == 45000.0
    assert body["computedAt"] == _NOW.isoformat()


def test_the_route_and_the_landing_page_agree_until_the_next_refresh_moves_both(env):
    s3 = FakeS3()
    rows = _rows("VEH-A", "flt-a")
    _publish(s3, rows, {"VEH-A": {"vehicleId": "VEH-A", "purchasePrice": Decimal("45000")}})
    body, row = _vehicle_body(s3, "VEH-A"), _fleet_row(s3, "VEH-A")
    assert row["purchasePrice"] == 45000
    assert body["depreciation_params"]["monthly_depreciation"] == pytest.approx(row["monthlyDepreciation"])
    assert body["crossover_month"] == row["crossoverMonth"]
    first_crossover = body["crossover_month"]
    assert first_crossover is not None
    # The price changes in DynamoDB (the _LiveDDB would say 99999): nothing moves
    # until a refresh, because no request reads it.
    assert _vehicle_body(s3, "VEH-A")["depreciation_params"]["purchase_price"] == 45000.0
    # The next refresh reads the new price; both pages move together.
    later = _NOW + datetime.timedelta(minutes=10)
    _publish(s3, rows, {"VEH-A": {"vehicleId": "VEH-A", "purchasePrice": Decimal("90000")}}, at=later)
    with patch.object(lifecycle_cache, "utcnow", lambda: later):
        body, row = _vehicle_body(s3, "VEH-A"), _fleet_row(s3, "VEH-A")
    assert body["depreciation_params"]["purchase_price"] == 90000.0
    assert row["purchasePrice"] == 90000
    assert body["depreciation_params"]["monthly_depreciation"] == pytest.approx(row["monthlyDepreciation"])
    assert body["crossover_month"] == row["crossoverMonth"]
    assert body["crossover_month"] != first_crossover
    assert body["computedAt"] == later.isoformat()


# --------------------------------------------------------------------------- #
# 2. Defaults
# --------------------------------------------------------------------------- #
def test_a_vehicle_without_a_vehicle_row_gets_the_old_defaults(env):
    s3 = FakeS3()
    _publish(s3, _rows("VEH-A", "flt-a", provenance="measured"), {})
    body = _vehicle_body(s3, "VEH-A")
    assert body["depreciation_params"]["purchase_price"] == 60000.0
    assert body["provenance"] == "simulated"   # default vehicle provenance is the weakest


def test_vehicle_provenance_comes_from_the_view(env):
    s3 = FakeS3()
    _publish(s3, _rows("VEH-A", "flt-a", provenance="measured"),
             {"VEH-A": {"vehicleId": "VEH-A", "purchasePrice": Decimal("50000"), "provenance": "measured"}})
    assert _vehicle_body(s3, "VEH-A")["provenance"] == "measured"


def test_a_row_without_a_price_keeps_the_price_default_and_its_provenance(env):
    s3 = FakeS3()
    _publish(s3, _rows("VEH-A", "flt-a", provenance="measured"),
             {"VEH-A": {"vehicleId": "VEH-A", "provenance": "measured"}})
    body = _vehicle_body(s3, "VEH-A")
    assert body["depreciation_params"]["purchase_price"] == 60000.0
    assert body["provenance"] == "measured"


# --------------------------------------------------------------------------- #
# 3. What a shard carries
# --------------------------------------------------------------------------- #
def test_each_shard_carries_metadata_for_exactly_its_vehicles_and_only_two_fields(env):
    s3 = FakeS3()
    vids = [f"VEH-{i}" for i in range(40)]
    rows = [r for v in vids for r in _rows(v, "flt-a")]
    vehicles = {v: {"vehicleId": v, "purchasePrice": Decimal(40000 + i), "provenance": "simulated",
                    "vin": f"VIN-{v}", "make": "Meridian", "fleetId": "flt-a", "ownerEmail": "x"}
                for i, v in enumerate(vids)}
    _publish(s3, rows, vehicles)
    seen: set[str] = set()
    for shard in range(lifecycle_cache.SERIES_SHARDS):
        view = s3.view(36, "series", lifecycle_cache.series_shard_name(shard))
        assert set(view["vehicleMeta"]) == set(view["vehicles"])
        for vid, meta in view["vehicleMeta"].items():
            assert lifecycle_cache.series_shard(vid) == shard
            assert set(meta) == {"purchasePrice", "provenance"}
        seen |= set(view["vehicleMeta"])
    assert seen == set(vids)


def test_the_route_reads_its_own_vehicles_price_from_a_shared_shard(env):
    first, other = _same_shard_pair()
    s3 = FakeS3()
    _publish(s3, _rows(first, "flt-a") + _rows(other, "flt-a"), {
        first: {"vehicleId": first, "purchasePrice": Decimal("30000")},
        other: {"vehicleId": other, "purchasePrice": Decimal("80000")},
    })
    assert _vehicle_body(s3, first)["depreciation_params"]["purchase_price"] == 30000.0
    assert _vehicle_body(s3, other)["depreciation_params"]["purchase_price"] == 80000.0


def test_the_refresh_reads_vehicle_metadata_once(env):
    s3 = FakeS3()
    ddb = _KnownOnlyDDB({"VEH-A": {"vehicleId": "VEH-A", "purchasePrice": Decimal("45000")}})
    publish_views(s3, _rows("VEH-A", "flt-a"), [], computed_at=_NOW, ddb=ddb)
    assert ddb.calls == [["VEH-A"]]


# --------------------------------------------------------------------------- #
# 4. Older or malformed shards
# --------------------------------------------------------------------------- #
def _tamper(s3: FakeS3, vid: str, change) -> None:
    name = lifecycle_cache.series_shard_name(lifecycle_cache.series_shard(vid))
    view = s3.view(36, "series", name)
    change(view)
    s3.put_view(36, "series", name, view)


def test_a_shard_from_before_vehicle_metadata_is_not_computed(env):
    s3 = FakeS3()
    _publish(s3, _rows("VEH-A", "flt-a"), {"VEH-A": {"vehicleId": "VEH-A", "purchasePrice": Decimal("1")}})
    _tamper(s3, "VEH-A", lambda v: v.pop("vehicleMeta"))
    resp = _route(s3, _VEHICLE, {}, {"vehicleId": "VEH-A"})
    assert resp["statusCode"] == 503
    assert json.loads(resp["body"])["reason"] == "not_computed"


@pytest.mark.parametrize("breakage", ["list", "entry-not-a-dict", "null", "entry-missing"])
def test_malformed_vehicle_metadata_is_unexpected_shape(env, breakage):
    s3 = FakeS3()
    _publish(s3, _rows("VEH-A", "flt-a"), {"VEH-A": {"vehicleId": "VEH-A", "purchasePrice": Decimal("1")}})

    def change(view):
        if breakage == "list":
            view["vehicleMeta"] = [view["vehicleMeta"]]
        elif breakage == "null":
            view["vehicleMeta"] = None
        elif breakage == "entry-missing":
            # The refresh writes an entry for every vehicle in the shard ({} when
            # it has no vehicle row), so a missing one is malformed, not "defaults".
            del view["vehicleMeta"]["VEH-A"]
        else:
            view["vehicleMeta"]["VEH-A"] = 45000
    _tamper(s3, "VEH-A", change)
    resp = _route(s3, _VEHICLE, {}, {"vehicleId": "VEH-A"})
    assert resp["statusCode"] == 503
    assert json.loads(resp["body"])["reason"] == "unexpected_shape"


# --------------------------------------------------------------------------- #
# 5. Scope is unchanged
# --------------------------------------------------------------------------- #
def test_a_vehicle_outside_the_requested_fleet_is_404_with_its_price_published(env):
    s3 = FakeS3()
    _publish(s3, _rows("VEH-A", "flt-a"), {"VEH-A": {"vehicleId": "VEH-A", "purchasePrice": Decimal("45000")}})
    resp = _route(s3, _VEHICLE, {"fleetId": "flt-b"}, {"vehicleId": "VEH-A"})
    assert resp["statusCode"] == 404
    assert "45000" not in resp["body"]
    assert _vehicle_body(s3, "VEH-A", {"fleetId": "flt-a"})["depreciation_params"]["purchase_price"] == 45000.0
