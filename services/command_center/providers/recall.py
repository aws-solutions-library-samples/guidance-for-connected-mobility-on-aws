"""Recall tile: open recall campaigns from the Fleet Intelligence recall views (figures.md § recall)."""
from __future__ import annotations

import datetime
from collections.abc import Mapping

import lifecycle_cache
import recall_source
from providers import Clients
from providers import _fi_views as v

TILE_ID = "recall"


# The refresher scans the vehicles table once per run and passes the rows as ``vehicles=``.
NEEDS_VEHICLES = True


def tile_source(env: Mapping[str, str]) -> dict:
    return v.source(lifecycle_cache.KIND_RECALL)


def _zero() -> dict:
    return {"campaigns_open": 0, "unremedied": 0, "dnd_campaigns": 0, "po_campaigns": 0}


def _figures(fleet_id: str | None, view: dict) -> tuple[dict, dict]:
    summary = recall_source.get_fleet_summary(fleet_id, view)
    if not summary.get("available"):
        raise v.unavailable()
    counts = _zero()
    groups: dict[str, dict] = {}
    for camp in summary.get("campaigns") or []:
        confirmed, population, remedied = (v.as_int(camp.get(k)) for k in ("confirmed", "population", "remedied"))
        total = confirmed + population + remedied
        counts["unremedied"] += confirmed + population
        groups[str(camp.get("campaign_id"))] = {
            "counts": {"total": total, "remedied": remedied},
            "attrs": {"remedy_available_from": camp.get("remedy_available_from"),
                      "do_not_drive": camp.get("do_not_drive") is True,
                      "park_outside": camp.get("park_outside") is True},
        }
        if total > 0 and remedied < total:
            counts["campaigns_open"] += 1
            if camp.get("do_not_drive") is True:
                counts["dnd_campaigns"] += 1
            if camp.get("park_outside") is True:
                counts["po_campaigns"] += 1
    return counts, groups


def read(env: Mapping[str, str], clients: Clients, now: datetime.datetime, *,
         vehicles: list[dict] | None = None) -> dict[str, dict]:
    return v.read_scopes(TILE_ID, lifecycle_cache.KIND_RECALL, env, clients, _figures, _zero, vehicles)
