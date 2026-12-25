"""Service, build and order tiles: integration points this deployment does not have (figures.md)."""
from __future__ import annotations

import datetime
from collections.abc import Mapping

import contract
from providers import Clients


class _NotConnected:
    """A provider (``.read``) for a tile whose source is not deployed."""

    def __init__(self, tile_id: str, integration_point: str):
        self.tile_id = tile_id
        self.integration_point = integration_point

    def read(self, env: Mapping[str, str], clients: Clients, now: datetime.datetime) -> dict[str, dict]:
        return {"all": contract.figures_not_connected(self.tile_id, self.integration_point)}


service = _NotConnected("service", "Repair orders opened from platform recommendations (a DMS-published count)")
build = _NotConnected("build", "Factory build record (vehicle registration at end of line, stop-ship holds)")
order = _NotConnected("order", "Order book (OEM order management or dealer sales system)")
