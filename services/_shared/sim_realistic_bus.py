# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared settings module for the realistic-bus switch.

Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/ § D2, D3, D9.

RULES
-----
* Stdlib only — no boto3 at import time, no third-party libs.
* UTC only.
* Never read the clock inside ``resolve``, ``next_change``, ``covered`` or
  ``change_items``; always use the ``now`` argument.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Union

UTC = timezone.utc

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------
SCHEMA_VERSION = 1
SETTING_ID = "realistic-bus"
TABLE_NAME_TEMPLATE = "cms-{stage}-simulation-settings"
DEFAULT_MAX_CONCURRENT_CARS = 3
HARD_MAX_CONCURRENT_CARS = 5
MAX_EXPIRY_DAYS = 14
MAX_SETTINGS_BYTES = 8192
MAX_TRIP_SECONDS = 29 * 60                  # pinned equal to simulator's _MAX_TRIP_SECONDS (test M26)
NOTE_MAX_CHARS = 200
MAX_WINDOWS = 8
MAX_CARS = 25
FWE_DATA_SOURCES = frozenset({"vehicle-telemetry", "onboard-fwe"})

# Refusal codes — the panel mirrors this tuple exactly (parity test M25).
CODES = (
    "settings_json_invalid",
    "settings_not_object",
    "schema_version_invalid",
    "unknown_key",
    "scope_invalid",
    "enabled_invalid",
    "expires_required",
    "expires_invalid",
    "expires_in_past",
    "expires_too_far",
    "windows_invalid",
    "window_time_invalid",
    "window_empty",
    "window_days_invalid",
    "too_many_windows",
    "car_vin_invalid",
    "too_many_cars",
    "max_cars_invalid",
    "note_invalid",
    "note_too_long",
    "note_invalid_chars",
    "settings_too_large",
)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
_VALID_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_SET = frozenset(_VALID_DAYS)
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_HM_RE = re.compile(r"^(\d{2}):(\d{2})$")
_TOP_KEYS = frozenset({"schemaVersion", "fleetWide", "cars", "maxConcurrentCars", "note"})
_SCOPE_KEYS = frozenset({"enabled", "expiresAt", "windows"})
_WINDOW_KEYS = frozenset({"start", "end", "days"})
_VALID_SOURCES = frozenset({"ui", "api", "script"})


# ---------------------------------------------------------------------------
# Error class
# ---------------------------------------------------------------------------
class SettingsError(ValueError):
    """Raised for schema violations; ``code`` names the failing rule."""

    def __init__(self, code: str, *args: object) -> None:
        super().__init__(code, *args)
        self.code = code


# ---------------------------------------------------------------------------
# Note validation (shared: settings note and PUT-body change note)
# ---------------------------------------------------------------------------
def check_note(note: str) -> None:
    """Raise SettingsError if *note* violates the note rules."""
    if not isinstance(note, str):
        raise SettingsError("note_invalid")
    if len(note) > NOTE_MAX_CHARS:
        raise SettingsError("note_too_long")
    for ch in note:
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs") and ch not in ("\t", "\n"):
            raise SettingsError("note_invalid_chars")


# ---------------------------------------------------------------------------
# Low-level parsing helpers
# ---------------------------------------------------------------------------
def _parse_hm(s: str):
    """Return *(h, m)* for a valid ``HH:MM`` string, else ``None``."""
    m = _HM_RE.match(s) if isinstance(s, str) else None
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return h, mi


def _parse_expiry(exp_str: str) -> datetime:
    """Parse ``YYYY-MM-DDTHH:MM:SSZ``; raises ``SettingsError("expires_invalid")``."""
    if not isinstance(exp_str, str) or not _ISO_RE.match(exp_str):
        raise SettingsError("expires_invalid")
    try:
        return datetime.strptime(exp_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise SettingsError("expires_invalid")


# ---------------------------------------------------------------------------
# Scope and window validators
# ---------------------------------------------------------------------------
def scope_changed(
    prev_doc: Union[dict, None],
    doc: dict,
    scope_key: str,
) -> bool:
    """Return True if the scope at *scope_key* is new or has changed vs *prev_doc*.

    *scope_key* is ``"fleetWide"`` or a VIN string.  A scope is "changed" if its
    ``enabled`` or ``expiresAt`` differs from *prev_doc*, or if it was absent in
    *prev_doc*.  *prev_doc=None* → always True (every scope treated as new).
    Used by the panel to mirror the write-time rule.
    """
    if prev_doc is None:
        return True
    if scope_key == "fleetWide":
        prev_scope = prev_doc.get("fleetWide")
        new_scope = doc.get("fleetWide")
    else:
        prev_scope = prev_doc.get("cars", {}).get(scope_key)
        new_scope = doc.get("cars", {}).get(scope_key)

    if prev_scope is None:
        return True  # scope is new
    if not isinstance(prev_scope, dict) or not isinstance(new_scope, dict):
        return True
    return (
        prev_scope.get("enabled") != new_scope.get("enabled")
        or prev_scope.get("expiresAt") != new_scope.get("expiresAt")
    )


def _validate_scope(scope: dict, *, write_time: Union[datetime, None] = None) -> None:
    if not isinstance(scope, dict):
        raise SettingsError("scope_invalid")
    unknown = set(scope.keys()) - _SCOPE_KEYS
    if unknown:
        raise SettingsError("unknown_key")
    enabled = scope.get("enabled")
    if not isinstance(enabled, bool):
        raise SettingsError("enabled_invalid")
    if enabled and "expiresAt" not in scope:
        raise SettingsError("expires_required")
    if "expiresAt" in scope:
        exp_dt = _parse_expiry(scope["expiresAt"])
        if write_time is not None and enabled:  # D2: write-time rules only for enabled scopes
            if exp_dt <= write_time:
                raise SettingsError("expires_in_past")
            if exp_dt > write_time + timedelta(days=MAX_EXPIRY_DAYS):
                raise SettingsError("expires_too_far")
    if "windows" in scope:
        windows = scope["windows"]
        if not isinstance(windows, list):
            raise SettingsError("windows_invalid")
        if len(windows) > MAX_WINDOWS:
            raise SettingsError("too_many_windows")
        for w in windows:
            if not isinstance(w, dict):
                raise SettingsError("windows_invalid")
            unknown_w = set(w.keys()) - _WINDOW_KEYS
            if unknown_w:
                raise SettingsError("windows_invalid")
            for key in ("start", "end"):
                val = w.get(key)
                if not isinstance(val, str) or _parse_hm(val) is None:
                    raise SettingsError("window_time_invalid")
            if w["start"] == w["end"]:
                raise SettingsError("window_empty")
            if "days" in w:
                days = w["days"]
                if not isinstance(days, list) or len(days) == 0:
                    raise SettingsError("window_days_invalid")
                if len(days) != len(set(days)):
                    raise SettingsError("window_days_invalid")
                for d in days:
                    if d not in _DAY_SET:
                        raise SettingsError("window_days_invalid")


# ---------------------------------------------------------------------------
# Public validator
# ---------------------------------------------------------------------------
def validate(
    doc: dict,
    *,
    write_time: Union[datetime, None] = None,
    previous: Union[dict, None] = None,
) -> dict:
    """Validate *doc*; return it unchanged on success; raise ``SettingsError``.

    With *write_time* also checks ``expires_in_past`` and ``expires_too_far``,
    but only for enabled scopes that are new or changed versus *previous*
    (absent in *previous*, or whose ``enabled`` / ``expiresAt`` differ).
    With *previous=None* (default) every enabled scope is checked — today's behaviour.
    Structural rules always apply regardless of *previous*.
    """
    if not isinstance(doc, dict):
        raise SettingsError("settings_not_object")
    unknown = set(doc.keys()) - _TOP_KEYS
    if unknown:
        raise SettingsError("unknown_key")
    if doc.get("schemaVersion") != SCHEMA_VERSION:
        raise SettingsError("schema_version_invalid")
    if "fleetWide" in doc:
        fw = doc["fleetWide"]
        if not isinstance(fw, dict):
            raise SettingsError("scope_invalid")
        eff_wt = write_time if (previous is None or scope_changed(previous, doc, "fleetWide")) else None
        _validate_scope(fw, write_time=eff_wt)
    if "cars" in doc:
        cars = doc["cars"]
        if not isinstance(cars, dict):
            raise SettingsError("scope_invalid")
        if len(cars) > MAX_CARS:
            raise SettingsError("too_many_cars")
        for vin, entry in cars.items():
            if not _VIN_RE.match(vin):
                raise SettingsError("car_vin_invalid")
            if not isinstance(entry, dict):
                raise SettingsError("scope_invalid")
            eff_wt = write_time if (previous is None or scope_changed(previous, doc, vin)) else None
            _validate_scope(entry, write_time=eff_wt)
    if "maxConcurrentCars" in doc:
        v = doc["maxConcurrentCars"]
        if isinstance(v, bool) or not isinstance(v, int) or v < 1 or v > HARD_MAX_CONCURRENT_CARS:
            raise SettingsError("max_cars_invalid")
    if "note" in doc:
        check_note(doc["note"])
    # Size check last (all structural checks pass first)
    c = canonical(doc)
    if len(c.encode("utf-8")) > MAX_SETTINGS_BYTES:
        raise SettingsError("settings_too_large")
    return doc


def canonical(doc: dict) -> str:
    """Canonical JSON: sorted keys, compact separators."""
    return json.dumps(doc, sort_keys=True, separators=(",", ":"))


def parse(text: str) -> dict:
    """JSON-decode *text* then validate (no write-time rule); raises ``SettingsError``."""
    try:
        doc = json.loads(text)
    except (json.JSONDecodeError, ValueError, TypeError):
        raise SettingsError("settings_json_invalid")
    if not isinstance(doc, dict):
        raise SettingsError("settings_not_object")
    return validate(doc)


# ---------------------------------------------------------------------------
# Decision dataclass
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Decision:
    on: bool
    source: Union[str, None]  # "car" | "fleet" | None
    reason: str               # see CODES / spec D3
    until_ms: int             # 0 when off; min(expiresAt, window_end) epoch ms when on


# ---------------------------------------------------------------------------
# Window helpers for the resolver
# ---------------------------------------------------------------------------
def _in_window(w: dict, now: datetime) -> Union[datetime, None]:
    """Return end ``datetime`` if *now* is inside a window occurrence, else ``None``.

    start inclusive, end exclusive; cross-midnight (end < start) belongs to the
    start day.
    """
    parsed_s = _parse_hm(w["start"])
    parsed_e = _parse_hm(w["end"])
    if parsed_s is None or parsed_e is None:
        return None
    sh, sm = parsed_s
    eh, em = parsed_e
    days_set = set(w.get("days", _VALID_DAYS))

    for days_ago in range(2):  # start day today (0) and yesterday (1) for cross-midnight
        start_date = now.date() - timedelta(days=days_ago)
        weekday_name = _VALID_DAYS[start_date.weekday()]
        if weekday_name not in days_set:
            continue
        start_dt = datetime(start_date.year, start_date.month, start_date.day, sh, sm, tzinfo=UTC)
        if (eh, em) > (sh, sm):  # same-day window
            end_dt = datetime(start_date.year, start_date.month, start_date.day, eh, em, tzinfo=UTC)
        else:  # cross-midnight: end is next calendar day
            next_date = start_date + timedelta(days=1)
            end_dt = datetime(next_date.year, next_date.month, next_date.day, eh, em, tzinfo=UTC)
        if start_dt <= now < end_dt:
            return end_dt
    return None


def _scope_decision(
    scope: dict, now: datetime, source: str, on_reason: str
) -> Decision:
    """Evaluate an *enabled* scope; return a ``Decision``."""
    exp_str = scope.get("expiresAt")
    exp_dt = None
    exp_ms = None
    if exp_str:
        exp_dt = datetime.strptime(exp_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        exp_ms = int(exp_dt.timestamp() * 1000)
        if now >= exp_dt:
            return Decision(on=False, source=None, reason="expired", until_ms=0)

    windows = scope.get("windows")
    if windows:
        for w in windows:
            end_dt = _in_window(w, now)
            if end_dt is not None:
                window_end_ms = int(end_dt.timestamp() * 1000)
                until = min(exp_ms, window_end_ms) if exp_ms is not None else window_end_ms
                return Decision(on=True, source=source, reason=on_reason, until_ms=until)
        return Decision(on=False, source=None, reason="outside_window", until_ms=0)
    # No windows → all day; until_ms = expiresAt
    return Decision(on=True, source=source, reason=on_reason, until_ms=exp_ms or 0)


# ---------------------------------------------------------------------------
# Resolver — pure function, never reads the clock
# ---------------------------------------------------------------------------
def resolve(
    doc: Union[dict, None], vin: str, *, on_roster: bool, now: datetime
) -> Decision:
    """Return a ``Decision`` for *vin* at *now*.  Pure; never reads the clock."""
    if doc is None:
        return Decision(on=False, source=None, reason="switch_off", until_ms=0)

    # Car entry takes precedence over fleet-wide.
    cars = doc.get("cars", {})
    if vin in cars:
        entry = cars[vin]
        if not entry.get("enabled", False):
            return Decision(on=False, source=None, reason="car_excluded", until_ms=0)
        return _scope_decision(entry, now, source="car", on_reason="car_on")

    # Fleet-wide
    fw = doc.get("fleetWide")
    if fw is None or not fw.get("enabled", False):
        return Decision(on=False, source=None, reason="switch_off", until_ms=0)
    if on_roster:
        return Decision(on=False, source=None, reason="live_tier_roster", until_ms=0)
    return _scope_decision(fw, now, source="fleet", on_reason="fleet_on")


# ---------------------------------------------------------------------------
# Car set helper
# ---------------------------------------------------------------------------
def car_set(
    vehicle_rows: list,
    roster_vehicle_ids: set,
    entry_vins: set,
) -> dict:
    """Return *VIN → on_roster* for every relevant car.

    Includes every FWE car, every roster car (vehicleId with no row maps to itself),
    and every entry VIN.
    """
    # vehicleId → VIN and VIN → vehicleId from the rows.
    vid_to_vin: dict = {}
    vin_to_vid: dict = {}
    for row in vehicle_rows:
        vid = row.get("vehicleId")
        vin = row.get("vin") or vid
        if vid is not None and vin is not None:
            vid_to_vin[vid] = vin
            vin_to_vid[vin] = vid

    def _on_roster(vin: str) -> bool:
        vid = vin_to_vid.get(vin)
        return (vid is not None and vid in roster_vehicle_ids) or (vin in roster_vehicle_ids)

    result: dict = {}

    # 1. Every FWE car from vehicle_rows.
    for row in vehicle_rows:
        vid = row.get("vehicleId")
        vin = row.get("vin") or vid
        if vin is None:
            continue
        ds = row.get("dataSource")
        if ds is None or ds in FWE_DATA_SOURCES:
            result[vin] = _on_roster(vin)

    # 2. Every roster vehicleId (a vehicleId with no row maps to itself as the VIN).
    for roster_vid in roster_vehicle_ids:
        vin = vid_to_vin.get(roster_vid, roster_vid)
        result[vin] = True

    # 3. Every entry VIN (if not already present).
    for vin in entry_vins:
        if vin not in result:
            result[vin] = _on_roster(vin)

    return result


# ---------------------------------------------------------------------------
# Covered / next_change / expiries
# ---------------------------------------------------------------------------
def covered(
    doc: Union[dict, None],
    cars: dict,
    *,
    now: datetime,
) -> dict:
    """Resolve every car in *cars* (from ``car_set()``) at *now*."""
    return {
        vin: resolve(doc, vin, on_roster=on_roster, now=now)
        for vin, on_roster in cars.items()
    }


def _window_candidates(scope: dict, now: datetime, horizon: datetime):
    """Yield window start/end datetimes within *(now, horizon]* for *scope*."""
    for w in scope.get("windows", []):
        parsed_s = _parse_hm(w["start"])
        parsed_e = _parse_hm(w["end"])
        if parsed_s is None or parsed_e is None:
            continue
        sh, sm = parsed_s
        eh, em = parsed_e
        days_set = set(w.get("days", _VALID_DAYS))

        # Start one day before *now* to catch cross-midnight windows that end after now.
        d = now.date() - timedelta(days=1)
        end_scan = horizon.date() + timedelta(days=2)
        while d <= end_scan:
            weekday_name = _VALID_DAYS[d.weekday()]
            if weekday_name in days_set:
                start_dt = datetime(d.year, d.month, d.day, sh, sm, tzinfo=UTC)
                if (eh, em) > (sh, sm):
                    end_dt = datetime(d.year, d.month, d.day, eh, em, tzinfo=UTC)
                else:
                    nd = d + timedelta(days=1)
                    end_dt = datetime(nd.year, nd.month, nd.day, eh, em, tzinfo=UTC)
                if now < start_dt <= horizon:
                    yield start_dt
                if now < end_dt <= horizon:
                    yield end_dt
            d += timedelta(days=1)


def next_change(
    doc: Union[dict, None],
    vin: Union[str, None],
    *,
    on_roster: bool,
    now: datetime,
) -> Union[datetime, None]:
    """Return the first instant after *now* where ``resolve().on`` flips, or ``None``.

    *vin=None* means the fleet-wide scope (car with no entry).
    Candidates: expiry instants and all window start/end times in the next 8 days.
    """
    _vin = vin if vin is not None else ""
    current_on = resolve(doc, _vin, on_roster=on_roster, now=now).on
    horizon = now + timedelta(days=8)
    candidates: set = set()

    if doc is not None:
        fw = doc.get("fleetWide")
        if fw and fw.get("enabled") and fw.get("expiresAt"):
            exp_dt = datetime.strptime(fw["expiresAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            if now < exp_dt <= horizon:
                candidates.add(exp_dt)
        if fw:
            for t in _window_candidates(fw, now, horizon):
                candidates.add(t)

        if vin is not None:
            car_entry = doc.get("cars", {}).get(vin)
            if car_entry:
                if car_entry.get("enabled") and car_entry.get("expiresAt"):
                    exp_dt = datetime.strptime(
                        car_entry["expiresAt"], "%Y-%m-%dT%H:%M:%SZ"
                    ).replace(tzinfo=UTC)
                    if now < exp_dt <= horizon:
                        candidates.add(exp_dt)
                for t in _window_candidates(car_entry, now, horizon):
                    candidates.add(t)

    for t in sorted(candidates):
        d = resolve(doc, _vin, on_roster=on_roster, now=t)
        if d.on != current_on:
            return t
    return None


def expiries(doc: Union[dict, None]) -> dict:
    """Return ``{"fleetWide": iso | None, "cars": {vin: iso}}`` for enabled scopes."""
    if doc is None:
        return {"fleetWide": None, "cars": {}}
    fw = doc.get("fleetWide")
    fw_exp = fw.get("expiresAt") if (fw and fw.get("enabled")) else None
    cars_exp: dict = {}
    for vin, entry in doc.get("cars", {}).items():
        if entry.get("enabled"):
            exp = entry.get("expiresAt")
            if exp:
                cars_exp[vin] = exp
    return {"fleetWide": fw_exp, "cars": cars_exp}


# ---------------------------------------------------------------------------
# DynamoDB transaction item builder
# ---------------------------------------------------------------------------
def _build_expiries_m(doc: Union[dict, None]) -> dict:
    """Build the DynamoDB M attribute for expiries, omitting null scopes."""
    exp = expiries(doc)
    m: dict = {}
    if exp["fleetWide"] is not None:
        m["fleetWide"] = {"S": exp["fleetWide"]}
    cars_m = {vin: {"S": iso} for vin, iso in exp["cars"].items()}
    if cars_m:
        m["cars"] = {"M": cars_m}
    return {"M": m}


def change_items(
    *,
    table: str,
    current: Union[dict, None],
    new_doc: Union[dict, None],
    who: dict,
    note: Union[str, None],
    now: datetime,
) -> list:
    """Return two ``TransactWriteItems`` Put entries (low-level attribute format).

    Raises ``SettingsError`` on:
    * invalid *new_doc* (write-time rules, size)
    * invalid *note*
    * *who["source"]* not in {``"ui"``, ``"api"``, ``"script"``}
    """
    source = who.get("source")
    if source not in _VALID_SOURCES:
        raise SettingsError("unknown_key")

    if new_doc is not None:
        previous_doc: Union[dict, None] = None
        if current is not None:
            raw = current.get("settings")
            if raw:
                try:
                    previous_doc = json.loads(str(raw))
                except (json.JSONDecodeError, TypeError, ValueError):
                    previous_doc = None
        validate(new_doc, write_time=now, previous=previous_doc)

    if note is not None:
        check_note(note)

    old_version = current["version"] if current is not None else 0
    new_version = old_version + 1
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    # ---- CURRENT item -------------------------------------------------------
    current_item: dict = {
        "settingId": {"S": SETTING_ID},
        "sk": {"S": "CURRENT"},
        "version": {"N": str(new_version)},
        "updatedAt": {"S": now_iso},
        "updatedBy": {"M": {
            "name": {"S": who["name"]},
            "source": {"S": source},
        }},
    }
    if new_doc is not None:
        current_item["settings"] = {"S": canonical(new_doc)}

    if current is None:
        current_put: dict = {
            "Put": {
                "TableName": table,
                "Item": current_item,
                "ConditionExpression": "attribute_not_exists(settingId)",
            }
        }
    else:
        current_put = {
            "Put": {
                "TableName": table,
                "Item": current_item,
                "ConditionExpression": "#v = :expected",
                "ExpressionAttributeNames": {"#v": "version"},
                "ExpressionAttributeValues": {":expected": {"N": str(old_version)}},
            }
        }

    # ---- AUDIT item ---------------------------------------------------------
    who_m: dict = {
        "name": {"S": who["name"]},
        "source": {"S": source},
    }
    if "sub" in who:
        who_m["sub"] = {"S": who["sub"]}
    if "groups" in who:
        who_m["groups"] = {"L": [{"S": g} for g in who["groups"]]}
    if "principal" in who:
        who_m["principal"] = {"S": who["principal"]}

    audit_item: dict = {
        "settingId": {"S": SETTING_ID},
        "sk": {"S": "AUDIT#%010d" % new_version},
        "version": {"N": str(new_version)},
        "when": {"S": now_iso},
        "who": {"M": who_m},
        "oldVersion": {"N": str(old_version)},
        "expiries": _build_expiries_m(new_doc),
    }

    if current is not None and current.get("settings") is not None:
        audit_item["old"] = {"S": current["settings"]}

    if new_doc is not None:
        audit_item["new"] = {"S": canonical(new_doc)}

    if note is not None:
        audit_item["note"] = {"S": note}

    audit_put: dict = {
        "Put": {
            "TableName": table,
            "Item": audit_item,
            "ConditionExpression": "attribute_not_exists(sk)",
        }
    }

    return [current_put, audit_put]
