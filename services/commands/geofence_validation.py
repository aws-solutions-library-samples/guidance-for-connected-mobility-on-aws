# SPDX-License-Identifier: Apache-2.0
"""Pure validation for schema 2 geofence writes (spec 2026-12-12-geofencing D2, D3, D11, S16, S19).

No AWS calls. The rule parameter bounds come from the catalog rows (critical-event-rules
``param_bounds``); the caller loads them and passes ``bounds_by_type``. Every rule here mirrors
the engine's parser (``modules/flink/.../geofence/FenceRow.java``, ``FenceGeometry.java``,
``ActiveHours.java``) so the API never accepts a fence the engine refuses. Time zones follow
docs/tech.md § Geofencing (e).
"""
from __future__ import annotations

import functools
import math
import re
import unicodedata
import zoneinfo
from decimal import Decimal

SCOPES = ('vehicle', 'fleet', 'all')
SHAPES = ('circle', 'polygon')
FLEET_KINDS = frozenset({'depot', 'dealer', 'site', 'zone'})
HOME_KIND = 'home'

# Fence rule type -> catalog event_id (FenceRule.eventId() in the engine).
RULE_EVENT_IDS = {
    'enter': 'critical_event.geofence_enter',
    'exit': 'critical_event.geofence_exit',
    'dwell': 'critical_event.geofence_dwell',
    'speed': 'critical_event.geofence_speed',
    'arrival': 'critical_event.geofence_missed_arrival',
}

# The parameter each rule type must carry (D3), whatever the catalog row says: a row that lost
# `param_bounds` must not let dwell/speed through with no limit or arrival with no 12 h cap.
REQUIRED_PARAMS = {
    'dwell': 'minutes',
    'speed': 'limit_kph',
    'arrival': 'window_minutes',
}

MAX_NAME_LENGTH = 40
MIN_RULES, MAX_RULES = 1, 6
MIN_RADIUS_KM, MAX_RADIUS_KM = 0.05, 100.0
MIN_VERTICES, MAX_VERTICES = 3, 100
MAX_RAW_VERTICES = 1000  # input size cap before de-duplication
MIN_BOX_KM, MAX_BOX_KM = 0.05, 200.0
EARTH_RADIUS_KM = 6371.0

DAYS = ('MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')
_HH_MM = re.compile(r'([01][0-9]|2[0-3]):[0-5][0-9]')
_FLEET_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_VEHICLE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_ZONE_SHAPE = re.compile(r'[A-Za-z]+(?:/[A-Za-z0-9_+\-]+)+')
# Zones newer than the engine's JDK tzdb (docs/tech.md § Geofencing (e) step 3).
ZONES_NEWER_THAN_ENGINE = frozenset({'America/Coyhaique'})
# Java's String.strip() trims Character.isWhitespace; Python's isspace() also covers these.
_NOT_JAVA_WHITESPACE = frozenset({'\u00a0', '\u2007', '\u202f', '\u0085'})
# Unicode categories a fence name may not contain (S16; security review g3 engine cycle 1).
_REFUSED_NAME_CATEGORIES = frozenset({'Cc', 'Cf', 'Cn', 'Cs', 'Co', 'Zl', 'Zp'})


class FenceInvalid(ValueError):
    """A D2/D3 refusal; the message is safe to return to the caller (400)."""


def _is_number(v) -> bool:
    return isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) and math.isfinite(float(v))


def _dec(v) -> Decimal:
    return Decimal(str(v))


# ── name (S16) ────────────────────────────────────────────────────────────────

def _java_strip(s: str) -> str:
    def ws(c):
        return c.isspace() and c not in _NOT_JAVA_WHITESPACE
    start, end = 0, len(s)
    while start < end and ws(s[start]):
        start += 1
    while end > start and ws(s[end - 1]):
        end -= 1
    return s[start:end]


def validate_name(raw) -> str:
    """Trimmed name: 1-40 printable characters, no ``<>{}``, no ``://`` (FenceRow.checkName)."""
    if not isinstance(raw, str):
        raise FenceInvalid('name is required')
    name = _java_strip(raw)
    if not name:
        raise FenceInvalid('name is empty')
    if len(name) > MAX_NAME_LENGTH:
        raise FenceInvalid('name is longer than 40 characters')
    for c in name:
        # Cc control, Cf format (bidi overrides, zero-width), Cn unassigned, Cs lone surrogate,
        # Co private use, Zl/Zp line and paragraph separators; above the BMP Java sees
        # surrogates (refused).
        if unicodedata.category(c) in _REFUSED_NAME_CATEGORIES or ord(c) > 0xFFFF:
            raise FenceInvalid('name has a non-printable character')
        if c in '<>{}':
            raise FenceInvalid('name must not contain <>{}')
    if '://' in name:
        raise FenceInvalid('name must not contain a URL')
    return name


# ── geometry (FenceGeometry.java) ─────────────────────────────────────────────

def haversine_km(lat1, lng1, lat2, lng2) -> float:
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (math.sin(d_lat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2)
    return 2 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _valid_point(lat, lng) -> bool:
    return _is_number(lat) and _is_number(lng) and abs(float(lat)) <= 90 and abs(float(lng)) <= 180


def _relative_ccw(x1, y1, x2, y2, px, py) -> int:
    """java.awt.geom.Line2D.relativeCCW, so self-intersection matches the engine exactly."""
    x2 -= x1
    y2 -= y1
    px -= x1
    py -= y1
    ccw = px * y2 - py * x2
    if ccw == 0.0:
        ccw = px * x2 + py * y2
        if ccw > 0.0:
            px -= x2
            py -= y2
            ccw = px * x2 + py * y2
            if ccw < 0.0:
                ccw = 0.0
    return -1 if ccw < 0.0 else (1 if ccw > 0.0 else 0)


def _lines_intersect(x1, y1, x2, y2, x3, y3, x4, y4) -> bool:
    """java.awt.geom.Line2D.linesIntersect."""
    return (_relative_ccw(x1, y1, x2, y2, x3, y3) * _relative_ccw(x1, y1, x2, y2, x4, y4) <= 0
            and _relative_ccw(x3, y3, x4, y4, x1, y1) * _relative_ccw(x3, y3, x4, y4, x2, y2) <= 0)


def validate_circle(body: dict) -> dict:
    lat, lng, radius = body.get('centerLat'), body.get('centerLng'), body.get('radiusKm')
    if not _is_number(radius) or not (MIN_RADIUS_KM <= float(radius) <= MAX_RADIUS_KM):
        raise FenceInvalid('radiusKm must be a number from 0.05 to 100')
    if not _valid_point(lat, lng):
        raise FenceInvalid('centerLat must be -90..90 and centerLng -180..180')
    return {'centerLat': _dec(lat), 'centerLng': _dec(lng), 'radiusKm': _dec(radius)}


def validate_polygon(raw) -> list:
    """Distinct vertices (consecutive repeats and a closing repeat dropped), checked in the engine's order."""
    if not isinstance(raw, list) or len(raw) > MAX_RAW_VERTICES:
        raise FenceInvalid('polygon needs 3-100 distinct vertices')
    pts: list[tuple[float, float]] = []
    for v in raw:
        if not isinstance(v, list) or len(v) != 2 or not _valid_point(v[0], v[1]):
            raise FenceInvalid('polygon vertices must be [lat, lng] in range')
        p = (float(v[0]), float(v[1]))
        if pts and pts[-1] == p:
            continue
        pts.append(p)
    while len(pts) > 1 and pts[0] == pts[-1]:
        pts.pop()
    n = len(pts)
    if not (MIN_VERTICES <= n <= MAX_VERTICES):
        raise FenceInvalid('polygon needs 3-100 distinct vertices')
    lats = [p[0] for p in pts]
    lngs = [p[1] for p in pts]
    for i in range(n):
        if abs(lngs[(i + 1) % n] - lngs[i]) > 180.0:
            raise FenceInvalid('polygon edge crosses the antimeridian')
    mid = (min(lats) + max(lats)) / 2
    across = max(haversine_km(min(lats), min(lngs), max(lats), min(lngs)),
                 haversine_km(mid, min(lngs), mid, max(lngs)))
    if not (MIN_BOX_KM <= across <= MAX_BOX_KM):
        raise FenceInvalid('polygon bounding box must be 0.05-200 km across')
    for i in range(n):
        i2 = (i + 1) % n
        for k in range(i + 1, n):
            k2 = (k + 1) % n
            if k == i2 or k2 == i:
                continue  # adjacent edges share a vertex
            if _lines_intersect(lngs[i], lats[i], lngs[i2], lats[i2], lngs[k], lats[k], lngs[k2], lats[k2]):
                raise FenceInvalid('polygon edges self-intersect')
    return [[_dec(a), _dec(b)] for a, b in pts]


# ── time zone and hours ───────────────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def _available_zones() -> frozenset:
    return frozenset(zoneinfo.available_timezones())


def validate_timezone(tz) -> str:
    """Accepts only zones both Python ``zoneinfo`` and Java ``ZoneId.of`` load (docs/tech.md § Geofencing (e))."""
    if not isinstance(tz, str) or not (1 <= len(tz) <= 64):
        raise FenceInvalid('timezone must be an IANA zone name')
    if tz != 'UTC' and not _ZONE_SHAPE.fullmatch(tz):
        raise FenceInvalid('timezone must be an IANA zone name')
    if tz not in _available_zones() or tz in ZONES_NEWER_THAN_ENGINE:
        raise FenceInvalid('timezone is not a supported IANA zone')
    return tz


def _minutes(hh_mm: str) -> int:
    return int(hh_mm[:2]) * 60 + int(hh_mm[3:])


def _validate_window(raw: dict, what: str) -> dict:
    """``days`` MON..SUN (non-empty), ``start``/``end`` HH:MM, start != end (ActiveHours.parse)."""
    days = raw.get('days')
    if not isinstance(days, list) or not days or any(d not in DAYS for d in days):
        raise FenceInvalid(f'{what} days must be a non-empty list of MON..SUN')
    for field in ('start', 'end'):
        v = raw.get(field)
        if not isinstance(v, str) or not _HH_MM.fullmatch(v):
            raise FenceInvalid(f'{what} {field} must be HH:MM')
    if raw['start'] == raw['end']:
        raise FenceInvalid(f'{what} start must differ from end')
    return {'days': list(dict.fromkeys(days)), 'start': raw['start'], 'end': raw['end']}


def validate_active_hours(raw) -> dict:
    if not isinstance(raw, dict) or set(raw) - {'days', 'start', 'end'}:
        raise FenceInvalid('active_hours must be {days, start, end}')
    return _validate_window(raw, 'active_hours')


# ── rules (D3) ────────────────────────────────────────────────────────────────

def rule_types(body: dict) -> set:
    """Known rule types named in the body (for the caller's catalog read)."""
    rules = body.get('rules') if isinstance(body, dict) else None
    if not isinstance(rules, list):
        return set()
    return {r.get('type') for r in rules if isinstance(r, dict) and r.get('type') in RULE_EVENT_IDS}


def parse_param_bounds(raw, rule_type: str | None = None) -> dict:
    """A catalog row's ``param_bounds`` ({param: {min, max}}) as {param: (min, max)}; malformed -> FenceInvalid.

    With ``rule_type``, the type's REQUIRED_PARAMS entry must be present (fail closed: the caller
    answers 503, never "no bounds").
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise FenceInvalid('catalog row has malformed param_bounds')
    out = {}
    for param, mm in raw.items():
        if not isinstance(mm, dict) or not _is_number(mm.get('min')) or not _is_number(mm.get('max')):
            raise FenceInvalid('catalog row has malformed param_bounds')
        out[str(param)] = (float(mm['min']), float(mm['max']))
    required = REQUIRED_PARAMS.get(rule_type) if rule_type else None
    if required and required not in out:
        raise FenceInvalid(f'catalog row for {rule_type} has no {required} bounds')
    return out


def _validate_rule(raw, bounds_by_type: dict, scope: str) -> tuple[dict, bool]:
    """Returns (stored rule, needs_timezone)."""
    if not isinstance(raw, dict):
        raise FenceInvalid('each rule must be an object')
    rtype = raw.get('type')
    if rtype not in RULE_EVENT_IDS:
        raise FenceInvalid('unknown rule type')
    if rtype not in bounds_by_type:
        raise FenceInvalid(f'rule type {rtype} has no catalog row')
    bounds = bounds_by_type[rtype]
    required = REQUIRED_PARAMS.get(rtype)
    if required and required not in bounds:
        # The catalog row lost the bound: refuse rather than accept the rule with no limit.
        raise FenceInvalid(f'rule type {rtype} has no {required} bounds in the catalog')
    out: dict = {'type': rtype}
    needs_zone = False
    if rtype == 'arrival':
        if scope != 'vehicle':
            raise FenceInvalid('arrival rules are allowed on vehicle-scoped fences only')
        allowed = {'type', 'active_hours', 'days', 'start', 'end'}
        out.update(_validate_window(raw, 'arrival'))
        params = {'window_minutes': (_minutes(out['end']) - _minutes(out['start'])) % 1440}
        needs_zone = True
    else:
        allowed = {'type', 'active_hours'} | set(bounds)
        params = {p: raw.get(p) for p in bounds}
    if set(raw) - allowed:
        raise FenceInvalid(f'unexpected field on {rtype} rule')
    for param, (lo, hi) in bounds.items():
        v = params.get(param)
        if not _is_number(v) or not (lo <= float(v) <= hi):
            raise FenceInvalid(f'{param} out of bounds ({lo:g}-{hi:g})')
        out[param] = _dec(v)
    if 'active_hours' in raw:
        out['active_hours'] = validate_active_hours(raw['active_hours'])
        needs_zone = True
    return out, needs_zone


# ── the whole fence ───────────────────────────────────────────────────────────

def _scope_fields(body: dict) -> dict:
    scope = body.get('scope')
    if scope not in SCOPES:
        raise FenceInvalid('scope must be vehicle, fleet or all')
    if scope == 'fleet':
        fid = body.get('fleetId')
        if not isinstance(fid, str) or not _FLEET_ID.fullmatch(fid):
            raise FenceInvalid('scope fleet needs a fleetId')
        return {'scope': 'fleet', 'fleetId': fid}
    if scope == 'vehicle':
        vid = body.get('vehicleId')
        if not isinstance(vid, str) or not _VEHICLE_ID.fullmatch(vid) or vid == 'ALL':
            raise FenceInvalid('scope vehicle needs a vehicleId')
        return {'scope': 'vehicle', 'vehicleId': vid}
    return {'scope': 'all', 'vehicleId': 'ALL'}


def validate_fence(body, bounds_by_type: dict, *, allow_home: bool = False) -> dict:
    """The client-settable fields of a schema 2 row, validated (D2, D3). Raises FenceInvalid.

    Server fields (geofenceId, schemaVersion, active, createdAt/By, updatedAt, version) are not read
    from the body; the caller sets them. ``allow_home`` is True only on the owner home route (S19).
    """
    if not isinstance(body, dict):
        raise FenceInvalid('body must be a JSON object')
    out = _scope_fields(body)
    out['name'] = validate_name(body.get('name'))
    shape = body.get('shape')
    if shape not in SHAPES:
        raise FenceInvalid('shape must be circle or polygon')
    out['shape'] = shape
    if shape == 'circle':
        out.update(validate_circle(body))
    else:
        out['polygon'] = validate_polygon(body.get('polygon'))
    kind = body.get('kind')
    if kind is not None:
        if kind == HOME_KIND and not allow_home:
            raise FenceInvalid('kind home is set only through the owner home-fence route')
        if kind not in FLEET_KINDS and not (allow_home and kind == HOME_KIND):
            raise FenceInvalid('kind must be one of depot, dealer, site, zone')
        out['kind'] = kind
    rules = body.get('rules')
    if not isinstance(rules, list) or not (MIN_RULES <= len(rules) <= MAX_RULES):
        raise FenceInvalid('rules must be a list of 1 to 6 rules')
    needs_zone = False
    out['rules'] = []
    seen_types: set = set()
    for raw in rules:
        rule, needs = _validate_rule(raw, bounds_by_type, out['scope'])
        # One episode per (event, fence) (D4): two rules of one type would share it (review g3 W4).
        if rule['type'] in seen_types:
            raise FenceInvalid(f"duplicate rule type {rule['type']}: one rule per type on a fence")
        seen_types.add(rule['type'])
        out['rules'].append(rule)
        needs_zone = needs_zone or needs
    tz = body.get('timezone')
    if tz is not None:
        out['timezone'] = validate_timezone(tz)
    elif needs_zone:
        raise FenceInvalid('timezone is required when a rule has active_hours or arrival')
    return out
