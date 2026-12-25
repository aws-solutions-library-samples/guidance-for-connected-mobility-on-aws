"""Pure projection functions for the vehicle record route (task 8.1).

Contract: .kiro/specs/2026-10-22-vehicle-data-consistency/g8/design.md
§§ "The record contract", "Module interface".

No I/O in this module.  Seams (read_* functions) are added in task 8.2.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

try:
    from services.fleet_intelligence import maker
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import maker  # type: ignore
try:
    from services.fleet_intelligence import connection_status
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import connection_status  # type: ignore
try:
    # Lambda bundle: cms_platform_runtime sits at the asset root (a symlink into shared/, followed at synth).
    from cms_platform_runtime import vehicle_attributes
except ModuleNotFoundError:
    # Repo checkout: the package's __init__ imports itself by its top-level name, so put the symlink's target
    # directory (shared/python) on the path rather than importing it as services.fleet_intelligence.<pkg>.
    import sys as _sys
    _sys.path.append(os.path.dirname(os.path.realpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "cms_platform_runtime"))))
    from cms_platform_runtime import vehicle_attributes

# The shared contract, bundled next to this module (a symlink into shared/contract). vehicle_attributes'
# default path is relative to the shared tree, which doesn't exist in the Lambda bundle.
_CONTRACT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "platform-contract.json")
_catalogue_cache: dict | None = None
_LOG = logging.getLogger(__name__)

# Model powertrain enum (contract vehicleAttributes.powertrain) → the label the CS vehicle record shows.
POWERTRAIN_LABELS = {
    "EV": "Electric",
    "HYBRID": "Hybrid",
    "ICE_GASOLINE": "Gasoline",
    "ICE_DIESEL": "Diesel",
}


def _catalogue() -> dict:
    global _catalogue_cache
    if _catalogue_cache is None:
        _catalogue_cache = vehicle_attributes.load_catalogue(_CONTRACT_PATH)
    return _catalogue_cache

_15M_MS = 15 * 60 * 1000
_VALID_FLEET_TYPES = frozenset({
    "rental", "delivery", "field", "field_service", "public", "city",
})
_VIN_LIST_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{1,17}$")

# ---------------------------------------------------------------------------
# Decimal / numeric helpers (reimplements vehicle_values._dec)
# ---------------------------------------------------------------------------

_REGISTRY_DOWN = object()  # sentinel: DDB exception in resolve_vehicle → 503


def _dec(v: Any) -> int | float | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return int(v) if v % 1 == 0 else float(v)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    return None


def _coerce_ts(v: Any) -> int | None:
    """Coerce a raw DynamoDB timestamp to epoch-ms int, or None."""
    if isinstance(v, Decimal):
        return int(v)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v)
    if isinstance(v, str):
        if v.isdigit():
            return int(v)
        try:
            return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            pass
    return None


def _convert_tires(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    pos_raw = raw.get("positions")
    positions: dict = {}
    if isinstance(pos_raw, dict):
        for pos, data in pos_raw.items():
            pos_key = maker._code(pos)
            if pos_key is None:
                continue
            if isinstance(data, dict):
                positions[pos_key] = {
                    "treadDepthMm": maker._n(data.get("treadDepthMm")),
                    "pressurePsi": maker._n(data.get("pressurePsi")),
                    "wearCategory": maker._code(data.get("wearCategory")),
                    "needsReplacement": maker._b(data.get("needsReplacement")),
                    "asOf": maker._code(data.get("asOf")),
                }
    return {
        "asOf": maker._code(raw.get("asOf")),
        "basis": maker._code(raw.get("basis")),
        "positions": positions,
    }


def _convert_faults(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    return {
        "open": _dec(raw.get("open")),
        "history": _dec(raw.get("history")),
        "asOf": maker._code(raw.get("asOf")),
        "basis": maker._code(raw.get("basis")),
    }


_NULL_FIELD: dict = {"value": None, "asOf": None, "basis": None}


def _build_values_block(
    snapshot_item: dict | None,
    snapshot_status: str,
    vehicle_row: dict,
) -> dict:
    """Reimplement build_values(snap, status, {}, None, row, _)['values'].

    No live state — equivalent to calling with live_state={}, latest_telemetry=None.
    """
    if snapshot_status == "error":
        return {
            "odometer": dict(_NULL_FIELD),
            "batteryCharge": dict(_NULL_FIELD),
            "batteryHealth": dict(_NULL_FIELD),
            "batteryAge": dict(_NULL_FIELD),
            "tires": None, "faults": None,
        }

    if snapshot_item is None:
        # Use vehicle row's undated fields (live_state empty → live = None)
        def _row_field(key: str) -> dict:
            v = vehicle_row.get(key)
            if v is not None and not isinstance(v, bool):
                try:
                    return {"value": float(v), "asOf": None, "basis": "record"}
                except (TypeError, ValueError):
                    pass
            return dict(_NULL_FIELD)

        odo_r = _row_field("odometer")
        chrg_r = _row_field("fuelLevel")           # charge chain = fuelLevel
        row_soh = vehicle_row.get("batterySoh")     # note: no bool guard (matches build_values)
        if row_soh is not None:
            try:
                health_r: dict = {"value": float(row_soh), "asOf": None, "basis": "record"}
            except (TypeError, ValueError):
                health_r = dict(_NULL_FIELD)
        else:
            health_r = dict(_NULL_FIELD)

        return {
            "odometer": odo_r, "batteryCharge": chrg_r,
            "batteryHealth": health_r, "batteryAge": dict(_NULL_FIELD),
            "tires": None, "faults": None,
        }

    # Snapshot present: apply _apply_precedence with no live value
    def _snap_field(key: str) -> dict:
        field = snapshot_item.get(key)
        if not isinstance(field, dict):
            return dict(_NULL_FIELD)
        return {
            "value": _dec(field.get("value")),
            "asOf": maker._code(field.get("asOf")),
            "basis": maker._code(field.get("basis")),
        }

    tires_raw = snapshot_item.get("tires")
    faults_raw = snapshot_item.get("faults")
    return {
        "odometer": _snap_field("odometer"),
        "batteryCharge": _snap_field("batteryCharge"),
        "batteryHealth": _snap_field("batteryHealth"),
        "batteryAge": _snap_field("batteryAge"),
        "tires": _convert_tires(tires_raw) if tires_raw is not None else None,
        "faults": _convert_faults(faults_raw) if faults_raw is not None else None,
    }


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

def _connection_type(data_source: Any) -> str | None:
    if data_source == "vehicle-telemetry":
        return "onboard"
    if data_source in ("cloud-telemetry", "cloud-oem1"):
        return "cloud"
    return None


def _owner_attributes_visible(groups: Any) -> bool:
    """Attributes about the owner (catalogue ``personal == "about-owner"``) go to ``platform-admin`` only (spec
    2026-12-17-platform-core-modules question 10). No groups (``None``) fails closed."""
    if groups is None:
        return False
    if isinstance(groups, str):
        groups = groups.strip("[]").split(",")
    return "platform-admin" in {str(g).strip() for g in groups}


def _build_identity(vehicle_row: dict, fleet_type: str | None, model_row: dict | None = None,
                    catalogue: dict | None = None, groups: Any = None) -> dict:
    """Identity from the resolved attribute view (spec 2026-12-17-platform-core-modules D12, Design § 10 Screens).

    Body type, powertrain and battery come from the car's model row; make, model, model year and in-service date
    from the vehicle row. The simulator's starting-facts baseline map is never read. ``fleet_type`` is the fleet row's
    ``fleetType``, the only fleet field the view reads (``usage``). Owner attributes (``inServiceDate``) read as
    null for a caller outside ``platform-admin`` (``groups``, the caller's Cognito groups).
    """
    fleet_row = {"fleetType": fleet_type} if fleet_type is not None else None
    section = catalogue if catalogue is not None else _catalogue()
    view = vehicle_attributes.resolve(vehicle_row, model_row, fleet_row, section)["values"]
    if not _owner_attributes_visible(groups):
        owner = {a["name"] for a in section["attributes"] if a.get("personal") == "about-owner"}
        view = {k: v for k, v in view.items() if k not in owner}
    powertrain = view.get("powertrain")
    return {
        "make": maker._code(view.get("make")),
        "model": maker._code(view.get("model")),
        "modelYear": maker._i(view.get("modelYear")),
        "bodyType": maker._code(view.get("bodyType")),
        "powertrain": POWERTRAIN_LABELS.get(powertrain) if isinstance(powertrain, str) else None,
        "inServiceDate": maker._code(view.get("inServiceDate")),
        "batteryCapacityKwh": maker._n(view.get("batteryCapacityKwh")),
        "fleetType": fleet_type if fleet_type in _VALID_FLEET_TYPES else None,
        "connectionType": _connection_type(vehicle_row.get("dataSource")),
    }


# ---------------------------------------------------------------------------
# Fault codes
# ---------------------------------------------------------------------------

def _build_fault_codes(fault_rows: list | None, fault_data_as_of: str | None) -> dict:
    if fault_rows is None:
        return {"status": "unavailable", "data": None, "dataAsOf": None}
    data = [
        {
            "code": maker._code(r.get("code")),
            "firstSeen": maker._code(r.get("firstSeen")),
            "lastSeen": maker._code(r.get("lastSeen")),
            "occurrences": maker._i(r.get("occurrences")),
            "severityBand": maker._code(r.get("severityBand")),
            "system": maker._code(r.get("system")),
            "componentId": maker._code(r.get("componentId")),
            "status": maker._code(r.get("status")),
            "repairedOn": maker._code(r.get("repairedOn")),
        }
        for r in fault_rows
    ]
    return {"status": "ok", "data": data, "dataAsOf": maker._code(fault_data_as_of)}


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------

def _build_findings(finding_rows: list | None) -> dict:
    if finding_rows is None:
        return {"status": "unavailable", "data": None}
    data = [
        {
            "kind": maker._code(r.get("kind")),
            "severity": maker._code(r.get("severity")),
            "headline": maker.safe_text(r.get("headline"), 200),
            "computedAt": maker._code(r.get("computedAt")),
            "expiresAt": maker._code(r.get("expiresAt")),
        }
        for r in finding_rows
    ]
    return {"status": "ok", "data": data}


# ---------------------------------------------------------------------------
# Recalls
# ---------------------------------------------------------------------------

def _build_recalls(recall_result: dict) -> dict:
    if not recall_result.get("available", False):
        reason = recall_result.get("reason")
        status = "not_in_cohort" if reason == "not_in_cohort" else "unavailable"
        # data is null, never []: an unread source must not read as "no recalls".
        return {"status": status, "computedAt": None, "data": None}
    computed_at = maker._code(recall_result.get("computed_at"))
    data = [
        {
            "campaignId": maker._code(c.get("campaign_id")),
            "recallClass": maker._code(c.get("recall_class")),
            "doNotDrive": maker._b(c.get("do_not_drive")),
            "parkOutside": maker._b(c.get("park_outside")),
            "safetyText": maker.safe_text(c.get("safety_text"), 500),
            "component": maker._code(c.get("component")),
            "remedyAvailableFrom": maker._code(c.get("remedy_available_from")),
            "receivedDate": maker._code(c.get("received_date")),
            "matchBasis": maker._code(c.get("match_basis")),
            "confirmingCode": maker._code(c.get("confirming_code")),
            "confirmingSeenOn": maker._code(c.get("confirming_seen_on")),
            "remedied": maker._b(c.get("remedied")),
            "remediedOn": maker._code(c.get("remedied_on")),
        }
        for c in (recall_result.get("campaigns") or [])
    ]
    return {"status": "ok", "computedAt": computed_at, "data": data}


# ---------------------------------------------------------------------------
# Data collection
# ---------------------------------------------------------------------------

def _target_kind(arn: str) -> str:
    if arn.startswith("vehicle:"):
        return "vehicle"
    if arn.startswith("fleet:"):
        return "fleet"
    return "all"


def _build_data_collection(connection_type: str | None, campaigns: list | None) -> dict:
    if connection_type != "onboard":
        return {"covered": None, "campaigns": []}
    if campaigns is None:
        return {"covered": None, "campaigns": None}
    running = [
        c for c in campaigns
        if c.get("status") == "RUNNING" and c.get("targetArn") != "template"
    ]
    covered: bool = any(bool(c.get("signalsToCollect")) for c in running)
    cam_list = [
        {
            "campaignId": maker._code(c.get("campaignId")),
            "campaignName": maker.safe_text(c.get("campaignName"), 200),
            "target": _target_kind(str(c.get("targetArn") or "")),
            "signalCount": len(c.get("signalsToCollect") or []),
            "createdAt": maker._code(c.get("createdAt")),
        }
        for c in running
    ]
    return {"covered": covered, "campaigns": cam_list}


# ---------------------------------------------------------------------------
# Source line
# ---------------------------------------------------------------------------

def _epoch_ms_to_iso(ts_ms: int) -> str | None:
    if not ts_ms:
        return None
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    except (OSError, OverflowError, ValueError):
        return None


def _normalise_source(source: Any) -> str:
    return "fleetwise" if source == "fleetwise" else "mqtt_direct"


def derive_source_line(
    *,
    connection_type: str | None,
    live_tier: dict | None,
    latest_message: dict | None,
    now_ms: int,
) -> dict:
    if live_tier is None or latest_message is None:
        return {"kind": "unknown", "device": None, "lastReceivedAt": None}
    if connection_type == "cloud":
        ts = latest_message.get("timestamp")
        return {
            "kind": "feed", "device": None,
            "lastReceivedAt": _epoch_ms_to_iso(ts) if ts and ts > 0 else None,
        }
    # Onboard
    ts = latest_message.get("timestamp")
    if ts is None or ts <= 0:
        return {"kind": "none", "device": None, "lastReceivedAt": None}
    normed = _normalise_source(latest_message.get("source"))
    age_ms = now_ms - ts
    last_at = _epoch_ms_to_iso(ts)
    roster_mode = live_tier.get("mode")
    if normed == "fleetwise" and age_ms < _15M_MS:
        return {"kind": "onboard_live", "device": "fleetwise", "lastReceivedAt": last_at}
    if (live_tier.get("onRoster") and roster_mode == "mqtt_direct"
            and normed == "mqtt_direct" and age_ms < _15M_MS):
        return {"kind": "onboard_live", "device": "simulator", "lastReceivedAt": last_at}
    device = "fleetwise" if (normed == "fleetwise" or roster_mode == "fwe") else "simulator"
    return {"kind": "onboard_last", "device": device, "lastReceivedAt": last_at}


# ---------------------------------------------------------------------------
# build_record
# ---------------------------------------------------------------------------

def build_record(
    *,
    vin: str,
    vehicle_row: dict,
    fleet_type: str | None,
    snapshot_item: dict | None,
    snapshot_status: str,
    fault_rows: list[dict] | None,
    fault_data_as_of: str | None,
    finding_rows: list[dict] | None,
    recall_result: dict,
    campaigns: list[dict] | None,
    live_tier: dict | None,
    latest_message: dict | None,
    now_ms: int,
    model_row: dict | None = None,
    catalogue: dict | None = None,
    groups: Any = None,
) -> dict:
    identity = _build_identity(vehicle_row, fleet_type, model_row, catalogue, groups)
    snap_meta = (
        {
            "runDate": maker._code(snapshot_item.get("runDate")),
            "dataThrough": maker._code(snapshot_item.get("dataThrough")),
            "computedAt": maker._code(snapshot_item.get("computedAt")),
        }
        if snapshot_item is not None and snapshot_status == "ok"
        else None
    )
    return {
        "vin": vin,
        "identity": identity,
        "values": _build_values_block(snapshot_item, snapshot_status, vehicle_row),
        "snapshot": snap_meta,
        "snapshotStatus": snapshot_status,
        "faultCodes": _build_fault_codes(fault_rows, fault_data_as_of),
        "findings": _build_findings(finding_rows),
        "recalls": _build_recalls(recall_result),
        "dataCollection": _build_data_collection(identity["connectionType"], campaigns),
        "sourceLine": derive_source_line(
            connection_type=identity["connectionType"],
            live_tier=live_tier,
            latest_message=latest_message,
            now_ms=now_ms,
        ),
    }


# ---------------------------------------------------------------------------
# list_page
# ---------------------------------------------------------------------------

def list_page(
    rows: list[dict],
    fleet_types: dict[str, str | None],
    qs: dict,
) -> dict:
    vin_prefix = qs.get("vin") or ""
    if vin_prefix and not _VIN_LIST_RE.match(vin_prefix):
        raise maker.BadRequest("Invalid vin")

    model_filter = maker._q(qs, "model", maker._SHORT_RE)

    seen: set[str] = set()
    filtered: list[dict] = []
    for row in sorted(rows, key=lambda r: r.get("vin") or ""):
        vin = row.get("vin")
        if not vin or vin in seen:
            continue
        seen.add(vin)
        if vin_prefix and not vin.startswith(vin_prefix):
            continue
        row_model = row.get("model")
        if model_filter is not None and row_model != model_filter:
            continue
        fleet_id = row.get("fleetId") or ""
        if not fleet_id:
            continue
        ft = fleet_types.get(fleet_id)
        filtered.append({
            "vin": maker._code(vin),
            "make": maker._code(row.get("make")),
            "model": maker._code(row_model),
            "modelYear": maker._i(row.get("year")),
            "fleetType": ft if ft in _VALID_FLEET_TYPES else None,
            "connectionType": _connection_type(row.get("dataSource")),
        })

    total = len(filtered)
    checksum = hashlib.md5(
        json.dumps([r["vin"] for r in filtered]).encode()
    ).hexdigest()
    chunk, nxt = maker._page(filtered, qs, checksum, default=50, maximum=200)
    return {"data": chunk, "total": total, "nextPageToken": nxt}


# ---------------------------------------------------------------------------
# I/O seams — module-level functions; call-time import from index package.
# Each returns its failure value and never raises.
# ---------------------------------------------------------------------------

def _ix():
    """Call-time import of index to avoid circular load-time import."""
    try:
        from services.fleet_intelligence import index as _m  # noqa: PLC0415
    except ModuleNotFoundError:
        import index as _m  # type: ignore  # noqa: PLC0415
    return _m


def resolve_vehicle(vin: str):
    """(vehicle_row, fleet_id) or None."""
    try:
        try:
            from services.fleet_intelligence import groundings  # noqa: PLC0415
        except ModuleNotFoundError:
            import groundings  # type: ignore  # noqa: PLC0415
        vt = os.environ.get("VEHICLES_TABLE_NAME", "")
        row, err = groundings.resolve_vehicle({"vin": vin}, _ix()._table, vt)
        if err is not None:
            return None
        return (row, str(row.get("fleetId") or ""))
    except Exception:
        return _REGISTRY_DOWN  # infrastructure error → 503


def read_fleet_type(fleet_id: str):
    """str | None."""
    try:
        tn = os.environ.get("FLEETS_TABLE_NAME", "")
        resp = _ix()._table(tn).get_item(
            Key={"fleetId": fleet_id}, ProjectionExpression="fleetType",
        )
        item = resp.get("Item")
        return item.get("fleetType") if item else None
    except Exception:
        return None


def read_model_row(vehicle_row: dict):
    """The car's model row, joined on ``modelManifestName`` AND ``modelManifestVersion`` (D12), or None.

    None when the car names no model or version, the table isn't configured, the row is missing or the read fails:
    the model attributes then read as absent (shown as not recorded), never guessed from another version.
    """
    name = vehicle_row.get("modelManifestName")
    version = vehicle_row.get("modelManifestVersion")
    tn = os.environ.get("MODEL_MANIFEST_TABLE_NAME", "")
    if not tn or not isinstance(name, str) or not name or version in (None, ""):
        return None
    version = str(int(version)) if isinstance(version, Decimal) and version % 1 == 0 else str(version)
    try:
        resp = _ix()._table(tn).get_item(Key={"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}"})
        return resp.get("Item")
    except Exception as exc:  # noqa: BLE001 - read as "model not recorded"; the class tells AccessDenied apart
        _LOG.warning("model row read failed for model %s: %s", name[:128], type(exc).__name__)
        return None


def read_snapshot(vehicle_id: str):
    """(item | None, 'ok'|'none'|'error')."""
    tn = os.environ.get("VEHICLE_SNAPSHOT_TABLE_NAME", "")
    if not tn:
        return None, "error"
    try:
        resp = _ix()._table(tn).get_item(Key={"vehicleId": vehicle_id})
        item = resp.get("Item")
        return (None, "none") if item is None else (item, "ok")
    except Exception:
        return None, "error"


def read_fault_rows(vin: str, fleet_id: str):
    """(rows, dataAsOf) or (None, None)."""
    try:
        try:
            from services.fleet_intelligence import health_source, health_refresh  # noqa: PLC0415
        except ModuleNotFoundError:
            import health_source, health_refresh  # type: ignore  # noqa: PLC0415
        view, _ = _ix()._health_views("faults", "faults", shard=health_refresh.vin_shard(vin))
        if health_source.classify_cache(view) != health_source.FRESH:
            return None, None
        rows = health_source._in_scope(view.get("items") or [], fleet_id)
        rows = [r for r in rows if r.get("vin") == vin]
        dao = max((str(r.get("dataAsOf") or "") for r in rows), default=None) or None
        return rows, dao
    except Exception:
        return None, None


def read_finding_rows(vin: str, fleet_id: str):
    """list | None."""
    try:
        try:
            from services.fleet_intelligence import health_source  # noqa: PLC0415
        except ModuleNotFoundError:
            import health_source  # type: ignore  # noqa: PLC0415
        view, _ = _ix()._health_views("findings", "findings", fleet_id=fleet_id)
        if health_source.classify_cache(view) != health_source.FRESH:
            return None
        return [r for r in (view.get("items") or []) if r.get("vin") == vin]
    except Exception:
        return None


def read_recalls(vin: str):
    """recall_source.get_vehicle_recalls output."""
    try:
        try:
            from services.fleet_intelligence import recall_source, lifecycle_cache  # noqa: PLC0415
        except ModuleNotFoundError:
            import recall_source, lifecycle_cache  # type: ignore  # noqa: PLC0415
        cache = _ix()._recall_slice(lifecycle_cache.KIND_RECALL, vin=vin)
        return recall_source.get_vehicle_recalls(vin, cache)
    except Exception:
        return {"available": False}


def read_campaigns(vin: str, fleet_id: str):
    """list | None (failed read)."""
    try:
        try:
            from services.fleet_intelligence import campaign_coverage  # noqa: PLC0415
        except ModuleNotFoundError:
            import campaign_coverage  # type: ignore  # noqa: PLC0415
        tn = os.environ.get("CAMPAIGNS_TABLE_NAME", "")
        return campaign_coverage.fetch_campaigns_for_vin(vin, fleet_id, _ix()._table(tn))
    except Exception:
        return None


def read_live_tier(vehicle_id: str):
    """{'onRoster': bool, 'mode': str|None} | None."""
    try:
        tn = os.environ.get("LIVE_PLAN_TABLE_NAME", "")
        resp = _ix()._table(tn).get_item(
            Key={"planDate": "roster", "sk": vehicle_id},
            ProjectionExpression="#st, #mo",
            ExpressionAttributeNames={"#st": "state", "#mo": "mode"},
        )
        item = resp.get("Item")
        on_roster = item is not None and item.get("state") == "live"
        return {"onRoster": on_roster, "mode": item.get("mode") if on_roster else None}
    except Exception:
        return None


def read_latest_message(vehicle_id: str):
    """{'timestamp': epoch_ms|None, 'source': str|None} | None."""
    try:
        from boto3.dynamodb.conditions import Key as _Key  # noqa: PLC0415
        tn = os.environ.get("TELEMETRY_TABLE_NAME", "")
        resp = _ix()._table(tn).query(
            KeyConditionExpression=_Key("vehicleId").eq(vehicle_id),
            ScanIndexForward=False, Limit=1,
            ProjectionExpression="#ts, #src",
            ExpressionAttributeNames={"#ts": "timestamp", "#src": "source"},
            # The FI role's TelemetryLatestQuery statement requires this (StringEquals).
            Select="SPECIFIC_ATTRIBUTES",
        )
        items = resp.get("Items") or []
        if not items:
            return {"timestamp": None, "source": None}
        row = items[0]
        return {"timestamp": _coerce_ts(row.get("timestamp")), "source": row.get("source")}
    except Exception:
        return None


def scan_vehicles():
    """Scan vehicles table with projection; returns None on failure or page-cap (50 pages)."""
    _PROJ = ("vin, vehicleId, fleetId, make, model, #yr, dataSource, "
             "connectionStatus, lastSeenAt, lastConnectedAt, lastConnected, oem_source, "
             # IoT-lifecycle rows (spec 2026-12-10-one-cloud-connection-per-car D7): the resolver
             # needs both to skip the 180 s demotion, as main_api and the Command Center do.
             "connectionSource, lifecycleEventMs")
    _NAMES = {"#yr": "year"}
    try:
        tn = os.environ.get("VEHICLES_TABLE_NAME", "")
        table = _ix()._table(tn)
        kw: dict = {"ProjectionExpression": _PROJ, "ExpressionAttributeNames": _NAMES}
        resp = table.scan(**kw)
        items = list(resp.get("Items", []))
        pages = 1
        while resp.get("LastEvaluatedKey") and pages < 50:
            resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"], **kw)
            items.extend(resp.get("Items", []))
            pages += 1
        return None if resp.get("LastEvaluatedKey") else items
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Route handlers — called from maker.handle after the maker read check.
# ---------------------------------------------------------------------------

# Values the record builds from closed allowlists; never matched against the fleet id
# (a fleet named "rental" must not null fleetType "rental": review 8.1 cycle 3 W2).
_SCRUB_EXEMPT_KEYS = frozenset({"fleetType", "connectionType"})


def _scrub_fleet_id(rec: dict, fleet_id: str) -> dict:
    """Null any string value naming the registry fleet id; drop a tire position named for it.

    Catches fleet ids _FLEET_ID_RE doesn't know (e.g. ENT-RENTAL, ACME-001) that the
    per-field _code gate misses. The id must appear as a whole token, case-sensitively
    (fleet ids are exact identifiers), and only ids of 4+ characters are scrubbed, so a
    short id can't null unrelated values such as the VIN. Schema keys are never touched;
    the only data-derived keys in the record are tire position names (review 8.1 cycles
    2-3). Fleet ids of 1-3 characters rely on _FLEET_ID_RE and _code only.
    """
    if not fleet_id or len(fleet_id) < 4:
        return rec
    pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(fleet_id) + r"(?![A-Za-z0-9])")

    def walk(obj: Any, key: str | None = None) -> Any:
        if key in _SCRUB_EXEMPT_KEYS:
            return obj
        if isinstance(obj, dict):
            return {k: walk(v, k) for k, v in obj.items()}
        if isinstance(obj, list):
            return [walk(item) for item in obj]
        if isinstance(obj, str) and pat.search(obj):
            return None
        return obj

    out = walk(rec)
    tires = (out.get("values") or {}).get("tires")
    if isinstance(tires, dict) and isinstance(tires.get("positions"), dict):
        tires["positions"] = {k: v for k, v in tires["positions"].items() if not pat.search(str(k))}
    return out


def handle_record(vin: str, groups: Any = None) -> dict:
    """GET /population/vehicles/{vin}. ``groups``: the caller's Cognito groups (owner attributes are
    ``platform-admin`` only)."""
    try:
        from services.fleet_intelligence import index as _m  # noqa: PLC0415
    except ModuleNotFoundError:
        import index as _m  # type: ignore  # noqa: PLC0415
    if not _m._POST_VIN_RE.match(vin or ""):
        return maker._err(400, "Invalid vin")
    resolved = resolve_vehicle(vin)
    if resolved is _REGISTRY_DOWN:
        return maker._err(503, "Vehicle registry unavailable")
    if resolved is None:
        return maker._err(404, "No vehicle record for this VIN")
    vehicle_row, fleet_id = resolved
    vehicle_id = str(vehicle_row.get("vehicleId") or "")
    fleet_type = read_fleet_type(fleet_id) if fleet_id else None
    model_row = read_model_row(vehicle_row)
    snapshot_item, snapshot_status = read_snapshot(vehicle_id)
    fault_rows, fault_data_as_of = read_fault_rows(vin, fleet_id)
    finding_rows = read_finding_rows(vin, fleet_id)
    recall_result = read_recalls(vin)
    conn_type = _connection_type(vehicle_row.get("dataSource"))
    campaigns = read_campaigns(vin, fleet_id) if conn_type == "onboard" else []
    live_tier = read_live_tier(vehicle_id)
    latest_message = read_latest_message(vehicle_id)
    import time as _time  # noqa: PLC0415
    now_ms = int(_time.time() * 1000)
    rec = build_record(
        vin=vin, vehicle_row=vehicle_row, fleet_type=fleet_type,
        snapshot_item=snapshot_item, snapshot_status=snapshot_status,
        fault_rows=fault_rows, fault_data_as_of=fault_data_as_of,
        finding_rows=finding_rows, recall_result=recall_result,
        campaigns=campaigns, live_tier=live_tier, latest_message=latest_message,
        now_ms=now_ms, model_row=model_row, groups=groups,
    )
    rec = _scrub_fleet_id(rec, fleet_id)
    return maker._resp(200, rec)


# Connection buckets for the list (spec 2026-12-11-command-center § D7). Same rules and
# windows as services/command_center/providers/connectivity.py (SILENT_AFTER_S /
# ACTIVE_WITHIN_S), so its Connectivity headline equals the filtered list's total.
_CONNECTION_VALUES = frozenset({"connected", "offline", "silent_24h", "never"})
_SILENT_AFTER_S = 86400
_ACTIVE_WITHIN_S = 2592000


def _now_ms() -> int:
    import time as _time  # noqa: PLC0415
    return int(_time.time() * 1000)


def connection_value(row: dict, now_ms: int) -> str:
    """``never`` | ``connected`` | ``silent_24h`` | ``offline`` for a vehicles-table row."""
    last = connection_status.resolve_last_seen_ms(row, now_ms)
    if last is None:
        return "never"
    if connection_status.resolve_connection_status(row, now_ms) == connection_status.CONNECTED:
        return "connected"
    age_s = (now_ms - last) / 1000
    if _SILENT_AFTER_S < age_s <= _ACTIVE_WITHIN_S:
        return "silent_24h"
    return "offline"


def handle_list(qs: dict) -> dict:
    """GET /population/vehicles."""
    vin_prefix = qs.get("vin") or ""
    if vin_prefix and not _VIN_LIST_RE.match(vin_prefix):
        return maker._err(400, "Invalid vin")
    try:
        maker._q(qs, "model", maker._SHORT_RE)
    except maker.BadRequest as exc:
        return maker._err(400, str(exc))
    raw_limit = qs.get("limit")
    if raw_limit not in (None, ""):
        if not (isinstance(raw_limit, str) and raw_limit.isdigit()
                and 1 <= int(raw_limit) <= 200):
            return maker._err(400, "Invalid limit")
    conn_filter = qs.get("connection") or None
    if conn_filter is not None and conn_filter not in _CONNECTION_VALUES:
        return maker._err(400, "Invalid connection")
    rows = scan_vehicles()
    if rows is None:
        return maker._err(503, "Vehicle list unavailable")
    rows = [r for r in rows if r.get("vin")]
    now_ms = _now_ms()
    conn_by_vin: dict[str, str] = {}
    for r in rows:
        conn_by_vin.setdefault(r["vin"], connection_value(r, now_ms))
    if conn_filter is not None:
        # Before list_page, so total and page tokens reflect the filtered set.
        rows = [r for r in rows if conn_by_vin[r["vin"]] == conn_filter]
    fleet_ids = {r.get("fleetId") for r in rows if r.get("fleetId")}
    fleet_types = {fid: read_fleet_type(fid) for fid in fleet_ids}
    try:
        result = list_page(rows, fleet_types, qs)
    except maker.BadRequest as exc:
        return maker._err(400, str(exc))
    for out in result["data"]:
        out["connection"] = conn_by_vin.get(out["vin"])
    return maker._resp(200, result)
