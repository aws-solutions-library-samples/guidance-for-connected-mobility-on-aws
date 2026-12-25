# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Item keys and field names for the two Last Known State tables (spec 2026-12-01-fwe-last-known-state, Design B).

Every Python writer and reader of these tables (data-processing template routes, the ingest Lambda, the commands Lambda,
main_api) builds keys through this module, so the shapes can't drift between bundles. The Flink sync (Java, Group 3) mirrors
these constants and a parity test pins them.

``cms-{stage}-state-templates`` (written only by the data-processing API and the built-in seed script):
    pk ``TEMPLATE#{name}``, sk ``DEF``                 one template definition
    pk ``TEMPLATE#{name}``, sk ``ASSIGN#{vehicleId}``  one assignment (attribute ``vin`` feeds GSI ``vin-index``)

``cms-{stage}-lks-vehicle-state`` (pk ``vin``, the car's thing name):
    sk ``SYNC``                processor: what CMS sent the car; ``sent`` maps sync ID -> SENT_* fields
    sk ``TEMPLATE#{name}``     processor: deployment status of one template on the car
    sk ``SESSION#{name}``      commands Lambda (command fields) and ingest Lambda (data fields)
    sk ``SIGNAL#{signalId}``   ingest Lambda: the last value, written only when its car time is newer

Stdlib only; no I/O at import.
"""
from __future__ import annotations

# ── cms-{stage}-state-templates ──────────────────────────────────────────────
TEMPLATES_PK = "pk"
TEMPLATES_SK = "sk"
TEMPLATE_PK_PREFIX = "TEMPLATE#"
DEF_SK = "DEF"
ASSIGN_SK_PREFIX = "ASSIGN#"
VIN_INDEX = "vin-index"

# DEF fields
F_NAME = "name"
F_DESCRIPTION = "description"
F_SIGNAL_IDS = "signalIds"
F_BUILT_IN = "builtIn"
F_AUTO_DEPLOY = "autoDeploy"
F_DEFAULT_STRATEGY = "defaultStrategy"
F_OWNER = "owner"
F_CREATED_AT = "createdAt"
F_UPDATED_AT = "updatedAt"
F_CONTENT_UPDATED_AT = "contentUpdatedAt"
# ASSIGN fields
F_VEHICLE_ID = "vehicleId"
F_VIN = "vin"
F_STRATEGY = "strategy"
F_ASSIGNED_BY = "assignedBy"
F_ASSIGNED_AT = "assignedAt"
F_FLEET_ID = "fleetId"          # the vehicle's fleet when assigned; lets reads filter by the caller's fleets

# ── cms-{stage}-lks-vehicle-state ────────────────────────────────────────────
STATE_PK = "vin"
STATE_SK = "sk"
SYNC_SK = "SYNC"
STATUS_SK_PREFIX = "TEMPLATE#"
SESSION_SK_PREFIX = "SESSION#"
SIGNAL_SK_PREFIX = "SIGNAL#"
F_TTL = "ttl"

# SYNC fields
F_SENT = "sent"                      # map: sync ID -> {SENT_TEMPLATE, SENT_SIGNAL_IDS, SENT_MANIFEST, SENT_AT}
SENT_TEMPLATE = "template"
SENT_SIGNAL_IDS = "signalIds"
SENT_MANIFEST = "manifest"
SENT_AT = "sentAt"
F_LAST_VERSION = "lastVersion"
F_LAST_SENT_AT = "lastSentAt"
F_LAST_SENT_MANIFEST = "lastSentManifest"
F_HELD_IDS = "heldIds"
F_HELD_SINCE = "heldSince"
F_LAST_CHECKIN_AT = "lastCheckinAt"   # epoch ms (every time field in both tables is epoch ms unless named *At ISO)

# TEMPLATE# status fields (values of F_SYNC_STATUS as in stage 1's CheckinReconciler)
F_SYNC_ID = "syncId"
F_SYNC_STATUS = "syncStatus"
F_CAR_SYNC_ID = "carSyncId"
F_CAR_SYNC_SINCE = "carSyncSince"
F_SYNC_REASON = "syncReason"
F_UNDECODABLE_SIGNALS = "undecodableSignals"
STATUS_HEALTHY = "HEALTHY"
STATUS_VALUES = ("HEALTHY", "OUTDATED", "PENDING", "MISSING", "NOT_SENT")

# SESSION# fields. Command fields are written by the commands Lambda, data fields by the ingest Lambda.
F_LAST_COMMAND_ID = "lastCommandId"
F_LAST_OPERATION = "lastOperation"   # fetch_snapshot | activate | deactivate
F_LAST_SENT_COMMAND_AT = "lastCommandAt"
F_WATCH_UNTIL = "watchUntil"         # epoch ms; set by activate, set to the command time by deactivate
F_LAST_SNAPSHOT_AT = "lastSnapshotAt"  # epoch ms of the last fetch_snapshot (activate also sends one)
F_LAST_DATA_AT = "lastDataAt"        # receive time (epoch ms) of the newest data for this template
F_LAST_DATA_CAR_TIME = "lastDataCarTimeMs"
OPERATIONS = ("fetch_snapshot", "activate", "deactivate")

# SIGNAL# fields
F_SIGNAL_ID = "signalId"
F_SIGNAL_NAME = "name"
F_VALUE = "value"
F_VALUE_TYPE = "valueType"           # the FWE oneof field name, e.g. double_value
F_CAR_TIME = "carTimeMs"
F_RECEIVED_AT = "receivedAt"
F_TEMPLATE = "template"
# VSS 6.1 (spec 2026-12-07-vss-6-1-signal-alignment D11, review g3d4b cycle 2 W1): the release's ingest sets
# F_VSS_UNITS = VSS_UNITS_MARKER (DynamoDB String) on a SIGNAL# item in the same write as a value in VSS 6.1 units, and
# removes it with a value that is not (handler._stored_in_vss_units). main_api reads a marked item as VSS and an unmarked
# one as old units, whatever its receivedAt: the LKS stack deploys before VSS_UNITS_SWITCH_MS is recorded.
F_VSS_UNITS = "vssUnits"
VSS_UNITS_MARKER = "6.1"


def template_pk(name: str) -> str:
    return f"{TEMPLATE_PK_PREFIX}{name}"


def assign_sk(vehicle_id: str) -> str:
    return f"{ASSIGN_SK_PREFIX}{vehicle_id}"


def status_sk(name: str) -> str:
    return f"{STATUS_SK_PREFIX}{name}"


def session_sk(name: str) -> str:
    return f"{SESSION_SK_PREFIX}{name}"


def signal_sk(signal_id: int) -> str:
    if isinstance(signal_id, bool) or not isinstance(signal_id, int) or signal_id < 1:
        raise ValueError(f"signal id must be a positive int; got {signal_id!r}")
    return f"{SIGNAL_SK_PREFIX}{signal_id}"
