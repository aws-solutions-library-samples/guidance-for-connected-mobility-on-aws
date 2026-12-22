"""``GET /api/v1/command-center`` (spec 2026-12-11-command-center § D4, § D6).

Read path: one ``GetItem`` (manifest) and chunked ``BatchGetItem`` for the caller's scope
items. No Scan. States are computed here from the stored figures and the threshold document
(§ D5), which is loaded at import so an invalid document fails the Lambda's init.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Any

# The copied readers in ``_shared/`` import flat (``import _auth``); put the folder on
# ``sys.path`` before any local import that reaches them (tools/copy_readers.py).
_SHARED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_shared")
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)

import _auth  # noqa: E402
import contract
import registry
import scoping
import snapshot
import thresholds

_LOG = logging.getLogger(__name__)
_LOG.setLevel(logging.INFO)

_DOC = thresholds.load()

_HEADERS = {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"}


def _resource() -> Any:
    """The DynamoDB resource; tests replace this."""
    import boto3
    return boto3.resource("dynamodb")


def _response(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": dict(_HEADERS), "body": json.dumps(body, default=str)}


def link_for(tile_id: str) -> dict | None:
    link = dict(registry.LINKS.get(tile_id) or {"path": "", "app": "none"})
    if tile_id in registry.MANAGED_IN:
        link["managed_in"] = registry.MANAGED_IN[tile_id]
    return link


def _tile(tile_id: str, figures: dict | None, now, snapshot_at: str | None) -> dict:
    return thresholds.render(tile_id, figures, _DOC["tiles"][tile_id], link_for(tile_id), now, snapshot_at)


def _not_in_role(tile_id: str) -> dict:
    return thresholds.render_not_in_role(tile_id, _DOC["tiles"][tile_id], link_for(tile_id))


def _figures_for(tile_id: str, scopes: list[str], items: dict[str, dict | None],
                 published: frozenset[str]) -> dict | None:
    """Combined figures over the caller's scopes, or None (rendered ``unavailable``).

    A fleet scope the refresher did not publish (a fleet with no cars yet, or a fleet id in
    the claim that no car carries) contributes nothing: its source was read and holds no
    cars (review cycle 1, W5). A published scope whose item is missing or lacks the tile is
    a read failure and makes the tile unavailable. No published scope at all → None.
    """
    parts = []
    for scope in scopes:
        if scope not in published:
            continue
        item = items.get(scope)
        tile = (item or {}).get("tiles", {}).get(tile_id) if item is not None else None
        if not isinstance(tile, dict):
            return None
        parts.append(tile)
    if not parts:
        return None
    return contract.combine(parts)


def _build(scopes: list[str], population: bool, now) -> tuple[str | None, str | None, list[dict]]:
    if len(scopes) == 0:
        return None, None, [_not_in_role(t) for t in contract.TILE_IDS]

    def role_tile(tile_id: str, render_fn) -> dict:
        if tile_id in contract.POPULATION_ONLY and not population:
            return _not_in_role(tile_id)
        return render_fn(tile_id)

    table_name = os.environ["DASHBOARD_METRICS_CACHE_TABLE"]
    ddb = _resource()
    raw = snapshot.get_manifest(ddb.Table(table_name))
    manifest = snapshot.check_manifest(raw, now)
    if manifest is None:
        last_at = raw.get("snapshotAt") if isinstance(raw, dict) else None
        last_at = last_at if contract.parse_iso(last_at) is not None else None
        return None, last_at, [role_tile(t, lambda tid: _tile(tid, None, now, last_at))
                               for t in contract.TILE_IDS]

    snapshot_at = manifest["snapshotAt"]
    items = snapshot.read_scopes(ddb, table_name, manifest, scopes)

    def data_tile(tile_id: str) -> dict:
        read = ["all"] if tile_id in contract.POPULATION_ONLY else scopes
        published = frozenset(s for s in manifest.get("scopes") or [] if isinstance(s, str))
        return _tile(tile_id, _figures_for(tile_id, read, items, published), now, snapshot_at)

    return manifest["generationId"], snapshot_at, [role_tile(t, data_tile) for t in contract.TILE_IDS]


def handler(event: dict, context: Any) -> dict:
    started = time.monotonic()
    try:
        claims = _auth.claims_from_event(event or {})
        scopes, population = scoping.caller_scopes(claims)
        if scopes is None:
            return _response(403, {"error": "Not authorized for the Command Center"})
        now = contract.utcnow()
        generation_id, snapshot_at, tiles = _build(scopes, population, now)
        tiles = contract.sort_tiles(tiles)
        _LOG.info("command center served in %d ms; states %s",
                  int((time.monotonic() - started) * 1000),
                  {t["id"]: t["state"] for t in tiles})
        return _response(200, {"generation_id": generation_id, "snapshot_at": snapshot_at, "tiles": tiles})
    except Exception as exc:  # noqa: BLE001 - never leak exception text
        _LOG.error("command center request failed: %s", type(exc).__name__)
        return _response(500, {"error": "The Command Center is not available right now."})
