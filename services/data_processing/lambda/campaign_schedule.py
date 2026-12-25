# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Campaign start and expiry times (spec ``2026-12-23-campaign-schedule`` D1, D4).

AWS IoT FleetWise ``CreateCampaign`` takes ``startTime`` (default 0: as soon as the campaign reaches the car) and
``expiryTime`` (default 9999-12-31T00:00:00Z), both seconds since the epoch. CMS accepts the same two
fields on campaign create and update, stores them as integer epoch seconds on the template and every assignment row,
and ``CampaignSyncProcessor`` sends them to the car in milliseconds so FleetWise Edge enables and disables the
scheme itself. A default value (absent, ``null``, or FleetWise's explicit ``0`` / 9999-12-31 default) is stored as no
attribute, so an unscheduled row stays byte-identical (and keeps its sync ID).

Stdlib only, no I/O at import.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping

START_KEY = "startTime"
EXPIRY_KEY = "expiryTime"
SCHEDULE_KEYS: tuple[str, str] = (START_KEY, EXPIRY_KEY)

#: FleetWise's defaults (CreateCampaign API reference).
DEFAULT_START = 0
DEFAULT_EXPIRY = 253_402_214_400  # 9999-12-31T00:00:00Z, in seconds
#: Largest value accepted for either field: the FleetWise expiry default. The Java sync uses the same bound.
MAX_TIME = DEFAULT_EXPIRY

TIME_INVALID = "SCHEDULE_TIME_INVALID"
EXPIRY_BEFORE_START = "SCHEDULE_EXPIRY_BEFORE_START"
EXPIRY_PAST = "SCHEDULE_EXPIRY_PAST"

SCHEDULED = "SCHEDULED"
RUNNING = "RUNNING"
EXPIRED = "EXPIRED"
#: A stored time that isn't a whole number of seconds in range: the Java sync refuses the row (SCHEDULE_INVALID).
INVALID = "INVALID"

_UNSET = object()


class ScheduleError(ValueError):
    """A refused schedule: ``code`` is one of the ``SCHEDULE_*`` codes, ``message`` the reason."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def parse_time(field: str, value: Any) -> int | None:
    """Epoch seconds for *value*, or ``None`` for an absent value (``None``: use the default).

    Accepts an integer (seconds since the epoch, FleetWise's wire format; an integral float or Decimal too) or an
    ISO 8601 string with a UTC offset (``Z`` or ``+hh:mm``); fractional seconds of a string are dropped. Refuses
    booleans, non-integral numbers, negative values, strings without an offset, and values above ``MAX_TIME``.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ScheduleError(TIME_INVALID, f"{field} must be epoch seconds or an ISO 8601 time, not a boolean")
    if isinstance(value, (int, float, Decimal)):
        try:
            d = Decimal(value)
        except Exception:  # pragma: no cover - Decimal(float) never raises for finite floats
            raise ScheduleError(TIME_INVALID, f"{field} must be a finite number of seconds")
        if not d.is_finite() or d != d.to_integral_value():
            raise ScheduleError(TIME_INVALID, f"{field} must be a whole number of seconds since the epoch")
        secs = int(d)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ScheduleError(TIME_INVALID, f"{field} must not be empty")
        iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            raise ScheduleError(
                TIME_INVALID, f"{field} must be epoch seconds or an ISO 8601 time with a UTC offset")
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ScheduleError(TIME_INVALID, f"{field} must include a UTC offset, for example 2027-01-01T00:00:00Z")
        secs = int(dt.timestamp() // 1)
    else:
        raise ScheduleError(TIME_INVALID, f"{field} must be epoch seconds or an ISO 8601 time")
    if secs < 0:
        raise ScheduleError(TIME_INVALID, f"{field} must not be before 1970-01-01T00:00:00Z")
    if secs > MAX_TIME:
        raise ScheduleError(TIME_INVALID, f"{field} must not be after 9999-12-31T00:00:00Z ({MAX_TIME})")
    return secs


def _stored(row: Mapping[str, Any] | None, key: str) -> int | None:
    """A stored row's value. Only numbers are valid on a row: the Java sync refuses any other type."""
    if not row or row.get(key) is None:
        return None
    value = row.get(key)
    if isinstance(value, str):
        raise ScheduleError(TIME_INVALID, f"stored {key} must be a number of seconds, not a string")
    return parse_time(key, value)


_DEFAULTS = {START_KEY: DEFAULT_START, EXPIRY_KEY: DEFAULT_EXPIRY}


def resolve(body: Mapping[str, Any], stored: Mapping[str, Any] | None = None,
            now: float | None = None) -> dict[str, int | None]:
    """The schedule a create (``stored=None``) or update leaves, as ``{startTime, expiryTime}``.

    A body key overlays the stored value (``null`` clears it to the default); an absent key keeps the stored value.
    ``None`` in the result means the default (no attribute is written). Raises :class:`ScheduleError`:

    * ``SCHEDULE_TIME_INVALID`` for a value :func:`parse_time` refuses;
    * ``SCHEDULE_EXPIRY_PAST`` when the body sets an expiry at or before *now*;
    * ``SCHEDULE_EXPIRY_BEFORE_START`` when the resulting expiry is not after the resulting start.
    """
    now_s = int(time.time() if now is None else now)
    out: dict[str, int | None] = {}
    for key in SCHEDULE_KEYS:
        if key in body:
            out[key] = parse_time(key, body.get(key))
            if out[key] == _DEFAULTS[key]:
                out[key] = None  # FleetWise's explicit default: same as leaving it out
        else:
            out[key] = _stored(stored, key)
    body_expiry = out[EXPIRY_KEY] if EXPIRY_KEY in body else None
    if body_expiry is not None and body_expiry <= now_s:
        raise ScheduleError(EXPIRY_PAST, f"{EXPIRY_KEY} {_iso(body_expiry)} is not in the future")
    start = DEFAULT_START if out[START_KEY] is None else out[START_KEY]
    expiry = DEFAULT_EXPIRY if out[EXPIRY_KEY] is None else out[EXPIRY_KEY]
    if expiry <= start:
        raise ScheduleError(
            EXPIRY_BEFORE_START, f"{EXPIRY_KEY} {_iso(expiry)} must be after {START_KEY} {_iso(start)}")
    return out


def schedule_state(row: Mapping[str, Any], now: float | None = None) -> str:
    """``SCHEDULED`` before the row's start, ``EXPIRED`` at or after its expiry, else ``RUNNING`` (D4).

    Independent of the row's ``status``. ``INVALID`` when the stored pair can't be sent: a value that isn't a whole
    number of seconds in range, or an expiry not after the start. The same reading as the Java sync's ``scheduleMs``
    and main_api's ``campaign_coverage.schedule_state`` (review c2 S2, c3 S2).
    """
    now_s = time.time() if now is None else now
    try:
        start = _stored(row, START_KEY)
        expiry = _stored(row, EXPIRY_KEY)
    except ScheduleError:
        return INVALID
    if (DEFAULT_EXPIRY if expiry is None else expiry) <= (DEFAULT_START if start is None else start):
        return INVALID
    if expiry is not None and now_s >= expiry:
        return EXPIRED
    if start is not None and now_s < start:
        return SCHEDULED
    return RUNNING


def with_state(row: Any, now: float | None = None) -> Any:
    """*row* plus ``scheduleState`` (a copy), or *row* unchanged when it isn't a dict."""
    if not isinstance(row, dict):
        return row
    return {**row, "scheduleState": schedule_state(row, now)}


def item_fields(schedule: Mapping[str, int | None]) -> dict[str, int]:
    """The attributes to write for a resolved schedule: only the non-default ones."""
    return {k: int(v) for k, v in schedule.items() if k in SCHEDULE_KEYS and v is not None}


def copy_fields(template: Mapping[str, Any]) -> dict[str, Any]:
    """The schedule attributes to copy from a template onto an assignment row (D2)."""
    return {k: template[k] for k in SCHEDULE_KEYS if template.get(k) is not None}


def _iso(secs: int) -> str:
    try:
        return datetime.fromtimestamp(secs, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):  # pragma: no cover
        return str(secs)
