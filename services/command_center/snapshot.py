"""Command Center snapshot store (spec 2026-12-11-command-center § D3).

Lives in ``DASHBOARD_METRICS_CACHE_TABLE`` (partition key ``metricKey``), next to the
dashboard aggregates (``main_api/dashboard_aggregates.py``, the precedent for this shape):

* ``command_center_manifest`` -- the published generation. Written LAST.
* ``command_center#<generationId>#<scope>`` -- one per scope (``all`` or a fleetId), holding
  ``tiles``: tile id → figures.

A reader reads the manifest, then only that generation's items, and rejects an item that
carries another generation's id. A missing item is ``None`` (the route renders it
``unavailable``), never zeros. Old generations expire through the table's ``ttl``
attribute; nothing here deletes.
"""
from __future__ import annotations

import datetime
from typing import Any

import contract

MANIFEST_KEY = "command_center_manifest"
ITEM_PREFIX = "command_center#"
TTL_S = 6 * 3600
MAX_AGE_S = 30 * 60
MAX_FUTURE_SKEW_S = 5 * 60
BATCH_MAX_KEYS = 100
BATCH_MAX_ROUNDS = 5


def item_key(generation_id: str, scope: str) -> str:
    return f"{ITEM_PREFIX}{generation_id}#{scope}"


# ── write ─────────────────────────────────────────────────────────────────────

def publish(table: Any, generation_id: str, scope_items: dict[str, dict[str, dict]],
            now: datetime.datetime) -> None:
    """Put every scope item, then the manifest. A put error propagates; no manifest follows."""
    snapshot_at = contract.iso(now)
    epoch = int(now.timestamp())
    for scope, tiles in scope_items.items():
        table.put_item(Item={
            "metricKey": item_key(generation_id, scope),
            "generationId": generation_id,
            "scope": scope,
            "snapshotAt": snapshot_at,
            "tiles": contract.to_ddb(tiles),
            "ttl": epoch + TTL_S,
        })
    table.put_item(Item={
        "metricKey": MANIFEST_KEY,
        "generationId": generation_id,
        "snapshotAt": snapshot_at,
        "refreshedAt": epoch,
        "scopes": sorted(scope_items),
    })


# ── read ──────────────────────────────────────────────────────────────────────

def get_manifest(table: Any) -> dict | None:
    """The raw manifest item (one ``GetItem``), unchecked."""
    item = table.get_item(Key={"metricKey": MANIFEST_KEY}).get("Item")
    return item if isinstance(item, dict) else None


def check_manifest(manifest: dict | None, now: datetime.datetime) -> dict | None:
    """The manifest when well-formed and fresh (≤ 30 min old, ≤ 5 min ahead), else None."""
    if not isinstance(manifest, dict):
        return None
    gen = manifest.get("generationId")
    scopes = manifest.get("scopes")
    snapshot_at = contract.parse_iso(manifest.get("snapshotAt"))
    if not isinstance(gen, str) or not gen or snapshot_at is None:
        return None
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        return None
    age = (now - snapshot_at).total_seconds()
    if age > MAX_AGE_S or -age > MAX_FUTURE_SKEW_S:
        return None
    return manifest


def read_manifest(table: Any, now: datetime.datetime) -> dict | None:
    return check_manifest(get_manifest(table), now)


def _batch_get(ddb_resource: Any, table_name: str, keys: list[str]) -> dict[str, dict]:
    """``metricKey`` → item for ``keys``, ≤ 100 per call, ``UnprocessedKeys`` retried."""
    found: dict[str, dict] = {}
    for i in range(0, len(keys), BATCH_MAX_KEYS):
        pending = [{"metricKey": k} for k in keys[i:i + BATCH_MAX_KEYS]]
        for _ in range(BATCH_MAX_ROUNDS):
            if not pending:
                break
            resp = ddb_resource.batch_get_item(RequestItems={table_name: {"Keys": pending}})
            for item in (resp.get("Responses") or {}).get(table_name, []):
                found[item["metricKey"]] = item
            pending = ((resp.get("UnprocessedKeys") or {}).get(table_name) or {}).get("Keys") or []
    return found


def read_scopes(ddb_resource: Any, table_name: str, manifest: dict,
                scopes: list[str]) -> dict[str, dict | None]:
    """scope → item (``from_ddb``) of the manifest's generation, or None."""
    gen = manifest["generationId"]
    listed = set(manifest["scopes"])
    wanted = [s for s in dict.fromkeys(scopes) if s in listed]
    found = _batch_get(ddb_resource, table_name, [item_key(gen, s) for s in wanted])
    out: dict[str, dict | None] = {}
    for scope in scopes:
        item = found.get(item_key(gen, scope)) if scope in listed else None
        if item is None or item.get("generationId") != gen or not isinstance(item.get("tiles"), dict):
            out[scope] = None
            continue
        out[scope] = contract.from_ddb(item)
    return out


def read_previous(ddb_resource: Any, table_name: str, table: Any,
                  now: datetime.datetime) -> dict[str, dict[str, dict]]:
    """The current generation's tiles per scope (the refresher's ``last_good`` source)."""
    manifest = read_manifest(table, now)
    if manifest is None:
        return {}
    items = read_scopes(ddb_resource, table_name, manifest, list(manifest["scopes"]))
    return {s: i["tiles"] for s, i in items.items() if i is not None}
