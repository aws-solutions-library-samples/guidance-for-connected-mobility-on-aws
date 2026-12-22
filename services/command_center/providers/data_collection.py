"""Data collection tile: per-car sync status on active campaigns (figures.md § data_collection).

The campaigns table holds a template row per campaign (``targetArn = "template"``,
``campaignId = campaignName``, ``status = "ACTIVE"``) and one assignment row per car
(``targetArn = "vehicle:<VIN>"``, ``campaignId = "<campaignName>-<VIN>"``, ``status =
"RUNNING"`` while the car collects). The vehicle-campaign-status table keys each car's row
on the assignment's ``campaignId``. So a campaign is counted by ``campaignName``, never by
``campaignId`` (issue ``2026-12-12-command-center-data-collection-campaign-count``: counting
``campaignId`` gave 37 "campaigns" for 4).

The tile and its click-through (``DataCollectionCampaignsView.tsx`` with ``?health=behind``)
use the same rules:

- a campaign is active when at least one ``vehicle:`` assignment is ``RUNNING``
  (``data_processing_api.py`` treats ``RUNNING`` rows as live: ``_snf_targets``);
- only campaigns the CS operator can see count (``campaignGrouping.ts``
  ``filterOemOwnedGroups``): the template's ``owner`` is ``oem``, or, with no template, any
  row's ``owner`` is ``oem``;
- an active campaign's cars are the status rows of every row of that campaign, as the
  screen's ``GET /campaigns?name=`` read counts them.

``PENDING_GRACE_S`` mirrors ``data_collection.pending_grace_s`` in the thresholds doc; a test
pins it. A ``PENDING`` row with no parseable ``syncIdSince`` counts as behind: its age cannot
be shown to be inside the grace.
"""
from __future__ import annotations

import datetime
from collections.abc import Mapping

import connection_status
import contract
from providers import Clients
from providers import _common as c

TILE_ID = "data_collection"
PENDING_GRACE_S = 3600
MAX_PAGES = 100

_BEHIND = frozenset({"OUTDATED", "MISSING", "NOT_SENT"})
_TEMPLATE = "template"
_VEHICLE_PREFIX = "vehicle:"
_OEM = "oem"


# The refresher scans the vehicles table once per run and passes the rows as ``vehicles=``.
NEEDS_VEHICLES = True


def tile_source(env: Mapping[str, str]) -> dict:
    return c.source_for("ddb", env, "VEHICLE_CAMPAIGN_STATUS_TABLE")


def _zero() -> dict:
    return {"active_campaigns": 0, "assigned": 0, "healthy": 0, "behind": 0}


def active_campaigns(rows: list[dict]) -> dict[str, str]:
    """Map every ``campaignId`` of an active, OEM-visible campaign to its ``campaignName``.

    A row with no string ``campaignName`` is skipped, as the screen's ``groupCampaigns`` skips it.
    """
    by_name: dict[str, list[dict]] = {}
    for r in rows:
        name = r.get("campaignName")
        if isinstance(name, str) and name:
            by_name.setdefault(name, []).append(r)
    out: dict[str, str] = {}
    for name, group in by_name.items():
        templates = [r for r in group if r.get("targetArn") == _TEMPLATE]
        if templates:
            visible = templates[-1].get("owner") == _OEM
        else:
            visible = any(r.get("owner") == _OEM for r in group)
        running = any(str(r.get("targetArn") or "").startswith(_VEHICLE_PREFIX) and r.get("status") == "RUNNING"
                      for r in group)
        if visible and running:
            for r in group:
                if isinstance(r.get("campaignId"), str):
                    out[r["campaignId"]] = name
    return out


def read(env: Mapping[str, str], clients: Clients, now: datetime.datetime, *,
         vehicles: list[dict] | None = None) -> dict[str, dict]:
    source = tile_source(env)

    def body(scopes: list[str]) -> dict[str, dict]:
        status_table = c.require(env, "VEHICLE_CAMPAIGN_STATUS_TABLE")
        campaigns_table = c.require(env, "CAMPAIGNS_TABLE_NAME")
        fleets = c.vehicle_fleets(c.vehicles_or_scan(clients.ddb, env, vehicles))
        scopes.extend(sorted(set(fleets.values())))
        campaigns = c.scan_all(clients.ddb.Table(campaigns_table), max_pages=MAX_PAGES,
                               ProjectionExpression="campaignId, campaignName, targetArn, #st, #ow",
                               ExpressionAttributeNames={"#st": "status", "#ow": "owner"})
        cid_to_name = active_campaigns(campaigns)
        active = set(cid_to_name.values())
        rows = c.scan_all(clients.ddb.Table(status_table), max_pages=MAX_PAGES,
                          ProjectionExpression="vehicleId, campaignId, syncStatus, syncIdSince")
        n_ms = c.now_ms(now)
        counts = {s: _zero() for s in ["all", *scopes]}
        groups: dict[str, dict[str, dict]] = {s: {} for s in counts}
        seen: dict[str, set] = {s: set() for s in counts}
        for r in rows:
            cid = cid_to_name.get(r.get("campaignId"))
            if cid is None:
                continue
            status = r.get("syncStatus")
            healthy = status == "HEALTHY"
            behind = status in _BEHIND
            if status == "PENDING":
                since = connection_status.parse_timestamp_ms(r.get("syncIdSince"))
                behind = since is None or (n_ms - since) > PENDING_GRACE_S * 1000
            scope_keys = ["all"]
            fid = fleets.get(r.get("vehicleId"))
            if fid in counts:
                scope_keys.append(fid)
            for s in scope_keys:
                t = counts[s]
                g = groups[s].setdefault(cid, {"counts": {"assigned": 0, "healthy": 0, "behind": 0}, "attrs": {}})
                seen[s].add(cid)
                t["assigned"] += 1
                g["counts"]["assigned"] += 1
                if healthy:
                    t["healthy"] += 1
                    g["counts"]["healthy"] += 1
                if behind:
                    t["behind"] += 1
                    g["counts"]["behind"] += 1
        # `all` counts every active campaign; a fleet counts the active campaigns its cars are on.
        # Groups are keyed by campaign name. `all` carries an (empty) group for every active
        # campaign, including one with no status rows yet (review cycle 2).
        for cid in active:
            groups["all"].setdefault(cid, {"counts": {"assigned": 0, "healthy": 0, "behind": 0}, "attrs": {}})
        counts["all"]["active_campaigns"] = len(active)
        for s in scopes:
            counts[s]["active_campaigns"] = len(seen[s])
        stamp = contract.iso(now)
        return {s: contract.figures_ok(TILE_ID, source=source, computed_at=stamp, counts=v, groups=groups[s])
                for s, v in counts.items()}

    return c.guarded(TILE_ID, source, body)
