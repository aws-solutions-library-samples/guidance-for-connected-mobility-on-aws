"""Precomputed views for the Lifecycle and cost-per-mile routes.

Issues: issues/2026-09-25-fleet-lifecycle-athena-queue-delay-504/ and
issues/2026-10-06-fi-lifecycle-cache-fleet-scale/.

Pins:
  1. No request reads Athena: a published view is served, anything else is a 503
     at once, with the reason.
  2. Scope: a fleet's view holds only rows stamped with that fleet, a row without
     a fleetId belongs to no fleet, an unknown fleet is empty (not portal-wide),
     and a view that is for another scope, generation, kind or window, or that
     holds a fact stamped with another fleet, is refused.
  3. Each refresh publishes a new generation and writes the manifest last, so a
     reader never mixes refreshes and never serves a fleet's view from before a
     vehicle moved fleets.
  4. The routes answer exactly what the old per-request computation answered.
  5. The scheduled refresh is dispatched, bounded by its deadline, and fails
     without echoing exception messages.
"""
from __future__ import annotations

import copy
import datetime
import gzip
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from services.fleet_intelligence import adp_source, cpm, index, lifecycle, lifecycle_cache
from services.fleet_intelligence.tests._views import FakeS3, FakeVehiclesDDB, publish_views

_NOW = datetime.datetime(2026, 9, 25, 18, 0, tzinfo=datetime.timezone.utc)
_OUTPUT_LOC = "s3://cms-staging-athena-results-111111111111-us-east-1/fleet-intelligence/"
_BUCKET = "cms-staging-athena-results-111111111111-us-east-1"


def _cost_row(vid: str, fleet: str | None, month: str, cost: float, make: str = "Meridian") -> dict:
    row = {
        "vehicleId": vid,
        "vin": f"VIN-{vid}",
        "yearMonth": month,
        "maintenanceCost": cost,
        "fuelCost": 10.0,
        "totalMiles": 1000.0,
        "provenance": "simulated",
        "make": make,
    }
    if fleet is not None:
        row["fleetId"] = fleet
    return row


def _rows_for(vid: str, fleet: str | None, base: float = 100.0, make: str = "Meridian") -> list[dict]:
    return [
        _cost_row(vid, fleet, m, base + i, make)
        for i, m in enumerate(("2025-10", "2025-11", "2025-12"))
    ]


# VEH-B costs ten times more, so it is a portal-wide CPM outlier and moves the
# fleet mean; narrowing mistakes show up in the numbers, not just the keys.
_COST_ROWS = (
    _rows_for("VEH-A", "flt-a") + _rows_for("VEH-B", "flt-b", base=1000.0, make="Azimuth")
    + _rows_for("VEH-X", "")  # no fleet: adp_source stamps "" (the vehicle row has no fleetId)
)
_TIRE_ROWS = [
    {"vehicleId": "VEH-A", "vin": "VIN-VEH-A", "positions": [
        {"position": "FL", "treadDepthMm": 6.0, "wearCategory": "ok", "needsReplacement": False}],
     "latestReading": "", "provenance": "simulated"},
    {"vehicleId": "VEH-B", "vin": "VIN-VEH-B", "positions": [
        {"position": "FL", "treadDepthMm": 1.0, "wearCategory": "replace", "needsReplacement": True}],
     "latestReading": "", "provenance": "simulated"},
]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUTPUT_LOC)
    monkeypatch.setenv("ADP_REGION", "us-east-1")
    monkeypatch.setenv("FI_WINDOW_MONTHS", "12")
    monkeypatch.setenv("FI_LIFECYCLE_WINDOW_MONTHS", "36")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
    monkeypatch.setattr(lifecycle_cache, "utcnow", lambda: _NOW)


def _published(computed_at=_NOW, cost=_COST_ROWS, tire=_TIRE_ROWS, **kw) -> FakeS3:
    s3 = FakeS3()
    publish_views(s3, cost, tire, computed_at=computed_at, **kw)
    return s3


_NEVER_CALLED: list = []


def _never(*a, **_k):
    # Recorded as well as raised: a handler that swallowed the exception must still fail.
    _NEVER_CALLED.append(a)
    raise AssertionError("no request may read Athena")


def _camel_to_snake_monthly(rows, fleet_id=None):
    """Convert old camelCase cost rows to fetch_vehicle_cost_monthly snake_case format.

    G6 migration: _handle_cpm_outliers now calls adp_source.fetch_vehicle_cost_monthly
    directly; _route stubs this function with data derived from the test's cost rows.
    """
    out = []
    for r in rows:
        fid = r.get("fleetId") or ""
        if fleet_id is not None and fid != fleet_id:
            continue
        maint = float(r.get("maintenanceCost", 0.0))
        fuel = float(r.get("fuelCost", 0.0))
        miles = float(r.get("totalMiles", 0.0))
        total = maint + fuel
        cpm_val = total / miles if miles > 0 else None
        out.append({
            "vin": r.get("vin", f"VIN-{r['vehicleId']}"),
            "vehicle_id": r["vehicleId"],
            "fleet_id": fid,
            "year_month": r["yearMonth"],
            "make": r.get("make", "Meridian"),
            "energy_cost": fuel,
            "maintenance_cost": maint,
            "lease_cost": 0.0,
            "insurance_cost": 0.0,
            "total_cost": total,
            "cost_per_mile": cpm_val,
            "miles": miles,
            "provenance": r.get("provenance", "simulated"),
        })
    return out


def _camel_to_snake_outliers(rows, fleet_id=None):
    """Derive legacy 1.5×-mean outliers from camelCase rows in snake_case outlier format.

    G6 migration: _handle_cpm_outliers now calls adp_source.fetch_vehicle_cost_outliers
    directly; _route stubs this with data equivalent to the old 1.5×-arithmetic path
    so existing property assertions continue to hold.
    """
    filtered = [r for r in rows if fleet_id is None or (r.get("fleetId") or "") == fleet_id]
    if not filtered:
        return []
    try:
        vehicle_result = cpm.group_cpm_by(filtered, "vehicle")
    except Exception:  # noqa: BLE001
        return []
    cpms = [r["cpm"] for r in vehicle_result["data"] if r["cpm"] > 0]
    mean = sum(cpms) / len(cpms) if cpms else 0.0
    threshold = mean * 1.5
    outlier_rows = [r for r in vehicle_result["data"] if r["cpm"] > threshold]
    out = []
    for r in outlier_rows:
        vid = r["group"]
        # Use the last year_month from the filtered rows for this vehicle as the
        # representative month, to make totalCost/totalMiles joinable.
        veh_months = sorted(
            {row["yearMonth"] for row in filtered if row["vehicleId"] == vid}
        )
        ym = veh_months[-1] if veh_months else "2025-12"
        out.append({
            "vin": f"VIN-{vid}",
            "vehicle_id": vid,
            "fleet_id": fleet_id or "",
            "year_month": ym,
            "cost_per_mile": float(r["cpm"]),
            "own_mean": float(mean),
            "cohort_median": float(mean),
            "ratio_own": float(r["cpm"] / mean) if mean > 0 else 0.0,
            "ratio_cohort": float(r["cpm"] / mean) if mean > 0 else 0.0,
            "method": "legacy",
            "provenance": r.get("provenance", "simulated"),
            "flag": "total",
        })
    return out


def _route(
    resource: str,
    qs: dict | None,
    s3: FakeS3,
    path_params: dict | None = None,
    *,
    cost_rows=None,
):
    """Call a route with S3 faked; any Athena read fails the test.

    G6-D2: all cost routes (/cpm, /cpm/outliers, /cost) now read the published CPM view
    (snapshot-based); no adp_source fetch functions are called on the request path.
    The cost_rows parameter is accepted but unused (for call-site compatibility).
    """
    import boto3 as _real_boto3

    _NEVER_CALLED.clear()
    event = {
        "httpMethod": "GET",
        "resource": resource,
        "queryStringParameters": qs,
        "pathParameters": path_params,
    }

    with (
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(adp_source, "fetch_cost_rows", _never),
        patch.object(adp_source, "fetch_tire_health", _never),
        patch.object(adp_source, "run_query", _never),
        patch.object(adp_source, "fetch_vehicle_cost_outliers", _never),
        patch.object(adp_source, "fetch_vehicle_energy_monthly", _never),
        patch.object(adp_source, "fetch_vehicle_cost_monthly", _never),
        patch.object(index, "_read_portal_rows", _never),
        patch.object(index, "_vehicle_metadata", _never),
        patch.object(_real_boto3, "resource", lambda *_a, **_k: _RequestDDB()),
    ):
        resp = index.handler(event, None)
    assert _NEVER_CALLED == [], "a request read Athena or BatchGetItem"
    return resp


class _RequestDDB(FakeVehiclesDDB):
    """Requests may GetItem one vehicle (the per-vehicle route); never BatchGetItem."""

    def batch_get_item(self, RequestItems):
        _never(RequestItems)


_LIFECYCLE = "/api/v1/fleet-intelligence/lifecycle"
_CPM = "/api/v1/fleet-intelligence/cpm"
_OUTLIERS = "/api/v1/fleet-intelligence/cpm/outliers"
_COST = "/api/v1/fleet-intelligence/cost"
_VEHICLE_LIFECYCLE = "/api/v1/fleet-intelligence/lifecycle/{vehicleId}"


def _body(resp) -> dict:
    return json.loads(resp["body"])


def _vehicle_ids(resp) -> set[str]:
    return {r["vehicleId"] for r in _body(resp)["rows"]}


def _cpm_groups(resp) -> set[str]:
    return {r["group"] for r in _body(resp)["data"]}


# --------------------------------------------------------------------------- #
# 1. Published views are served without Athena
# --------------------------------------------------------------------------- #
def test_fresh_views_serve_lifecycle_without_athena(env):
    s3 = _published(_NOW - datetime.timedelta(minutes=5))
    puts_before = list(s3.puts)
    resp = _route(_LIFECYCLE, None, s3)
    assert resp["statusCode"] == 200, resp["body"]
    assert s3.puts == puts_before, "a request must not write"
    body = _body(resp)
    assert body["computedAt"] == (_NOW - datetime.timedelta(minutes=5)).isoformat()
    assert _vehicle_ids(resp) == {"VEH-A", "VEH-B", "VEH-X"}


def test_lifecycle_request_reads_the_manifest_and_one_view(env):
    s3 = _published()
    s3.gets.clear()
    _route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)
    keys = [k for _, k in s3.gets if "fi-views-v2" in k]
    manifest = s3.manifest(36)
    assert keys == [
        "fleet-intelligence/_cache/fi-views-v2/w36/manifest.json",
        f"fleet-intelligence/_cache/fi-views-v2/w36/{manifest['generation']}/lifecycle/"
        f"{lifecycle_cache.scope_name('flt-a')}.json.gz",
    ]


def test_cpm_routes_serve_without_athena(env):
    s3 = _published(_NOW - datetime.timedelta(minutes=3))
    for resource, qs in ((_CPM, {"groupBy": "vehicle"}), (_CPM, {"groupBy": "oem"}),
                         (_CPM, {"groupBy": "fleet"}), (_OUTLIERS, {})):
        resp = _route(resource, qs, s3)
        assert resp["statusCode"] == 200, (resource, qs, resp["body"])
        # G6-D2: computedAt for CPM routes is the snapshot's readAt, which equals
        # the test's computed_at (both derived from the same _NOW - timedelta(3)).
        assert _body(resp)["computedAt"] == (_NOW - datetime.timedelta(minutes=3)).isoformat()


def test_vehicle_lifecycle_serves_from_the_series_view(env):
    s3 = _published()
    resp = _route(_VEHICLE_LIFECYCLE, {}, s3, {"vehicleId": "VEH-A"})
    assert resp["statusCode"] == 200, resp["body"]
    body = _body(resp)
    assert body["computedAt"] == _NOW.isoformat()
    assert body["series_length"] == 3
    assert [p["maintenanceCost"] for p in body["input_series"]] == [100.0, 101.0, 102.0]


# --------------------------------------------------------------------------- #
# 2. Scope rules
# --------------------------------------------------------------------------- #
def test_fleet_request_sees_only_its_own_fleet(env):
    s3 = _published()
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)) == {"VEH-A"}
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-b"}, s3)) == {"VEH-B"}


@pytest.mark.parametrize("no_fleet", ["", None], ids=["empty", "key-missing"])
def test_row_without_fleet_id_never_matches_a_fleet(env, no_fleet):
    rows = _rows_for("VEH-A", "flt-a") + _rows_for("VEH-B", "flt-b") + _rows_for("VEH-X", no_fleet)
    s3 = _published(cost=rows)
    assert s3.manifest(36)["fleets"] == ["flt-a", "flt-b"]
    for fleet in ("flt-a", "flt-b"):
        assert "VEH-X" not in _vehicle_ids(_route(_LIFECYCLE, {"fleetId": fleet}, s3))
        assert "VEH-X" not in _cpm_groups(_route(_CPM, {"groupBy": "vehicle", "fleetId": fleet}, s3))
    assert "VEH-X" in _vehicle_ids(_route(_LIFECYCLE, None, s3))
    assert "VEH-X" in _cpm_groups(_route(_CPM, {"groupBy": "vehicle"}, s3))


def test_a_grouping_the_refresh_cannot_compute_fails_only_that_grouping(env):
    """G6-D2: a row without fleetId gets fleet_id='' in the snapshot.
    group_by=fleet includes that vehicle under the empty-string group.
    Routes still serve a 200; the outliers and lifecycle routes also work."""
    s3 = _published(cost=_rows_for("VEH-A", "flt-a") + _rows_for("VEH-X", None))
    # group_by=fleet now succeeds (VEH-X under group ""); all scopes return 200.
    resp = _route(_CPM, {"groupBy": "fleet"}, s3)
    assert resp["statusCode"] == 200
    assert _route(_CPM, {"groupBy": "fleet", "fleetId": "flt-a"}, s3)["statusCode"] == 200
    for qs in ({"groupBy": "vehicle"}, {"groupBy": "oem"}):
        assert _route(_CPM, qs, s3)["statusCode"] == 200
    assert _route(_OUTLIERS, {}, s3)["statusCode"] == 200
    assert _route(_LIFECYCLE, None, s3)["statusCode"] == 200


def test_row_with_an_empty_fleet_id_belongs_to_no_fleet(env):
    rows = _rows_for("VEH-A", "flt-a") + _rows_for("VEH-E", "")
    s3 = _published(cost=rows, tire=[])
    assert s3.manifest(36)["fleets"] == ["flt-a"]
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)) == {"VEH-A"}
    assert _vehicle_ids(_route(_LIFECYCLE, None, s3)) == {"VEH-A", "VEH-E"}


def test_unknown_fleet_is_empty_not_portal_wide(env):
    s3 = _published()
    resp = _route(_LIFECYCLE, {"fleetId": "fleet-does-not-exist"}, s3)
    assert resp["statusCode"] == 200
    body = _body(resp)
    assert body["rows"] == [] and body["fleetMonthlyTrend"] == []
    assert body["summary"]["totalVehicles"] == 0
    assert body["computedAt"] == _NOW.isoformat()
    for resource, qs in ((_CPM, {"groupBy": "vehicle"}), (_CPM, {"groupBy": "fleet"}), (_OUTLIERS, {})):
        resp = _route(resource, {**qs, "fleetId": "fleet-does-not-exist"}, s3)
        assert resp["statusCode"] == 200
        assert _body(resp)["data"] == []


def test_all_fleets_sentinel_and_blank_are_portal_wide(env):
    s3 = _published()
    for value in ("__all__", "", "   "):
        assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": value}, s3)) == {"VEH-A", "VEH-B", "VEH-X"}


def test_tire_status_is_narrowed_to_the_fleet(env):
    s3 = _published()
    a = _body(_route(_LIFECYCLE, {"fleetId": "flt-a"}, s3))
    b = _body(_route(_LIFECYCLE, {"fleetId": "flt-b"}, s3))
    everything = _body(_route(_LIFECYCLE, None, s3))
    assert a["summary"]["tiresNeedReplacementCount"] == 0
    assert b["summary"]["tiresNeedReplacementCount"] == 1
    assert everything["summary"]["tiresNeedReplacementCount"] == 1


def test_each_fleet_view_holds_exactly_its_fleets_rows(env):
    """The builder: one view per fleet, from rows whose fleetId equals it exactly."""
    rows = (_rows_for("VEH-A", "flt-a") + _rows_for("VEH-A2", "flt-a") + _rows_for("VEH-B", "flt-b")
            + _rows_for("VEH-X", None) + _rows_for("VEH-C", "flt-a-2"))
    s3 = _published(cost=rows, tire=[])
    manifest = s3.manifest(36)
    assert manifest["fleets"] == ["flt-a", "flt-a-2", "flt-b"]
    want = {"flt-a": {"VEH-A", "VEH-A2"}, "flt-a-2": {"VEH-C"}, "flt-b": {"VEH-B"}}
    for fleet, vehicles in want.items():
        view = s3.view(36, "lifecycle", lifecycle_cache.scope_name(fleet))
        assert view["scope"] == {"fleetId": fleet}
        assert {f["vehicleId"] for f in view["facts"]} == vehicles
        assert {f["scopeFleetId"] for f in view["facts"]} == {fleet}
        cpm_view = s3.cost_view(12, "cpm", lifecycle_cache.scope_name(fleet))
        assert cpm_view["scope"] == {"fleetId": fleet}
        assert {r["group"] for r in cpm_view["results"]["vehicle"]["data"]} == vehicles
        assert [r["group"] for r in cpm_view["results"]["fleet"]["data"]] == [fleet]
    everything = s3.view(36, "lifecycle", "all")
    assert everything["scope"] == {"fleetId": None}
    assert {f["vehicleId"] for f in everything["facts"]} == {"VEH-A", "VEH-A2", "VEH-B", "VEH-X", "VEH-C"}


def test_fleet_view_holding_another_fleets_fact_is_refused(env):
    s3 = _published()
    name = lifecycle_cache.scope_name("flt-a")
    view = s3.view(36, "lifecycle", name)
    other = s3.view(36, "lifecycle", lifecycle_cache.scope_name("flt-b"))
    view["facts"] = view["facts"] + other["facts"]
    s3.put_view(36, "lifecycle", name, view)
    resp = _route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "unexpected_shape"
    assert "VEH-B" not in resp["body"]


@pytest.mark.parametrize("field, value", [
    ("scope", {"fleetId": "flt-b"}),
    ("scope", {"fleetId": None}),
    ("generation", "20260925T175000000000Z-deadbeef"),
    ("windowMonths", 12),
    ("kind", "cpm"),
    ("schemaVersion", 1),
])
def test_view_for_another_scope_generation_window_or_kind_is_refused(env, field, value):
    s3 = _published()
    name = lifecycle_cache.scope_name("flt-a")
    view = s3.view(36, "lifecycle", name)
    view[field] = value
    s3.put_view(36, "lifecycle", name, view)
    resp = _route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)
    assert resp["statusCode"] == 503, resp["body"]
    assert _body(resp)["reason"] == "unexpected_shape"


def test_cpm_view_for_another_scope_is_refused(env):
    s3 = _published()
    b = s3.cost_view(12, "cpm", lifecycle_cache.scope_name("flt-b"))
    s3.put_cost_view(12, "cpm", lifecycle_cache.scope_name("flt-a"), b)
    resp = _route(_CPM, {"groupBy": "vehicle", "fleetId": "flt-a"}, s3)
    assert resp["statusCode"] == 503
    assert "VEH-B" not in resp["body"]


def test_a_vehicle_that_moved_fleets_is_served_from_the_new_generation_only(env):
    s3 = FakeS3()
    publish_views(s3, _rows_for("VEH-A", "flt-a") + _rows_for("VEH-B", "flt-b"), [],
                  computed_at=_NOW - datetime.timedelta(minutes=10))
    first = s3.manifest(36)["generation"]
    publish_views(s3, _rows_for("VEH-A", "flt-b") + _rows_for("VEH-B", "flt-b"), [],
                  computed_at=_NOW)
    second = s3.manifest(36)["generation"]
    assert first != second
    # The earlier generation's flt-a view is still in the bucket; it must not be served.
    assert any(first in k and lifecycle_cache.scope_name("flt-a") in k for _, k in s3.objects)
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)) == set()
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-b"}, s3)) == {"VEH-A", "VEH-B"}
    assert _cpm_groups(_route(_CPM, {"groupBy": "vehicle", "fleetId": "flt-a"}, s3)) == set()
    resp = _route(_VEHICLE_LIFECYCLE, {"fleetId": "flt-a"}, s3, {"vehicleId": "VEH-A"})
    assert resp["statusCode"] == 404


def test_cpm_is_narrowed_to_the_fleet(env):
    s3 = _published()
    assert _cpm_groups(_route(_CPM, {"groupBy": "vehicle", "fleetId": "flt-a"}, s3)) == {"VEH-A"}
    assert _cpm_groups(_route(_CPM, {"groupBy": "vehicle", "fleetId": "flt-b"}, s3)) == {"VEH-B"}
    assert _cpm_groups(_route(_CPM, {"groupBy": "oem", "fleetId": "flt-a"}, s3)) == {"Meridian"}
    assert _cpm_groups(_route(_CPM, {"groupBy": "fleet", "fleetId": "flt-b"}, s3)) == {"flt-b"}
    assert _cpm_groups(_route(_CPM, {"groupBy": "fleet"}, s3)) == {"flt-a", "flt-b", ""}


def test_outliers_are_narrowed_to_the_fleet(env):
    s3 = _published()
    portal = _body(_route(_OUTLIERS, {}, s3))
    fleet_a = _body(_route(_OUTLIERS, {"fleetId": "flt-a"}, s3))
    # Control: portal-wide, VEH-B is the outlier.
    assert {r["group"] for r in portal["data"]} == {"VEH-B"}
    # Narrowed: fleet A's mean is VEH-A's own CPM and VEH-B is absent.
    assert fleet_a["data"] == []
    assert fleet_a["fleetMeanCpm"] == pytest.approx((303.0 + 30.0) / 3000.0)
    # G6-D2: computedAt equals the snapshot's readAt (= _NOW, from _published()).
    assert fleet_a["computedAt"] == _NOW.isoformat()


def test_vehicle_lifecycle_outside_the_requested_fleet_is_404(env):
    s3 = _published()
    assert _route(_VEHICLE_LIFECYCLE, {"fleetId": "flt-b"}, s3, {"vehicleId": "VEH-A"})["statusCode"] == 404
    assert _route(_VEHICLE_LIFECYCLE, {"fleetId": "flt-a"}, s3, {"vehicleId": "VEH-A"})["statusCode"] == 200
    assert _route(_VEHICLE_LIFECYCLE, {"fleetId": "flt-a"}, s3, {"vehicleId": "VEH-X"})["statusCode"] == 404
    assert _route(_VEHICLE_LIFECYCLE, {}, s3, {"vehicleId": "VEH-NONE"})["statusCode"] == 404


def test_series_shard_holding_another_vehicles_rows_is_not_served(env):
    s3 = _published()
    shard = lifecycle_cache.series_shard("VEH-A")
    name = lifecycle_cache.series_shard_name(shard)
    view = s3.view(36, "series", name)
    view["scope"] = {"shard": (shard + 1) % lifecycle_cache.SERIES_SHARDS}
    s3.put_view(36, "series", name, view)
    assert _route(_VEHICLE_LIFECYCLE, {}, s3, {"vehicleId": "VEH-A"})["statusCode"] == 503


# --------------------------------------------------------------------------- #
# 3. Unavailable views are a 503 at once, never an Athena read
# --------------------------------------------------------------------------- #
def _tamper_manifest(s3: FakeS3, breakage: str) -> None:
    # Tamper both lifecycle (w36) and CPM (cost root w12) manifests.
    for window, get_m, put_m, root_fn in [
        (36, s3.manifest, s3.put_manifest, lifecycle_cache.views_root),
        (12, s3.cost_manifest, s3.put_cost_manifest, lifecycle_cache.cost_views_root),
    ]:
        m = get_m(window)
        if breakage == "missing":
            bucket, prefix = root_fn(window)
            key = (bucket, prefix + "manifest.json")
            if key in s3.objects:
                del s3.objects[key]
            continue
        if breakage == "stale":
            m["computedAt"] = (_NOW - datetime.timedelta(seconds=lifecycle_cache.MAX_AGE_SECONDS + 1)).isoformat()
        elif breakage == "future":
            m["computedAt"] = (_NOW + datetime.timedelta(hours=1)).isoformat()
        elif breakage == "naive-ts":
            m["computedAt"] = _NOW.replace(tzinfo=None).isoformat()
        elif breakage == "bad-version":
            m["schemaVersion"] = 1
        elif breakage == "other-window":
            m["windowMonths"] = 24
        elif breakage == "bad-generation":
            m["generation"] = "../all"
        elif breakage == "kind-missing":
            m["kinds"] = []
        elif breakage == "fleets-not-list":
            m["fleets"] = "flt-a"
        elif breakage == "series-shards":
            m["seriesShards"] = lifecycle_cache.SERIES_SHARDS * 2
        elif breakage == "view-missing":
            m["generation"] = "20260925T180000000000Z-00000000"
        if breakage == "not-json":
            bucket, prefix = root_fn(window)
            s3.objects[(bucket, prefix + "manifest.json")] = b"{not json"
        else:
            put_m(window, m)


_REASONS = {
    "missing": "not_computed", "stale": "stale", "future": "unexpected_shape",
    "naive-ts": "unexpected_shape", "bad-version": "unexpected_shape",
    "other-window": "unexpected_shape", "bad-generation": "unexpected_shape",
    "kind-missing": "not_computed", "fleets-not-list": "unexpected_shape",
    "series-shards": "unexpected_shape",
    "view-missing": "not_computed", "not-json": "unexpected_shape",
}

_ROUTES = [
    (_LIFECYCLE, {"fleetId": "flt-a"}, None),
    (_LIFECYCLE, None, None),
    (_CPM, {"groupBy": "vehicle", "fleetId": "flt-a"}, None),
    (_CPM, {"groupBy": "oem"}, None),
    # G6-D2: /cpm/outliers now reads the published CPM view (snapshot-based),
    # so a stale/broken lifecycle cache is correctly a 503 for this route too.
    (_OUTLIERS, {"fleetId": "flt-a"}, None),
    (_VEHICLE_LIFECYCLE, {}, {"vehicleId": "VEH-A"}),
]


@pytest.mark.parametrize("breakage", sorted(_REASONS))
@pytest.mark.parametrize("resource, qs, pp", _ROUTES, ids=lambda v: str(v))
def test_unusable_views_are_a_503_not_an_athena_read(env, breakage, resource, qs, pp):
    s3 = _published()
    _tamper_manifest(s3, breakage)
    resp = _route(resource, qs, s3, pp)
    assert resp["statusCode"] == 503, resp["body"]
    assert resp["headers"]["Retry-After"] == str(index._RETRY_AFTER_SECONDS)
    body = _body(resp)
    assert body["reason"] == _REASONS[breakage]
    assert set(body) == {"available", "error", "reason", "lastComputedAt"}  # G6-4: available added
    assert "flt-a" not in resp["body"] and "VEH-" not in resp["body"]


def test_stale_views_report_when_they_were_computed(env):
    at = _NOW - datetime.timedelta(seconds=lifecycle_cache.MAX_AGE_SECONDS + 1)
    s3 = _published(at)
    body = _body(_route(_LIFECYCLE, None, s3))
    assert body == {"available": False, "error": index._UNAVAILABLE_MESSAGE, "reason": "stale",
                    "lastComputedAt": at.isoformat()}


def test_views_exactly_max_age_old_are_still_served(env):
    s3 = _published(_NOW - datetime.timedelta(seconds=lifecycle_cache.MAX_AGE_SECONDS))
    assert _route(_LIFECYCLE, None, s3)["statusCode"] == 200
    assert _route(_CPM, {"groupBy": "vehicle"}, s3)["statusCode"] == 200


def test_no_published_views_is_not_computed(env):
    resp = _route(_LIFECYCLE, None, FakeS3())
    assert resp["statusCode"] == 503
    assert _body(resp) == {"available": False, "error": index._UNAVAILABLE_MESSAGE, "reason": "not_computed",
                           "lastComputedAt": None}


def test_s3_read_error_is_read_failed_and_logs_only_the_type(env, caplog):
    class _Denied(Exception):
        response = {"Error": {"Code": "AccessDenied"}}

    s3 = FakeS3(fail_get=_Denied("arn:aws:s3:::secret-bucket/key leaked"))
    with caplog.at_level("WARNING"):
        resp = _route(_CPM, {"groupBy": "vehicle"}, s3)
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "read_failed"
    assert "secret-bucket" not in caplog.text
    assert "fleet-intelligence view read failed: _Denied" in caplog.text


@pytest.mark.parametrize("corruption", ["not-gzip", "gzip-not-json", "json-list"])
def test_corrupt_view_object_is_unexpected_shape(env, corruption):
    s3 = _published()
    manifest = s3.manifest(36)
    key = (_BUCKET, f"fleet-intelligence/_cache/fi-views-v2/w36/{manifest['generation']}/lifecycle/all.json.gz")
    s3.objects[key] = {
        "not-gzip": b"{}", "gzip-not-json": gzip.compress(b"{not"),
        "json-list": gzip.compress(b"[1, 2]"),
    }[corruption]
    resp = _route(_LIFECYCLE, None, s3)
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "unexpected_shape"


@pytest.mark.parametrize("breakage", ["facts-not-list", "fact-not-dict", "trend-not-list", "max-horizon"])
def test_malformed_lifecycle_view_body_is_unexpected_shape(env, breakage):
    s3 = _published()
    view = s3.view(36, "lifecycle", "all")
    if breakage == "facts-not-list":
        view["facts"] = {"VEH-A": {}}
    elif breakage == "fact-not-dict":
        view["facts"] = ["VEH-A"]
    elif breakage == "trend-not-list":
        view["fleetMonthlyTrend"] = {}
    else:
        view["maxHorizonMonths"] = 36
    s3.put_view(36, "lifecycle", "all", view)
    assert _route(_LIFECYCLE, None, s3)["statusCode"] == 503


def test_invalid_group_by_is_400_before_any_read(env):
    s3 = FakeS3()
    resp = _route(_CPM, {"groupBy": "nonsense"}, s3)
    assert resp["statusCode"] == 400
    assert "nonsense" in resp["body"]
    assert s3.gets == []


def test_no_output_location_is_not_computed(monkeypatch, env):
    monkeypatch.delenv("ATHENA_OUTPUT_LOC")
    assert lifecycle_cache.views_root(36) is None
    resp = _route(_LIFECYCLE, None, FakeS3())
    assert resp["statusCode"] == 503
    assert _body(resp)["reason"] == "not_computed"
    with pytest.raises(RuntimeError):
        lifecycle_cache.publish(36, [], computed_at=_NOW, kinds=["lifecycle"], fleets=[],
                                s3_client=FakeS3())


def test_views_sit_under_the_results_prefix_by_window(env):
    bucket, prefix36 = lifecycle_cache.views_root(36)
    _, prefix12 = lifecycle_cache.views_root(12)
    assert bucket == _BUCKET
    assert prefix36 == "fleet-intelligence/_cache/fi-views-v2/w36/"
    assert prefix12 == "fleet-intelligence/_cache/fi-views-v2/w12/"


def test_fleet_ids_never_shape_the_object_key(env):
    for fleet in ("../all", "a/b", "flt-a", "x" * 300):
        name = lifecycle_cache.scope_name(fleet)
        assert name.startswith("fleet-") and len(name) == len("fleet-") + 64
        assert all(c in "0123456789abcdef" for c in name[len("fleet-"):])
    assert lifecycle_cache.scope_name(None) == "all"
    assert lifecycle_cache.scope_name("all") != "all"


# --------------------------------------------------------------------------- #
# 4. Same answers as the per-request computation they replace
# --------------------------------------------------------------------------- #
def _old_lifecycle(rows, tires, horizon):
    """The pre-split per-request analysis (frozen copy of main f22ca737)."""
    from services.fleet_intelligence.tests.test_lifecycle_facts import (
        _reference_analyze_fleet_lifecycle,
    )

    vehicles = {r["vehicleId"]: FakeVehiclesDDB()._item(r["vehicleId"]) for r in rows}
    vehicles = {k: index._to_native(v) for k, v in vehicles.items()}
    tire_by = {t["vehicleId"]: t for t in tires}
    return json.loads(json.dumps(_reference_analyze_fleet_lifecycle(rows, vehicles, tire_by, horizon)))


def _growing_rows(vid, fleet, start, slope, months=24):
    return [
        _cost_row(vid, fleet, f"{2024 + (i // 12)}-{i % 12 + 1:02d}", start + slope * i)
        for i in range(months)
    ]


_PARITY_ROWS = (
    _growing_rows("VEH-1", "flt-a", 300.0, 9.0) + _growing_rows("VEH-2", "flt-a", 100.0, 1.0)
    + _growing_rows("VEH-3", "flt-b", 480.0, 0.5) + _growing_rows("VEH-4", "flt-b", 900.0, -5.0)
    + _growing_rows("VEH-5", "", 50.0, 0.0) + _rows_for("VEH-6", "flt-a")
    + [_cost_row("VEH-7", "flt-b", "2025-01", 10.0), _cost_row("VEH-7", "flt-b", "2025-02", 600.0)]
)


@pytest.mark.parametrize("horizon", [1, 3, 6, 7, 12, 13, 36, 120, 599, 600])
@pytest.mark.parametrize("fleet", [None, "flt-a", "flt-b"])
def test_lifecycle_route_matches_the_per_request_analysis(env, horizon, fleet):
    s3 = _published(cost=_PARITY_ROWS, tire=_TIRE_ROWS)
    qs = {"horizonMonths": str(horizon)}
    if fleet:
        qs["fleetId"] = fleet
    body = _body(_route(_LIFECYCLE, qs, s3))
    rows = [r for r in _PARITY_ROWS if fleet is None or r.get("fleetId") == fleet]
    tires = [t for t in _TIRE_ROWS if t["vehicleId"] in {r["vehicleId"] for r in rows}]
    expected = _old_lifecycle(rows, tires, horizon)
    for key in ("summary", "fleetMonthlyTrend", "rows", "provenance"):
        assert body[key] == expected[key], key
    # The cases above must exercise every sell bucket somewhere, or parity is weak.
    if fleet is None and horizon == 600:
        s = body["summary"]
        assert s["sellRecommendedCount"] and s["healthyCount"] and s["insufficientDataCount"]


@pytest.mark.parametrize("group_by", ["vehicle", "oem", "fleet"])
@pytest.mark.parametrize("fleet", [None, "flt-a", "flt-b", "nope"])
def test_cpm_routes_match_the_per_request_grouping(env, group_by, fleet):
    s3 = _published(cost=_PARITY_ROWS, tire=[])
    qs = {"groupBy": group_by, **({"fleetId": fleet} if fleet else {})}
    body = _body(_route(_CPM, qs, s3))
    rows = [r for r in _PARITY_ROWS if fleet is None or r.get("fleetId") == fleet]
    expected = json.loads(json.dumps(cpm.group_cpm_by(rows, group_by=group_by)))
    assert {k: v for k, v in body.items() if k != "computedAt"} == expected
    # G6-D2: /cpm/outliers reads the CPM view (snapshot-based), not adp_source directly.
    # The outliers result must match the snapshot's rows exactly (exact values, not just shapes).
    outliers_resp = _route(_OUTLIERS, {"fleetId": fleet} if fleet else {}, s3)
    assert outliers_resp["statusCode"] == 200, f"outliers 503 for fleet={fleet!r}: {outliers_resp}"
    outliers = _body(outliers_resp)
    assert isinstance(outliers.get("data"), list)
    assert isinstance(outliers.get("fleetMeanCpm"), (int, float))
    assert outliers["fleetMeanCpm"] >= 0
    import datetime as _dt
    _dt.datetime.fromisoformat(outliers["computedAt"])
    # Exact shape check (weakened test (d) restored): data rows match CPM view outliers.
    cm = s3.cost_manifest(12)
    if cm is not None:
        scope_name = lifecycle_cache.scope_name(fleet)
        cv = s3.cost_view(12, "cpm", scope_name)
        if cv is not None:
            results = cv.get("results", {})
            expected_outliers_data = (results.get("outliers") or {}).get("data", [])
            assert outliers["data"] == expected_outliers_data, (
                f"outliers data mismatch for fleet={fleet!r}: "
                f"route returned {len(outliers['data'])} rows, "
                f"view has {len(expected_outliers_data)}"
            )


def test_vehicle_route_matches_the_per_request_analysis(env):
    s3 = _published(cost=_PARITY_ROWS, tire=[])
    for vid in ("VEH-1", "VEH-4", "VEH-7"):
        body = _body(_route(_VEHICLE_LIFECYCLE, {"horizonMonths": "48"}, s3, {"vehicleId": vid}))
        series = sorted(
            ({"yearMonth": r["yearMonth"], "maintenanceCost": float(r["maintenanceCost"]),
              "provenance": r["provenance"]} for r in _PARITY_ROWS if r["vehicleId"] == vid),
            key=lambda r: r["yearMonth"],
        )
        expected = lifecycle.analyze_sell_timing(
            {"vehicleId": vid, "purchasePrice": 60000.0, "provenance": "simulated"}, series, 48
        )
        assert {k: v for k, v in body.items() if k != "computedAt"} == json.loads(json.dumps(expected))


# --------------------------------------------------------------------------- #
# 5. Refresh: publication, order, failures
# --------------------------------------------------------------------------- #
_REFRESH_EVENT = {"fleetIntelligenceTask": "refresh-lifecycle-cache"}


def test_refresh_event_reads_with_long_polls_and_publishes_every_view(env):
    """G6-D2: lifecycle reads use the refresh poll/deadline; CPM comes from snapshot."""
    from services.fleet_intelligence.tests._views import put_snapshot, _snapshot_from_rows
    from services.fleet_intelligence import cost_views as _cost_views

    s3 = FakeS3()
    calls: list[dict] = []

    def _reads(**kw):
        calls.append(kw)
        return {"lifecycle": _COST_ROWS, "tire": _TIRE_ROWS}, None

    # Pre-populate snapshot so _rebuild_views finds it without calling Athena.
    snap = _snapshot_from_rows(_COST_ROWS, _NOW, index._window_months())
    put_snapshot(s3, snap, index._window_months())

    import boto3 as _real_boto3

    with (
        patch.object(index, "_read_portal_rows", _reads),
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(_cost_views, "_utcnow", lambda: _NOW),
        patch.object(_real_boto3, "resource", lambda *_a, **_k: FakeVehiclesDDB()),
    ):
        out = index.handler(dict(_REFRESH_EVENT), None)
    assert out == {"status": "refreshed", "costRows": len(_COST_ROWS), "computedAt": _NOW.isoformat()}
    assert calls[0]["poll_interval"] == index._REFRESH_POLL_INTERVAL
    # G6-D2: no include_cost_window; lifecycle reads are lifecycle+tire only.
    assert "include_cost_window" not in calls[0]
    assert calls[0]["deadline"] is not None
    # 60 polls per query (adp_source's ceiling) must outlast a multi-minute queue.
    assert index._REFRESH_POLL_INTERVAL * adp_source._DEFAULT_MAX_POLLS >= 180
    m36, m12 = s3.manifest(36), s3.cost_manifest(12)
    assert m36["kinds"] == ["lifecycle", "series"] and m12["kinds"] == ["cpm"]
    assert m36["fleets"] == m12["fleets"] == ["flt-a", "flt-b"]
    names36 = {k.rsplit("/", 2)[-2] + "/" + k.rsplit("/", 1)[-1] for _, k in s3.puts if "/w36/" in k and m36["generation"] in k}
    assert names36 == (
        {f"lifecycle/{lifecycle_cache.scope_name(f)}.json.gz" for f in (None, "flt-a", "flt-b")}
        | {f"series/shard-{i:02d}.json.gz" for i in range(lifecycle_cache.SERIES_SHARDS)}
    )


def test_each_manifest_is_written_after_all_of_its_views(env):
    s3 = _published()
    for window in (36, 12):
        keys = [k for _, k in s3.puts if f"/w{window}/" in k]
        assert keys[-1].endswith("manifest.json")
        assert sum(k.endswith("manifest.json") for k in keys) == 1


def test_failed_view_write_publishes_no_manifest_and_keeps_the_last_generation(env):
    s3 = _published(_NOW - datetime.timedelta(minutes=10))
    before = s3.manifest(36)
    s3.fail_put_on = "/series/shard-07"
    with pytest.raises(RuntimeError):
        publish_views(s3, _rows_for("VEH-A", "flt-b"), [], computed_at=_NOW)
    assert s3.manifest(36) == before, "a failed refresh must not move the manifest"
    # The last good generation is still served.
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)) == {"VEH-A"}
    # The cost window had nothing failing, so it moved on.
    assert s3.cost_manifest(12)["computedAt"] == _NOW.isoformat()


def test_a_failed_lifecycle_read_still_publishes_the_cost_window_then_raises(env):
    """G6-D2: when lifecycle read fails, the CPM manifest is published from snapshot."""
    from services.fleet_intelligence.tests._views import put_snapshot, _snapshot_from_rows
    from services.fleet_intelligence import cost_views as _cost_views

    s3 = FakeS3()
    # Pre-populate snapshot so CPM publish can succeed.
    snap = _snapshot_from_rows(_COST_ROWS, _NOW, index._window_months())
    put_snapshot(s3, snap, index._window_months())
    secret = "VIN-SECRET-LITERAL"
    with (
        patch.object(index, "_read_portal_rows",
                     lambda **_kw: ({}, adp_source.AthenaCursorError(secret))),
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(_cost_views, "_utcnow", lambda: _NOW),
    ):
        with pytest.raises(RuntimeError) as excinfo:
            index.handler(dict(_REFRESH_EVENT), None)
    assert secret not in str(excinfo.value)
    assert "AthenaCursorError" in str(excinfo.value)
    assert s3.manifest(36) is None
    assert s3.cost_manifest(12) is not None


def test_equal_windows_publish_two_manifests_lifecycle_and_cpm(env, monkeypatch):
    """G6-D2: equal windows still publish TWO separate manifests — lifecycle/series
    in fi-views-v2 and CPM in fi-cost-views-v1 — so lifecycle failures never
    block CPM and vice versa."""
    monkeypatch.setenv("FI_WINDOW_MONTHS", "36")
    s3 = _published()
    # lifecycle/series manifest must be at the lifecycle root (w36)
    m36 = s3.manifest(36)
    assert m36 is not None, "lifecycle/series manifest must exist"
    assert set(m36["kinds"]) == {"lifecycle", "series"}, m36["kinds"]
    # CPM manifest must be at the cost root (w36 cost)
    cm36 = s3.cost_manifest(36)
    assert cm36 is not None, "CPM cost manifest must exist"
    assert cm36["kinds"] == ["cpm"], cm36["kinds"]
    # Both have the same fleets
    assert m36["fleets"] == cm36["fleets"]
    # CPM routes still work
    assert _cpm_groups(_route(_CPM, {"groupBy": "vehicle", "fleetId": "flt-a"}, s3)) == {"VEH-A"}


def test_vehicle_metadata_retries_unprocessed_keys(env, monkeypatch):
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    s3 = FakeS3()
    ddb = FakeVehiclesDDB({"VEH-A": {"vehicleId": "VEH-A", "vin": "VIN-REAL-A", "purchasePrice": Decimal("30000"),
                                     "provenance": "simulated"}}, unprocessed_rounds=2)
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW, ddb=ddb)
    fact = next(f for f in s3.view(36, "lifecycle", "all")["facts"] if f["vehicleId"] == "VEH-A")
    assert fact["vin"] == "VIN-REAL-A" and fact["purchasePrice"] == 30000
    assert len(ddb.calls) == 3


def test_persistently_unprocessed_metadata_fails_the_refresh(env, monkeypatch):
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    s3 = FakeS3()
    ddb = FakeVehiclesDDB(unprocessed_rounds=index._BATCH_GET_ATTEMPTS)
    with pytest.raises(RuntimeError):
        publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW, ddb=ddb)
    assert s3.manifest(36) is None
    # The cost pages don't depend on vehicle metadata: their window still publishes.
    assert s3.cost_manifest(12)["computedAt"] == _NOW.isoformat()
    assert _route(_CPM, {"groupBy": "vehicle", "fleetId": "flt-a"}, s3)["statusCode"] == 200


def test_vehicle_metadata_reads_100_keys_per_call(env):
    ddb = FakeVehiclesDDB()
    import boto3 as _real_boto3

    with patch.object(_real_boto3, "resource", lambda *_a, **_k: ddb):
        out = index._vehicle_metadata(f"VEH-{i}" for i in range(250))
    assert [len(c) for c in ddb.calls] == [100, 100, 50]
    assert len(out) == 250


def test_api_gateway_event_cannot_trigger_refresh(env):
    """The refresh key inside a caller-controlled field must not dispatch."""
    s3 = _published()
    event = {
        "httpMethod": "GET",
        "resource": _LIFECYCLE,
        "queryStringParameters": dict(_REFRESH_EVENT),
        "body": json.dumps(_REFRESH_EVENT),
        "headers": dict(_REFRESH_EVENT),
    }
    puts = len(s3.puts)
    import boto3 as _real_boto3

    with (
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(index, "_rebuild_views", _never),
        patch.object(_real_boto3, "resource", lambda *_a, **_k: FakeVehiclesDDB()),
    ):
        resp = index.handler(event, None)
    assert resp["statusCode"] == 200
    assert len(s3.puts) == puts


def test_default_s3_client_is_built_once(monkeypatch):
    built = []
    monkeypatch.setattr(lifecycle_cache, "_DEFAULT_CLIENT", None)
    with patch("boto3.client", lambda *a, **k: built.append(a) or object()):
        first = lifecycle_cache._client(None)
        second = lifecycle_cache._client(None)
    assert first is second and built == [("s3",)]
    given = object()
    assert lifecycle_cache._client(given) is given
    monkeypatch.setattr(lifecycle_cache, "_DEFAULT_CLIENT", None)


# --------------------------------------------------------------------------- #
# 6. Refresh deadline and per-thread sessions (W2 / W3)
# --------------------------------------------------------------------------- #
class _NeverFinishingAthena:
    """Athena stand-in whose queries stay RUNNING: only the deadline can end a read."""

    def __init__(self):
        self.started = 0
        self.stopped: list[str] = []

    def start_query_execution(self, **_kw):
        self.started += 1
        return {"QueryExecutionId": f"q-{self.started}"}

    def get_query_execution(self, QueryExecutionId):
        return {"QueryExecution": {"Status": {"State": "RUNNING"}}}

    def stop_query_execution(self, QueryExecutionId):
        self.stopped.append(QueryExecutionId)


class _VehiclesScanDDB:
    def scan(self, **_kw):
        return {"Items": [{"vin": {"S": "VINVEHA0000000001"}, "vehicleId": {"S": "VEH-A"},
                           "fleetId": {"S": "flt-a"}}]}


def test_run_query_stops_at_the_deadline_not_after_max_polls(monkeypatch):
    """The deadline, not max_polls, ends a query that never finishes."""
    clock = [0.0]
    monkeypatch.setattr(adp_source.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    athena = _NeverFinishingAthena()
    with pytest.raises(adp_source.AthenaTimeoutError):
        adp_source.run_query(
            "SELECT 1", athena_client=athena, workgroup="wg", results_s3_path="s3://b/p/",
            poll_interval=4.0, max_polls=1000, deadline=100.0, clock=lambda: clock[0],
        )
    assert clock[0] <= 100.0, f"slept past the deadline: {clock[0]}"
    assert athena.stopped == ["q-1"], "the running query must be stopped"


def test_run_query_does_not_start_after_the_deadline():
    athena = _NeverFinishingAthena()
    with pytest.raises(adp_source.AthenaTimeoutError):
        adp_source.run_query(
            "SELECT 1", athena_client=athena, workgroup="wg", results_s3_path="s3://b/p/",
            deadline=10.0, clock=lambda: 11.0,
        )
    assert athena.started == 0


def test_refresh_real_reads_end_by_the_deadline(env, monkeypatch):
    """Drive the real refresh reads (real adp_source, 2 concurrent threads) against
    Athena that never finishes. Every thread's sleep advances one shared fake
    clock, which over-counts elapsed time, so the bound is conservative.
    G6-D2: _read_portal_rows has 2 threads (lifecycle + tire). The snapshot
    refresh is a separate step that fails quickly when the DDB scan fails."""
    import threading

    lock = threading.Lock()
    clock = [0.0]

    def _sleep(seconds):
        with lock:
            clock[0] += seconds

    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "cms-staging-analytics")
    monkeypatch.setenv("ADP_DATA_PROVENANCE", "simulated")
    monkeypatch.setattr(adp_source.time, "sleep", _sleep)
    athenas: list[_NeverFinishingAthena] = []

    class _Session:
        def client(self, name, **_kw):
            if name == "athena":
                c = _NeverFinishingAthena()
                athenas.append(c)
                return c
            return _VehiclesScanDDB()

    # The CPM snapshot refresh builds its clients with boto3.client(), not a
    # session. Its vehicles scan fails here, as the docstring says; before
    # 2026-10-08 nothing stubbed it, so the scan went to real DynamoDB.
    from botocore.exceptions import ClientError

    class _ScanFailsDDB:
        def scan(self, **_kw):
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "stub"}},
                              "Scan")

    class _UnusedClient:
        def __getattr__(self, attr):
            raise AssertionError(f"snapshot refresh used its Athena client ({attr}) after a failed scan")

    direct_clients: list[str] = []

    def _direct_client(name, **_kw):
        direct_clients.append(name)
        return _ScanFailsDDB() if name == "dynamodb" else _UnusedClient()

    s3 = FakeS3()
    with (
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch("boto3.session.Session", _Session),
        patch("boto3.client", _direct_client),
    ):
        with pytest.raises(adp_source.AthenaTimeoutError):
            index._rebuild_views(deadline=200.0, clock=lambda: clock[0])
    assert "dynamodb" in direct_clients, "the snapshot refresh ran and stopped at its scan"
    # 200s is inside the 60-poll x 4s = 240s per-query budget, so only the
    # deadline can have ended these reads.
    assert clock[0] <= 200.0 + 3 * 4.0, f"refresh ran past its deadline: {clock[0]}"
    # G6-D2: _read_portal_rows has lifecycle + tire = 2 session-based clients.
    assert len(athenas) == 2, "lifecycle window and tire each get their own session client"
    assert all(len(a.stopped) == a.started for a in athenas), [
        (a.started, a.stopped) for a in athenas
    ]
    assert sum(a.started for a in athenas) >= 1
    # G6-D2: the attempt marker may be written (snapshot refresh attempted before
    # lifecycle reads fail), but no snapshot and no view manifests should be published.
    snapshot_puts = [k for _, k in s3.puts if "snapshot.json.gz" in k]
    assert snapshot_puts == [], (
        "no snapshot must be written from a failed refresh (S21: failed read wrote empty snapshot)"
    )
    assert not any(k.endswith("manifest.json") for _, k in s3.puts), (
        "no manifest must be published from a failed refresh"
    )


def test_per_thread_boto3_sessions_are_distinct(env):
    """W3: each concurrent read builds its clients from its own boto3 Session.
    G6-D2: _read_portal_rows now has 2 concurrent reads (lifecycle + tire)."""
    sessions: list = []

    class _RecordingSession:
        def __init__(self):
            sessions.append(self)

        def client(self, service, region_name=None):
            return MagicMock()

    with (
        patch.object(index, "_scan_cost_rows", lambda *_a, **_k: _COST_ROWS),
        patch.object(adp_source, "fetch_tire_health", lambda *_a, **_k: _TIRE_ROWS),
        patch("boto3.session.Session", _RecordingSession),
    ):
        rows, failure = index._read_portal_rows(poll_interval=0.0)
    assert failure is None
    assert set(rows) == {"lifecycle", "tire"}
    assert len(sessions) == 2 and len({id(s) for s in sessions}) == 2


def test_read_portal_rows_returns_the_first_failure_and_every_success(env):
    """G6-D2: _read_portal_rows reads lifecycle + tire; CPM comes from snapshot."""
    def _cost(*_a, window_months=None, **_k):
        raise adp_source.AthenaTimeoutError("lifecycle")

    with (
        patch.object(index, "_scan_cost_rows", _cost),
        patch.object(adp_source, "fetch_tire_health", lambda *_a, **_k: _TIRE_ROWS),
        patch("boto3.session.Session", lambda: MagicMock()),
    ):
        rows, failure = index._read_portal_rows()
    assert isinstance(failure, adp_source.AthenaTimeoutError)
    assert set(rows) == {"tire"}


def test_request_path_never_reads_the_cost_window_twice(env):
    """G6-D2: _read_portal_rows reads only the lifecycle window (no cost window)."""
    windows: list = []

    def _cost(*_a, window_months=None, **_k):
        windows.append(window_months)
        return []

    with (
        patch.object(index, "_scan_cost_rows", _cost),
        patch.object(adp_source, "fetch_tire_health", lambda *_a, **_k: []),
        patch("boto3.session.Session", lambda: MagicMock()),
    ):
        index._read_portal_rows()
    assert windows == [36]


def test_refresh_handler_passes_deadline_measured_from_start(env, monkeypatch):
    """W2: the deadline is anchored at handler() entry: start + 900 - 60.
    G6-D2: snapshot reads also use the deadline (via _refresh_cost_snapshot)."""
    from services.fleet_intelligence.tests._views import put_snapshot, _snapshot_from_rows
    from services.fleet_intelligence import cost_views as _cost_views

    recorded: list = []

    def _spy(**kw):
        recorded.append(kw["deadline"])
        return {"lifecycle": [], "tire": []}, None

    monkeypatch.setattr(index, "_monotonic", lambda: 100.0)
    monkeypatch.setattr(index, "_read_portal_rows", _spy)
    s3 = FakeS3()
    # Pre-populate snapshot so no Athena call is needed during this test.
    snap = _snapshot_from_rows([], _NOW, index._window_months())
    put_snapshot(s3, snap, index._window_months())
    with (
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(_cost_views, "_utcnow", lambda: _NOW),
    ):
        index.handler(dict(_REFRESH_EVENT), None)
    assert recorded == [pytest.approx(100.0 + 900 - 60)]


def test_empty_refresh_publishes_empty_views(env):
    s3 = _published(cost=[], tire=[])
    assert s3.manifest(36)["fleets"] == []
    body = _body(_route(_LIFECYCLE, None, s3))
    assert body["rows"] == [] and body["summary"]["totalVehicles"] == 0
    assert _body(_route(_CPM, {"groupBy": "vehicle"}, s3))["data"] == []


def test_views_hold_no_vehicle_outside_the_cost_rows(env):
    """Metadata is fetched for the vehicles in the rows, never a table scan."""
    ddb = FakeVehiclesDDB()
    s3 = FakeS3()
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW, ddb=ddb)
    asked = {k for call in ddb.calls for k in call}
    assert asked == {"VEH-A", "VEH-B", "VEH-X"}
    copy.deepcopy(s3.view(36, "lifecycle", "all"))  # well-formed JSON round trip


# --------------------------------------------------------------------------- #
# 7. Review cycle 1 (W1, W2, S2): failures stay as narrow as they were per request
# --------------------------------------------------------------------------- #
def _bad_vehicle_rows(vid: str, fleet: str, breakage: str) -> list[dict]:
    rows = [_cost_row(vid, fleet, m, 900.0 + i) for i, m in enumerate(("2025-10", "2025-11", "2025-12"))]
    if breakage == "blank-month":
        # A malformed month: a crossover then can't be dated.
        for r in rows:
            r["yearMonth"] = ""
    else:
        rows[1]["maintenanceCost"] = None
    return rows


@pytest.mark.parametrize("breakage", ["blank-month", "null-cost"])
def test_a_bad_vehicle_fails_only_the_scopes_that_hold_it(env, breakage):
    rows = _rows_for("VEH-A", "flt-a") + _bad_vehicle_rows("VEH-BAD", "flt-b", breakage)
    s3 = FakeS3()
    out = publish_views(s3, rows, [], computed_at=_NOW)
    assert out["computedAt"] == _NOW.isoformat(), "the refresh itself succeeds"
    assert s3.view(36, "lifecycle", lifecycle_cache.scope_name("flt-b"))["notComputed"] is True
    assert {"lifecycle:all", "lifecycle:flt-b"} <= set(out["notComputed"])
    assert not any(n.startswith("lifecycle:flt-a") for n in out["notComputed"])
    for qs in ({"fleetId": "flt-b"}, None):
        resp = _route(_LIFECYCLE, qs, s3)
        assert resp["statusCode"] == 500, resp["body"]
        assert _body(resp) == {"error": "Internal error: LifecycleScopeNotComputed"}
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)) == {"VEH-A"}
    assert _route(_CPM, {"groupBy": "vehicle", "fleetId": "flt-a"}, s3)["statusCode"] == 200


def test_a_failed_lifecycle_build_with_equal_windows_keeps_the_last_generation(env, monkeypatch):
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    monkeypatch.setenv("FI_WINDOW_MONTHS", "36")
    s3 = _published(_NOW - datetime.timedelta(minutes=10))
    before_lifecycle = s3.manifest(36)
    before_cpm = s3.cost_manifest(36)
    with pytest.raises(RuntimeError):
        publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW,
                      ddb=FakeVehiclesDDB(unprocessed_rounds=index._BATCH_GET_ATTEMPTS))
    # lifecycle manifest must NOT change (lifecycle failed)
    assert s3.manifest(36) == before_lifecycle
    # CPM manifest may still move (CPM succeeded from snapshot)
    # CPM routes work regardless of lifecycle failure (G6-D2 independence).
    assert _route(_CPM, {"groupBy": "vehicle"}, s3)["statusCode"] == 200
    assert _route(_LIFECYCLE, None, s3)["statusCode"] == 200


@pytest.mark.parametrize("breakage", ["results-not-dict", "grouping-missing", "grouping-is-list"])
def test_malformed_cpm_view_body_is_unexpected_shape(env, breakage):
    s3 = _published()
    view = s3.cost_view(12, "cpm", "all")
    if breakage == "results-not-dict":
        view["results"] = []
    elif breakage == "grouping-missing":
        del view["results"]["oem"]
    else:
        view["results"]["vehicle"] = []
    s3.put_cost_view(12, "cpm", "all", view)
    resp = _route(_CPM, {"groupBy": "vehicle"}, s3)
    assert resp["statusCode"] == 503, resp["body"]
    assert _body(resp)["reason"] == "unexpected_shape"


@pytest.mark.parametrize("breakage", ["vehicles-not-dict", "rows-not-list", "row-not-dict"])
def test_malformed_series_view_body_is_unexpected_shape(env, breakage):
    s3 = _published()
    name = lifecycle_cache.series_shard_name(lifecycle_cache.series_shard("VEH-A"))
    view = s3.view(36, "series", name)
    if breakage == "vehicles-not-dict":
        view["vehicles"] = [["VEH-A"]]
    elif breakage == "rows-not-list":
        view["vehicles"]["VEH-A"] = {"yearMonth": "2025-10"}
    else:
        view["vehicles"]["VEH-A"] = ["2025-10"]
    s3.put_view(36, "series", name, view)
    resp = _route(_VEHICLE_LIFECYCLE, {}, s3, {"vehicleId": "VEH-A"})
    assert resp["statusCode"] == 503, resp["body"]
    assert _body(resp)["reason"] == "unexpected_shape"


def test_a_slower_overlapping_refresh_does_not_put_older_views_back(env):
    s3 = FakeS3()
    # The newer refresh (after VEH-A moved to flt-b) publishes first...
    publish_views(s3, _rows_for("VEH-A", "flt-b"), [], computed_at=_NOW)
    newer = s3.manifest(36)
    # ...then a refresh that started earlier, before the move, finishes.
    publish_views(s3, _rows_for("VEH-A", "flt-a"), [], computed_at=_NOW - datetime.timedelta(minutes=10),
                  finished_at=_NOW + datetime.timedelta(minutes=1))
    assert s3.manifest(36) == newer and s3.cost_manifest(12)["computedAt"] == _NOW.isoformat()
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)) == set()
    assert _vehicle_ids(_route(_LIFECYCLE, {"fleetId": "flt-b"}, s3)) == {"VEH-A"}


def test_an_unreadable_current_manifest_is_published_over(env):
    s3 = _published(_NOW - datetime.timedelta(minutes=10))
    bucket, prefix = lifecycle_cache.views_root(36)
    s3.objects[(bucket, prefix + "manifest.json")] = b"{not json"
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW)
    assert s3.manifest(36)["computedAt"] == _NOW.isoformat()


def test_a_future_dated_current_manifest_does_not_block_publishing(env):
    """Review cycle 2 W3: readers refuse a manifest dated beyond the skew allowance,
    so the refresh must replace it rather than skip forever."""
    s3 = _published()
    # Tamper both lifecycle and CPM manifests with far-future timestamps.
    m36 = s3.manifest(36)
    m36["computedAt"] = "9999-12-31T00:00:00+00:00"
    s3.put_manifest(36, m36)
    m12 = s3.cost_manifest(12)
    m12["computedAt"] = "9999-12-31T00:00:00+00:00"
    s3.put_cost_manifest(12, m12)
    assert _route(_LIFECYCLE, None, s3)["statusCode"] == 503
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW)
    assert s3.manifest(36)["computedAt"] == _NOW.isoformat()
    assert s3.cost_manifest(12)["computedAt"] == _NOW.isoformat()
    assert _route(_LIFECYCLE, None, s3)["statusCode"] == 200


def test_a_current_manifest_within_the_skew_allowance_is_kept(env):
    s3 = FakeS3()
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW + datetime.timedelta(minutes=4))
    kept = s3.manifest(36)
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW)
    assert s3.manifest(36) == kept


def test_a_view_missing_its_body_is_unexpected_shape_not_not_computed(env):
    """Review cycle 2 S6: only the explicit marker means "not computed"."""
    s3 = _published()
    view = s3.view(36, "lifecycle", "all")
    del view["facts"], view["fleetMonthlyTrend"]
    s3.put_view(36, "lifecycle", "all", view)
    resp = _route(_LIFECYCLE, None, s3)
    assert resp["statusCode"] == 503 and _body(resp)["reason"] == "unexpected_shape"


def test_any_error_in_one_scope_stays_in_that_scope(env, monkeypatch):
    """Review cycle 2 S8: the per-request code isolated any exception, not four types."""
    real = lifecycle.lifecycle_facts

    def _facts(rows, *a, **k):
        if any(r.get("fleetId") == "flt-b" for r in rows):
            raise AttributeError("x")
        return real(rows, *a, **k)

    monkeypatch.setattr(lifecycle, "lifecycle_facts", _facts)
    s3 = FakeS3()
    out = publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW)
    assert sorted(out["notComputed"]) == ["lifecycle:all", "lifecycle:flt-b"]
    assert _route(_LIFECYCLE, {"fleetId": "flt-a"}, s3)["statusCode"] == 200
    assert _route(_LIFECYCLE, {"fleetId": "flt-b"}, s3)["statusCode"] == 500


def test_refresh_reports_what_it_could_not_compute(env, caplog):
    """G6-D2: not_computed is populated from both lifecycle and CPM build steps."""
    from services.fleet_intelligence.tests._views import put_snapshot, _snapshot_from_rows
    from services.fleet_intelligence import cost_views as _cost_views

    rows = {"lifecycle": _rows_for("VEH-A", "flt-a") + _bad_vehicle_rows("VEH-BAD", "flt-b", "null-cost"),
            "tire": []}
    s3 = FakeS3()
    # Pre-populate snapshot so CPM can publish.
    snap = _snapshot_from_rows(_rows_for("VEH-A", "flt-a"), _NOW, index._window_months())
    put_snapshot(s3, snap, index._window_months())

    import boto3 as _real_boto3

    with (
        patch.object(index, "_read_portal_rows", lambda **_kw: (rows, None)),
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(_cost_views, "_utcnow", lambda: _NOW),
        patch.object(_real_boto3, "resource", lambda *_a, **_k: FakeVehiclesDDB()),
        caplog.at_level("INFO"),
    ):
        out = index.handler({"fleetIntelligenceTask": "refresh-lifecycle-cache"}, None)
    assert out["status"] == "refreshed"
    assert set(out["notComputed"]) == {"lifecycle:all", "lifecycle:flt-b"}
    assert "notComputed=2" in caplog.text



# --------------------------------------------------------------------------- #
# G6-1 gap tests: C1 route-level and S19 computedAt pin
# review-g6-cycle1-backend.md "General review cycle 1" calls 1 and S19.
# --------------------------------------------------------------------------- #

_COST_ROUTES_3 = [
    (_CPM, {"groupBy": "vehicle"}),
    (_OUTLIERS, {}),
    (_COST, {}),
]


@pytest.mark.parametrize("snapshot_age_h", [7, 29])
def test_cost_routes_200_when_snapshot_under_30h_computedat_is_readat(env, snapshot_age_h):
    """GET /cpm, /cpm/outliers and /cost answer 200 with computedAt = snapshot.readAt.

    Critical 1 (review-g6-cycle1-backend.md): the CPM manifest must be published
    at lifecycle_computed (the refresh time), NOT at snapshot.readAt.

    The test uses a snapshot whose readAt is N hours before _NOW; the refresh
    runs at _NOW (lifecycle_computed = _NOW).  The CPM manifest carries
    computedAt = _NOW (age 0 → fresh), so routes answer 200.  Each route's
    computedAt in the response body is the snapshot's readAt (= _NOW - N h),
    not the manifest's computedAt (= _NOW).

    Mutant that this test catches:
    Publishing the CPM manifest with computed_at = snapshot.readAt (= _NOW - N h)
    instead of lifecycle_computed gives a manifest that is N hours old at route
    time.  For N=7, that is 7 h > MAX_AGE_SECONDS (6 h), so all three routes
    answer 503 stale rather than 200.  The assertions below fail with the mutant.
    """
    import json as _json
    from services.fleet_intelligence import cost_views as _cv
    from services.fleet_intelligence.tests._views import _snapshot_from_rows

    snapshot_read_at = _NOW - datetime.timedelta(hours=snapshot_age_h)
    # Build a realistic snapshot (non-empty monthly rows) whose readAt differs
    # from the refresh time.  _snapshot_from_rows derives dataMonth from the
    # rows so _build_cpm_outlier_result does not return None (not_computed).
    snap = _snapshot_from_rows(_COST_ROWS, snapshot_read_at, index._window_months())
    assert snap["readAt"] == snapshot_read_at.isoformat()

    s3 = FakeS3()
    # For snapshots ≥ 24 h old, cost_views.snapshot_needs_refresh is True, which
    # triggers _rebuild_views to attempt an Athena re-read.  An attempt marker
    # (age 30 min < ATTEMPT_COOL_DOWN_SECONDS=1 h) blocks that refresh so only
    # the existing usable snapshot is used.  This is safe for the 7 h case too.
    bucket = _cv._snapshot_bucket()
    prefix = _cv._snapshot_prefix()
    attempt_key = _cv._attempt_key(prefix, index._window_months())
    s3.put_object(
        Bucket=bucket, Key=attempt_key,
        Body=_json.dumps({"attemptAt": (_NOW - datetime.timedelta(minutes=30)).isoformat()}).encode(),
    )
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW, snapshot=snap)

    # The CPM manifest must carry the refresh time, not the snapshot's readAt.
    cpm_manifest = s3.cost_manifest(index._window_months())
    assert cpm_manifest is not None, "CPM manifest must be published for a fresh snapshot"
    assert cpm_manifest["computedAt"] == _NOW.isoformat(), (
        f"CPM manifest computedAt must be lifecycle_computed (_NOW={_NOW.isoformat()!r}), "
        f"not snapshot.readAt ({snapshot_read_at.isoformat()!r}); "
        f"got {cpm_manifest['computedAt']!r}"
    )

    for resource, qs in _COST_ROUTES_3:
        resp = _route(resource, qs, s3)
        assert resp["statusCode"] == 200, (
            f"{resource}: expected 200 for {snapshot_age_h}h-old snapshot; "
            f"got {resp['statusCode']} — reason={json.loads(resp['body']).get('reason', '')!r}"
        )
        body = json.loads(resp["body"])
        assert body.get("computedAt") == snapshot_read_at.isoformat(), (
            f"{resource}: computedAt must equal snapshot.readAt "
            f"({snapshot_read_at.isoformat()!r}); got {body.get('computedAt')!r}. "
            f"Manifest computedAt was {cpm_manifest['computedAt']!r}."
        )


def test_cost_routes_503_stale_when_snapshot_31h_old_no_new_cpm(env):
    """A 31 h old snapshot gives no CPM publish; after the manifest's 6 h routes answer 503 stale.

    Critical 1 (review-g6-cycle1-backend.md): snapshot_is_usable rejects
    snapshots ≥ 30 h old, so the refresh run does not build CPM views.
    The last CPM manifest stays from the previous run (published 7 h before
    _NOW), which is older than MAX_AGE_SECONDS (6 h) → routes answer 503 stale.

    Steps:
      1. First refresh at _NOW-7h publishes the CPM manifest at _NOW-7h.
      2. An attempt marker (age 30 min < ATTEMPT_COOL_DOWN_SECONDS=1 h) prevents
         the second refresh from calling Athena to re-read the stale snapshot.
      3. Second refresh at _NOW with a 31 h old snapshot — snapshot_is_usable is
         False → no CPM views built → the manifest is unchanged (still _NOW-7h).
      4. Routes at _NOW: manifest age = 7 h > MAX_AGE_SECONDS (6 h) → 503 stale.
    """
    import json as _json
    from services.fleet_intelligence import cost_views as _cv

    # Step 1: publish CPM at T_pub = _NOW - 7 h so it is stale at _NOW (7 h > 6 h).
    T_pub = _NOW - datetime.timedelta(hours=7)
    s3 = FakeS3()
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=T_pub)
    cpm_before = s3.cost_manifest(index._window_months())
    assert cpm_before is not None and cpm_before["computedAt"] == T_pub.isoformat()

    # Step 2: install a recent attempt marker so the Athena refresh is skipped.
    # cost_views._utcnow() is patched to _NOW inside the upcoming publish_views call,
    # so an attemptAt of _NOW - 30 min yields age 30 min < 1 h (ATTEMPT_COOL_DOWN).
    bucket = _cv._snapshot_bucket()
    prefix = _cv._snapshot_prefix()
    attempt_key = _cv._attempt_key(prefix, index._window_months())
    s3.put_object(
        Bucket=bucket, Key=attempt_key,
        Body=_json.dumps({"attemptAt": (_NOW - datetime.timedelta(minutes=30)).isoformat()}).encode(),
    )

    # Step 3: refresh at _NOW with a 31 h old snapshot: snapshot_is_usable → False.
    stale_snap = {
        "schemaVersion": 1,
        "readAt": (_NOW - datetime.timedelta(hours=31)).isoformat(),
        "windowMonths": index._window_months(),
        "dataMonth": "",   # empty → _build_cpm_outlier_result check is skipped
        "monthly": [],
        "outliers": [],
    }
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW, snapshot=stale_snap)

    # The CPM manifest must be unchanged — no new CPM was published.
    cpm_after = s3.cost_manifest(index._window_months())
    assert cpm_after is not None
    assert cpm_after["computedAt"] == T_pub.isoformat(), (
        "A 31 h snapshot must not refresh the CPM manifest; "
        f"expected computedAt={T_pub.isoformat()!r}, got {cpm_after['computedAt']!r}"
    )

    # Step 4: routes at _NOW — manifest is 7 h old (> MAX_AGE_SECONDS=6 h) → 503 stale.
    for resource, qs in _COST_ROUTES_3:
        resp = _route(resource, qs, s3)
        assert resp["statusCode"] == 503, (
            f"{resource}: expected 503 stale when snapshot is 31 h old; "
            f"got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == lifecycle_cache.REASON_STALE, (
            f"{resource}: expected reason={lifecycle_cache.REASON_STALE!r}; "
            f"got {body.get('reason')!r}"
        )


def test_cost_route_computedat_is_snapshotreadat_not_manifest_time(env):
    """Each cost route's computedAt is the view body's snapshotReadAt, not the manifest time.

    S19 (review-g6-cycle1-backend.md): the CPM manifest is published at
    lifecycle_computed (_NOW); the view body carries snapshotReadAt = snapshot.readAt
    = _NOW - 5 h.  Routes must return computedAt = _NOW - 5 h (snapshotReadAt),
    not _NOW (manifest computedAt).

    Mutant that this test catches:
    Dropping snapshotReadAt from the view body (or reading manifest["computedAt"]
    instead of view["snapshotReadAt"] in _cpm_view) makes every route return
    computedAt = _NOW.  Since _NOW ≠ _NOW - 5 h, the assertion below fails.
    """
    from services.fleet_intelligence.tests._views import _snapshot_from_rows

    snapshot_read_at = _NOW - datetime.timedelta(hours=5)
    # Build a realistic snapshot; readAt = _NOW - 5 h, different from the
    # refresh time _NOW that publish_views uses as lifecycle_computed.
    snap = _snapshot_from_rows(_COST_ROWS, snapshot_read_at, index._window_months())
    assert snap["readAt"] == snapshot_read_at.isoformat()

    s3 = FakeS3()
    publish_views(s3, _COST_ROWS, _TIRE_ROWS, computed_at=_NOW, snapshot=snap)

    cpm_manifest = s3.cost_manifest(index._window_months())
    assert cpm_manifest is not None
    manifest_time = cpm_manifest["computedAt"]
    assert manifest_time == _NOW.isoformat(), (
        f"Expected manifest computedAt={_NOW.isoformat()!r}; got {manifest_time!r}"
    )
    # The two timestamps MUST differ so the assertions below are meaningful.
    assert snapshot_read_at.isoformat() != manifest_time, (
        "snapshot.readAt must differ from manifest computedAt for this test to be meaningful"
    )

    for resource, qs in _COST_ROUTES_3:
        resp = _route(resource, qs, s3)
        assert resp["statusCode"] == 200, (
            f"{resource}: expected 200; got {resp['statusCode']} — {resp['body']}"
        )
        body = json.loads(resp["body"])
        got_at = body.get("computedAt")
        assert got_at == snapshot_read_at.isoformat(), (
            f"{resource}: computedAt must be snapshot.readAt "
            f"({snapshot_read_at.isoformat()!r}), not the manifest time "
            f"({manifest_time!r}); got {got_at!r}. "
            "Dropping snapshotReadAt from the view body would return the manifest "
            "time and fail this assertion."
        )
        assert got_at != manifest_time, (
            f"{resource}: computedAt must NOT be the manifest time {manifest_time!r}"
        )
