"""Command Center refresher (spec 2026-12-11-command-center § D3, § D11).

EventBridge ``rate(5 minutes)`` → run every registry provider → publish one snapshot
generation → emit EMF. A provider failure marks only its tile ``failed`` and carries the
previous generation's good figures as ``last_good``. A publish failure raises, so the run
fails and the success metric is not emitted.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import sys
import time
from typing import Any

# The copied readers in ``_shared/`` import flat (``import maker``); put the folder on
# ``sys.path`` before any local import that reaches them (tools/copy_readers.py).
_SHARED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_shared")
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)

import contract  # noqa: E402
import registry
import scoping
import snapshot
import thresholds
from providers import Clients
from providers import _common

_LOG = logging.getLogger(__name__)

_DOC = thresholds.load()

EMF_NAMESPACE = "CMS/CommandCenter"
ALL = scoping.ALL_SCOPE


def _clients() -> Clients:
    """boto3 clients; tests replace this."""
    import boto3
    # The FI caches live in the results bucket in the ADP region; pin it (as the FI
    # Lambda's lifecycle_cache._client does) rather than rely on S3's redirect.
    return Clients(boto3.resource("dynamodb"),
                   boto3.client("s3", region_name=os.environ.get("ADP_REGION") or None))


def _generation_id(now) -> str:
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"


def _provider_error(tile_id: str, exc: BaseException) -> dict:
    source = {"kind": "ddb", "ref": f"{tile_id} provider", "owner": "CMS"}
    return contract.figures_failed(tile_id, source=source, error=type(exc).__name__)


class VehiclesRead:
    """The run's one vehicles-table Scan: ``rows``, or ``error`` (a token, never a message)."""

    def __init__(self, rows: list[dict] | None = None, error: str | None = None):
        self.rows, self.error = rows, error


def _needs_vehicles(provider: Any, env: Any) -> bool:
    """``provider.needs_vehicles(env)`` when it has one (OTA: only when its tables are configured,
    so an unset OTA stays ``not_connected`` even when the vehicles Scan fails), else ``NEEDS_VEHICLES``."""
    fn = getattr(provider, "needs_vehicles", None)
    if callable(fn):
        return fn(env) is True
    return getattr(provider, "NEEDS_VEHICLES", False) is True


def _read_vehicles(env, clients: Clients) -> VehiclesRead:
    try:
        return VehiclesRead(rows=_common.scan_vehicles(
            clients.ddb, _common.require(env, "VEHICLES_TABLE_NAME")))
    except Exception as exc:  # noqa: BLE001 - every vehicles tile fails, the rest still publish
        _LOG.warning("command center vehicles scan failed: %s", type(exc).__name__)
        return VehiclesRead(error=_common.error_token(exc))


def _previous_fleets(previous: dict) -> list[str]:
    return sorted(s for s in previous if s != ALL and scoping.fleet_scope_ok(s))


def _run(tile_id: str, provider: Any, env, clients: Clients, now,
         vehicles: VehiclesRead | None = None, fleets: list[str] | None = None) -> dict[str, dict]:
    """``{scope: figures}`` from one provider, never raising; bad scope keys dropped.

    A provider that reads the vehicles table gets the run's rows. When that Scan failed it is
    not called: it is failed for ``all`` and every fleet of the previous generation (so each
    carries its own ``last_good``).
    """
    try:
        if _needs_vehicles(provider, env) and vehicles is not None:
            if vehicles.error is not None:
                return _common.fail_all(tile_id, provider.tile_source(env), vehicles.error, fleets or [])
            result = provider.read(env, clients, now, vehicles=vehicles.rows)
        else:
            result = provider.read(env, clients, now)
        if not isinstance(result, dict) or not isinstance(result.get(ALL), dict):
            raise TypeError("provider returned no all scope")
    except Exception as exc:  # noqa: BLE001 - one bad source never blanks the screen
        _LOG.warning("command center provider %s raised %s", tile_id, type(exc).__name__)
        return {ALL: _provider_error(tile_id, exc)}
    return {s: f for s, f in result.items()
            if isinstance(f, dict) and (s == ALL or scoping.fleet_scope_ok(s))}


def _last_good(previous: dict | None) -> dict | None:
    if not isinstance(previous, dict):
        return None
    if previous.get("status") == "ok":
        return previous
    lg = previous.get("last_good")
    return lg if isinstance(lg, dict) and lg.get("status") == "ok" else None


def build_scope_items(results: dict[str, dict[str, dict]],
                      previous: dict[str, dict[str, dict]]) -> dict[str, dict[str, dict]]:
    """``scope → tile → figures``. A tile a provider did not return for a fleet is absent there
    (the route renders it ``unavailable``), except ``not_connected`` tiles, which carry no
    counts and apply to every scope."""
    scopes = {ALL}
    for per_scope in results.values():
        scopes.update(per_scope)
    items: dict[str, dict[str, dict]] = {s: {} for s in scopes}
    for tile_id, per_scope in results.items():
        all_fig = per_scope[ALL]
        for scope in scopes:
            fig = per_scope.get(scope)
            if fig is None and all_fig.get("status") == "not_connected" and tile_id not in contract.POPULATION_ONLY:
                fig = all_fig
            if fig is None:
                continue
            if fig.get("status") == "failed":
                fig = dict(fig, last_good=_last_good((previous.get(scope) or {}).get(tile_id)))
            items[scope][tile_id] = fig
    return items


def _link(tile_id: str) -> dict:
    link = dict(registry.LINKS.get(tile_id) or {"path": "", "app": "none"})
    if tile_id in registry.MANAGED_IN:
        link["managed_in"] = registry.MANAGED_IN[tile_id]
    return link


def _emit(stage: str, all_tiles: dict[str, dict], now, elapsed_s: float) -> None:
    ts = int(time.time() * 1000)
    failed = [t for t in contract.TILE_IDS if all_tiles.get(t, {}).get("status") == "failed"]
    print(json.dumps({
        "_aws": {"Timestamp": ts, "CloudWatchMetrics": [{
            "Namespace": EMF_NAMESPACE, "Dimensions": [["Stage"]],
            "Metrics": [{"Name": "ProviderSucceeded", "Unit": "Count"},
                        {"Name": "ProviderFailed", "Unit": "Count"},
                        {"Name": "SnapshotAgeSeconds", "Unit": "Seconds"},
                        {"Name": "RefreshSeconds", "Unit": "Seconds"}]}]},
        "Stage": stage,
        "ProviderSucceeded": len(contract.TILE_IDS) - len(failed),
        "ProviderFailed": len(failed),
        "SnapshotAgeSeconds": 0,
        "RefreshSeconds": round(elapsed_s, 3),
    }))
    snapshot_at = contract.iso(now)
    for tile_id in contract.TILE_IDS:
        tile = thresholds.render(tile_id, all_tiles.get(tile_id), _DOC["tiles"][tile_id],
                                 _link(tile_id), now, snapshot_at)
        metrics = [{"Name": "TileStateCode", "Unit": "None"},
                   {"Name": "ProviderFailedTile", "Unit": "Count"}]
        record: dict[str, Any] = {
            "Stage": stage, "Tile": tile_id,
            "TileStateCode": contract.STATE_CODE[tile["state"]],
            "ProviderFailedTile": 1 if tile_id in failed else 0,
        }
        headline = tile["headline"]["value"]
        if isinstance(headline, (int, float)) and not isinstance(headline, bool):
            metrics.append({"Name": "TileHeadline", "Unit": "None"})
            record["TileHeadline"] = headline
        record["_aws"] = {"Timestamp": ts, "CloudWatchMetrics": [{
            "Namespace": EMF_NAMESPACE, "Dimensions": [["Stage", "Tile"]], "Metrics": metrics}]}
        print(json.dumps(record, default=str))


def handler(event: dict, context: Any) -> dict:
    started = time.monotonic()
    now = contract.utcnow()
    generation_id = _generation_id(now)
    clients = _clients()
    table_name = os.environ["DASHBOARD_METRICS_CACHE_TABLE"]
    table = clients.ddb.Table(table_name)

    try:
        previous = snapshot.read_previous(clients.ddb, table_name, table, now)
    except Exception as exc:  # noqa: BLE001 - no last_good this run, figures still publish
        _LOG.warning("command center previous generation unreadable: %s", type(exc).__name__)
        previous = {}

    # One vehicles Scan per run, shared by every provider that needs it.
    vehicles = (_read_vehicles(os.environ, clients)
                if any(_needs_vehicles(registry.PROVIDERS[t], os.environ) for t in contract.TILE_IDS) else None)
    fleets = _previous_fleets(previous)
    results = {tile_id: _run(tile_id, registry.PROVIDERS[tile_id], os.environ, clients, now, vehicles, fleets)
               for tile_id in contract.TILE_IDS}
    scope_items = build_scope_items(results, previous)
    snapshot.publish(table, generation_id, scope_items, now)
    _emit(os.environ.get("DEPLOYMENT_STAGE", "unknown"), scope_items[ALL], now,
          time.monotonic() - started)
    return {"generationId": generation_id, "scopes": len(scope_items)}
