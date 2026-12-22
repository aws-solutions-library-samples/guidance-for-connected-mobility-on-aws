# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fleet-wide KPI counts for `GET /api/v1/vehicles`.

issues/2026-10-01-cms-ig-capture-defects/

The Vehicles page showed "Connected 0" and "Needs Service 100" for a fleet
with a connected vehicle in it. Two defects produced that:

* **Connected was counted over one page.** The UI filtered the 25 rows it had
  loaded, so a connected vehicle on page 4 counted as 0 until a search put it
  on page 1. The count is now computed here over every vehicle that matches
  the request's filters, before pagination.
* **Needs Service was not a service measure.** It was `total - connected`, so
  every offline vehicle "needed service". It now counts vehicles with at least
  one OPEN maintenance alert, the same table the Maintenance Alerts page reads.

`connected` uses `connection_status.resolve_connection_status`, the single
rule for that question, so a stale stored `connected` does not count.

Stage B (spec 2026-10-22-vehicle-data-consistency task 5.1 Stage B):
Adds ``avgMileage``, ``avgMiliageCount``, ``avgMileageAsOf``,
``needsServiceUnknown`` and updates ``needsService`` to also count cars with
``snapshot.service.open > 0``.  Snapshot items are read via BatchGetItem into
a warm-container per-vehicle cache (TTL ≤ 300 s) to avoid re-fetching on
every search/page/sort request.
If the alerts table can't be read, `needsService` is None and the UI shows the
figure as unavailable. Returning 0 there would claim the fleet is fine.
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping

from connection_status import CONNECTED, resolve_connection_status

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _to_float(v: Any) -> "float | None":
    """Convert DynamoDB Decimal or numeric string to float, or None."""
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None

# Warm-container cache for the alert scan. The list endpoint runs on every
# search, sort and page change, and the alerts table is thousands of rows, so
# rescanning per request would add ~0.6 s each time for a figure that changes
# on the order of minutes.
_ALERTS_CACHE_TTL_S = 60
_alerts_cache: dict[str, Any] = {"at": 0.0, "ids": None}


def open_alert_vehicle_ids(table: Any) -> set[str]:
    """Return the vehicle identifiers that have at least one OPEN alert.

    Alerts key the vehicle by `vehicleId`, which holds either the CMS vehicle id
    or the VIN depending on the writer, so callers match on both. Pages through
    the whole table. Raises on a read error; the caller decides what to show.
    """
    kwargs: dict[str, Any] = {
        "ProjectionExpression": "vehicleId",
        "FilterExpression": "#s = :open",
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": {":open": "OPEN"},
    }
    ids: set[str] = set()
    while True:
        resp = table.scan(**kwargs)
        # A real scan response is a dict whose LastEvaluatedKey, when present,
        # is a dict. Anything else is not a DynamoDB response: treat it as a
        # read error rather than paging on it. A MagicMock table (several test
        # modules stub boto3) returned a truthy MagicMock key forever, which
        # hung the full main_api test run.
        # issues/2026-10-01-main-api-suite-hangs-on-mock-alert-scan
        if not isinstance(resp, dict):
            raise TypeError(f"alerts scan returned {type(resp).__name__}, not a dict")
        for item in resp.get("Items", []):
            vid = item.get("vehicleId")
            if vid:
                ids.add(str(vid))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return ids
        if not isinstance(lek, dict):
            raise TypeError(f"alerts scan LastEvaluatedKey is {type(lek).__name__}, not a dict")
        kwargs["ExclusiveStartKey"] = lek


def cached_open_alert_vehicle_ids(
    table_factory: Callable[[], Any], now: Callable[[], float] = time.monotonic
) -> set[str] | None:
    """`open_alert_vehicle_ids` behind a short cache. None means unreadable."""
    t = now()
    cached = _alerts_cache["ids"]
    if cached is not None and (t - _alerts_cache["at"]) < _ALERTS_CACHE_TTL_S:
        return cached
    try:
        ids = open_alert_vehicle_ids(table_factory())
    except Exception as exc:  # noqa: BLE001 — reported as unavailable, not 0
        logger.warning("vehicle_list_summary: alerts scan failed: %s", type(exc).__name__)
        return None
    _alerts_cache["at"] = t
    _alerts_cache["ids"] = ids
    return ids


# ---------------------------------------------------------------------------
# Snapshot BatchGetItem + cache (Stage B)
# ---------------------------------------------------------------------------

_SNAPSHOT_CACHE_TTL_S = 300  # 5 min warm-container cache per vehicle

# Per-vehicle snapshot cache.  Each entry: {"item": snap_or_None, "at": float}.
# ``item`` is the snapshot DDB item dict when found, None when the vehicle has
# no snapshot row, or absent entirely when this vehicleId was never fetched.
_snapshot_cache: dict[str, Any] = {}


def batch_get_snapshots(
    resource: Any,
    table_name: str,
    vehicle_ids: "list[str]",
) -> "dict[str, Any]":
    """Fetch snapshot items for *vehicle_ids* using BatchGetItem.

    Returns a dict ``{vehicleId: item}`` for vehicleIds that have a snapshot
    row; absent keys had no row (status 'none').  Raises on AWS errors or when
    any keys remain unprocessed after the retry bound — the caller decides
    whether to surface null figures or silently skip.

    C2: remaining UnprocessedKeys after the retry bound are a **failed read**
    (not an absent row).  Raising here ensures the caller surfaces null figures
    rather than counting the dropped items as "no snapshot".

    * ≤100 keys per BatchGetItem call (AWS hard limit: 100).
    * ``ProjectionExpression`` limited to ``vehicleId``, ``odometer``, and
      ``service`` — the only fields used by ``summarize``.
    * ``UnprocessedKeys`` retried up to 3 times with exponential backoff
      (0.1 s, 0.2 s, 0.4 s) before raising a RuntimeError.

    Field citations:
    - snapshot.vehicleId — brief § "snapshot item" (pk)
    - snapshot.odometer  — brief § "snapshot item": {value, asOf, basis}
    - snapshot.service   — brief § "snapshot item": {open, ...}
    """
    result: dict[str, Any] = {}
    all_keys = [{"vehicleId": vid} for vid in vehicle_ids]

    for i in range(0, len(all_keys), 100):
        batch_keys = all_keys[i : i + 100]
        remaining = batch_keys
        retries = 3
        wait = 0.1
        while remaining and retries > 0:
            resp = resource.batch_get_item(
                RequestItems={
                    table_name: {
                        "Keys": remaining,
                        "ProjectionExpression": "vehicleId, odometer, #svc",
                        "ExpressionAttributeNames": {"#svc": "service"},
                    }
                }
            )
            for item in (resp.get("Responses") or {}).get(table_name, []):
                vid = item.get("vehicleId")
                if vid:
                    result[str(vid)] = item
            unprocessed = (resp.get("UnprocessedKeys") or {}).get(table_name, {})
            remaining = (unprocessed.get("Keys") or [])
            retries -= 1
            if remaining and retries > 0:
                import time as _time
                _time.sleep(wait)
                wait *= 2
        if remaining:
            # C2: keys remain after the retry bound — a failed read, not an absent row.
            raise RuntimeError(
                f"BatchGetItem: {len(remaining)} key(s) still unprocessed after retries"
            )
    return result


def cached_snapshot_data(
    resource_factory: "Callable[[], Any]",
    table_name: str,
    vehicle_ids: "list[str]",
    now: "Callable[[], float]" = time.monotonic,
) -> "dict[str, Any] | None":
    """Per-vehicle cached snapshots.  Returns ``{vehicleId: item_or_None}``
    for every id in *vehicle_ids*, or ``None`` on a total fetch failure.

    ``item_or_None`` is None when the vehicle has no snapshot row (status
    'none'), or the snapshot item dict when found.  A None return from the
    function means the read failed entirely; the caller shows those figures
    as null rather than 0.
    """
    t = now()
    stale = [
        vid for vid in vehicle_ids
        if vid not in _snapshot_cache
        or (t - _snapshot_cache[vid]["at"]) >= _SNAPSHOT_CACHE_TTL_S
    ]
    if stale:
        try:
            fresh = batch_get_snapshots(resource_factory(), table_name, stale)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "vehicle_list_summary: snapshot BatchGetItem failed: %s",
                type(exc).__name__,
            )
            return None
        for vid in stale:
            _snapshot_cache[vid] = {"item": fresh.get(vid), "at": t}
    # Return a mapping for every requested id (value None when no row found)
    out: dict[str, Any] = {}
    for vid in vehicle_ids:
        entry = _snapshot_cache.get(vid)
        if entry is not None:
            out[vid] = entry["item"]
        # ids not yet in cache (should not happen after the stale fetch above)
        # are omitted, treated as unknown
    return out




def summarize(
    vehicles: Iterable[Mapping[str, Any]],
    open_alert_ids: "set[str] | None",
    snapshots: "dict[str, Any] | None" = None,
    snapshots_attempted: bool = False,
    now_ms: "int | None" = None,
) -> "dict[str, int | float | str | None]":
    """Count connected, needs-service and mileage KPIs over the filtered set.

    Parameters
    ----------
    vehicles
        The filtered vehicle list (all pages, not just the current one).
    open_alert_ids
        Set of vehicleIds/VINs with at least one OPEN CMS maintenance alert,
        or None if the alert table was unreadable.
    snapshots
        Dict ``{vehicleId: item_or_None}`` from ``cached_snapshot_data``, or
        None when the BatchGetItem failed (and *snapshots_attempted* is True)
        or when the env var was unset (*snapshots_attempted* is False).
    snapshots_attempted
        True when ``VEHICLE_SNAPSHOT_TABLE_NAME`` was set and a BatchGetItem
        was attempted (even if it failed).  False when the env var was unset
        (today's alerts-only behavior).
    now_ms
        Current epoch ms for ``resolve_connection_status``.

    C2 rules (decisions.md):
    - Either read **failing** → ``needsService`` and ``needsServiceUnknown`` null.
    - Env var **unset** (``snapshots_attempted=False``) → alerts-only behavior.
    - Either read **failed** means: ``open_alert_ids is None`` (alerts failed)
      OR (``snapshots_attempted and snapshots is None``) (BatchGetItem failed).
    W4 rule:
    - ``needsServiceUnknown`` = cars with no snapshot item OR an item whose
      ``service.open`` is null (and no OPEN alert); also null when either read failed.
    """
    # C2: detect failed reads.
    alerts_failed = open_alert_ids is None
    snapshots_failed = snapshots_attempted and snapshots is None
    either_failed = alerts_failed or snapshots_failed

    connected = 0
    needs_service = 0
    needs_service_unknown = 0
    total_odo = 0.0
    odo_count = 0
    odo_asof_max: "str | None" = None

    for v in vehicles:
        vid = str(v.get("vehicleId") or "")
        vin = str(v.get("vin") or "")

        # ── Connected ─────────────────────────────────────────────────────
        if resolve_connection_status(v, now_ms=now_ms) == CONNECTED:
            connected += 1

        # ── Needs service ─────────────────────────────────────────────────
        # Skip the per-car service logic when either read failed (results null).
        if not either_failed:
            has_alert = (
                open_alert_ids is not None
                and bool(({vid, vin} - {""}) & open_alert_ids)
            )
            if has_alert:
                needs_service += 1
            elif snapshots_attempted and snapshots is not None:
                snap = snapshots.get(vid)
                if snap is not None:
                    svc_raw = (snap.get("service") or {}).get("open")
                    svc_open = _to_float(svc_raw)
                    if svc_open is not None and svc_open > 0:
                        needs_service += 1
                    elif svc_open is None:
                        # W4: item exists but service.open is null → unknown
                        needs_service_unknown += 1
                elif open_alert_ids is not None:
                    # No snapshot row AND no OPEN alert: status unknown.
                    needs_service_unknown += 1
            elif not snapshots_attempted and open_alert_ids is not None:
                # Env var unset: alerts-only mode.  No snapshot → not unknown
                # (we simply don't have the snapshot data, by design).
                pass

        # ── Average mileage (snapshot odometer) ───────────────────────────
        if snapshots_attempted and snapshots is not None:
            snap = snapshots.get(vid)
            if snap is not None:
                odo_field = snap.get("odometer")
                if isinstance(odo_field, dict):
                    odo_val = _to_float(odo_field.get("value"))
                    if odo_val is not None:
                        total_odo += odo_val
                        odo_count += 1
                        asof = odo_field.get("asOf")
                        if asof and (odo_asof_max is None or asof > odo_asof_max):
                            odo_asof_max = str(asof)

    # C2: if either read failed, needsService/Unknown are null.
    if either_failed:
        needs_service_result = None
        needs_service_unknown_result: "int | None" = None
    elif not snapshots_attempted and open_alert_ids is not None:
        # Env var unset: alerts-only behavior (today's figures).
        needs_service_result = needs_service
        needs_service_unknown_result = None  # don't report unknown without snapshots
    elif open_alert_ids is not None or snapshots_attempted:
        needs_service_result = needs_service
        needs_service_unknown_result = needs_service_unknown
    else:
        needs_service_result = None
        needs_service_unknown_result = None

    avg_mileage = round(total_odo / odo_count) if odo_count > 0 else None
    snapshots_have_data = snapshots_attempted and snapshots is not None

    return {
        "connected": connected,
        "needsService": needs_service_result,
        "needsServiceUnknown": needs_service_unknown_result,
        "avgMileage": avg_mileage if snapshots_have_data else None,
        "avgMileageCount": odo_count if snapshots_have_data else None,
        "avgMileageAsOf": odo_asof_max if snapshots_have_data else None,
    }
