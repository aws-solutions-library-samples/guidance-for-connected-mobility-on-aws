"""GET /cpm?groupBy=model: cost per mile for each vehicle model.

Issue ``issues/2026-10-28-cpm-by-oem-shows-one-bar/``. The Cost per mile page's
"CPM by OEM" panel grouped on ``make``, and every managed car is a Meridian, so it
showed one bar. ``groupBy=model`` groups on the ``model`` column the ADP view
``adp_{stage}_fleet_cost.vehicle_cost_monthly`` already carries (from
``adp_{stage}_dimensions.vins``). ``groupBy=oem`` keeps working.

Covered here: the grouping itself, the monthly reader's SQL and row shape, the
snapshot refresh rule for a snapshot written before rows carried ``model``, the
view builder, and the route (fleet scope unchanged, old views answer 503).
"""
from __future__ import annotations

import datetime
import json
import os
import re
from unittest.mock import patch

import pytest

from services.fleet_intelligence import adp_source, cost_views, cpm, index, lifecycle_cache
from services.fleet_intelligence.tests._views import FakeS3, publish_views
from services.fleet_intelligence.tests.test_cost_source import (
    _COMMON_ENV,
    _SNAPSHOT_ENV,
    _athena_stub,
    _ddb_stub,
)

_ROUTE = "/api/v1/fleet-intelligence/cpm"
_NOW = datetime.datetime(2026, 10, 5, 12, 0, tzinfo=datetime.timezone.utc)
# The snapshot left ADP two hours before the refresh, so a body's computedAt
# (the snapshot's readAt) can be told from the refresh time.
_READ_AT = _NOW - datetime.timedelta(hours=2)
_DATA_MONTH = "2026-09"
_PREV_MONTH = "2026-08"

_ADMIN = {"cognito:groups": "platform-admin", "sub": "usr-admin"}


def _operator(*fleets):
    return {"cognito:groups": "fleet-operator", "custom:fleetIds": ",".join(fleets), "sub": "usr-op"}


# --------------------------------------------------------------------------- #
# Fixtures (explicit literals; every car is a Meridian, models differ)
# --------------------------------------------------------------------------- #

def _monthly_row(vid, fid, ym, model, cost, miles, *, with_model=True):
    row = {
        "vin": f"VIN-{vid}", "vehicle_id": vid, "fleet_id": fid, "year_month": ym,
        "make": "Meridian",
        "energy_cost": cost, "maintenance_cost": 0.0, "lease_cost": 0.0, "insurance_cost": 0.0,
        "total_cost": cost, "cost_per_mile": cost / miles, "miles": miles,
        "provenance": "simulated",
    }
    if with_model:
        row["model"] = model
    return row


def _monthly(with_model=True):
    """flt-a: two Azimuths (one over two months) and a Trailwind; flt-b: a Zephyr.

    flt-a by model: Azimuth (600 + 400 + 300) / 3,000 mi, 2 vehicles;
                    Trailwind 900 / 500 mi, 1 vehicle.
    """
    return [
        _monthly_row("VEH-A1", "flt-a", _PREV_MONTH, "Azimuth", 600.0, 1000.0, with_model=with_model),
        _monthly_row("VEH-A1", "flt-a", _DATA_MONTH, "Azimuth", 400.0, 1000.0, with_model=with_model),
        _monthly_row("VEH-A3", "flt-a", _DATA_MONTH, "Azimuth", 300.0, 1000.0, with_model=with_model),
        _monthly_row("VEH-A2", "flt-a", _DATA_MONTH, "Trailwind", 900.0, 500.0, with_model=with_model),
        _monthly_row("VEH-B1", "flt-b", _DATA_MONTH, "Zephyr", 100.0, 1000.0, with_model=with_model),
    ]


def _snapshot(with_model=True):
    return {
        "schemaVersion": cost_views.SCHEMA_VERSION, "readAt": _READ_AT.isoformat(),
        "windowMonths": 12, "dataMonth": _DATA_MONTH,
        "monthly": _monthly(with_model), "outliers": [], "energy": [],
    }


def _never(*_a, **_k):
    raise AssertionError("an Athena read happened")


def _published(snap) -> FakeS3:
    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", _never), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", _never), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", _never):
        publish_views(s3, [], [], computed_at=_NOW, snapshot=snap)
    return s3


def _call(s3, qs, claims, route=_ROUTE):
    event = {
        "httpMethod": "GET", "resource": route, "path": route,
        "queryStringParameters": qs, "pathParameters": {}, "body": None,
        "requestContext": {"authorizer": {"claims": claims}},
    }
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(lifecycle_cache, "_client", lambda _c: s3), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
         patch.object(adp_source, "run_query", _never):
        resp = index.handler(event, None)
    return resp["statusCode"], json.loads(resp["body"])


def _by_group(body):
    return {row["group"]: row for row in body["data"]}


# --------------------------------------------------------------------------- #
# cpm.group_cpm_by(..., "model")
# --------------------------------------------------------------------------- #

_CAMEL_ROWS = [
    {"vehicleId": "VEH-1", "yearMonth": "2026-09", "make": "Meridian", "model": "Azimuth",
     "maintenanceCost": 100.0, "fuelCost": 100.0, "totalMiles": 1000.0, "provenance": "simulated"},
    {"vehicleId": "VEH-2", "yearMonth": "2026-09", "make": "Meridian", "model": "Azimuth",
     "maintenanceCost": 50.0, "fuelCost": 50.0, "totalMiles": 1000.0, "provenance": "simulated"},
    {"vehicleId": "VEH-3", "yearMonth": "2026-09", "make": "Meridian", "model": "Trailwind",
     "maintenanceCost": 300.0, "fuelCost": 300.0, "totalMiles": 1000.0, "provenance": "simulated"},
]


def test_model_grouping_gives_one_entry_per_model_when_every_car_has_one_make():
    result = cpm.group_cpm_by(_CAMEL_ROWS, group_by="model")
    assert result["groupBy"] == "model"
    groups = {row["group"]: row for row in result["data"]}
    assert set(groups) == {"Azimuth", "Trailwind"}
    assert groups["Azimuth"]["cpm"] == pytest.approx(300.0 / 2000.0)
    assert groups["Azimuth"]["totalCost"] == pytest.approx(300.0)
    assert groups["Azimuth"]["totalMiles"] == pytest.approx(2000.0)
    assert groups["Azimuth"]["vehicleCount"] == 2
    assert groups["Trailwind"]["cpm"] == pytest.approx(0.6)
    assert groups["Trailwind"]["vehicleCount"] == 1
    assert result["provenance"] == "simulated"


def test_oem_grouping_still_groups_on_make():
    result = cpm.group_cpm_by(_CAMEL_ROWS, group_by="oem")
    assert [row["group"] for row in result["data"]] == ["Meridian"]
    assert result["data"][0]["vehicleCount"] == 3


def test_model_grouping_refuses_a_row_without_model():
    rows = [dict(_CAMEL_ROWS[0])]
    del rows[0]["model"]
    with pytest.raises(ValueError, match="'model'"):
        cpm.group_cpm_by(rows, group_by="model")


def test_validate_group_by_accepts_model_and_keeps_the_others():
    for value in ("model", "oem", "fleet", "vehicle"):
        cpm.validate_group_by(value)
    with pytest.raises(cpm.InvalidGroupByError):
        cpm.validate_group_by("modelYear")


# --------------------------------------------------------------------------- #
# Reader: adp_source.fetch_vehicle_cost_monthly carries the view's model
# --------------------------------------------------------------------------- #

_MONTHLY_COLUMNS = [
    "vin", "year_month", "energy_cost", "maintenance_cost", "lease_cost",
    "insurance_cost", "total_cost", "cost_per_mile", "miles", "make", "model",
]


def _read(rows):
    athena = _athena_stub(columns=_MONTHLY_COLUMNS, rows=rows)
    ddb = _ddb_stub({"MRD0000000001": ("VEH-001", "flt-A"), "MRD0000000002": ("VEH-002", "flt-A")})
    with patch.dict(os.environ, _COMMON_ENV):
        out = adp_source.fetch_vehicle_cost_monthly(
            "flt-A", athena_client=athena, ddb_client=ddb, poll_interval=0)
    return out, athena.start_query_execution.call_args.kwargs["QueryString"]


def test_monthly_reader_selects_model_from_the_cost_view_itself():
    """The view's own model column: no second join, and Unknown for a null like make."""
    _rows, sql = _read([])
    assert re.search(r"COALESCE\(\s*m\.model\s*,\s*'Unknown'\s*\)\s+AS\s+model\b", sql), sql
    # Still exactly one join (dimensions.vins for make).
    assert sql.count("JOIN") == 1, sql


def test_monthly_reader_returns_model_and_unknown_when_adp_has_none():
    rows, _sql = _read([
        ["MRD0000000001", "2026-09", "100.0", "0.0", "0.0", "0.0", "100.0", "0.1", "1000.0",
         "Meridian", "Azimuth"],
        ["MRD0000000002", "2026-09", "100.0", "0.0", "0.0", "0.0", "100.0", "0.1", "1000.0",
         "Meridian", ""],
    ])
    assert [(r["vehicle_id"], r["model"]) for r in rows] == [("VEH-001", "Azimuth"), ("VEH-002", "Unknown")]


# --------------------------------------------------------------------------- #
# Snapshot rule: a snapshot written before rows carried model needs a refresh
# --------------------------------------------------------------------------- #

def test_fresh_snapshot_whose_rows_lack_model_needs_refresh():
    with patch.object(cost_views, "_utcnow", lambda: _NOW):
        assert cost_views.snapshot_needs_refresh(_snapshot(with_model=False)) is True


def test_one_row_without_model_is_enough_to_need_refresh():
    snap = _snapshot()
    del snap["monthly"][-1]["model"]
    with patch.object(cost_views, "_utcnow", lambda: _NOW):
        assert cost_views.snapshot_needs_refresh(snap) is True


def test_fresh_snapshot_with_model_on_every_row_does_not_need_refresh():
    with patch.object(cost_views, "_utcnow", lambda: _NOW):
        assert cost_views.snapshot_needs_refresh(_snapshot()) is False
        empty = _snapshot()
        empty["monthly"] = []
        assert cost_views.snapshot_needs_refresh(empty) is False


def test_refresh_replaces_a_snapshot_without_model_and_publishes_the_model_view():
    """The hourly refresh reads ADP again for an old snapshot, then serves models."""
    calls = []

    def _monthly_fetch(*_a, **_k):
        calls.append("monthly")
        return _monthly(with_model=True)

    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", _monthly_fetch), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", lambda *_a, **_k: []), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", lambda *_a, **_k: []), \
         patch.object(adp_source, "_today", lambda: datetime.date(2026, 10, 5)):
        publish_views(s3, [], [], computed_at=_NOW, snapshot=_snapshot(with_model=False))
    assert calls == ["monthly"]
    status, body = _call(s3, {"groupBy": "model", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200, body
    assert set(_by_group(body)) == {"Azimuth", "Trailwind"}


def _publish_with_failing_refresh(snap, computed_at):
    """One refresh run whose ADP read fails; returns (s3, the exception the run raised)."""
    def _boom(*_a, **_k):
        raise RuntimeError("AthenaTimeoutError")

    s3 = FakeS3()
    raised = None
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", _boom), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", _boom), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", _boom):
        try:
            publish_views(s3, [], [], computed_at=computed_at, snapshot=snap)
        except RuntimeError as exc:
            raised = exc
    return s3, raised


def test_failed_refresh_of_a_pre_model_snapshot_keeps_the_cost_views_publishing():
    """Review W1: the refresh the model field asks for fails; the snapshot just read
    (2 h old, usable) still publishes, so oem/cost answer and only model waits."""
    s3, raised = _publish_with_failing_refresh(_snapshot(with_model=False), _NOW)
    assert raised is not None  # the run still fails, so the refresh alarms fire
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        assert s3.cost_manifest(index._window_months())["computedAt"].startswith("2026-10-05T12:00")
    status, body = _call(s3, {"groupBy": "oem", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200, body
    assert body["computedAt"] == _READ_AT.isoformat()
    status, body = _call(s3, {"groupBy": "model", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 503, body
    assert body["reason"] == lifecycle_cache.REASON_NOT_COMPUTED


def test_failed_refresh_of_a_pre_energy_snapshot_keeps_the_cost_views_publishing():
    """Cycle 2 S2: the same restore for the other format (no energy key)."""
    snap = _snapshot()
    del snap["energy"]
    s3, raised = _publish_with_failing_refresh(snap, _NOW)
    assert raised is not None
    status, body = _call(s3, {"groupBy": "oem", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200, body
    status, body = _call(s3, {"groupBy": "model", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200, body
    status, body = _call(s3, {"fleetId": "flt-a"}, _operator("flt-a"),
                         route="/api/v1/fleet-intelligence/energy")
    assert status == 503, body
    assert body["reason"] == lifecycle_cache.REASON_NOT_COMPUTED


def test_failed_refresh_of_a_day_old_snapshot_still_publishes_nothing():
    """The age rule's own failure path is unchanged: a 24 h-old snapshot whose
    refresh fails is not republished."""
    snap = _snapshot()
    snap["readAt"] = (_NOW - datetime.timedelta(hours=25)).isoformat()
    s3, raised = _publish_with_failing_refresh(snap, _NOW)
    assert raised is not None
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        assert s3.cost_manifest(index._window_months()) is None


# --------------------------------------------------------------------------- #
# View builder
# --------------------------------------------------------------------------- #

def _views_by_scope(snap, not_computed=None):
    views = index._cpm_views_from_snapshot(snap, not_computed)
    return {name: body["results"] for _kind, name, _scope, body in views}


def test_every_scope_view_carries_its_own_model_grouping():
    results = _views_by_scope(_snapshot())
    flt_a = {row["group"]: row for row in results[lifecycle_cache.scope_name("flt-a")]["model"]["data"]}
    assert set(flt_a) == {"Azimuth", "Trailwind"}
    assert flt_a["Azimuth"]["cpm"] == pytest.approx(1300.0 / 3000.0)
    assert flt_a["Azimuth"]["vehicleCount"] == 2
    assert flt_a["Trailwind"]["cpm"] == pytest.approx(900.0 / 500.0)
    flt_b = results[lifecycle_cache.scope_name("flt-b")]["model"]["data"]
    assert [row["group"] for row in flt_b] == ["Zephyr"]
    everyone = {row["group"] for row in results[lifecycle_cache.scope_name(None)]["model"]["data"]}
    assert everyone == {"Azimuth", "Trailwind", "Zephyr"}


def test_snapshot_without_model_publishes_no_model_result_and_keeps_the_rest():
    not_computed: list[str] = []
    results = _views_by_scope(_snapshot(with_model=False), not_computed)
    scope = results[lifecycle_cache.scope_name("flt-a")]
    assert "model" not in scope
    assert [row["group"] for row in scope["oem"]["data"]] == ["Meridian"]
    assert scope["vehicle"] is not None and scope["cost_summary"] is not None
    # Waiting for the next snapshot is not a failure: no alarm signal.
    assert not_computed == []


def test_a_model_grouping_failure_keeps_the_scope_and_raises_the_alarm_signal():
    real = cpm.group_cpm_by

    def _fails_on_model(rows, group_by):
        if group_by == "model":
            raise ValueError("boom")
        return real(rows, group_by=group_by)

    not_computed: list[str] = []
    with patch.object(cpm, "group_cpm_by", _fails_on_model):
        results = _views_by_scope(_snapshot(), not_computed)
    scope = results[lifecycle_cache.scope_name("flt-a")]
    assert scope["model"] is None
    assert scope["oem"] is not None and scope["vehicle"] is not None
    assert "cpm:flt-a:model" in not_computed


# --------------------------------------------------------------------------- #
# Route
# --------------------------------------------------------------------------- #

def test_fleet_operator_gets_the_models_of_their_own_fleet_only():
    s3 = _published(_snapshot())
    status, body = _call(s3, {"groupBy": "model", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200, body
    assert body["groupBy"] == "model"
    groups = _by_group(body)
    assert set(groups) == {"Azimuth", "Trailwind"}  # flt-b's Zephyr is not in flt-a's view
    assert groups["Azimuth"]["cpm"] == pytest.approx(1300.0 / 3000.0)
    assert groups["Azimuth"]["vehicleCount"] == 2
    assert body["computedAt"] == _READ_AT.isoformat()


def test_operator_asking_for_another_fleets_models_is_refused():
    s3 = _published(_snapshot())
    status, _body = _call(s3, {"groupBy": "model", "fleetId": "flt-b"}, _operator("flt-a"))
    assert status == 403


def test_oem_still_answers_one_meridian_bar():
    s3 = _published(_snapshot())
    status, body = _call(s3, {"groupBy": "oem", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200, body
    assert [row["group"] for row in body["data"]] == ["Meridian"]


def test_view_published_before_the_model_grouping_answers_503_not_computed():
    """Views the old code published have no model result: 503, the panel says unavailable."""
    s3 = _published(_snapshot())
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        window = index._window_months()
        name = lifecycle_cache.scope_name("flt-a")
        view = s3.cost_view(window, lifecycle_cache.KIND_CPM, name)
        del view["results"]["model"]
        s3.put_cost_view(window, lifecycle_cache.KIND_CPM, name, view)
    status, body = _call(s3, {"groupBy": "model", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 503, body
    assert body["reason"] == lifecycle_cache.REASON_NOT_COMPUTED
    # The other groupings in the same view still answer.
    status, _ = _call(s3, {"groupBy": "oem", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200


def test_unlisted_fleet_answers_an_empty_model_list():
    s3 = _published(_snapshot())
    status, body = _call(s3, {"groupBy": "model", "fleetId": "flt-unknown"}, _ADMIN)
    assert status == 200, body
    assert body["groupBy"] == "model"
    assert body["data"] == []


def test_a_model_grouping_failure_is_a_500_on_groupby_model_only():
    """Review S2: the route half of the builder's isolated guard."""
    real = cpm.group_cpm_by

    def _fails_on_model(rows, group_by):
        if group_by == "model":
            raise ValueError("boom")
        return real(rows, group_by=group_by)

    with patch.object(cpm, "group_cpm_by", _fails_on_model):
        s3 = _published(_snapshot())
    status, body = _call(s3, {"groupBy": "model", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 500, body
    status, body = _call(s3, {"groupBy": "oem", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200, body


def test_a_malformed_model_entry_is_refused_as_unexpected_shape():
    """Review S1: model is optional, but when present it has a grouping's shape."""
    s3 = _published(_snapshot())
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        window = index._window_months()
        name = lifecycle_cache.scope_name("flt-a")
        view = s3.cost_view(window, lifecycle_cache.KIND_CPM, name)
        view["results"]["model"] = [{"group": "Azimuth"}]
        s3.put_cost_view(window, lifecycle_cache.KIND_CPM, name, view)
    status, body = _call(s3, {"groupBy": "model", "fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 503, body
    assert body["reason"] == lifecycle_cache.REASON_UNEXPECTED_SHAPE
