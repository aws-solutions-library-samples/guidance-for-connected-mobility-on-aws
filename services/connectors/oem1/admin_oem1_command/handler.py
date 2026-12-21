"""
admin_oem1_command — Ford Pro Command API proxy.

POST /admin/oem1/command  (Cognito User Pool authorizer)

Body:
  {
    "vin": "<VIN>",
    "command": "LOCK" | "UNLOCK" | "START" | "STOP"
  }

Proxies to Ford Pro Vehicle Command API v1:
  PUT https://api.fordpro.com/vehicle-status-api/v1/cve/vehicles/configuration/command

Commands supported:
  LOCK / UNLOCK  → configuration: {lock_unlock_status: "LOCK"|"UNLOCK"}
  START / STOP   → configuration: {remote_start_status: "START"|"STOP"}

Returns the Ford Pro response verbatim on success (200).
Error codes from Ford Pro are passed through with a 502 wrapper.

Authorization (issues/2026-12-15-remote-command-authz-gaps/ gap 1). The Cognito
authorizer only proves the caller signed in; before this, any token (a driver's
included) could lock, unlock or remote-start any connector car. Now, before any
Ford Pro call:
  - platform-admin: any VIN.
  - fleet-operator: needs a non-empty custom:fleetIds claim, and the VIN must
    resolve (vehicles vin-index -> vehicleId -> fleet-enrollment vehicleId-index)
    to one of those fleets. Same scope as the main command path's fleet branch.
  - everyone else (fleet-viewer, fleet-guest, dms-technician, driver-self,
    groupless): 403. This is an operator admin panel; no other role has a
    reason to reach it.
Every lookup failure or unresolved VIN is a 403 (fail closed), with one
message so the response doesn't tell a caller which VINs exist.
"""
import json
import logging
import os
import sys
import uuid

import boto3
import requests

try:
    from token_supplier import TokenSupplier
except ModuleNotFoundError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from token_supplier import TokenSupplier  # noqa: F811

try:
    from _lib.fleet_membership import parse_fleet_ids, resolve_vins_to_fleets
except ModuleNotFoundError:
    from services.connectors.oem1._lib.fleet_membership import (  # noqa: F811
        parse_fleet_ids,
        resolve_vins_to_fleets,
    )

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_STAGE = os.environ.get("DEPLOYMENT_STAGE", "staging")
_SECRETS_NAME = os.environ.get("SECRETS_NAME", f"cms-{_STAGE}-connector-oem1-credentials")
_FORD_PRO_BASE = "https://api.fordpro.com/vehicle-status-api"
_COMMAND_URL = f"{_FORD_PRO_BASE}/v1/cve/vehicles/configuration/command"
_REQUEST_TIMEOUT = 15
_VEHICLES_TABLE = os.environ.get("VEHICLES_TABLE_NAME", f"cms-{_STAGE}-storage-vehicles")
_FLEET_ENROLLMENT_TABLE = os.environ.get(
    "FLEET_ENROLLMENT_TABLE_NAME", f"cms-{_STAGE}-storage-fleet-enrollment"
)
_NOT_AUTHORIZED_FOR_VIN = "Not authorized for this vehicle"

_ddb_client = None


def _get_ddb_client():
    global _ddb_client
    if _ddb_client is None:
        _ddb_client = boto3.client("dynamodb")
    return _ddb_client


def _parse_groups(claims: dict) -> list:
    """cognito:groups as a list; API Gateway delivers it bare or bracketed."""
    groups_raw = claims.get("cognito:groups", "")
    if isinstance(groups_raw, list):
        return [str(g).strip() for g in groups_raw if str(g).strip()]
    groups_str = str(groups_raw).strip()
    if groups_str.startswith("[") and groups_str.endswith("]"):
        groups_str = groups_str[1:-1]
    return [g.strip() for g in groups_str.split(",") if g.strip()] if groups_str else []


def _authorize_caller(claims: dict):
    """Return (None, user_fleet_ids-or-None) when the role may call this route,
    else (403 response, None). user_fleet_ids is None for platform-admin (unscoped)."""
    groups = _parse_groups(claims)
    if "platform-admin" in groups:
        return None, None
    # MUTANT target (any signed-in caller): returning (None, None) here for every token.
    if "fleet-operator" in groups:
        fleet_ids = parse_fleet_ids(claims)
        if not fleet_ids:
            return _resp(403, {"error": "fleet-operator requires custom:fleetIds claim"}), None
        return None, fleet_ids
    return _resp(403, {"error": "platform-admin or fleet-operator group required"}), None


def _vin_in_fleets(vin: str, user_fleet_ids: set) -> bool:
    """True only when the VIN's vehicle is enrolled in one of user_fleet_ids.
    Any read error, unknown VIN or unenrolled vehicle is False (fail closed)."""
    ddb = _get_ddb_client()
    try:
        vehicle_ids = set()
        kwargs = {
            "TableName": _VEHICLES_TABLE,
            "IndexName": "vin-index",
            "KeyConditionExpression": "vin = :v",
            "ExpressionAttributeValues": {":v": {"S": vin}},
        }
        while True:
            resp = ddb.query(**kwargs)
            vehicle_ids.update(i["vehicleId"]["S"] for i in resp.get("Items") or [])
            if not resp.get("LastEvaluatedKey"):
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        if not vehicle_ids:
            return False
        fleets = resolve_vins_to_fleets(
            sorted(vehicle_ids), ddb_client=ddb, table_name=_FLEET_ENROLLMENT_TABLE
        )
    except Exception:  # noqa: BLE001 -- every failure is a deny
        logger.warning("fleet check failed for VIN %s; denying", vin, exc_info=True)
        return False
    # A VIN on two vehicle rows (briefly possible during the vehicleId=VIN migration) passes only
    # when EVERY row's vehicle is enrolled in the caller's fleets: no decision on an arbitrary row.
    # MUTANT target (fleetless car admitted): `fleets.get(v) is None or ...` for each row.
    return all(fleets.get(v) is not None and fleets.get(v) in user_fleet_ids for v in vehicle_ids)


_token_supplier: TokenSupplier | None = None

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Content-Type": "application/json",
}


def _get_token_supplier() -> TokenSupplier:
    global _token_supplier
    if _token_supplier is None:
        _token_supplier = TokenSupplier(secret_name=_SECRETS_NAME)
    return _token_supplier


def _resp(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": CORS_HEADERS,
        "body": json.dumps(body),
    }


def _build_configuration(command: str) -> dict:
    cmd = command.upper()
    if cmd in ("LOCK", "UNLOCK"):
        return {"lock_unlock_status": cmd}
    if cmd == "START":
        return {"remote_start_status": "START"}
    if cmd == "STOP":
        return {"remote_start_status": "STOP"}
    raise ValueError(f"Unsupported command: {command!r}")


def lambda_handler(event: dict, context) -> dict:
    claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}
    denied, user_fleet_ids = _authorize_caller(claims)
    if denied:
        return denied

    # Parse body
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _resp(400, {"error": "Invalid JSON body"})

    vin = (body.get("vin") or "").strip().upper()
    command = (body.get("command") or "").strip().upper()

    if not vin:
        return _resp(400, {"error": "Missing required field: vin"})
    if not command:
        return _resp(400, {"error": "Missing required field: command"})

    try:
        configuration = _build_configuration(command)
    except ValueError as e:
        return _resp(400, {"error": str(e)})

    # Fleet scope for fleet-operator (platform-admin has user_fleet_ids None).
    if user_fleet_ids is not None and not _vin_in_fleets(vin, user_fleet_ids):
        return _resp(403, {"error": _NOT_AUTHORIZED_FOR_VIN})

    logger.info(
        "OEM1 command %s on VIN %s by %s (%s)",
        command, vin, claims.get("email") or claims.get("sub", ""),
        "platform-admin" if user_fleet_ids is None else "fleet-operator",
    )

    # Get Ford Pro bearer token
    try:
        token = _get_token_supplier().get_token()
    except Exception as e:
        logger.error("Token fetch failed: %s", e)
        return _resp(502, {"error": "Failed to obtain OEM1 access token"})

    payload = {
        "request_id": str(uuid.uuid4()),
        "configuration": configuration,
        "vins": [vin],
    }

    logger.info("Sending %s command to VIN %s", command, vin)

    try:
        r = requests.put(
            _COMMAND_URL,
            json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Cache-Control": "no-cache",
            },
            timeout=_REQUEST_TIMEOUT,
        )
    except requests.Timeout:
        return _resp(504, {"error": "Ford Pro API timeout"})
    except requests.RequestException as e:
        logger.error("Ford Pro request failed: %s", e)
        return _resp(502, {"error": "Network error contacting Ford Pro API"})

    # Handle 401 — refresh token once and retry
    if r.status_code == 401:
        try:
            token = _get_token_supplier().handle_401()
            r = requests.put(
                _COMMAND_URL,
                json=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Cache-Control": "no-cache",
                },
                timeout=_REQUEST_TIMEOUT,
            )
        except Exception as e:
            logger.error("Token refresh + retry failed: %s", e)
            return _resp(502, {"error": "Authentication failed"})

    try:
        response_body = r.json()
    except Exception:
        response_body = {"raw": r.text[:500]}

    if r.status_code == 200:
        logger.info("Command %s succeeded for VIN %s: %s", command, vin, response_body)
        return _resp(200, {"results": response_body, "command": command, "vin": vin})

    logger.warning("Ford Pro returned %d for %s on %s: %s", r.status_code, command, vin, response_body)
    return _resp(502, {"error": f"Ford Pro API error {r.status_code}", "details": response_body})
