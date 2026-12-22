"""Safety tile: critical-event episodes (figures.md § safety).

One capped, paginated Scan of the critical-events table for ``EP#`` items (the same lazy
``Attr`` filter ``main_api/critical_events_routes.py`` uses for ``COV#``), plus one vehicles
Scan (or the refresher's rows, ``vehicles=``) to map each car to its fleet. A Scan that stops with pages left is ``truncated``: a
partial count would under-report open events, so every scope fails instead.
"""
from __future__ import annotations

import datetime
from collections.abc import Mapping

import contract
from providers import Clients
from providers import _common as c

TILE_ID = "safety"
MAX_PAGES = 10
WINDOW_S = 24 * 3600


# The refresher scans the vehicles table once per run and passes the rows as ``vehicles=``.
NEEDS_VEHICLES = True


def tile_source(env: Mapping[str, str]) -> dict:
    return c.source_for("ddb", env, "CRITICAL_EVENTS_TABLE_NAME")


def _zero() -> dict:
    return {"opened_24h": 0, "open_now": 0, "notified_24h": 0, "not_notified_24h": 0,
            "geofence_open_now": 0, "geofence_high_open_now": 0}


def read(env: Mapping[str, str], clients: Clients, now: datetime.datetime, *,
         vehicles: list[dict] | None = None) -> dict[str, dict]:
    source = tile_source(env)

    def body(scopes: list[str]) -> dict[str, dict]:
        table_name = c.require(env, "CRITICAL_EVENTS_TABLE_NAME")
        fleets = c.vehicle_fleets(c.vehicles_or_scan(clients.ddb, env, vehicles))
        scopes.extend(sorted(set(fleets.values())))

        from boto3.dynamodb.conditions import Attr  # lazy: no boto3 work at import

        items = c.scan_all(
            clients.ddb.Table(table_name), max_pages=MAX_PAGES,
            FilterExpression=Attr("episodeKey").begins_with("EP#"),
            ProjectionExpression="vehicleId, episodeKey, #st, notified, detectedAt, #fam, #sev",
            # family/severity named too: DynamoDB reserved words are not worth guessing.
            ExpressionAttributeNames={"#st": "status", "#fam": "family", "#sev": "severity"},
        )
        cutoff = c.now_ms(now) - WINDOW_S * 1000
        counts = {s: _zero() for s in ["all", *scopes]}
        for it in items:
            # The filter already selects EP#; checked again so a filter change cannot count COV#/OPEN#.
            if not str(it.get("episodeKey") or "").startswith("EP#"):
                continue
            targets = [counts["all"]]
            fid = fleets.get(it.get("vehicleId"))
            if fid in counts:
                targets.append(counts[fid])
            is_open = it.get("status") == "OPEN"
            # Geofence episodes (family "geofence"; absent = stage 1/2) are counted on their own
            # line, open only (spec 2026-12-12-geofencing D12): never in the four P0 counts.
            if it.get("family") == "geofence":
                if is_open:
                    for t in targets:
                        t["geofence_open_now"] += 1
                        if it.get("severity") == "high":
                            t["geofence_high_open_now"] += 1
                continue
            detected = c.to_ms(it.get("detectedAt"))
            recent = detected is not None and detected >= cutoff
            for t in targets:
                if is_open:
                    t["open_now"] += 1
                if recent:
                    t["opened_24h"] += 1
                    if it.get("notified") is True:
                        t["notified_24h"] += 1
                    else:
                        t["not_notified_24h"] += 1
        stamp = contract.iso(now)
        return {s: contract.figures_ok(TILE_ID, source=source, computed_at=stamp, counts=v)
                for s, v in counts.items()}

    return c.guarded(TILE_ID, source, body)
