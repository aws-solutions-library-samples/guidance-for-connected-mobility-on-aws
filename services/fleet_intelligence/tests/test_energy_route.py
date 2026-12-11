"""Energy tab backend: reader, snapshot, builder and GET /energy.

Spec ``.kiro/specs/2026-10-27-fi-energy-tab/spec.md`` D3/D4.

The ADP view read is ``adp_{stage}_fleet_cost.vehicle_energy_monthly``
(ADP ``platform-foundation/source/data-products/fleet_cost/vehicle_energy_monthly.sql``,
branch ``spec/fi-energy-view`` f6d81f7d); its final SELECT columns are pinned in
``_VIEW_COLUMNS`` below.

Mutations tried 2026-10-27 (each made at least one test here fail; see
decisions.md "Mutation record"):
  M1 ``_authorize_or_403`` returns None for /energy        -> test_scoped_caller_asking_for_another_fleet_is_403
  M2 ``_handle_energy`` loads ``_cpm_view(None)``           -> test_fleet_operator_sees_only_own_fleet
  M3 the energy read failure is re-raised                    -> test_energy_read_failure_still_writes_the_cost_snapshot
  M4 ``snapshot_needs_refresh`` ignores a missing energy key -> test_snapshot_without_energy_key_needs_refresh
  M5 ``snapshot_needs_refresh`` refreshes on energy null     -> test_snapshot_with_null_energy_does_not_need_refresh
  M6 ``_finite_amount`` accepts NaN                          -> test_reader_refuses_nan_negative_and_null
  M7 the outlier join ignores the flag                       -> test_outlier_join_takes_only_energy_flags_for_the_same_month
  M8 the month rule takes the newest month, not <= dataMonth -> test_month_is_latest_at_or_before_data_month
Review cycle 1 fixes (Fix Group 1), each caught:
  R1 energy fetch called without the refresh kwargs     -> test_energy_fetch_gets_the_refresh_deadline_and_clock
  R2 no ``energy:snapshot`` entry in not_computed        -> test_failed_energy_read_raises_the_not_computed_alarm_signal
  R3 builder guard narrowed to ZeroDivisionError         -> test_energy_builder_failure_keeps_the_cost_views
  R4 /energy shape check drops the vehicles-list test    -> test_old_or_malformed_energy_view_is_503
  C2-M1 (reviewer) computedAt from the manifest refresh  -> test_fleet_operator_sees_only_own_fleet
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
from unittest.mock import patch

import pytest

from services.fleet_intelligence import adp_source, cost_views, index, lifecycle_cache
from services.fleet_intelligence.tests._views import FakeS3, publish_views, put_snapshot
from services.fleet_intelligence.tests.test_cost_source import (
    _COMMON_ENV,
    _SNAPSHOT_ENV,
    _athena_stub,
    _ddb_stub,
)

_ROUTE = "/api/v1/fleet-intelligence/energy"
_NOW = datetime.datetime(2026, 10, 5, 12, 0, tzinfo=datetime.timezone.utc)
# The snapshot left ADP two hours before the refresh published it, so a body's
# computedAt (the snapshot's readAt, D4) can be told from the refresh time.
_READ_AT = _NOW - datetime.timedelta(hours=2)
_DATA_MONTH = "2026-09"
_CONTRACT = (
    pathlib.Path(__file__).resolve().parents[3]
    / "modules/cms_ui/source/frontend/src/components/tco/energyApiContract.json"
)

# ADP vehicle_energy_monthly.sql final SELECT (spec/fi-energy-view f6d81f7d).
_VIEW_COLUMNS = frozenset({
    "vin", "year_month", "fleet_id", "kwh", "depot_kwh", "public_kwh",
    "energy_cost", "depot_cost", "public_cost",
})
_READ_COLUMNS = ["vin", "year_month", "kwh", "depot_kwh", "public_kwh",
                 "energy_cost", "depot_cost", "public_cost"]


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

def _energy_row(vid, fid, ym, depot_kwh, public_kwh, depot_cost, public_cost):
    return {
        "vin": f"VIN-{vid}", "vehicle_id": vid, "fleet_id": fid, "year_month": ym,
        "kwh": depot_kwh + public_kwh, "depot_kwh": depot_kwh, "public_kwh": public_kwh,
        "energy_cost": depot_cost + public_cost, "depot_cost": depot_cost,
        "public_cost": public_cost, "provenance": "simulated",
    }


def _monthly_row(vid, fid, ym, energy):
    return {
        "vin": f"VIN-{vid}", "vehicle_id": vid, "fleet_id": fid, "year_month": ym,
        "make": "Meridian", "model": "Azimuth", "energy_cost": energy, "maintenance_cost": 10.0,
        "lease_cost": 300.0, "insurance_cost": 50.0, "total_cost": energy + 360.0,
        "cost_per_mile": 0.5, "miles": 800.0, "provenance": "simulated",
    }


def _outlier_row(vid, fid, ym, flag, ratio=1.4, excess=25.0, severity="soon"):
    return {
        "vin": f"VIN-{vid}", "vehicle_id": vid, "fleet_id": fid, "year_month": ym,
        "cost_per_mile": 0.9, "own_mean": 0.5, "cohort_median": 0.5, "ratio_own": 1.8,
        "ratio_cohort": 1.8, "method": "cohort", "provenance": "simulated", "flag": flag,
        "severity": severity, "cohort_n": 5, "own_months": 6,
        "energy_excess_usd": excess, "energy_ratio_cohort": ratio, "energy_method": "m",
    }


def _snapshot(energy="default", *, fleetless=False):
    """flt-a: VEH-A1 (energy outlier), VEH-A2 (total-only outlier, 0 kWh);
    flt-b: VEH-B1 ('both' outlier with null ADP ratio).  Two months."""
    prev = "2026-08"
    monthly = [
        _monthly_row("VEH-A1", "flt-a", prev, 30.0), _monthly_row("VEH-A1", "flt-a", _DATA_MONTH, 40.0),
        _monthly_row("VEH-A2", "flt-a", _DATA_MONTH, 0.0),
        _monthly_row("VEH-B1", "flt-b", _DATA_MONTH, 70.0),
    ]
    rows = [
        _energy_row("VEH-A1", "flt-a", prev, 60.0, 40.0, 9.0, 21.0),
        _energy_row("VEH-A1", "flt-a", _DATA_MONTH, 100.0, 50.0, 15.0, 25.0),
        _energy_row("VEH-A2", "flt-a", _DATA_MONTH, 0.0, 0.0, 0.0, 0.0),
        _energy_row("VEH-B1", "flt-b", _DATA_MONTH, 20.0, 130.0, 3.0, 67.0),
    ]
    if fleetless:
        monthly.append(_monthly_row("VEH-N1", "", _DATA_MONTH, 12.0))
        rows.append(_energy_row("VEH-N1", "", _DATA_MONTH, 40.0, 0.0, 6.0, 0.0))
    outliers = [
        _outlier_row("VEH-A1", "flt-a", _DATA_MONTH, "energy"),
        _outlier_row("VEH-A2", "flt-a", _DATA_MONTH, "total"),
        _outlier_row("VEH-B1", "flt-b", _DATA_MONTH, "both", ratio=None, excess=None, severity=None),
    ]
    snap = {
        "schemaVersion": cost_views.SCHEMA_VERSION, "readAt": _READ_AT.isoformat(),
        "windowMonths": 12, "dataMonth": _DATA_MONTH,
        "monthly": monthly, "outliers": outliers,
    }
    if energy == "default":
        snap["energy"] = rows
    elif energy == "absent":
        pass
    elif energy is None:
        snap["energy"] = None
        snap["energyError"] = "AthenaQueryError"
    return snap


def _published(snap, *, result=None) -> FakeS3:
    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        out = publish_views(s3, [], [], computed_at=_NOW, snapshot=snap)
    if result is not None:
        result.update(out)
    return s3


def _call(s3, qs, claims):
    event = {
        "httpMethod": "GET", "resource": _ROUTE, "path": _ROUTE,
        "queryStringParameters": qs, "pathParameters": {}, "body": None,
        "requestContext": {"authorizer": {"claims": claims}},
    }
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(lifecycle_cache, "_client", lambda _c: s3), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
         patch.object(adp_source, "run_query", _never), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", _never):
        resp = index.handler(event, None)
    return resp["statusCode"], json.loads(resp["body"])


def _never(*_a, **_k):
    raise AssertionError("GET /energy read Athena")


_ADMIN = {"cognito:groups": "platform-admin", "sub": "usr-admin"}


def _operator(*fleets):
    return {"cognito:groups": "fleet-operator", "custom:fleetIds": ",".join(fleets), "sub": "usr-op"}


# --------------------------------------------------------------------------- #
# Reader (adp_source.fetch_vehicle_energy_monthly)
# --------------------------------------------------------------------------- #

def _read(rows, vins=None, fleet_id="flt-A"):
    athena = _athena_stub(columns=_READ_COLUMNS, rows=rows)
    ddb = _ddb_stub(vins or {"MRD0000000001": ("VEH-001", "flt-A")})
    with patch.dict(os.environ, _COMMON_ENV):
        out = adp_source.fetch_vehicle_energy_monthly(
            fleet_id, athena_client=athena, ddb_client=ddb, poll_interval=0)
    return out, athena


def test_reader_selects_only_view_columns_and_names_the_view():
    _rows, athena = _read([])
    sql = athena.start_query_execution.call_args.kwargs["QueryString"]
    assert "FROM adp_staging_fleet_cost.vehicle_energy_monthly e" in sql
    selected = {c.strip().removeprefix("e.") for c in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")}
    assert selected == set(_READ_COLUMNS)
    assert selected <= _VIEW_COLUMNS
    assert "WHERE e.year_month >= '" in sql


def test_reader_parses_athena_strings_and_narrows_by_the_vehicles_table():
    rows, _ = _read(
        [["MRD0000000001", "2026-09", "1.2E7", "12.0", "1.19999880E7", "1.5E3", "300.0", "1200.0"],
         ["MRDUNKNOWN0000000", "2026-09", "1.0", "1.0", "0.0", "1.0", "1.0", "0.0"]],
    )
    assert rows == [{
        "vin": "MRD0000000001", "vehicle_id": "VEH-001", "fleet_id": "flt-A", "year_month": "2026-09",
        "kwh": 1.2e7, "depot_kwh": 12.0, "public_kwh": 11999988.0,
        "energy_cost": 1500.0, "depot_cost": 300.0, "public_cost": 1200.0,
        "provenance": "simulated",
    }]


@pytest.mark.parametrize("bad", ["", "NaN", "Infinity", "-1.0", "abc"])
def test_reader_refuses_nan_negative_and_null(bad):
    with pytest.raises(ValueError):
        _read([["MRD0000000001", "2026-09", "10.0", bad, "5.0", "3.0", "1.0", "2.0"]])


def test_reader_unknown_fleet_returns_empty_without_athena():
    rows, athena = _read([], fleet_id="flt-other")
    assert rows == []
    athena.start_query_execution.assert_not_called()


# --------------------------------------------------------------------------- #
# Snapshot rules (cost_views + index._refresh_cost_snapshot)
# --------------------------------------------------------------------------- #

def test_snapshot_without_energy_key_needs_refresh():
    snap = _snapshot(energy="absent")
    with patch.object(cost_views, "_utcnow", lambda: _NOW):
        assert cost_views.snapshot_needs_refresh(snap) is True


def test_snapshot_with_null_energy_does_not_need_refresh():
    with patch.object(cost_views, "_utcnow", lambda: _NOW):
        assert cost_views.snapshot_needs_refresh(_snapshot(energy=None)) is False
        assert cost_views.snapshot_needs_refresh(_snapshot()) is False


def _run_snapshot_refresh(energy_fetch):
    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
         patch.object(cost_views, "_utcnow", lambda: _NOW), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", return_value=[_monthly_row("VEH-A1", "flt-a", _DATA_MONTH, 40.0)]), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", return_value=[]), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", energy_fetch):
        snap = index._refresh_cost_snapshot(s3, 12, None, None)
    return snap


def test_energy_read_failure_still_writes_the_cost_snapshot():
    def _boom(*_a, **_k):
        raise RuntimeError("TABLE_NOT_FOUND")
    snap = _run_snapshot_refresh(_boom)
    assert snap is not None
    assert len(snap["monthly"]) == 1
    assert snap["energy"] is None
    assert snap["energyError"] == "RuntimeError"


def test_energy_fetch_gets_the_refresh_deadline_and_clock():
    """Review cycle 1 W2: a slow energy query must stop at the refresh deadline."""
    seen: dict = {}

    def _monthly(*_a, **kw):
        seen["monthly"] = kw
        return []

    def _energy(*_a, **kw):
        seen["energy"] = kw
        return []

    clock = object()
    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
         patch.object(cost_views, "_utcnow", lambda: _NOW), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", _monthly), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", return_value=[]), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", _energy):
        index._refresh_cost_snapshot(s3, 12, 123.0, clock)
    assert seen["energy"]["deadline"] == 123.0 and seen["energy"]["clock"] is clock
    assert seen["energy"] == seen["monthly"]


def test_energy_rows_land_in_the_snapshot():
    row = _energy_row("VEH-A1", "flt-a", _DATA_MONTH, 1.0, 2.0, 0.5, 1.0)
    snap = _run_snapshot_refresh(lambda *_a, **_k: [row])
    assert snap["energy"] == [row]
    assert "energyError" not in snap


# --------------------------------------------------------------------------- #
# Builder (index._build_energy_result)
# --------------------------------------------------------------------------- #

def _body_for(fleet_id, snap=None):
    snap = snap or _snapshot()
    rows = [r for r in snap["energy"] if fleet_id is None or r["fleet_id"] == fleet_id]
    outs = [r for r in snap["outliers"] if fleet_id is None or r["fleet_id"] == fleet_id]
    return index._build_energy_result(snap, rows, outs)


def test_summary_split_and_ratios_for_the_data_month():
    s = _body_for("flt-a")["summary"]
    assert s["yearMonth"] == _DATA_MONTH
    assert s["vehicleCount"] == 2
    assert (s["kwh"], s["depotKwh"], s["publicKwh"]) == (150.0, 100.0, 50.0)
    assert (s["energyCost"], s["depotCost"], s["publicCost"]) == (40.0, 15.0, 25.0)
    assert s["costPerKwh"] == pytest.approx(40.0 / 150.0)
    assert s["depotCostPerKwh"] == pytest.approx(0.15)
    assert s["publicCostPerKwh"] == pytest.approx(0.5)
    assert s["depotKwhShare"] == pytest.approx(100.0 / 150.0)


def test_zero_kwh_vehicle_has_null_ratios_not_zero():
    a2 = next(v for v in _body_for("flt-a")["vehicles"] if v["vehicleId"] == "VEH-A2")
    assert a2["kwh"] == 0.0 and a2["energyCost"] == 0.0
    assert a2["costPerKwh"] is None and a2["depotKwhShare"] is None


def test_month_is_latest_at_or_before_data_month():
    snap = _snapshot()
    snap["energy"].append(_energy_row("VEH-A1", "flt-a", "2026-10", 999.0, 0.0, 99.0, 0.0))
    body = _body_for("flt-a", snap)
    assert body["summary"]["yearMonth"] == _DATA_MONTH
    assert body["summary"]["kwh"] == 150.0


def test_outlier_join_takes_only_energy_flags_for_the_same_month():
    body = _body_for(None)
    by_id = {v["vehicleId"]: v["energyOutlier"] for v in body["vehicles"]}
    assert by_id["VEH-A1"] == {"flag": "energy", "ratioCohortEnergy": 1.4, "energyExcessUsd": 25.0, "severity": "soon"}
    assert by_id["VEH-A2"] is None                      # flag 'total' is not an energy outlier
    assert by_id["VEH-B1"] == {"flag": "both", "ratioCohortEnergy": None, "energyExcessUsd": None, "severity": None}
    assert body["energyOutlierCount"] == 2
    snap = _snapshot()
    for o in snap["outliers"]:
        o["year_month"] = "2026-08"                     # a different month never joins
    assert all(v["energyOutlier"] is None for v in _body_for(None, snap)["vehicles"])


def test_vehicles_sorted_by_energy_cost_and_fleets_by_id():
    body = _body_for(None)
    assert [v["vehicleId"] for v in body["vehicles"]] == ["VEH-B1", "VEH-A1", "VEH-A2"]
    assert [f["fleetId"] for f in body["fleets"]] == ["flt-a", "flt-b"]
    assert [f["vehicleCount"] for f in body["fleets"]] == [2, 1]


def test_empty_scope_is_null_summary_not_zeros():
    body = index._build_energy_result({"dataMonth": _DATA_MONTH}, [], [])
    assert body["summary"] is None and body["vehicles"] == [] and body["fleets"] == []


# --------------------------------------------------------------------------- #
# Route: scope, availability, no Athena
# --------------------------------------------------------------------------- #

@pytest.mark.no_default_admin_claims
def test_fleet_operator_sees_only_own_fleet():
    status, body = _call(_published(_snapshot()), {"fleetId": "flt-a"}, _operator("flt-a"))
    assert status == 200, body
    assert {v["vehicleId"] for v in body["vehicles"]} == {"VEH-A1", "VEH-A2"}
    assert [f["fleetId"] for f in body["fleets"]] == ["flt-a"]
    assert body["computedAt"] == _READ_AT.isoformat()     # the snapshot's readAt, not the refresh time


@pytest.mark.no_default_admin_claims
def test_scoped_caller_asking_for_another_fleet_is_403():
    s3 = _published(_snapshot())
    status, body = _call(s3, {"fleetId": "flt-b"}, _operator("flt-a"))
    assert status == 403
    assert "VEH-B1" not in json.dumps(body) and "flt-b" not in json.dumps(body)
    status, body = _call(s3, None, _operator("flt-a"))     # portal-wide needs a cross-fleet group
    assert status == 403
    assert "vehicles" not in body


@pytest.mark.no_default_admin_claims
def test_admin_all_fleets_includes_fleetless_vehicle():
    status, body = _call(_published(_snapshot(fleetless=True)), None, _ADMIN)
    assert status == 200, body
    assert None in [f["fleetId"] for f in body["fleets"]]
    assert {v["vehicleId"] for v in body["vehicles"]} == {"VEH-A1", "VEH-A2", "VEH-B1", "VEH-N1"}


@pytest.mark.parametrize("energy,reason", [("absent", "not_computed"), (None, "read_failed")])
def test_unavailable_energy_is_503_with_its_reason(energy, reason):
    snap = _snapshot(energy=energy)
    s3 = FakeS3()
    # publish without letting the absent key trigger a (stubbed-out) refresh read
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(cost_views, "snapshot_needs_refresh", lambda _s: False):
        publish_views(s3, [], [], computed_at=_NOW, snapshot=snap)
    status, body = _call(s3, {"fleetId": "flt-a"}, _ADMIN)
    assert status == 503
    assert body["reason"] == reason


def test_failed_energy_read_raises_the_not_computed_alarm_signal():
    """Review cycle 1 W1: energy null in the snapshot counts in notComputed (the
    FiLifecycleScopesNotComputedAlarm input) on every refresh, once."""
    result: dict = {}
    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(cost_views, "snapshot_needs_refresh", lambda _s: False):
        result = publish_views(s3, [], [], computed_at=_NOW, snapshot=_snapshot(energy=None))
    assert result["notComputed"].count("energy:snapshot") == 1
    ok: dict = {}
    _published(_snapshot(), result=ok)
    assert not [e for e in ok["notComputed"] if e.startswith("energy")]


def test_energy_builder_failure_keeps_the_cost_views():
    """Review cycle 1 S4: a builder exception loses the energy result only."""
    def _boom(*_a, **_k):
        raise RuntimeError("builder")
    result: dict = {}
    with patch.object(index, "_build_energy_result", _boom):
        s3 = _published(_snapshot(), result=result)
    assert "energy:all:snapshot" in result["notComputed"]
    status, body = _call(s3, {"fleetId": "flt-a"}, _ADMIN)
    assert (status, body["reason"]) == (503, "not_computed")
    event = {"httpMethod": "GET", "resource": "/api/v1/fleet-intelligence/cost",
             "path": "/api/v1/fleet-intelligence/cost", "queryStringParameters": {"fleetId": "flt-a"},
             "pathParameters": {}, "body": None, "requestContext": {"authorizer": {"claims": _ADMIN}}}
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(lifecycle_cache, "_client", lambda _c: s3), \
         patch.object(lifecycle_cache, "utcnow", lambda: _NOW):
        resp = index.handler(event, None)
    assert resp["statusCode"] == 200 and json.loads(resp["body"])["summary"] is not None


@pytest.mark.parametrize("results,reason", [
    ({}, "not_computed"),                                               # view published before this change
    ({"energy": {"vehicles": "x", "fleets": [], "summary": None}}, "unexpected_shape"),
    ({"energy": {"vehicles": [], "fleets": [], "summary": 3}}, "unexpected_shape"),
])
def test_old_or_malformed_energy_view_is_503(results, reason):
    with patch.object(index, "_cpm_view", return_value=(results, _NOW.isoformat())):
        status, body = _call(FakeS3(), {"fleetId": "flt-a"}, _ADMIN)
    assert (status, body["reason"]) == (503, reason)


def test_unlisted_fleet_is_null_summary():
    status, body = _call(_published(_snapshot()), {"fleetId": "flt-zzz"}, _ADMIN)
    assert status == 200
    assert body["summary"] is None and body["vehicles"] == []


# --------------------------------------------------------------------------- #
# Generated frontend contract
# --------------------------------------------------------------------------- #

def _contract_body():
    status, body = _call(_published(_snapshot(fleetless=True)), None, _ADMIN)
    assert status == 200, body
    return body


def test_energy_api_contract_file_matches_the_builder():
    """The frontend's energyApiContract.json is this route's real output.

    Regenerate with ``REGENERATE_ENERGY_CONTRACT=1``; never hand-edit it.
    """
    body = _contract_body()
    if os.environ.get("REGENERATE_ENERGY_CONTRACT") == "1":
        _CONTRACT.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
    assert _CONTRACT.exists(), "run with REGENERATE_ENERGY_CONTRACT=1"
    assert json.loads(_CONTRACT.read_text()) == body
