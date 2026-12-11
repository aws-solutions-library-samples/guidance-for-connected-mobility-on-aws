"""rebalance_source — pure read functions over precomputed fleet-rebalancing views.

Spec: AVX `.kiro/specs/2026-10-06-fi-rebalancing-stage-e/` G7E-D2, D3, D6; G9-D4.
Route contract: `docs/fi-rebalancing-api.md`.

Cache substrate: S3 views published by the ``refresh-rebalance-cache`` task
(daily at 06:40 UTC) through ``lifecycle_cache.publish``, kind ``rebalance``,
root ``rebalance_views_root()``, max age 26 h.

Fleet kinds (G9-D4):
  ``rental`` — ``REBALANCE_FLEET_TYPES``; ``utilization``, ``demand``, ``gaps`` load views.
  ``depot`` — ``DEPOT_FLEET_TYPES``; ``utilization`` loads a depot view (basis "trips");
              ``demand`` and ``gaps`` return the depot response.
  ``neither`` — any other type, no type, absent or unreadable record: fails closed.
  ``locations`` and ``moves`` work normally for every kind.

Unavailable (no manifest, stale > 26 h, malformed): the route returns 200 with
``{unavailable: true, reason, lastComputedAt}`` and every data field null.
Never emit 0 for a missing figure; ``utilizationPct`` must be null when
``availableHours`` is 0.
"""
from __future__ import annotations

import datetime
import logging
from typing import Any

try:
    from services.fleet_intelligence import lifecycle_cache
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import lifecycle_cache  # type: ignore

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants (G7E-D2, G7E-D3)
# ---------------------------------------------------------------------------

REBALANCE_MAX_AGE_SECONDS = 26 * 3600

_DIMENSIONS = ("location", "vehicle", "metro", "district")
_UTIL_DAYS = (1, 7, 30)
_DEMAND_DAYS = (7, 30)
_HORIZONS = (7, 30)

_MAX_FUTURE_SKEW_SECONDS = 5 * 60


# Fleet types rebalancing (rental utilization + demand + gaps) applies to.
# Must equal the CMS page's set, fiApiSources.ts UTILIZATION_FLEET_TYPES.
REBALANCE_FLEET_TYPES = frozenset({"rental"})

# Fleet types that have trip-based utilization (G9-D4).
# Depot fleets get a utilization view on /utilization; /demand and /gaps return the
# depot response (no demand or moves per U5).
DEPOT_FLEET_TYPES = frozenset({"delivery", "field", "public"})

# Route-specific depot messages (G9-D4). "Unavailable until trip history arrives" is gone.
_DEPOT_MESSAGE_DEMAND = "Demand forecasts and moves apply to rental and car-share fleets."
_DEPOT_MESSAGE_UTIL_NEITHER = "Fleet utilization applies to rental, car-share and depot fleets."


class FleetTypeUnavailable(Exception):
    """A fleet record couldn't be read. The message is the exception TYPE name only."""


def is_rebalance_fleet_type(fleet_type: Any) -> bool:
    """True only for a string ``fleetType`` in REBALANCE_FLEET_TYPES (trimmed, case-folded).

    Fails closed: another or an unknown type, a non-string, an empty or absent value all
    make the fleet not a rental fleet.
    """
    return isinstance(fleet_type, str) and fleet_type.strip().lower() in REBALANCE_FLEET_TYPES


def is_depot_fleet_type(fleet_type: Any) -> bool:
    """True only for a string ``fleetType`` in DEPOT_FLEET_TYPES (trimmed, case-folded).

    Fails closed: anything outside DEPOT_FLEET_TYPES (including rental, unknown types,
    non-strings, empty strings, None) is False.
    """
    return isinstance(fleet_type, str) and fleet_type.strip().lower() in DEPOT_FLEET_TYPES


def fleet_has_rebalancing(fleet_id: str, table_fn: Any, fleets_table: str) -> bool:
    """Request path: is ``fleet_id``'s CMS fleet record rental-typed? (GetItem, resource Table.)

    No record, or no rental ``fleetType``, is False. Raises ``FleetTypeUnavailable`` when the
    record can't be read (an unset table name fails the GetItem too), so a read failure is
    never mistaken for either answer. Call only after the caller is authorized for the fleet.
    """
    try:
        resp = table_fn(fleets_table).get_item(
            Key={"fleetId": fleet_id}, ProjectionExpression="fleetType"
        )
    except Exception as exc:  # noqa: BLE001 - the type name only, never the message
        raise FleetTypeUnavailable(type(exc).__name__) from None
    item = resp.get("Item") if isinstance(resp, dict) else None
    return is_rebalance_fleet_type(item.get("fleetType") if isinstance(item, dict) else None)


def fleet_rebalance_kind(fleet_id: str, table_fn: Any, fleets_table: str) -> str:
    """Return the fleet's kind in one DynamoDB GetItem (G9-D4).

    Returns ``"rental"`` when the fleet record has a rental ``fleetType``,
    ``"depot"`` when it has a depot ``fleetType``, or ``"neither"`` otherwise
    (absent record, absent/unknown/non-string fleetType).
    Raises ``FleetTypeUnavailable`` when the record can't be read, so a read
    failure is never treated as any kind.  Call only after ``_authorize_or_403``.
    """
    try:
        resp = table_fn(fleets_table).get_item(
            Key={"fleetId": fleet_id}, ProjectionExpression="fleetType"
        )
    except Exception as exc:  # noqa: BLE001 - the type name only, never the message
        raise FleetTypeUnavailable(type(exc).__name__) from None
    item = resp.get("Item") if isinstance(resp, dict) else None
    ft = item.get("fleetType") if isinstance(item, dict) else None
    if is_rebalance_fleet_type(ft):
        return "rental"
    if is_depot_fleet_type(ft):
        return "depot"
    return "neither"



def partition_fleet_kinds(
    ddb_client: Any, fleets_table: str, fleet_ids: Any
) -> tuple[list[str], list[str]]:
    """Refresh path: partition fleet_ids into (rental_ids, depot_ids), sorted.

    One GetItem per distinct non-empty fleet id so the refresh never makes two
    calls per fleet (G9-D4).  Raises ``FleetTypeUnavailable`` on the first failed
    read.  Fleets of neither kind (unknown type, absent record) are excluded from
    both lists — the refresh never builds views for them.
    """
    rental: list[str] = []
    depot: list[str] = []
    for fid in sorted({f for f in fleet_ids if isinstance(f, str) and f}):
        try:
            resp = ddb_client.get_item(
                TableName=fleets_table,
                Key={"fleetId": {"S": fid}},
                ProjectionExpression="fleetType",
            )
        except Exception as exc:  # noqa: BLE001 - the type name only, never the message
            raise FleetTypeUnavailable(type(exc).__name__) from None
        item = resp.get("Item") if isinstance(resp, dict) else None
        attr = item.get("fleetType") if isinstance(item, dict) else None
        ft = attr.get("S") if isinstance(attr, dict) else None
        if is_rebalance_fleet_type(ft):
            rental.append(fid)
        elif is_depot_fleet_type(ft):
            depot.append(fid)
    return rental, depot



# ---------------------------------------------------------------------------
# Cache access (G7E-D2)
# ---------------------------------------------------------------------------

def view_name(dataset: str, fleet_id: str) -> str:
    """S3 object name for one fleet's dataset view."""
    return f"{dataset}-{lifecycle_cache.scope_name(fleet_id)}"


def load(dataset: str, fleet_id: str) -> dict[str, Any]:
    """Load a rebalance view from S3. Raises ``lifecycle_cache.ViewUnavailable``."""
    root = lifecycle_cache.rebalance_views_root()
    manifest = lifecycle_cache.load_manifest(
        0,
        kind=lifecycle_cache.KIND_REBALANCE,
        root=root,
        max_age_seconds=REBALANCE_MAX_AGE_SECONDS,
    )
    name = view_name(dataset, fleet_id)
    scope: dict[str, Any] = {"dataset": dataset, "fleetId": fleet_id}
    return lifecycle_cache.load_view(
        manifest, lifecycle_cache.KIND_REBALANCE, name, scope=scope
    )



# ---------------------------------------------------------------------------
# Unavailable and depot helpers (G7E-D3, D6)
# ---------------------------------------------------------------------------

def unavailable_response(
    reason: str, last_computed_at: str | None = None
) -> dict[str, Any]:
    """Unavailable body: ``{unavailable: true, reason, lastComputedAt}`` (D6)."""
    return {
        "unavailable": True,
        "reason": reason,
        "lastComputedAt": last_computed_at,
    }


def depot_response(route: str, fleet_id: str) -> dict[str, Any]:
    """Response for a non-rental or neither fleet on utilization/demand/gaps routes (G9-D4).

    /demand and /gaps: "Demand forecasts and moves apply to rental and car-share fleets."
    /utilization (neither kind): "Fleet utilization applies to rental, car-share and depot fleets."
    """
    if route in ("demand", "gaps"):
        message = _DEPOT_MESSAGE_DEMAND
    else:
        message = _DEPOT_MESSAGE_UTIL_NEITHER
    return {
        "fleetId": fleet_id,
        "unavailable": True,
        "depot_message": message,
        # All data fields null so callers never render 0 for a depot.
        "data": None,
        "rows": None,
        "summary": None,
    }



# ---------------------------------------------------------------------------
# Cache age helper
# ---------------------------------------------------------------------------

def _cache_age_hours(computed_at: str | None) -> float | None:
    if not isinstance(computed_at, str):
        return None
    try:
        t = datetime.datetime.fromisoformat(computed_at)
        if t.tzinfo is None:
            return None
        now = datetime.datetime.now(datetime.timezone.utc)
        return (now - t).total_seconds() / 3600
    except (ValueError, OverflowError):
        return None


# ---------------------------------------------------------------------------
# Query-param validation helpers
# ---------------------------------------------------------------------------

def _require_int_choice(
    value: Any,
    allowed: tuple[int, ...],
    param: str,
    *,
    default: int | None = None,
) -> int:
    """Parse ``value`` (string or int) and validate it is in ``allowed``.

    When ``value`` is None and ``default`` is provided, ``default`` is returned.
    A non-None value that is not in ``allowed`` always raises ``ValueError``.
    """
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"{param} is required; must be one of {list(allowed)}")
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid {param}; must be one of {list(allowed)}") from None
    if v not in allowed:
        raise ValueError(f"Invalid {param}; must be one of {list(allowed)}")
    return v


def _optional_str(value: Any, max_len: int = 128) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_len or not value.strip():
        raise ValueError("Invalid locationId")
    return value


# ---------------------------------------------------------------------------
# Shape check helper (G7E-D11)
# ---------------------------------------------------------------------------

def _check_view_shape(view: dict[str, Any], required_keys: tuple[str, ...]) -> None:
    """Raise ``ViewUnavailable(REASON_UNEXPECTED_SHAPE)`` when any required key is absent."""
    missing = [k for k in required_keys if k not in view]
    if missing:
        raise lifecycle_cache.ViewUnavailable(
            lifecycle_cache.REASON_UNEXPECTED_SHAPE,
            view.get("computed_at"),
        )



# ---------------------------------------------------------------------------
# Response builders (G7E-D6)
# ---------------------------------------------------------------------------

def utilization_response(
    fleet_id: str, qs: dict[str, Any], view: dict[str, Any]
) -> dict[str, Any]:
    """Build the /utilization API response from a loaded view.

    Raises ``ValueError`` for an invalid dimension, days or locationId.
    ``utilizationPct`` is null when ``availableHours`` is 0 (D6: never emit 0).
    """
    dimension = qs.get("dimension") or "location"  # default per D11
    if dimension not in _DIMENSIONS:
        raise ValueError(
            f"dimension must be one of {list(_DIMENSIONS)}"
        )
    days = _require_int_choice(qs.get("days"), _UTIL_DAYS, "days", default=7)
    location_id = _optional_str(qs.get("locationId"))

    # Commit 5: raise REASON_UNEXPECTED_SHAPE when the view is malformed (D11)
    _check_view_shape(view, ("location", "vehicle", "metro", "district", "summary"))

    computed_at = view.get("computed_at")
    data_as_of = view.get("data_as_of")
    basis = view.get("basis", "on_rent")  # "on_rent" (rental) or "trips" (depot); G9-D4

    # View stores rows keyed by dimension -> str(days) -> list
    dim_data = (view.get(dimension) or {})
    rows: list[dict] = list(dim_data.get(str(days)) or [])
    if location_id is not None:
        rows = [r for r in rows if r.get("locationId") == location_id]

    # Commit 3: never sum missing figures as 0 (D11)
    # summary_src is None when the key is absent; an empty dict means no data for this window.
    summaries = view.get("summary") or {}
    summary_src = summaries.get(str(days))  # None when key is absent

    if summary_src is not None:
        on_rent = summary_src.get("onRentHours")
        available = summary_src.get("availableHours")
        vehicles_on_rent = summary_src.get("vehiclesOnRentLastDay")
        vehicles_idle = summary_src.get("vehiclesIdleLastDay")
        last_day_s = summary_src.get("lastDay") or view.get("last_day")
    else:
        on_rent = None
        available = None
        vehicles_on_rent = None
        vehicles_idle = None
        last_day_s = None

    # Commit 4: utilizationPct is a percentage (0–100, 1 decimal), null when avail=0 (D11)
    util_pct: float | None
    if on_rent is None or available is None or available == 0:
        util_pct = None
    else:
        util_pct = round(on_rent / available * 100, 1)

    summary = {
        "utilizationPct": util_pct,
        "onRentHours": on_rent,
        "availableHours": available,
        "vehiclesOnRentLastDay": vehicles_on_rent,
        "vehiclesIdleLastDay": vehicles_idle,
        "lastDay": last_day_s,
    }

    return {
        "fleetId": fleet_id,
        "basis": basis,
        "dimension": dimension,
        "days": days,
        "dataAsOf": data_as_of,
        "computedAt": computed_at,
        "cacheAgeHours": _cache_age_hours(computed_at),
        "summary": summary,
        "rows": rows,
    }


def demand_response(
    fleet_id: str, qs: dict[str, Any], view: dict[str, Any]
) -> dict[str, Any]:
    """Build the /demand API response from a loaded view.

    Raises ``ValueError`` for an invalid days or locationId.
    """
    days = _require_int_choice(qs.get("days"), _DEMAND_DAYS, "days", default=7)
    location_id = _optional_str(qs.get("locationId"))

    # Commit 5: raise REASON_UNEXPECTED_SHAPE when the view is malformed (D11)
    _check_view_shape(view, ("run_date", "rows"))

    computed_at = view.get("computed_at")
    data_as_of = view.get("data_as_of")
    run_date = view.get("run_date")

    rows: list[dict] = list(view.get("rows") or [])
    # Filter by forecast horizon (days ahead) and optionally locationId
    rows = [r for r in rows if (r.get("horizonDays") or 0) <= days]
    if location_id is not None:
        rows = [r for r in rows if r.get("locationId") == location_id]

    return {
        "fleetId": fleet_id,
        "days": days,
        "runDate": run_date,
        "dataAsOf": data_as_of,
        "computedAt": computed_at,
        "cacheAgeHours": _cache_age_hours(computed_at),
        "rows": rows,
    }


def gaps_response(
    fleet_id: str, qs: dict[str, Any], view: dict[str, Any]
) -> dict[str, Any]:
    """Build the /gaps API response from a loaded view.

    Raises ``ValueError`` for an invalid horizon.
    """
    horizon = _require_int_choice(qs.get("horizon"), _HORIZONS, "horizon", default=7)

    # Commit 5: raise REASON_UNEXPECTED_SHAPE when the view is malformed (D11)
    _check_view_shape(view, ("horizons",))

    computed_at = view.get("computed_at")
    data_as_of = view.get("data_as_of")
    materialised_on = view.get("materialised_on")

    # Read from horizons[str(horizon)] — D11 view shape (not top-level summary/rows)
    horizons = view.get("horizons") or {}
    horizon_data = horizons.get(str(horizon)) or {}
    summary = horizon_data.get("summary")
    rows: list[dict] = list(horizon_data.get("rows") or [])

    return {
        "fleetId": fleet_id,
        "horizon": horizon,
        "dataAsOf": data_as_of,
        "materialisedOn": materialised_on,
        "computedAt": computed_at,
        "cacheAgeHours": _cache_age_hours(computed_at),
        "summary": summary,
        "rows": rows,
    }



# ---------------------------------------------------------------------------
# locations_response (G7E-D6): live DynamoDB reads
# ---------------------------------------------------------------------------

def locations_response(
    fleet_id: str,
    table_fn: Any,
    locations_table: str,
    vehicles_table: str,
    fleets_table: str,
) -> dict[str, Any]:
    """Return the /locations response body (live DynamoDB, no view cache).

    Performs a paged Query on ``locations_table`` (fleet partition) and one
    paged Scan on ``vehicles_table`` (FilterExpression on fleetId, projection
    to locationId only) to count ``assignedVehicles`` per location.
    ``rebalancing`` is the fleet record's type (``fleet_has_rebalancing`` on
    ``fleets_table``). If that record can't be read, ``rebalancing`` is None and the
    locations are still returned: the vehicle page shows every fleet's assigned location
    from this route, and None is neither rental nor depot (the page reads anything but
    true as "no move history"). The locations Query and vehicles Scan still raise.
    """
    loc_table = table_fn(locations_table)

    # --- Collect all location rows for this fleet (paged Query) ---
    locations: list[dict] = []
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": "fleetId = :fid",
        "ExpressionAttributeValues": {":fid": fleet_id},
    }
    while True:
        page = loc_table.query(**kwargs)
        locations.extend(page.get("Items") or [])
        lek = page.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek

    # --- Count assigned vehicles per locationId (paged Scan) ---
    veh_table = table_fn(vehicles_table)
    counts: dict[str, int] = {}
    scan_kwargs: dict[str, Any] = {
        "FilterExpression": "fleetId = :fid",
        "ExpressionAttributeValues": {":fid": fleet_id},
        "ProjectionExpression": "locationId",
    }
    while True:
        page = veh_table.scan(**scan_kwargs)
        for item in page.get("Items") or []:
            lid = item.get("locationId")
            if lid:
                counts[lid] = counts.get(lid, 0) + 1
        lek = page.get("LastEvaluatedKey")
        if not lek:
            break
        scan_kwargs["ExclusiveStartKey"] = lek

    # --- Build the response ---
    rebalancing: bool | None
    try:
        rebalancing = fleet_has_rebalancing(fleet_id, table_fn, fleets_table)
    except FleetTypeUnavailable as exc:
        _LOG.error("rebalancing fleet type unreadable on /locations: %s", exc)
        rebalancing = None
    result_locations = []
    for loc in locations:
        lid = loc.get("locationId")
        entry = dict(loc)
        entry["assignedVehicles"] = counts.get(lid, 0)
        result_locations.append(entry)

    return {
        "fleetId": fleet_id,
        "rebalancing": rebalancing,
        "locations": result_locations,
        "cachedAt": None,
    }
