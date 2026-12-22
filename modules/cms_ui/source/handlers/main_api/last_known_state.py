# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""LKS read route and signal-merge helpers (spec 2026-12-01-fwe-last-known-state, task T4.1).

main_api's Lambda asset is bundled from this directory without the _shared/ overlay, so the
constants below mirror services/_shared/lks_items.py.  test_last_known_state.py's parity test
imports lks_items directly (from the repo root) and asserts each constant here equals the
corresponding one there — any drift is a test failure.

Public API
----------
get_lks_route_data(vehicle_id, vehicles_table, lks_table, live_plan_table, commands_table,
                   signal_catalog=None)
    -> dict  — the GET /api/v1/vehicles/{id}/last-known-state response body
              Each session entry carries commandStatus and reasonCode from the commands table
              row identified by lastCommandId (both null when the row is absent or commands_table
              is None).  Each signal entry carries unit from signal_catalog by ID (null when the
              catalog has no entry or catalog is not provided).  Each template entry carries
              signalCount from the SYNC sent entry's signalIds length (null when absent).

query_lks_signal_items(vin, lks_table)
    -> dict[int, item]  — {signal_id_int: DDB item} for _build_live_vehicle_state merge
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

import vehicle_values  # no cycle: vehicle_values imports only connection_status

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Mirrored constants from services/_shared/lks_items.py
# (parity-tested in test_last_known_state.py)
# ---------------------------------------------------------------------------

# cms-{stage}-lks-vehicle-state table key names
_STATE_PK = "vin"
_STATE_SK = "sk"

# cms-{stage}-state-templates table key names and field names
TEMPLATES_PK = "pk"
TEMPLATES_SK = "sk"
TEMPLATE_PK_PREFIX = "TEMPLATE#"
DEF_SK = "DEF"
ASSIGN_SK_PREFIX = "ASSIGN#"
F_BUILT_IN = "builtIn"
F_AUTO_DEPLOY = "autoDeploy"

# Sort-key literals / prefixes
_SYNC_SK = "SYNC"
_STATUS_SK_PREFIX = "TEMPLATE#"
_SESSION_SK_PREFIX = "SESSION#"
_SIGNAL_SK_PREFIX = "SIGNAL#"

# SYNC item field names
_F_LAST_CHECKIN_AT = "lastCheckinAt"
_F_HELD_SINCE = "heldSince"
_F_SENT = "sent"               # map: sync ID -> sent-entry dict
_SENT_AT = "sentAt"            # field inside each sent-entry
_SENT_SIGNAL_IDS = "signalIds" # field inside each sent-entry (list of signal IDs)

# TEMPLATE# (status) field names
_F_SYNC_ID = "syncId"
_F_SYNC_STATUS = "syncStatus"
_F_CAR_SYNC_ID = "carSyncId"
_F_CAR_SYNC_SINCE = "carSyncSince"
_F_SYNC_REASON = "syncReason"
_F_UNDECODABLE_SIGNALS = "undecodableSignals"
_F_STRATEGY = "strategy"

# SESSION# field names
_F_LAST_COMMAND_ID = "lastCommandId"
_F_LAST_OPERATION = "lastOperation"
_F_LAST_SENT_COMMAND_AT = "lastCommandAt"
_F_WATCH_UNTIL = "watchUntil"
_F_LAST_DATA_AT = "lastDataAt"
_F_LAST_DATA_CAR_TIME = "lastDataCarTimeMs"

# SIGNAL# field names
_F_SIGNAL_ID = "signalId"
_F_SIGNAL_NAME = "name"
_F_VALUE = "value"
_F_VALUE_TYPE = "valueType"
_F_CAR_TIME = "carTimeMs"
_F_RECEIVED_AT = "receivedAt"
_F_TEMPLATE = "template"
# VSS 6.1 units marker (lks_items.F_VSS_UNITS / VSS_UNITS_MARKER): set by the release's ingest on every SIGNAL# write.
_F_VSS_UNITS = "vssUnits"
_VSS_UNITS_MARKER = "6.1"

# ---------------------------------------------------------------------------
# Decimal helpers
# ---------------------------------------------------------------------------

def _to_num(v: Any) -> Any:
    """Convert Decimal to int (if whole) or float; pass other types through."""
    if isinstance(v, Decimal):
        return int(v) if v % 1 == 0 else float(v)
    return v


# ---------------------------------------------------------------------------
# DynamoDB query helpers
# ---------------------------------------------------------------------------

def _query_all(table, **kwargs) -> list[dict]:
    """Paginate a Query and return all items."""
    items: list[dict] = []
    resp = table.query(**kwargs)
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = table.query(ExclusiveStartKey=resp["LastEvaluatedKey"], **kwargs)
        items.extend(resp.get("Items", []))
    return items


def _query_lks_all_items(vin: str, lks_table) -> list[dict]:
    """Return every LKS item for *vin* (one Query, all sk values)."""
    from boto3.dynamodb.conditions import Key  # lazy: boto3 is stubbed in tests
    return _query_all(
        lks_table,
        KeyConditionExpression=Key(_STATE_PK).eq(vin),
    )


# ---------------------------------------------------------------------------
# Public: signal items for _build_live_vehicle_state merge
# ---------------------------------------------------------------------------

def query_lks_signal_items(vin: str, lks_table) -> dict[int, dict]:
    """Return {signal_id_int: DDB item} for every SIGNAL# item under *vin*.

    Used by _build_live_vehicle_state to merge LKS current values with Redis
    campaign values.  Queries only the SIGNAL# prefix so the returned set is
    small regardless of how many templates or sessions exist.

    The signal ID is parsed from the sort key (``SIGNAL#<n>``) — the ingest
    writer does not set a ``signalId`` attribute on these items.
    """
    from boto3.dynamodb.conditions import Key  # lazy: boto3 is stubbed in tests
    items = _query_all(
        lks_table,
        KeyConditionExpression=(
            Key(_STATE_PK).eq(vin)
            & Key(_STATE_SK).begins_with(_SIGNAL_SK_PREFIX)
        ),
    )
    result: dict[int, dict] = {}
    for item in items:
        sk = item.get(_STATE_SK, "")
        if not sk.startswith(_SIGNAL_SK_PREFIX):
            continue
        try:
            sid = int(sk[len(_SIGNAL_SK_PREFIX):])
        except (TypeError, ValueError):
            continue
        result[sid] = item
    return result


def lks_item_is_vss(item: Any) -> bool:
    """True when a SIGNAL# item carries the VSS 6.1 units marker (spec 2026-12-07 D11, review g3d4b cycle 2 W1).

    The release's ingest sets ``vssUnits`` = ``"6.1"`` (a DynamoDB String) in the same write as a value in 6.1 units
    and removes it with one that is not, so a marked item is VSS by construction. An unmarked item was stored by an
    older ingest, or is a retired wire ID's unconverted old-snapshot sample: old units.
    Exact match only: another value, another type or a missing attribute is unmarked.
    """
    if not isinstance(item, dict):
        return False
    marker = item.get(_F_VSS_UNITS)
    return isinstance(marker, str) and marker == _VSS_UNITS_MARKER


# ---------------------------------------------------------------------------
# Public: route response builder
# ---------------------------------------------------------------------------

def _parse_items(items: list[dict], signal_catalog: dict | None = None) -> dict:
    """Parse all LKS vehicle-state items for a VIN into the route response shape.

    signal_catalog (optional) maps string signal IDs to {name, unit, vssPath, dataType}.
    When provided, each SIGNAL# item gets a ``unit`` field from the catalog; otherwise null.
    """
    if signal_catalog is None:
        signal_catalog = {}
    # VSS 6.1 (review g3d4b cycle 3 S1): read once per call, not per item.
    vss_switch = vehicle_values.units_switch_ms()

    agent: dict = {"lastCheckinAt": None, "heldSince": None}
    templates: list[dict] = []
    sessions: list[dict] = []
    signals: list[dict] = []

    # First pass: extract sent map from SYNC item so templates can get their sentAt
    # and signalCount.
    # _sent_map[syncId] = {"sentAt": epoch_ms, "signalCount": int | None}
    _sent_map: dict = {}
    for item in items:
        if item.get(_STATE_SK, "") == _SYNC_SK:
            sent_raw = item.get(_F_SENT) or {}
            if isinstance(sent_raw, dict):
                for sid, entry in sent_raw.items():
                    if isinstance(entry, dict):
                        signal_ids = entry.get(_SENT_SIGNAL_IDS)
                        signal_count = len(signal_ids) if isinstance(signal_ids, list) else None
                        _sent_map[sid] = {
                            "sentAt": _to_num(entry.get(_SENT_AT)),
                            "signalCount": signal_count,
                        }
            break  # only one SYNC item per VIN

    for item in items:
        sk = item.get(_STATE_SK, "")
        if sk == _SYNC_SK:
            held = _to_num(item.get(_F_HELD_SINCE))
            agent = {
                "lastCheckinAt": _to_num(item.get(_F_LAST_CHECKIN_AT)),
                # heldSince ≤ 0 means "no known hold time"; map to null per the route contract.
                "heldSince": held if (held is not None and held > 0) else None,
            }
        elif sk.startswith(_STATUS_SK_PREFIX):
            name = sk[len(_STATUS_SK_PREFIX):]
            # undecodableSignals is stored as a DynamoDB List of Numbers; ensure a
            # Python list of ints (never None, never a set, never a bare number).
            raw_uds = item.get(_F_UNDECODABLE_SIGNALS)
            if isinstance(raw_uds, (list, set)):
                uds_list: list = sorted(int(_to_num(s)) for s in raw_uds)
            else:
                uds_list = []
            sync_id = item.get(_F_SYNC_ID)
            sent_entry = _sent_map.get(sync_id) or {}
            templates.append({
                "name": name,
                "syncStatus": item.get(_F_SYNC_STATUS),
                "syncReason": item.get(_F_SYNC_REASON),
                "syncId": sync_id,
                "carSyncId": item.get(_F_CAR_SYNC_ID),
                "carSyncSince": _to_num(item.get(_F_CAR_SYNC_SINCE)),
                "undecodableSignals": uds_list,
                "strategy": item.get(_F_STRATEGY),
                "sentAt": sent_entry.get("sentAt"),
                "signalCount": sent_entry.get("signalCount"),  # B-W7: len(sent.signalIds), null when absent
            })
        elif sk.startswith(_SESSION_SK_PREFIX):
            tname = sk[len(_SESSION_SK_PREFIX):]
            # commandStatus/reasonCode are null until get_lks_route_data fills them
            # from a GetItem on the commands table keyed by lastCommandId.
            sessions.append({
                "template": tname,
                "lastCommandId": item.get(_F_LAST_COMMAND_ID),
                "operation": item.get(_F_LAST_OPERATION),
                "sentAt": _to_num(item.get(_F_LAST_SENT_COMMAND_AT)),
                "deactivateAt": _to_num(item.get(_F_WATCH_UNTIL)),
                "lastDataAt": _to_num(item.get(_F_LAST_DATA_AT)),
                "lastDataCarTimeMs": _to_num(item.get(_F_LAST_DATA_CAR_TIME)),
                "commandStatus": None,
                "reasonCode": None,
            })
        elif sk.startswith(_SIGNAL_SK_PREFIX):
            # A-C1: the ingest writer stores the ID only in the sk ("SIGNAL#<n>"),
            # not as a separate "signalId" attribute.  Parse from sk.
            try:
                sig_id = int(sk[len(_SIGNAL_SK_PREFIX):])
            except (TypeError, ValueError):
                continue  # malformed sk; skip defensively
            # B-W6: look up unit from the signal catalog by ID (null when unknown).
            cat_entry = signal_catalog.get(str(sig_id), {})
            unit_val = cat_entry.get("unit") or None
            value = _to_num(item.get(_F_VALUE))
            # VSS 6.1 (review g3d4b cycle 3 S1): the unit above is the catalog's 6.1 unit, so an
            # item without the vssUnits marker (old units) is converted, by the same rule as
            # index.py's vehicle merge. No switch time set: to_vss_units leaves it unchanged.
            if not lks_item_is_vss(item):
                value = vehicle_values.to_vss_units(sig_id, value, None, vss_switch)
            signals.append({
                "signalId": sig_id,
                "name": item.get(_F_SIGNAL_NAME),
                "value": value,
                "valueType": item.get(_F_VALUE_TYPE),
                "carTimeMs": _to_num(item.get(_F_CAR_TIME)),
                "receivedAt": _to_num(item.get(_F_RECEIVED_AT)),
                "template": item.get(_F_TEMPLATE),
                "unit": unit_val,
            })
        # else: unknown sk prefix — skip (defensive)

    return {
        "agent": agent,
        "templates": templates,
        "sessions": sessions,
        "signals": signals,
    }


def _desired_names(names: set[str], vehicle_id: str, templates_table) -> set[str]:
    """Return the set of template names desired for *vehicle_id*.

    A template name is desired when:
    - its DEF row (pk=TEMPLATE#<name>, sk=DEF) has builtIn AND autoDeploy (LksSyncStore.scanBuiltIns), OR
    - its DEF row exists AND an ASSIGN row (sk=ASSIGN#<vehicleId>) also exists.

    At most one DEF read and one ASSIGN read per distinct name.
    A GetItem error for any name keeps that name in the result (display filter, not access check).

    *names* is every template name on the car's TEMPLATE# and SESSION# rows.
    Returns the set of desired names; callers keep only rows whose name is in this set.
    """
    desired: set[str] = set()

    for name in names:
        pk = f"{TEMPLATE_PK_PREFIX}{name}"
        try:
            def_resp = templates_table.get_item(
                Key={TEMPLATES_PK: pk, TEMPLATES_SK: DEF_SK}
            )
            def_item = def_resp.get("Item")
        except Exception:
            _LOG.warning("LKS template filter: GetItem failed for a DEF row; keeping its rows")
            desired.add(name)
            continue

        if def_item is None:
            # No DEF row → template does not exist; exclude
            continue

        if def_item.get(F_BUILT_IN) and def_item.get(F_AUTO_DEPLOY):
            # Deployed to every FWE car: Flink's LksSyncStore.scanBuiltIns uses the same rule
            # (builtIn AND autoDeploy), so no ASSIGN read is needed
            desired.add(name)
            continue

        # Non-built-in: need an ASSIGN row for this vehicle
        try:
            assign_resp = templates_table.get_item(
                Key={TEMPLATES_PK: pk, TEMPLATES_SK: f"{ASSIGN_SK_PREFIX}{vehicle_id}"}
            )
            if assign_resp.get("Item") is not None:
                desired.add(name)
        except Exception:
            _LOG.warning("LKS template filter: GetItem failed for an ASSIGN row; keeping its rows")
            desired.add(name)

    return desired


def get_lks_route_data(
    vehicle_id: str,
    vehicles_table,
    lks_table,
    live_plan_table,
    commands_table=None,
    signal_catalog: dict | None = None,
    templates_table=None,
) -> dict:
    """Build the GET /api/v1/vehicles/{vehicleId}/last-known-state response.

    Returns the full response body dict.  Never raises for a missing vehicle or
    missing LKS items — returns the empty shape in both cases (spec T4.1: "A
    car with no VIN or no LKS items returns the shape with empty lists, not 404").

    Parameters
    ----------
    vehicle_id:
        The vehicleId primary key.
    vehicles_table:
        DynamoDB Table resource for the vehicles table.
    lks_table:
        DynamoDB Table resource for cms-{stage}-lks-vehicle-state.
    live_plan_table:
        DynamoDB Table resource for cms-{stage}-live-plan (roster + mode).
    commands_table:
        DynamoDB Table resource for cms-{stage}-storage-commands.  Used for a
        GetItem keyed by each session's lastCommandId to populate commandStatus
        and reasonCode.  When None (or the row is absent), both fields are null.
    signal_catalog:
        Optional dict mapping string signal IDs to {name, unit, vssPath, dataType}.
        Populated from the Redis "signal_catalog:reverse" hash by the caller
        (index.py's route handler) so the route can return unit per signal.
        When None or {}, unit is null for every signal.
    """
    # ── 1. Vehicle lookup (VIN + onboardAgent) ────────────────────────────
    vehicle_resp = vehicles_table.get_item(
        Key={"vehicleId": vehicle_id},
        ProjectionExpression="vehicleId, vin",
    )
    vehicle_item = vehicle_resp.get("Item") or {}
    vin: str | None = vehicle_item.get("vin") or None

    # onboardAgent: True when the live-plan roster entry has mode='fwe',
    # whatever the state.  FG4.1 fix: removed the state=='live' requirement;
    # the UI needs to show the LKS section for all FWE cars, including those
    # still provisioning (the original state=='live' guard was overly narrow).
    onboard_agent = False
    roster_mode = None
    try:
        lp_resp = live_plan_table.get_item(
            Key={"planDate": "roster", "sk": vehicle_id},
            ProjectionExpression="#mo",
            ExpressionAttributeNames={"#mo": "mode"},
        )
        lp_item = lp_resp.get("Item") or {}
        roster_mode = lp_item.get("mode")
        onboard_agent = roster_mode == "fwe"
    except Exception:
        # Fail open: a roster-read error doesn't block the route.
        pass

    # ── 2. LKS items query (or empty when no VIN) ─────────────────────────
    parsed: dict
    if vin:
        items = _query_lks_all_items(vin, lks_table)
        parsed = _parse_items(items, signal_catalog=signal_catalog)
        # A car with no roster mode (agent started by /agent/start or an FWE simulation) is onboard
        # when an FWE agent has checked in (only a check-in writes SYNC.lastCheckinAt). An explicit
        # roster mode wins: a car moved to mqtt_direct stays off for the SYNC row's 30-day TTL.
        if not onboard_agent and roster_mode is None:
            for _item in items:
                if _item.get(_STATE_SK) == _SYNC_SK and _item.get(_F_LAST_CHECKIN_AT) is not None:
                    onboard_agent = True
                    break
    else:
        parsed = {
            "agent": {"lastCheckinAt": None, "heldSince": None},
            "templates": [],
            "sessions": [],
            "signals": [],
        }

    # ── 2b. Template filtering (when templates_table provided) ───────────
    # Names come from TEMPLATE# and SESSION# rows both: a session can outlive its status row.
    _names = {t["name"] for t in parsed["templates"]} | {s["template"] for s in parsed["sessions"]}
    if templates_table is not None and _names:
        desired = _desired_names(_names, vehicle_id, templates_table)
        parsed["templates"] = [t for t in parsed["templates"] if t["name"] in desired]
        parsed["sessions"] = [s for s in parsed["sessions"] if s["template"] in desired]

    # ── 3. Enrich sessions: commandStatus + reasonCode ────────────────────
    # Each session carries a lastCommandId written when the LKS command was
    # sent.  Read the matching commands-table row to get the current status
    # (e.g. "SENT", "SUCCEEDED", "FAILED") and the numeric reasonCode FWE
    # returns on failure.  Missing row → both null.
    for session in parsed["sessions"]:
        cmd_id = session.get("lastCommandId")
        if cmd_id and commands_table is not None:
            try:
                cmd_resp = commands_table.get_item(Key={"commandId": cmd_id})
                cmd_item = cmd_resp.get("Item") or {}
                session["commandStatus"] = cmd_item.get("status")
                session["reasonCode"] = _to_num(cmd_item.get("reasonCode"))
            except Exception:
                pass  # leave commandStatus/reasonCode as null

    return {
        "vehicleId": vehicle_id,
        "vin": vin,
        "onboardAgent": onboard_agent,
        "agent": parsed["agent"],
        "templates": parsed["templates"],
        "sessions": parsed["sessions"],
        "signals": parsed["signals"],
    }
