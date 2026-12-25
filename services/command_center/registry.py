"""Tile registry (spec 2026-12-11-command-center § D2, figures.md § Links).

``PROVIDERS`` is in ``contract.TILE_IDS`` order and holds exactly those ten ids. Each value
has ``read(env, clients, now) -> {scope: figures}``.
"""
from __future__ import annotations

from typing import Any

from providers import connectivity, data_collection, not_connected, ota, quality, recall, safety, warranty

PROVIDERS: dict[str, Any] = {
    "safety": safety,
    "ota": ota,
    "connectivity": connectivity,
    "data_collection": data_collection,
    "quality": quality,
    "recall": recall,
    "warranty": warranty,
    "service": not_connected.service,
    "build": not_connected.build,
    "order": not_connected.order,
}

LINKS: dict[str, dict | None] = {
    "safety": {"path": "/data-model/critical-events?window=24h&status=all", "app": "cs"},
    # The Rollout Monitor reads the OTA tables on main (SDV D19); ?campaign= is added at
    # render time when exactly one campaign is at issue (spec § D7).
    "ota": {"path": "/software/rollout", "app": "cs"},
    "connectivity": {"path": "/vehicles?connection=silent_24h", "app": "cs"},
    "data_collection": {"path": "/data-model/data-collection-campaigns?health=behind", "app": "cs"},
    # Placeholders are filled from the thresholds document at render time, so the list opens
    # filtered by the same rule the headline counts (review cycle 1, W2).
    "quality": {"path": "/diagnostics/quality-signals?minRise={attention.min_rise_ratio}"
                        "&minAffected={attention.min_vehicles_affected_30d}", "app": "cs"},
    "recall": None,
    "warranty": None,
    "service": None,
    "build": None,
    "order": None,
}

MANAGED_IN: dict[str, str] = {
    "recall": "Managed in Fleet Intelligence",
    "warranty": "Managed in Fleet Intelligence",
}
