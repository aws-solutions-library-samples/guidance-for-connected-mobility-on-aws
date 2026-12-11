"""population_refresh — hourly population cache refresh (spec D, G8-D6).

Design: AVX spec ``2026-10-05-fi-fleet-health-stage-d`` group8-notes G8-D6.
Athena mechanics delegated to ``health_refresh._rows`` (formats ``{stage}``,
reads ``ATHENA_WORKGROUP``/``ATHENA_OUTPUT_LOC``, pages to end). Strict row
parsers match health_refresh's pattern (NULL in a never-null column raises).
Published bodies: ``{"computedAt": ..., "data": [...]}``, camelCase field
names; health_rollup adds ``totalManagedVins``.  Read by ``maker.load_cache``
and ``maker.project_*``.  No fleet id, VIN, owner or driver in any object.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any
try:  # repo-root import (tests); flat import inside the Lambda asset
    from services.fleet_intelligence import health_refresh, maker
except ModuleNotFoundError:  # pragma: no cover — Lambda runtime path
    import health_refresh  # type: ignore
    import maker  # type: ignore

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# DynamoDB seam — issued campaigns table (B-W1: DDB, not Athena/Glue)
# ---------------------------------------------------------------------------
_MAX_ISSUED_SCAN_PAGES = 10  # safety cap; a cut list raises


def _issued_campaigns_table() -> Any:
    """adp-{stage}-ota-campaigns-issued (pk=campaign_id), in ADP's region.

    Seam: tests patch this function to inject a fake table.
    """
    import boto3  # noqa: PLC0415 — never at module load
    name = os.environ.get("OTA_CAMPAIGNS_ISSUED_TABLE_NAME", "")
    if not name:
        raise RuntimeError("OTA_CAMPAIGNS_ISSUED_TABLE_NAME is not configured")
    return boto3.resource("dynamodb",
                          region_name=os.environ.get("ADP_REGION") or "us-east-1").Table(name)


# ---------------------------------------------------------------------------
# SQL (one SELECT each; {stage} substituted by health_refresh._rows)
# ---------------------------------------------------------------------------
_SQL_PATTERNS = (
    "SELECT pattern_id, code_family, cohort_dimension, cohort_value, candidate_rank, "
    "pattern_group_id, vehicles_affected, vehicles_in_service, rate, rate_rest, rate_ratio, "
    "p_value, first_detected_month, trend, method, computed_at, parameters_version "
    "FROM adp_{stage}_engineering.fault_patterns"
)
_SQL_PATTERN_SAMPLE = (
    "SELECT p.pattern_group_id, s.vin, vi.model, vi.model_year, vi.assembly_plant, "
    "vi.manufacture_date "
    "FROM adp_{stage}_engineering.fault_patterns p "
    "CROSS JOIN UNNEST(p.affected_vins_sample) AS s (vin) "
    "LEFT JOIN adp_{stage}_vehicle_identity.vehicle_identity vi ON vi.vin = s.vin "
    "WHERE p.candidate_rank = 1"
)
_SQL_PATTERN_BUILD = (
    "SELECT DISTINCT s.vin, b.component_id, b.supplier_id, b.supplier_lot "
    "FROM adp_{stage}_engineering.fault_patterns p "
    "CROSS JOIN UNNEST(p.affected_vins_sample) AS s (vin) "
    "JOIN adp_{stage}_engineering.vehicle_build_components b ON b.vin = s.vin "
    "WHERE p.candidate_rank = 1"
)
_SQL_SIGNALS = (
    "SELECT code_family, cohort_dimension, cohort_value, rate_30d, rate_90d, rise_ratio, "
    "events_30d, vehicles_affected_30d, first_signal_date, parameters_version "
    "FROM adp_{stage}_engineering.quality_signals"
)
_SQL_THREADS = (
    "SELECT thread_id, version, status, code_family, cause_dimension, cause_value, "
    "detection_method, rate_ratio, p_value, option_id, option_remedy_type, decision_outcome, "
    "decided_at, affected_vins_count, affected_vins_sha256, affected_vins_s3_key, "
    "campaign_type, campaign_status, software_campaign_id, recall_campaign_id, "
    "decided_by_kind, notes "
    "FROM (SELECT thread_id, version, status, code_family, cause_dimension, cause_value, "
    "detection_method, rate_ratio, p_value, option_id, option_remedy_type, decision_outcome, "
    "decided_at, affected_vins_count, affected_vins_sha256, affected_vins_s3_key, "
    "campaign_type, campaign_status, software_campaign_id, recall_campaign_id, "
    "decided_by_kind, notes, "
    "row_number() OVER (PARTITION BY thread_id ORDER BY version DESC) AS rn "
    "FROM adp_{stage}_engineering.digital_thread) t WHERE rn = 1"
)
_SQL_CAMPAIGNS_GENERATED = (
    "SELECT campaign_id, campaign_name, release_version, target_model, "
    "target_model_year_min, target_model_year_max, dispatch_start_date "
    "FROM adp_{stage}_ota_campaigns.ota_campaigns"
)
_SQL_MANAGED_VINS = (
    "SELECT f.vin, vi.model, vi.model_year, vi.assembly_plant, fl.fleet_type, f.fleet_id "
    "FROM adp_{stage}_cms_ingest.vin_cms_fleet f "
    "LEFT JOIN adp_{stage}_vehicle_identity.vehicle_identity vi ON vi.vin = f.vin "
    "LEFT JOIN adp_{stage}_cms_ingest.fleets fl ON fl.fleet_id = f.fleet_id "
    "WHERE f.tier = 'managed'"
)


# ---------------------------------------------------------------------------
# Internal parsers (Athena returns every value as a string)
# ---------------------------------------------------------------------------
_req = health_refresh._require
_opt = health_refresh._opt_str
_int_col = health_refresh._int
_opt_int = health_refresh._opt_int


def _float(raw: str | None, col: str) -> float:
    try:
        return float(_req({col: raw}, col))
    except (TypeError, ValueError):
        raise ValueError(f"non-float in column {col!r}") from None


def _opt_float(raw: str | None, col: str) -> float | None:
    return None if raw in (None, "") else _float(raw, col)


def _split_csv(raw: str | None) -> list[str] | None:
    """Split an array_join result on ','; None when the source was null."""
    if raw is None or raw == "":
        return None
    return [x for x in raw.split(",") if x]


def _bool_str(raw: str | None) -> bool | None:
    if raw is None or raw == "":
        return None
    return raw.lower() == "true"


# ---------------------------------------------------------------------------
# read_signals
# ---------------------------------------------------------------------------
def read_signals(athena: Any, *, deadline: Any = None, clock: Any = None) -> list[dict]:
    rows = []
    for r in health_refresh._rows(_SQL_SIGNALS, athena, deadline, clock):
        rows.append({
            "codeFamily": _req(r, "code_family"),
            "cohortDimension": _req(r, "cohort_dimension"),
            "cohortValue": _req(r, "cohort_value"),
            "rate30d": _opt_float(r.get("rate_30d"), "rate_30d"),
            "rate90d": _opt_float(r.get("rate_90d"), "rate_90d"),
            "riseRatio": _opt_float(r.get("rise_ratio"), "rise_ratio"),
            "events30d": _opt_int(r.get("events_30d"), "events_30d"),
            "vehiclesAffected30d": _opt_int(r.get("vehicles_affected_30d"), "vehicles_affected_30d"),
            "firstSignalDate": _req(r, "first_signal_date"),
            "parametersVersion": _req(r, "parameters_version"),
        })
    return rows


# ---------------------------------------------------------------------------
# read_threads (latest version per thread_id via the subquery)
# ---------------------------------------------------------------------------
def read_threads(athena: Any, *, deadline: Any = None, clock: Any = None) -> list[dict]:
    rows = []
    for r in health_refresh._rows(_SQL_THREADS, athena, deadline, clock):
        rows.append({
            "threadId": _req(r, "thread_id"),
            "version": _int_col(r.get("version"), "version"),
            "status": _req(r, "status"),
            "codeFamily": _req(r, "code_family"),
            "causeDimension": _opt(r.get("cause_dimension")),
            "causeValue": _opt(r.get("cause_value")),
            "detectionMethod": _opt(r.get("detection_method")),
            "rateRatio": _opt_float(r.get("rate_ratio"), "rate_ratio"),
            "pValue": _opt_float(r.get("p_value"), "p_value"),
            "optionId": _opt(r.get("option_id")),
            "optionRemedyType": _opt(r.get("option_remedy_type")),
            "decisionOutcome": _opt(r.get("decision_outcome")),
            "decidedAt": _opt(r.get("decided_at")),
            "affectedVinsCount": _opt_int(r.get("affected_vins_count"), "affected_vins_count"),
            "affectedVinsSha256": _opt(r.get("affected_vins_sha256")),
            "affectedVinsS3Key": _opt(r.get("affected_vins_s3_key")),
            "campaignType": _opt(r.get("campaign_type")),
            "campaignStatus": _opt(r.get("campaign_status")),
            "softwareCampaignId": _opt(r.get("software_campaign_id")),
            "recallCampaignId": _opt(r.get("recall_campaign_id")),
            "decidedByKind": _opt(r.get("decided_by_kind")),
            "notes": _opt(r.get("notes")),
        })
    return rows


# ---------------------------------------------------------------------------
# read_campaigns (generated from Athena, issued from DynamoDB)
# ---------------------------------------------------------------------------
def _scan_issued_campaigns() -> list[dict]:
    """Paged Scan over adp-{stage}-ota-campaigns-issued; maps each item field by field.

    Caps at _MAX_ISSUED_SCAN_PAGES pages; raises RuntimeError when the cap is hit so
    refresh_population_cache can mark the dataset 'failed' rather than silently truncating.
    """
    table = _issued_campaigns_table()
    items: list[dict] = []
    kwargs: dict = {}
    for _ in range(_MAX_ISSUED_SCAN_PAGES):
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    else:
        raise RuntimeError(
            "ota_campaigns_issued Scan exceeded the page cap; table may be too large")
    return items


def read_campaigns(athena: Any, *, deadline: Any = None, clock: Any = None) -> list[dict]:
    rows: list[dict] = []
    for r in health_refresh._rows(_SQL_CAMPAIGNS_GENERATED, athena, deadline, clock):
        model = _opt(r.get("target_model"))
        rows.append({
            "campaignId": _req(r, "campaign_id"),
            "campaignName": _opt(r.get("campaign_name")),
            "status": "generated",
            "releaseVersion": _opt(r.get("release_version")),
            "targetModels": [model] if model is not None else None,
            "targetModelYearMin": _opt_int(r.get("target_model_year_min"), "target_model_year_min"),
            "targetModelYearMax": _opt_int(r.get("target_model_year_max"), "target_model_year_max"),
            "targetPlants": None,
            "targetComponentLots": None,
            "targetBuildFrom": None,
            "targetBuildTo": None,
            "targetSoftwareVersions": None,
            "overTheAir": None,
            "leadTimeWeeks": None,
            "affectedVinsCount": None,
            "threadId": None,
            "issuedAt": None,
            "createdAt": _opt(r.get("dispatch_start_date")),
        })
    for item in _scan_issued_campaigns():
        # Field-by-field mapping from DDB snake_case attributes (engineering interface § 12).
        # Never copy item wholesale; decided_by_sub is excluded by enumeration.
        status = _req(item, "status")
        if status not in ("draft", "approved"):
            raise ValueError(f"unexpected campaign status {status!r}")
        rows.append({
            "campaignId": _req(item, "campaign_id"),
            "campaignName": None,
            "status": status,
            "releaseVersion": _opt(item.get("release_version")),
            "targetModels": (list(item["target_models"]) if isinstance(item.get("target_models"), (list, set))
                             else _split_csv(item.get("target_models") if isinstance(item.get("target_models"), str) else None)),
            "targetModelYearMin": _opt_int(str(item["target_model_year_min"]) if item.get("target_model_year_min") is not None else None, "target_model_year_min"),
            "targetModelYearMax": _opt_int(str(item["target_model_year_max"]) if item.get("target_model_year_max") is not None else None, "target_model_year_max"),
            "targetPlants": (list(item["target_plants"]) if isinstance(item.get("target_plants"), (list, set))
                             else _split_csv(item.get("target_plants") if isinstance(item.get("target_plants"), str) else None)),
            "targetComponentLots": (list(item["target_component_lots"]) if isinstance(item.get("target_component_lots"), (list, set))
                                    else _split_csv(item.get("target_component_lots") if isinstance(item.get("target_component_lots"), str) else None)),
            # Build window and software versions (ADP prompt 433, interface § 12): CS shows them.
            "targetBuildFrom": _opt(item.get("target_build_from")),
            "targetBuildTo": _opt(item.get("target_build_to")),
            "targetSoftwareVersions": (list(item["target_software_versions"]) if isinstance(item.get("target_software_versions"), (list, set))
                                       else _split_csv(item.get("target_software_versions") if isinstance(item.get("target_software_versions"), str) else None)),
            "overTheAir": _bool_str(str(item["over_the_air"]).lower() if item.get("over_the_air") is not None else None),
            "leadTimeWeeks": _opt_int(str(item["lead_time_weeks"]) if item.get("lead_time_weeks") is not None else None, "lead_time_weeks"),
            "affectedVinsCount": _opt_int(str(item["affected_vins_count"]) if item.get("affected_vins_count") is not None else None, "affected_vins_count"),
            "threadId": _opt(item.get("thread_id")),
            "issuedAt": _opt(item.get("issued_at")),
            "createdAt": _opt(item.get("created_at")),
        })
    return rows


# ---------------------------------------------------------------------------
# read_patterns (three queries, grouped by pattern_group_id)
# ---------------------------------------------------------------------------
def read_patterns(athena: Any, *, deadline: Any = None, clock: Any = None) -> list[dict]:
    cand_rows = health_refresh._rows(_SQL_PATTERNS, athena, deadline, clock)
    sample_rows = health_refresh._rows(_SQL_PATTERN_SAMPLE, athena, deadline, clock)
    build_rows = health_refresh._rows(_SQL_PATTERN_BUILD, athena, deadline, clock)

    groups: dict[str, list[dict]] = {}
    for r in cand_rows:
        gid = _req(r, "pattern_group_id")
        groups.setdefault(gid, []).append(r)

    sample_by_group: dict[str, list[dict]] = {}
    for r in sample_rows:
        gid = _req(r, "pattern_group_id")
        sample_by_group.setdefault(gid, []).append(r)

    # {vin: [(component_id, supplier_id, supplier_lot), ...]}
    build_by_vin: dict[str, list[tuple[str | None, str | None, str | None]]] = {}
    for r in build_rows:
        vin = _req(r, "vin")
        build_by_vin.setdefault(vin, []).append(
            (_opt(r.get("component_id")), _opt(r.get("supplier_id")), _opt(r.get("supplier_lot"))))

    out = []
    for gid, grp in groups.items():
        rank1 = next((r for r in grp if r.get("candidate_rank") == "1"), None)
        if rank1 is None:
            raise ValueError(f"group {gid!r} has no rank-1 row")

        candidates = []
        for r in grp:
            candidates.append({
                "cohortDimension": _req(r, "cohort_dimension"),
                "cohortValue": _req(r, "cohort_value"),
                "candidateRank": _int_col(r.get("candidate_rank"), "candidate_rank"),
                "patternGroupId": gid,
                "vehiclesAffected": _int_col(r.get("vehicles_affected"), "vehicles_affected"),
                "vehiclesInService": _int_col(r.get("vehicles_in_service"), "vehicles_in_service"),
                "rate": _float(r.get("rate"), "rate"),
                "rateRest": _opt_float(r.get("rate_rest"), "rate_rest"),
                "rateRatio": _opt_float(r.get("rate_ratio"), "rate_ratio"),
                "pValue": _opt_float(r.get("p_value"), "p_value"),
                "trend": _opt(r.get("trend")),
            })

        # supplier_lot candidates: (SUP, LOT) pairs from cohort_value "SUP/LOT"
        sl_pairs: list[tuple[str, str]] = []
        for c in candidates:
            if c["cohortDimension"] == "supplier_lot" and c["cohortValue"]:
                parts = c["cohortValue"].split("/", 1)
                if len(parts) == 2:
                    sl_pairs.append((parts[0], parts[1]))

        supplier_ids = sorted({sup for sup, _ in sl_pairs})
        # The component each SUP/LOT cause belongs to: any sample VIN's build row carrying it.
        sample_vins = [_req(sr, "vin") for sr in sample_by_group.get(gid, [])]
        cause_components = [
            next((comp for v in sample_vins for (comp, bid, blot) in build_by_vin.get(v, [])
                  if bid == sup and blot == lot and comp), None)
            for sup, lot in sl_pairs
        ]

        samples = []
        for sr in sample_by_group.get(gid, []):
            vin = _req(sr, "vin")
            mfg = _opt(sr.get("manufacture_date"))
            build_month = mfg[:7] if mfg and len(mfg) >= 7 else None

            # componentLot: this VIN's own lot on the cause's component (it may differ from
            # the cause's lot); null when the group has no supplier_lot cause.
            component_lot: str | None = None
            for comp in cause_components:
                if comp is None:
                    continue
                component_lot = next((blot for (c, _bid, blot) in build_by_vin.get(vin, []) if c == comp), None)
                if component_lot is not None:
                    break

            samples.append({
                "vin": vin,
                "model": _opt(sr.get("model")),
                "modelYear": _opt_int(sr.get("model_year"), "model_year"),
                "assemblyPlant": _opt(sr.get("assembly_plant")),
                "buildMonth": build_month,
                "componentLot": component_lot,
            })

        models = sorted({s["model"] for s in samples if s["model"]})
        model_years = sorted({s["modelYear"] for s in samples if s["modelYear"] is not None})
        plants = sorted({s["assemblyPlant"] for s in samples if s["assemblyPlant"]})

        out.append({
            "patternId": gid,
            "codeFamily": _req(rank1, "code_family"),
            "candidates": candidates,
            "firstDetectedMonth": _req(rank1, "first_detected_month"),
            "method": _req(rank1, "method"),
            "computedAt": _req(rank1, "computed_at"),
            "parametersVersion": _req(rank1, "parameters_version"),
            "affectedVinsSample": samples,
            "facets": {
                "models": models,
                "modelYears": model_years,
                "plants": plants,
                "supplierIds": supplier_ids,
            },
        })
    return out


# ---------------------------------------------------------------------------
# read_health_rollup
# ---------------------------------------------------------------------------
def read_health_rollup(
    athena: Any, ddb_client: Any, findings_table: str, *,
    now: Any, deadline: Any = None, clock: Any = None,
) -> tuple[list[dict], int]:
    managed: dict[str, dict] = {}
    for r in health_refresh._rows(_SQL_MANAGED_VINS, athena, deadline, clock):
        vin = _req(r, "vin")
        if vin in managed:
            raise ValueError(f"duplicate VIN in managed fleet query: {vin!r}")
        managed[vin] = {
            "model": _opt(r.get("model")),
            "model_year": _opt(r.get("model_year")),
            "assembly_plant": _opt(r.get("assembly_plant")),
            "fleet_type": _opt(r.get("fleet_type")),
            "fleet_id": _opt(r.get("fleet_id")),
        }

    fleet_ids = sorted({v["fleet_id"] for v in managed.values() if v["fleet_id"]})
    managed_vins = set(managed.keys())

    findings = health_refresh.read_health_findings(
        ddb_client, findings_table, fleet_ids, {}, now=now, deadline=deadline, clock=clock,
    )

    counts: dict[tuple[str, str], dict[str, dict[str, int]]] = {}
    for f in findings:
        vin = f.get("vin")
        if vin not in managed_vins:
            continue
        kind = f.get("kind")
        sev = f.get("severity")
        if kind not in maker.HEALTH_KINDS or sev not in maker.SEVERITIES:
            continue
        identity = managed[vin]
        for dim in maker.ROLLUP_DIMENSIONS:
            # ROLLUP_DIMENSIONS = ("model", "model_year", "assembly_plant", "fleet_type")
            # identity keys are the same snake_case names
            raw_val = identity.get(dim)
            if raw_val is None:
                continue
            val = str(raw_val)  # model_year as str
            key = (dim, val)
            kind_map = counts.setdefault(key, {})
            sev_map = kind_map.setdefault(kind, {})
            sev_map[sev] = sev_map.get(sev, 0) + 1

    rows = [
        {"cohortDimension": dim, "cohortValue": val, "kindCounts": kind_counts}
        for (dim, val), kind_counts in sorted(counts.items())
    ]
    return rows, len(managed)


# ---------------------------------------------------------------------------
# refresh_population_cache
# ---------------------------------------------------------------------------
def refresh_population_cache(
    *, athena_client: Any, ddb_client: Any, s3_client: Any,
    findings_table: str, now: Any, deadline: Any = None, clock: Any = None,
) -> dict:
    """Rebuild all five population cache objects in S3; partial on individual failure."""
    status: dict[str, str] = {}

    def _run(name: str, fn: Any) -> None:
        try:
            result = fn()
            loc = maker.cache_location(name)
            if loc is None:
                raise ValueError("ATHENA_OUTPUT_LOC not configured for population cache")
            bucket, key = loc
            if name == "health_rollup":
                rows, total = result
                body: dict = {"computedAt": now.isoformat(), "data": rows, "totalManagedVins": total}
            else:
                body = {"computedAt": now.isoformat(), "data": result}
            s3_client.put_object(
                Bucket=bucket, Key=key,
                Body=json.dumps(body).encode(),
                ContentType="application/json",
            )
            status[name] = "ok"
        except Exception as exc:  # noqa: BLE001
            _LOG.error("population cache refresh failed: %s %s", name, type(exc).__name__)
            status[name] = "failed"

    _run("patterns", lambda: read_patterns(athena_client, deadline=deadline, clock=clock))
    _run("signals", lambda: read_signals(athena_client, deadline=deadline, clock=clock))
    _run("threads", lambda: read_threads(athena_client, deadline=deadline, clock=clock))
    _run("campaigns", lambda: read_campaigns(athena_client, deadline=deadline, clock=clock))
    _run("health_rollup", lambda: read_health_rollup(
        athena_client, ddb_client, findings_table,
        now=now, deadline=deadline, clock=clock,
    ))

    if all(v == "failed" for v in status.values()):
        raise RuntimeError("population cache refresh failed")

    return {
        "status": "refreshed" if all(v == "ok" for v in status.values()) else "partial",
        "datasets": status,
    }
