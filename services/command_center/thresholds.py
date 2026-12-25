"""Command Center thresholds: load the rule document, evaluate states, render tiles.

Spec 2026-12-11-command-center § D1, § D5; per-tile figures and rules in ``figures.md``.
States are computed at read time from stored figures, so a threshold change is a config
change, not a recompute. Shares are compared as ``part × 100 ≥ pct × whole`` so no
division happens (a zero denominator never triggers, and integer boundaries are exact).
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import re
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import contract

ENV_VAR = "COMMAND_CENTER_THRESHOLDS_JSON"
# The document ships in the Lambda bundle (a byte-equal copy of
# deployment/config/command_center_thresholds.json, checked at synth). It can't travel in the
# environment: Lambda caps all variables at 4 KB and the document is ~5.7 KB compact
# (issue 2026-12-12-command-center-thresholds-env-over-4kb). ENV_VAR still wins when set
# (tests, local runs).
BUNDLED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "command_center_thresholds.json")
TEXT_FIELDS = ("attention_text", "action_text", "hover")
EXTRA_INT_FIELDS = {
    "connectivity": ("silent_after_s", "active_within_s"),
    "data_collection": ("pending_grace_s",),
}
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")


# ── load / validate ───────────────────────────────────────────────────────────

def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_pos_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _fmt(v: int | float) -> str:
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _render_text(text: str, tile: dict, where: str) -> str:
    def repl(m: re.Match) -> str:
        name = m.group(1)
        group, _, key = name.partition(".")
        if group not in ("attention", "action") or key not in tile[group]:
            raise ValueError(f"{where}: unknown placeholder {{{name}}}")
        return _fmt(tile[group][key])
    return _PLACEHOLDER.sub(repl, text)


def _validate_tile(tile_id: str, tile: Any) -> None:
    w = f"tiles.{tile_id}"
    if not isinstance(tile, dict):
        raise ValueError(f"{w}: not an object")
    for f in ("id", "label", "unit", *TEXT_FIELDS):
        if not isinstance(tile.get(f), str):
            raise ValueError(f"{w}.{f}: string required")
    if not _is_pos_int(tile.get("expected_refresh_s")):
        raise ValueError(f"{w}.expected_refresh_s: positive integer required")
    if "source_max_age_s" not in tile:
        raise ValueError(f"{w}.source_max_age_s: required (null allowed)")
    max_age = tile["source_max_age_s"]
    if max_age is not None and not _is_pos_int(max_age):
        raise ValueError(f"{w}.source_max_age_s: positive integer or null required")
    for group in ("attention", "action"):
        g = tile.get(group)
        if not isinstance(g, dict):
            raise ValueError(f"{w}.{group}: object required")
        for k, v in g.items():
            if not _is_number(v):
                raise ValueError(f"{w}.{group}.{k}: number required")
    for f in EXTRA_INT_FIELDS.get(tile_id, ()):
        if not _is_pos_int(tile.get(f)):
            raise ValueError(f"{w}.{f}: positive integer required")


def load(doc: dict | None = None) -> dict:
    """Validate the threshold document and return it with texts rendered.

    ``doc`` None reads ``COMMAND_CENTER_THRESHOLDS_JSON`` when set, else the bundled file.
    Any problem raises ``ValueError``
    so the Lambda's init fails closed.
    """
    if doc is None:
        raw, source = os.environ.get(ENV_VAR), ENV_VAR
        if raw is None:
            source = BUNDLED_FILE
            try:
                with open(BUNDLED_FILE, encoding="utf-8") as fh:
                    raw = fh.read()
            except OSError as exc:
                raise ValueError(f"{ENV_VAR} is not set and {BUNDLED_FILE} can't be read: {exc}") from None
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{source} is not valid JSON: {exc.msg}") from None
    if not isinstance(doc, dict):
        raise ValueError("threshold document must be an object")
    version = doc.get("version")
    if isinstance(version, bool) or version != 1:
        raise ValueError("version must be 1")
    tiles = doc.get("tiles")
    if not isinstance(tiles, dict) or set(tiles) != set(contract.TILE_IDS):
        raise ValueError(f"tiles must be exactly {sorted(contract.TILE_IDS)}")
    out = copy.deepcopy(doc)
    for tile_id in contract.TILE_IDS:
        tile = out["tiles"][tile_id]
        _validate_tile(tile_id, tile)
        for f in TEXT_FIELDS:
            tile[f] = _render_text(tile[f], tile, f"tiles.{tile_id}.{f}")
    return out


# ── evaluate ──────────────────────────────────────────────────────────────────

def _share_at_least(part: float, whole: float, pct: float) -> bool:
    return whole > 0 and part * 100 >= pct * whole


def _share_below(part: float, whole: float, pct: float) -> bool:
    return whole > 0 and part * 100 < pct * whole


def _days_since(value: Any, now: datetime.datetime) -> int | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        d = datetime.date.fromisoformat(value[:10])
    except ValueError:
        return None
    return (now.astimezone(datetime.timezone.utc).date() - d).days


def _plural(n: Any, one: str, many: str) -> str:
    return one if n == 1 else many


def _sup(label: str, value: Any, unit: str) -> dict:
    return {"label": label, "value": value, "unit": unit}


def _safety(f: dict, r: dict, now) -> tuple:
    c = f["counts"]
    opened, open_now = c["opened_24h"], c["open_now"]
    # Geofence episodes (spec 2026-12-12-geofencing D12, user Q2) are on their own line and only
    # `high` ones (speeding, vehicle moved) can make the tile `action`: a car parked inside an
    # `enter` fence keeps an OPEN `info` episode all night (F16). Figures stored before the
    # geofence counts existed read as zero.
    gf_open = c.get("geofence_open_now", 0)
    gf_high = c.get("geofence_high_open_now", 0)
    min_open = r["action"]["min_open_now"]
    if open_now >= min_open or gf_high >= min_open:
        st = "action"
    elif opened >= r["attention"]["min_opened_24h"] and open_now == 0:
        st = "attention"
    else:
        st = "ok"
    text = f"{opened} critical {_plural(opened, 'event', 'events')} opened in the last 24 hours"
    # Three lines at most (contract.MAX_SUPPORTING): the geofence line replaces "History only",
    # which is the headline minus "Alerted".
    sup = [_sup("Open now", open_now, "events"),
           _sup("Alerted (sent to the driver's assistant)", c["notified_24h"], "events"),
           _sup("Geofence", gf_open, f"open, {gf_high} high")]
    return st, opened, text, sup


def _connectivity(f: dict, r: dict, now) -> tuple:
    c = f["counts"]
    silent, active = c["silent_24h"], c["active"]
    if _share_at_least(silent, active, r["action"]["silent_share_pct"]):
        st = "action"
    elif _share_at_least(silent, active, r["attention"]["silent_share_pct"]):
        st = "attention"
    else:
        st = "ok"
    text = f"{silent} {_plural(silent, 'car', 'cars')} silent for over 24 hours"
    sup = [_sup("Connected now", c["connected"], "cars"),
           _sup("Active cars", active, "cars"),
           _sup("Never connected", c["never"], "cars")]
    return st, silent, text, sup


def _data_collection(f: dict, r: dict, now) -> tuple:
    c = f["counts"]
    behind, assigned = c["behind"], c["assigned"]
    act = r["action"]
    campaign_dead = any(
        g["counts"].get("assigned", 0) > 0
        and g["counts"].get("assigned", 0) >= act["campaign_min_assigned"]
        and g["counts"].get("healthy", 0) == 0
        for g in (f.get("groups") or {}).values())
    if _share_at_least(behind, assigned, act["behind_share_pct"]) or campaign_dead:
        st = "action"
    elif _share_at_least(behind, assigned, r["attention"]["behind_share_pct"]):
        st = "attention"
    else:
        st = "ok"
    text = f"{behind} {_plural(behind, 'car', 'cars')} behind on an active campaign"
    # Distinct campaigns from the merged groups (review cycle 1, W4).
    sup = [_sup("Active campaigns", len(f.get("groups") or {}), "campaigns"),
           _sup("Cars healthy", c["healthy"], "cars")]
    return st, behind, text, sup


def _quality(f: dict, r: dict, now) -> tuple:
    # A signal with no rise ratio or no affected count (no baseline yet) can't be above a
    # threshold; skip it rather than let one row blank the tile (review cycle 1, C2).
    rows = [row for row in (f.get("rows") or [])
            if _is_number(row.get("rise")) and _is_number(row.get("affected"))]
    att, act = r["attention"], r["action"]

    def above(row: dict, level: dict) -> bool:
        return (row["rise"] >= level["min_rise_ratio"]
                and row["affected"] >= level["min_vehicles_affected_30d"])

    hits = [row for row in rows if above(row, att)]
    n = len(hits)
    if any(above(row, act) for row in rows):
        st = "action"
    elif n >= 1:
        st = "attention"
    else:
        st = "ok"
    top = max(rows, key=lambda row: row["rise"])["family"] if rows else None
    text = f"{n} rising fault {_plural(n, 'signal', 'signals')}"
    sup = [_sup("Signals above attention", n, "signals"),
           _sup("Top code family", top, ""),
           _sup("Vehicles affected", sum(row["affected"] for row in hits), "vehicles")]
    return st, n, text, sup


def _recall(f: dict, r: dict, now) -> tuple:
    c = f["counts"]
    att, act = r["attention"], r["action"]
    attention = action = False
    for g in (f.get("groups") or {}).values():
        gc, ga = g.get("counts") or {}, g.get("attrs") or {}
        total, remedied = gc.get("total", 0), gc.get("remedied", 0)
        days = _days_since(ga.get("remedy_available_from"), now)
        if total <= 0 or days is None:
            continue
        if (ga.get("do_not_drive") is True or ga.get("park_outside") is True) \
                and _share_below(remedied, total, act["completion_below_pct"]) \
                and days >= act["days_after_remedy"]:
            action = True
        if _share_below(remedied, total, att["completion_below_pct"]) and days >= att["days_after_remedy"]:
            attention = True
    st = "action" if action else "attention" if attention else "ok"
    # Campaign counts come from the merged groups, not summed per-fleet counts: a campaign
    # with cars in two fleets is one campaign (review cycle 1, W4). Cars are disjoint per
    # fleet, so ``unremedied`` stays a sum.
    open_groups = [g for g in (f.get("groups") or {}).values()
                   if (g.get("counts") or {}).get("total", 0) > (g.get("counts") or {}).get("remedied", 0)]
    n = len(open_groups)
    dnd = sum(1 for g in open_groups if (g.get("attrs") or {}).get("do_not_drive") is True)
    po = sum(1 for g in open_groups if (g.get("attrs") or {}).get("park_outside") is True)
    text = f"{n} open recall {_plural(n, 'campaign', 'campaigns')}"
    sup = [_sup("Unremedied cars", c["unremedied"], "cars"),
           _sup("Do-not-drive campaigns", dnd, "campaigns"),
           _sup("Park-outside campaigns", po, "campaigns")]
    return st, n, text, sup


def _warranty(f: dict, r: dict, now) -> tuple:
    c = f["counts"]
    if c["candidates_expiring_30d"] >= r["action"]["min_expiring_candidates"]:
        st = "action"
    elif c["candidates_unfiled"] >= r["attention"]["min_unfiled_candidates"]:
        st = "attention"
    else:
        st = "ok"
    usd = c["recovered_ytd_usd"]
    text = f"USD {usd:,.0f} recovered this year"
    sup = [_sup("Claim candidates", c["candidates_unfiled"], ""),
           _sup("Coverage expiring in 30 days", c["coverage_expiring_30d_vehicles"], "cars"),
           _sup("Paid claims this year", c["paid_claims_ytd"], "claims")]
    return st, usd, text, sup


def _ota_wave_attention(g: dict, att: dict) -> bool:
    """A wave with stalled cars above the share, or a failure rate at the share of its halt threshold.

    Stalled: ``stalled × 100 > stalled_share_pct × admitted`` (spec § D5 "> 2%"). Failure rate:
    ``failed / terminal ≥ failure_rate_of_halt_pct / 100 × max_failure_rate``, judged only once
    ``max(1, min_terminal)`` cars are terminal (the Rollout Monitor's "enough terminal cars").
    Compared in ``Decimal`` so a boundary is exact.
    """
    gc, ga = g.get("counts") or {}, g.get("attrs") or {}
    admitted, stalled = gc.get("admitted", 0), gc.get("stalled", 0)
    terminal, failed = gc.get("terminal", 0), gc.get("failed", 0)
    if admitted > 0 and stalled * 100 > att["stalled_share_pct"] * admitted:
        return True
    rate = ga.get("max_failure_rate")
    if not _is_number(rate) or rate < 0:
        return False
    if terminal <= 0 or terminal < max(1, int(ga.get("min_terminal") or 0)):
        return False
    lhs = Decimal(failed) * 100
    rhs = Decimal(str(att["failure_rate_of_halt_pct"])) * Decimal(str(rate)) * Decimal(terminal)
    return lhs >= rhs


def _ota(f: dict, r: dict, now) -> tuple:
    att, act = r["attention"], r["action"]
    groups = f.get("groups") or {}
    campaigns = {k: g for k, g in groups.items() if k.startswith("c:")}
    waves = {k: g for k, g in groups.items() if k.startswith("w:")}
    halted = [g for g in campaigns.values() if (g.get("attrs") or {}).get("halted") is True]
    attention_waves = [g for g in waves.values() if _ota_wave_attention(g, att)]
    if len(halted) >= act["min_halted_waves"]:
        st = "action"
    elif attention_waves:
        st = "attention"
    else:
        st = "ok"
    # Campaigns are counted from the merged groups, not summed per-fleet counts: a campaign
    # with cars in two fleets is one campaign. Cars are disjoint per fleet, so car counts sum.
    n = len(campaigns)
    c = f["counts"]
    admitted, installed = c["admitted"], c["installed"]
    done = round(installed * 100 / admitted, 1) if admitted > 0 else None
    text = f"{n} active OTA {_plural(n, 'campaign', 'campaigns')}"
    sup = [_sup("Halted waves", len(halted), "waves"),
           _sup("Stalled cars", c["stalled"], "cars"),
           _sup("Cars completed", done, "%")]
    # § D7: the Rollout Monitor opens on the one campaign at issue, when there is exactly one.
    at_issue = {(g.get("attrs") or {}).get("campaign_id") for g in (halted if st == "action" else attention_waves)}
    at_issue.discard(None)
    query = f"campaign={quote(next(iter(at_issue)), safe='')}" if len(at_issue) == 1 else None
    return st, n, text, sup, query


_EVALUATORS = {
    "safety": _safety, "ota": _ota, "connectivity": _connectivity, "data_collection": _data_collection,
    "quality": _quality, "recall": _recall, "warranty": _warranty,
}


def evaluate(tile_id: str, figures: dict, rule: dict, now: datetime.datetime) -> dict:
    """State, headline and supporting figures for ``ok`` figures (figures.md § States).

    Raises ``ValueError`` for a tile with no evaluator (service, build, order) and
    ``KeyError`` when a required count is missing; ``render`` turns both into
    ``unavailable`` rather than inventing a 0.
    """
    fn = _EVALUATORS.get(tile_id)
    if fn is None:
        raise ValueError(f"no evaluator for tile {tile_id!r}")
    st, value, text, sup, *rest = fn(figures, rule, now)
    out = {"state": st, "headline": {"value": value, "unit": rule.get("unit", ""), "text": text},
           "supporting": sup[:contract.MAX_SUPPORTING]}
    if rest and rest[0]:
        out["link_query"] = rest[0]
    return out


# ── render ────────────────────────────────────────────────────────────────────

def _tile(tile_id: str, rule: dict, link: dict | None) -> dict:
    tile_link = None
    if link and (link.get("path") or link.get("app", "none") != "none"):
        # Link paths may carry {attention.x} placeholders, filled from this rule.
        tile_link = {"path": _render_text(link.get("path", ""), rule, f"link.{tile_id}"),
                     "app": link.get("app", "none")}
    tile = contract.base_tile(tile_id, rule["label"], rule, tile_link)
    if link and link.get("managed_in"):
        tile["managed_in"] = link["managed_in"]
    return tile


def _unavailable(tile: dict, text: str) -> dict:
    tile["state"] = "unavailable"
    tile["headline"]["value"] = None
    tile["headline"]["text"] = text
    tile["supporting"] = []
    return tile


def render(tile_id: str, figures: dict | None, rule: dict, link: dict | None,
           now: datetime.datetime, snapshot_at: str | None) -> dict:
    """The full § D1 tile for one tile's figures (already combined for the caller's scopes)."""
    tile = _tile(tile_id, rule, link)
    tile["snapshot_at"] = snapshot_at
    if figures is None:
        return _unavailable(tile, "unavailable")
    tile["source"] = dict(figures.get("source") or tile["source"])
    status = figures.get("status")

    if status == "not_connected":
        tile["state"] = "not_connected"
        tile["integration_point"] = figures.get("integration_point")
        tile["headline"]["value"] = None
        tile["headline"]["text"] = "not connected"
        return tile

    if status == "failed":
        last_good = figures.get("last_good")
        good_at = last_good.get("computed_at") if isinstance(last_good, dict) else None
        tile["computed_at"] = good_at
        if figures.get("error") == "truncated":
            return _unavailable(tile, "too many episodes to count in one pass")
        return _unavailable(tile, contract.unavailable_text(good_at))

    if status != "ok":
        return _unavailable(tile, "unavailable")

    computed_at = figures.get("computed_at")
    tile["computed_at"] = computed_at
    try:
        ev = evaluate(tile_id, figures, rule, now)
    except (KeyError, TypeError, ValueError):
        return _unavailable(tile, "unavailable")
    tile["state"] = ev["state"]
    if ev.get("link_query") and tile["link"].get("path") and "?" not in tile["link"]["path"]:
        tile["link"] = dict(tile["link"], path=f"{tile['link']['path']}?{ev['link_query']}")
    tile["headline"] = ev["headline"]
    tile["supporting"] = ev["supporting"]
    tile["stale"] = contract.is_stale(computed_at, now, contract.stale_limit_s(rule))
    if tile["stale"] and tile["state"] == "ok":
        _unavailable(tile, f"as of {computed_at}")
    return tile


def render_not_in_role(tile_id: str, rule: dict, link: dict | None) -> dict:
    tile = _tile(tile_id, rule, link)
    tile["state"] = "not_in_role"
    tile["headline"]["value"] = None
    tile["headline"]["text"] = "Not available for your role"
    tile["supporting"] = []
    return tile
