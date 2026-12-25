"""Warranty tile: recovery and claim candidates from the Fleet Intelligence warranty views
(figures.md § warranty).

``candidates_expiring_30d`` counts unfiled candidates whose vin has a coverage row with
``expires_within_30d is True``; ``paid_claims_ytd`` counts claims with status ``Paid`` and
``paid_at`` in the refresher's current year.
"""
from __future__ import annotations

import datetime
from collections.abc import Mapping

import lifecycle_cache
import recall_source
from providers import Clients
from providers import _fi_views as v

TILE_ID = "warranty"


# The refresher scans the vehicles table once per run and passes the rows as ``vehicles=``.
NEEDS_VEHICLES = True


def tile_source(env: Mapping[str, str]) -> dict:
    return v.source(lifecycle_cache.KIND_WARRANTY)


def _zero() -> dict:
    return {"recovered_ytd_usd": 0, "candidates_unfiled": 0, "candidates_expiring_30d": 0,
            "coverage_expiring_30d_vehicles": 0, "paid_claims_ytd": 0}


def read(env: Mapping[str, str], clients: Clients, now: datetime.datetime, *,
         vehicles: list[dict] | None = None) -> dict[str, dict]:
    year = str(now.year)

    def figures(fleet_id: str | None, view: dict) -> tuple[dict, dict]:
        summary = recall_source.get_warranty_summary(fleet_id, view, today=now.date())
        claims = recall_source.get_warranty_claims(fleet_id, view)
        if not summary.get("available") or not claims.get("available"):
            raise v.unavailable()
        coverage = view.get("coverage") or []
        if fleet_id is not None:
            fleet_vins = {r.get("vin") for r in view.get("cohort") or [] if r.get("fleet_id") == fleet_id}
            coverage = [r for r in coverage if r.get("vin") in fleet_vins]
        expiring = {r.get("vin") for r in coverage if r.get("expires_within_30d") is True}
        candidates = claims.get("candidates") or []
        counts = _zero()
        counts["recovered_ytd_usd"] = summary.get("recovered_ytd_usd") or 0
        counts["candidates_unfiled"] = len(candidates)
        counts["candidates_expiring_30d"] = sum(1 for cand in candidates if cand.get("vin") in expiring)
        counts["coverage_expiring_30d_vehicles"] = v.as_int(summary.get("coverage_expiring_30d_vehicles"))
        counts["paid_claims_ytd"] = sum(
            1 for cl in claims.get("claims") or []
            if cl.get("status") == "Paid" and str(cl.get("paid_at") or "").startswith(year)
        )
        return counts, {}

    return v.read_scopes(TILE_ID, lifecycle_cache.KIND_WARRANTY, env, clients, figures, _zero, vehicles)
