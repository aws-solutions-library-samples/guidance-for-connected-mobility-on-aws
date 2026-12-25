"""Vehicle-maker (population) routes for the Connected Services portal.

Stage D task 8.1 (AVX spec `2026-10-05-fi-fleet-health-stage-d`, decisions D1, D5, D10-D13,
D16, D18; group8-notes G8-D1..D8). Contract: `modules/connected_services_ui/docs/population-api.md`.

Routes, all under ``/api/v1/fleet-intelligence/population/``:

  GET  patterns, patterns/{patternId}, signals, health-rollup, threads,
       campaigns/software              -> the hourly S3 caches (refresh-population-cache)
  GET  threads/{threadId}              -> DynamoDB adp-{stage}-digital-thread (us-east-1)
  GET  investigations/{investigationId} -> AVX investigations table + the quality.investigation
                                          Finding (by_finding_key), with this Lambda's role
  POST patterns/{patternId}/investigations, investigations/{id}/decision,
       investigations/{id}/decline, threads/{threadId}/issue
                                        -> AVX, with the caller's own ID token

Two rules hold everywhere (G8-D2, G8-D4):
  * reads use this Lambda's role behind the maker check here; writes forward the caller's
    token so AVX checks `product-engineer` and records the sub from the verified token;
  * every response is built field by field from an allowlist. Nothing is copied from a
    source row wholesale, so a fleet id, driver, owner, position, trip, fleet cost or
    dealer that reaches a source never reaches the maker.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from typing import Any, Callable

try:  # repo-root import (tests); flat import inside the Lambda asset
    from services.fleet_intelligence import _auth, adp_rollup, lifecycle_cache
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import _auth  # type: ignore
    import adp_rollup  # type: ignore
    import lifecycle_cache  # type: ignore

_LOG = logging.getLogger(__name__)

PREFIX = "/api/v1/fleet-intelligence/population/"
FORBIDDEN_MSG = "Not authorized for the requested population scope"

# AVX's population Findings (AVX agents/fi_quality/write.py, issue.py; contract §§ 2-3).
POPULATION_ID = "meridian-motors"
QUALITY_AGENT = "agent-fi-quality"
INVESTIGATION_KIND = "quality.investigation"
ISSUE_KIND = "quality.issue"
FINDING_KEY_INDEX = "by_finding_key"
ISSUE_ACTION_KINDS = frozenset({"issue_recall", "issue_software_campaign"})

# AVX investigations table rules (AVX lambdas/api-avx-investigations/handler.py and
# agents/fi_quality/write.py). Pinned to AVX source by test_maker_avx_pins.py.
INVESTIGATION_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
PATTERN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_\.]{0,254}$")
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_\.]{0,127}$")
LOCK_PREFIX = "lock#"
STALE_RUNNING_AGE_SECONDS = 900 + 60
STALE_QUEUED_AGE_SECONDS = 7200
COMPLETED_LIVE_DAYS = 7
FAILURE_SENTENCE = "The investigation could not finish. Start it again."

# S3 cache objects (relative to ATHENA_OUTPUT_LOC), shape {"computedAt", "data": [...]}.
CACHE_KEYS = {
    "patterns": "_cache/fault-patterns-v1.json",
    "signals": "_cache/quality-signals-v1.json",
    "health_rollup": "_cache/health-rollup-v1.json",
    "threads": "_cache/digital-thread-list-v1.json",
    "campaigns": "_cache/software-campaigns-v1.json",
}
MAX_AGE_SECONDS = 26 * 3600
_MAX_FUTURE_SKEW_SECONDS = 5 * 60

# Keys that never appear in a maker response, by name or inside a string (contract § 8).
FORBIDDEN_TOKENS = frozenset({
    "fleet_id", "fleetId", "fleetName", "driver_id", "driverId", "driverName",
    "owner_id", "ownerId", "ownerName", "customer_id", "customerId",
    "lat", "lng", "latitude", "longitude", "trip_id", "tripId",
    "dealer_id", "dealerId", "rooftop_id", "rooftopId",
    "cost_usd", "totalCost", "dailyCost", "decidedBySub", "requested_by", "requestedBy",
})
_FORBIDDEN_TOKEN_RE = re.compile(
    r"\b(" + "|".join(re.escape(t) for t in sorted(FORBIDDEN_TOKENS, key=len, reverse=True)) + r")\b"
)
# A decimal coordinate pair, and the CMS fleet-id shapes seen in staging.
_COORD_PAIR_RE = re.compile(r"-?\d{1,3}\.\d{3,}\s*,\s*-?\d{1,3}\.\d{3,}")
_FLEET_ID_RE = re.compile(r"\b(?:flt-[A-Za-z0-9-]+|FLEET-[A-Z0-9-]+|demo-[a-z]+-[a-z-]+)\b")

AVX_TIMEOUT_SECONDS = 10
MAX_AVX_RESPONSE_BYTES = 256 * 1024
MAX_NOTES = 1000
MAX_DECLINE_REASON = 500
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

# § 10a failure reason vocabulary — copied from main_api.fi_action_queue.FAILURE_REASON_RE
# and pinned equal by test_maker_avx_pins.test_failure_reason_re_matches_main_api.
_TARGETS_CAP = r"(?:DMS|CMS|ADP|The retail system|The vehicle|The owner's app)"
_TARGETS_LOW = r"(?:DMS|CMS|ADP|the retail system|the vehicle|the owner's app)"
_ATTEMPTS = r"(?:1 attempt|(?:[2-9]|[1-9][0-9]+) attempts)"
FAILURE_REASON_RE = re.compile(
    r"^(?:Blocked: exempting a safety recall needs a fleet operator\."
    r"|Blocked: grounding a vehicle needs a fleet operator\."
    r"|Blocked: sending a warranty claim needs a fleet operator\."
    r"|Blocked: completing a recall needs a (?:fleet operator|service record)\."
    r"|Blocked: the service record could not be (?:checked|found)\."
    r"|Blocked: the service record is for a different vehicle\."
    r"|Blocked: the service record is not complete \(status "
    r"(?:Draft|InProgress|AwaitingParts|Ready|Delivered|Closed|Invoiced|unknown)\)\."
    r"|Blocked: engineering decisions need a product engineer\."
    r"|AVX could not complete this action\."
    r"|CMS cannot carry out this action yet\."
    r"|" + _TARGETS_CAP + r" refused the request(?: \(HTTP [1-5][0-9]{2}\))?\."
    r"|" + _TARGETS_CAP + r" was unavailable \(HTTP [1-5][0-9]{2}\) after " + _ATTEMPTS + r"\."
    r"|" + _TARGETS_CAP + r" did not respond after " + _ATTEMPTS + r"\."
    r"|AVX ran out of time before it could contact " + _TARGETS_LOW + r"\."
    r"|" + _TARGETS_CAP + r" did not accept the request \(HTTP [1-5][0-9]{2}\)\."
    r"|AVX could not complete the request to " + _TARGETS_LOW + r"\.)$"
)


# --------------------------------------------------------------------------- #
# Responses
# --------------------------------------------------------------------------- #
_HEADERS = {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"}


def _plain(obj: Any) -> Any:
    """DynamoDB Decimals to int/float, recursively."""
    if isinstance(obj, list):
        return [_plain(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    return obj


def _resp(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {"statusCode": status, "headers": _HEADERS, "body": json.dumps(_plain(body))}


def _err(status: int, message: str) -> dict[str, Any]:
    return _resp(status, {"error": message})


def _unavailable(reason: str, last_computed_at: str | None, **extra: Any) -> dict[str, Any]:
    return _resp(200, {"data": None, "unavailableReason": reason,
                       "lastComputedAt": last_computed_at, **extra})


# --------------------------------------------------------------------------- #
# Typed field readers: anything of the wrong type reads as absent (None).
# --------------------------------------------------------------------------- #
def _s(v: Any) -> str | None:
    return v if isinstance(v, str) and v.strip() else None


def _n(v: Any) -> int | float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        v = _plain(v)
    return v if isinstance(v, (int, float)) else None


def _i(v: Any) -> int | None:
    v = _n(v)
    return v if isinstance(v, int) else (int(v) if isinstance(v, float) and v.is_integer() else None)


def _b(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


def _str_list(v: Any) -> list[str] | None:
    if not isinstance(v, list):
        return None
    return [x for x in v if isinstance(x, str) and x.strip()]


def safe_text(value: Any, max_len: int) -> str | None:
    """Free text for the maker, or None when it names anything the maker may not see."""
    if not isinstance(value, str) or not value.strip():
        return None
    if _FORBIDDEN_TOKEN_RE.search(value) or _COORD_PAIR_RE.search(value) or _FLEET_ID_RE.search(value):
        return None
    return value[:max_len]


def _code(v: Any) -> str | None:
    """An identifier-like value (code family, cohort value, id): no free text."""
    s = _s(v)
    if s is None or len(s) > 128 or _FORBIDDEN_TOKEN_RE.search(s) or _FLEET_ID_RE.search(s):
        return None
    return s


COHORT_DIMENSIONS = frozenset({
    "model", "model_year", "assembly_plant", "build_window_2m", "build_window_3m",
    "build_window_4m", "supplier_lot", "software_version", "fleet_type",
})
ROLLUP_DIMENSIONS = ("model", "model_year", "assembly_plant", "fleet_type")
TRENDS = frozenset({"rising", "stable", "falling"})
SEVERITIES = ("p0", "attention", "soon", "routine")
HEALTH_KINDS = frozenset({"battery", "brakes", "tires", "diagnostics"})
THREAD_STATUSES = frozenset({"decided", "issued", "closed"})
CAMPAIGN_STATUSES = frozenset({"generated", "draft", "approved"})
# A thread version's campaign_status as ADP's thread writer writes it (digital_thread_writer
# handler.py): "draft" on a decision with a draft, "issued" on an issued recall, "approved" on
# an issued software campaign (that path also marks the OTA row approved), or null.
THREAD_CAMPAIGN_STATUSES = frozenset({"draft", "issued", "approved"})


def _dimension(v: Any) -> str | None:
    return v if v in COHORT_DIMENSIONS else None


# --------------------------------------------------------------------------- #
# S3 caches (written by population_refresh, read here)
# --------------------------------------------------------------------------- #
def cache_location(name: str) -> tuple[str, str] | None:
    loc = os.environ.get("ATHENA_OUTPUT_LOC", "")
    if not loc.startswith("s3://"):
        return None
    bucket, _, prefix = loc[len("s3://"):].partition("/")
    if not bucket:
        return None
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, prefix + CACHE_KEYS[name]


def _parse_time(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def load_cache(name: str, *, s3_client: Any = None) -> tuple[dict | None, str | None, str | None]:
    """Return ``(payload, computedAt, reason)``.

    ``payload`` is the cache object with a validated ``data`` list of objects, or None when
    unavailable, with ``reason`` one of ``not_computed``, ``stale``, ``unreadable``.
    Never raises: an unreadable source is "unavailable", never an empty list (G8-D5).
    """
    loc = cache_location(name)
    if loc is None:
        return None, None, "not_computed"
    bucket, key = loc
    try:
        client = s3_client if s3_client is not None else lifecycle_cache._client(None)
        payload = json.loads(client.get_object(Bucket=bucket, Key=key)["Body"].read())
    except Exception as exc:  # noqa: BLE001 - absent or unreadable object
        _LOG.info("maker cache %s unavailable: %s", name, type(exc).__name__)
        return None, None, "not_computed"
    if not isinstance(payload, dict):
        return None, None, "unreadable"
    computed = _parse_time(payload.get("computedAt"))
    if computed is None:
        return None, None, "unreadable"
    computed_at = payload["computedAt"]
    age = (adp_rollup.utcnow() - computed).total_seconds()
    if age >= MAX_AGE_SECONDS or age < -_MAX_FUTURE_SKEW_SECONDS:
        return None, computed_at, "stale"
    data = payload.get("data")
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        return None, computed_at, "unreadable"
    return payload, computed_at, None


# --------------------------------------------------------------------------- #
# Allowlist projections. Each builds a new dict from named fields only.
# --------------------------------------------------------------------------- #
def project_candidate(c: dict) -> dict:
    return {
        "cohortDimension": _dimension(c.get("cohortDimension")),
        "cohortValue": _code(c.get("cohortValue")),
        "candidateRank": _i(c.get("candidateRank")),
        "patternGroupId": _code(c.get("patternGroupId")),
        "vehiclesAffected": _i(c.get("vehiclesAffected")),
        "vehiclesInService": _i(c.get("vehiclesInService")),
        "rate": _n(c.get("rate")),
        "rateRest": _n(c.get("rateRest")),
        "rateRatio": _n(c.get("rateRatio")),
        "pValue": _n(c.get("pValue")),
        "trend": c.get("trend") if c.get("trend") in TRENDS else None,
    }


def project_vin_sample(v: dict) -> dict:
    return {
        "vin": _code(v.get("vin")),
        "model": _code(v.get("model")),
        "modelYear": _i(v.get("modelYear")),
        "assemblyPlant": _code(v.get("assemblyPlant")),
        "buildMonth": _code(v.get("buildMonth")),
        "componentLot": _code(v.get("componentLot")),
    }


def _candidates(row: dict) -> list[dict]:
    raw = row.get("candidates")
    cands = [project_candidate(c) for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []
    return sorted(cands, key=lambda c: (c["candidateRank"] is None, c["candidateRank"] or 0))


def _top(cands: list[dict]) -> dict | None:
    return next((c for c in cands if c["candidateRank"] == 1), cands[0] if cands else None)


def project_pattern_item(row: dict) -> dict:
    cands = _candidates(row)
    top = _top(cands) or {}
    return {
        "patternId": _code(row.get("patternId")),
        "codeFamily": _code(row.get("codeFamily")),
        "topCause": {k: top.get(k) for k in
                     ("cohortDimension", "cohortValue", "candidateRank", "rateRatio", "pValue")} if top else None,
        "candidateCount": len(cands),
        "vehiclesAffected": top.get("vehiclesAffected"),
        "vehiclesInService": top.get("vehiclesInService"),
        "rate": top.get("rate"),
        "firstDetectedMonth": _code(row.get("firstDetectedMonth")),
        "trend": top.get("trend"),
        "method": _code(row.get("method")),
        "computedAt": _code(row.get("computedAt")),
        "parametersVersion": _code(row.get("parametersVersion")),
    }


def project_pattern_detail(row: dict) -> dict:
    samples = row.get("affectedVinsSample")
    out = project_pattern_item(row)
    out["candidates"] = _candidates(row)
    out["affectedVinsSample"] = (
        [project_vin_sample(v) for v in samples if isinstance(v, dict)][:50]
        if isinstance(samples, list) else []
    )
    return out


def project_signal(row: dict) -> dict:
    return {
        "codeFamily": _code(row.get("codeFamily")),
        "cohortDimension": _dimension(row.get("cohortDimension")),
        "cohortValue": _code(row.get("cohortValue")),
        "rate30d": _n(row.get("rate30d")),
        "rate90d": _n(row.get("rate90d")),
        "riseRatio": _n(row.get("riseRatio")),
        "events30d": _i(row.get("events30d")),
        "vehiclesAffected30d": _i(row.get("vehiclesAffected30d")),
        "firstSignalDate": _code(row.get("firstSignalDate")),
        "parametersVersion": _code(row.get("parametersVersion")),
    }


def project_rollup_row(row: dict) -> dict:
    """{cohortValue, kindCounts: {kind: {severity: count}}}: counts only."""
    counts: dict[str, dict[str, int]] = {}
    raw = row.get("kindCounts")
    if isinstance(raw, dict):
        for kind, by_sev in raw.items():
            if kind in HEALTH_KINDS and isinstance(by_sev, dict):
                sev_counts = {s: _i(by_sev.get(s)) for s in SEVERITIES if _i(by_sev.get(s)) is not None}
                counts[kind] = sev_counts
    return {"cohortValue": _code(row.get("cohortValue")), "kindCounts": counts}


THREAD_LIST_FIELDS: dict[str, Callable[[Any], Any]] = {
    "threadId": _code, "version": _i, "codeFamily": _code,
    "causeDimension": _dimension, "causeValue": _code, "detectionMethod": _code,
    "rateRatio": _n, "pValue": _n, "optionId": _code, "optionRemedyType": _code,
    "decidedAt": _code, "affectedVinsCount": _i, "affectedVinsSha256": _code,
    "affectedVinsS3Key": _s, "softwareCampaignId": _code, "recallCampaignId": _code,
}


def project_thread_item(row: dict) -> dict:
    out = {k: fn(row.get(k)) for k, fn in THREAD_LIST_FIELDS.items()}
    out["status"] = row.get("status") if row.get("status") in THREAD_STATUSES else None
    out["decisionOutcome"] = row.get("decisionOutcome") if row.get("decisionOutcome") in ("approved", "overridden") else None
    out["campaignType"] = row.get("campaignType") if row.get("campaignType") in ("software_update", "hardware_recall") else None
    out["campaignStatus"] = row.get("campaignStatus") if row.get("campaignStatus") in THREAD_CAMPAIGN_STATUSES else None
    out["decidedByKind"] = "engineer" if row.get("decidedByKind") == "engineer" else None
    out["notes"] = safe_text(row.get("notes"), MAX_NOTES)
    return out


def project_campaign(row: dict) -> dict:
    return {
        "campaignId": _code(row.get("campaignId")),
        "campaignName": safe_text(row.get("campaignName"), 200),
        "status": row.get("status") if row.get("status") in CAMPAIGN_STATUSES else None,
        "releaseVersion": _code(row.get("releaseVersion")),
        "targetModels": _str_list(row.get("targetModels")),
        "targetModelYearMin": _i(row.get("targetModelYearMin")),
        "targetModelYearMax": _i(row.get("targetModelYearMax")),
        "targetPlants": _str_list(row.get("targetPlants")),
        "targetComponentLots": _str_list(row.get("targetComponentLots")),
        "targetBuildFrom": _code(row.get("targetBuildFrom")),
        "targetBuildTo": _code(row.get("targetBuildTo")),
        "targetSoftwareVersions": _str_list(row.get("targetSoftwareVersions")),
        "overTheAir": _b(row.get("overTheAir")),
        "leadTimeWeeks": _i(row.get("leadTimeWeeks")),
        "affectedVinsCount": _i(row.get("affectedVinsCount")),
        "threadId": _code(row.get("threadId")),
        "issuedAt": _code(row.get("issuedAt")),
        "createdAt": _code(row.get("createdAt")),
    }



# --------------------------------------------------------------------------- #
# Cache-backed read routes
# --------------------------------------------------------------------------- #
class BadRequest(ValueError):
    pass


_CODE_FAMILY_RE = re.compile(r"^[A-Z0-9]{1,8}$")
_YEAR_RE = re.compile(r"^\d{4}$")
_SHORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 \-_./:]{0,63}$")


def _q(qs: dict[str, str], name: str, pattern: re.Pattern[str], allowed: frozenset | None = None) -> str | None:
    raw = qs.get(name)
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not pattern.match(raw) or (allowed is not None and raw not in allowed):
        raise BadRequest(f"Invalid {name}")
    return raw


def _page(items: list[dict], qs: dict[str, str], computed_at: str, *, default: int, maximum: int) -> tuple[list[dict], str | None]:
    raw_limit = qs.get("limit")
    if raw_limit in (None, ""):
        limit = default
    elif isinstance(raw_limit, str) and raw_limit.isdigit() and 1 <= int(raw_limit) <= maximum:
        limit = int(raw_limit)
    else:
        raise BadRequest("Invalid limit")
    offset = 0
    token = qs.get("pageToken")
    if token:
        try:
            decoded = json.loads(_b64d(token))
            offset = decoded["o"]
            if not isinstance(offset, int) or offset < 0 or decoded.get("c") != computed_at:
                raise ValueError
        except Exception:  # noqa: BLE001
            raise BadRequest("Invalid pageToken") from None
    chunk = items[offset:offset + limit]
    nxt = offset + limit
    return chunk, (_b64e(json.dumps({"o": nxt, "c": computed_at})) if nxt < len(items) else None)


def _b64e(s: str) -> str:
    import base64  # noqa: PLC0415
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _b64d(s: str) -> str:
    import base64  # noqa: PLC0415
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def _cache_or_unavailable(name: str, **extra: Any) -> tuple[dict | None, str | None, dict | None]:
    payload, computed_at, reason = load_cache(name)
    if payload is None:
        return None, computed_at, _unavailable(reason or "not_computed", computed_at, **extra)
    return payload, computed_at, None


def _facet(row: dict, key: str) -> list:
    facets = row.get("facets") if isinstance(row.get("facets"), dict) else {}
    vals = facets.get(key)
    return vals if isinstance(vals, list) else []


def handle_patterns(qs: dict[str, str]) -> dict[str, Any]:
    code_family = _q(qs, "codeFamily", _CODE_FAMILY_RE)
    model = _q(qs, "model", _SHORT_RE)
    year = _q(qs, "modelYear", _YEAR_RE)
    plant = _q(qs, "plant", _SHORT_RE)
    supplier = _q(qs, "supplierId", _SHORT_RE)
    trend = _q(qs, "trend", _SHORT_RE, frozenset(TRENDS))
    payload, computed_at, unavailable = _cache_or_unavailable("patterns")
    if unavailable:
        return unavailable
    # Compute list-level facets from ALL rows before filtering (area-c requirement).
    all_models: set[str] = set()
    all_years: set[int] = set()
    all_plants: set[str] = set()
    all_suppliers: set[str] = set()
    for row in payload["data"]:
        f = row.get("facets") if isinstance(row.get("facets"), dict) else {}
        for m in (f.get("models") or []):
            v = _code(m)
            if v:
                all_models.add(v)
        for y in (f.get("modelYears") or []):
            v = _i(y)
            if v is not None:
                all_years.add(v)
        for p in (f.get("plants") or []):
            v = _code(p)
            if v:
                all_plants.add(v)
        for s in (f.get("supplierIds") or []):
            v = _code(s)
            if v:
                all_suppliers.add(v)
    facets = {
        "models": sorted(all_models),
        "modelYears": sorted(all_years),
        "plants": sorted(all_plants),
        "supplierIds": sorted(all_suppliers),
    }
    items = []
    for row in payload["data"]:
        item = project_pattern_item(row)
        if code_family and not (item["codeFamily"] or "").startswith(code_family):
            continue
        if model and model not in _facet(row, "models"):
            continue
        if year and int(year) not in _facet(row, "modelYears"):
            continue
        if plant and plant not in _facet(row, "plants"):
            continue
        if supplier and supplier not in _facet(row, "supplierIds"):
            continue
        if trend and item["trend"] != trend:
            continue
        items.append(item)
    items.sort(key=lambda i: (-((i["topCause"] or {}).get("rateRatio") or 0), i["patternId"] or ""))
    page, nxt = _page(items, qs, computed_at, default=50, maximum=200)
    return _resp(200, {"data": page, "nextPageToken": nxt, "computedAt": computed_at,
                       "facets": facets})


def handle_pattern_detail(pattern_id: str, investigation_lookup: Callable[[str], dict]) -> dict[str, Any]:
    if not PATTERN_ID_RE.match(pattern_id or ""):
        return _err(400, "Invalid patternId")
    payload, computed_at, unavailable = _cache_or_unavailable("patterns")
    if unavailable:
        return unavailable
    row = next((r for r in payload["data"] if r.get("patternId") == pattern_id), None)
    if row is None:
        return _err(404, "Pattern not found")
    body = project_pattern_detail(row)
    body.update(investigation_lookup(pattern_id))
    return _resp(200, body)


def handle_signals(qs: dict[str, str]) -> dict[str, Any]:
    code_family = _q(qs, "codeFamily", _CODE_FAMILY_RE)
    dim = _q(qs, "cohortDimension", _SHORT_RE, frozenset(COHORT_DIMENSIONS))
    payload, computed_at, unavailable = _cache_or_unavailable("signals")
    if unavailable:
        return unavailable
    items = [project_signal(r) for r in payload["data"]]
    items = [i for i in items
             if (not code_family or (i["codeFamily"] or "").startswith(code_family))
             and (not dim or i["cohortDimension"] == dim)]
    items.sort(key=lambda i: (-(i["riseRatio"] or 0), i["codeFamily"] or "", i["cohortValue"] or ""))
    page, nxt = _page(items, qs, computed_at, default=100, maximum=500)
    return _resp(200, {"data": page, "nextPageToken": nxt, "computedAt": computed_at})


def handle_health_rollup(qs: dict[str, str]) -> dict[str, Any]:
    dim = _q(qs, "cohortDimension", _SHORT_RE, frozenset(ROLLUP_DIMENSIONS)) or "model"
    payload, computed_at, unavailable = _cache_or_unavailable("health_rollup", cohortDimension=dim)
    if unavailable:
        return unavailable
    rows = [project_rollup_row(r) for r in payload["data"] if r.get("cohortDimension") == dim]
    rows.sort(key=lambda r: r["cohortValue"] or "")
    return _resp(200, {"cohortDimension": dim, "data": rows,
                       "totalManagedVins": _i(payload.get("totalManagedVins")),
                       "computedAt": computed_at})


def handle_threads(qs: dict[str, str]) -> dict[str, Any]:
    status = _q(qs, "status", _SHORT_RE, frozenset(THREAD_STATUSES))
    code_family = _q(qs, "codeFamily", _CODE_FAMILY_RE)
    payload, computed_at, unavailable = _cache_or_unavailable("threads")
    if unavailable:
        return unavailable
    items = [project_thread_item(r) for r in payload["data"]]
    items = [i for i in items
             if (not status or i["status"] == status)
             and (not code_family or (i["codeFamily"] or "").startswith(code_family))]
    items.sort(key=lambda i: (i["decidedAt"] or "", i["threadId"] or ""), reverse=True)
    page, nxt = _page(items, qs, computed_at, default=25, maximum=100)
    return _resp(200, {"data": page, "nextPageToken": nxt, "computedAt": computed_at})


def handle_campaigns(qs: dict[str, str]) -> dict[str, Any]:
    status = _q(qs, "status", _SHORT_RE, frozenset(CAMPAIGN_STATUSES))
    model = _q(qs, "model", _SHORT_RE)
    year = _q(qs, "modelYear", _YEAR_RE)
    payload, computed_at, unavailable = _cache_or_unavailable("campaigns")
    if unavailable:
        return unavailable
    items = []
    for item in (project_campaign(r) for r in payload["data"]):
        if status and item["status"] != status:
            continue
        if model and item["targetModels"] is not None and model not in item["targetModels"]:
            continue
        if year and not ((item["targetModelYearMin"] or 0) <= int(year) <= (item["targetModelYearMax"] or 9999)):
            continue
        items.append(item)
    items.sort(key=lambda i: (i["createdAt"] or "", i["campaignId"] or ""), reverse=True)
    page, nxt = _page(items, qs, computed_at, default=50, maximum=200)
    return _resp(200, {"data": page, "nextPageToken": nxt, "computedAt": computed_at})



# --------------------------------------------------------------------------- #
# DynamoDB reads with this Lambda's role (G8-D2). Seams patched by tests.
# --------------------------------------------------------------------------- #
def _thread_table() -> Any:
    """adp-{stage}-digital-thread, in ADP's region (us-east-1): a cross-region read."""
    import boto3  # noqa: PLC0415 - never at module load
    name = os.environ.get("DIGITAL_THREAD_TABLE_NAME", "")
    if not name:
        raise RuntimeError("DIGITAL_THREAD_TABLE_NAME is not configured")
    return boto3.resource("dynamodb", region_name=os.environ.get("ADP_REGION") or "us-east-1").Table(name)


def _avx_table(env_name: str) -> Any:
    import boto3  # noqa: PLC0415
    name = os.environ.get(env_name, "")
    if not name:
        raise RuntimeError(f"{env_name} is not configured")
    return boto3.resource("dynamodb").Table(name)


def _investigations_table() -> Any:
    return _avx_table("AVX_INVESTIGATIONS_TABLE_NAME")


def _findings_table() -> Any:
    return _avx_table("AVX_FINDINGS_TABLE_NAME")


def _now() -> datetime.datetime:
    return adp_rollup.utcnow()


def compute_finding_key(*, agent_id: str, scope_field: str, scope_value: str,
                        finding_kind: str, subject_key: str | None = None) -> str:
    """Byte-identical copy of AVX `agents/tier2/writer.py` compute_finding_key (pinned by test)."""
    payload: dict[str, str] = {
        "agent_id": agent_id,
        "finding_kind": finding_kind,
        "scope_field": scope_field,
        "scope_value": scope_value,
    }
    if subject_key:
        payload["subject_key"] = subject_key
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def find_population_finding(kind: str, subject_key: str) -> dict | None:
    """The newest population Finding of ``kind`` for ``subject_key``, or None.

    Read through `by_finding_key` (the key is deterministic). A row counts only when its scope
    is exactly ``{population_id: meridian-motors}``, its agent is the quality agent and its
    kind is ``kind``, so no fleet Finding can ever come back through this path.
    """
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415
    fk = compute_finding_key(agent_id=QUALITY_AGENT, scope_field="population_id",
                             scope_value=POPULATION_ID, finding_kind=kind, subject_key=subject_key)
    table = _findings_table()
    kwargs: dict[str, Any] = {"IndexName": FINDING_KEY_INDEX, "KeyConditionExpression": Key("finding_key").eq(fk)}
    found: list[dict] = []
    for _ in range(10):
        resp = table.query(**kwargs)
        for item in resp.get("Items", []):
            if (isinstance(item, dict) and item.get("finding_key") == fk
                    and item.get("scope") == {"population_id": POPULATION_ID}
                    and item.get("agent_id") == QUALITY_AGENT
                    and item.get("finding_kind") == kind):
                found.append(item)
        if not resp.get("LastEvaluatedKey"):
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    else:
        raise RuntimeError("finding_key read exceeded its page cap")
    found.sort(key=lambda f: str(f.get("computed_at") or ""))
    return found[-1] if found else None


def _age_seconds(ts: Any) -> float | None:
    parsed = _parse_time(ts) if isinstance(ts, str) else None
    return None if parsed is None else (_now() - parsed).total_seconds()


def effective_status(row: dict) -> str | None:
    """AVX's status with its staleness rule: a queued or running row past its limit is failed."""
    status = row.get("status")
    if status == "running":
        age = _age_seconds(row.get("started_at") or row.get("requested_at"))
        return "failed" if age is not None and age >= STALE_RUNNING_AGE_SECONDS else status
    if status == "queued":
        age = _age_seconds(row.get("queued_at") or row.get("requested_at"))
        return "failed" if age is not None and age >= STALE_QUEUED_AGE_SECONDS else status
    return status if status in ("completed", "failed") else None


def _evidence(finding: dict, kind: str) -> Any:
    """The ``value`` of the Finding's evidence entry of ``kind`` (a dict or a list), or None."""
    for entry in finding.get("evidence") or []:
        if isinstance(entry, dict) and entry.get("kind") == kind:
            return entry.get("value")
    return None


def _dict_ev(finding: dict, kind: str) -> dict:
    value = _evidence(finding, kind)
    return value if isinstance(value, dict) else {}


def _list_ev(finding: dict, kind: str) -> list:
    value = _evidence(finding, kind)
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _vin_list(raw: Any) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    sample = raw.get("sample") if isinstance(raw.get("sample"), list) else []
    return {
        "count": _i(raw.get("count")),
        "sample": [project_vin_sample({
            "vin": v.get("vin"), "model": v.get("model"),
            # AVX stores model_year as a VARCHAR string from CAST; accept "2024" → 2024.
            "modelYear": (_i(int(v["model_year"])) if isinstance(v.get("model_year"), str)
                          and re.fullmatch(r"\d{4}", v["model_year"])
                          else _i(v.get("model_year"))),
            "assemblyPlant": v.get("plant"),
            # AVX stores manufacture_date as "YYYY-MM-DD"; cut to "YYYY-MM".
            "buildMonth": (v["build_month"][:7] if isinstance(v.get("build_month"), str)
                           and len(v["build_month"]) >= 7 else _code(v.get("build_month"))),
            "componentLot": v.get("component_lot"),
        }) for v in sample if isinstance(v, dict)][:50],
    }


_NOT_ASKED_REASONS = frozenset({
    "disabled", "daily_limit", "service_error", "none_online", "step_failed",
})
_MAX_SENTENCE_LEN = 400
_MAX_CODES_PER_CAR = 50
_MAX_SIGNALS = 20
#: Words in a freeze-frame signal name (the car chose it) that could carry a position (PRD Must 7:
#: VIN, read time, codes, freeze frames, versions only). Matched per word of the camelCase or
#: snake_case name, so ``vehicleLat``/``GPS_Longitude`` drop while the simulator's
#: ``throttlePosition`` stays (test_simulator_signals_all_survive).
_LOCATION_WORDS = frozenset({
    "lat", "lng", "lon", "latitude", "longitude", "gps", "geo", "geolocation", "location",
    "address", "coord", "coords", "coordinate", "coordinates",
})
_NAME_WORD_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
#: The simulator's freeze-frame signal names (services/simulation/uds_freeze_frame_fixtures.py
#: _ALL_SIGNALS; parity pinned by test_freeze_frame_signal_allowlist_matches_simulator).
#: They always pass; every other name is also checked as a lowercase substring (security review
#: g2 c1 W1: joined lowercase names such as ``gpslatitude`` or ``driverposition`` are one "word").
_FREEZE_FRAME_SIGNALS = frozenset({
    # chassis / wheel-speed (all powertrains)
    "vehicleSpeed", "wheelSpeedFrontLeft", "wheelSpeedFrontRight",
    "wheelSpeedRearLeft", "wheelSpeedRearRight", "brakePressure",
    # combustion / hybrid
    "engineRpm", "coolantTemp", "engineLoad", "throttlePosition", "fuelTrim",
    # EV
    "motorSpeed", "hvBatteryVoltage", "stateOfCharge", "lvBatteryVoltage",
})
_PRIVATE_NAME_SUBSTR_RE = re.compile(
    r"lat|lng|lon|gps|geo|coord|addr|pos|location|driver|trip|street|zip|phone", re.IGNORECASE)


def _is_location_name(name: str) -> bool:
    """True if a signal name could carry a position, driver or trip value (PRD Must 7)."""
    if name in _FREEZE_FRAME_SIGNALS:
        return False
    if _PRIVATE_NAME_SUBSTR_RE.search(name):
        return True
    return any(w.lower() in _LOCATION_WORDS for w in _NAME_WORD_RE.findall(name))

#: A freeze-frame timestamp string: ISO-8601 date-time only (review g2 c2 W-C).
_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?")


def _project_freeze_frame(ff: Any) -> dict | None:
    """Project a freeze_frame dict as {signal_name: {value, unit, timestamp}} (spec FB2).

    Non-dict freeze_frame → None.  Non-dict signal → skipped.
    Signal names go through _code (rejected → signal dropped); coordinate pairs
    are also rejected as names or units even though _code doesn't cover _COORD_PAIR_RE.
    value: int/float only (bool excluded by _n).
    unit: _code(unit), None if rejected or if the value is a coordinate pair.
    timestamp: int/float (_n) or a whole ISO-8601 string (_ISO_TS_RE.fullmatch), else None.
    At most 20 signals.
    """
    if not isinstance(ff, dict):
        return None
    out: dict = {}
    for name, sig in ff.items():
        if len(out) >= _MAX_SIGNALS:
            break
        name_key = _code(name)
        if (name_key is None or _COORD_PAIR_RE.search(name_key)
                or _is_location_name(name_key)):
            continue
        if not isinstance(sig, dict):
            continue
        value = _n(sig.get("value"))
        unit = _code(sig.get("unit"))
        if unit is not None and _COORD_PAIR_RE.search(unit):
            unit = None
        ts_raw = sig.get("timestamp")
        ts: int | float | str | None = _n(ts_raw)
        if ts is None:
            ts = ts_raw if isinstance(ts_raw, str) and _ISO_TS_RE.fullmatch(ts_raw) else None
        out[name_key] = {"value": value, "unit": unit, "timestamp": ts}
    return out


def _project_vehicle_reads(ev: Any) -> dict | None:
    """Allowlisted projection of quality.vehicle_reads evidence (spec D6/D8).

    Returns None when the evidence entry is absent.  At most 15 cars.
    Fields are projected one by one with the module's helpers; no unknown
    field from the evidence reaches the response.
    """
    if not isinstance(ev, dict):
        return None

    # cars — at most 15 (spec D3 hard ceiling)
    raw_cars = ev.get("cars")
    cars: list[dict] = []
    if isinstance(raw_cars, list):
        for car in raw_cars[:15]:
            if not isinstance(car, dict):
                continue
            # codes
            raw_codes = car.get("codes")
            codes: list[dict] = []
            if isinstance(raw_codes, list):
                for c in raw_codes:
                    if len(codes) >= _MAX_CODES_PER_CAR:
                        break
                    if not isinstance(c, dict):
                        continue
                    ff = c.get("freeze_frame")
                    codes.append({
                        "code": _code(c.get("code")),
                        "status": _code(c.get("status")),
                        "ecu": _code(c.get("ecu")),
                        "freezeFrame": _project_freeze_frame(ff),
                    })
            # identity: {<ecu_name>: {sw, hw, expected_sw, expected_hw}}
            raw_identity = car.get("identity")
            identity: dict[str, dict] = {}
            if isinstance(raw_identity, dict):
                for ecu_key, ecu_data in raw_identity.items():
                    k = _code(ecu_key)
                    if k is None or not isinstance(ecu_data, dict):
                        continue
                    identity[k] = {
                        "sw": _code(ecu_data.get("sw")),
                        "hw": _code(ecu_data.get("hw")),
                        "expectedSw": _code(ecu_data.get("expected_sw")),
                        "expectedHw": _code(ecu_data.get("expected_hw")),
                    }
            cars.append({
                "vin": _code(car.get("vin")),          # _code: same VIN check used by _vin_list
                "role": _code(car.get("role")),
                "answered": _b(car.get("answered")),
                "answerStatus": _code(car.get("answer_status")),
                "readAt": _code(car.get("read_at")),
                "codes": codes,
                "identity": identity,
            })

    # summary counts
    raw_summary = ev.get("summary")
    summary: dict | None = None
    if isinstance(raw_summary, dict):
        summary = {
            "affectedAsked": _i(raw_summary.get("affected_asked")),
            "affectedAnswered": _i(raw_summary.get("affected_answered")),
            "affectedWithCode": _i(raw_summary.get("affected_with_code")),
            "controlsAsked": _i(raw_summary.get("controls_asked")),
            "controlsAnswered": _i(raw_summary.get("controls_answered")),
            "controlsWithCode": _i(raw_summary.get("controls_with_code")),
        }

    # wanted / candidates_offline counts
    raw_wanted = ev.get("wanted")
    wanted: dict | None = None
    if isinstance(raw_wanted, dict):
        wanted = {
            "affected": _i(raw_wanted.get("affected")),
            "controls": _i(raw_wanted.get("controls")),
        }

    raw_offline = ev.get("candidates_offline")
    candidates_offline: dict | None = None
    if isinstance(raw_offline, dict):
        candidates_offline = {
            "affected": _i(raw_offline.get("affected")),
            "controls": _i(raw_offline.get("controls")),
        }

    return {
        "askedAt": _code(ev.get("asked_at")),
        "sample": _code(ev.get("sample")),
        "wanted": wanted,
        "candidatesOffline": candidates_offline,
        "cars": cars,
        "summary": summary,
        "codesMatched": _b(ev.get("codes_matched")),
        "sentence": safe_text(ev.get("sentence"), _MAX_SENTENCE_LEN),
        # isinstance first: a list or dict value is unhashable and would raise (a 500).
        "notAskedReason": (
            ev.get("not_asked_reason")
            if isinstance(ev.get("not_asked_reason"), str)
            and ev.get("not_asked_reason") in _NOT_ASKED_REASONS
            else None
        ),
    }


def project_investigation_result(finding: dict) -> dict:
    """The Workbench's view of a quality.investigation Finding (contract § 2.6), field by field."""
    root = _dict_ev(finding, "quality.root_cause")
    mode = _dict_ev(finding, "quality.failure_mode")
    cand_list = _list_ev(finding, "quality.candidates")
    opt_list = _list_ev(finding, "quality.options")
    rec = finding.get("recommended_action") if isinstance(finding.get("recommended_action"), dict) else {}
    params = rec.get("parameters") if isinstance(rec.get("parameters"), dict) else {}
    return {
        "findingId": _code(finding.get("finding_id")),
        "headline": safe_text(finding.get("headline"), 200),
        "severity": finding.get("severity") if finding.get("severity") in SEVERITIES else None,
        "confidence": _code(finding.get("confidence")),
        "computedAt": _code(finding.get("computed_at")),
        "expiresAt": _code(finding.get("expires_at")),
        "diagnosisSource": root.get("diagnosis_source") if root.get("diagnosis_source") in ("model", "rules") else None,
        "rootCause": {
            "candidateId": _code(root.get("candidate_id")),
            "failureModeId": _code(root.get("failure_mode_id")),
            "reasoning": safe_text(root.get("reasoning"), 1200),
            "confidence": _code(root.get("confidence")),
        },
        "failureMode": {
            "failureModeId": _code(mode.get("failure_mode_id")),
            "component": _code(mode.get("component")),
            "mechanism": _code(mode.get("mechanism")),
            "symptomCodes": _str_list(mode.get("symptom_codes")),
        },
        "candidates": [{
            "candidateId": _code(c.get("candidate_id")),
            "cohortDimension": _dimension(c.get("dimension")),
            "cohortValue": _code(c.get("value")),
            "rateRatio": _n(c.get("ratio")),
            "pValue": _n(c.get("p_value")),
            "candidateRank": _i(c.get("rank")),
        } for c in cand_list if isinstance(c, dict)],
        "options": [{
            "remedyOptionId": _code(o.get("remedy_option_id")),
            "remedyType": o.get("remedy_type") if o.get("remedy_type") in (
                "software_update", "hardware_recall", "supplier_containment", "monitor") else None,
            "partsCostPerVehicleUsd": _n(o.get("parts_cost_per_vehicle")),
            "laborHoursPerVehicle": _n(o.get("labor_hours_per_vehicle")),
            "totalVehicles": _i(o.get("total_vehicles")),
            "totalRemedyCostUsd": _n(o.get("total_cost")),
            "leadTimeWeeks": _i(o.get("lead_time_weeks")),
            "overTheAir": _b(o.get("over_the_air")),
            "recommended": o.get("recommended") is True,
            "tradeoffs": safe_text(o.get("tradeoffs"), 600),
        } for o in opt_list if isinstance(o, dict)],
        "affectedVins": _vin_list(_evidence(finding, "quality.affected_vins")),
        "controls": _vin_list(_evidence(finding, "quality.controls")),
        "recommendedOptionId": _code(params.get("option_id")),
        "vehicleReads": _project_vehicle_reads(_evidence(finding, "quality.vehicle_reads")),
    }


def read_investigation(investigation_id: str) -> tuple[dict | None, dict | None]:
    """``(investigation_body, None)`` or ``(None, error_response)``."""
    if not INVESTIGATION_ID_RE.match(investigation_id or ""):
        return None, _err(400, "Invalid investigationId")
    try:
        row = _investigations_table().get_item(Key={"investigation_id": investigation_id}).get("Item")
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("maker: investigation read failed: %s", type(exc).__name__)
        return None, _err(503, "Couldn't load the investigation")
    if not isinstance(row, dict) or row.get("investigation_id") != investigation_id:
        return None, _err(404, "Investigation not found")
    status = effective_status(row)
    body: dict[str, Any] = {
        "investigationId": investigation_id,
        "patternId": _code(row.get("pattern_id")),
        "status": status,
        "requestedAt": _code(row.get("requested_at")),
        "startedAt": _code(row.get("started_at")),
        "completedAt": _code(row.get("completed_at")),
        "findingId": _code(row.get("finding_id")) if status == "completed" else None,
        "failureReason": FAILURE_SENTENCE if status == "failed" else None,
        "result": None,
        "resultLookup": None,
    }
    if status == "completed":
        try:
            finding = find_population_finding(INVESTIGATION_KIND, investigation_id)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("maker: investigation finding read failed: %s", type(exc).__name__)
            finding = None
            body["resultLookup"] = "unavailable"
        else:
            body["resultLookup"] = "ok" if finding else "not_found"
        if finding is not None and (body["findingId"] in (None, finding.get("finding_id"))):
            body["result"] = project_investigation_result(finding)
            body["findingId"] = body["result"]["findingId"]
        elif finding is not None:
            body["resultLookup"] = "not_found"
    return body, None


def live_investigation_for_pattern(pattern_id: str) -> dict:
    """``{investigation, investigationLookup}`` for the pattern detail (AVX's lock row)."""
    try:
        table = _investigations_table()
        lock = table.get_item(Key={"investigation_id": LOCK_PREFIX + pattern_id}).get("Item") or {}
        ref = lock.get("investigation_id_ref") if isinstance(lock, dict) else None
        if not isinstance(ref, str) or not INVESTIGATION_ID_RE.match(ref):
            return {"investigation": None, "investigationLookup": "ok"}
        row = table.get_item(Key={"investigation_id": ref}).get("Item")
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("maker: lock read failed: %s", type(exc).__name__)
        return {"investigation": None, "investigationLookup": "unavailable"}
    if not isinstance(row, dict) or row.get("investigation_id") != ref or row.get("pattern_id") != pattern_id:
        return {"investigation": None, "investigationLookup": "ok"}
    status = effective_status(row)
    live = status in ("queued", "running") or (
        status == "completed" and (_age_seconds(row.get("requested_at")) or 0) < COMPLETED_LIVE_DAYS * 86400)
    if not live:
        return {"investigation": None, "investigationLookup": "ok"}
    return {"investigation": {"investigationId": ref, "status": status,
                              "requestedAt": _code(row.get("requested_at"))},
            "investigationLookup": "ok"}


THREAD_DETAIL_FIELDS: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "investigationFindingId": ("investigation_finding_id", _code),
    "rootCauseCandidateId": ("root_cause_candidate_id", _code),
    "failureModeId": ("failure_mode_id", _code),
    "agentVersion": ("agent_version", _code),
    "partsCostedPerVehicleUsd": ("parts_cost_per_vehicle_usd", _n),
    "laborHoursPerVehicle": ("labor_hours_per_vehicle", _n),
    "leadTimeWeeks": ("lead_time_weeks", _i),
    "overTheAir": ("over_the_air", _b),
    "patternId": ("pattern_id", _code),
}


def _thread_camel(item: dict) -> dict:
    """A DynamoDB thread version's list fields (snake_case, engineering interface § 9) under their API names."""
    return {
        "threadId": item.get("thread_id"), "version": item.get("version"), "status": item.get("status"),
        "codeFamily": item.get("code_family"), "causeDimension": item.get("cause_dimension"),
        "causeValue": item.get("cause_value"), "detectionMethod": item.get("detection_method"),
        "rateRatio": item.get("rate_ratio"), "pValue": item.get("p_value"),
        "optionId": item.get("option_id"), "optionRemedyType": item.get("option_remedy_type"),
        "decisionOutcome": item.get("decision_outcome"), "decidedAt": item.get("decided_at"),
        "affectedVinsCount": item.get("affected_vins_count"),
        "affectedVinsSha256": item.get("affected_vins_sha256"),
        "affectedVinsS3Key": item.get("affected_vins_s3_key"),
        "campaignType": item.get("campaign_type"), "campaignStatus": item.get("campaign_status"),
        "softwareCampaignId": item.get("software_campaign_id"),
        "recallCampaignId": item.get("recall_campaign_id"),
        "decidedByKind": item.get("decided_by_kind"), "notes": item.get("notes"),
    }


def project_thread_record(item: dict) -> dict:
    """A DynamoDB thread version (snake_case, engineering interface § 9) for the maker."""
    out = project_thread_item(_plain(_thread_camel(item)))
    plain = _plain(item)
    for api_name, (src, fn) in THREAD_DETAIL_FIELDS.items():
        out[api_name] = fn(plain.get(src))
    refs = plain.get("evidence_refs")
    out["evidenceRefs"] = [r for r in refs if isinstance(r, str) and _code(r)] if isinstance(refs, list) else []
    out["diagnosisSource"] = plain.get("diagnosis_source") if plain.get("diagnosis_source") in ("model", "rules") else None
    return out


#: A history step: who acted (role only) and when, and the campaign's state at that version.
#: Every value comes through ``project_thread_item``'s allowlists.
THREAD_STEP_FIELDS = ("version", "status", "campaignType", "campaignStatus", "decidedAt", "decidedByKind")
#: The decision's own fields, from the version that recorded it.
THREAD_DECISION_FIELDS = ("version", "decidedAt", "decidedByKind")
#: Steps the detail lists: the latest ones, up to the version shown.
MAX_THREAD_HISTORY = 20
#: Query pages read for a thread's versions (a version item is a few KB; one page holds hundreds).
#: A thread with more is answered 503, as a failed read: oldest first, the pages left unread
#: would be the newest versions, so a partial history could miss the decision.
MAX_THREAD_VERSION_PAGES = 5
#: The attributes a history step and the decision read (nothing else, e.g. no decided_by_sub,
#: reaches the Lambda from the history query). All aliased: `status` is a reserved word.
THREAD_HISTORY_ATTRIBUTES = ("thread_id", "version", "status", "campaign_type", "campaign_status",
                             "decided_at", "decided_by_kind", "software_campaign_id", "recall_campaign_id")


class ThreadHistoryTooLong(Exception):
    """The thread's versions span more than ``MAX_THREAD_VERSION_PAGES`` query pages."""


def _thread_versions(table: Any, thread_id: str) -> list[dict]:
    """Every version item of *thread_id*, oldest first: all query pages, or ``ThreadHistoryTooLong``."""
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415
    # "#h": boto3 names the key condition's own placeholders "#n0", "#n1", ... and merges them in.
    names = {f"#h{i}": attr for i, attr in enumerate(THREAD_HISTORY_ATTRIBUTES)}
    kwargs: dict[str, Any] = {"KeyConditionExpression": Key("thread_id").eq(thread_id),
                              "ScanIndexForward": True,
                              "ProjectionExpression": ", ".join(names),
                              "ExpressionAttributeNames": names}
    items: list[dict] = []
    for _ in range(MAX_THREAD_VERSION_PAGES):
        page = table.query(**kwargs)
        items.extend(i for i in (page.get("Items") or []) if isinstance(i, dict))
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            return items
        kwargs["ExclusiveStartKey"] = last_key
    raise ThreadHistoryTooLong(thread_id)


def _deciding_version(item: dict, by_version: dict[int, dict]) -> dict | None:
    """The version that recorded *item*'s decision, or None.

    A decided version is its own decision. An issued version carries the issue time and the
    issuer in ``decided_at`` / ``decided_by_*`` (ADP ``_handle_issue_*``), so its decision is the
    earlier decided version naming the same campaign (ADP ``_deciding_version``).
    """
    if item.get("status") == "decided":
        return item
    shown = _i(_plain(item.get("version")))
    if item.get("status") != "issued" or shown is None:
        return None
    for field in ("software_campaign_id", "recall_campaign_id"):
        campaign_id = item.get(field)
        if isinstance(campaign_id, str) and campaign_id:
            return next((v for n, v in sorted(by_version.items())
                         if n < shown and v.get("status") == "decided" and v.get(field) == campaign_id), None)
    return None


def project_thread_detail(item: dict, versions: list[dict]) -> dict:
    """The thread version *item* with its ``decision`` and ``history`` (issue 2026-11-12-cs-digital-thread-approval).

    ``history``: one step per version up to *item*'s, oldest first, so an issued campaign shows
    the decision and the approval as two steps. ``decision``: the deciding version's time and
    role, which an issued version's own ``decidedAt`` (the approval time) is not.
    """
    out = project_thread_record(item)
    shown = _i(_plain(item.get("version")))
    by_version: dict[int, dict] = {}
    for v in versions:
        n = _i(_plain(v.get("version")))
        if n is not None and v.get("thread_id") == item.get("thread_id"):
            by_version[n] = v
    if shown is not None:
        by_version[shown] = item  # the version read for the page, even if the history read missed it

    def step(v: dict, fields: tuple[str, ...]) -> dict:
        projected = project_thread_item(_plain(_thread_camel(v)))
        return {k: projected[k] for k in fields}

    deciding = _deciding_version(item, by_version)
    out["decision"] = step(deciding, THREAD_DECISION_FIELDS) if deciding is not None else None
    upto = [by_version[n] for n in sorted(by_version) if shown is not None and n <= shown]
    out["history"] = [step(v, THREAD_STEP_FIELDS) for v in upto[-MAX_THREAD_HISTORY:]]
    return out


def handle_thread_detail(thread_id: str, qs: dict[str, str]) -> dict[str, Any]:
    if not THREAD_ID_RE.match(thread_id or ""):
        return _err(400, "Invalid threadId")
    raw_version = qs.get("version")
    if raw_version not in (None, "") and not (isinstance(raw_version, str) and raw_version.isdigit()):
        return _err(400, "Invalid version")
    try:
        table = _thread_table()
        if raw_version:
            item = table.get_item(Key={"thread_id": thread_id, "version": int(raw_version)}).get("Item")
        else:
            from boto3.dynamodb.conditions import Key  # noqa: PLC0415
            items = table.query(KeyConditionExpression=Key("thread_id").eq(thread_id),
                                ScanIndexForward=False, Limit=1).get("Items") or []
            item = items[0] if items else None
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("maker: thread read failed: %s", type(exc).__name__)
        return _err(503, "Couldn't load the record")
    if not isinstance(item, dict) or item.get("thread_id") != thread_id:
        return _err(404, "Thread not found")
    if raw_version and _i(_plain(item.get("version"))) != int(raw_version):
        return _err(404, "Thread version not found")
    try:
        versions = _thread_versions(table, thread_id)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("maker: thread history read failed: %s", type(exc).__name__)
        return _err(503, "Couldn't load the record")
    return _resp(200, project_thread_detail(item, versions))



# --------------------------------------------------------------------------- #
# Writes: forwarded to AVX with the caller's own ID token (G8-D2, G8-D7)
# --------------------------------------------------------------------------- #
class AvxUnavailable(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies Authorization onto a redirect; refuse redirects so the token can't leave."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, ANN001
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def avx_base_url() -> str | None:
    value = (os.environ.get("AVX_API_ENDPOINT") or "").strip()
    if not value.startswith("https://") or any(c in value for c in "?#@ \t\r\n"):
        return None
    return value.rstrip("/")


def bearer(event: dict) -> str | None:
    headers = event.get("headers") if isinstance(event.get("headers"), dict) else {}
    raw = next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == "authorization"), None)
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if raw[:7].lower() == "bearer ":
        raw = raw[7:].strip()
    return raw or None


def call_avx(method: str, path: str, token: str, body: Any) -> tuple[int, Any]:
    """One request to AVX. Raises AvxUnavailable when there is no answer. Never logs the token."""
    base = avx_base_url()
    if base is None:
        raise AvxUnavailable()
    request = urllib.request.Request(
        base + path, data=json.dumps(body).encode(), method=method,
        headers={"Authorization": token, "Content-Type": "application/json"},
    )
    try:
        with _OPENER.open(request, timeout=AVX_TIMEOUT_SECONDS) as response:
            status, raw = getattr(response, "status", 200), response.read(MAX_AVX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(MAX_AVX_RESPONSE_BYTES + 1)
    except Exception as exc:  # noqa: BLE001 - timeout, DNS, TLS, connection
        _LOG.warning("maker: AVX %s failed (%s)", method, type(exc).__name__)
        raise AvxUnavailable() from None
    if len(raw) > MAX_AVX_RESPONSE_BYTES:
        return status, None
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def _avx_refusal(status: int, body: Any) -> dict[str, Any]:
    """AVX's refusal as the maker may see it: a status and an error code, nothing else."""
    if status >= 500:
        return _err(502, "The engineering service couldn't complete the request.")
    if status in (401, 403):
        return _err(403, FORBIDDEN_MSG)
    code = body.get("error") if isinstance(body, dict) else None
    out: dict[str, Any] = {"error": code if isinstance(code, str) and _ERROR_CODE_RE.match(code) else "avx_refused",
                           "avxStatus": status}
    return _resp(status if 400 <= status < 500 else 502, out)


def _forward(method: str, path: str, event: dict, body: Any) -> tuple[int, Any] | dict[str, Any]:
    token = bearer(event)
    if not token:
        return _err(401, "Missing token")
    try:
        return call_avx(method, path, token, body)
    except AvxUnavailable:
        return _err(503, "The engineering service is unavailable right now.")


def _project_action(body: Any) -> dict[str, Any]:
    body = body if isinstance(body, dict) else {}
    trail = body.get("audit_trail")
    last_reason: str | None = None
    if isinstance(trail, list) and trail:
        last = trail[-1]
        if isinstance(last, dict):
            candidate = last.get("failure_reason")
            if isinstance(candidate, str) and FAILURE_REASON_RE.match(candidate):
                last_reason = candidate
    return {
        "actionId": _code(body.get("action_id")),
        "actionKind": _code(body.get("action_kind")),
        "status": _code(body.get("status")),
        "decision": body.get("decision") if body.get("decision") in ("approved", "overridden", "declined") else None,
        "failureReason": last_reason,
    }


def _pattern_exists(pattern_id: str) -> bool | None:
    payload, _computed, _reason = load_cache("patterns")
    if payload is None:
        return None
    return any(r.get("patternId") == pattern_id for r in payload["data"])


def handle_start_investigation(pattern_id: str, body: Any, event: dict) -> dict[str, Any]:
    if not PATTERN_ID_RE.match(pattern_id or ""):
        return _err(400, "Invalid patternId")
    if body not in ({}, None):
        return _err(400, "This request takes no body fields")
    exists = _pattern_exists(pattern_id)
    if exists is None:
        return _err(503, "Patterns are unavailable right now.")
    if not exists:
        return _err(404, "Pattern not found")
    result = _forward("POST", "/investigations", event, {"pattern_id": pattern_id})
    if isinstance(result, dict):
        return result
    status, avx = result
    if status not in (200, 202):
        return _avx_refusal(status, avx)
    avx = avx if isinstance(avx, dict) else {}
    inv_id = avx.get("investigation_id")
    if not isinstance(inv_id, str) or not INVESTIGATION_ID_RE.match(inv_id):
        return _err(502, "The engineering service couldn't complete the request.")
    return _resp(status, {
        "investigationId": inv_id,
        "patternId": pattern_id,
        "status": avx.get("status") if avx.get("status") in ("queued", "running", "completed") else None,
        "requestedAt": _code(avx.get("requested_at")),
        "existing": status == 200,
    })


def handle_decision(investigation_id: str, body: Any, event: dict) -> dict[str, Any]:
    if not INVESTIGATION_ID_RE.match(investigation_id or ""):
        return _err(400, "Invalid investigationId")
    if not isinstance(body, dict) or set(body) - {"optionId", "notes"}:
        return _err(400, "Body may carry optionId and notes only")
    option_id, notes = body.get("optionId"), body.get("notes")
    if option_id is not None and not (isinstance(option_id, str) and PATTERN_ID_RE.match(option_id)):
        return _err(400, "Invalid optionId")
    if notes is not None and not (isinstance(notes, str) and len(notes) <= MAX_NOTES):
        return _err(400, "notes must be a string of at most 1,000 characters")
    try:
        finding = find_population_finding(INVESTIGATION_KIND, investigation_id)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("maker: finding read failed: %s", type(exc).__name__)
        return _err(503, "Couldn't load the investigation")
    if finding is None:
        return _err(404, "Investigation result not found")
    if option_id is not None:
        options = {o["remedyOptionId"] for o in project_investigation_result(finding)["options"]}
        if option_id not in options:
            return _err(400, "optionId is not one of this investigation's options")
    params: dict[str, Any] = {}
    if option_id is not None:
        params["option_id"] = option_id
    if notes is not None:
        params["notes"] = notes
    path = "/findings/" + urllib.parse.quote(str(finding["finding_id"]), safe="") + "/approve"
    result = _forward("POST", path, event, {"action_kind": "record_engineering_decision",
                                             "target_system": "adp", "parameters": params})
    if isinstance(result, dict):
        return result
    status, avx = result
    if status not in (200, 201):
        return _avx_refusal(status, avx)
    return _resp(200, _project_action(avx))


def handle_decline(investigation_id: str, body: Any, event: dict) -> dict[str, Any]:
    if not INVESTIGATION_ID_RE.match(investigation_id or ""):
        return _err(400, "Invalid investigationId")
    if not isinstance(body, dict) or set(body) - {"reason"}:
        return _err(400, "Body may carry reason only")
    reason = body.get("reason")
    if reason is not None and not (isinstance(reason, str) and len(reason) <= MAX_DECLINE_REASON):
        return _err(400, "reason must be a string of at most 500 characters")
    try:
        finding = find_population_finding(INVESTIGATION_KIND, investigation_id)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("maker: finding read failed: %s", type(exc).__name__)
        return _err(503, "Couldn't load the investigation")
    if finding is None:
        return _err(404, "Investigation result not found")
    path = "/findings/" + urllib.parse.quote(str(finding["finding_id"]), safe="") + "/decline"
    result = _forward("POST", path, event, {"reason": reason} if reason else {})
    if isinstance(result, dict):
        return result
    status, avx = result
    if status not in (200, 201):
        return _avx_refusal(status, avx)
    return _resp(200, _project_action(avx))


def handle_issue(thread_id: str, body: Any, event: dict) -> dict[str, Any]:
    if not THREAD_ID_RE.match(thread_id or ""):
        return _err(400, "Invalid threadId")
    if body not in ({}, None):
        return _err(400, "This request takes no body fields")
    try:
        finding = find_population_finding(ISSUE_KIND, f"{thread_id}/issue")
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("maker: finding read failed: %s", type(exc).__name__)
        return _err(503, "Couldn't load the draft")
    if finding is None:
        return _err(409, "The draft isn't ready to issue yet.")
    rec = finding.get("recommended_action") if isinstance(finding.get("recommended_action"), dict) else {}
    kind = rec.get("action_kind")
    if kind not in ISSUE_ACTION_KINDS or rec.get("target_system") != "adp":
        return _err(409, "The draft isn't ready to issue yet.")
    path = "/findings/" + urllib.parse.quote(str(finding["finding_id"]), safe="") + "/approve"
    result = _forward("POST", path, event, {"action_kind": kind, "target_system": "adp", "parameters": {}})
    if isinstance(result, dict):
        return result
    status, avx = result
    if status not in (200, 201):
        return _avx_refusal(status, avx)
    return _resp(200, _project_action(avx))


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #
_P = PREFIX
_READ_ROUTES = {
    ("GET", _P + "patterns"), ("GET", _P + "patterns/{patternId}"), ("GET", _P + "signals"),
    ("GET", _P + "health-rollup"), ("GET", _P + "threads"), ("GET", _P + "threads/{threadId}"),
    ("GET", _P + "campaigns/software"), ("GET", _P + "investigations/{investigationId}"),
    ("GET", _P + "vehicles/{vin}"), ("GET", _P + "vehicles"),
}
_WRITE_ROUTES = {
    ("POST", _P + "patterns/{patternId}/investigations"),
    ("POST", _P + "investigations/{investigationId}/decision"),
    ("POST", _P + "investigations/{investigationId}/decline"),
    ("POST", _P + "threads/{threadId}/issue"),
}


def is_population_route(resource: str) -> bool:
    return isinstance(resource, str) and resource.startswith(PREFIX)


def handle(event: dict, method: str, resource: str, params: dict, qs: dict, body: Any) -> dict[str, Any]:
    """Entry point for every /population/ route. The maker check runs before any read."""
    claims = _auth.claims_from_event(event)
    route = (method, resource)
    if not _auth.authorize_maker_read(claims):
        return _err(403, FORBIDDEN_MSG)
    if route in _WRITE_ROUTES and not _auth.authorize_maker_write(claims):
        return _err(403, FORBIDDEN_MSG)
    if route not in _READ_ROUTES and route not in _WRITE_ROUTES:
        return _err(404, f"No route for {method} {resource}")
    try:
        if route == ("GET", _P + "patterns"):
            return handle_patterns(qs)
        if route == ("GET", _P + "patterns/{patternId}"):
            return handle_pattern_detail(params.get("patternId", ""), live_investigation_for_pattern)
        if route == ("GET", _P + "signals"):
            return handle_signals(qs)
        if route == ("GET", _P + "health-rollup"):
            return handle_health_rollup(qs)
        if route == ("GET", _P + "threads"):
            return handle_threads(qs)
        if route == ("GET", _P + "threads/{threadId}"):
            return handle_thread_detail(params.get("threadId", ""), qs)
        if route == ("GET", _P + "campaigns/software"):
            return handle_campaigns(qs)
        if route == ("GET", _P + "investigations/{investigationId}"):
            inv, error = read_investigation(params.get("investigationId", ""))
            return error if error is not None else _resp(200, inv)
        if route == ("POST", _P + "patterns/{patternId}/investigations"):
            return handle_start_investigation(params.get("patternId", ""), body, event)
        if route == ("POST", _P + "investigations/{investigationId}/decision"):
            return handle_decision(params.get("investigationId", ""), body, event)
        if route == ("POST", _P + "investigations/{investigationId}/decline"):
            return handle_decline(params.get("investigationId", ""), body, event)
        if route == ("GET", _P + "vehicles/{vin}"):
            try:
                from services.fleet_intelligence import vehicle_record as _vr  # noqa: PLC0415
            except ModuleNotFoundError:
                import vehicle_record as _vr  # type: ignore  # noqa: PLC0415
            return _vr.handle_record(params.get("vin", ""), groups=_auth.parse_groups(claims))
        if route == ("GET", _P + "vehicles"):
            try:
                from services.fleet_intelligence import vehicle_record as _vr  # noqa: PLC0415
            except ModuleNotFoundError:
                import vehicle_record as _vr  # type: ignore  # noqa: PLC0415
            return _vr.handle_list(qs)
        return handle_issue(params.get("threadId", ""), body, event)
    except BadRequest as exc:
        return _err(400, str(exc))
