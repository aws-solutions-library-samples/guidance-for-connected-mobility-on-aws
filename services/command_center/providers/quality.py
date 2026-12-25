"""Quality tile: rising fault signals from the Fleet Intelligence signals cache (figures.md § quality).

Population-only: scope ``all``. Reads through the copied ``maker.load_cache``, which resolves
the key from ``ATHENA_OUTPUT_LOC``. A returned payload is served even when the reason is
``stale`` (the route marks it stale from ``computed_at``); no payload is a failure carrying
the cache's reason.
"""
from __future__ import annotations

import datetime
from collections.abc import Mapping

import contract
import maker
from providers import Clients
from providers import _common as c

TILE_ID = "quality"
MAX_ROWS = 500


def _source() -> dict:
    loc = maker.cache_location("signals")
    return c.s3_source(loc[1] if loc else maker.CACHE_KEYS["signals"])


def read(env: Mapping[str, str], clients: Clients, now: datetime.datetime) -> dict[str, dict]:
    source = _source()

    def body(scopes: list[str]) -> dict[str, dict]:
        payload, computed_at, reason = maker.load_cache("signals", s3_client=clients.s3)
        if payload is None:
            return {"all": contract.figures_failed(TILE_ID, source=source, error=reason or "unavailable")}
        rows = []
        for raw in payload.get("data") or []:
            sig = maker.project_signal(raw)
            rows.append({"rise": sig["riseRatio"], "affected": sig["vehiclesAffected30d"],
                         "family": sig["codeFamily"]})
        rows.sort(key=lambda r: (r["rise"] is None, -(r["rise"] or 0)))
        parsed = contract.parse_iso(computed_at)
        stamp = contract.iso(parsed) if parsed else computed_at
        return {"all": contract.figures_ok(TILE_ID, source=source, computed_at=stamp, rows=rows[:MAX_ROWS])}

    return c.guarded(TILE_ID, source, body)
