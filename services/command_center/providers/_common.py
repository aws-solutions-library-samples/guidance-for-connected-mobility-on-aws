"""Shared helpers for the providers: scans, sources, failure fan-out, fleet maps."""
from __future__ import annotations

import datetime
import logging
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

import contract

_LOG = logging.getLogger(__name__)

OWNER_CMS = "CMS"
OWNER_FI = "Fleet Intelligence"

# Vehicles-table Scan cap: the Vehicles list's own cap (``vehicle_record.scan_vehicles``, 50
# pages, 503 past it), so the tile never counts a table the linked list cannot show. Past it
# the read is reported failed rather than counted partially.
VEHICLES_MAX_PAGES = 50

# One projection for every provider that reads the vehicles table (the refresher scans once).
VEHICLES_PROJECTION = ("vin, vehicleId, fleetId, connectionStatus, lastSeenAt, lastConnectedAt, "
                       "lastConnected, connectionSource, oem_source")


class Truncated(Exception):
    """A capped Scan stopped with pages left."""


class NotConfigured(Exception):
    """A required env value is unset."""


def ddb_source(ref: str) -> dict:
    return {"kind": "ddb", "ref": ref, "owner": OWNER_CMS}


def s3_source(ref: str, owner: str = OWNER_FI) -> dict:
    return {"kind": "s3_cache", "ref": ref, "owner": owner}


def unset_source(kind: str, env_name: str) -> dict:
    """Source for a read that could not start: names the missing env value, never a value."""
    return {"kind": kind, "ref": f"{env_name} unset", "owner": OWNER_CMS}


def require(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise NotConfigured(name)
    return value


def scan_all(table: Any, *, max_pages: int, **kwargs: Any) -> list[dict]:
    """Paginated Scan; raises ``Truncated`` when ``max_pages`` pages leave more behind."""
    items: list[dict] = []
    for _ in range(max_pages):
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kwargs["ExclusiveStartKey"] = lek
    raise Truncated()


def scan_vehicles(ddb: Any, table_name: str) -> list[dict]:
    """The one capped vehicles-table Scan (raises ``Truncated`` past the cap)."""
    return scan_all(ddb.Table(table_name), max_pages=VEHICLES_MAX_PAGES,
                    ProjectionExpression=VEHICLES_PROJECTION)


def vehicles_or_scan(ddb: Any, env: Mapping[str, str], vehicles: list[dict] | None) -> list[dict]:
    """The refresher's rows when given, else this provider's own Scan."""
    if vehicles is not None:
        return vehicles
    return scan_vehicles(ddb, require(env, "VEHICLES_TABLE_NAME"))


def vehicle_fleets(rows: list[dict]) -> dict[str, str]:
    """vehicleId → fleetId for every vehicles-table row that has both."""
    out: dict[str, str] = {}
    for r in rows:
        vid, fid = r.get("vehicleId"), r.get("fleetId")
        if isinstance(vid, str) and isinstance(fid, str) and fid:
            out[vid] = fid
    return out


def to_ms(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return int(value)
    return None


def now_ms(now: datetime.datetime) -> int:
    return int(now.timestamp() * 1000)


def fail_all(tile_id: str, source: dict, error: str, scopes: list[str]) -> dict[str, dict]:
    return {s: contract.figures_failed(tile_id, source=source, error=error) for s in ["all", *scopes]}


def source_for(kind: str, env: Mapping[str, str], env_name: str, owner: str = OWNER_CMS) -> dict:
    """The source the provider will read, named from env; a placeholder naming the env var when unset."""
    value = (env.get(env_name) or "").strip()
    if not value:
        return unset_source(kind, env_name)
    return {"kind": kind, "ref": value, "owner": owner}


def error_token(exc: BaseException) -> str:
    """The short error a failed read carries: a token or the class name, never a message."""
    if isinstance(exc, NotConfigured):
        return "not_configured"
    if isinstance(exc, Truncated):
        return "truncated"
    return type(exc).__name__


def guarded(tile_id: str, source: dict, body: Callable[[list[str]], dict[str, dict]]) -> dict[str, dict]:
    """Run ``body(scopes)``; any exception → ``figures_failed`` for ``all`` and every scope found so far.

    ``body`` appends the fleet scopes it discovers to the list it is given, so a failure after
    the fleet read still marks each fleet failed. The error is a short token or the exception
    class name, never a message (messages can carry identifiers).
    """
    scopes: list[str] = []
    try:
        return body(scopes)
    except (NotConfigured, Truncated) as exc:
        return fail_all(tile_id, source, error_token(exc), scopes)
    except Exception as exc:  # noqa: BLE001 - a provider never raises
        _LOG.warning("command center provider %s read failed: %s", tile_id, type(exc).__name__)
        return fail_all(tile_id, source, error_token(exc), scopes)
