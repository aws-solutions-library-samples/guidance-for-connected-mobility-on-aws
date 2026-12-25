"""recall_source — pure read functions over a precomputed recall/warranty slice.

The slice (G6-2 shape) is written by the recall-cache refresh task via
lifecycle_cache.publish under recall_views_root().  Every function here
takes the already-loaded slice dict; no S3, Athena, or DynamoDB calls are made.

Design calls bound here
-----------------------
G6-1  Max cache age 26 h, measured on computed_at.
G6-2  Slice fields: computed_at, managed_as_of, campaigns, fleet_summary,
      vehicle_status, coverage, claims, candidates, cohort.
G6-3  VIN absent from cohort → available=False, reason="not_in_cohort".
      Slice missing a cohort list is malformed → unavailable.
G6-4  Stale / absent / malformed → unavailable (None or available=False).
G6-5  Response shapes for all read routes.
G6-9  blocking_recalls: None when unavailable or VIN not in cohort;
      blocks on do_not_drive OR (safety class AND CONFIRMED match).
"""
from __future__ import annotations

import datetime
from typing import Any

# ---------------------------------------------------------------------------
# Public constant
# ---------------------------------------------------------------------------

RECALL_MAX_AGE_SECONDS: int = 26 * 3600


# ---------------------------------------------------------------------------
# Injectable clock
# ---------------------------------------------------------------------------

def _utcnow() -> datetime.datetime:
    """Return the current UTC time. Patched in tests."""
    return datetime.datetime.now(tz=datetime.timezone.utc)


# ---------------------------------------------------------------------------
# Cache loading / validation
# ---------------------------------------------------------------------------

def load_recall_cache(cache: dict | None, *, kind: str = "recall") -> dict | None:
    """Validate the recall slice and return it (with available=True) or None.

    Returns None for: absent, missing/unparseable computed_at, older than
    RECALL_MAX_AGE_SECONDS, or missing cohort list (G6-3).
    Age check happens before the cohort check so a stale cache with no cohort
    is reported as stale (not malformed).
    """
    if cache is None:
        return None
    raw_ts = cache.get("computed_at")
    if not raw_ts:
        return None
    try:
        computed_at = datetime.datetime.fromisoformat(str(raw_ts))
    except (ValueError, TypeError):
        return None
    # Fix A1: reject naive timestamps (no tzinfo) — callers must provide UTC-aware.
    if computed_at.tzinfo is None:
        return None
    now = _utcnow()
    # Fix A1: reject computed_at more than 5 minutes in the future.
    if (computed_at - now).total_seconds() > 300:
        return None
    age = (now - computed_at).total_seconds()
    if age > RECALL_MAX_AGE_SECONDS:
        return None
    cohort = cache.get("cohort")
    if not isinstance(cohort, list):
        return None
    # G6-21: require all lists for the stated kind; validate row shapes.
    _required = (
        ("campaigns", "vehicle_status", "fleet_summary")
        if kind == "recall"
        else ("coverage", "claims", "candidates")
    )
    for _k in _required:
        if not isinstance(cache.get(_k), list):
            return None
    for _r in (cache.get("cohort") or []):
        if not isinstance(_r, dict) or not isinstance(_r.get("vin"), str):
            return None
    # Types are the writer's (the _parse_* functions below): bool means exactly
    # True/False (a "false" string is truthy), counts are ints and never bools.
    if kind == "recall":
        for _r in (cache.get("vehicle_status") or []):
            if not isinstance(_r, dict) or not isinstance(_r.get("vin"), str):
                return None
            if type(_r.get("remedied")) is not bool:
                return None
        for _r in (cache.get("campaigns") or []):
            if not isinstance(_r, dict) or not isinstance(_r.get("campaign_id"), str):
                return None
            if (type(_r.get("do_not_drive")) is not bool
                    or type(_r.get("park_outside")) is not bool):
                return None
        for _r in (cache.get("fleet_summary") or []):
            if not isinstance(_r, dict) or not isinstance(_r.get("campaign_id"), str):
                return None
            for _ck in ("confirmed", "population", "remedied"):
                if type(_r.get(_ck)) is not int:  # absent, null or bool → malformed
                    return None
    else:
        for _lk in ("coverage", "claims", "candidates"):
            for _r in (cache.get(_lk) or []):
                if not isinstance(_r, dict) or not isinstance(_r.get("vin"), str):
                    return None
        for _r in (cache.get("claims") or []):
            _paid = _r.get("paid_amount_usd")
            if _paid is not None and type(_paid) not in (int, float):
                return None
        for _r in (cache.get("coverage") or []):
            _exp = _r.get("expires_within_30d")
            if _exp is not None and type(_exp) is not bool:
                return None
    return {**cache, "available": True, "source_read": True}


# ---------------------------------------------------------------------------
# Fleet and campaign reads
# ---------------------------------------------------------------------------

def get_fleet_summary(fleet_id: str | None, cache: dict | None) -> dict:
    """Return recall summary for a fleet (or all fleets when fleet_id is None).

    Fleet-scoped: use counts from fleet_summary rows (confirmed, population,
    remedied) merged with campaign catalog attributes (safety_text, recall_class …).
    All-scope: sum confirmed and population independently per campaign — never as
    one combined number (G6-5 / PRD MH9).
    """
    loaded = load_recall_cache(cache)
    if loaded is None:
        return {"available": False}
    catalog: dict[str, dict] = {
        c["campaign_id"]: c for c in (loaded.get("campaigns") or [])
    }
    fleet_rows: list[dict] = loaded.get("fleet_summary") or []
    if fleet_id is not None:
        fleet_rows = [r for r in fleet_rows if r.get("fleet_id") == fleet_id]
        summaries = fleet_rows
    else:
        by_cid: dict[str, dict] = {}
        for r in fleet_rows:
            cid = r["campaign_id"]
            if cid not in by_cid:
                by_cid[cid] = {"campaign_id": cid, "confirmed": 0,
                               "population": 0, "remedied": 0}
            by_cid[cid]["confirmed"] += r.get("confirmed", 0)
            by_cid[cid]["population"] += r.get("population", 0)
            by_cid[cid]["remedied"] += r.get("remedied", 0)
        summaries = list(by_cid.values())
    result_campaigns = []
    for r in summaries:
        cat = catalog.get(r["campaign_id"], {})
        if fleet_id is None:
            _total = r.get("confirmed", 0) + r.get("population", 0) + r.get("remedied", 0)
            _completion_pct = round(100.0 * r.get("remedied", 0) / _total, 2) if _total > 0 else None
        else:
            _completion_pct = r.get("completion_pct")
        # Fix A4: keep only G6-5 fleet recall route fields.
        result_campaigns.append({
            "campaign_id": r.get("campaign_id"),
            "recall_class": cat.get("recall_class"),
            "component": cat.get("component"),
            "do_not_drive": cat.get("do_not_drive"),
            "park_outside": cat.get("park_outside"),
            "safety_text": cat.get("safety_text"),
            "remedy_available_from": cat.get("remedy_available_from"),
            "received_date": cat.get("received_date"),
            "catalog_version": cat.get("catalog_version"),
            "confirmed": r.get("confirmed"),
            "population": r.get("population"),
            "remedied": r.get("remedied"),
            "completion_pct": _completion_pct,
        })
    return {
        "available": True,
        "source_read": True,
        "computed_at": loaded.get("computed_at"),
        "managed_as_of": loaded.get("managed_as_of"),
        "fleet_id": fleet_id,
        "campaigns": result_campaigns,
    }


def get_vehicle_recalls(vin: str, cache: dict | None) -> dict:
    """Return per-vehicle recall entries from a fresh slice.

    Unavailable cache → available=False with NO campaigns key (G6-4), so that
    a caller can never mistake "no open recalls" for "source unread".
    VIN not in cohort → available=False, reason="not_in_cohort" (G6-3).
    VIN in cohort but no matching rows → available=True, campaigns=[] (source was read).
    """
    loaded = load_recall_cache(cache)
    if loaded is None:
        return {"available": False}
    cohort_vins = {r["vin"] for r in (loaded.get("cohort") or [])}
    if vin not in cohort_vins:
        return {"available": False, "reason": "not_in_cohort"}
    catalog: dict[str, dict] = {
        c["campaign_id"]: c for c in (loaded.get("campaigns") or [])
    }
    vehicle_rows = [
        r for r in (loaded.get("vehicle_status") or []) if r.get("vin") == vin
    ]
    result_campaigns = []
    for r in vehicle_rows:
        cat = catalog.get(r.get("campaign_id", ""), {})
        # Fix A4: keep only G6-5 per-vehicle recall route fields + catalog fields.
        result_campaigns.append({
            "campaign_id": r.get("campaign_id"),
            "recall_class": cat.get("recall_class"),
            "do_not_drive": cat.get("do_not_drive"),
            "park_outside": cat.get("park_outside"),
            "safety_text": cat.get("safety_text"),
            "component": cat.get("component"),
            "remedy_available_from": cat.get("remedy_available_from"),
            "received_date": cat.get("received_date"),
            "vin": r.get("vin"),
            "vehicle_id": r.get("vehicle_id"),
            "fleet_id": r.get("fleet_id"),
            "match_basis": r.get("match_basis"),
            "confirming_code": r.get("confirming_code"),
            "confirming_seen_on": r.get("confirming_seen_on"),
            "confirming_source": r.get("confirming_source"),
            "remedied": r.get("remedied"),
            "remedy_ref": r.get("remedy_ref"),
            "remedied_on": r.get("remedied_on"),
        })
    return {
        "available": True,
        "source_read": True,
        "computed_at": loaded.get("computed_at"),
        "vin": vin,
        "campaigns": result_campaigns,
    }


def get_campaign_vehicles(
    campaign_id: str, fleet_id: str | None, cache: dict | None
) -> dict:
    """Return all vehicle-status rows for a campaign, optionally scoped to a fleet."""
    loaded = load_recall_cache(cache)
    if loaded is None:
        return {"available": False}
    rows = [
        r for r in (loaded.get("vehicle_status") or [])
        if r.get("campaign_id") == campaign_id
    ]
    if fleet_id is not None:
        fleet_vins = {
            r["vin"] for r in (loaded.get("cohort") or [])
            if r.get("fleet_id") == fleet_id
        }
        rows = [r for r in rows if r.get("vin") in fleet_vins]
    return {
        "available": True,
        "source_read": True,
        "computed_at": loaded.get("computed_at"),
        "campaign_id": campaign_id,
        "vehicles": rows,
    }


# ---------------------------------------------------------------------------
# VIN-level coverage and warranty
# ---------------------------------------------------------------------------

def get_vehicle_coverage(vin: str, cache: dict | None) -> dict:
    """Return warranty-coverage rows for a VIN (cohort-gated)."""
    loaded = load_recall_cache(cache, kind="warranty")
    if loaded is None:
        return {"available": False}
    cohort_vins = {r["vin"] for r in (loaded.get("cohort") or [])}
    if vin not in cohort_vins:
        return {"available": False, "reason": "not_in_cohort"}
    coverage = [r for r in (loaded.get("coverage") or []) if r.get("vin") == vin]
    return {
        "available": True,
        "source_read": True,
        "computed_at": loaded.get("computed_at"),
        "vin": vin,
        "coverage": coverage,
    }


def get_warranty_summary(
    fleet_id: str | None, cache: dict | None, *, today: datetime.date
) -> dict:
    """Warranty recovery summary: YTD paid amounts and expiring coverage count.

    G6-5: recovered = DMS claims with status 'Paid', by paid_at in current year.
    Months January through the current month, summing to recovered_ytd_usd.
    paid_amount_usd is the source column; only Paid rows contribute.
    Expiring = distinct VINs with any coverage row expires_within_30d=True.
    """
    loaded = load_recall_cache(cache, kind="warranty")
    if loaded is None:
        return {"available": False}
    claims = list(loaded.get("claims") or [])
    coverage = list(loaded.get("coverage") or [])
    if fleet_id is not None:
        fleet_vins = {
            r["vin"] for r in (loaded.get("cohort") or [])
            if r.get("fleet_id") == fleet_id
        }
        claims = [r for r in claims if r.get("vin") in fleet_vins]
        coverage = [r for r in coverage if r.get("vin") in fleet_vins]
    current_year = today.year
    by_month: dict[str, float] = {}
    for r in claims:
        if r.get("status") != "Paid":
            continue
        paid_at = str(r.get("paid_at") or "")
        if paid_at[:4] != str(current_year):
            continue
        m = paid_at[:7]
        if m > today.strftime("%Y-%m"):
            continue
        by_month[m] = by_month.get(m, 0.0) + round(float(r.get("paid_amount_usd") or 0), 2)
    recovered_by_month = [
        {"month": f"{current_year}-{mn:02d}",
         "usd": round(by_month.get(f"{current_year}-{mn:02d}", 0.0), 2)}
        for mn in range(1, today.month + 1)
    ]
    expiring_vins = {r["vin"] for r in coverage if r.get("expires_within_30d") is True}
    return {
        "available": True,
        "source_read": True,
        "computed_at": loaded.get("computed_at"),
        "recovered_ytd_usd": round(sum(e["usd"] for e in recovered_by_month), 2),
        "recovered_by_month": recovered_by_month,
        "coverage_expiring_30d_vehicles": len(expiring_vins),
    }


def get_warranty_claims(fleet_id: str | None, cache: dict | None) -> dict:
    """Return DMS warranty claims and candidates in scope.

    G6-5: paid_amount_usd is null (None) unless status == 'Paid'.
    verdict and verdict_reason are verbatim (no normalisation).
    """
    loaded = load_recall_cache(cache, kind="warranty")
    if loaded is None:
        return {"available": False}
    claims = list(loaded.get("claims") or [])
    candidates = list(loaded.get("candidates") or [])
    if fleet_id is not None:
        fleet_vins = {
            r["vin"] for r in (loaded.get("cohort") or [])
            if r.get("fleet_id") == fleet_id
        }
        claims = [r for r in claims if r.get("vin") in fleet_vins]
        candidates = [r for r in candidates if r.get("vin") in fleet_vins]
    # G6-5: only unclaimed candidates with approvable verdict reach the route.
    candidates = [
        c for c in candidates
        if not c.get("claimed")
        and c.get("verdict") in ("approved", "requires_review")
    ]
    processed: list[dict] = []
    for claim in claims:
        entry = {**claim}
        if entry.get("status") != "Paid":
            entry["paid_amount_usd"] = None
        processed.append(entry)
    return {
        "available": True,
        "source_read": True,
        "computed_at": loaded.get("computed_at"),
        "claims": processed,
        "candidates": candidates,
    }


# ---------------------------------------------------------------------------
# Blocking-recall gate (used by return-to-service, G6-9)
# ---------------------------------------------------------------------------

def blocking_recalls(vin: str, cache: dict | None) -> list[str] | None:
    """Return campaign_ids that block return-to-service for this VIN (G6-9).

    Returns None when the cache is unavailable or the VIN is not in the cohort
    (fail-closed: caller must refuse return-to-service in both cases).
    Returns an empty list when the VIN is in the cohort and has no blocking recalls.

    A campaign blocks if any unremedied row for this VIN has:
    - do_not_drive=True on the campaign, OR
    - recall_class='safety' AND match_basis='CONFIRMED' on the vehicle row.
    The two conditions are independent (do_not_drive need not be CONFIRMED).
    """
    loaded = load_recall_cache(cache)
    if loaded is None:
        return None
    cohort_vins = {r["vin"] for r in (loaded.get("cohort") or [])}
    if vin not in cohort_vins:
        return None
    campaigns_by_id: dict[str, dict] = {
        c["campaign_id"]: c for c in (loaded.get("campaigns") or [])
    }
    blocking: list[str] = []
    for row in loaded["vehicle_status"]:
        if row.get("vin") != vin:
            continue
        # Fix A2a: only `remedied is True` counts; truthy values (e.g. "true", 1) do not.
        if row.get("remedied") is True:
            continue
        cid = row.get("campaign_id", "")
        # Fix A2b: a campaign absent from the catalog blocks (fail-closed).
        if cid not in campaigns_by_id:
            blocking.append(cid)
            continue
        campaign = campaigns_by_id[cid]
        if campaign.get("do_not_drive"):
            blocking.append(cid)
        elif (
            campaign.get("recall_class") == "safety"
            and row.get("match_basis") == "CONFIRMED"
        ):
            blocking.append(cid)
    return blocking


# ---------------------------------------------------------------------------
# Athena SQL constants (G6-6 order; format with stage before use)
# Column lists pinned by tests against source SQL/schema at commit 83132d44.
# ---------------------------------------------------------------------------

_SQL_FLEET_SUMMARY = (
    "SELECT fleet_id, campaign_id, confirmed, population, remedied, completion_pct "
    "FROM adp_{stage}_fleet_recall.recall_fleet_summary"
)

_SQL_VEHICLE_STATUS = (
    "SELECT campaign_id, vin, fleet_id, match_basis, confirming_code, "
    "confirming_seen_on, confirming_source, remedied, remedy_ref, "
    "remedied_on, rule_version, managed_as_of "
    "FROM adp_{stage}_fleet_recall.recall_vehicle_status"
)

_SQL_CAMPAIGNS_RECEIVED = (
    "SELECT campaign_id, manufacturer, recall_class, component, "
    "summary, consequence, remedy, do_not_drive, park_outside, "
    "models, model_year_min, model_year_max, plants, build_from, "
    "build_to, fault_codes, signature_lookback_days, remedy_labor_op, "
    "remedy_part_numbers, remedy_flat_rate_hours, remedy_available_from, "
    "received_date, catalog_version "
    "FROM adp_{stage}_fleet_recall.recall_campaigns_received"
)

_SQL_WARRANTY_COVERAGE = (
    "SELECT vin, fleet_id, coverage_group, in_service_date, managed_as_of, "
    "not_in_service, miles_to_date, ends_on, miles_limit, miles_left, "
    "daily_avg_miles_30d, expires_within_30d "
    "FROM adp_{stage}_fleet_recall.warranty_coverage"
)

_SQL_MANAGED_VEHICLES = (
    "WITH newest AS ("
    "SELECT MAX(snapshot_date) AS snapshot_date "
    "FROM adp_{stage}_fleet_recall.managed_vehicles"
    ") "
    "SELECT m.vin, m.fleet_id, m.snapshot_date "
    "FROM adp_{stage}_fleet_recall.managed_vehicles m "
    "JOIN newest ON m.snapshot_date = newest.snapshot_date"
)

_SQL_WARRANTY_CLAIMS = (
    "WITH mv AS ("
    "SELECT vin FROM adp_{stage}_fleet_recall.managed_vehicles "
    "WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM adp_{stage}_fleet_recall.managed_vehicles)"
    "), latest AS ("
    "SELECT *, ROW_NUMBER() OVER (PARTITION BY claim_id ORDER BY _seq_no DESC) AS _rn "
    "FROM dms_{stage}.warranty_claims "
    "WHERE vehicle_vin IN (SELECT vin FROM mv)"
    ") "
    "SELECT claim_id, ro_id, line_no, vehicle_vin, dealer_id, labor_op, fault_code, "
    "status, verdict_status, verdict_reason, claimed_amount_usd, "
    "paid_amount_usd, paid_at, terms_version "
    "FROM latest WHERE _rn = 1"
)

_SQL_WARRANTY_CANDIDATES = (
    "WITH mv AS ("
    "SELECT vin FROM adp_{stage}_fleet_recall.managed_vehicles "
    "WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM adp_{stage}_fleet_recall.managed_vehicles)"
    "), latest AS ("
    "SELECT *, ROW_NUMBER() OVER (PARTITION BY ro_id, line_no ORDER BY _seq_no DESC) AS _rn "
    "FROM dms_{stage}.warranty_candidates "
    "WHERE vehicle_vin IN (SELECT vin FROM mv)"
    ") "
    "SELECT ro_id, line_no, vehicle_vin, dealer_id, labor_op, fault_code, "
    "coverage_group, in_service_date, odometer_km, repair_date, "
    "verdict_status, verdict_reason, matched_rule_id, claimed "
    "FROM latest WHERE _rn = 1"
)


# ---------------------------------------------------------------------------
# Primitive helpers for strict row parsing
# ---------------------------------------------------------------------------

def _require(row: dict, col: str) -> str:
    """Return the column value or raise ValueError if it is NULL (None)."""
    val = row.get(col)
    if val is None:
        raise ValueError(f"NULL in non-nullable column {col!r}: {row!r}")
    return val


def _strict_bool(raw: str | None, col: str = "") -> bool:
    """Parse Athena boolean string: only 'true' or 'false' accepted."""
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise ValueError(f"Expected 'true' or 'false' for {col!r}, got {raw!r}")


def _opt_bool(raw: str | None, col: str = "") -> bool | None:
    return None if raw is None else _strict_bool(raw, col)


def _opt_int(raw: str | None) -> int | None:
    return None if raw is None else int(raw)


def _opt_float(raw: str | None) -> float | None:
    return None if raw is None else float(raw)



# ---------------------------------------------------------------------------
# Strict row parsers — NULL in never-null column raises, booleans strict,
# numbers parsed, text verbatim. One parser per Athena source.
# ---------------------------------------------------------------------------

def _parse_fleet_summary(row: dict) -> dict:
    return {
        "fleet_id": _require(row, "fleet_id"),
        "campaign_id": _require(row, "campaign_id"),
        "confirmed": int(_require(row, "confirmed")),
        "population": int(_require(row, "population")),
        "remedied": int(_require(row, "remedied")),
        "completion_pct": _opt_float(row.get("completion_pct")),
    }


def _parse_vehicle_status(row: dict) -> dict:
    return {
        "campaign_id": _require(row, "campaign_id"),
        "vin": _require(row, "vin"),
        "fleet_id": _require(row, "fleet_id"),
        "match_basis": _require(row, "match_basis"),
        "confirming_code": row.get("confirming_code"),
        "confirming_seen_on": row.get("confirming_seen_on"),
        "confirming_source": row.get("confirming_source"),
        "remedied": _strict_bool(_require(row, "remedied"), "remedied"),
        "remedy_ref": row.get("remedy_ref"),
        "remedied_on": row.get("remedied_on"),
        "rule_version": _require(row, "rule_version"),
        "managed_as_of": _require(row, "managed_as_of"),
    }


def _parse_campaign(row: dict) -> dict:
    """Parse a recall_campaigns_received row; build safety_text from parts."""
    summary = _require(row, "summary")
    consequence = _require(row, "consequence")
    remedy = _require(row, "remedy")
    return {
        "campaign_id": _require(row, "campaign_id"),
        "manufacturer": _require(row, "manufacturer"),
        "recall_class": _require(row, "recall_class"),
        "component": _require(row, "component"),
        "summary": summary,
        "consequence": consequence,
        "remedy": remedy,
        "do_not_drive": _strict_bool(_require(row, "do_not_drive"), "do_not_drive"),
        "park_outside": _strict_bool(_require(row, "park_outside"), "park_outside"),
        "remedy_available_from": row.get("remedy_available_from"),
        "received_date": _require(row, "received_date"),
        "catalog_version": _require(row, "catalog_version"),
        # G6-2 / contract §1.5: safety_text = summary + "\n\n" + consequence + "\n\n" + remedy
        "safety_text": summary + "\n\n" + consequence + "\n\n" + remedy,
    }


def _parse_coverage(row: dict) -> dict:
    return {
        "vin": _require(row, "vin"),
        "fleet_id": _require(row, "fleet_id"),
        "coverage_group": _require(row, "coverage_group"),
        "in_service_date": _require(row, "in_service_date"),
        "managed_as_of": _require(row, "managed_as_of"),
        "not_in_service": _strict_bool(_require(row, "not_in_service"), "not_in_service"),
        "miles_to_date": _opt_int(row.get("miles_to_date")),
        "ends_on": row.get("ends_on"),
        "miles_limit": _opt_int(row.get("miles_limit")),
        "miles_left": _opt_int(row.get("miles_left")),
        "daily_avg_miles_30d": _opt_float(row.get("daily_avg_miles_30d")),
        "expires_within_30d": _opt_bool(row.get("expires_within_30d"), "expires_within_30d"),
    }


def _parse_managed(row: dict) -> dict:
    return {
        "vin": _require(row, "vin"),
        "fleet_id": _require(row, "fleet_id"),
        "snapshot_date": _require(row, "snapshot_date"),
        "vehicle_id": None,  # G6-2: vehicle_id None for now
    }


def _parse_claim(row: dict) -> dict:
    return {
        "claim_id": _require(row, "claim_id"),
        "ro_id": _require(row, "ro_id"),
        "line_no": _opt_int(row.get("line_no")),
        "vin": _require(row, "vehicle_vin"),
        "dealer_id": row.get("dealer_id"),
        "labor_op": row.get("labor_op"),
        "fault_code": row.get("fault_code"),
        "status": _require(row, "status"),
        "verdict": _require(row, "verdict_status"),
        "verdict_reason": _require(row, "verdict_reason"),
        "claimed_amount_usd": _opt_float(row.get("claimed_amount_usd")),
        "paid_amount_usd": _opt_float(row.get("paid_amount_usd")),
        "paid_at": row.get("paid_at"),
        "terms_version": row.get("terms_version"),
    }


def _parse_candidate(row: dict) -> dict:
    return {
        "ro_id": _require(row, "ro_id"),
        "line_no": _opt_int(row.get("line_no")),
        "vin": _require(row, "vehicle_vin"),
        "dealer_id": row.get("dealer_id"),
        "labor_op": row.get("labor_op"),
        "fault_code": row.get("fault_code"),
        "coverage_group": row.get("coverage_group"),
        "in_service_date": row.get("in_service_date"),
        "odometer_km": _opt_int(row.get("odometer_km")),
        "repair_date": row.get("repair_date"),
        "verdict": _require(row, "verdict_status"),
        "verdict_reason": _require(row, "verdict_reason"),
        "matched_rule_id": row.get("matched_rule_id"),
        "claimed": _opt_bool(row.get("claimed"), "claimed"),
    }



# ---------------------------------------------------------------------------
# Athena refresh — reads all sources and returns the G6-2 slice dict
# ---------------------------------------------------------------------------

import hashlib as _hashlib
import json as _json
import os as _os


# ---------------------------------------------------------------------------
# Recall campaign index (SDV OTA D-223a): the OTA API checks a campaign's
# recallCampaignId against it at create (D-223b). Built from the raw
# recall_campaigns_received rows; the recall slices are unchanged.
# ---------------------------------------------------------------------------

RECALL_CAMPAIGN_INDEX_SCHEMA_VERSION: int = 1


def parse_athena_string_array(raw: Any, col: str = "models") -> list[str]:
    """Parse an Athena ``array<varchar>`` cell into a list of non-empty strings.

    Accepts the two shapes Athena returns: JSON (``["Azimuth","Windrose"]``) and
    Trino's text rendering (``[Azimuth, Windrose]``). ``[]`` is an empty list.
    Raises ValueError on NULL, a non-array value, or an empty element, so a
    malformed row can never produce a model list that matches by accident.
    """
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not (text.startswith("[") and text.endswith("]")):
            raise ValueError(f"{col!r} is not an array: {raw!r}")
        try:
            items = _json.loads(text)
        except ValueError:
            inner = text[1:-1].strip()
            items = [] if not inner else [p.strip() for p in inner.split(",")]
        if not isinstance(items, list):
            raise ValueError(f"{col!r} is not an array: {raw!r}")
    else:
        raise ValueError(f"{col!r} is not an array: {raw!r}")
    out: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{col!r} has an empty or non-string element: {raw!r}")
        out.append(item.strip())
    return out


def build_campaign_index(rows: list[dict], computed_at: str) -> dict:
    """The recall campaign index object from raw ``recall_campaigns_received`` rows.

    ``{"schemaVersion": 1, "computed_at": ..., "campaigns": [{"campaign_id",
    "recall_class", "models": [...]}]}``, sorted by campaign_id. Raises
    ValueError on a NULL id/class, a malformed ``models`` cell, a naive or
    unparseable ``computed_at``, or one id listed twice with different
    class/models (rows that agree collapse to one). The caller writes nothing
    when this raises, so the OTA API reads a missing or stale index and refuses.
    """
    try:
        ts = datetime.datetime.fromisoformat(str(computed_at))
    except (TypeError, ValueError):
        raise ValueError(f"computed_at is not ISO-8601: {computed_at!r}") from None
    if ts.tzinfo is None:
        raise ValueError("computed_at must be timezone-aware")
    by_id: dict[str, dict] = {}
    for row in rows:
        cid = _require(row, "campaign_id")
        rclass = _require(row, "recall_class")
        if not isinstance(cid, str) or not cid or not isinstance(rclass, str) or not rclass:
            raise ValueError(f"campaign_id/recall_class must be non-empty strings: {row!r}")
        entry = {"campaign_id": cid, "recall_class": rclass,
                 "models": parse_athena_string_array(_require(row, "models"))}
        prior = by_id.get(cid)
        if prior is not None and prior != entry:
            raise ValueError(f"campaign {cid!r} is listed twice with different class or models")
        by_id[cid] = entry
    return {
        "schemaVersion": RECALL_CAMPAIGN_INDEX_SCHEMA_VERSION,
        "computed_at": ts.isoformat(),
        "campaigns": [by_id[k] for k in sorted(by_id)],
    }


def _require_stage() -> str:
    """``ADP_STAGE``, validated by adp_source (fails closed when absent or malformed)."""
    try:
        from services.fleet_intelligence.adp_source import _require_stage as _rs
    except ModuleNotFoundError:  # pragma: no cover - Lambda flat layout
        from adp_source import _require_stage as _rs  # type: ignore  # noqa: PLC0415
    return _rs()


def _build_kw(
    athena_client: Any,
    stage: str,
    workgroup: str | None,
    results_s3_path: str | None,
    deadline: float | None,
    clock: Any,
) -> dict:
    # The FI Lambda's own env names (ui_stack.py), read the way adp_source reads
    # them: no defaults, so a missing value fails the refresh instead of querying
    # another stage's workgroup or writing results nowhere.
    _wg = workgroup or _os.environ["ATHENA_WORKGROUP"]
    _loc = results_s3_path or _os.environ["ATHENA_OUTPUT_LOC"]
    return dict(
        athena_client=athena_client,
        workgroup=_wg,
        results_s3_path=_loc,
        deadline=deadline,
        clock=clock,
    )


def _read_cohort(run_query: Any, stage: str, kw: dict) -> tuple[list, str | None]:
    raw_mv = run_query(_SQL_MANAGED_VEHICLES.format(stage=stage), **kw)
    cohort = [_parse_managed(r) for r in raw_mv]
    managed_as_of = max((r["snapshot_date"] for r in cohort), default=None)
    return cohort, managed_as_of


def read_recall_group(
    athena_client: Any,
    *,
    workgroup: str | None = None,
    results_s3_path: str | None = None,
    stage: str | None = None,
    deadline: float | None = None,
    clock: Any = None,
    index_rows: list | None = None,
) -> dict:
    """Read the recall group (fleet_summary, vehicle_status, campaigns + cohort).

    Reads managed_vehicles itself.  Raises on any query failure.
    Returns: {computed_at, managed_as_of, cohort, campaigns, fleet_summary,
              vehicle_status}.
    When ``index_rows`` is a list, the raw ``recall_campaigns_received`` rows
    are appended to it for :func:`build_campaign_index` (SDV OTA D-223a).
    """
    try:
        from services.fleet_intelligence.adp_source import run_query  # lazy import
    except ModuleNotFoundError:  # pragma: no cover - Lambda flat layout
        from adp_source import run_query  # type: ignore  # noqa: PLC0415

    _stage = stage or _require_stage()
    _kw = _build_kw(athena_client, _stage, workgroup, results_s3_path, deadline, clock)
    computed_at = _utcnow()

    raw_fs = run_query(_SQL_FLEET_SUMMARY.format(stage=_stage), **_kw)
    fleet_summary = [_parse_fleet_summary(r) for r in raw_fs]

    raw_vs = run_query(_SQL_VEHICLE_STATUS.format(stage=_stage), **_kw)
    vehicle_status = [_parse_vehicle_status(r) for r in raw_vs]

    raw_cr = run_query(_SQL_CAMPAIGNS_RECEIVED.format(stage=_stage), **_kw)
    campaigns = [_parse_campaign(r) for r in raw_cr]
    if index_rows is not None:
        # D-223a: the raw rows (with `models`) for build_campaign_index; the slice keeps its G6-2 shape.
        index_rows.extend(raw_cr)

    cohort, managed_as_of = _read_cohort(run_query, _stage, _kw)

    # G6-13: vehicle_status.managed_as_of must equal the cohort's managed_as_of.
    if managed_as_of is not None and vehicle_status:
        mismatched = {r["managed_as_of"] for r in vehicle_status
                      if r.get("managed_as_of") != managed_as_of}
        if mismatched:
            raise ValueError(
                f"Snapshot mismatch: cohort managed_as_of={managed_as_of!r}, "
                f"vehicle_status has {mismatched}"
            )

    return {
        "computed_at": computed_at.isoformat(),
        "managed_as_of": managed_as_of,
        "cohort": cohort,
        "campaigns": campaigns,
        "fleet_summary": fleet_summary,
        "vehicle_status": vehicle_status,
    }


def read_warranty_group(
    athena_client: Any,
    *,
    workgroup: str | None = None,
    results_s3_path: str | None = None,
    stage: str | None = None,
    deadline: float | None = None,
    clock: Any = None,
) -> dict:
    """Read the warranty group (coverage, claims, candidates + cohort).

    Reads managed_vehicles itself.  Raises on any query failure.
    Returns: {computed_at, managed_as_of, cohort, coverage, claims, candidates}.
    """
    try:
        from services.fleet_intelligence.adp_source import run_query  # lazy import
    except ModuleNotFoundError:  # pragma: no cover - Lambda flat layout
        from adp_source import run_query  # type: ignore  # noqa: PLC0415

    _stage = stage or _require_stage()
    _kw = _build_kw(athena_client, _stage, workgroup, results_s3_path, deadline, clock)
    computed_at = _utcnow()

    raw_wc = run_query(_SQL_WARRANTY_COVERAGE.format(stage=_stage), **_kw)
    coverage = [_parse_coverage(r) for r in raw_wc]

    cohort, managed_as_of = _read_cohort(run_query, _stage, _kw)

    # G6-21: coverage.managed_as_of must equal the cohort's managed_as_of.
    if managed_as_of is not None and coverage:
        mismatched = {r["managed_as_of"] for r in coverage
                      if r.get("managed_as_of") != managed_as_of}
        if mismatched:
            raise ValueError(
                f"Snapshot mismatch: cohort managed_as_of={managed_as_of!r}, "
                f"coverage has {mismatched}"
            )

    raw_claims = run_query(_SQL_WARRANTY_CLAIMS.format(stage=_stage), **_kw)
    claims = [_parse_claim(r) for r in raw_claims]

    raw_cands = run_query(_SQL_WARRANTY_CANDIDATES.format(stage=_stage), **_kw)
    candidates = [_parse_candidate(r) for r in raw_cands]

    return {
        "computed_at": computed_at.isoformat(),
        "managed_as_of": managed_as_of,
        "cohort": cohort,
        "coverage": coverage,
        "claims": claims,
        "candidates": candidates,
    }


def refresh_recall_cache(
    athena_client: Any,
    fleet_id: str | None = None,
    *,
    workgroup: str | None = None,
    results_s3_path: str | None = None,
    stage: str | None = None,
    deadline: float | None = None,
    clock: Any = None,
) -> dict:
    """Read all recall/warranty sources via Athena and return the G6-2 slice dict.

    Calls read_recall_group and read_warranty_group; merges into one dict.
    fleet_id is unused in this revision (reads all fleets; cohort from newest
    managed_vehicles snapshot).
    """
    rg = read_recall_group(
        athena_client,
        workgroup=workgroup,
        results_s3_path=results_s3_path,
        stage=stage,
        deadline=deadline,
        clock=clock,
    )
    wg = read_warranty_group(
        athena_client,
        workgroup=workgroup,
        results_s3_path=results_s3_path,
        stage=stage,
        deadline=deadline,
        clock=clock,
    )
    return {
        "computed_at": rg["computed_at"],
        "managed_as_of": rg["managed_as_of"],
        "campaigns": rg["campaigns"],
        "fleet_summary": rg["fleet_summary"],
        "vehicle_status": rg["vehicle_status"],
        "coverage": wg["coverage"],
        "claims": wg["claims"],
        "candidates": wg["candidates"],
        "cohort": rg["cohort"],
    }



# ---------------------------------------------------------------------------
# Cache slicing — partitions the full G6-2 dict into publishable slices
# ---------------------------------------------------------------------------

_VIN_SHARDS: int = 16


def _vin_shard(vin: str) -> int:
    """Return sha256(vin) mod 16 — matches lifecycle_cache series shard pattern."""
    return int.from_bytes(
        _hashlib.sha256(vin.encode("utf-8")).digest()[:4], "big"
    ) % _VIN_SHARDS


def _filter_cache(cache: dict, vins: frozenset[str], fleet_id: str | None = None) -> dict:
    """Return a copy of cache with all per-VIN data restricted to the given VINs.

    fleet_id is supplied for fleet slices (filters fleet_summary by fleet_id) and
    omitted for VIN shards (drops fleet_summary entirely).
    """
    result: dict = {
        "computed_at": cache["computed_at"],
        "managed_as_of": cache.get("managed_as_of"),
    }
    if "campaigns" in cache:
        result["campaigns"] = cache["campaigns"]
    if "fleet_summary" in cache:
        if fleet_id is not None:
            result["fleet_summary"] = [
                r for r in cache["fleet_summary"] if r.get("fleet_id") == fleet_id
            ]
        else:
            # VIN shard: no fleet rows, but the key stays (an empty list), because
            # load_recall_cache treats a recall slice without fleet_summary as
            # malformed (G6-13); omitting it made every VIN shard unavailable.
            result["fleet_summary"] = []
    if "vehicle_status" in cache:
        result["vehicle_status"] = [
            r for r in cache["vehicle_status"] if r.get("vin") in vins
        ]
    if "coverage" in cache:
        result["coverage"] = [
            r for r in cache["coverage"] if r.get("vin") in vins
        ]
    if "claims" in cache:
        result["claims"] = [
            r for r in cache["claims"] if r.get("vin") in vins
        ]
    if "candidates" in cache:
        result["candidates"] = [
            r for r in cache["candidates"] if r.get("vin") in vins
        ]
    if "cohort" in cache:
        result["cohort"] = [
            r for r in cache["cohort"] if r.get("vin") in vins
        ]
    return result


def slice_cache(cache: dict) -> list[tuple[str, str, dict]]:
    """Partition the full G6-2 cache dict into (name, scope, body) slices.

    Slices (G6-1):
    - ``"all"``            one slice containing all data
    - ``scope_name(fid)``  one per fleet, containing only that fleet's VINs
    - ``"vin-shard-NN"``   16 shards by sha256(vin) mod 16
    """
    try:
        from services.fleet_intelligence import lifecycle_cache as _lc
    except ModuleNotFoundError:  # pragma: no cover - Lambda flat layout
        import lifecycle_cache as _lc  # type: ignore  # noqa: PLC0415

    slices: list[tuple[str, str, dict]] = []

    # "all" slice
    slices.append(("all", "all", cache))

    # per-fleet slices
    cohort = cache.get("cohort") or []
    fleet_ids: list[str] = list({
        r["fleet_id"] for r in cohort if r.get("fleet_id")
    })
    for fid in fleet_ids:
        fleet_vins = frozenset(r["vin"] for r in cohort if r.get("fleet_id") == fid)
        name = _lc.scope_name(fid)
        body = _filter_cache(cache, fleet_vins, fleet_id=fid)
        slices.append((name, fid, body))

    # 16 VIN-shard slices
    for shard in range(_VIN_SHARDS):
        shard_vins = frozenset(
            r["vin"] for r in cohort if _vin_shard(r["vin"]) == shard
        )
        name = f"vin-shard-{shard:02d}"
        slices.append((name, name, _filter_cache(cache, shard_vins)))

    return slices
