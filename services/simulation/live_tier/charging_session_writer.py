# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Charging session builder and DynamoDB writer for the live tier.

D3/D5/G6-D8 contract
--------------------
* No price fields: ratePerKwh, sessionCost, stationLocation are FORBIDDEN.
* Coordinates rounded to 3 d.p. so station precision doesn't fingerprint
  a driver's home address (D5).
* sessionId is deterministic: sha256(vehicleId|plan_item_id)[:32], prefixed
  'live-', so re-planning a day produces byte-identical IDs (G6-D8).
  plan_item_id must be unique across plan dates: a plan item's ``sk`` repeats
  every day. The three writers pass ``planDate#sk`` (the dispatcher's depot
  sessions), ``planDate#sk#charge`` (the simulator's charge stop after a
  drive) and ``closing-<vehicleId>-<date>`` (the roster's closing session on
  removal). ADP keys a
  session's event on (vin, sessionId) and refuses a month with a repeat
  (issue 2026-10-17-live-tier-session-ids-repeat-daily).
* createdAt == sessionEndTime — deterministic, never clock-dependent.
* source == 'live-sim' to distinguish simulated sessions from real ingest.

Importable as live_tier.charging_session_writer from /app in the sim image.
"""
from __future__ import annotations

import datetime
import hashlib
import re
from decimal import Decimal
from typing import Any

#: Fields that must never appear in a charging session (D3 money exclusion).
FORBIDDEN_FIELDS: frozenset[str] = frozenset({"ratePerKwh", "sessionCost", "stationLocation"})

_UTC = datetime.timezone.utc
_PLAN_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _iso_z(ts: str) -> str:
    """Normalise any ISO-8601 timestamp to UTC Z form (YYYY-MM-DDTHH:MM:SSZ)."""
    dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UTC)
    return dt.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_decimal(v: Any) -> Any:
    """Recursively convert float → Decimal for DynamoDB storage; leave other types."""
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _to_decimal(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_to_decimal(x) for x in v]
    return v


def build_session(
    *,
    vehicle_id: str,
    vin: str,
    fleet_id: str,
    start_at: str,
    end_at: str,
    kwh: float,
    rate_kw: float,
    soc_before: float,
    soc_after: float,
    battery_kwh: float,
    station_type: str,
    power_class: str,
    latitude: float,
    longitude: float,
    plan_item_id: str,
) -> dict:
    """Build a charging session dict ready for ADP ingest.

    The returned keys are a subset of ADP's _CHARGING_SESSIONS_WHITELIST plus
    the agreed extras {vin, powerClass, latitude, longitude, source}.

    Args:
        vehicle_id: CMS vehicleId.
        vin: Vehicle Identification Number.
        fleet_id: CMS fleetId.
        start_at: Charge start (ISO-8601, any tz).
        end_at: Charge end (ISO-8601, any tz).
        kwh: Energy delivered (kWh).
        rate_kw: Charge rate (kW).
        soc_before: State-of-charge before charging (%).
        soc_after: State-of-charge after charging (%).
        battery_kwh: Battery capacity (kWh).
        station_type: 'depot' or 'public'.
        power_class: 'l2' or 'dc_fast'.
        latitude: Station latitude.
        longitude: Station longitude.
        plan_item_id: Identifies the plan item across days, e.g. ``planDate#sk``
            (used as entropy for sessionId). A bare ``sk`` repeats daily.

    Returns:
        dict with keys: vehicleId, sessionStartTime, sessionId, sessionEndTime,
        fleetId, vin, stationType, powerClass, kwhDelivered, chargeRateKw,
        durationHours, socBefore, socAfter, batteryCapacityKwh, createdAt,
        latitude, longitude, source.

    Raises:
        ValueError: if kwh < 0, end_at <= start_at, or any FORBIDDEN_FIELDS
            key would appear in the built dict.
    """
    if kwh < 0:
        raise ValueError(f"kwh must be >= 0, got {kwh!r}")

    start_iso = _iso_z(start_at)
    end_iso = _iso_z(end_at)

    start_dt = datetime.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    end_dt = datetime.datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
    if end_dt <= start_dt:
        raise ValueError(
            f"end_at ({end_at!r}) must be strictly after start_at ({start_at!r})"
        )

    duration_hours = (end_dt - start_dt).total_seconds() / 3600.0

    # sessionId: deterministic, 'live-' + first 32 hex chars of sha256(vehicleId|plan_item_id).
    session_id = (
        "live-"
        + hashlib.sha256(f"{vehicle_id}|{plan_item_id}".encode()).hexdigest()[:32]
    )

    session: dict = {
        "vehicleId": vehicle_id,
        "sessionStartTime": start_iso,
        "sessionId": session_id,
        "sessionEndTime": end_iso,
        "fleetId": fleet_id,
        "vin": vin,
        "stationType": station_type,
        "powerClass": power_class,
        "kwhDelivered": float(kwh),
        "chargeRateKw": float(rate_kw),
        "durationHours": round(duration_hours, 6),
        "socBefore": float(soc_before),
        "socAfter": float(soc_after),
        "batteryCapacityKwh": float(battery_kwh),
        "createdAt": end_iso,          # deterministic: always equals sessionEndTime
        "latitude": round(float(latitude), 3),
        "longitude": round(float(longitude), 3),
        "source": "live-sim",
    }

    bad = FORBIDDEN_FIELDS & session.keys()
    if bad:
        raise ValueError(
            f"FORBIDDEN_FIELDS present in session: {sorted(bad)!r}"
        )

    return session


def depot_plan_item_id(item: dict) -> str:
    """The plan_item_id of a depot_session item: ``planDate#sk``.

    ``sk`` (``vehicleId#seq``) is unique within a plan date only, so the plan
    date is what keeps a vehicle's depot session id from repeating daily.

    Raises:
        ValueError: if planDate is missing or not an ISO date (YYYY-MM-DD).
    """
    plan_date = item.get("planDate")
    if not isinstance(plan_date, str) or not _PLAN_DATE_RE.fullmatch(plan_date):
        raise ValueError(f"depot item has no ISO planDate: {plan_date!r}")
    return f"{plan_date}#{item['sk']}"


def session_from_plan_item(item: dict) -> dict:
    """Build a charging session from a planner depot_session item.

    Args:
        item: A depot_session dict produced by planner.plan_vehicle_day(), with
            fields: planDate, vehicleId, vin, fleetId, startAt, endAt, kwh,
            rateKw, socBeforePct, socAfterPct, batteryCapacityKwh, stationType,
            powerClass, latitude, longitude, sk.

    Returns:
        A charging session dict (see build_session).

    Raises:
        ValueError: if planDate is missing or not an ISO date.
    """
    return build_session(
        vehicle_id=item["vehicleId"],
        vin=item["vin"],
        fleet_id=item["fleetId"],
        start_at=item["startAt"],
        end_at=item["endAt"],
        kwh=float(item["kwh"]),
        rate_kw=float(item["rateKw"]),
        soc_before=float(item["socBeforePct"]),
        soc_after=float(item["socAfterPct"]),
        battery_kwh=float(item["batteryCapacityKwh"]),
        station_type=item["stationType"],
        power_class=item["powerClass"],
        latitude=float(item["latitude"]),
        longitude=float(item["longitude"]),
        plan_item_id=depot_plan_item_id(item),
    )


def write_session(table, session: dict) -> str:
    """Write a charging session to DynamoDB.

    Table key: vehicleId (HASH) + sessionStartTime (RANGE).
    Floats are stored as Decimal.
    Condition: attribute_not_exists(sessionStartTime) — no blind overwrites.

    Args:
        table: A boto3 DynamoDB Table resource.
        session: A charging session dict from build_session().

    Returns:
        'written'   — session was newly inserted.
        'unchanged' — an identical session (same sessionId) already exists
                      at vehicleId + sessionStartTime.

    Raises:
        botocore.exceptions.ClientError (ConditionalCheckFailedException):
            a *different* session exists at the same vehicleId + sessionStartTime
            (sessionId mismatch — data integrity violation).
    """
    from boto3.dynamodb.conditions import Attr
    from botocore.exceptions import ClientError

    item = _to_decimal(dict(session))

    try:
        table.put_item(
            Item=item,
            ConditionExpression=Attr("sessionStartTime").not_exists(),
        )
        return "written"
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        resp = table.get_item(
            Key={
                "vehicleId": session["vehicleId"],
                "sessionStartTime": session["sessionStartTime"],
            }
        )
        existing = resp.get("Item")
        if existing is not None and existing.get("sessionId") == session["sessionId"]:
            return "unchanged"
        raise
