"""Connectivity tile: vehicles-table connection state (figures.md § connectivity).

Status and last-seen come from the copied ``connection_status`` (the single source of truth
for "is this car connected"). The windows mirror ``connectivity.silent_after_s`` /
``active_within_s`` in ``deployment/config/command_center_thresholds.json``; the thresholds
doc is not loaded here, so a test pins these constants to it.
"""
from __future__ import annotations

import datetime
from collections.abc import Mapping

import connection_status
import contract
from providers import Clients
from providers import _common as c

TILE_ID = "connectivity"
SILENT_AFTER_S = 86400
ACTIVE_WITHIN_S = 2592000

# The refresher scans the vehicles table once per run and passes the rows as ``vehicles=``.
NEEDS_VEHICLES = True


def tile_source(env: Mapping[str, str]) -> dict:
    return c.source_for("ddb", env, "VEHICLES_TABLE_NAME")


def _zero() -> dict:
    return {"total": 0, "connected": 0, "never": 0, "silent_24h": 0, "active": 0}


def listed_rows(rows: list[dict]) -> list[dict]:
    """The rows the Vehicles list shows (``vehicle_record.handle_list`` / ``list_page``).

    A non-empty ``vin``; the first row per vin in scan order (the list sorts stably by vin,
    then keeps the first); and that row has a non-empty ``fleetId``. A vin whose first row is
    fleetless is not listed even when a later row has a fleet. The headline links to the
    filtered list, so the two must count the same cars.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for r in rows:
        vin = r.get("vin")
        if not isinstance(vin, str) or not vin or vin in seen:
            continue
        seen.add(vin)
        fid = r.get("fleetId")
        if isinstance(fid, str) and fid:
            out.append(r)
    return out


def read(env: Mapping[str, str], clients: Clients, now: datetime.datetime, *,
         vehicles: list[dict] | None = None) -> dict[str, dict]:
    source = tile_source(env)

    def body(scopes: list[str]) -> dict[str, dict]:
        all_rows = c.vehicles_or_scan(clients.ddb, env, vehicles)
        # Fleet scopes as every provider derives them (a fleet with no listed car gets zeros).
        scopes.extend(sorted(set(c.vehicle_fleets(all_rows).values())))
        rows = listed_rows(all_rows)
        counts = {s: _zero() for s in ["all", *scopes]}
        n_ms = c.now_ms(now)
        for meta in rows:
            targets = [counts["all"]]
            if meta.get("fleetId") in counts:
                targets.append(counts[meta["fleetId"]])
            connected = connection_status.resolve_connection_status(meta, n_ms) == connection_status.CONNECTED
            last = connection_status.resolve_last_seen_ms(meta, n_ms)
            age_s = None if last is None else (n_ms - last) / 1000
            for t in targets:
                t["total"] += 1
                if connected:
                    t["connected"] += 1
                if last is None:
                    t["never"] += 1
                    continue
                if age_s <= ACTIVE_WITHIN_S:
                    t["active"] += 1
                    if not connected and age_s > SILENT_AFTER_S:
                        t["silent_24h"] += 1
        stamp = contract.iso(now)
        return {s: contract.figures_ok(TILE_ID, source=source, computed_at=stamp, counts=v)
                for s, v in counts.items()}

    return c.guarded(TILE_ID, source, body)
