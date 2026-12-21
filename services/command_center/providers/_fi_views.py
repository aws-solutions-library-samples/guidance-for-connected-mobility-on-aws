"""Recall / warranty view reads, replicating ``fleet_intelligence/index.py::_recall_slice``.

Uses the copied ``lifecycle_cache`` and ``recall_source``. Fleets come from the vehicles
table. A fleet the manifest does not list has no cars in the cohort, so it gets zeros; a
listed fleet whose view cannot be read is failed with the view's reason. A manifest that
cannot be read fails every scope.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import contract
import lifecycle_cache
import recall_source
from providers import Clients
from providers import _common as c


def _root(kind: str) -> tuple[str, str] | None:
    return (lifecycle_cache.recall_views_root() if kind == lifecycle_cache.KIND_RECALL
            else lifecycle_cache.warranty_views_root())


def source(kind: str) -> dict:
    root = _root(kind)
    return c.s3_source(root[1]) if root else c.unset_source("s3_cache", "ATHENA_OUTPUT_LOC")


def read_scopes(
    tile_id: str, kind: str, env: Mapping[str, str], clients: Clients,
    figures_for: Callable[[str | None, dict], tuple[dict, dict]], zero: Callable[[], dict],
    vehicles: list[dict] | None = None,
) -> dict[str, dict]:
    """``figures_for(fleet_id | None, view) -> (counts, groups)``; ``zero()`` for a fleet with no cars."""
    src = source(kind)

    def body(scopes: list[str]) -> dict[str, dict]:
        fleets = c.vehicle_fleets(c.vehicles_or_scan(clients.ddb, env, vehicles))
        scopes.extend(sorted(set(fleets.values())))
        root = _root(kind)
        if root is None:
            raise c.NotConfigured("ATHENA_OUTPUT_LOC")
        try:
            manifest = lifecycle_cache.load_manifest(
                0, kind=kind, root=root, max_age_seconds=recall_source.RECALL_MAX_AGE_SECONDS,
                s3_client=clients.s3,
            )
        except lifecycle_cache.ViewUnavailable as exc:
            return c.fail_all(tile_id, src, exc.reason, scopes)
        parsed = contract.parse_iso(manifest["computedAt"])
        stamp = contract.iso(parsed) if parsed else None
        out: dict[str, dict] = {}
        for fid in [None, *scopes]:
            scope_key = "all" if fid is None else fid
            if fid is not None and fid not in manifest["fleets"]:
                out[scope_key] = contract.figures_ok(tile_id, source=src, computed_at=stamp, counts=zero())
                continue
            try:
                view = lifecycle_cache.load_view(
                    manifest, kind, lifecycle_cache.scope_name(fid), scope={"fleetId": fid},
                    s3_client=clients.s3,
                )
                counts, groups = figures_for(fid, view)
            except lifecycle_cache.ViewUnavailable as exc:
                out[scope_key] = contract.figures_failed(tile_id, source=src, error=exc.reason)
                continue
            out[scope_key] = contract.figures_ok(tile_id, source=src, computed_at=stamp,
                                                 counts=counts, groups=groups)
        return out

    return c.guarded(tile_id, src, body)


def unavailable() -> lifecycle_cache.ViewUnavailable:
    """The copied ``recall_source`` refused the slice (malformed or stale body)."""
    return lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_UNEXPECTED_SHAPE)


def as_int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0
