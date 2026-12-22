"""Single source of truth for "is this vehicle connected".

Spec: `.kiro/specs/2026-08-19-cms-connection-status-single-source/spec.md`

Why this module exists
---------------------
Three read paths each had their own rule, over three differently-named timestamp
fields, with three windows (120 s, 5 minutes, 30 days). Worse, the 120 s window
never actually applied to the field the simulator writes: `index.py` parsed the
stamp with ``int(lc) if lc.isdigit() else int(float(lc))``, the simulator writes
`lastSeenAt` as ISO-8601 and never writes `lastConnectedAt`, so ``float(...)``
raised, a bare ``except Exception: pass`` swallowed it, and the timestamp
defaulted to 0 — demoting **every** such vehicle to `disconnected` regardless of
freshness. A healthy, actuating vehicle read as offline.

See `issues/2026-08-19-cms-presence-lastseenat-stale-and-no-reaper/`.

Placement note: this lives inside `main_api/` rather than a shared `_lib/`
because `ui_stack.py:1909` bundles the handler with
``Code.from_asset(".../handlers/main_api")`` — a sibling package would not ship.

Design rules
------------
* **Never promotes.** A stored `disconnected` stays `disconnected`. Only
  `PresenceLoop.notify_connected` may assert `connected`, and only on a verified
  SUBACK — see `issues/2026-07-31-fake-connected-status-regression/`.
* **Fails closed.** Absent status, absent stamp, or an unparseable stamp all
  yield `disconnected`.
* **Logs on unparseable input** rather than swallowing, which is the specific
  mechanism that hid the bug above.
* **Pure.** No boto3, no clock read when ``now_ms`` is supplied, so callers and
  tests are deterministic.
"""
from __future__ import annotations

import logging
import numbers
import time
from datetime import datetime, timezone
from typing import Any, Mapping

logger = logging.getLogger(__name__)

CONNECTED = "connected"
DISCONNECTED = "disconnected"

# Seconds of silence after which a stored `connected` is no longer believed.
#
# 180 s = three missed heartbeats. PresenceLoop.heartbeat() refreshes lastSeenAt
# every 60 s and only advances its throttle stamp on a SUCCESSFUL write, so an
# isolated failure retries on the next 9 s tick. Three windows tolerates a short
# DynamoDB brownout without flipping an entire fleet to offline, which two
# windows (the previous 120 s) would not.
#
# COUPLED CONSTANT: must stay at least 3x above
# services/simulation/realtime_telemetry_simulator.py::PresenceLoop._HEARTBEAT_INTERVAL_S.
# Enforced by services/simulation/tests/test_staleness_coupling.py — change both
# together or that test fails.
STALENESS_WINDOW_S = 180

# connectionSource written by the IoT lifecycle processor (spec
# 2026-12-10-one-cloud-connection-per-car D7). IoT Core publishes `disconnected` on a
# keep-alive timeout as well as on a clean disconnect, so such a row's status is
# authoritative and gets no staleness demotion; rows written the old way keep it.
LIFECYCLE_SOURCE = "iot-lifecycle"

# Timestamp fields the freshest stamp is taken from (resolve_last_seen_ms reads
# all of them; the order only decides log order). Three names exist in the wild:
# lastConnectedAt (epoch ms, some paths), lastSeenAt (ISO-8601, written by the
# simulator's PresenceLoop), lastConnected (ISO, older rows).
_TIMESTAMP_FIELDS = ("lastConnectedAt", "lastSeenAt", "lastConnected")


def parse_timestamp_ms(value: Any) -> int | None:
    """Parse a timestamp to epoch milliseconds, or None if unparseable.

    Accepts epoch-ms numbers, numeric strings, and ISO-8601 (with or without
    timezone; naive values are treated as UTC). Returns None rather than raising
    so the caller can fail closed and log.
    """
    if value is None:
        return None

    # Bool is a subclass of int; reject it explicitly rather than reading True as 1.
    if isinstance(value, bool):
        return None

    if isinstance(value, numbers.Number):
        return int(value)

    if not isinstance(value, str):
        return None

    raw = value.strip()
    if not raw:
        return None

    # Epoch ms as a string, including a decimal form.
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        pass

    # ISO-8601. Accept a trailing Z, which fromisoformat rejects before 3.11.
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


# A stamp further ahead of the reader's clock than this is not believed: it would keep a
# car "connected" until that future time (a bad device clock, a seconds/ms mix-up, a bad
# writer). Ignored like an unparseable stamp, so the next-freshest field decides.
# Security review S1 of issues/2026-10-18-last-seen-picks-first-timestamp/ (prompt 160).
FUTURE_SKEW_S = 300


def _too_far_ahead(stamp_ms: int, now_ms: int | None) -> bool:
    return now_ms is not None and stamp_ms > now_ms + FUTURE_SKEW_S * 1000


def resolve_last_seen_ms(meta: Mapping[str, Any], now_ms: int | None = None) -> int | None:
    """Return the freshest parseable stamp from the known fields, or None.

    Every field is read and the newest wins, so a stale `lastConnectedAt` from an
    earlier run cannot hide a fresh `lastSeenAt` heartbeat. An unparseable field
    is logged and skipped, never counted as fresh. With ``now_ms``, a stamp more than
    FUTURE_SKEW_S ahead of it is logged and skipped the same way.
    See issues/2026-10-18-last-seen-picks-first-timestamp/.
    """
    newest = None
    for field in _TIMESTAMP_FIELDS:
        if field not in meta:
            continue
        parsed = parse_timestamp_ms(meta.get(field))
        if parsed is None:
            logger.warning(
                "connection_status: unparseable %s=%r for vehicleId=%r; "
                "treating as unknown and failing closed",
                field, meta.get(field), meta.get("vehicleId"),
            )
            continue
        if _too_far_ahead(parsed, now_ms):
            logger.warning(
                "connection_status: %s=%r for vehicleId=%r is more than %d s in the "
                "future; ignoring it",
                field, meta.get(field), meta.get("vehicleId"), FUTURE_SKEW_S,
            )
            continue
        if newest is None or parsed > newest:
            newest = parsed
    return newest


def _lifecycle_wrote_last(meta: Mapping[str, Any]) -> bool:
    """True only while the IoT lifecycle processor is the row's last writer (spec D7).

    IoT Core sends `disconnected` on a keep-alive timeout, so a lifecycle `connected`
    needs no staleness demotion. But other writers still set `connected` without
    touching `connectionSource` (an old car's sidecar, an MQTT Direct worker); once one
    of them moves a timestamp past the lifecycle event, the row is theirs and the 180 s
    rule applies again (Group 3 review cycle 1, Warning 1).
    """
    if meta.get("connectionSource") != LIFECYCLE_SOURCE:
        return False
    try:
        event_ms = int(meta.get("lifecycleEventMs"))
    except (TypeError, ValueError):
        return False
    return resolve_last_seen_ms(meta) == event_ms


def resolve_connection_status(
    meta: Mapping[str, Any], now_ms: int | None = None, *, message_ts: Any = None
) -> str:
    """Return 'connected' or 'disconnected' for a vehicles-table item.

    Demotes a stored `connected` to `disconnected` once the freshest known stamp
    is older than STALENESS_WINDOW_S. Never promotes.

    ``message_ts`` is one more freshness stamp, kept out of the record's own fields:
    the Redis meta ``lastSeenAt`` (Flink's processing time for the vehicle's latest
    message, FleetWise or not), which the vehicle-detail route carries as
    ``metaLastSeenAt``. The route passes it when it re-derives on the merged record,
    and only while the vehicles row itself says connected, because the row's
    ``lastSeenAt`` is only the MQTT connect time (plus the idle heartbeat) while an
    MQTT-direct car drives or charges. Without it a car sending every 15 s read
    disconnected 180 s after connect (issues/2026-10-30-charging-live-state/).
    It counts only as freshness: a stored status that is not `connected`, and an
    OEM1 car, stay `disconnected`. Unparseable values are logged and ignored.
    """
    # OEM1 / cloud-telemetry vehicles never report 'connected'.
    #
    # "connected" in this system means a live MQTT device session — the thing the
    # presence loop maintains and the thing remote commands ride on. An OEM1
    # vehicle's data arrives through the cloud connector instead, so it has no
    # such session and the concept does not apply to it. Reporting 'connected'
    # would assert a device link that does not exist.
    #
    # Product decision 2026-08-19: do not show connected for OEM1 cars.
    #
    # Safe for their command affordances: VehicleDetailView routes OEM1 vehicles
    # to OEM1RemoteCommandsPanel, which does not take connectionStatus at all —
    # only the non-OEM1 RemoteCommandsPanel is gated on it. Their broader "active"
    # status is unaffected, since that is a separate 30-day concept in
    # calculateVehicleStatus.
    #
    # `oem_source` is the same discriminator the UI uses (`isOEM1Vehicle` in
    # fleet-types.ts is `v.oem_source === 'oem1'`). As of this change 48 of 59
    # staging vehicles are oem_source='oem1' and none carries a connectionStatus,
    # so this is a guard against a future writer rather than a fix for a live
    # symptom — before today's fail-closed default, all 48 would have defaulted
    # to 'connected'.
    if str(meta.get("oem_source") or "").strip().lower() == "oem1":
        return DISCONNECTED

    stored = str(meta.get("connectionStatus") or DISCONNECTED).strip().lower()
    if stored != CONNECTED:
        # Includes the absent case: fail closed rather than assuming connected.
        return DISCONNECTED

    if _lifecycle_wrote_last(meta):
        return CONNECTED

    if now_ms is None:
        now_ms = int(time.time() * 1000)

    last_ms = resolve_last_seen_ms(meta, now_ms)
    if message_ts is not None:
        message_ms = parse_timestamp_ms(message_ts)
        if message_ms is None:
            logger.warning(
                "connection_status: unparseable message_ts=%r for vehicleId=%r; "
                "ignoring it",
                message_ts, meta.get("vehicleId"),
            )
        elif _too_far_ahead(message_ms, now_ms):
            logger.warning(
                "connection_status: message_ts=%r for vehicleId=%r is more than %d s in "
                "the future; ignoring it",
                message_ts, meta.get("vehicleId"), FUTURE_SKEW_S,
            )
        elif last_ms is None or message_ms > last_ms:
            last_ms = message_ms
    if last_ms is None:
        logger.info(
            "connection_status: vehicleId=%r stored connected but no parseable "
            "timestamp; reporting disconnected",
            meta.get("vehicleId"),
        )
        return DISCONNECTED

    if (now_ms - last_ms) > STALENESS_WINDOW_S * 1000:
        return DISCONNECTED
    return CONNECTED
