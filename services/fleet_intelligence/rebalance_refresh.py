"""rebalance_refresh — reads behind the daily ``refresh-rebalance-cache`` task.

Design: AVX spec `2026-10-06-fi-rebalancing-stage-e` G7E-D2, D4, D7, D11.
Four Athena reads from ``adp_{stage}_fleet_rebalance`` (paged via adp_source.run_query);
one DynamoDB Query per fleet for the CMS fleet-locations table.
Rows are parsed strictly (NULL in a never-null column raises; Athena returns strings).
``refresh_rebalance_cache`` publishes one view per fleet per dataset.
"""
from __future__ import annotations

import datetime
import math
import os
from typing import Any, Callable

try:
    from services.fleet_intelligence import adp_source, lifecycle_cache
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import adp_source  # type: ignore
    import lifecycle_cache  # type: ignore

# ---------------------------------------------------------------------------
# EMF metric names (G7E-D7)
# ---------------------------------------------------------------------------
METRIC_REBALANCE_REFRESH_SUCCEEDED = "RebalanceRefreshSucceeded"
METRIC_REBALANCE_REFRESH_FAILED = "RebalanceRefreshFailed"

# ---------------------------------------------------------------------------
# Athena poll tuning (same values as health_refresh)
# ---------------------------------------------------------------------------
_MAX_POLLS = 600
_POLL_INTERVAL = 2.0

# ---------------------------------------------------------------------------
# SQL constants (G7E-D7) — database adp_{stage}_fleet_rebalance
# Trino 3-argument date_add only (no unix_timestamp, no 2-arg date_add).
# Stage substituted at runtime via .format(stage=stage).
# ---------------------------------------------------------------------------
# One row per (vin, location_id) with per-window sums computed in SQL for efficiency.
_SQL_UTILIZATION = (
    "WITH last_day AS ("
    "  SELECT max(snapshot_date) AS d"
    "  FROM adp_{stage}_fleet_rebalance.vehicle_utilization_daily"
    "),"
    "base AS ("
    "  SELECT u.vin, u.location_id, u.snapshot_date,"
    "         u.on_rent_hours, u.available_hours, ld.d AS last_day"
    "  FROM adp_{stage}_fleet_rebalance.vehicle_utilization_daily u"
    "  CROSS JOIN last_day ld"
    "  WHERE u.snapshot_date >= date_add('day', -29, ld.d)"
    ") "
    "SELECT vin, location_id, last_day,"
    "  SUM(CASE WHEN snapshot_date >= date_add('day', 0, last_day)"
    "      THEN on_rent_hours ELSE 0.0 END) AS on_rent_h_1,"
    "  SUM(CASE WHEN snapshot_date >= date_add('day', 0, last_day)"
    "      THEN available_hours ELSE 0.0 END) AS avail_h_1,"
    "  SUM(CASE WHEN snapshot_date >= date_add('day', -6, last_day)"
    "      THEN on_rent_hours ELSE 0.0 END) AS on_rent_h_7,"
    "  SUM(CASE WHEN snapshot_date >= date_add('day', -6, last_day)"
    "      THEN available_hours ELSE 0.0 END) AS avail_h_7,"
    "  SUM(on_rent_hours) AS on_rent_h_30,"
    "  SUM(available_hours) AS avail_h_30,"
    "  MAX(CASE WHEN snapshot_date = last_day THEN on_rent_hours END) AS on_rent_last,"
    "  MAX(CASE WHEN snapshot_date = last_day THEN available_hours END) AS avail_last"
    " FROM base"
    " GROUP BY vin, location_id, last_day"
)

_SQL_DEMAND = (
    "WITH newest AS ("
    "  SELECT max(run_date) AS d"
    "  FROM adp_{stage}_fleet_rebalance.fleet_bookings_forecast"
    ") "
    "SELECT f.location_id, f.forecast_date, f.run_date,"
    "  f.forecast_hours, f.pickup_hours, f.method, f.mape_28d, f.data_as_of"
    " FROM adp_{stage}_fleet_rebalance.fleet_bookings_forecast f"
    " JOIN newest n ON f.run_date = n.d"
)

_SQL_GAPS = (
    "WITH newest AS ("
    "  SELECT max(materialised_on) AS d"
    "  FROM adp_{stage}_fleet_rebalance.supply_demand_gaps_snapshot"
    ") "
    "SELECT g.location_id, g.horizon_days, g.forecast_hours,"
    "  g.supply_vehicles, g.supply_hours, g.forecast_utilization_pct,"
    "  g.status, g.vehicles_short, g.vehicles_spare,"
    "  g.data_as_of, g.materialised_on, g.snapshot_date"
    " FROM adp_{stage}_fleet_rebalance.supply_demand_gaps_snapshot g"
    " JOIN newest n ON g.materialised_on = n.d"
)

_SQL_OUTCOMES = (
    "SELECT move_id, fleet_id, from_location_id, to_location_id,"
    "  effective_date, review_available_on,"
    "  predicted_on_rent_hours_gain, predicted_turnaways_avoided,"
    "  actual_on_rent_hours_gain, actual_turnaways_at_destination,"
    "  source_actual_turnaways, ratio_hours, method"
    " FROM adp_{stage}_fleet_rebalance.move_outcomes"
)

# Fifth Athena read: depot vehicle utilization from trip hours (G9-D4).
# Selects trip_hours AS on_rent_hours so parse_utilization_row and build_views reuse
# the same column names; available_hours and the 30-day window are identical to the
# rental query. Database: adp_{stage}_fleet_rebalance (CMS FI role grants, no AVX grant).
_SQL_DEPOT_UTILIZATION = (
    "WITH last_day AS ("
    "  SELECT max(snapshot_date) AS d"
    "  FROM adp_{stage}_fleet_rebalance.depot_utilization_daily"
    "),"
    "base AS ("
    "  SELECT u.vin, u.fleet_id, u.location_id, u.snapshot_date,"
    "         u.trip_hours AS on_rent_hours, u.available_hours, ld.d AS last_day"
    "  FROM adp_{stage}_fleet_rebalance.depot_utilization_daily u"
    "  CROSS JOIN last_day ld"
    "  WHERE u.snapshot_date >= date_add('day', -29, ld.d)"
    ") "
    "SELECT vin, location_id, fleet_id, last_day,"
    "  SUM(CASE WHEN snapshot_date >= date_add('day', 0, last_day)"
    "      THEN on_rent_hours ELSE 0.0 END) AS on_rent_h_1,"
    "  SUM(CASE WHEN snapshot_date >= date_add('day', 0, last_day)"
    "      THEN available_hours ELSE 0.0 END) AS avail_h_1,"
    "  SUM(CASE WHEN snapshot_date >= date_add('day', -6, last_day)"
    "      THEN on_rent_hours ELSE 0.0 END) AS on_rent_h_7,"
    "  SUM(CASE WHEN snapshot_date >= date_add('day', -6, last_day)"
    "      THEN available_hours ELSE 0.0 END) AS avail_h_7,"
    "  SUM(on_rent_hours) AS on_rent_h_30,"
    "  SUM(available_hours) AS avail_h_30,"
    "  MAX(CASE WHEN snapshot_date = last_day THEN on_rent_hours END) AS on_rent_last,"
    "  MAX(CASE WHEN snapshot_date = last_day THEN available_hours END) AS avail_last"
    " FROM base"
    " GROUP BY vin, location_id, fleet_id, last_day"
)



# ---------------------------------------------------------------------------
# Shared parse helpers — Athena returns every value as a string (or None).
# ---------------------------------------------------------------------------

def _require(row: dict, col: str) -> str:
    val = row.get(col)
    if val is None or val == "":
        raise ValueError(f"NULL in non-nullable column {col!r}")
    return val


def _float(raw: str | None, col: str) -> float:
    try:
        return float(_require({col: raw}, col))
    except (TypeError, ValueError):
        raise ValueError(f"non-float in column {col!r}") from None


def _opt_float(raw: str | None) -> float | None:
    if raw in (None, ""):
        return None
    try:
        v = float(raw)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def _int(raw: str | None, col: str) -> int:
    try:
        return int(_require({col: raw}, col))
    except (TypeError, ValueError):
        raise ValueError(f"non-integer in column {col!r}") from None


def _opt_int(raw: str | None) -> int | None:
    return None if raw in (None, "") else int(raw)


def _date(raw: str | None, col: str) -> str:
    val = _require({col: raw}, col)
    try:
        return datetime.date.fromisoformat(val[:10]).isoformat()
    except ValueError:
        raise ValueError(f"non-date in column {col!r}") from None


def _opt_date(raw: str | None) -> str | None:
    return None if raw in (None, "") else datetime.date.fromisoformat(raw[:10]).isoformat()


def _util_pct(on_rent: float, avail: float) -> float | None:
    """utilizationPct: percentage (0-100, 1 decimal) or None when avail is 0."""
    if avail == 0:
        return None
    return round(on_rent / avail * 100, 1)


# ---------------------------------------------------------------------------
# Row parsers (strict: NULL in non-nullable raises)
# ---------------------------------------------------------------------------

def parse_utilization_row(row: dict) -> dict:
    """One (vin, location_id) row from _SQL_UTILIZATION."""
    vin = _require(row, "vin")
    location_id = _require(row, "location_id")
    last_day = _date(row.get("last_day"), "last_day")
    on1 = _float(row.get("on_rent_h_1"), "on_rent_h_1")
    av1 = _float(row.get("avail_h_1"), "avail_h_1")
    on7 = _float(row.get("on_rent_h_7"), "on_rent_h_7")
    av7 = _float(row.get("avail_h_7"), "avail_h_7")
    on30 = _float(row.get("on_rent_h_30"), "on_rent_h_30")
    av30 = _float(row.get("avail_h_30"), "avail_h_30")
    on_last = _opt_float(row.get("on_rent_last"))
    av_last = _opt_float(row.get("avail_last"))
    on_rent_last_day = (on_last is not None and on_last > 0)
    idle_last_day = (av_last is not None and av_last > 0 and not on_rent_last_day)
    return {
        "vin": vin,
        "location_id": location_id,
        "last_day": last_day,
        "on_rent_h_1": on1, "avail_h_1": av1,
        "on_rent_h_7": on7, "avail_h_7": av7,
        "on_rent_h_30": on30, "avail_h_30": av30,
        "on_rent_last_day": on_rent_last_day,
        "idle_last_day": idle_last_day,
        # W3: depot SQL selects fleet_id so views can be isolated per fleet.
        # Absent for rental rows (vehicle_utilization_daily has no fleet_id column).
        **({} if row.get("fleet_id") is None else {"fleet_id": row["fleet_id"]}),
    }


def parse_demand_row(row: dict) -> dict:
    """One row from _SQL_DEMAND."""
    return {
        "location_id": _require(row, "location_id"),
        "forecast_date": _date(row.get("forecast_date"), "forecast_date"),
        "run_date": _date(row.get("run_date"), "run_date"),
        "data_as_of": _date(row.get("data_as_of"), "data_as_of"),
        "forecast_hours": _float(row.get("forecast_hours"), "forecast_hours"),
        "pickup_hours": _float(row.get("pickup_hours"), "pickup_hours"),
        "method": _require(row, "method"),
        "mape_28d": _opt_float(row.get("mape_28d")),
    }


def parse_gap_row(row: dict) -> dict:
    """One row from _SQL_GAPS."""
    return {
        "location_id": _require(row, "location_id"),
        "horizon_days": _int(row.get("horizon_days"), "horizon_days"),
        "forecast_hours": _float(row.get("forecast_hours"), "forecast_hours"),
        "supply_vehicles": _float(row.get("supply_vehicles"), "supply_vehicles"),
        "supply_hours": _float(row.get("supply_hours"), "supply_hours"),
        "forecast_utilization_pct": _opt_float(row.get("forecast_utilization_pct")),
        "status": _require(row, "status"),
        "vehicles_short": _int(row.get("vehicles_short"), "vehicles_short"),
        "vehicles_spare": _int(row.get("vehicles_spare"), "vehicles_spare"),
        "data_as_of": _date(row.get("data_as_of"), "data_as_of"),
        "materialised_on": _date(row.get("materialised_on"), "materialised_on"),
        "snapshot_date": _opt_date(row.get("snapshot_date")),
    }


def parse_outcome_row(row: dict) -> dict:
    """One row from _SQL_OUTCOMES."""
    return {
        "move_id": _require(row, "move_id"),
        "fleet_id": _require(row, "fleet_id"),
        "from_location_id": _require(row, "from_location_id"),
        "to_location_id": _require(row, "to_location_id"),
        "effective_date": _date(row.get("effective_date"), "effective_date"),
        "review_available_on": _date(row.get("review_available_on"), "review_available_on"),
        "predicted_on_rent_hours_gain": _opt_float(row.get("predicted_on_rent_hours_gain")),
        "predicted_turnaways_avoided": _opt_float(row.get("predicted_turnaways_avoided")),
        "actual_on_rent_hours_gain": _opt_float(row.get("actual_on_rent_hours_gain")),
        "actual_turnaways_at_destination": _opt_float(row.get("actual_turnaways_at_destination")),
        "source_actual_turnaways": _opt_float(row.get("source_actual_turnaways")),
        "ratio_hours": _opt_float(row.get("ratio_hours")),
        "method": row.get("method"),  # nullable per interface.md § 3.5
    }


# ---------------------------------------------------------------------------
# Athena read helper
# ---------------------------------------------------------------------------

def _query_kw(athena_client: Any, deadline: float | None, clock: Any) -> dict:
    return dict(
        athena_client=athena_client,
        workgroup=os.environ["ATHENA_WORKGROUP"],
        results_s3_path=os.environ["ATHENA_OUTPUT_LOC"],
        max_polls=_MAX_POLLS,
        poll_interval=_POLL_INTERVAL,
        deadline=deadline,
        clock=clock,
    )


def _rows(sql: str, athena_client: Any, deadline: float | None, clock: Any) -> list[dict]:
    stage = adp_source._require_stage()
    return adp_source.run_query(sql.format(stage=stage), **_query_kw(athena_client, deadline, clock))



# ---------------------------------------------------------------------------
# DynamoDB: fleet locations
# ---------------------------------------------------------------------------

def fleet_locations(ddb_client: Any, table: str, fleet_id: str) -> list[dict]:
    """Return all CMS fleet-locations rows for ``fleet_id`` (paged Query).

    Uses the low-level client (not resource) so callers inject the same client
    as the rest of the refresh.  Each item's DynamoDB attribute map is returned
    as-is; callers read ``locationId``, ``locationName``, ``metro``,
    ``district``, ``locationType``, ``parkingSpaces`` etc. directly.
    """
    kwargs: dict[str, Any] = {
        "TableName": table,
        "KeyConditionExpression": "fleetId = :fid",
        "ExpressionAttributeValues": {":fid": {"S": fleet_id}},
    }
    out: list[dict] = []
    while True:
        resp = ddb_client.query(**kwargs)
        for item in resp.get("Items", []):
            # Materialise string attributes for easy access in build_views.
            out.append({k: (v.get("S") or v.get("N") or "") for k, v in item.items()})
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return out



# ---------------------------------------------------------------------------
# build_views — D11 shapes
# ---------------------------------------------------------------------------

def _view_body(extra: dict, computed_iso: str, data_as_of: str | None = None) -> dict:
    body = {"computed_at": computed_iso, "provenance": "generated"}
    if data_as_of is not None:
        body["data_as_of"] = data_as_of
    body.update(extra)
    return body


def build_views(
    fleet_id: str,
    locations: list[dict],
    util_rows: list[dict],
    demand_rows: list[dict],
    gap_rows: list[dict],
    outcome_rows: list[dict],
    vehicle_ids: dict[str, str | None],
    computed_iso: str,
) -> list[tuple[str, dict, dict]]:
    """Build D11-shaped view objects for one rebalance fleet.

    Returns a list of ``(name, scope, body)`` triples exactly as
    ``lifecycle_cache.publish`` expects.  Only rows whose ``location_id``
    matches one of the fleet's locations are kept.

    ``vehicle_ids`` is ``{vin: vehicleId}`` from the vehicles table scan.
    """
    scope = lifecycle_cache.scope_name(fleet_id)
    loc_ids = {loc["locationId"] for loc in locations if loc.get("locationId")}

    # ------------------------------------------------------------------
    # UTILIZATION (D11)
    # ------------------------------------------------------------------
    # Filter to this fleet's locations, then build per-dimension rows.
    u_filtered = [r for r in util_rows if r.get("location_id") in loc_ids]

    # location dimension: aggregate per (location_id) for each window.
    loc_agg: dict[str, dict] = {}
    for r in u_filtered:
        lid = r["location_id"]
        if lid not in loc_agg:
            loc_meta = next((l for l in locations if l.get("locationId") == lid), {})
            loc_agg[lid] = {
                "locationId": lid,
                "locationName": loc_meta.get("locationName", ""),
                "metro": loc_meta.get("metro", ""),
                "district": loc_meta.get("district", ""),
                "locationType": loc_meta.get("locationType", ""),
                "on1": 0.0, "av1": 0.0,
                "on7": 0.0, "av7": 0.0,
                "on30": 0.0, "av30": 0.0,
                "vehicles": 0,
                "on_rent_last": 0, "idle_last": 0,
            }
        a = loc_agg[lid]
        a["on1"] += r["on_rent_h_1"]; a["av1"] += r["avail_h_1"]
        a["on7"] += r["on_rent_h_7"]; a["av7"] += r["avail_h_7"]
        a["on30"] += r["on_rent_h_30"]; a["av30"] += r["avail_h_30"]
        a["vehicles"] += 1
        if r.get("on_rent_last_day"):
            a["on_rent_last"] += 1
        if r.get("idle_last_day"):
            a["idle_last"] += 1

    def _loc_rows(window: int) -> list[dict]:
        on_k, av_k = f"on{window}", f"av{window}"
        out = []
        for a in loc_agg.values():
            on, av = a[on_k], a[av_k]
            out.append({
                "locationId": a["locationId"],
                "locationName": a["locationName"],
                "metro": a["metro"],
                "district": a["district"],
                "locationType": a["locationType"],
                "vehicles": a["vehicles"],
                "onRentHours": on,
                "availableHours": av,
                "utilizationPct": _util_pct(on, av),
            })
        return out

    # vehicle dimension
    def _veh_rows(window: int) -> list[dict]:
        on_k, av_k = f"on_rent_h_{window}", f"avail_h_{window}"
        out = []
        for r in u_filtered:
            on = r[on_k]; av = r[av_k]
            out.append({
                "vin": r["vin"],
                "vehicleId": vehicle_ids.get(r["vin"]),
                "locationId": r["location_id"],
                "onRentHours": on,
                "availableHours": av,
                "utilizationPct": _util_pct(on, av),
                "onRentLastDay": r.get("on_rent_last_day", False),
                "idleLastDay": r.get("idle_last_day", False),
            })
        return out

    # metro / district roll-ups computed from location aggregates.
    def _metro_rows(window: int) -> list[dict]:
        on_k, av_k = f"on{window}", f"av{window}"
        agg: dict[str, dict] = {}
        for a in loc_agg.values():
            key = a["metro"]
            if key not in agg:
                agg[key] = {"metro": key, "district": a["district"], "on": 0.0, "av": 0.0}
            agg[key]["on"] += a[on_k]; agg[key]["av"] += a[av_k]
        return [{"metro": v["metro"], "district": v["district"],
                 "onRentHours": v["on"], "availableHours": v["av"],
                 "utilizationPct": _util_pct(v["on"], v["av"])}
                for v in agg.values()]

    def _district_rows(window: int) -> list[dict]:
        on_k, av_k = f"on{window}", f"av{window}"
        agg: dict[str, dict] = {}
        for a in loc_agg.values():
            key = a["district"]
            if key not in agg:
                agg[key] = {"district": key, "on": 0.0, "av": 0.0}
            agg[key]["on"] += a[on_k]; agg[key]["av"] += a[av_k]
        return [{"district": k, "onRentHours": v["on"], "availableHours": v["av"],
                 "utilizationPct": _util_pct(v["on"], v["av"])}
                for k, v in agg.items()]

    last_day = u_filtered[0]["last_day"] if u_filtered else None

    def _summary(window: int) -> dict:
        if not loc_agg:
            return {
                "onRentHours": None,
                "availableHours": None,
                "vehiclesOnRentLastDay": None,
                "vehiclesIdleLastDay": None,
                "lastDay": None,
            }
        on_k, av_k = f"on{window}", f"av{window}"
        on = sum(a[on_k] for a in loc_agg.values())
        av = sum(a[av_k] for a in loc_agg.values())
        return {
            "onRentHours": on,
            "availableHours": av,
            "vehiclesOnRentLastDay": sum(a["on_rent_last"] for a in loc_agg.values()),
            "vehiclesIdleLastDay": sum(a["idle_last"] for a in loc_agg.values()),
            "lastDay": last_day,
        }

    data_as_of_util = last_day
    util_body = _view_body({
        "basis": "on_rent",  # G9-D4: rental views carry basis "on_rent"
        "last_day": last_day,
        "location":  {"1": _loc_rows(1), "7": _loc_rows(7), "30": _loc_rows(30)},
        "vehicle":   {"1": _veh_rows(1), "7": _veh_rows(7), "30": _veh_rows(30)},
        "metro":     {"1": _metro_rows(1), "7": _metro_rows(7), "30": _metro_rows(30)},
        "district":  {"1": _district_rows(1), "7": _district_rows(7), "30": _district_rows(30)},
        "summary":   {"1": _summary(1), "7": _summary(7), "30": _summary(30)},
    }, computed_iso, data_as_of_util)

    # ------------------------------------------------------------------
    # DEMAND (D11)
    # ------------------------------------------------------------------
    d_filtered = [r for r in demand_rows if r.get("location_id") in loc_ids]
    run_date = d_filtered[0]["run_date"] if d_filtered else None
    data_as_of_dem = d_filtered[0]["data_as_of"] if d_filtered else None

    def _horizon_days(row: dict) -> int:
        try:
            fd = datetime.date.fromisoformat(row["forecast_date"])
            rd = datetime.date.fromisoformat(row["run_date"])
            return (fd - rd).days
        except (ValueError, KeyError):
            return 0

    demand_rows_out = [{
        "locationId": r["location_id"],
        "locationName": next(
            (l.get("locationName", "") for l in locations if l.get("locationId") == r["location_id"]), ""),
        "forecastDate": r["forecast_date"],
        "horizonDays": _horizon_days(r),
        "forecastHours": r["forecast_hours"],
        "pickupHours": r["pickup_hours"],
        "method": r["method"],
        "mape28d": r["mape_28d"],
    } for r in d_filtered]

    demand_body = _view_body({
        "run_date": run_date,
        "rows": demand_rows_out,
    }, computed_iso, data_as_of_dem)

    # ------------------------------------------------------------------
    # GAPS (D11) — grouped by horizon_days 7 and 30
    # ------------------------------------------------------------------
    g_filtered = [r for r in gap_rows if r.get("location_id") in loc_ids]
    materialised_on = g_filtered[0]["materialised_on"] if g_filtered else None
    data_as_of_gaps = g_filtered[0]["data_as_of"] if g_filtered else None

    def _gaps_horizon(h: int) -> dict:
        hrs = [r for r in g_filtered if r.get("horizon_days") == h]
        if not hrs:
            return {
                "summary": {
                    "deficitLocations": None,
                    "surplusLocations": None,
                    "balancedLocations": None,
                    "vehiclesShort": None,
                },
                "rows": [],
            }
        deficit = sum(1 for r in hrs if r["status"] == "deficit")
        surplus = sum(1 for r in hrs if r["status"] == "surplus")
        balanced = sum(1 for r in hrs if r["status"] == "balanced")
        short = sum(r["vehicles_short"] for r in hrs)
        loc_rows = []
        for r in hrs:
            loc_meta = next((l for l in locations if l.get("locationId") == r["location_id"]), {})
            loc_rows.append({
                "locationId": r["location_id"],
                "locationName": loc_meta.get("locationName", ""),
                "metro": loc_meta.get("metro", ""),
                "status": r["status"],
                "forecastHours": r["forecast_hours"],
                "supplyVehicles": r["supply_vehicles"],
                "forecastUtilizationPct": round(r["forecast_utilization_pct"] * 100, 1)
                if r["forecast_utilization_pct"] is not None else None,
                "vehiclesShort": r["vehicles_short"],
                "vehiclesSpare": r["vehicles_spare"],
            })
        return {
            "summary": {
                "deficitLocations": deficit,
                "surplusLocations": surplus,
                "balancedLocations": balanced,
                "vehiclesShort": short,
            },
            "rows": loc_rows,
        }

    gaps_body = _view_body({
        "materialised_on": materialised_on,
        "horizons": {"7": _gaps_horizon(7), "30": _gaps_horizon(30)},
    }, computed_iso, data_as_of_gaps)

    # ------------------------------------------------------------------
    # OUTCOMES (D11) — filter by fleet_id, keep all locations
    # ------------------------------------------------------------------
    o_filtered = [r for r in outcome_rows if r.get("fleet_id") == fleet_id]
    outcome_rows_out = [{
        "moveId": r["move_id"],
        "fromLocationId": r["from_location_id"],
        "toLocationId": r["to_location_id"],
        "effectiveDate": r["effective_date"],
        "reviewAvailableOn": r["review_available_on"],
        "predictedOnRentHoursGain": r["predicted_on_rent_hours_gain"],
        "predictedTurnawaysAvoided": r["predicted_turnaways_avoided"],
        "actualOnRentHoursGain": r["actual_on_rent_hours_gain"],
        "actualTurnawaysAtDestination": r["actual_turnaways_at_destination"],
        "sourceActualTurnaways": r["source_actual_turnaways"],
        "ratioHours": r["ratio_hours"],
        "method": r["method"],
    } for r in o_filtered]

    outcomes_body = _view_body({"rows": outcome_rows_out}, computed_iso)

    return [
        (f"utilization-{scope}", {"dataset": "utilization", "fleetId": fleet_id}, util_body),
        (f"demand-{scope}",      {"dataset": "demand",      "fleetId": fleet_id}, demand_body),
        (f"gaps-{scope}",        {"dataset": "gaps",        "fleetId": fleet_id}, gaps_body),
        (f"outcomes-{scope}",    {"dataset": "outcomes",    "fleetId": fleet_id}, outcomes_body),
    ]



# ---------------------------------------------------------------------------
# build_depot_util_view — depot fleet utilization (G9-D4)
# ---------------------------------------------------------------------------

def build_depot_util_view(
    fleet_id: str,
    locations: list[dict],
    util_rows: list[dict],
    vehicle_ids: dict[str, str | None],
    computed_iso: str,
) -> list[tuple[str, dict, dict]]:
    """Build the utilization-only view for one depot fleet.

    Returns a list with exactly one ``(name, scope, body)`` triple.
    The view body carries ``basis: "trips"`` (G9-D4).  No demand, gaps or outcomes
    views are built for depot fleets.  The aggregation is identical to the rental
    utilization path in ``build_views``; the same ``parse_utilization_row`` rows are
    accepted because ``_SQL_DEPOT_UTILIZATION`` aliases ``trip_hours AS on_rent_hours``.
    """
    scope = lifecycle_cache.scope_name(fleet_id)
    loc_ids = {loc["locationId"] for loc in locations if loc.get("locationId")}
    # W3: filter by both fleet_id and location_id — location ids are only unique
    # within a fleet (storage_stack.py key is (fleetId, locationId)).
    u_filtered = [
        r for r in util_rows
        if r.get("fleet_id") == fleet_id and r.get("location_id") in loc_ids
    ]

    loc_agg: dict[str, dict] = {}
    for r in u_filtered:
        lid = r["location_id"]
        if lid not in loc_agg:
            loc_meta = next((l for l in locations if l.get("locationId") == lid), {})
            loc_agg[lid] = {
                "locationId": lid,
                "locationName": loc_meta.get("locationName", ""),
                "metro": loc_meta.get("metro", ""),
                "district": loc_meta.get("district", ""),
                "locationType": loc_meta.get("locationType", ""),
                "on1": 0.0, "av1": 0.0,
                "on7": 0.0, "av7": 0.0,
                "on30": 0.0, "av30": 0.0,
                "vehicles": 0,
                "on_rent_last": 0, "idle_last": 0,
            }
        a = loc_agg[lid]
        a["on1"] += r["on_rent_h_1"]; a["av1"] += r["avail_h_1"]
        a["on7"] += r["on_rent_h_7"]; a["av7"] += r["avail_h_7"]
        a["on30"] += r["on_rent_h_30"]; a["av30"] += r["avail_h_30"]
        a["vehicles"] += 1
        if r.get("on_rent_last_day"):
            a["on_rent_last"] += 1
        if r.get("idle_last_day"):
            a["idle_last"] += 1

    def _loc_rows(window: int) -> list[dict]:
        on_k, av_k = f"on{window}", f"av{window}"
        return [{
            "locationId": a["locationId"],
            "locationName": a["locationName"],
            "metro": a["metro"],
            "district": a["district"],
            "locationType": a["locationType"],
            "vehicles": a["vehicles"],
            "onRentHours": a[on_k],
            "availableHours": a[av_k],
            "utilizationPct": _util_pct(a[on_k], a[av_k]),
        } for a in loc_agg.values()]

    def _veh_rows(window: int) -> list[dict]:
        on_k, av_k = f"on_rent_h_{window}", f"avail_h_{window}"
        return [{
            "vin": r["vin"],
            "vehicleId": vehicle_ids.get(r["vin"]),
            "locationId": r["location_id"],
            "onRentHours": r[on_k],
            "availableHours": r[av_k],
            "utilizationPct": _util_pct(r[on_k], r[av_k]),
            "onRentLastDay": r.get("on_rent_last_day", False),
            "idleLastDay": r.get("idle_last_day", False),
        } for r in u_filtered]

    def _metro_rows(window: int) -> list[dict]:
        on_k, av_k = f"on{window}", f"av{window}"
        agg: dict[str, dict] = {}
        for a in loc_agg.values():
            key = a["metro"]
            if key not in agg:
                agg[key] = {"metro": key, "district": a["district"], "on": 0.0, "av": 0.0}
            agg[key]["on"] += a[on_k]; agg[key]["av"] += a[av_k]
        return [{"metro": v["metro"], "district": v["district"],
                 "onRentHours": v["on"], "availableHours": v["av"],
                 "utilizationPct": _util_pct(v["on"], v["av"])}
                for v in agg.values()]

    def _district_rows(window: int) -> list[dict]:
        on_k, av_k = f"on{window}", f"av{window}"
        agg: dict[str, dict] = {}
        for a in loc_agg.values():
            key = a["district"]
            if key not in agg:
                agg[key] = {"district": key, "on": 0.0, "av": 0.0}
            agg[key]["on"] += a[on_k]; agg[key]["av"] += a[av_k]
        return [{"district": k, "onRentHours": v["on"], "availableHours": v["av"],
                 "utilizationPct": _util_pct(v["on"], v["av"])}
                for k, v in agg.items()]

    last_day = u_filtered[0]["last_day"] if u_filtered else None

    def _summary(window: int) -> dict:
        if not loc_agg:
            return {
                "onRentHours": None, "availableHours": None,
                "vehiclesOnRentLastDay": None, "vehiclesIdleLastDay": None,
                "lastDay": None,
            }
        on_k, av_k = f"on{window}", f"av{window}"
        on = sum(a[on_k] for a in loc_agg.values())
        av = sum(a[av_k] for a in loc_agg.values())
        return {
            "onRentHours": on, "availableHours": av,
            "vehiclesOnRentLastDay": sum(a["on_rent_last"] for a in loc_agg.values()),
            "vehiclesIdleLastDay": sum(a["idle_last"] for a in loc_agg.values()),
            "lastDay": last_day,
        }

    util_body = _view_body({
        "basis": "trips",  # G9-D4: depot views carry basis "trips"
        "last_day": last_day,
        "location":  {"1": _loc_rows(1), "7": _loc_rows(7), "30": _loc_rows(30)},
        "vehicle":   {"1": _veh_rows(1), "7": _veh_rows(7), "30": _veh_rows(30)},
        "metro":     {"1": _metro_rows(1), "7": _metro_rows(7), "30": _metro_rows(30)},
        "district":  {"1": _district_rows(1), "7": _district_rows(7), "30": _district_rows(30)},
        "summary":   {"1": _summary(1), "7": _summary(7), "30": _summary(30)},
    }, computed_iso, last_day)

    return [(
        f"utilization-{scope}",
        {"dataset": "utilization", "fleetId": fleet_id},
        util_body,
    )]


# ---------------------------------------------------------------------------
# refresh_rebalance_cache — orchestrator (G7E-D7)
# ---------------------------------------------------------------------------

_DATASETS = ("utilization", "demand", "gaps", "outcomes")


def refresh_rebalance_cache(
    athena_client: Any,
    ddb_client: Any,
    *,
    fleet_ids: list[str],
    depot_fleet_ids: list[str] = [],  # noqa: B006 - default is not mutated
    locations_table: str,
    vehicles_map: dict[str, str | None],
    now: datetime.datetime,
    deadline: float | None = None,
    clock: Any = None,
    publish: Callable[..., Any],
) -> dict[str, Any]:
    """Refresh the fleet-rebalancing cache for all ``fleet_ids`` (rental) and
    ``depot_fleet_ids`` (depot, G9-D4).

    The four rental datasets and the fifth depot dataset each fail independently;
    status is ``refreshed`` when all applicable datasets succeed, ``partial`` when
    some fail.  Raises ``RuntimeError`` with exception TYPE names when every applicable
    dataset fails, or when there are rental fleets and all four rental reads fail
    regardless of the depot outcome (G9-D9: the previous generation keeps serving
    for up to 26 h).

    ``publish(fleet_ids, views)`` is called once with the combined views of all
    successful fleets so that a single lifecycle_cache generation covers every fleet.
    ``vehicles_map`` is ``{vin: vehicleId}`` from the vehicles table scan.
    ``depot_fleet_ids`` is empty for a rental-only run (no depot read is made).
    """
    computed_iso = now.isoformat()
    ok: dict[str, bool] = {d: False for d in _DATASETS}
    errors: dict[str, str] = {}

    # Track the fifth dataset when depot fleets exist (G9-D4).
    _DEPOT_DATASET = "depot_utilization"
    if depot_fleet_ids:
        ok[_DEPOT_DATASET] = False

    # Fetch the four rental datasets once (shared across rental fleets).
    raw_util: list[dict] = []
    raw_demand: list[dict] = []
    raw_gaps: list[dict] = []
    raw_outcomes: list[dict] = []
    raw_depot_util: list[dict] = []

    def _fetch_util() -> None:
        nonlocal raw_util
        raw_util = [parse_utilization_row(r)
                    for r in _rows(_SQL_UTILIZATION, athena_client, deadline, clock)]
        ok["utilization"] = True

    def _fetch_demand() -> None:
        nonlocal raw_demand
        raw_demand = [parse_demand_row(r)
                      for r in _rows(_SQL_DEMAND, athena_client, deadline, clock)]
        ok["demand"] = True

    def _fetch_gaps() -> None:
        nonlocal raw_gaps
        raw_gaps = [parse_gap_row(r)
                    for r in _rows(_SQL_GAPS, athena_client, deadline, clock)]
        ok["gaps"] = True

    def _fetch_outcomes() -> None:
        nonlocal raw_outcomes
        raw_outcomes = [parse_outcome_row(r)
                        for r in _rows(_SQL_OUTCOMES, athena_client, deadline, clock)]
        ok["outcomes"] = True

    def _fetch_depot_util() -> None:
        nonlocal raw_depot_util
        raw_depot_util = [parse_utilization_row(r)
                          for r in _rows(_SQL_DEPOT_UTILIZATION, athena_client, deadline, clock)]
        ok[_DEPOT_DATASET] = True

    import logging as _logging  # noqa: PLC0415
    import traceback as _traceback  # noqa: PLC0415
    _log = _logging.getLogger(__name__)

    rental_fetches = [
        ("utilization", _fetch_util),
        ("demand",      _fetch_demand),
        ("gaps",        _fetch_gaps),
        ("outcomes",    _fetch_outcomes),
    ] if fleet_ids else []  # S2 (G9-D4): skip all four rental reads when there is no rental fleet.
    # Only run depot read when there are depot fleets to build views for.
    depot_fetches = [(_DEPOT_DATASET, _fetch_depot_util)] if depot_fleet_ids else []

    for dataset, fn in rental_fetches + depot_fetches:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            errors[dataset] = type(exc).__name__
            _log.error("rebalance refresh: %s failed: %s\n%s", dataset, type(exc).__name__,
                       "".join(_traceback.format_tb(exc.__traceback__)))

    # Collect rental fleet views.
    all_successful: list[tuple] = []
    for fleet_id in fleet_ids:
        locs = fleet_locations(ddb_client, locations_table, fleet_id)
        views = build_views(
            fleet_id=fleet_id,
            locations=locs,
            util_rows=raw_util if ok["utilization"] else [],
            demand_rows=raw_demand if ok["demand"] else [],
            gap_rows=raw_gaps if ok["gaps"] else [],
            outcome_rows=raw_outcomes if ok["outcomes"] else [],
            vehicle_ids=vehicles_map,
            computed_iso=computed_iso,
        )
        # Keep only views for datasets that succeeded.
        successful_views = [
            (name, scope, body) for name, scope, body in views
            if ok.get(scope.get("dataset", ""), False)
        ]
        all_successful.extend(successful_views)

    # Collect depot fleet views (utilization only, G9-D4).
    for fleet_id in depot_fleet_ids:
        locs = fleet_locations(ddb_client, locations_table, fleet_id)
        if ok.get(_DEPOT_DATASET, False):
            depot_views = build_depot_util_view(
                fleet_id=fleet_id,
                locations=locs,
                util_rows=raw_depot_util,
                vehicle_ids=vehicles_map,
                computed_iso=computed_iso,
            )
            all_successful.extend(depot_views)

    # publish covers both rental and depot fleet IDs together.
    all_fleet_ids = fleet_ids + depot_fleet_ids

    # W2 (G9-D9): when rental fleets exist and every rental read failed, raise before
    # publishing anything — the previous generation keeps serving both kinds for up to 26 h.
    if fleet_ids and not any(ok.get(d, False) for d in _DATASETS):
        raise RuntimeError(
            "rebalance cache refresh failed: all rental reads failed: "
            + " ".join(f"{d}={errors.get(d)}" for d in _DATASETS)
        )

    if all_successful:
        publish(all_fleet_ids, all_successful)

    if not any(ok.values()):
        raise RuntimeError(
            "rebalance cache refresh failed: "
            + " ".join(f"{d}={errors.get(d)}" for d in list(_DATASETS) + (
                [_DEPOT_DATASET] if depot_fleet_ids else []
            ))
        )

    # status: "refreshed" when all tracked datasets succeeded, "partial" otherwise.
    # Only datasets that actually ran are tracked: rental datasets only when fleet_ids is
    # non-empty (S2: they are skipped for depot-only runs).
    all_tracked = (list(_DATASETS) if fleet_ids else []) + ([_DEPOT_DATASET] if depot_fleet_ids else [])
    return {
        "status": "refreshed" if all(ok.get(d, False) for d in all_tracked) else "partial",
        "computedAt": computed_iso,
        "datasets": {d: ("ok" if ok.get(d, False) else "failed") for d in all_tracked},
    }
