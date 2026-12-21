"""Fleet vehicle counts (total / connected / active) from every page of the vehicles table.

issues/2026-10-07-fleet-vehicle-counts-single-scan-page

``GET /api/v1/fleets/{id}`` and both paths of ``GET /api/v1/fleets`` counted a
fleet's vehicles with a filtered Scan that never followed ``LastEvaluatedKey``.
A Scan page holds at most 1 MB and the vehicles table is ~2 MB, so each count saw
about half the table (demo-city-public: 87 of 150). These helpers read every
page, project only the attributes the counts use, and read connection state from
Redis with one pipelined call instead of a TCP connection per vehicle.

The count rules are unchanged:
- vehicleCount: rows whose ``fleetId`` is the fleet.
- connectedVehicles: Redis ``vehicle:{id}:meta`` shows a connection within 5
  minutes (``is_recently_connected``, index._is_recently_connected). No Redis, or a
  failed Redis read, counts 0 connected, as before.
- activeVehicles: ``resolve_connection_status(row) == 'connected'``, or
  ``lastConnected`` within 30 days.

Python 3.9 (the main_api runtime).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

import redis_pipeline
from connection_status import resolve_connection_status

# Every attribute the three counts read (resolve_connection_status reads
# oem_source, connectionStatus and the three timestamp fields).
_ATTRS = ("vehicleId", "fleetId", "connectionStatus", "lastConnected",
          "lastConnectedAt", "lastSeenAt", "oem_source")
_NAMES = {f"#a{i}": a for i, a in enumerate(_ATTRS)}
_FLEET_NAME = next(k for k, v in _NAMES.items() if v == "fleetId")
_META_FIELDS = ("lastConnectedAt", "lastSeenAt")

EMPTY_COUNTS = {"vehicleCount": 0, "connectedVehicles": 0, "activeVehicles": 0}


def scan_vehicles(vehicles_table, fleet_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Vehicle rows (count attributes only), every page; one fleet's rows when ``fleet_id``."""
    kw: Dict[str, Any] = {
        "ProjectionExpression": ", ".join(_NAMES),
        "ExpressionAttributeNames": dict(_NAMES),
    }
    if fleet_id is not None:
        kw["FilterExpression"] = f"{_FLEET_NAME} = :fleet_id"
        kw["ExpressionAttributeValues"] = {":fleet_id": fleet_id}
    items: List[Dict[str, Any]] = []
    while True:
        resp = vehicles_table.scan(**kw)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kw["ExclusiveStartKey"] = lek


def _connection_meta(redis_client, vehicle_ids: List[str]) -> Dict[str, Dict[str, str]]:
    """``{vehicleId: meta}`` for the connected count; ``{}`` without Redis or on a failed read."""
    if redis_client is None or not vehicle_ids:
        return {}
    try:
        return redis_pipeline.meta_fields(
            redis_client.host, redis_client.port, vehicle_ids, _META_FIELDS,
            timeout=redis_client.timeout)
    except redis_pipeline.RedisPipelineError as exc:
        print(f"⚠️ fleet counts: Redis meta read failed ({exc}); counting 0 connected")
        return {}


def count(rows: List[Dict[str, Any]], meta: Dict[str, Dict[str, str]],
          is_recently_connected: Callable[[Dict[str, str]], bool],
          now: Optional[datetime] = None) -> Dict[str, int]:
    """The three counts for one fleet's rows."""
    thirty_days_ago_iso = ((now or datetime.utcnow()) - timedelta(days=30)).isoformat()
    connected = 0
    active = 0
    for row in rows:
        m = meta.get(row.get("vehicleId", "")) or {}
        if m and is_recently_connected(m):
            connected += 1
        if (resolve_connection_status(row) == "connected"
                or (row.get("lastConnected") and row.get("lastConnected") > thirty_days_ago_iso)):
            active += 1
    return {"vehicleCount": len(rows), "connectedVehicles": connected, "activeVehicles": active}


def fleet_counts(vehicles_table, fleet_id: str, redis_client,
                 is_recently_connected: Callable[[Dict[str, str]], bool]) -> Dict[str, int]:
    """Counts for one fleet."""
    rows = scan_vehicles(vehicles_table, fleet_id)
    meta = _connection_meta(redis_client, [r["vehicleId"] for r in rows if r.get("vehicleId")])
    return count(rows, meta, is_recently_connected)


def all_fleet_counts(vehicles_table, redis_client,
                     is_recently_connected: Callable[[Dict[str, str]], bool]) -> Dict[str, Dict[str, int]]:
    """``{fleetId: counts}`` from ONE paged scan of the whole table (not three scans per fleet)."""
    by_fleet: Dict[str, List[Dict[str, Any]]] = {}
    for row in scan_vehicles(vehicles_table):
        fid = row.get("fleetId")
        if fid:
            by_fleet.setdefault(fid, []).append(row)
    ids = [r["vehicleId"] for rows in by_fleet.values() for r in rows if r.get("vehicleId")]
    meta = _connection_meta(redis_client, ids)
    return {fid: count(rows, meta, is_recently_connected) for fid, rows in by_fleet.items()}


def fleet_vehicle_count(vehicles_table, fleet_id: str) -> int:
    """Vehicle count only (the fleet-operator Fleets list): ``Select='COUNT'``, every page."""
    kw: Dict[str, Any] = {
        "Select": "COUNT",
        "FilterExpression": f"{_FLEET_NAME} = :fleet_id",
        "ExpressionAttributeNames": {_FLEET_NAME: "fleetId"},
        "ExpressionAttributeValues": {":fleet_id": fleet_id},
    }
    total = 0
    while True:
        resp = vehicles_table.scan(**kw)
        total += int(resp.get("Count", 0))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return total
        kw["ExclusiveStartKey"] = lek
