"""Daily vehicle snapshot job (task 4.1).

Entry points:
    handler(event, context) — Lambda, called by EventBridge Scheduler.
        Event: {} or {"dataThrough": "YYYY-MM-DD"}.
    run(data_through, adp_batch, readers, writer, *, now=None)
        Pure orchestrator; all I/O dependencies injected.
        adp_batch: (raw_dict, failed_dict) from _run_adp_batch.
        readers keys: cars (callable → list of car dicts),
            avx_actions (callable taking fleet_ids → list | None),
            dms_ros (callable → list | None),
            cms_svc_history (callable → list | None).

Data-through bounds (D-S2):
    ADP Athena sources (daily_usage, energy_usage, tire_health,
    service_records) are bounded to rows dated ≤ data_through; tire_health also
    to FI's 90-day window (TIRE_WINDOW_DAYS).
    PM and faults read ADP's daily copies (pm_vehicle_status_daily,
    vehicle_fault_status_daily): the newest copy whose snapshot_date ≤
    data_through + 1 day.
    DMS and CMS completed rows dated after data_through are dropped after
    date normalization so re-runs with an older data_through are consistent.
    FI open items are the queue as of computedAt — they have no historical form
    and are NOT bounded by data_through.
"""
from __future__ import annotations

import json
import re
import time

# fi_action_queue: bundled module in the Lambda asset root; fall back to repo path in tests.
try:
    import fi_action_queue as _fiq
except ImportError:
    import importlib.util as _ilu_fiq
    import os as _os_fiq
    import sys as _sys_fiq
    _fiq_path = _os_fiq.path.abspath(_os_fiq.path.join(
        _os_fiq.path.dirname(_os_fiq.path.abspath(__file__)),
        "..", "..", "modules", "cms_ui", "source", "handlers", "main_api",
        "fi_action_queue.py",
    ))
    _fiq_spec = _ilu_fiq.spec_from_file_location("fi_action_queue", _fiq_path)
    _fiq = _ilu_fiq.module_from_spec(_fiq_spec)
    _sys_fiq.modules["fi_action_queue"] = _fiq          # needed for @dataclass lookups
    _fiq_spec.loader.exec_module(_fiq)


class AthenaResultTooLargeError(ValueError):
    """Result set exceeded the max_rows ceiling."""



# ── product-key sets ──────────────────────────────────────────────────────────

_ADP_KEYS = (
    "daily_usage", "energy_usage", "tire_health",
    "pm_status", "faults", "service_records", "managed_vins",
)
_NON_ADP_KEYS = ("dms_ros", "cms_svc_history")  # avx_actions handled separately (needs fleet_ids)
_PRODUCT_KEYS = _ADP_KEYS + _NON_ADP_KEYS


# ── 1. managed-car scanner ────────────────────────────────────────────────────

def scan_managed_cars(table: object) -> list[dict]:
    """Scan the CMS vehicles DDB table for rows with startingFacts.

    Projects vehicleId, vin, fleetId, dataSource, startingFacts only, to
    minimise data transfer (ExpressionAttributeNames for reserved words).
    """
    items: list[dict] = []
    kwargs: dict = {
        "FilterExpression": "attribute_exists(startingFacts)",
        "ProjectionExpression": "vehicleId, #vi, fleetId, dataSource, startingFacts",
        "ExpressionAttributeNames": {"#vi": "vin"},
    }
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


# ── 2. Athena primitives (start / wait / fetch) ───────────────────────────────

def _athena_start(
    sql: str,
    *,
    athena: object,
    workgroup: str,
    results_s3: str,
    execution_parameters: list[str] | None = None,
) -> str:
    """Start one Athena query; return the execution ID."""
    kw: dict = {
        "QueryString": sql,
        "QueryExecutionContext": {"Catalog": "AwsDataCatalog"},
        "WorkGroup": workgroup,
        "ResultConfiguration": {"OutputLocation": results_s3},
    }
    if execution_parameters is not None:
        kw["ExecutionParameters"] = execution_parameters
    return athena.start_query_execution(**kw)["QueryExecutionId"]


def _athena_wait(
    eid: str,
    *,
    athena: object,
    sleep_fn=time.sleep,
    deadline: float = 600.0,
) -> None:
    """Poll until SUCCEEDED.  Raises RuntimeError on FAILED/CANCELLED or timeout.

    On timeout: calls stop_query_execution first, then raises.
    deadline is in seconds from the point this call begins.
    Includes StateChangeReason in the RuntimeError message for FAILED/CANCELLED.
    """
    deadline_at = time.monotonic() + deadline
    while True:
        status = athena.get_query_execution(QueryExecutionId=eid)[
            "QueryExecution"]["Status"]
        state = status["State"]
        if state == "SUCCEEDED":
            return
        if state in ("FAILED", "CANCELLED"):
            reason = status.get("StateChangeReason", "")
            raise RuntimeError(f"Athena {state}: {eid}: {reason}")
        if time.monotonic() >= deadline_at:
            try:
                athena.stop_query_execution(QueryExecutionId=eid)
            except Exception:
                pass
            raise RuntimeError(f"Athena timeout: {eid}")
        sleep_fn(2.0)


def _athena_fetch(
    eid: str,
    *,
    athena: object,
    max_rows: int = 100_000,
) -> list[dict[str, str | None]]:
    """Page GetQueryResults to completion; raise AthenaResultTooLargeError if > max_rows."""
    rows: list[dict] = []
    header: list[str] | None = None
    next_token: str | None = None
    page_num = 0
    while True:
        kw: dict = {"QueryExecutionId": eid, "MaxResults": 1000}
        if next_token is not None:
            kw["NextToken"] = next_token
        page = athena.get_query_results(**kw)
        raw = page.get("ResultSet", {}).get("Rows", [])
        if page_num == 0:
            if raw:
                header = [c.get("VarCharValue", "") for c in raw[0]["Data"]]
                data = raw[1:]
            else:
                header, data = [], []
        else:
            data = raw
        if len(rows) + len(data) > max_rows:
            raise AthenaResultTooLargeError(f"Exceeded max_rows={max_rows}")
        rows.extend(data)
        page_num += 1
        next_token = page.get("NextToken")
        if not next_token:
            break
    return [
        {col: (row["Data"][i].get("VarCharValue") if i < len(row["Data"]) else None)
         for i, col in enumerate(header or [])}
        for row in rows
    ]



# ── 3. managed CTE (D-S3) ────────────────────────────────────────────────────

def _managed_cte(stage: str) -> str:
    """Return the full 'WITH cv AS (...)' prefix.

    One row per VIN from adp_{stage}_cms_ingest.vehicles where starting_facts IS NOT NULL
    AND the VIN is in vin_cms_fleet with tier='managed' (W4 option a).
    Lowest vehicle_id wins.  Matches ADP's tier_daily/_vehicles_cte for the managed scope.
    """
    return (
        f"WITH cv AS ("
        f"SELECT v.vin, v.starting_facts "
        f"FROM ("
        f"SELECT v2.vin, v2.starting_facts, "
        f"ROW_NUMBER() OVER (PARTITION BY v2.vin ORDER BY v2.vehicle_id) AS rn "
        f"FROM adp_{stage}_cms_ingest.vehicles v2 "
        f"WHERE v2.starting_facts IS NOT NULL"
        f") v "
        f"JOIN adp_{stage}_cms_ingest.vin_cms_fleet vcf ON vcf.vin = v.vin "
        f"WHERE vcf.tier = 'managed' AND v.rn = 1)"
    )


# ── 4. type converters (F-S4) ────────────────────────────────────────────────

def _parse_array_string(v: str | list | None) -> list | None:
    """Parse an Athena ARRAY<VARCHAR> string to a Python list, or return None.

    Athena returns an array like [val1, val2] (no quotes around elements) or
    as a JSON array string ["val1","val2"]. Also accepts an already-parsed list.
    Returns None for null, empty-string, or unparsable values.
    """
    if v is None:
        return None
    if isinstance(v, list):
        return [str(x) for x in v if x is not None] or None
    s = str(v).strip()
    if not s or s.lower() == "null":
        return None
    # Try JSON first (handles ["val1","val2"])
    try:
        result = json.loads(s)
        if isinstance(result, list):
            items = [str(x) for x in result if x is not None]
            return items if items else None
    except (ValueError, TypeError):
        pass
    # Athena text format: [val1, val2] without quotes
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return None
        items = [x.strip() for x in inner.split(",") if x.strip()]
        return items if items else None
    return None


def _to_float(v: str | None) -> float | None:
    """Parse VarCharValue string to float; non-finite or unparsable → None."""
    if v is None:
        return None
    try:
        f = float(v)
    except (ValueError, TypeError):
        return None
    import math
    return None if (math.isnan(f) or math.isinf(f)) else f


def _to_int(v: str | None) -> int | None:
    """Parse VarCharValue string to int; unparsable → None."""
    if v is None:
        return None
    try:
        return int(v)
    except (ValueError, TypeError):
        return None


def _to_bool(v: str | None) -> bool | None:
    """Parse VarCharValue 'true'/'false' to bool; other values → None."""
    if v is None:
        return None
    lv = str(v).lower()
    if lv == "true":
        return True
    if lv == "false":
        return False
    return None


# ── 5. SQL builders (per product) ─────────────────────────────────────────────

def _daily_usage_sql(stage: str, as_of: str) -> tuple[str, list[str]]:
    """One aggregate row per managed VIN: total non-negative miles from in-service date to as_of.

    Negative miles are excluded from the SUM via CASE WHEN, and their count is returned
    in negative_rows (fed into rejected_counts).  A VIN with all-negative miles yields
    total_miles=NULL, which _build_snapshot_item treats as null odometer.
    """
    return (
        f"{_managed_cte(stage)}"
        f" SELECT du.vin,"
        f" CAST(SUM(CASE WHEN CAST(du.miles_driven AS DOUBLE) >= 0"
        f"   THEN CAST(du.miles_driven AS DOUBLE) END) AS VARCHAR) AS total_miles,"
        f" MAX(CAST(du.usage_date AS VARCHAR)) AS last_date,"
        f" CAST(COUNT_IF(CAST(du.miles_driven AS DOUBLE) < 0) AS VARCHAR) AS negative_rows"
        f" FROM adp_{stage}_fleet_ops.daily_usage du"
        f" JOIN cv ON cv.vin = du.vin"
        f" WHERE CAST(du.usage_date AS DATE) <= CAST(? AS DATE)"
        f" AND CAST(du.usage_date AS DATE) >="
        f" TRY_CAST(json_extract_scalar(cv.starting_facts, '$.inServiceDate') AS DATE)"
        f" GROUP BY du.vin"
    ), [f"'{as_of}'"]


def _energy_usage_sql(stage: str, as_of: str) -> tuple[str, list[str]]:
    """Latest energy_usage row per managed VIN up to as_of (window function)."""
    return (
        f"{_managed_cte(stage)}"
        f" SELECT e.vin, e.usage_date, e.state_of_health_pct, e.end_soc_pct, e.battery_age_days"
        f" FROM ("
        f"  SELECT e2.vin, e2.usage_date, e2.state_of_health_pct, e2.end_soc_pct,"
        f"   e2.battery_age_days,"
        f"   ROW_NUMBER() OVER (PARTITION BY e2.vin ORDER BY e2.usage_date DESC) AS rn"
        f"  FROM adp_{stage}_energy_usage.energy_usage e2"
        f"  WHERE CAST(e2.usage_date AS DATE) <= CAST(? AS DATE)"
        f"  AND e2.vin IN (SELECT vin FROM cv)"
        f" ) e WHERE e.rn = 1"
    ), [f"'{as_of}'"]


#: Fleet Intelligence's tire window (``fleet_intelligence/adp_source.py``
#: ``_TIRE_HEALTH_WINDOW_DAYS``): FI reads ``event_date >= today - 90``. The job
#: can't import FI (spec § D3), so the value is repeated here;
#: ``tests/test_job.py::TestTireWindowMatchesFI::test_window_constant_is_fi_s`` and
#: the 5.2 agreement test pin the two equal (decisions.md 2026-10-24 ~22:05Z, F17).
TIRE_WINDOW_DAYS: int = 90


def _tire_health_sql(stage: str, as_of: str) -> tuple[str, list[str]]:
    """Latest tire_health row per (managed vin, tire_position), as FI picks it.

    The same rule as FI's ``fetch_tire_health``: rows from the last
    ``TIRE_WINDOW_DAYS`` days, the latest by ``event_time``. FI anchors the window
    at the day it reads; a scheduled run reads on ``as_of + 1`` (as_of is
    dataThrough), so the earliest date is ``as_of - (TIRE_WINDOW_DAYS - 1)``.
    A car whose newest tire row is older has no tire reading, as in FI.
    Rows dated after as_of are not read (the dataThrough cut-off).

    Includes event_date for asOf in the snapshot, plus pressure_psi_avg (spec § D2).
    """
    return (
        f"{_managed_cte(stage)}"
        f" SELECT t.vin, t.tire_position, t.tread_depth_mm, t.wear_category,"
        f"  t.needs_replacement, t.pressure_psi_avg, t.event_date AS event_date"
        f" FROM ("
        f"  SELECT t2.vin, t2.tire_position, t2.tread_depth_mm, t2.wear_category,"
        f"   t2.needs_replacement, t2.pressure_psi_avg, t2.event_date,"
        f"   ROW_NUMBER() OVER (PARTITION BY t2.vin, t2.tire_position"
        f"    ORDER BY t2.event_time DESC) AS rn"
        f"  FROM adp_{stage}_tire_health.tire_health t2"
        f"  WHERE CAST(t2.event_date AS DATE) <= CAST(? AS DATE)"
        f"  AND CAST(t2.event_date AS DATE) >="
        f" date_add('day', -{TIRE_WINDOW_DAYS - 1}, CAST(? AS DATE))"
        f"  AND t2.vin IN (SELECT vin FROM cv)"
        f" ) t WHERE t.rn = 1"
    ), [f"'{as_of}'", f"'{as_of}'"]


def _faults_sql(stage: str, data_through: str) -> tuple[str, list[str]]:
    """One LEFT-JOIN query: marker from snapshot_runs + vehicle_fault_status_daily rows.

    ``vehicle_fault_status_daily`` is ADP's daily copy of the ``vehicle_fault_status``
    view that FI reads, so a fault's status follows the view's rule: open while an
    occurrence is uncleared, cleared once a qualifying DMS repair is dated on or after
    its latest sighting (ADP G6-D1, user decision 2026-10-17; user's answer on 5.2 C1,
    2026-10-24). One row per (vin, code). The marker is picked as for PM
    (``_pm_status_sql``): the newest copy dated no later than data_through + 1 day;
    the staleness and copy-row checks are in ``_postprocess_daily_copy``.
    Returns (sql, params) where params = ["'YYYY-MM-DD'"].
    """
    return (
        f"{_managed_cte(stage)},"
        f" marker AS ("
        f"  SELECT snapshot_date, row_count"
        f"  FROM adp_{stage}_fleet_health.snapshot_runs"
        f"  WHERE table_key = 'vehicle_fault_status_daily'"
        f"  AND snapshot_date <= date_add('day', 1, CAST(? AS DATE))"
        f"  ORDER BY snapshot_date DESC"
        f"  LIMIT 1"
        f" ),"
        f" copy_count AS ("
        f"  SELECT COUNT(*) AS copy_rows"
        f"  FROM adp_{stage}_fleet_health.vehicle_fault_status_daily c"
        f"  JOIN marker mk ON c.snapshot_date = mk.snapshot_date"
        f" )"
        f" SELECT f.vin, f.code, f.status, f.last_seen,"
        f"  m.snapshot_date AS snapshot_date, m.row_count AS row_count,"
        f"  k.copy_rows AS copy_rows"
        f" FROM marker m"
        f" CROSS JOIN copy_count k"
        f" LEFT JOIN adp_{stage}_fleet_health.vehicle_fault_status_daily f"
        f"  ON f.snapshot_date = m.snapshot_date"
        f"  AND f.vin IN (SELECT vin FROM cv)"
    ), [f"'{data_through}'"]


def _service_records_sql(stage: str, as_of: str) -> tuple[str, list[str]]:
    """Per-record service_records with window function: latest 10 per VIN + total count.

    FG24 (decisions.md 2026-10-26 ~19:55Z): returns per-record rows so derive_service
    can build the 'recent' list.  Uses ROW_NUMBER() capped at rn <= 10, plus
    COUNT(*) OVER (PARTITION BY vin) as per_vin_count (the true total for 'completed').
    The ORDER BY service_date DESC, service_id DESC gives newest-first rows within each VIN.
    """
    return (
        f"{_managed_cte(stage)}"
        f" SELECT s.vin, s.service_id, s.service_date, s.service_type, s.outcome,"
        f"  s.parts_used, s.dtc_codes,"
        f"  CAST(s.per_vin_count AS VARCHAR) AS per_vin_count"
        f" FROM ("
        f"  SELECT s2.vin, s2.service_id, s2.service_date, s2.service_type, s2.outcome,"
        f"   s2.parts_used, s2.dtc_codes,"
        f"   ROW_NUMBER() OVER (PARTITION BY s2.vin"
        f"    ORDER BY s2.service_date DESC, s2.service_id DESC) AS rn,"
        f"   COUNT(*) OVER (PARTITION BY s2.vin) AS per_vin_count"
        f"  FROM adp_{stage}_service_records.service_records s2"
        f"  JOIN cv ON cv.vin = s2.vin"
        f"  WHERE CAST(s2.service_date AS DATE) <= CAST(? AS DATE)"
        f" ) s WHERE s.rn <= 10"
    ), [f"'{as_of}'"]


def _managed_vins_sql(stage: str) -> tuple[str, None]:
    """Seventh ADP product: SELECT vin FROM cv (the managed-tier VIN set).

    Used by run() to filter out fact cars that are not in the managed tier.
    A failed read means run() writes nothing (D-S1).
    """
    return (f"{_managed_cte(stage)} SELECT vin FROM cv"), None


def _pm_status_sql(stage: str, data_through: str) -> tuple[str, list[str]]:
    """One LEFT-JOIN query: marker from snapshot_runs + pm_vehicle_status_daily rows.

    Bounds the marker to snapshot_date <= data_through + 1 day so a manual re-run
    with an older dataThrough reads that date's PM snapshot (7 are retained).
    The staleness check (snapshot_date < data_through → failed) is done in Python.
    copy_rows counts the copy's rows at the marker's date (whole table, not cv-filtered):
    a marker whose rows are gone (ADP re-running its job mid-DELETE/INSERT, or an INSERT
    that failed after the DELETE) is a failed read, never an empty one (F17 review C1).
    FG24: SELECT also includes next_due_date, next_due_miles, last_done_date for
    derive_service to build the openItems list (decisions.md 2026-10-26 ~19:55Z).
    Returns (sql, params) where params = ["'YYYY-MM-DD'"] (quoted date parameter).
    """
    return (
        f"{_managed_cte(stage)},"
        f" marker AS ("
        f"  SELECT snapshot_date, row_count"
        f"  FROM adp_{stage}_fleet_health.snapshot_runs"
        f"  WHERE table_key = 'pm_vehicle_status_daily'"
        f"  AND snapshot_date <= date_add('day', 1, CAST(? AS DATE))"
        f"  ORDER BY snapshot_date DESC"
        f"  LIMIT 1"
        f" ),"
        f" copy_count AS ("
        f"  SELECT COUNT(*) AS copy_rows"
        f"  FROM adp_{stage}_fleet_health.pm_vehicle_status_daily c"
        f"  JOIN marker mk ON c.snapshot_date = mk.snapshot_date"
        f" )"
        f" SELECT p.vin, p.task_code, p.status, p.data_as_of,"
        f"  p.next_due_date, p.next_due_miles, p.last_done_date,"
        f"  m.snapshot_date AS snapshot_date, m.row_count AS row_count,"
        f"  k.copy_rows AS copy_rows"
        f" FROM marker m"
        f" CROSS JOIN copy_count k"
        f" LEFT JOIN adp_{stage}_fleet_health.pm_vehicle_status_daily p"
        f"  ON p.snapshot_date = m.snapshot_date"
        f"  AND p.vin IN (SELECT vin FROM cv)"
    ), [f"'{data_through}'"]


# ── 6. per-product type converters (F-S4) ─────────────────────────────────────

def _convert_daily_usage_row(r: dict) -> dict:
    return {"vin": r.get("vin"), "total_miles": _to_float(r.get("total_miles")),
            "last_date": r.get("last_date"),
            "negative_rows": _to_int(r.get("negative_rows"))}


def _convert_energy_row(r: dict) -> dict:
    return {"vin": r.get("vin"), "usage_date": r.get("usage_date"),
            "state_of_health_pct": _to_float(r.get("state_of_health_pct")),
            "end_soc_pct": _to_float(r.get("end_soc_pct")),
            "battery_age_days": _to_int(r.get("battery_age_days"))}


def _convert_tire_row(r: dict) -> dict:
    return {"vin": r.get("vin"), "tire_position": r.get("tire_position"),
            "tread_depth_mm": _to_float(r.get("tread_depth_mm")),
            "wear_category": r.get("wear_category"),
            "needs_replacement": _to_bool(r.get("needs_replacement")),
            "pressure_psi_avg": _to_float(r.get("pressure_psi_avg")),
            "event_date": r.get("event_date")}


def _convert_pm_row(r: dict) -> dict:
    return {"vin": r.get("vin"), "task_code": r.get("task_code"),
            "status": r.get("status"), "data_as_of": r.get("data_as_of"),
            "next_due_date": r.get("next_due_date"),
            "next_due_miles": _to_int(r.get("next_due_miles")),
            "last_done_date": r.get("last_done_date"),
            "snapshot_date": r.get("snapshot_date"),
            "row_count": _to_int(r.get("row_count")),
            "copy_rows": _to_int(r.get("copy_rows"))}


def _convert_fault_row(r: dict) -> dict:
    return {"vin": r.get("vin"), "code": r.get("code"), "status": r.get("status"),
            "last_seen": r.get("last_seen"),
            "snapshot_date": r.get("snapshot_date"),
            "row_count": _to_int(r.get("row_count")),
            "copy_rows": _to_int(r.get("copy_rows"))}


def _convert_service_record_row(r: dict) -> dict:
    """Convert a per-record service_records row (FG24).

    parts_used and dtc_codes are ARRAY<VARCHAR> in Athena — returned as a string
    like '[oil_filter, oil 5w30]'; parsed to a Python list or None.
    """
    return {
        "vin": r.get("vin"),
        "service_id": r.get("service_id"),
        "service_date": r.get("service_date"),
        "service_type": r.get("service_type"),
        "outcome": r.get("outcome"),
        "parts_used": _parse_array_string(r.get("parts_used")),
        "dtc_codes": _parse_array_string(r.get("dtc_codes")),
        "per_vin_count": _to_int(r.get("per_vin_count")),
    }


def _convert_managed_vins_row(r: dict) -> dict:
    return {"vin": r.get("vin")}


_CONVERTERS = {
    "daily_usage": _convert_daily_usage_row,
    "energy_usage": _convert_energy_row,
    "tire_health": _convert_tire_row,
    "pm_status": _convert_pm_row,
    "faults": _convert_fault_row,
    "service_records": _convert_service_record_row,
    "managed_vins": _convert_managed_vins_row,
}

# ── 6b. out-of-range rejection rules (F-S14) ─────────────────────────────────

_RANGE_RULES: dict[str, list[tuple]] = {
    "energy_usage": [
        ("state_of_health_pct", 0.0, 100.0),
        ("end_soc_pct",          0.0, 100.0),
    ],
    "tire_health": [
        ("tread_depth_mm",  0.0, 20.0),
        ("pressure_psi_avg", 0.0, 100.0),
    ],
    "daily_usage": [
        ("total_miles", 0.0, None),  # only lower bound
    ],
}


def _apply_range_checks(raw: dict) -> dict:
    """Mutate raw in place: set out-of-range numeric values to None.

    Returns per-column rejection counts.  Rows are kept; only the offending
    field is nulled so downstream code (derive_odometer, derive_battery_*)
    treats it as missing.
    Also aggregates negative_rows counts from daily_usage into total_miles rejections.
    """
    rejected: dict[str, int] = {}
    for key, rules in _RANGE_RULES.items():
        for row in (raw.get(key) or []):
            for col, lo, hi in rules:
                v = row.get(col)
                if v is None:
                    continue
                if (lo is not None and v < lo) or (hi is not None and v > hi):
                    row[col] = None
                    rejected[col] = rejected.get(col, 0) + 1
    # W2: aggregate SQL-counted negative_rows from daily_usage
    for row in (raw.get("daily_usage") or []):
        nr = row.get("negative_rows")
        if nr:
            rejected["total_miles"] = rejected.get("total_miles", 0) + nr
    return rejected


# ── 7. ADP batch runner (F-S2) ────────────────────────────────────────────────

def _run_adp_batch(
    adp_stage: str,
    data_through: str,
    *,
    athena: object,
    workgroup: str,
    results_s3: str,
    max_rows: int = 100_000,
    sleep_fn=time.sleep,
    deadline: float = 600.0,
) -> tuple[dict, dict]:
    """Start all 6 ADP queries, then wait+fetch each.  Returns (raw, failed).

    raw maps product key → list[dict] (typed) | None.
    failed maps product key → True for any failed read.
    Timeout: stop_query_execution called; product marked as failed read.
    AthenaResultTooLargeError: product marked as failed read, no crash.
    """
    builders = {
        "daily_usage":    lambda: _daily_usage_sql(adp_stage, data_through),
        "energy_usage":   lambda: _energy_usage_sql(adp_stage, data_through),
        "tire_health":    lambda: _tire_health_sql(adp_stage, data_through),
        "pm_status":      lambda: _pm_status_sql(adp_stage, data_through),
        "faults":         lambda: _faults_sql(adp_stage, data_through),
        "service_records": lambda: _service_records_sql(adp_stage, data_through),
        "managed_vins":   lambda: _managed_vins_sql(adp_stage),
    }

    # Phase 1: Start all queries
    eids: dict[str, str | None] = {}
    for key, build in builders.items():
        try:
            sql, params = build()
            eids[key] = _athena_start(
                sql, athena=athena, workgroup=workgroup, results_s3=results_s3,
                execution_parameters=params,
            )
        except Exception as _exc:
            eids[key] = None
            _log_read_fail(key, _exc)

    # Phase 2: Wait + fetch each (shared deadline)
    deadline_at = time.monotonic() + deadline
    raw: dict = {}
    failed: dict = {}

    for key, eid in eids.items():
        if eid is None:
            raw[key] = None
            failed[key] = True
            continue
        try:
            remaining = max(0.001, deadline_at - time.monotonic())
            _athena_wait(eid, athena=athena, sleep_fn=sleep_fn, deadline=remaining)
            rows = _athena_fetch(eid, athena=athena, max_rows=max_rows)
            converter = _CONVERTERS.get(key, lambda r: r)
            raw[key] = [converter(r) for r in rows]
            failed[key] = False
            # Daily-copy reads (PM, faults): stale/missing marker → failed read
            if key in ("pm_status", "faults"):
                raw[key], failed[key] = _postprocess_daily_copy(raw[key], data_through,
                                                                source=key)
            if key == "faults" and not failed[key]:
                raw[key], failed[key] = _check_fault_rows(raw[key])
        except AthenaResultTooLargeError as _exc:
            raw[key] = None
            failed[key] = True
            _log_read_fail(key, _exc)
        except Exception as _exc:
            raw[key] = None
            failed[key] = True
            _log_read_fail(key, _exc)

    return raw, failed


def _postprocess_daily_copy(rows: list[dict], data_through: str,
                            source: str = "") -> tuple[list[dict] | None, bool]:
    """Apply the daily-copy rules after fetching (PM and faults read ADP's daily copies):
    - no rows (no marker) → failed read
    - marker snapshot_date < data_through → failed read (stale)
    - copy_rows != row_count (the marker's rows are gone or half-written) → failed read
    - row_count == 0 → empty list (success, no rows that day)
    - else: drop rows with vin=None; return remainder
    """
    def _fail(reason: str) -> tuple[None, bool]:
        print(f"vehicleSnapshot read failed source={source} reason={reason}", flush=True)
        return None, True

    if not rows:
        return _fail("no daily-copy marker")
    first = rows[0]
    snap_date = first.get("snapshot_date") or ""
    row_count = first.get("row_count")
    if snap_date < data_through:
        return _fail(f"stale daily-copy marker {snap_date} < dataThrough {data_through}")
    if row_count is None or first.get("copy_rows") != row_count:
        # F17 review C1: a marker whose rows are gone or half-written.
        return _fail(f"daily copy {snap_date} holds {first.get('copy_rows')} rows, "
                     f"marker says {row_count}")
    if row_count == 0:
        return [], False   # success, no tasks
    return [r for r in rows if r.get("vin") is not None], False


_FAULT_STATUSES = frozenset({"open", "cleared"})
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _check_fault_rows(rows: list[dict] | None) -> tuple[list[dict] | None, bool]:
    """Fail the fault read on the rows FI's reader refuses for the columns the job reads
    (F17 review S1): ``health_refresh.parse_fault`` refuses a status outside
    ``open``/``cleared``, an empty code and a missing or malformed ``last_seen``, and
    ``read_faults`` a duplicate (vin, code); FI then shows the faults as unavailable.
    The snapshot does the same rather than count around them. (FI also hides rows whose
    ``fleet_id`` isn't the car's registry fleet; the job reads no ``fleet_id``: a carried
    difference, recorded for 5.2.)
    """
    if rows is None:
        return None, True
    seen: set = set()
    for r in rows:
        key = (r.get("vin"), r.get("code"))
        reason = ("status" if r.get("status") not in _FAULT_STATUSES
                  else "code" if not r.get("code")
                  else "last_seen" if not _ISO_DATE.fullmatch(str(r.get("last_seen") or ""))
                  else "duplicate (vin, code)" if key in seen else None)
        if reason:
            print(f"vehicleSnapshot read failed source=faults reason=row FI refuses: {reason}",
                  flush=True)
            return None, True
        seen.add(key)
    return rows, False




# ── 5. non-ADP readers (bounded DDB scan per table per run) ──────────────────

_FI_QUEUE_MAX_PAGES = 500  # F-S13: page cap for by_fleet queries


def _fi_fleet_findings(findings_table: object, fleet_id: str) -> tuple[list, bool]:
    """Query by_fleet for booking findings; page up to _FI_QUEUE_MAX_PAGES.

    Applies FilterExpression and ProjectionExpression to reduce transfer size.
    Returns (items, True) on success; (None, False) on error or page cap.
    """
    kw: dict = {
        "IndexName": "by_fleet",
        "KeyConditionExpression": "#pk = :pk",
        "ExpressionAttributeNames": {"#pk": "fleet_id", "#sc": "scope"},
        "ExpressionAttributeValues": {
            ":pk": fleet_id,
            ":k1": "book_fleet_service",
            ":k2": "book_recall_service",
        },
        "FilterExpression": "recommended_action.action_kind IN (:k1, :k2)",
        "ProjectionExpression": "finding_id, fleet_id, recommended_action, #sc, expires_at",
    }
    items: list = []
    pages = 0
    while True:
        try:
            resp = findings_table.query(**kw)
        except Exception:
            return None, False
        pages += 1
        items.extend(
            r for r in (resp.get("Items") or [])
            if isinstance(r, dict) and r.get("fleet_id") == fleet_id
        )
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items, True
        if pages >= _FI_QUEUE_MAX_PAGES:
            return None, False
        kw["ExclusiveStartKey"] = lek


def _fi_fleet_actions(actions_table: object, fleet_id: str) -> tuple[list, bool]:
    """Query by_fleet for actions; page up to _FI_QUEUE_MAX_PAGES.

    Returns (items, True) on success; (None, False) on error or page cap.
    """
    kw: dict = {
        "IndexName": "by_fleet",
        "KeyConditionExpression": "#pk = :pk",
        "ExpressionAttributeNames": {"#pk": "fleet_id", "#st": "status"},
        "ExpressionAttributeValues": {":pk": fleet_id},
        "ProjectionExpression": "action_id, fleet_id, decision, #st, audit_trail, updated_at, created_at",
    }
    items: list = []
    pages = 0
    while True:
        try:
            resp = actions_table.query(**kw)
        except Exception:
            return None, False
        pages += 1
        items.extend(
            r for r in (resp.get("Items") or [])
            if isinstance(r, dict) and r.get("fleet_id") == fleet_id
        )
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items, True
        if pages >= _FI_QUEUE_MAX_PAGES:
            return None, False
        kw["ExclusiveStartKey"] = lek


def read_fi_queue_items(
    fleet_ids: list,
    *,
    findings_table: object,
    actions_table: object,
    now: object,
) -> list[dict] | None:
    """Read FI booking items per VIN for the given fleets.

    Per fleet: page by_fleet index for booking findings and actions.
    For each book_fleet_service / book_recall_service Finding with scope.vin,
    emit {vin, action_kind, status=queue_status(...)[0]}.
    Returns None on any page-cap or query error (failed read).
    decision_id, _DECISIONS, queue_status stay fi_action_queue's own.
    """
    _BOOKING_KINDS = frozenset({"book_fleet_service", "book_recall_service"})
    items: list[dict] = []
    for fleet_id in fleet_ids:
        findings, ok = _fi_fleet_findings(findings_table, fleet_id)
        if not ok:
            return None
        actions, ok = _fi_fleet_actions(actions_table, fleet_id)
        if not ok:
            return None
        by_id = {
            a["action_id"]: a
            for a in actions
            if isinstance(a, dict) and a.get("decision") in _fiq._DECISIONS
        }
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            rec = finding.get("recommended_action")
            if not isinstance(rec, dict):
                continue
            action_kind = rec.get("action_kind")
            if action_kind not in _BOOKING_KINDS:
                continue
            scope = finding.get("scope")
            if not isinstance(scope, dict):
                continue
            vin = scope.get("vin")
            if not vin:
                continue
            fid = finding.get("finding_id") or ""
            action = by_id.get(_fiq.decision_id(fid))
            status = _fiq.queue_status(finding, action, now)[0]
            items.append({"vin": vin, "action_kind": action_kind, "status": status})
    return items


_DMS_COMPLETED_STATUSES = frozenset({"Ready", "Delivered", "Invoiced"})


def _iso_to_date_str(v: str | None) -> str | None:
    """Extract YYYY-MM-DD from an ISO date or timestamp; None if v is None or unparsable."""
    if v is None:
        return None
    import datetime as _dt
    try:
        part = str(v)[:10]
        _dt.date.fromisoformat(part)   # validates the date part
        return part
    except (ValueError, TypeError):
        return None


def _normalize_completed_dates(raw: dict) -> dict:
    """Mutate raw in place: normalize DMS closed_at and CMS serviceDate to YYYY-MM-DD.

    Rows with a non-None but unparsable date are dropped (not kept).
    Returns per-source dropped row counts (keys: 'dms_date', 'cms_date').
    """
    dropped: dict[str, int] = {}

    dms = raw.get("dms_ros")
    if dms is not None:
        kept = []
        for row in dms:
            ca = row.get("closed_at")
            norm = _iso_to_date_str(ca)
            if ca is not None and norm is None:
                dropped["dms_date"] = dropped.get("dms_date", 0) + 1
                continue
            kept.append({**row, "closed_at": norm})
        raw["dms_ros"] = kept

    cms = raw.get("cms_svc_history")
    if cms is not None:
        kept = []
        for row in cms:
            sd = row.get("serviceDate")
            norm = _iso_to_date_str(sd)
            if sd is not None and norm is None:
                dropped["cms_date"] = dropped.get("cms_date", 0) + 1
                continue
            kept.append({**row, "serviceDate": norm})
        raw["cms_svc_history"] = kept

    return dropped


def read_dms_repair_orders(*, dms_table: object) -> list[dict] | None:
    """Scan DMS repair-orders; return only Ready/Delivered/Invoiced rows.

    Projects ro_id, vehicle_vin, status, closed_at, updated_at.
    closed_at falls back to updated_at when not set (Invoiced rows often lack closed_at).
    These three statuses match ADP's _CLOSED_STATUSES convention (fleet_health, PM views).
    """
    try:
        items: list[dict] = []
        kw: dict = {
            "ProjectionExpression": "ro_id, vehicle_vin, #st, closed_at, updated_at",
            "ExpressionAttributeNames": {"#st": "status"},
        }
        while True:
            resp = dms_table.scan(**kw)
            items.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
            kw["ExclusiveStartKey"] = lek
        result = []
        for row in items:
            if row.get("status") not in _DMS_COMPLETED_STATUSES:
                continue
            ca = row.get("closed_at") or row.get("updated_at")
            result.append({
                "ro_id": row.get("ro_id"),
                "vehicle_vin": row.get("vehicle_vin"),
                "status": row.get("status"),
                "closed_at": ca,
            })
        return result
    except Exception:
        return None


def read_cms_service_history(*, svc_table: object) -> list[dict] | None:
    """Scan CMS service-history; return only COMPLETED rows.

    Projects vehicleId, serviceDate, status, category, serviceId, provenance —
    driver notes and symptoms are not read (constraint: no free text from
    complaint or notes fields).
    FG24: adds category so derive_service can use it as the 'type' in recent
    items (decisions.md 2026-10-26 ~19:55Z). category is null when not present.
    Task 1.2 (spec § D): adds serviceId and provenance so derive_service can
    identify writer rows (provenance "dms_repair_order") and dedup against the
    DMS repair-order list.
    Case-insensitive status comparison matches ADP convention.
    """
    try:
        items: list[dict] = []
        kw: dict = {
            "ProjectionExpression": "vehicleId, serviceDate, #st, category, serviceId, provenance",
            "ExpressionAttributeNames": {"#st": "status"},
        }
        while True:
            resp = svc_table.scan(**kw)
            items.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
            kw["ExclusiveStartKey"] = lek
        return [r for r in items if str(r.get("status", "")).upper() == "COMPLETED"]
    except Exception:
        return None


def _call_reader(readers: dict, key: str) -> tuple[list[dict] | None, bool]:
    """Call readers[key](); return (result, failed).

    A None return is treated as a failed read (same as an exception).
    Logs one line per failure.
    """
    fn = readers.get(key)
    if fn is None:
        return None, True
    try:
        result = fn()
        if result is None:
            _log_read_fail(key, RuntimeError("reader returned None"))
            return None, True  # explicit None = failed read
        return result, False
    except Exception as _exc:
        _log_read_fail(key, _exc)
        return None, True


def _group_by_vin(rows: list[dict] | None, vin_key: str = "vin") -> dict[str, list[dict]]:
    """Group rows by vin_key; None input → empty dict (failed read)."""
    out: dict[str, list[dict]] = {}
    if rows is None:
        return out
    for row in rows:
        k = row.get(vin_key)
        if k is not None:
            out.setdefault(k, []).append(row)
    return out


def _build_snapshot_item(car: dict, data_through: str, data: dict, failed: dict,
                          *, run_date: str = "", computed_at: str = "") -> dict:
    """Build one snapshot dict from a managed car record and product data."""
    from decimal import Decimal
    from services.vehicle_snapshot.derive import (
        latest_energy_row,
        derive_odometer,
        derive_battery_age,
        derive_battery_health,
        derive_battery_charge,
        derive_service,
        derive_faults,
    )
    sf = car.get("startingFacts") or {}
    vin = car.get("vin")
    vid = car.get("vehicleId")

    start_mi = float(sf.get("startOdometerMi")) if sf.get("startOdometerMi") is not None else None
    isd = sf.get("inServiceDate")

    # daily_usage is now one row per VIN (total_miles, last_date) — typed by the reader.
    # Pass a single row {usage_date, miles_driven} to derive_odometer.
    # If total_miles is None (NULL SUM or all-negative VIN), force null odometer.
    daily_agg = (data.get("daily_usage") or {}).get(vin, [])
    _odo_start_mi = start_mi  # may be overridden below
    if daily_agg:
        row = daily_agg[0]
        last_date = row.get("last_date")
        total_miles = row.get("total_miles")
        if total_miles is not None and last_date is not None:
            daily = [{"usage_date": last_date, "miles_driven": total_miles}]
        elif total_miles is None:
            # NULL SUM (all-negative or truly no miles) → null odometer
            daily = []
            _odo_start_mi = None  # forces derive_odometer to return null
        else:
            daily = []
    else:
        daily = []

    energy_rows = (data.get("energy_usage") or {}).get(vin, [])
    energy_row = latest_energy_row(energy_rows) if energy_rows else None

    # Tires: latest row per position for this VIN (already one per position from reader)
    tire_rows = (data.get("tire_health") or {}).get(vin, [])
    tires = _build_tires(tire_rows)

    fault_rows: list | None = (
        None if failed.get("faults")
        else data["faults"].get(vin, [])
    )
    pm_rows_val: list | None = (
        None if failed.get("pm_status")
        else data["pm_status"].get(vin, [])
    )
    avx_items_val: list | None = (
        None if failed.get("avx_actions")
        else data["avx_actions"].get(vin, [])
    )
    svc_agg = (
        None if failed.get("service_records")
        else (data.get("service_records") or {}).get(vin, [])
    )
    if svc_agg is None:
        svc_recs_val = None
    else:
        # FG24: svc_agg is now a list of per-record dicts (not a single aggregate row).
        # pass through directly; derive_service reads per_vin_count from rows[0] if present.
        svc_recs_val = svc_agg
    dms_ros_val: list | None = (
        None if failed.get("dms_ros")
        else data["dms_ros"].get(vin, [])
    )
    cms_sh_val: list | None = (
        None if failed.get("cms_svc_history")
        else data["cms_svc_history"].get(vid, [])
    )

    def _null_asof_when_null_value(block: dict) -> dict:
        """S1: if value is None, set asOf to None (pinned item contract)."""
        if isinstance(block, dict) and block.get("value") is None and block.get("asOf") is not None:
            return {**block, "asOf": None}
        return block

    return {
        "vehicleId": vid,
        "vin": vin,
        "schemaVersion": 1,
        "runDate": run_date,
        "dataThrough": data_through,
        "computedAt": computed_at,
        "dataSource": car.get("dataSource"),
        "odometer": _null_asof_when_null_value(derive_odometer(_odo_start_mi, daily, isd)),
        "batteryAge": _null_asof_when_null_value(derive_battery_age(isd, energy_row) if isd else {"value": None, "asOf": None, "basis": "history"}),
        "batteryHealth": _null_asof_when_null_value(derive_battery_health(energy_row)),
        "batteryCharge": _null_asof_when_null_value(derive_battery_charge(energy_row)),
        "tires": tires,
        "service": derive_service(pm_rows_val, avx_items_val, svc_recs_val, dms_ros_val, cms_sh_val),
        "faults": derive_faults(fault_rows),
    }


def _build_tires(tire_rows: list[dict]) -> dict:
    """Build tires snapshot dict from latest row per position.

    Returns {asOf, basis, positions: {pos: {treadDepthMm, pressurePsi, wearCategory, needsReplacement, asOf}}}.
    """
    latest: dict[str, dict] = {}
    for row in (tire_rows or []):
        pos = row.get("tire_position")
        event_date = row.get("event_date")
        if pos and (pos not in latest or
                    (event_date or "") > (latest[pos].get("event_date") or "")):
            latest[pos] = row
    # Map positions to snapshot format
    positions = {}
    all_dates = []
    for pos, row in latest.items():
        ed = row.get("event_date")
        if ed:
            all_dates.append(ed)
        positions[pos] = {
            "treadDepthMm": row.get("tread_depth_mm"),
            "pressurePsi":  row.get("pressure_psi_avg"),
            "wearCategory": row.get("wear_category"),
            "needsReplacement": row.get("needs_replacement"),
            "asOf": ed,
        }
    as_of = max(all_dates) if all_dates else None
    return {"asOf": as_of, "basis": "history", "positions": positions}


def run(data_through: str, adp_batch: tuple, readers: dict, writer: object,
        *, now=None) -> dict:
    """Orchestrate one snapshot run.

    adp_batch: (raw_dict, failed_dict) from _run_adp_batch (injectable for tests).
    readers["cars"] → list of managed-car dicts (from CMS vehicles table).
    Non-ADP reader keys (avx_actions, dms_ros, cms_svc_history) → callable.
    now: datetime (UTC); defaults to datetime.now(timezone.utc) if not provided.
    writer(items) → int (count of items written, after BatchWriteItem retry).
    Returns {cars, written, failed_reads, rejected_counts, excluded_cars}.
    """
    import datetime as _dt
    if now is None:
        now = _dt.datetime.now(_dt.timezone.utc)
    run_date = now.date().isoformat()
    computed_at = now.isoformat(timespec="seconds").replace("+00:00", "Z")

    try:
        cars = readers.get("cars", lambda: [])() or []
    except Exception as _exc:
        _log_read_fail("cars", _exc)
        _log_report(cars=0, written=0, failed_reads={"cars": True},
                    rejected_counts={}, data_through=data_through, excluded_cars=0)
        raise
    n_cars = len(cars)
    fleet_ids = sorted({c.get("fleetId") for c in cars if c.get("fleetId")})

    # Collect raw rows and failed flags.
    raw: dict[str, list[dict] | None] = {}
    failed: dict[str, bool] = {}

    adp_raw, adp_failed = adp_batch
    rejected_counts = _apply_range_checks(adp_raw)   # F-S14: null out-of-range values
    # S8 (FG24 update): unparsable per_vin_count → failed read for service_records.
    # Old SQL had a 'count' column; new SQL has per_vin_count (window function).
    svc_rows = adp_raw.get("service_records")
    if svc_rows and any(r.get("per_vin_count") is None for r in svc_rows):
        _log_read_fail("service_records", ValueError("unparsable per_vin_count in service_records row"))
        adp_failed["service_records"] = True
        adp_raw["service_records"] = None
    raw.update(adp_raw)
    for k, v in adp_failed.items():
        if v:
            failed[k] = True

    # Non-ADP readers: dms_ros and cms_svc_history (no extra args).
    for key in _NON_ADP_KEYS:
        result, is_failed = _call_reader(readers, key)
        raw[key] = result
        if is_failed:
            failed[key] = True

    # avx_actions reader takes fleet_ids (by_fleet index, not Scan).
    _avx_fn = readers.get("avx_actions")
    if _avx_fn is None:
        raw["avx_actions"] = None
        failed["avx_actions"] = True
    else:
        try:
            _avx_result = _avx_fn(fleet_ids)
            if _avx_result is None:
                _log_read_fail("avx_actions", RuntimeError("reader returned None"))
                raw["avx_actions"] = None
                failed["avx_actions"] = True
            else:
                raw["avx_actions"] = _avx_result
        except Exception as _exc:
            _log_read_fail("avx_actions", _exc)
            raw["avx_actions"] = None
            failed["avx_actions"] = True

    # F-S15: normalize DMS/CMS completed dates to YYYY-MM-DD; drop unparsable rows.
    date_dropped = _normalize_completed_dates(raw)
    for k, v in date_dropped.items():
        rejected_counts[k] = rejected_counts.get(k, 0) + v

    # W3: drop DMS and CMS completed rows dated after data_through (D-S2).
    # FI open items are the queue as of computedAt — they have no historical form.
    if raw.get("dms_ros") is not None:
        raw["dms_ros"] = [r for r in raw["dms_ros"]
                          if (r.get("closed_at") or "") <= data_through]
    if raw.get("cms_svc_history") is not None:
        raw["cms_svc_history"] = [r for r in raw["cms_svc_history"]
                                   if (r.get("serviceDate") or "") <= data_through]

    # F-S12: end-of-run report line (always emitted).
    # D-S1: no write when any read failed or car list is empty.
    if not cars or failed:
        _log_report(cars=n_cars, written=0, failed_reads=failed,
                    rejected_counts=rejected_counts, data_through=data_through,
                    excluded_cars=0)
        return {"cars": n_cars, "written": 0, "failed_reads": failed,
                "rejected_counts": rejected_counts, "excluded_cars": 0}

    # W4: filter cars to those in managed_vins; count excluded
    managed_vin_set = {r.get("vin") for r in (raw.get("managed_vins") or []) if r.get("vin")}
    excluded_cars_list = [c for c in cars if c.get("vin") not in managed_vin_set]
    cars = [c for c in cars if c.get("vin") in managed_vin_set]
    n_excluded = len(excluded_cars_list)
    if n_excluded:
        print(f"vehicleSnapshot excluded {n_excluded} cars not in managed_vins tier", flush=True)

    # Group by vin/vehicle_vin.
    data: dict[str, dict] = {
        "daily_usage":    _group_by_vin(raw.get("daily_usage"), "vin"),
        "energy_usage":   _group_by_vin(raw.get("energy_usage"), "vin"),
        "tire_health":    _group_by_vin(raw.get("tire_health"), "vin"),
        "pm_status":      _group_by_vin(raw.get("pm_status"), "vin"),
        "faults":         _group_by_vin(raw.get("faults"), "vin"),
        "service_records": _group_by_vin(raw.get("service_records"), "vin"),
        "avx_actions":    _group_by_vin(raw.get("avx_actions"), "vin"),
        "dms_ros":        _group_by_vin(raw.get("dms_ros"), "vehicle_vin"),
        "cms_svc_history": _group_by_vin(raw.get("cms_svc_history"), "vehicleId"),
    }

    # Count cars whose odometer will be null (total_miles is None after range checks).
    if not failed.get("daily_usage"):
        odometer_nulled = sum(
            1 for car in cars
            for rows in [data["daily_usage"].get(car.get("vin"), [])]
            if rows and rows[0].get("total_miles") is None
        )
        if odometer_nulled:
            rejected_counts["odometerNulled"] = (
                rejected_counts.get("odometerNulled", 0) + odometer_nulled
            )

    items = [_build_snapshot_item(car, data_through, data, failed,
                                   run_date=run_date, computed_at=computed_at)
             for car in cars]
    written = writer(items) if items else 0
    _log_report(cars=n_cars, written=written, failed_reads=failed,
                rejected_counts=rejected_counts, data_through=data_through,
                excluded_cars=n_excluded)
    return {"cars": n_cars, "written": written, "failed_reads": failed,
            "rejected_counts": rejected_counts, "excluded_cars": n_excluded}


# ── 7. writer factory: BatchWriteItem with UnprocessedItems retry ─────────────

def _float_to_decimal(v: object) -> object:
    """Recursively convert Python floats to Decimal; leave None and other types unchanged."""
    from decimal import Decimal as _D
    if isinstance(v, float):
        return _D(str(v))
    if isinstance(v, dict):
        return {k: _float_to_decimal(vv) for k, vv in v.items()}
    if isinstance(v, list):
        return [_float_to_decimal(vv) for vv in v]
    return v


_BATCH_WRITE_MAX_RETRIES = 8  # S3: cap to prevent infinite retry under throttling


def _batch_write(items: list[dict], *, ddb_client: object, table_name: str,
                 batch_size: int = 25) -> int:
    """Write items via BatchWriteItem; retry UnprocessedItems up to 8 consecutive rounds.

    Items are serialized via TypeSerializer so Python-native values (Decimal,
    str, nested dicts) are converted to DynamoDB AttributeValues.
    Floats are converted to Decimal before serialization (TypeSerializer rejects floats).
    Raises RuntimeError with remaining count after 8 consecutive rounds with no progress.
    Backoff resets to 0 after any round that writes at least one item.
    """
    from boto3.dynamodb.types import TypeSerializer as _TS
    _ts = _TS()
    pending = [
        {"PutRequest": {"Item": {k: _ts.serialize(_float_to_decimal(v))
                                 for k, v in item.items()}}}
        for item in items
    ]
    written = 0
    backoff = 0.0
    no_progress = 0  # consecutive rounds with zero items written (Sg3)
    while pending:
        chunk, pending = pending[:batch_size], pending[batch_size:]
        resp = ddb_client.batch_write_item(RequestItems={table_name: chunk})
        unproc = resp.get("UnprocessedItems", {}).get(table_name, [])
        chunk_written = len(chunk) - len(unproc)
        written += chunk_written
        if unproc:
            if chunk_written:
                no_progress = 0  # made progress this round; reset consecutive counter
                backoff = 0.0    # reset backoff so partial-progress rounds don't compound
            else:
                no_progress += 1
                if no_progress > _BATCH_WRITE_MAX_RETRIES:
                    remaining = len(unproc) + len(pending)
                    raise RuntimeError(
                        f"BatchWriteItem UnprocessedItems after {_BATCH_WRITE_MAX_RETRIES} "
                        f"consecutive rounds with no progress; {remaining} items not written"
                    )
            pending = unproc + pending
            backoff = min(backoff * 2 if backoff else 0.1, 4.0)
            time.sleep(backoff)
        else:
            no_progress = 0
    return written


def _make_writer(ddb_client: object, table_name: str, *, batch_size: int = 25):
    """Return a writer callable: items → count written, with UnprocessedItems retry."""
    def writer(items: list[dict]) -> int:
        return _batch_write(items, ddb_client=ddb_client, table_name=table_name,
                            batch_size=batch_size)
    return writer


# ── 8. handler ────────────────────────────────────────────────────────────────

import json as _json
import os as _os


def _log_read_fail(source: str, exc: Exception) -> None:
    """Print one log line for a failed read. Never includes row values or VINs."""
    msg = str(exc)[:300]
    print(f"vehicleSnapshot read failed source={source} "
          f"reason={type(exc).__name__}: {msg}", flush=True)


def _log_report(*, cars: int, written: int, failed_reads: dict,
                rejected_counts: dict, data_through: str,
                excluded_cars: int = 0) -> None:
    """Print the end-of-run summary line. Never includes row values or VINs."""
    failed_keys = sorted(k for k, v in failed_reads.items() if v)
    print(f"vehicleSnapshot report cars={cars} written={written} "
          f"failed={failed_keys} rejected={rejected_counts} "
          f"excludedCars={excluded_cars} dataThrough={data_through}", flush=True)


def _emit_metrics(*, stage: str, cars: int, written: int,
                  failed_reads: dict[str, bool],
                  excluded_cars: int = 0) -> None:
    """Print one CloudWatch EMF record. Never raises."""
    import time as _time
    try:
        n_failed = sum(1 for v in failed_reads.values() if v)
        record = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": "CMS/VehicleSnapshot",
                    "Dimensions": [["Stage"]],
                    "Metrics": [
                        {"Name": "CarsWritten", "Unit": "Count"},
                        {"Name": "FailedReads", "Unit": "Count"},
                        {"Name": "ExcludedCars", "Unit": "Count"},
                    ],
                }],
            },
            "Stage": stage,
            "CarsWritten": written,
            "FailedReads": n_failed,
            "ExcludedCars": excluded_cars,
        }
        print(_json.dumps(record, separators=(",", ":")), flush=True)
    except Exception:
        pass


def _build_clients() -> dict:
    """Build boto3 clients from environment. Lazy-imported to avoid import-time AWS calls."""
    import boto3 as _boto3
    stage = _os.environ["STAGE"]
    region = _os.environ.get("AWS_DEFAULT_REGION", "us-west-2")
    adp_region = _os.environ.get("ADP_REGION", "us-east-1")
    vehicles_table = _os.environ["VEHICLES_TABLE_NAME"]
    snapshot_table = _os.environ["SNAPSHOT_TABLE_NAME"]
    svc_history_table_name = _os.environ["SERVICE_HISTORY_TABLE_NAME"]
    avx_findings_table_name = _os.environ["AVX_FINDINGS_TABLE_NAME"]
    avx_actions_table_name = _os.environ["AVX_ACTIONS_TABLE_NAME"]
    dms_ro_table_name = _os.environ["DMS_REPAIR_ORDERS_TABLE_NAME"]
    ddb_resource = _boto3.resource("dynamodb", region_name=region)
    ddb_client = _boto3.client("dynamodb", region_name=region)
    athena = _boto3.client("athena", region_name=adp_region)
    return {
        "stage": stage,
        "vehicles_table": ddb_resource.Table(vehicles_table),
        "snapshot_table_name": snapshot_table,
        "ddb_client": ddb_client,
        "athena": athena,
        "workgroup": _os.environ["ATHENA_WORKGROUP"],
        "results_s3": _os.environ["ATHENA_OUTPUT_LOC"],
        "adp_stage": _os.environ["ADP_STAGE"],
        "svc_history_table": ddb_resource.Table(svc_history_table_name),
        "avx_findings_table": ddb_resource.Table(avx_findings_table_name),
        "avx_actions_table": ddb_resource.Table(avx_actions_table_name),
        "dms_ro_table": ddb_resource.Table(dms_ro_table_name),
    }


def handler(event: dict, context: object) -> dict:
    """Lambda entry point. Raises on 0 cars written or any failed read.

    Event: {} or {"dataThrough": "YYYY-MM-DD"}.  dataThrough must be ≤ yesterday (UTC);
    missing or empty → yesterday.  Validated before any client is built.
    """
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    yesterday = (now.date() - _dt.timedelta(days=1)).isoformat()

    raw_dt = (event or {}).get("dataThrough") or None  # treat "" same as missing
    if raw_dt is not None:
        data_through = _dt.date.fromisoformat(str(raw_dt)).isoformat()
        if data_through > yesterday:
            raise ValueError(
                f"dataThrough {data_through!r} must be ≤ yesterday ({yesterday})"
            )
    else:
        data_through = yesterday

    clients = _build_clients()
    stage = clients["stage"]
    adp_stage = clients["adp_stage"]
    workgroup = clients["workgroup"]
    results_s3 = clients["results_s3"]
    athena = clients["athena"]
    vehicles_table = clients["vehicles_table"]
    snapshot_table_name = clients["snapshot_table_name"]
    ddb_client = clients["ddb_client"]
    svc_history_table = clients["svc_history_table"]
    avx_findings_table = clients["avx_findings_table"]
    avx_actions_table = clients["avx_actions_table"]
    dms_ro_table = clients["dms_ro_table"]

    adp_raw, adp_failed = _run_adp_batch(
        adp_stage=adp_stage, data_through=data_through,
        athena=athena, workgroup=workgroup, results_s3=results_s3,
    )

    readers = {
        "cars":            lambda: scan_managed_cars(vehicles_table),
        "avx_actions":     lambda fleet_ids: read_fi_queue_items(
            fleet_ids,
            findings_table=avx_findings_table,
            actions_table=avx_actions_table,
            now=now,
        ),
        "dms_ros":         lambda: read_dms_repair_orders(dms_table=dms_ro_table),
        "cms_svc_history": lambda: read_cms_service_history(svc_table=svc_history_table),
    }
    writer = _make_writer(ddb_client, snapshot_table_name)

    result = run(data_through, (adp_raw, adp_failed), readers, writer, now=now)
    _emit_metrics(stage=stage, cars=result["cars"], written=result["written"],
                  failed_reads=result["failed_reads"],
                  excluded_cars=result.get("excluded_cars", 0))

    if result["written"] == 0 or result["failed_reads"]:
        raise RuntimeError(
            f"Snapshot run incomplete: cars={result['cars']} "
            f"written={result['written']} failed={list(result['failed_reads'])}"
        )
    return result
