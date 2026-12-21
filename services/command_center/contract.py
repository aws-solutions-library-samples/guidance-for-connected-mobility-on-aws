"""Command Center tile contract (spec 2026-12-11-command-center § D1, § D3).

Two shapes live here:

* **Figures** — what a provider returns and the refresher stores, per tile per scope.
  Raw counts only, no state. States are computed at read time (§ D5) by
  ``thresholds.evaluate`` so a threshold change needs no recompute.
* **Tile** — what the route returns: the § D1 shape, built by ``render_tile``.

Figures shape (a plain dict, JSON- and DynamoDB-safe after ``to_ddb``)::

    {
      "id": "connectivity",
      "status": "ok" | "failed" | "not_connected",
      "computed_at": "2026-12-12T01:00:00Z" | None,   # the source's own time when it has one
      "source": {"kind": "ddb" | "s3_cache" | "none", "ref": "<table or cache key>", "owner": "CMS"},
      "counts": {"<name>": <number>, ...},             # summed across fleets by combine()
      "groups": {"<key>": {"counts": {...}, "attrs": {...}}, ...},  # per campaign / wave
      "rows": [ {...}, ... ],                          # population-only lists (Quality); never combined
      "integration_point": "<text>" | None,            # not_connected only
      "error": "<short reason>" | None,                # failed only; no identifiers
      "last_good": <figures with status ok> | None,    # carried by the refresher on failure
    }

Modules here import each other flat (the Lambda's root is this folder; tests put it on
``sys.path``), the same layout as ``main_api``.
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Any

# ── vocabulary ────────────────────────────────────────────────────────────────

TILE_IDS = (
    "safety", "ota", "connectivity", "data_collection", "quality",
    "recall", "warranty", "service", "build", "order",
)
"""§ D2 display order. The registry must contain exactly these ids on ``main``."""

STATES = ("ok", "attention", "action", "not_connected", "unavailable", "not_in_role")

STATE_SORT = {"action": 0, "attention": 1, "unavailable": 2, "ok": 3,
              "not_connected": 4, "not_in_role": 5}
"""§ D2: exceptions first, then D2 order within a state."""

STATE_CODE = {"ok": 0, "attention": 1, "action": 2, "unavailable": 3, "not_connected": 4}
"""§ D11 EMF ``TileStateCode``. ``not_in_role`` is never emitted (it depends on the caller)."""

FIGURE_STATUSES = ("ok", "failed", "not_connected")
SOURCE_KINDS = ("ddb", "s3_cache", "none")
LINK_APPS = ("cs", "console", "dms", "none")

MAX_SUPPORTING = 3

POPULATION_ONLY = frozenset({"quality"})
"""Tiles whose figures exist only in the ``all`` scope (§ D4)."""


# ── time ──────────────────────────────────────────────────────────────────────

def utcnow() -> datetime.datetime:
    """Patched in tests."""
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


# ── figures constructors (providers call these) ───────────────────────────────

def figures_ok(tile_id: str, *, source: dict, computed_at: str | None,
               counts: dict | None = None, groups: dict | None = None,
               rows: list | None = None) -> dict:
    _check_source(source, allow_none=False)
    return {
        "id": tile_id, "status": "ok", "computed_at": computed_at, "source": dict(source),
        "counts": dict(counts or {}), "groups": {k: _group(v) for k, v in (groups or {}).items()},
        "rows": list(rows or []), "integration_point": None, "error": None, "last_good": None,
    }


def figures_failed(tile_id: str, *, source: dict, error: str) -> dict:
    """A source read failed. ``error`` is a short reason (an exception class name), never data."""
    _check_source(source, allow_none=False)
    return {
        "id": tile_id, "status": "failed", "computed_at": None, "source": dict(source),
        "counts": {}, "groups": {}, "rows": [], "integration_point": None,
        "error": str(error)[:120], "last_good": None,
    }


def figures_not_connected(tile_id: str, integration_point: str) -> dict:
    return {
        "id": tile_id, "status": "not_connected", "computed_at": None,
        "source": {"kind": "none", "ref": "", "owner": ""},
        "counts": {}, "groups": {}, "rows": [], "integration_point": integration_point,
        "error": None, "last_good": None,
    }


def _group(g: dict) -> dict:
    return {"counts": dict(g.get("counts") or {}), "attrs": dict(g.get("attrs") or {})}


def _check_source(source: dict, *, allow_none: bool) -> None:
    kind = source.get("kind")
    if kind not in SOURCE_KINDS or (kind == "none" and not allow_none):
        raise ValueError(f"bad source kind {kind!r}")
    if kind != "none" and not source.get("ref"):
        raise ValueError("source.ref required")


# ── combine (multi-fleet callers, § D4) ───────────────────────────────────────

def _num(v: Any) -> int | float:
    if isinstance(v, bool):
        raise TypeError("bool is not a figure")
    f = float(v)
    return int(f) if f.is_integer() else f


def combine(figures_list: list[dict]) -> dict:
    """Combine one tile's figures from several fleet scopes.

    Counts are summed (numerators and denominators separately; a percentage is never
    averaged). Group counts are summed per key; group attrs are taken from the first
    scope that has the group. Any scope ``failed`` makes the result ``failed`` (a partial
    sum would under-count). ``computed_at`` is the oldest of the inputs. ``rows`` are
    never combined (population-only tiles live in ``all``).
    """
    if not figures_list:
        raise ValueError("nothing to combine")
    if len(figures_list) == 1:
        return figures_list[0]
    first = figures_list[0]
    statuses = {f["status"] for f in figures_list}
    if "failed" in statuses:
        failed = next(f for f in figures_list if f["status"] == "failed")
        return dict(failed, last_good=None)
    if statuses == {"not_connected"}:
        return first
    counts: dict[str, int | float] = {}
    groups: dict[str, dict] = {}
    stamps = []
    for f in figures_list:
        for k, v in (f.get("counts") or {}).items():
            counts[k] = counts.get(k, 0) + _num(v)
        for gk, g in (f.get("groups") or {}).items():
            tgt = groups.setdefault(gk, {"counts": {}, "attrs": dict(g.get("attrs") or {})})
            for k, v in (g.get("counts") or {}).items():
                tgt["counts"][k] = tgt["counts"].get(k, 0) + _num(v)
        ts = parse_iso(f.get("computed_at"))
        if ts is not None:
            stamps.append(ts)
    return {
        **first,
        "counts": counts,
        "groups": groups,
        "rows": [],
        "computed_at": iso(min(stamps)) if stamps else None,
        "last_good": None,
    }


# ── DynamoDB conversion ───────────────────────────────────────────────────────

def to_ddb(v: Any) -> Any:
    """floats → Decimal (boto3 rejects float), recursively."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: to_ddb(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [to_ddb(x) for x in v]
    return v


def from_ddb(v: Any) -> Any:
    """Decimal → int/float, recursively."""
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: from_ddb(x) for k, x in v.items()}
    if isinstance(v, list):
        return [from_ddb(x) for x in v]
    return v


# ── tile rendering (route side) ───────────────────────────────────────────────

def is_stale(computed_at: str | None, now: datetime.datetime, limit_s: int) -> bool:
    ts = parse_iso(computed_at)
    if ts is None:
        return False
    return (now - ts).total_seconds() > limit_s


def stale_limit_s(rule: dict) -> int:
    """§ D1: min(2 × expected_refresh_s, the source's own max age when it has one)."""
    limit = 2 * int(rule["expected_refresh_s"])
    max_age = rule.get("source_max_age_s")
    if max_age:
        limit = min(limit, int(max_age))
    return limit


def base_tile(tile_id: str, label: str, rule: dict, link: dict | None) -> dict:
    return {
        "id": tile_id, "label": label, "state": "unavailable", "stale": False,
        "headline": {"value": None, "unit": rule.get("unit", ""), "text": ""},
        "supporting": [], "computed_at": None, "snapshot_at": None,
        "expected_refresh_s": int(rule["expected_refresh_s"]),
        "source": {"kind": "none", "ref": "", "owner": ""},
        "rule": {"id": rule["id"], "attention": rule.get("attention_text", ""),
                 "action": rule.get("action_text", ""), "hover": rule.get("hover", "")},
        "link": dict(link) if link else {"path": "", "app": "none"},
        "integration_point": None,
        "managed_in": None,
    }


def unavailable_text(last_good_computed_at: str | None) -> str:
    if last_good_computed_at:
        return f"unavailable since {last_good_computed_at}"
    return "unavailable"


def sort_tiles(tiles: list[dict]) -> list[dict]:
    order = {tid: i for i, tid in enumerate(TILE_IDS)}
    return sorted(tiles, key=lambda t: (STATE_SORT.get(t["state"], 9), order.get(t["id"], 99)))
