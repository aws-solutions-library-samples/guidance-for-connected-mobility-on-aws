"""Internal diagnostic-reads route — POST /internal/diagnostic-reads and /results (AVX Tier 2).

Spec: 2026-11-10-quality-agent-sovd-reads D1-D5.
Daily counter: commandId = "maker-read-cap#<UTC date>", conditional UpdateItem, cap 60/day, TTL 3 days.
Idempotency marker: commandId = "qr-inv-" + 40-hex sha256(investigation_id), purpose
"quality_investigation_marker", written (conditional) BEFORE the first publish; on redelivery the
marker is read BEFORE the online pick and its chosen list is replayed verbatim.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from botocore.exceptions import ClientError
except ImportError:  # pragma: no cover
    ClientError = Exception  # type: ignore

try:
    from services.fleet_intelligence import moves
except ModuleNotFoundError:  # pragma: no cover
    import moves  # type: ignore

_LOG = logging.getLogger(__name__)

INTERNAL_DIAGNOSTIC_READS_RESOURCE = "/api/v1/fleet-intelligence/internal/diagnostic-reads"
INTERNAL_DIAGNOSTIC_RESULTS_RESOURCE = "/api/v1/fleet-intelligence/internal/diagnostic-reads/results"

#: Demo fleet IDs eligible for maker diagnostic reads (spec D5; never from config/env).
DEMO_FLEET_IDS: frozenset[str] = frozenset({
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
})

# Allowed command types (spec D2): enforced before any VIN lookup, publish or write.
_ALLOWED_COMMAND_TYPES: frozenset[str] = frozenset({"read_dtcs", "read_identity"})

_PHASE_TO_COMMAND_TYPE: dict[str, str] = {
    "dtcs": "read_dtcs",
    "identity": "read_identity",
}

_ISSUED_BY = "avx-quality-agent"
_PURPOSE = "quality_investigation"
_MARKER_PURPOSE = "quality_investigation_marker"
_CEILING = 15               # hard per-investigation cap (spec D3)
_MAX_CANDIDATES = 200       # ranked candidates per role (spec D3)
_DAILY_CAP = 60             # cars per UTC day (spec D3)
_DAILY_COUNTER_TTL_DAYS = 3
_ONLINE_WINDOW_SECONDS = 10 * 60   # 10 minutes (spec D3)
_COMMANDS_ROW_TTL_DAYS = 7
_CORS = {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"}
_TOPIC_TEMPLATE = "cms/commands/things/{vin}/executions/{correlation_id}/sovd/request"

# Results: each command_id must be a qr- id (spec D5; non-matching → 400, never 500).
# Pattern has no anchors — use with re.fullmatch / .fullmatch() (MUST 5).
_COMMAND_ID_RE = re.compile(r"qr-[0-9a-f]{40}")


class _SkipCounter(Exception):
    """Internal: nothing to count (identity phase or a retry)."""


def _err(status: int, message: str) -> dict[str, Any]:
    return {"statusCode": status, "headers": _CORS, "body": json.dumps({"error": message})}


def _plain(value: Any) -> Any:
    """DynamoDB values to JSON-safe ones: Decimal -> int or float, recursively.

    A responded row's ``response`` map comes back from DynamoDB with every number as a
    ``Decimal``, which ``json.dumps`` refuses.
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _ok(body: dict) -> dict[str, Any]:
    return {"statusCode": 200, "headers": _CORS, "body": json.dumps(_plain(body))}


def _correlation_id(investigation_id: str, vin: str, command_type: str, attempt: int) -> str:
    """qr- + first 40 hex of sha256(investigation_id|vin|command_type|attempt) (spec D5)."""
    raw = f"{investigation_id}|{vin}|{command_type}|{attempt}".encode()
    return "qr-" + hashlib.sha256(raw).hexdigest()[:40]


def _marker_id(investigation_id: str) -> str:
    """Per-investigation idempotency marker key (G2 W2 fix / FA2b MUST 1).

    Format: 'qr-inv-' + first 40 hex of sha256(investigation_id).
    The 'inv-' prefix contains non-hex chars, so this key does NOT match
    _COMMAND_ID_RE; read_results rejects it with 400 on input validation (MUST 5).
    The row carries no vehicleId, keeping it out of vehicleId-index.
    """
    return "qr-inv-" + hashlib.sha256(investigation_id.encode()).hexdigest()[:40]


def _err_code(exc: BaseException) -> str:
    """A ClientError's code, else the exception's class name (for logs only)."""
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "ClientError"))
    return type(exc).__name__


def _try_delete_marker(commands_table: Any, marker_key: str, created_at: str) -> None:
    """Conditionally delete the investigation marker — same guard as the 429 path."""
    try:
        commands_table.delete_item(
            Key={"commandId": marker_key},
            ConditionExpression="#p = :p AND createdAt = :c",
            ExpressionAttributeNames={"#p": "purpose"},
            ExpressionAttributeValues={":p": _MARKER_PURPOSE, ":c": created_at},
        )
    except Exception as del_exc:  # best effort: the caller re-raises the original error
        _LOG.warning("diagnostic-reads: marker cleanup failed: %s", _err_code(del_exc))


def _try_delete_car_row(commands_table: Any, corr_id: str) -> None:
    """Conditionally delete a car's commands row (guards: status must still be SENT).

    Called when a publish fails so that only successfully-published cars have rows.
    """
    try:
        commands_table.delete_item(
            Key={"commandId": corr_id},
            ConditionExpression="#s = :sent",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":sent": "SENT"},
        )
    except Exception as del_exc:  # best effort: the caller re-raises the original error
        _LOG.warning("diagnostic-reads: row cleanup after a failed put or publish failed: %s",
                     _err_code(del_exc))


def _replay_from_marker(
    marker: dict | None,
    investigation_id: str,
    command_type: str,
    attempt: int,
    *,
    commands_table: Any,
) -> dict[str, Any]:
    """Return a no-op replay response from an existing investigation marker (FA2b MUST 2).

    Filters to cars whose commands row still exists (MUST 3: a row is deleted when its
    publish failed, so only successfully-published cars appear in the replay).
    Returns the first dispatch's offline/ineligible counts stored in the marker (MUST 3).
    No new online pick, no publish, no daily counter change.
    """
    if marker is None:
        # Very unlikely (marker deleted between failed put and re-read); return empty.
        return _ok({
            "chosen": [],
            "offline": {"affected": 0, "controls": 0},
            "ineligible": {"affected": 0, "controls": 0},
            "daily": {"used": 0, "cap": _DAILY_CAP},
        })
    # Only replay cars whose commands row still exists (MUST 3).
    chosen = []
    for entry in (marker.get("chosen") or []):
        vin = entry["vin"]
        cid = _correlation_id(investigation_id, vin, command_type, attempt)
        row = commands_table.get_item(Key={"commandId": cid}).get("Item")
        if row is None:
            continue
        chosen.append({"vin": vin, "role": entry["role"], "command_id": cid})
    # Return stored offline/ineligible (MUST 3; default 0/0 for older markers).
    offline = marker.get("offline_resp") or {"affected": 0, "controls": 0}
    ineligible = marker.get("ineligible_resp") or {"affected": 0, "controls": 0}
    return _ok({
        "chosen": chosen,
        "offline": offline,
        "ineligible": ineligible,
        "daily": {"used": 0, "cap": _DAILY_CAP},
    })


def _is_online(vehicle_row: dict, now: datetime) -> bool:
    """True if connectionStatus==connected and lastSeenAt within 10 min of now (spec D3)."""
    if vehicle_row.get("connectionStatus") != "connected":
        return False
    last_seen_str = vehicle_row.get("lastSeenAt")
    if not isinstance(last_seen_str, str):
        return False
    try:
        last_seen = datetime.fromisoformat(last_seen_str)
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        now_utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        age = (now_utc - last_seen.astimezone(timezone.utc)).total_seconds()
        return age <= _ONLINE_WINDOW_SECONDS
    except (ValueError, OverflowError):
        return False


def dispatch_reads(
    event: Any,
    body: Any,
    *,
    role_arn: str,
    tables: dict[str, str],
    iot_client: Any,
    now: datetime,
) -> dict[str, Any]:
    """POST /internal/diagnostic-reads — dispatch a SOVD read phase to online demo-fleet cars.

    Order: caller check (D1) → allowlist check (D2, before any VIN lookup) → body validation →
    dtcs attempt-0: marker read (before pick) → online pick → marker put (before counter/publish)
    → daily cap → rows before publishes (D5, FA2b).
    identity/retry: direct VIN list → rows before publishes.
    """
    # ── 1. Caller check (D1) ─────────────────────────────────────────────────
    if not moves.is_internal_caller(event, role_arn):
        return _err(403, "Not authorized")

    # ── 2. Allowlist check — BEFORE any VIN lookup, publish or write (D2) ────
    if not isinstance(body, dict):
        return _err(400, "Request body is required.")

    phase = body.get("phase")
    # Phase must be a str; a list/int/None would be unhashable or give a wrong type error.
    if not isinstance(phase, str):
        return _err(400, "phase must be a string.")

    command_type = _PHASE_TO_COMMAND_TYPE.get(phase, "")
    if command_type not in _ALLOWED_COMMAND_TYPES:
        return _err(400, f"Phase {phase!r} is not an allowed diagnostic read type.")

    # ── 3. Required fields ───────────────────────────────────────────────────
    investigation_id = body.get("investigation_id")
    if not isinstance(investigation_id, str) or not investigation_id:
        return _err(400, "investigation_id is required.")

    attempt = body.get("attempt", 0)
    # bool is a subclass of int in Python; True/False must be rejected.
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt not in (0, 1):
        return _err(400, "attempt must be an integer 0 or 1.")

    # ── 4. Route based on phase/attempt ──────────────────────────────────────
    # identity or attempt==1: carry vins (the dtcs phase's chosen list); refuse candidate lists.
    # dtcs attempt==0: carry candidate lists; refuse vins.
    use_vins_path = (phase == "identity" or attempt == 1)

    if use_vins_path:
        if "vins" not in body:
            return _err(400, "vins is required for identity phase or retry (attempt 1).")
        if "affected" in body or "controls" in body:
            return _err(400,
                        "Candidate lists (affected/controls) must not be sent for identity "
                        "phase or retry.")
    else:
        # dtcs attempt 0: candidate lists path; vins must not be present.
        if "vins" in body:
            return _err(400,
                        "vins must not be sent for dtcs phase attempt 0; "
                        "use affected/controls.")

    import boto3
    ddb = boto3.resource("dynamodb")
    vehicles_table = ddb.Table(tables["vehicles"])
    commands_table = ddb.Table(tables["commands"])

    # marker_key is set only for dtcs attempt 0 (use_vins_path == False).
    # Needed after the if/else for the conditional put (MUST 3).
    marker_key: str | None = None

    if use_vins_path:
        # Identity phase / retry: direct VIN list already chosen by dtcs phase.
        raw_vins = body.get("vins") or []
        if not isinstance(raw_vins, list) or not all(isinstance(v, str) for v in raw_vins):
            return _err(400, "vins must be a list of VINs.")
        if len(raw_vins) > _CEILING:
            return _err(400, f"At most {_CEILING} vins.")
        chosen: list[dict] = []
        for vin in raw_vins:
            first = commands_table.get_item(
                Key={"commandId": _correlation_id(investigation_id, vin, "read_dtcs", 0)},
            ).get("Item")
            if not first or first.get("purpose") != _PURPOSE or first.get("vin") != vin:
                return _err(400, f"VIN {vin} was not chosen by this investigation's dtcs phase.")
            chosen.append({"vin": vin, "role": "provided"})
        offline_resp: dict[str, int] = {"affected": 0, "controls": 0}
        ineligible_resp: dict[str, int] = {"affected": 0, "controls": 0}
    else:
        # dtcs phase attempt 0.

        # ── 4a. Validate body BEFORE reading the marker (MUST 6) ──────────────
        # Online pick from ranked candidate lists (D3).
        affected_vins = body.get("affected") or []
        controls_vins = body.get("controls") or []
        want = body.get("want") or {}
        if not isinstance(want, dict):
            return _err(400, "want must be an object.")
        n_affected = want.get("affected", 10)
        n_controls = want.get("controls", 5)
        if (not isinstance(n_affected, int) or isinstance(n_affected, bool)
                or not isinstance(n_controls, int) or isinstance(n_controls, bool)
                or not 0 <= n_affected <= _CEILING or not 0 <= n_controls <= _CEILING):
            return _err(400, f"want counts must be integers from 0 to {_CEILING}.")

        if not isinstance(affected_vins, list) or not isinstance(controls_vins, list):
            return _err(400, "affected and controls must be lists.")
        if len(affected_vins) > _MAX_CANDIDATES or len(controls_vins) > _MAX_CANDIDATES:
            return _err(400, f"At most {_MAX_CANDIDATES} candidates per role.")
        if not all(isinstance(v, str) for v in affected_vins + controls_vins):
            return _err(400, "Candidates must be VIN strings.")

        # ── 4b. Idempotency marker: read AFTER validation (MUST 6; FA2b MUST 1) ─
        marker_key = _marker_id(investigation_id)
        _existing_marker = commands_table.get_item(Key={"commandId": marker_key}).get("Item")
        if _existing_marker is not None:
            # Redelivery: replay exactly the first dispatch's cars (FA2b MUST 2).
            # No new online pick, no publish, no daily counter change.
            return _replay_from_marker(_existing_marker, investigation_id, command_type, attempt,
                                       commands_table=commands_table)

        # ── 4c. Deduplicate candidates across roles (MUST 5; first role wins) ──
        seen_vins: set[str] = set()
        deduped_affected: list[str] = []
        for vin in affected_vins:
            if vin not in seen_vins:
                seen_vins.add(vin)
                deduped_affected.append(vin)
        deduped_controls: list[str] = []
        for vin in controls_vins:
            if vin not in seen_vins:
                seen_vins.add(vin)
                deduped_controls.append(vin)

        def _pick_online(
            vins_list: list, role: str, want_n: int
        ) -> tuple[list[dict], int, int]:
            """Return (online_cars, offline_count, ineligible_count).

            Ineligible: VIN not in the vehicles table, or not in DEMO_FLEET_IDS.
            Skipped silently — not published to, not counted against online/offline.
            (D5 amended: a stale ADP control VIN must not refuse the whole request.)
            """
            online: list[dict] = []
            offline_count = 0
            ineligible_count = 0
            for vin in vins_list:
                if len(online) >= want_n:
                    break
                row = vehicles_table.get_item(Key={"vehicleId": vin}).get("Item")
                if row is None or row.get("fleetId") not in DEMO_FLEET_IDS:
                    ineligible_count += 1
                    continue
                if _is_online(row, now):
                    online.append({"vin": vin, "role": role})
                else:
                    offline_count += 1
            return online, offline_count, ineligible_count

        chosen_affected, offline_affected, ineligible_affected = _pick_online(
            deduped_affected, "affected", n_affected
        )
        chosen_controls, offline_controls, ineligible_controls = _pick_online(
            deduped_controls, "control", n_controls
        )

        chosen = chosen_affected + chosen_controls
        offline_resp = {"affected": offline_affected, "controls": offline_controls}
        ineligible_resp = {"affected": ineligible_affected, "controls": ineligible_controls}

    # Apply hard ceiling (D3)
    if len(chosen) > _CEILING:
        chosen = chosen[:_CEILING]

    if not chosen:
        return _ok({
            "chosen": [],
            "offline": offline_resp,
            "ineligible": ineligible_resp,
            "daily": {"used": 0, "cap": _DAILY_CAP},
        })

    # ── 5. Assign correlation IDs ─────────────────────────────────────────────
    for car in chosen:
        car["command_id"] = _correlation_id(investigation_id, car["vin"], command_type, attempt)

    # ── 5b. Put marker BEFORE counter or any publish (FA2b MUST 3) ────────────
    # Only for dtcs attempt-0 (marker_key is None on the vins path).
    if marker_key is not None:
        now_utc_m = (now.replace(tzinfo=timezone.utc)
                     if now.tzinfo is None else now.astimezone(timezone.utc))
        marker_ttl = int((now_utc_m + timedelta(days=_COMMANDS_ROW_TTL_DAYS)).timestamp())
        try:
            commands_table.put_item(
                Item={
                    "commandId": marker_key,
                    "purpose": _MARKER_PURPOSE,
                    "chosen": [{"vin": c["vin"], "role": c["role"]} for c in chosen],
                    "offline_resp": offline_resp,       # for replay (MUST 3)
                    "ineligible_resp": ineligible_resp, # for replay (MUST 3)
                    "createdAt": now.isoformat(),
                    "ttl": marker_ttl,
                    # No vehicleId: keeps this row out of vehicleId-index.
                },
                ConditionExpression="attribute_not_exists(commandId)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            # Concurrent delivery won the marker race: re-read and replay (FA2b MUST 3).
            reread = commands_table.get_item(Key={"commandId": marker_key}).get("Item")
            return _replay_from_marker(reread, investigation_id, command_type, attempt,
                                       commands_table=commands_table)

    # Steps 5c-7 run inside one handler (review g2 c3 W1): any error before the first
    # publish drops the marker, so a redelivery picks again instead of replaying an
    # empty dispatch (which AVX would record as "none of the cars was online").
    _published_any = False
    try:
        # ── 5c. Split into existing (replay) vs new ───────────────────────────────
        existing_items: list[dict] = []
        new_items: list[dict] = []
        for car in chosen:
            existing = commands_table.get_item(Key={"commandId": car["command_id"]}).get("Item")
            (existing_items if existing is not None else new_items).append(car)

        if not new_items:
            # Full replay: return existing rows without touching the daily counter (D5).
            return _ok({
                "chosen": existing_items,
                "offline": offline_resp,
                "ineligible": ineligible_resp,
                "daily": {"used": 0, "cap": _DAILY_CAP},
            })

        # The daily cap counts cars, so only the dtcs phase's first dispatch counts: identity
        # reads and retries go only to cars that dispatch already counted (checked above).
        if command_type != "read_dtcs" or attempt != 0:
            n_counted = 0
        else:
            n_counted = len(new_items)

        # ── 6. Daily counter — conditional UpdateItem (D3) ───────────────────────
        now_utc = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        today_str = now_utc.strftime("%Y-%m-%d")
        cap_key = f"maker-read-cap#{today_str}"
        n_new = n_counted
        cap_ttl = int((now_utc + timedelta(days=_DAILY_COUNTER_TTL_DAYS)).timestamp())
        # Condition: only update if adding n_new won't exceed _DAILY_CAP.
        max_before = _DAILY_CAP - n_new

        daily_used = 0
        try:
            if n_new == 0:
                raise _SkipCounter
            cap_resp = commands_table.update_item(
                Key={"commandId": cap_key},
                UpdateExpression="ADD #cnt :n SET #ttl = if_not_exists(#ttl, :ttl)",
                ConditionExpression="attribute_not_exists(#cnt) OR #cnt <= :max_before",
                ExpressionAttributeNames={"#cnt": "count", "#ttl": "ttl"},
                ExpressionAttributeValues={
                    ":n": n_new,
                    ":max_before": max_before,
                    ":ttl": cap_ttl,
                },
                ReturnValues="ALL_NEW",
            )
            daily_used = int(cap_resp["Attributes"].get("count", n_new))
        except _SkipCounter:
            pass
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                # No car was asked: drop this dispatch's marker, or a redelivery would replay
                # reads that were never sent (and never answer 429 again).
                if marker_key is not None:
                    _try_delete_marker(commands_table, marker_key, now.isoformat())
                return {"statusCode": 429, "headers": _CORS,
                        "body": json.dumps({"error": "Daily read limit reached."})}
            raise  # nothing published yet: the handler below drops the marker (MUST 1)

        # ── 7. Write commands row BEFORE publish (FA2b MUST 4) ───────────────────
        # Putting the row first means a ConditionalCheckFailed = another instance already
        # wrote it; we skip the publish rather than sending a duplicate read command.
        issued_at = now.isoformat()
        timestamp_ms = int(now.timestamp() * 1000)

        for car in new_items:
            vin = car["vin"]
            corr_id = car["command_id"]
            topic = _TOPIC_TEMPLATE.format(vin=vin, correlation_id=corr_id)
            ttl = int((now_utc + timedelta(days=_COMMANDS_ROW_TTL_DAYS)).timestamp())
            components: list[str] = ["*"]

            payload: dict[str, Any] = {
                "command_type": command_type,
                "correlation_id": corr_id,
                "vehicle_id": vin,
                "vin": vin,
                "components": components,
                "issued_at_ms": timestamp_ms,
                "issued_by": _ISSUED_BY,
            }
            if command_type == "read_dtcs":
                payload["include_freeze_frame"] = True

            item: dict[str, Any] = {
                "commandId": corr_id,
                "vehicleId": vin,
                "vin": vin,
                "type": "sovd",
                "commandType": command_type,
                "status": "SENT",
                "correlationId": corr_id,
                "components": components,   # list, never a set (memory trap)
                "issuedAt": issued_at,
                "timestamp": timestamp_ms,
                "topic": topic,
                "issuedBy": _ISSUED_BY,
                "purpose": _PURPOSE,
                "ttl": ttl,
            }
            if command_type == "read_dtcs":
                item["includeFreezeFrame"] = True

            try:
                commands_table.put_item(
                    Item=item,
                    ConditionExpression="attribute_not_exists(commandId)",
                )
            except Exception as exc:
                if (isinstance(exc, ClientError)
                        and exc.response["Error"]["Code"] == "ConditionalCheckFailedException"):
                    # Another delivery already wrote (and so published) this read: never a second.
                    continue
                # A timed-out put may still have written the row: drop it (status SENT), since
                # this car was never published to. The handler below drops the marker (MUST 1).
                _try_delete_car_row(commands_table, corr_id)
                raise
            try:
                iot_client.publish(topic=topic, qos=1, payload=json.dumps(payload))
                _published_any = True
            except Exception:
                # MUST 2: delete this car's row (conditional on status still being SENT).
                # MUST 1 (marker) is the handler below.
                _try_delete_car_row(commands_table, corr_id)
                raise
    except Exception:
        if not _published_any and marker_key is not None:
            _try_delete_marker(commands_table, marker_key, now.isoformat())
        raise

    return _ok({
        "chosen": existing_items + new_items,
        "offline": offline_resp,
        "ineligible": ineligible_resp,
        "daily": {"used": daily_used, "cap": _DAILY_CAP},
    })


def read_results(
    event: Any,
    body: Any,
    *,
    role_arn: str,
    tables: dict[str, str],
) -> dict[str, Any]:
    """POST /internal/diagnostic-reads/results — results for maker-issued reads only (D5).

    Returns only rows with purpose=quality_investigation, projected to exactly:
    command_id, vin, command_type, status, issued_at, responded_at, answer.
    issuedBy, topic and all other fields are excluded.  Unknown / non-maker IDs → not_found.
    command_ids entries not matching ^qr-[0-9a-f]{40}$ → 400 (never 500).
    Marker ids (qr-inv-...) do not match the pattern and are rejected with 400 (FA2b MUST 5).
    """
    # ── 1. Caller check (D1) ─────────────────────────────────────────────────
    if not moves.is_internal_caller(event, role_arn):
        return _err(403, "Not authorized")

    if not isinstance(body, dict):
        return _err(400, "Request body is required.")

    command_ids = body.get("command_ids")
    if not isinstance(command_ids, list):
        return _err(400, "command_ids must be a list.")
    if len(command_ids) > 60:
        return _err(400, "At most 60 command_ids.")

    # Validate every entry before hitting DynamoDB (wrong type → 400, never 500).
    # Use re.fullmatch so marker ids (qr-inv-...) and other near-misses are rejected (FA2b MUST 5).
    for cid in command_ids:
        if not isinstance(cid, str) or not _COMMAND_ID_RE.fullmatch(cid):
            return _err(400,
                        f"command_ids entries must match ^qr-[0-9a-f]{{40}}$; "
                        f"got {cid!r}.")

    import boto3
    ddb = boto3.resource("dynamodb")
    commands_table = ddb.Table(tables["commands"])

    results: list[dict] = []
    for cid in command_ids:
        row = commands_table.get_item(Key={"commandId": cid}).get("Item")

        # Non-maker rows and not-found rows both become not_found (D5).
        if row is None or row.get("purpose") != _PURPOSE:
            results.append({"command_id": cid, "status": "not_found"})
            continue

        # Projected fields only — issuedBy, topic explicitly excluded (spec D5).
        results.append({
            "command_id": cid,
            "vin": row.get("vin"),
            "command_type": row.get("commandType"),
            "status": row.get("status"),
            "issued_at": row.get("issuedAt"),
            "responded_at": row.get("respondedAt"),
            "answer": row.get("response"),
        })

    return _ok({"results": results})
