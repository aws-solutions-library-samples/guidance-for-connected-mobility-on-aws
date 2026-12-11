# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pure planning and SQL helpers for the quality-agent SOVD-reads pattern sample.

No boto3 / AWS imports.  All functions are pure — inputs determine outputs.

A sibling module (vehicle_reads.py) consumes these functions; both repos
(AVX and CMS) pin the same rank test-vector from facts.md.
"""
from __future__ import annotations

import collections
import hashlib
import re
from datetime import datetime, timezone
from typing import Any

# ---------------------------------------------------------------------------
# Validation regexes
# ---------------------------------------------------------------------------

_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
_FAMILY_RE = re.compile(r"^[A-Z][0-9A-Z]{1,4}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9 _-]{1,40}$")
_STAGE_RE = re.compile(r"^[a-z0-9-]{1,20}$")
_RUN_ID_RE = re.compile(r"^[a-z0-9-]{8,64}$")

# ---------------------------------------------------------------------------
# Online-window constant
# (matches services/fleet_intelligence/internal_diagnostic_reads._ONLINE_WINDOW_SECONDS)
# ---------------------------------------------------------------------------

_ONLINE_WINDOW_SECONDS: int = 10 * 60  # 600 s

# ---------------------------------------------------------------------------
# Onboard classification constants
# (mirrors simulation_lambda._SIM_VALID_DATA_SOURCES / _sim_is_cloud_telemetry)
# ---------------------------------------------------------------------------

_SIM_VALID_DATA_SOURCES: frozenset[str] = frozenset({
    "vehicle-telemetry", "cloud-telemetry", "onboard-fwe", "cloud-oem1",
})
_SIM_CLOUD_DATA_SOURCES: frozenset[str] = frozenset({"cloud-telemetry", "cloud-oem1"})

# ---------------------------------------------------------------------------
# Demo fleet IDs (from internal_diagnostic_reads.DEMO_FLEET_IDS; never from env/config)
# ---------------------------------------------------------------------------

_DEMO_FLEET_IDS: frozenset[str] = frozenset({
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
})

# ---------------------------------------------------------------------------
# P0-class codes (spec D10 — any affected car holding one is skipped)
# ---------------------------------------------------------------------------

_P0_CODES: frozenset[str] = frozenset({
    "B0001_FIRE", "C1234", "P0217", "P0520", "P0700",
    "P0A80", "U3000", "U3000_CRASH", "B0001",
})

# ---------------------------------------------------------------------------
# ECU tables — copied from simulation_lambda.py _ECU_BY_NUMBER, _ECU_PREFIX_DEFAULT,
# _ECU_CODE_OVERRIDE.  Test pins parity via ast.parse (no import of that file).
# ---------------------------------------------------------------------------

#: ECU number → {name, req, resp, target}  (matches UDS responder address map)
_ECU_BY_NUMBER: dict[int, dict] = {
    1: {"name": "ECU_BRAKE",      "req": "0x7E0",      "resp": "0x7E8",      "target": 1},
    2: {"name": "ECU_ENGINE",     "req": "0x7E1",      "resp": "0x7E9",      "target": 2},
    3: {"name": "ECU_POWERTRAIN", "req": "0x7E2",      "resp": "0x7EA",      "target": 3},
    4: {"name": "ECU_PCM",        "req": "0x7E3",      "resp": "0x7EB",      "target": 4},
    5: {"name": "ECU_COMM",       "req": "0x7E4",      "resp": "0x7EC",      "target": 5},
    6: {"name": "ECU_BATTERY_HV", "req": "0x7E5",      "resp": "0x7ED",      "target": 6},
    7: {"name": "ECU_BATTERY_12V","req": "0x7E6",      "resp": "0x7EE",      "target": 7},
    8: {"name": "ECU_EVAP",       "req": "0x7E7",      "resp": "0x7EF",      "target": 8},
    9: {"name": "ECU_BODY",       "req": "0x18DA09F1", "resp": "0x18DAF109", "target": 9},
}

#: SAE prefix → ECU number (default; overrides below take priority)
_ECU_PREFIX_DEFAULT: dict[str, int] = {
    "C": 1,  # Chassis      → ECU_BRAKE
    "P": 2,  # Powertrain   → ECU_ENGINE
    "U": 5,  # Network/comms→ ECU_COMM
    "B": 9,  # Body         → ECU_BODY
}

#: Code-specific overrides (8 entries per decisions.md)
_ECU_CODE_OVERRIDE: dict[str, int] = {
    "P0700": 3,  # ECU_POWERTRAIN
    "P0606": 4,  # ECU_PCM
    "P0607": 4,  # ECU_PCM
    "P0A80": 6,  # ECU_BATTERY_HV
    "P0562": 7,  # ECU_BATTERY_12V
    "P0620": 7,  # ECU_BATTERY_12V
    "P0442": 8,  # ECU_EVAP
    "P205B": 8,  # ECU_EVAP
}

# ---------------------------------------------------------------------------
# SQL templates (from AVX agents/fi_quality/readers.py)
# ---------------------------------------------------------------------------

#: identity_sql — build facts for affected VINs (AVX _AFFECTED_VINS_SQL)
_IDENTITY_TEMPLATE: str = """\
SELECT
    vbc.vin,
    vi.model,
    CAST(vi.model_year AS VARCHAR)             AS model_year,
    CAST(vi.manufacture_date AS VARCHAR)       AS build_month,
    vi.assembly_plant                          AS plant,
    vbc.component_id,
    vbc.supplier_id,
    vbc.supplier_lot,
    vbc.part_number
FROM adp_${stage}_engineering.vehicle_build_components vbc
JOIN adp_${stage}_vehicle_identity.vehicle_identity vi
    ON vbc.vin = vi.vin
WHERE vbc.vin IN (${vins})\
"""

#: open_codes_sql — per-VIN open fault codes matching the code family
_OPEN_CODES_TEMPLATE: str = """\
SELECT vin, code, severity_band
FROM adp_${stage}_fleet_health.vehicle_fault_status_daily
WHERE vin IN (${vins})
  AND snapshot_date = (
      SELECT MAX(snapshot_date)
      FROM adp_${stage}_fleet_health.vehicle_fault_status_daily
  )
  AND status = 'open'
  AND starts_with(code, '${family}')\
"""

#: control_sql base — byte-equal to AVX _CONTROL_CANDIDATES_SQL
_CONTROL_TEMPLATE: str = """\
SELECT
    vi.vin
FROM adp_${stage}_vehicle_identity.vehicle_identity vi
WHERE vi.model = '${model}'
  AND vi.model_year = ${model_year}
  AND vi.vin NOT IN (${excluded_vins})
  AND vi.vin IN (
      SELECT vin
      FROM adp_${stage}_fleet_recall.managed_vehicles
      WHERE snapshot_date = (
          SELECT MAX(snapshot_date)
          FROM adp_${stage}_fleet_recall.managed_vehicles
      )
  )${open_code_exclusion}\
"""

#: open-code exclusion clause — byte-equal to AVX _OPEN_CODE_EXCLUSION_SQL
_CONTROL_EXCLUSION_TEMPLATE: str = """
  AND vi.vin NOT IN (
      SELECT vin
      FROM adp_${stage}_fleet_health.vehicle_fault_status_daily
      WHERE snapshot_date = (
          SELECT MAX(snapshot_date)
          FROM adp_${stage}_fleet_health.vehicle_fault_status_daily
      )
        AND status = 'open'
        AND vin IS NOT NULL
        AND starts_with(code, '${code_family}')
  )"""

# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _validate_vins(vins: list[str]) -> None:
    if not vins:
        raise ValueError("vins must not be empty")
    for v in vins:
        if not _VIN_RE.fullmatch(v):
            raise ValueError(
                f"VIN {v!r} does not match ^[A-HJ-NPR-Z0-9]{{17}}$"
            )


def _safe_vin_list(vins: list[str]) -> str:
    """Return a SQL-safe 'VIN1', 'VIN2', … IN-clause literal."""
    _validate_vins(vins)
    return ", ".join(f"'{v}'" for v in vins)


def _is_online(vehicle_row: dict, now: datetime) -> bool:
    """True if connectionStatus==connected and lastSeenAt within 10 min of now.

    Mirrors services/fleet_intelligence/internal_diagnostic_reads._is_online.
    """
    if vehicle_row.get("connectionStatus") != "connected":
        return False
    last_seen_str = vehicle_row.get("lastSeenAt")
    if not isinstance(last_seen_str, str):
        return False
    try:
        last_seen = datetime.fromisoformat(last_seen_str)
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        now_utc = (
            now.replace(tzinfo=timezone.utc)
            if now.tzinfo is None
            else now.astimezone(timezone.utc)
        )
        age = (now_utc - last_seen.astimezone(timezone.utc)).total_seconds()
        return age <= _ONLINE_WINDOW_SECONDS
    except (ValueError, OverflowError):
        return False


def _row_is_onboard(row: dict) -> bool | None:
    """Classify Onboard / Offboard / unknown from the vehicle row.

    Mirrors simulation_lambda._vehicle_is_onboard classification logic,
    applied to the already-fetched vehicle row rather than via a DDB lookup.

    Returns:
        True  — dataSource is onboard-fwe or vehicle-telemetry
        False — dataSource is cloud-telemetry, cloud-oem1, or oem_source==oem1
        None  — dataSource absent or unrecognised (unclassifiable; treat as not onboard)
    """
    data_source = row.get("dataSource") or row.get("data_source")
    if isinstance(data_source, str) and data_source in _SIM_VALID_DATA_SOURCES:
        return data_source not in _SIM_CLOUD_DATA_SOURCES
    if row.get("oem_source") == "oem1":
        return False
    return None


def _resolve_ecu_from_code(code: str) -> int:
    """Return ECU number via override table then prefix derivation."""
    if code in _ECU_CODE_OVERRIDE:
        return _ECU_CODE_OVERRIDE[code]
    prefix = code[0].upper() if code else ""
    if prefix not in _ECU_PREFIX_DEFAULT:
        raise ValueError(
            f"DTC code {code!r} has unsupported prefix {prefix!r}; "
            "expected one of P, C, B, U"
        )
    return _ECU_PREFIX_DEFAULT[prefix]


# Regex matching exactly what encode_dtc (uds_dtc_responder.py) accepts:
# SAE category prefix (P/C/B/U, case-insensitive) followed by four hex digits.
# Using per-character validation avoids int(code[1:], 16) accepting '_', '-',
# and spaces as Python 3 numeric literal separators.
_DTC_ENCODABLE_RE = re.compile(r"^[PCBUpcbu][0-9A-Fa-f]{4}$")


def _is_dtc_encodable(code: str) -> bool:
    """True iff code is UDS-encodable: 5 chars, SAE prefix (P/C/B/U), 4 hex digits.

    Mirrors encode_dtc() in services/simulation/uds_dtc_responder.py exactly.
    Uses per-character hex validation rather than int(code[1:], 16) to reject
    Python numeric literal separators ('_', '-', spaces) that int() accepts.
    """
    return bool(_DTC_ENCODABLE_RE.fullmatch(code))


def _is_p0(code: str, severity_band: str) -> bool:
    """True if the code is P0-class: band=='p0', or code/base-before-_ in _P0_CODES.

    """
    if severity_band == "p0":
        return True
    base = code.split("_")[0]
    return code in _P0_CODES or base in _P0_CODES


def _coerce_rank(val: Any) -> int:
    """Cast candidate_rank to int (handles Decimal, str, int)."""
    try:
        return int(str(val))
    except (TypeError, ValueError):
        return -1


def _affected_skip_reason(
    vin: str,
    row: dict,
    open_codes: dict[str, list[dict]],
    polling_campaign_vins: Any,
    cert_vins: Any,
) -> str | None:
    """Return skip reason for an affected car, or None if eligible.

    Mirrors the refusal checks that _agent_start / provision_for_operator apply,
    so the plan rejects cars that apply would refuse before any AWS call is made.
    """
    if row.get("fleetId") not in _DEMO_FLEET_IDS:
        return "not_demo_fleet"
    if _row_is_onboard(row) is not True:
        return "not_onboard"
    if row.get("faultState") is not None:
        return "has_fault_state"
    if vin in polling_campaign_vins:
        return "in_polling_campaign"
    # Cert provisioning requires either an existing cert or a modelManifestName.
    if vin not in cert_vins and not row.get("modelManifestName"):
        return "no_model_manifest"
    # Agent start requires a usable location (fleetId + locationId in fleet-locations table).
    if not row.get("locationId"):
        return "no_location"
    for cr in open_codes.get(vin, []):
        if _is_p0(cr.get("code", ""), cr.get("severity_band", "")):
            return "p0_code"
    for cr in open_codes.get(vin, []):
        if not _is_dtc_encodable(cr.get("code", "")):
            return "non_encodable_code"
    return None


def _control_skip_reason(
    vin: str,
    row: dict,
    open_codes: dict[str, list[dict]],
    polling_campaign_vins: Any,
    cert_vins: Any,
) -> str | None:
    """Return skip reason for a control car, or None if eligible.

    Same apply-refusal mirrors as _affected_skip_reason, minus the fault-code checks.
    """
    if row.get("fleetId") not in _DEMO_FLEET_IDS:
        return "not_demo_fleet"
    if _row_is_onboard(row) is not True:
        return "not_onboard"
    if row.get("faultState") is not None:
        return "has_fault_state"
    if vin in polling_campaign_vins:
        return "in_polling_campaign"
    if vin not in cert_vins and not row.get("modelManifestName"):
        return "no_model_manifest"
    if not row.get("locationId"):
        return "no_location"
    if open_codes.get(vin):
        return "control_has_open_code"
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def rank_key(pg: str, vin: str) -> str:
    """Deterministic rank key for a (pattern_group_id, vin) pair.

    Key = sha256('{pg}:{vin}').hexdigest(), sort ascending for rank 1 → first.
    Both AVX and CMS pin the same test-vector from facts.md.
    """
    return hashlib.sha256(f"{pg}:{vin}".encode()).hexdigest()


def rank(pg: str, vins: list[str]) -> list[str]:
    """Return *vins* sorted by rank_key ascending (rank 1 = lowest key = index 0).

    """
    return sorted(vins, key=lambda v: rank_key(pg, v))


def newest_rank1_row(rows: list[dict]) -> dict | None:
    """Return the rank-1 row with the newest run_date, or None.

    "rank-1" means candidate_rank == 1 (int, Decimal, or str "1").
    "newest" means lexicographically greatest run_date (ISO-format sortable).
    """
    candidates = [
        r for r in rows
        if isinstance(r, dict) and _coerce_rank(r.get("candidate_rank")) == 1
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda r: str(r.get("run_date") or ""))


def affected_candidates(row: dict) -> list[str]:
    """Rank the affected VINs for a DDB pattern row.

    Deterministic: sort the VINs alphabetically before slicing to 50 so the
    sample is stable across runs regardless of storage order.

    """
    pg = row["pattern_group_id"]
    vins = row["affected_vins"]
    # Sort first (deterministic alphabetical), then cap at 50, then rank.
    stable = sorted(vins)[:50]
    return rank(pg, stable)


def identity_sql(stage: str, vins: list[str]) -> str:
    """SQL to read build identity for affected VINs (from AVX _AFFECTED_VINS_SQL).

    Validates all inputs; raises ValueError on invalid stage or VIN.
    """
    if not _STAGE_RE.fullmatch(stage):
        raise ValueError(
            f"stage {stage!r} is not valid (expected ^[a-z0-9-]{{1,20}}$)"
        )
    _validate_vins(vins)
    vin_literal = ", ".join(f"'{v}'" for v in vins[:50])
    return (
        _IDENTITY_TEMPLATE
        .replace("${stage}", stage)
        .replace("${vins}", vin_literal)
    )


def open_codes_sql(stage: str, vins: list[str], family: str) -> str:
    """SQL for the newest open fault codes of this code family, per VIN.

    Columns returned: vin, code, severity_band.
    Table: adp_{stage}_fleet_health.vehicle_fault_status_daily (newest snapshot).
    """
    if not _STAGE_RE.fullmatch(stage):
        raise ValueError(
            f"stage {stage!r} is not valid (expected ^[a-z0-9-]{{1,20}}$)"
        )
    _validate_vins(vins)
    if not _FAMILY_RE.fullmatch(family):
        raise ValueError(
            f"family {family!r} is not valid (expected ^[A-Z][0-9A-Z]{{1,4}}$)"
        )
    vin_literal = ", ".join(f"'{v}'" for v in vins[:50])
    return (
        _OPEN_CODES_TEMPLATE
        .replace("${stage}", stage)
        .replace("${vins}", vin_literal)
        .replace("${family}", family)
    )


def control_sql(
    stage: str,
    model: str,
    year: int,
    excluded: list[str],
    family: str,
) -> str:
    """SQL to read control candidate VINs.

    Byte-equal to AVX read_control_candidates rendering for the same inputs.
    *family* is optional (empty string → no open-code exclusion clause).

    Validates stage, model, year (must be int), excluded VINs, and family.
    """
    if not _STAGE_RE.fullmatch(stage):
        raise ValueError(f"stage {stage!r} is not valid")
    if not _MODEL_RE.fullmatch(model):
        raise ValueError(f"model {model!r} is not valid")
    if isinstance(year, bool) or not isinstance(year, int):
        raise ValueError("year must be an integer")
    for v in excluded:
        if not _VIN_RE.fullmatch(v):
            raise ValueError(f"excluded VIN {v!r} is not valid")
    if family and not _FAMILY_RE.fullmatch(family):
        raise ValueError(
            f"family {family!r} is not valid (expected ^[A-Z][0-9A-Z]{{1,4}}$)"
        )

    if excluded:
        exc_literal = _safe_vin_list(excluded[:50])
    else:
        exc_literal = "'__no_exclusion__'"

    sql = (
        _CONTROL_TEMPLATE
        .replace("${stage}", stage)
        .replace("${model}", model.replace("'", "''"))
        .replace("${model_year}", str(int(year)))
        .replace("${excluded_vins}", exc_literal)
    )

    if family:
        exclusion = (
            _CONTROL_EXCLUSION_TEMPLATE
            .replace("${stage}", stage)
            .replace("${code_family}", family)
        )
    else:
        exclusion = ""

    return sql.replace("${open_code_exclusion}", exclusion)


def modal_model_year(rows: list[dict]) -> tuple[str, int]:
    """Return the most common (model, model_year) pair in affected_vins rows.

    Counts one row per VIN (first occurrence wins), mirroring the dedup at
    AVX agents/fi_quality/job.py:826-839 before _affected_model_year (:942).
    Rows without a 'vin' key are included as-is (backward-compatible with
    test fixtures and rows where VIN is implicit from context).

    Ties: lower year wins, then alphabetical model name.
    Returns ("", 0) if no row has both fields.
    """
    seen_vins: set[str] = set()
    deduped: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        vin = str(row.get("vin") or "").strip()
        if vin:
            if vin not in seen_vins:
                seen_vins.add(vin)
                deduped.append(row)
            # else: duplicate VIN component row — skip; counted once per VIN
        else:
            # Row with no vin key: include as-is (backward-compat)
            deduped.append(row)

    counts: collections.Counter[tuple[str, int]] = collections.Counter()
    for row in deduped:
        if not isinstance(row, dict):
            continue
        model = str(row.get("model") or "").strip()
        try:
            year = int(str(row.get("model_year") or "").strip())
        except ValueError:
            continue
        if model and year:
            counts[(model, year)] += 1
    if not counts:
        return "", 0
    (model, year), _ = min(
        counts.items(),
        key=lambda kv: (-kv[1], kv[0][1], kv[0][0]),
    )
    return model, year


def build_fault_state(
    codes: list[str],
    *,
    set_at: str,
    request_id: str,
) -> dict:
    """Build the faultState shape that _set_faults writes to the vehicles table.

    ``eventIds`` is always [] (pattern-sample-online sets faults by code, not catalog event).
    ``setBy`` is always "pattern-sample-online".

    Raises ValueError if any code fails _is_dtc_encodable.

    """
    dtcs_by_ecu: dict[int, list[str]] = {}
    for code in codes:
        if not _is_dtc_encodable(code):
            raise ValueError(
                f"DTC code {code!r} is not UDS-encodable "
                "(must be 5 chars, SAE prefix P/C/B/U, 4-char hex body)"
            )
        ecu_num = _resolve_ecu_from_code(code)
        dtcs_by_ecu.setdefault(ecu_num, []).append(code)

    ecus: dict[str, dict] = {}
    for ecu_num, code_list in sorted(dtcs_by_ecu.items()):
        cfg = _ECU_BY_NUMBER[ecu_num]
        ecus[str(ecu_num)] = {
            "req": cfg["req"],
            "resp": cfg["resp"],
            "dtcs": code_list,
        }

    return {
        "ecus": ecus,
        "eventIds": [],
        "setAt": set_at,
        "setBy": "pattern-sample-online",
        "requestId": request_id,
    }


def plan(
    *,
    pattern_group_id: str,
    code_family: str,
    affected_ranked: list[str],
    controls_ranked: list[str],
    want_affected: int,
    want_controls: int,
    vehicles: dict[str, dict],
    cert_vins: Any,
    open_codes: dict[str, list[dict]],
    polling_campaign_vins: Any,
    running_agents: int,
    now: datetime,
    run_id: str,
) -> dict:
    """Walk ranked candidate lists and build an action plan.

    ``run_id`` is a per-apply identifier recorded in every fault_state.requestId.
    It must match ``^[a-z0-9-]{8,64}$``; raises ValueError otherwise.

    Returns:
        {
            "refused": bool,
            "cars": [{"vin", "role", "mint_certificate", "fault_codes",
                       "fault_state", "start_agent"}],
            "already_online": int,
            "skipped": [{"vin", "reason", "role"}],
            "agents_needed": int,
        }

    ``role`` is "affected" or "control" on every ``cars`` and ``skipped`` entry.
    ``fault_codes`` on affected cars is always a list (possibly []) — never None.
    ``fault_codes`` on control cars is always None.
    Codes are deduped (order kept) before build_fault_state.

    Pre-refuse:
      • want_affected > 10   mutant: cap_ge — using >= refuses at exactly 10
      • want_controls > 5
      • no affected_ranked

    Post-refuse (after walk):
      • running_agents + agents_needed > 10

    Online cars go to already_online (no actions, don't count toward want).
    Fault codes/state included for affected cars only; never for controls.
    """
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError(
            f"run_id {run_id!r} is not valid "
            "(must match ^[a-z0-9-]{8,64}$)"
        )

    _refused = {
        "refused": True, "cars": [], "already_online": 0,
        "skipped": [], "agents_needed": 0,
    }

    # Pre-refuse checks
    if want_affected > 10:
        return _refused
    if want_controls > 5:
        return _refused
    if not affected_ranked:
        return _refused

    cars: list[dict] = []
    already_online: int = 0
    skipped: list[dict] = []
    agents_needed: int = 0

    # Walk affected ranked list
    affected_got = 0
    for vin in affected_ranked:
        if affected_got >= want_affected:
            break
        row = vehicles.get(vin)
        if row is None:
            skipped.append({"vin": vin, "reason": "missing_row", "role": "affected"})
            continue
        if _is_online(row, now):
            already_online += 1
            continue
        reason = _affected_skip_reason(
            vin, row, open_codes, polling_campaign_vins, cert_vins
        )
        if reason:
            skipped.append({"vin": vin, "reason": reason, "role": "affected"})
            continue
        # Dedupe codes preserving first-occurrence order.
        raw_codes = [c["code"] for c in open_codes.get(vin, [])]
        codes: list[str] = list(dict.fromkeys(raw_codes))
        fs = (
            build_fault_state(
                codes,
                set_at=now.isoformat(),
                request_id=run_id,
            )
            if codes
            else None
        )
        cars.append({
            "vin": vin,
            "role": "affected",
            "mint_certificate": vin not in cert_vins,
            "fault_codes": codes,   # always a list ([] when no open codes)
            "fault_state": fs,
            "start_agent": True,
        })
        agents_needed += 1
        affected_got += 1

    # Walk controls ranked list
    controls_got = 0
    for vin in controls_ranked:
        if controls_got >= want_controls:
            break
        row = vehicles.get(vin)
        if row is None:
            skipped.append({"vin": vin, "reason": "missing_row", "role": "control"})
            continue
        if _is_online(row, now):
            already_online += 1
            continue
        reason = _control_skip_reason(
            vin, row, open_codes, polling_campaign_vins, cert_vins
        )
        if reason:
            skipped.append({"vin": vin, "reason": reason, "role": "control"})
            continue
        cars.append({
            "vin": vin,
            "role": "control",
            "mint_certificate": vin not in cert_vins,
            "fault_codes": None,
            "fault_state": None,
            "start_agent": True,
        })
        agents_needed += 1
        controls_got += 1

    # Post-refuse: cap total agent count
    if running_agents + agents_needed > 10:
        return {
            "refused": True,
            "cars": [],
            "already_online": already_online,
            "skipped": skipped,
            "agents_needed": agents_needed,
        }

    return {
        "refused": False,
        "cars": cars,
        "already_online": already_online,
        "skipped": skipped,
        "agents_needed": agents_needed,
    }
