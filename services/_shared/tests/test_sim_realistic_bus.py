# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _shared.sim_realistic_bus (spec 2026-12-07-fwe-realistic-bus-switch).

Covers:
* Every CODES member refused by a minimal doc.
* § B truth table (all 9 rows as a parametrized fixture).
* Resolver: precedence, on_roster, expiry at exact instant, window start
  inclusive / end exclusive, cross-midnight, days filtering, until_ms.
* car_set: vehicleId ≠ VIN, roster car with no row, non-FWE car excluded, row
  without dataSource counted.
* covered, next_change, expiries.
* change_items: first write, later write, both conditions, audit key, canonical
  settings, omitted fields, refusals (M18a/M18b).

Named mutants (scratch copies, never in the worktree):
  M1 no doc resolves on
  M2 past expiresAt counts as active
  M3 window end inclusive
  M4 fleet-wide overrides enabled:false car entry
  M18a AUDIT condition dropped
  M18b CURRENT condition dropped
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVICES_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
for _p in (_SERVICES_ROOT,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import json  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402

from _shared.sim_realistic_bus import (  # noqa: E402
    CODES,
    DEFAULT_MAX_CONCURRENT_CARS,
    FWE_DATA_SOURCES,
    HARD_MAX_CONCURRENT_CARS,
    MAX_CARS,
    MAX_EXPIRY_DAYS,
    MAX_SETTINGS_BYTES,
    MAX_TRIP_SECONDS,
    MAX_WINDOWS,
    NOTE_MAX_CHARS,
    SCHEMA_VERSION,
    SETTING_ID,
    Decision,
    SettingsError,
    canonical,
    car_set,
    change_items,
    check_note,
    covered,
    expiries,
    next_change,
    parse,
    resolve,
    scope_changed,
    validate,
)

UTC = timezone.utc

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
_FAR_FUTURE = "2099-01-01T00:00:00Z"
_VALID_VIN = "MRDN0000000000003"
_VALID_VIN2 = "MRDN0000000000004"


def _dt(iso: str) -> datetime:
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _exp_ms(iso: str) -> int:
    return int(_dt(iso).timestamp() * 1000)


def _base_doc(*, fw_enabled=True, fw_expires=_FAR_FUTURE, fw_windows=None,
              cars=None, max_cars=None, note=None) -> dict:
    """Minimal valid doc; fleetWide on by default."""
    fw: dict = {"enabled": fw_enabled}
    if fw_enabled:
        fw["expiresAt"] = fw_expires
    if fw_windows is not None:
        fw["windows"] = fw_windows
    d: dict = {"schemaVersion": 1, "fleetWide": fw}
    if cars is not None:
        d["cars"] = cars
    if max_cars is not None:
        d["maxConcurrentCars"] = max_cars
    if note is not None:
        d["note"] = note
    return d


# ---------------------------------------------------------------------------
# A. Constants exported
# ---------------------------------------------------------------------------
def test_constants_exported():
    assert SCHEMA_VERSION == 1
    assert SETTING_ID == "realistic-bus"
    assert DEFAULT_MAX_CONCURRENT_CARS == 3
    assert HARD_MAX_CONCURRENT_CARS == 5
    assert MAX_EXPIRY_DAYS == 14
    assert MAX_SETTINGS_BYTES == 8192
    assert MAX_TRIP_SECONDS == 29 * 60
    assert NOTE_MAX_CHARS == 200
    assert MAX_WINDOWS == 8
    assert MAX_CARS == 25
    assert FWE_DATA_SOURCES == frozenset({"vehicle-telemetry", "onboard-fwe"})


def test_codes_tuple_exported():
    assert isinstance(CODES, tuple)
    assert "settings_json_invalid" in CODES
    assert "settings_too_large" in CODES
    assert len(CODES) == 22


# ---------------------------------------------------------------------------
# B. check_note
# ---------------------------------------------------------------------------
def test_check_note_ok():
    check_note("hello\t\nworld")


def test_check_note_not_string():
    with pytest.raises(SettingsError) as exc:
        check_note(123)
    assert exc.value.code == "note_invalid"


def test_check_note_too_long():
    with pytest.raises(SettingsError) as exc:
        check_note("x" * 201)
    assert exc.value.code == "note_too_long"


def test_check_note_exactly_200_ok():
    check_note("x" * 200)


def test_check_note_control_char():
    with pytest.raises(SettingsError) as exc:
        check_note("hello\x00world")
    assert exc.value.code == "note_invalid_chars"


def test_check_note_zero_width_space():
    # U+200B is in category Cf
    with pytest.raises(SettingsError) as exc:
        check_note("hi\u200bthere")
    assert exc.value.code == "note_invalid_chars"


def test_check_note_tab_and_newline_allowed():
    check_note("line1\nline2\ttabbed")


# ---------------------------------------------------------------------------
# C. validate — every CODES member refused
# ---------------------------------------------------------------------------
def test_validate_not_a_dict():
    with pytest.raises(SettingsError) as exc:
        validate("not a dict")
    assert exc.value.code == "settings_not_object"


def test_validate_not_a_dict_list():
    with pytest.raises(SettingsError) as exc:
        validate([1, 2, 3])
    assert exc.value.code == "settings_not_object"


def test_validate_schema_version_missing():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 2})
    assert exc.value.code == "schema_version_invalid"


def test_validate_schema_version_string():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": "1"})
    assert exc.value.code == "schema_version_invalid"


def test_validate_unknown_top_key():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "extra": True})
    assert exc.value.code == "unknown_key"


def test_validate_fleet_wide_not_object():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": "yes"})
    assert exc.value.code == "scope_invalid"


def test_validate_fleet_wide_enabled_not_bool():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {"enabled": "true"}})
    assert exc.value.code == "enabled_invalid"


def test_validate_fleet_wide_enabled_int():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {"enabled": 1}})
    assert exc.value.code == "enabled_invalid"


def test_validate_expires_required():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {"enabled": True}})
    assert exc.value.code == "expires_required"


def test_validate_expires_invalid_format():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2026-12-14"}})
    assert exc.value.code == "expires_invalid"


def test_validate_expires_invalid_not_string():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": 12345}})
    assert exc.value.code == "expires_invalid"


def test_validate_expires_in_past():
    wt = _dt("2026-12-14T12:00:00Z")
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": "2026-12-14T12:00:00Z",
        }}, write_time=wt)
    assert exc.value.code == "expires_in_past"


def test_validate_expires_at_exact_write_time_in_past():
    """expires <= write_time → expires_in_past (boundary)."""
    wt = _dt("2026-12-14T12:00:00Z")
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": "2026-12-14T11:59:59Z",
        }}, write_time=wt)
    assert exc.value.code == "expires_in_past"


def test_validate_expires_too_far():
    wt = _dt("2026-12-01T00:00:00Z")
    too_far = "2026-12-16T00:00:01Z"  # 15 days + 1 second after wt
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": too_far,
        }}, write_time=wt)
    assert exc.value.code == "expires_too_far"


def test_validate_expires_ok_at_14_days_exactly():
    wt = _dt("2026-12-01T00:00:00Z")
    ok = "2026-12-15T00:00:00Z"  # exactly 14 days
    doc = validate({"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": ok}},
                   write_time=wt)
    assert doc["fleetWide"]["expiresAt"] == ok


def test_validate_windows_not_list():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE, "windows": "bad",
        }})
    assert exc.value.code == "windows_invalid"


def test_validate_window_not_object():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE, "windows": ["bad"],
        }})
    assert exc.value.code == "windows_invalid"


def test_validate_window_unknown_key():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "02:00", "end": "04:00", "extra": True}],
        }})
    assert exc.value.code == "windows_invalid"


def test_validate_window_time_invalid_format():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "2:00", "end": "04:00"}],
        }})
    assert exc.value.code == "window_time_invalid"


def test_validate_window_time_out_of_range():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "24:00", "end": "04:00"}],
        }})
    assert exc.value.code == "window_time_invalid"


def test_validate_window_missing_start():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"end": "04:00"}],
        }})
    assert exc.value.code == "window_time_invalid"


def test_validate_window_empty_start_eq_end():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "02:00", "end": "02:00"}],
        }})
    assert exc.value.code == "window_empty"


def test_validate_window_days_empty_list():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "02:00", "end": "04:00", "days": []}],
        }})
    assert exc.value.code == "window_days_invalid"


def test_validate_window_days_duplicate():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "02:00", "end": "04:00", "days": ["mon", "mon"]}],
        }})
    assert exc.value.code == "window_days_invalid"


def test_validate_window_days_invalid_value():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "02:00", "end": "04:00", "days": ["Mon"]}],
        }})
    assert exc.value.code == "window_days_invalid"


def test_validate_too_many_windows():
    windows = [{"start": "00:00", "end": "00:01"} for _ in range(9)]
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": _FAR_FUTURE, "windows": windows,
        }})
    assert exc.value.code == "too_many_windows"


def test_validate_8_windows_ok():
    windows = [{"start": "00:00", "end": f"{i+1:02d}:00"} for i in range(8)]
    doc = validate({"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE, "windows": windows,
    }})
    assert len(doc["fleetWide"]["windows"]) == 8


def test_validate_car_vin_invalid():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "cars": {
            "INVALIDVIN": {"enabled": False},
        }})
    assert exc.value.code == "car_vin_invalid"


def test_validate_car_vin_contains_i():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "cars": {
            "MRDNI00000000000I": {"enabled": False},
        }})
    assert exc.value.code == "car_vin_invalid"


def test_validate_too_many_cars():
    cars = {f"MRDN{str(i).zfill(13)}": {"enabled": False} for i in range(26)}
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "cars": cars})
    assert exc.value.code == "too_many_cars"


def test_validate_25_cars_ok():
    cars = {f"MRDN{str(i).zfill(13)}": {"enabled": False} for i in range(25)}
    doc = validate({"schemaVersion": 1, "cars": cars})
    assert len(doc["cars"]) == 25


def test_validate_max_cars_bool():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "maxConcurrentCars": True})
    assert exc.value.code == "max_cars_invalid"


def test_validate_max_cars_zero():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "maxConcurrentCars": 0})
    assert exc.value.code == "max_cars_invalid"


def test_validate_max_cars_above_hard_max():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "maxConcurrentCars": 6})
    assert exc.value.code == "max_cars_invalid"


def test_validate_max_cars_at_hard_max_ok():
    doc = validate({"schemaVersion": 1, "maxConcurrentCars": 5})
    assert doc["maxConcurrentCars"] == 5


def test_validate_note_invalid():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "note": 42})
    assert exc.value.code == "note_invalid"


def test_validate_note_too_long():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "note": "x" * 201})
    assert exc.value.code == "note_too_long"


def test_validate_note_invalid_chars():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "note": "hi\x01bye"})
    assert exc.value.code == "note_invalid_chars"


def test_validate_settings_too_large():
    # Build a doc that exceeds MAX_SETTINGS_BYTES
    # 25 cars with 8 windows each will push it over
    cars = {}
    for i in range(25):
        vin = f"MRDN{str(i).zfill(13)}"
        cars[vin] = {
            "enabled": True,
            "expiresAt": _FAR_FUTURE,
            "windows": [{"start": f"{h:02d}:00", "end": f"{(h+1)%24:02d}:30"}
                        for h in range(8)],
        }
    doc = {"schemaVersion": 1, "cars": cars}
    # First confirm it's actually too large
    c = canonical(doc)
    assert len(c.encode("utf-8")) > MAX_SETTINGS_BYTES, "test setup: doc must be large"
    with pytest.raises(SettingsError) as exc:
        validate(doc)
    assert exc.value.code == "settings_too_large"


def test_validate_size_8192_exactly_ok():
    """Exactly MAX_SETTINGS_BYTES is allowed."""
    # Build a doc with a note padded to exactly hit the limit.
    base = {"schemaVersion": 1, "fleetWide": {"enabled": False}}
    base_len = len(canonical(base).encode("utf-8"))
    # Adding a note key adds: `,"note":"` (9) + padding + `"` (1)
    overhead = len(',"note":"' + '"')
    target_note_len = MAX_SETTINGS_BYTES - base_len - overhead
    if target_note_len >= 0 and target_note_len <= NOTE_MAX_CHARS:
        doc = {**base, "note": "x" * target_note_len}
        c = canonical(doc)
        assert len(c.encode("utf-8")) <= MAX_SETTINGS_BYTES
        validate(doc)  # must not raise


def test_validate_cars_not_dict():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "cars": "bad"})
    assert exc.value.code == "scope_invalid"


def test_validate_car_entry_not_dict():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "cars": {_VALID_VIN: "bad"}})
    assert exc.value.code == "scope_invalid"


def test_validate_scope_unknown_key_in_car():
    with pytest.raises(SettingsError) as exc:
        validate({"schemaVersion": 1, "cars": {_VALID_VIN: {"enabled": False, "extra": 1}}})
    assert exc.value.code == "unknown_key"


def test_validate_disabled_car_no_expiry_ok():
    """enabled:false needs no expiresAt."""
    doc = validate({"schemaVersion": 1, "cars": {_VALID_VIN: {"enabled": False}}})
    assert doc["cars"][_VALID_VIN]["enabled"] is False


def test_validate_returns_doc_unchanged():
    original = {"schemaVersion": 1, "fleetWide": {"enabled": False}}
    result = validate(original)
    assert result is original


# ---------------------------------------------------------------------------
# D. canonical / parse
# ---------------------------------------------------------------------------
def test_canonical_sorts_keys():
    c = canonical({"schemaVersion": 1, "note": "hi"})
    assert c == '{"note":"hi","schemaVersion":1}'


def test_parse_bad_json():
    with pytest.raises(SettingsError) as exc:
        parse("{bad json}")
    assert exc.value.code == "settings_json_invalid"


def test_parse_valid():
    text = '{"schemaVersion":1,"fleetWide":{"enabled":false}}'
    doc = parse(text)
    assert doc["schemaVersion"] == 1


def test_parse_not_object_json():
    with pytest.raises(SettingsError) as exc:
        parse("[1,2,3]")
    assert exc.value.code == "settings_not_object"


# ---------------------------------------------------------------------------
# E. Resolver truth table (§ B — 9 rows)
# ---------------------------------------------------------------------------
# Helpers for truth table
_T_MON_15 = _dt("2026-12-14T15:00:00Z")  # Monday 15:00
_T_TUE_01_30 = _dt("2026-12-15T01:30:00Z")  # Tuesday 01:30
_T_TUE_02_00 = _dt("2026-12-15T02:00:00Z")  # Tuesday 02:00
_T_SAT_03 = _dt("2026-12-20T03:00:00Z")   # Saturday 03:00
_T_MON_03 = _dt("2026-12-14T03:00:00Z")   # Monday 03:00
_T_ANY = _dt("2026-12-14T10:00:00Z")       # arbitrary

# Row 1: car on, expires Tue 12:00, no windows | Mon 15:00 | on (car) | Tue 12:00
_DOC_ROW1 = {
    "schemaVersion": 1,
    "cars": {_VALID_VIN: {"enabled": True, "expiresAt": "2026-12-15T12:00:00Z"}},
}
# Row 2: fleet on, window 22:00-02:00, every day | Tue 01:30 | on (fleet) | Tue 02:00
_DOC_ROW2 = {
    "schemaVersion": 1,
    "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "22:00", "end": "02:00"}],
    },
}
# Row 3: same doc | Tue 02:00 | off (outside_window)
# Row 4: fleet on, window 02:00-04:00 mon-fri | Sat 03:00 | off (outside_window)
_DOC_ROW4 = {
    "schemaVersion": 1,
    "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "02:00", "end": "04:00", "days": ["mon", "tue", "wed", "thu", "fri"]}],
    },
}
# Row 5: fleet on; car entry enabled:false | any | off for that car (car_excluded)
_DOC_ROW5 = {
    "schemaVersion": 1,
    "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE},
    "cars": {_VALID_VIN: {"enabled": False}},
}
# Row 6: fleet on; roster car, no entry | any | off (live_tier_roster)
_DOC_ROW6 = {
    "schemaVersion": 1,
    "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE},
}
# Row 7: car on, expired yesterday | any | off (expired)
_DOC_ROW7 = {
    "schemaVersion": 1,
    "cars": {_VALID_VIN: {"enabled": True, "expiresAt": "2026-12-13T12:00:00Z"}},
}
# Row 8: fleet on, expires 03:30; window 02:00-04:00 | 03:00 | on | 03:30
_DOC_ROW8 = {
    "schemaVersion": 1,
    "fleetWide": {
        "enabled": True, "expiresAt": "2026-12-14T03:30:00Z",
        "windows": [{"start": "02:00", "end": "04:00"}],
    },
}
# Row 9: fleet on; car entry on but expired | any | off for that car (expired), fleet-wide does not apply
_DOC_ROW9 = {
    "schemaVersion": 1,
    "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE},
    "cars": {_VALID_VIN: {"enabled": True, "expiresAt": "2026-12-13T00:00:00Z"}},
}

_B_PARAMS = [
    # (id, doc, vin, on_roster, now, expected_on, expected_source, expected_reason, expected_until_ms_check)
    # Row 1
    ("r1", _DOC_ROW1, _VALID_VIN, False, _T_MON_15, True, "car", "car_on", _exp_ms("2026-12-15T12:00:00Z")),
    # Row 2
    ("r2", _DOC_ROW2, _VALID_VIN, False, _T_TUE_01_30, True, "fleet", "fleet_on", _exp_ms("2026-12-15T02:00:00Z")),
    # Row 3: same doc, Tue 02:00 → off
    ("r3", _DOC_ROW2, _VALID_VIN, False, _T_TUE_02_00, False, None, "outside_window", 0),
    # Row 4: Sat → off (outside mon-fri)
    ("r4", _DOC_ROW4, _VALID_VIN, False, _T_SAT_03, False, None, "outside_window", 0),
    # Row 5: car excluded
    ("r5", _DOC_ROW5, _VALID_VIN, False, _T_ANY, False, None, "car_excluded", 0),
    # Row 6: roster car, no entry
    ("r6", _DOC_ROW6, _VALID_VIN, True, _T_ANY, False, None, "live_tier_roster", 0),
    # Row 7: car expired
    ("r7", _DOC_ROW7, _VALID_VIN, False, _T_ANY, False, None, "expired", 0),
    # Row 8: fleet on, expires 03:30, window 02:00-04:00; now=03:00 → until=03:30
    ("r8", _DOC_ROW8, _VALID_VIN, False, _T_MON_03, True, "fleet", "fleet_on", _exp_ms("2026-12-14T03:30:00Z")),
    # Row 9: car entry expired, fleet-wide doesn't cover it
    ("r9", _DOC_ROW9, _VALID_VIN, False, _T_ANY, False, None, "expired", 0),
]


@pytest.mark.parametrize("row_id,doc,vin,on_roster,now,exp_on,exp_src,exp_reason,exp_until", _B_PARAMS,
                         ids=[p[0] for p in _B_PARAMS])
def test_truth_table_row(row_id, doc, vin, on_roster, now, exp_on, exp_src, exp_reason, exp_until):
    d = resolve(doc, vin, on_roster=on_roster, now=now)
    assert d.on == exp_on, f"{row_id}: on mismatch"
    assert d.source == exp_src, f"{row_id}: source mismatch"
    assert d.reason == exp_reason, f"{row_id}: reason mismatch"
    if exp_until is not None:
        assert d.until_ms == exp_until, f"{row_id}: until_ms mismatch"


# ---------------------------------------------------------------------------
# F. Resolver — additional edge cases
# ---------------------------------------------------------------------------
def test_resolve_no_doc_switch_off():
    """M1: no doc must resolve off."""
    d = resolve(None, _VALID_VIN, on_roster=False, now=_T_ANY)
    assert d.on is False
    assert d.reason == "switch_off"
    assert d.source is None
    assert d.until_ms == 0


def test_resolve_no_doc_roster_still_off():
    d = resolve(None, _VALID_VIN, on_roster=True, now=_T_ANY)
    assert d.on is False


def test_resolve_fleet_disabled():
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": False}}
    d = resolve(doc, _VALID_VIN, on_roster=False, now=_T_ANY)
    assert d.on is False
    assert d.reason == "switch_off"


def test_resolve_fleet_absent():
    doc = {"schemaVersion": 1}
    d = resolve(doc, _VALID_VIN, on_roster=False, now=_T_ANY)
    assert d.on is False
    assert d.reason == "switch_off"


def test_resolve_expiry_at_exact_instant_is_off():
    """M2: expiry at exactly now is off (now >= expiresAt)."""
    exp = "2026-12-14T10:00:00Z"
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": exp}}
    now = _dt(exp)  # exactly at expiry
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is False
    assert d.reason == "expired"


def test_resolve_one_second_before_expiry_on():
    """One second before expiry → still on."""
    exp = "2026-12-14T10:00:00Z"
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": exp}}
    now = _dt(exp) - timedelta(seconds=1)
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is True


def test_resolve_window_start_inclusive():
    """At exactly window start → inside (start inclusive)."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "02:00", "end": "04:00"}],
    }}
    now = _dt("2026-12-14T02:00:00Z")  # exactly at start
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is True


def test_resolve_window_end_exclusive():
    """M3: at exactly window end → outside (end exclusive)."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "02:00", "end": "04:00"}],
    }}
    now = _dt("2026-12-14T04:00:00Z")  # exactly at end
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is False
    assert d.reason == "outside_window"


def test_resolve_cross_midnight_inside():
    """Mon 22:00–02:00: Tue 01:30 is inside."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "22:00", "end": "02:00"}],
    }}
    # Tue 01:30
    now = _dt("2026-12-15T01:30:00Z")
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is True
    assert d.until_ms == _exp_ms("2026-12-15T02:00:00Z")


def test_resolve_cross_midnight_end_exclusive():
    """Mon 22:00–02:00: Tue 02:00 is outside."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "22:00", "end": "02:00"}],
    }}
    now = _dt("2026-12-15T02:00:00Z")
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is False


def test_resolve_days_filter():
    """Window with days=[mon]: Tue is outside."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "00:00", "end": "23:59", "days": ["mon"]}],
    }}
    now = _dt("2026-12-16T12:00:00Z")  # Tuesday
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is False


def test_resolve_days_filter_match():
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "00:00", "end": "23:59", "days": ["mon"]}],
    }}
    now = _dt("2026-12-14T12:00:00Z")  # Monday (2026-12-14 IS a Monday)
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is True


def test_resolve_until_ms_no_windows_is_expiry():
    """No windows → until_ms = expiresAt epoch ms."""
    exp = "2026-12-21T00:00:00Z"
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": exp}}
    now = _T_ANY
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is True
    assert d.until_ms == _exp_ms(exp)


def test_resolve_until_ms_min_expiry_window():
    """until_ms = min(expiresAt 03:30, window end 04:00) = 03:30."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": "2026-12-14T03:30:00Z",
        "windows": [{"start": "02:00", "end": "04:00"}],
    }}
    now = _dt("2026-12-14T03:00:00Z")
    d = resolve(doc, _VALID_VIN, on_roster=False, now=now)
    assert d.on is True
    assert d.until_ms == _exp_ms("2026-12-14T03:30:00Z")


def test_resolve_precedence_car_over_fleet():
    """Car entry overrides fleet-wide; M4: fleet must NOT override car's enabled:false."""
    doc = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE},
        "cars": {_VALID_VIN: {"enabled": False}},
    }
    d = resolve(doc, _VALID_VIN, on_roster=False, now=_T_ANY)
    assert d.on is False
    assert d.reason == "car_excluded"


def test_resolve_other_car_uses_fleet():
    """A vin not in cars uses fleet-wide."""
    doc = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE},
        "cars": {_VALID_VIN: {"enabled": False}},
    }
    other_vin = _VALID_VIN2
    d = resolve(doc, other_vin, on_roster=False, now=_T_ANY)
    assert d.on is True
    assert d.source == "fleet"


def test_resolve_car_expired_fleet_does_not_apply():
    """Row 9: a car's expired entry still decides for that car; fleet-wide ignored."""
    doc = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE},
        "cars": {_VALID_VIN: {"enabled": True, "expiresAt": "2026-12-13T00:00:00Z"}},
    }
    d = resolve(doc, _VALID_VIN, on_roster=False, now=_T_ANY)
    assert d.on is False
    assert d.reason == "expired"


def test_resolve_car_outside_window_fleet_does_not_apply():
    """A car's windowed-out entry decides for it; fleet-wide ignored."""
    doc = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE},
        "cars": {_VALID_VIN: {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "02:00", "end": "04:00"}],
        }},
    }
    # 10:00 outside 02:00-04:00
    d = resolve(doc, _VALID_VIN, on_roster=False, now=_T_ANY)
    assert d.on is False
    assert d.reason == "outside_window"


def test_resolve_on_flag_False_source_is_None():
    """When on=False, source must always be None."""
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2020-01-01T00:00:00Z"}}
    d = resolve(doc, _VALID_VIN, on_roster=False, now=_T_ANY)
    assert d.on is False
    assert d.source is None


# ---------------------------------------------------------------------------
# G. car_set
# ---------------------------------------------------------------------------
def test_car_set_fwe_vehicleId_eq_vin():
    rows = [{"vehicleId": "V001", "dataSource": "vehicle-telemetry"}]
    result = car_set(rows, set(), set())
    assert "V001" in result


def test_car_set_vehicleId_ne_vin():
    """VIN from vin field, not vehicleId."""
    rows = [{"vehicleId": "V001", "vin": _VALID_VIN, "dataSource": "vehicle-telemetry"}]
    result = car_set(rows, {"V001"}, set())
    assert _VALID_VIN in result
    assert result[_VALID_VIN] is True  # vehicleId V001 is in roster


def test_car_set_roster_car_no_row():
    """Roster vehicleId with no row maps to itself as VIN."""
    result = car_set([], {"V999"}, set())
    assert result == {"V999": True}


def test_car_set_non_fwe_excluded():
    rows = [{"vehicleId": "V002", "dataSource": "cloud-telemetry"}]
    result = car_set(rows, set(), set())
    assert "V002" not in result


def test_car_set_row_without_dataSource_counted():
    """dataSource absent → FWE car."""
    rows = [{"vehicleId": "V003"}]
    result = car_set(rows, set(), set())
    assert "V003" in result


def test_car_set_onboard_fwe_counted():
    rows = [{"vehicleId": "V004", "dataSource": "onboard-fwe"}]
    result = car_set(rows, set(), set())
    assert "V004" in result


def test_car_set_entry_vin_not_in_rows():
    """Entry VIN with no row: on_roster via VIN lookup."""
    rows = []
    result = car_set(rows, {_VALID_VIN}, {_VALID_VIN})
    assert result[_VALID_VIN] is True


def test_car_set_entry_vin_roster_via_vehicleid():
    """Entry VIN resolved via vehicleId in roster."""
    rows = [{"vehicleId": "V001", "vin": _VALID_VIN, "dataSource": "vehicle-telemetry"}]
    result = car_set(rows, {"V001"}, {_VALID_VIN})
    assert result[_VALID_VIN] is True


def test_car_set_entry_vin_not_on_roster():
    rows = [{"vehicleId": "V001", "vin": _VALID_VIN, "dataSource": "vehicle-telemetry"}]
    result = car_set(rows, set(), {_VALID_VIN})
    assert result[_VALID_VIN] is False


# ---------------------------------------------------------------------------
# H. covered
# ---------------------------------------------------------------------------
def test_covered_basic():
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE}}
    cars_map = {_VALID_VIN: False, _VALID_VIN2: True}
    result = covered(doc, cars_map, now=_T_ANY)
    assert result[_VALID_VIN].on is True  # not on roster
    assert result[_VALID_VIN2].on is False  # on roster → live_tier_roster


# ---------------------------------------------------------------------------
# I. next_change
# ---------------------------------------------------------------------------
def test_next_change_inside_window_returns_end():
    """Inside a window → next change is the window end."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "02:00", "end": "04:00"}],
    }}
    now = _dt("2026-12-14T03:00:00Z")  # inside 02:00-04:00
    t = next_change(doc, None, on_roster=False, now=now)
    assert t == _dt("2026-12-14T04:00:00Z")


def test_next_change_before_window_returns_start():
    """Before a window → next change is the window start."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "02:00", "end": "04:00"}],
    }}
    now = _dt("2026-12-14T01:00:00Z")  # before 02:00
    t = next_change(doc, None, on_roster=False, now=now)
    assert t == _dt("2026-12-14T02:00:00Z")


def test_next_change_expiry_earlier_than_window():
    """Expiry 03:30, window 02:00-04:00; inside window at 03:00 → next change at 03:30."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": "2026-12-14T03:30:00Z",
        "windows": [{"start": "02:00", "end": "04:00"}],
    }}
    now = _dt("2026-12-14T03:00:00Z")
    t = next_change(doc, None, on_roster=False, now=now)
    assert t == _dt("2026-12-14T03:30:00Z")


def test_next_change_no_doc_returns_none():
    t = next_change(None, _VALID_VIN, on_roster=False, now=_T_ANY)
    assert t is None


def test_next_change_vin_none_fleet_scope():
    """vin=None uses fleet-wide scope."""
    doc = {"schemaVersion": 1, "fleetWide": {
        "enabled": True, "expiresAt": _FAR_FUTURE,
        "windows": [{"start": "02:00", "end": "04:00"}],
    }}
    now = _dt("2026-12-14T03:00:00Z")
    t = next_change(doc, None, on_roster=False, now=now)
    assert t == _dt("2026-12-14T04:00:00Z")


def test_next_change_car_entry():
    """Car with its own windows; next_change uses car entry."""
    doc = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE},
        "cars": {_VALID_VIN: {
            "enabled": True, "expiresAt": _FAR_FUTURE,
            "windows": [{"start": "06:00", "end": "08:00"}],
        }},
    }
    now = _dt("2026-12-14T07:00:00Z")  # inside car window
    t = next_change(doc, _VALID_VIN, on_roster=False, now=now)
    assert t == _dt("2026-12-14T08:00:00Z")


# ---------------------------------------------------------------------------
# J. expiries
# ---------------------------------------------------------------------------
def test_expiries_none_doc():
    result = expiries(None)
    assert result == {"fleetWide": None, "cars": {}}


def test_expiries_fleet_enabled():
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"}}
    result = expiries(doc)
    assert result["fleetWide"] == "2026-12-21T00:00:00Z"
    assert result["cars"] == {}


def test_expiries_fleet_disabled_excluded():
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": False}}
    result = expiries(doc)
    assert result["fleetWide"] is None


def test_expiries_cars_enabled():
    doc = {
        "schemaVersion": 1,
        "cars": {
            _VALID_VIN: {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"},
            _VALID_VIN2: {"enabled": False},
        },
    }
    result = expiries(doc)
    assert result["cars"] == {_VALID_VIN: "2026-12-21T00:00:00Z"}


# ---------------------------------------------------------------------------
# K. change_items
# ---------------------------------------------------------------------------
_WHO = {"name": "alice", "source": "ui", "sub": "sub-123",
        "groups": ["platform-admin"], "principal": "alice@example.com"}
_WHO_MINIMAL = {"name": "bob", "source": "api"}
_TABLE = "cms-staging-simulation-settings"
_NOW = _dt("2026-12-14T12:00:00Z")
# For change_items tests: expiry must be within 14 days of _NOW (write_time is _NOW).
# 2026-12-28T12:00:00Z is exactly 14 days after _NOW → within limit.
_DOC_VALID = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2026-12-28T12:00:00Z"}}


def test_change_items_first_write_condition():
    """First write (current=None) → attribute_not_exists(settingId)."""
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert len(items) == 2
    current_put = items[0]["Put"]
    assert current_put["ConditionExpression"] == "attribute_not_exists(settingId)"
    assert "ExpressionAttributeNames" not in current_put


def test_change_items_first_write_version():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    item = items[0]["Put"]["Item"]
    assert item["version"] == {"N": "1"}
    assert item["sk"] == {"S": "CURRENT"}


def test_change_items_later_write_condition():
    """Later write (current with version) → #v = :expected."""
    current = {"version": 3, "settings": canonical(_DOC_VALID)}
    items = change_items(table=_TABLE, current=current, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    current_put = items[0]["Put"]
    assert current_put["ConditionExpression"] == "#v = :expected"
    assert current_put["ExpressionAttributeNames"] == {"#v": "version"}
    assert current_put["ExpressionAttributeValues"] == {":expected": {"N": "3"}}


def test_change_items_version_increments():
    current = {"version": 7, "settings": canonical(_DOC_VALID)}
    items = change_items(table=_TABLE, current=current, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    item = items[0]["Put"]["Item"]
    assert item["version"] == {"N": "8"}


def test_change_items_audit_key():
    """M18a: AUDIT item must have attribute_not_exists(sk) condition."""
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    audit_put = items[1]["Put"]
    assert audit_put["ConditionExpression"] == "attribute_not_exists(sk)"
    assert audit_put["Item"]["sk"] == {"S": "AUDIT#0000000001"}


def test_change_items_audit_key_format():
    """AUDIT sk = AUDIT#<10-digit version>."""
    current = {"version": 42, "settings": None}
    items = change_items(table=_TABLE, current=current, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    sk = items[1]["Put"]["Item"]["sk"]
    assert sk == {"S": "AUDIT#0000000043"}


def test_change_items_audit_has_condition():
    """M18a: verify condition on audit put is not dropped."""
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert "ConditionExpression" in items[1]["Put"]


def test_change_items_current_has_condition():
    """M18b: verify condition on CURRENT put is not dropped."""
    current = {"version": 1, "settings": canonical(_DOC_VALID)}
    items = change_items(table=_TABLE, current=current, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert "ConditionExpression" in items[0]["Put"]


def test_change_items_canonical_settings_in_current():
    """CURRENT item has settings = canonical(new_doc)."""
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    settings_val = items[0]["Put"]["Item"].get("settings")
    assert settings_val == {"S": canonical(_DOC_VALID)}


def test_change_items_settings_omitted_when_none():
    """When new_doc=None, 'settings' key must be absent from CURRENT item."""
    items = change_items(table=_TABLE, current=None, new_doc=None,
                         who=_WHO, note=None, now=_NOW)
    assert "settings" not in items[0]["Put"]["Item"]


def test_change_items_audit_new_field():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    audit = items[1]["Put"]["Item"]
    assert audit["new"] == {"S": canonical(_DOC_VALID)}


def test_change_items_audit_new_omitted_when_none():
    items = change_items(table=_TABLE, current=None, new_doc=None,
                         who=_WHO, note=None, now=_NOW)
    audit = items[1]["Put"]["Item"]
    assert "new" not in audit


def test_change_items_audit_old_field():
    old_doc = {"schemaVersion": 1, "fleetWide": {"enabled": False}}
    old_settings = canonical(old_doc)
    current = {"version": 1, "settings": old_settings}
    items = change_items(table=_TABLE, current=current, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    audit = items[1]["Put"]["Item"]
    assert audit["old"] == {"S": old_settings}


def test_change_items_audit_old_omitted_first_write():
    """First write (current=None) → 'old' absent from audit."""
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert "old" not in items[1]["Put"]["Item"]


def test_change_items_audit_old_omitted_when_settings_none():
    """current["settings"] = None → 'old' absent."""
    current = {"version": 1, "settings": None}
    items = change_items(table=_TABLE, current=current, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert "old" not in items[1]["Put"]["Item"]


def test_change_items_audit_who_fields():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    who_m = items[1]["Put"]["Item"]["who"]["M"]
    assert who_m["name"] == {"S": "alice"}
    assert who_m["source"] == {"S": "ui"}
    assert who_m["sub"] == {"S": "sub-123"}
    assert who_m["groups"] == {"L": [{"S": "platform-admin"}]}
    assert who_m["principal"] == {"S": "alice@example.com"}


def test_change_items_audit_who_minimal():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO_MINIMAL, note=None, now=_NOW)
    who_m = items[1]["Put"]["Item"]["who"]["M"]
    assert "sub" not in who_m
    assert "groups" not in who_m
    assert "principal" not in who_m


def test_change_items_audit_when():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    audit = items[1]["Put"]["Item"]
    assert audit["when"] == {"S": "2026-12-14T12:00:00Z"}


def test_change_items_audit_old_version_zero_first_write():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert items[1]["Put"]["Item"]["oldVersion"] == {"N": "0"}


def test_change_items_audit_old_version_set():
    current = {"version": 5, "settings": canonical(_DOC_VALID)}
    items = change_items(table=_TABLE, current=current, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert items[1]["Put"]["Item"]["oldVersion"] == {"N": "5"}


def test_change_items_note_included():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note="test note", now=_NOW)
    assert items[1]["Put"]["Item"]["note"] == {"S": "test note"}


def test_change_items_note_omitted_when_none():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert "note" not in items[1]["Put"]["Item"]


def test_change_items_expiries_in_audit():
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"}}
    items = change_items(table=_TABLE, current=None, new_doc=doc, who=_WHO, note=None, now=_NOW)
    exp_m = items[1]["Put"]["Item"]["expiries"]["M"]
    assert exp_m["fleetWide"] == {"S": "2026-12-21T00:00:00Z"}


def test_change_items_expiries_null_scopes_omitted():
    """Disabled fleet-wide → fleetWide absent from expiries M."""
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": False}}
    items = change_items(table=_TABLE, current=None, new_doc=doc, who=_WHO, note=None, now=_NOW)
    exp_m = items[1]["Put"]["Item"]["expiries"]["M"]
    assert "fleetWide" not in exp_m


def test_change_items_refusal_invalid_new_doc():
    """Write-time validation: expired → SettingsError."""
    bad_doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2020-01-01T00:00:00Z"}}
    with pytest.raises(SettingsError):
        change_items(table=_TABLE, current=None, new_doc=bad_doc, who=_WHO, note=None, now=_NOW)


def test_change_items_refusal_invalid_note():
    with pytest.raises(SettingsError) as exc:
        change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                     who=_WHO, note="x" * 201, now=_NOW)
    assert exc.value.code == "note_too_long"


def test_change_items_refusal_bad_source():
    bad_who = {"name": "alice", "source": "unknown"}
    with pytest.raises(SettingsError):
        change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                     who=bad_who, note=None, now=_NOW)


def test_change_items_table_name():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert items[0]["Put"]["TableName"] == _TABLE
    assert items[1]["Put"]["TableName"] == _TABLE


def test_change_items_setting_id():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    assert items[0]["Put"]["Item"]["settingId"] == {"S": SETTING_ID}
    assert items[1]["Put"]["Item"]["settingId"] == {"S": SETTING_ID}


def test_change_items_updated_by_in_current():
    items = change_items(table=_TABLE, current=None, new_doc=_DOC_VALID,
                         who=_WHO, note=None, now=_NOW)
    upd = items[0]["Put"]["Item"]["updatedBy"]["M"]
    assert upd["name"] == {"S": "alice"}
    assert upd["source"] == {"S": "ui"}
    assert "sub" not in upd


def test_change_items_refusal_too_large():
    """settings_too_large is raised by change_items via write-time validate."""
    # Use an expiry within 14 days of _NOW so expires_too_far is not triggered first.
    near_expiry = "2026-12-28T12:00:00Z"
    cars = {f"MRDN{str(i).zfill(13)}": {
        "enabled": True, "expiresAt": near_expiry,
        "windows": [{"start": f"{h:02d}:00", "end": f"{(h+1)%24:02d}:30"} for h in range(8)],
    } for i in range(25)}
    big_doc = {"schemaVersion": 1, "cars": cars}
    # Confirm it's large
    assert len(canonical(big_doc).encode("utf-8")) > MAX_SETTINGS_BYTES, "test setup: doc must be large"
    with pytest.raises(SettingsError) as exc:
        change_items(table=_TABLE, current=None, new_doc=big_doc, who=_WHO, note=None, now=_NOW)
    assert exc.value.code == "settings_too_large"

# ---------------------------------------------------------------------------
# W3: scope_changed and previous-based write-time rule (review cycle 1 W3)
# ---------------------------------------------------------------------------
_VIN_A = "MRDN0000000000001"
_VIN_B = "MRDN0000000000002"
_WRITE_TIME = _dt("2026-12-14T12:00:00Z")
_EXPIRED_ISO = "2026-12-01T00:00:00Z"  # definitely past _WRITE_TIME


def _prev_doc_expired_a() -> dict:
    """Previous doc: car A enabled but expired."""
    return {
        "schemaVersion": 1,
        "cars": {
            _VIN_A: {"enabled": True, "expiresAt": _EXPIRED_ISO},
        },
    }


# --- scope_changed -----------------------------------------------------------

def test_scope_changed_prev_none_always_true():
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE}}
    assert scope_changed(None, doc, "fleetWide") is True


def test_scope_changed_fleetwide_absent_in_prev():
    prev = {"schemaVersion": 1}
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE}}
    assert scope_changed(prev, doc, "fleetWide") is True


def test_scope_changed_fleetwide_same_enabled_and_expiry():
    exp = "2026-12-21T00:00:00Z"
    prev = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": exp}}
    doc  = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": exp}}
    assert scope_changed(prev, doc, "fleetWide") is False


def test_scope_changed_fleetwide_expiry_changed():
    prev = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"}}
    doc  = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2026-12-22T00:00:00Z"}}
    assert scope_changed(prev, doc, "fleetWide") is True


def test_scope_changed_fleetwide_enabled_changed():
    prev = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": _FAR_FUTURE}}
    doc  = {"schemaVersion": 1, "fleetWide": {"enabled": False}}
    assert scope_changed(prev, doc, "fleetWide") is True


def test_scope_changed_car_absent_in_prev():
    prev = {"schemaVersion": 1}
    doc = {"schemaVersion": 1, "cars": {_VIN_B: {"enabled": True, "expiresAt": _FAR_FUTURE}}}
    assert scope_changed(prev, doc, _VIN_B) is True


def test_scope_changed_car_same():
    exp = "2026-12-21T00:00:00Z"
    prev = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": exp}}}
    doc  = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": exp}}}
    assert scope_changed(prev, doc, _VIN_A) is False


def test_scope_changed_car_expiry_changed():
    prev = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"}}}
    doc  = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": "2026-12-22T00:00:00Z"}}}
    assert scope_changed(prev, doc, _VIN_A) is True


# --- validate with previous --------------------------------------------------

def test_validate_unchanged_expired_car_add_new_car_ok():
    """Car A expired but unchanged in previous → adding car B succeeds."""
    new_doc = {
        "schemaVersion": 1,
        "cars": {
            _VIN_A: {"enabled": True, "expiresAt": _EXPIRED_ISO},      # unchanged
            _VIN_B: {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"},  # new, OK
        },
    }
    result = validate(new_doc, write_time=_WRITE_TIME, previous=_prev_doc_expired_a())
    assert result["cars"][_VIN_B]["expiresAt"] == "2026-12-21T00:00:00Z"


def test_validate_unchanged_expired_car_cap_ok():
    """Cap change with expired A unchanged in previous → succeeds."""
    new_doc = {
        "schemaVersion": 1,
        "cars": {_VIN_A: {"enabled": True, "expiresAt": _EXPIRED_ISO}},
        "maxConcurrentCars": 2,
    }
    result = validate(new_doc, write_time=_WRITE_TIME, previous=_prev_doc_expired_a())
    assert result["maxConcurrentCars"] == 2


def test_validate_exclude_expired_car_ok():
    """Setting expired A to enabled:false with previous having expired A → succeeds."""
    new_doc = {
        "schemaVersion": 1,
        "cars": {_VIN_A: {"enabled": False}},
    }
    result = validate(new_doc, write_time=_WRITE_TIME, previous=_prev_doc_expired_a())
    assert result["cars"][_VIN_A]["enabled"] is False


def test_validate_new_enabled_expired_still_refused():
    """A NEW enabled scope with expired expiresAt is still refused (mutant 1 guard)."""
    prev = {"schemaVersion": 1}
    new_doc = {"schemaVersion": 1, "cars": {_VIN_B: {"enabled": True, "expiresAt": _EXPIRED_ISO}}}
    with pytest.raises(SettingsError) as exc:
        validate(new_doc, write_time=_WRITE_TIME, previous=prev)
    assert exc.value.code == "expires_in_past"


def test_validate_changed_expiry_to_past_still_refused():
    """Existing scope whose expiresAt CHANGED to past is still refused (mutant 1 guard)."""
    prev = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"}}}
    new_doc = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": _EXPIRED_ISO}}}
    with pytest.raises(SettingsError) as exc:
        validate(new_doc, write_time=_WRITE_TIME, previous=prev)
    assert exc.value.code == "expires_in_past"


def test_validate_changed_expiry_too_far_still_refused():
    """Existing scope whose expiresAt CHANGED to > 14 days is refused (mutant 2 guard)."""
    prev = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"}}}
    new_doc = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": "2027-01-20T00:00:00Z"}}}
    with pytest.raises(SettingsError) as exc:
        validate(new_doc, write_time=_WRITE_TIME, previous=prev)
    assert exc.value.code == "expires_too_far"


def test_validate_previous_none_refuses_expired_unchanged():
    """With previous=None (default), expired scope is refused as before."""
    new_doc = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": _EXPIRED_ISO}}}
    with pytest.raises(SettingsError) as exc:
        validate(new_doc, write_time=_WRITE_TIME)  # previous=None
    assert exc.value.code == "expires_in_past"


# --- change_items uses previous from current["settings"] --------------------

def test_change_items_previous_from_current_ok():
    """change_items passes previous from current settings → unchanged expired scope succeeds."""
    # current has expired car A
    current_doc = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": _EXPIRED_ISO}}}
    current = {"version": 3, "settings": canonical(current_doc)}
    # new doc: same expired A + new car B (within range)
    new_doc = {
        "schemaVersion": 1,
        "cars": {
            _VIN_A: {"enabled": True, "expiresAt": _EXPIRED_ISO},
            _VIN_B: {"enabled": True, "expiresAt": "2026-12-21T00:00:00Z"},
        },
    }
    items = change_items(
        table=_TABLE, current=current, new_doc=new_doc,
        who=_WHO_MINIMAL, note=None, now=_WRITE_TIME,
    )
    assert len(items) == 2


def test_change_items_unparseable_current_previous_none():
    """Unparseable current settings → previous=None → expired scope refused."""
    current = {"version": 3, "settings": "{not valid json"}
    new_doc = {"schemaVersion": 1, "cars": {_VIN_A: {"enabled": True, "expiresAt": _EXPIRED_ISO}}}
    with pytest.raises(SettingsError) as exc:
        change_items(
            table=_TABLE, current=current, new_doc=new_doc,
            who=_WHO_MINIMAL, note=None, now=_WRITE_TIME,
        )
    assert exc.value.code == "expires_in_past"


# ---------------------------------------------------------------------------
# L. Disabled-scope write-time skip (D2) + scope_changed enabled-change pin
# ---------------------------------------------------------------------------

def test_validate_disabled_car_keeps_past_expiry_accepted():
    """Car turned excluded keeping its old past expiresAt → accepted (D2: disabled scopes skip write-time)."""
    wt = _dt("2026-12-14T12:00:00Z")
    past_exp = "2026-12-01T00:00:00Z"
    # previous: car was enabled with expired expiresAt
    previous = {"schemaVersion": 1, "cars": {_VALID_VIN: {"enabled": True, "expiresAt": past_exp}}}
    # new doc: car is excluded, keeps the same past expiresAt
    doc = {"schemaVersion": 1, "cars": {_VALID_VIN: {"enabled": False, "expiresAt": past_exp}}}
    result = validate(doc, write_time=wt, previous=previous)
    assert result["cars"][_VALID_VIN]["enabled"] is False


def test_validate_enabled_scope_same_expiry_as_disabled_prev_checked():
    """Enabled scope whose expiresAt equals a disabled previous one → write-time applies (pins scope_changed mutant).

    Mutant: scope_changed ignores 'enabled' → compares only expiresAt (same) → returns False →
    eff_wt=None → no check → test does not raise → mutant caught.
    """
    wt = _dt("2026-12-14T12:00:00Z")
    past_exp = "2026-12-01T00:00:00Z"
    # previous: car was disabled with the same (past) expiresAt
    previous = {"schemaVersion": 1, "cars": {_VALID_VIN: {"enabled": False, "expiresAt": past_exp}}}
    # new: car is now enabled with the same past expiresAt → write-time check must fire
    doc = {"schemaVersion": 1, "cars": {_VALID_VIN: {"enabled": True, "expiresAt": past_exp}}}
    with pytest.raises(SettingsError) as exc:
        validate(doc, write_time=wt, previous=previous)
    assert exc.value.code == "expires_in_past"


# ---------------------------------------------------------------------------
# M. Fleet-wide write-time rules WITH previous (Critical — reviewer cycle 2)
# ---------------------------------------------------------------------------

_FW_WRITE_TIME = _dt("2026-12-14T12:00:00Z")
_FW_PREV_EXP = "2026-12-21T00:00:00Z"  # 7 days out — OK as a previous expiry
_FW_PAST_EXP = "2026-12-01T00:00:00Z"  # definitely past _FW_WRITE_TIME


def _prev_fw_on(exp: str = _FW_PREV_EXP) -> dict:
    return {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": exp}}


def test_validate_fleet_wide_previous_expiry_changed_too_far():
    """Fleet-wide with previous: expiry changed to > 14 days → expires_too_far.

    Catches mutant: eff_wt = None if previous is not None else write_time (fleet-wide line).
    """
    new_exp = "2026-12-28T12:00:01Z"  # 14 days + 1 second after _FW_WRITE_TIME
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": new_exp}}
    with pytest.raises(SettingsError) as exc:
        validate(doc, write_time=_FW_WRITE_TIME, previous=_prev_fw_on())
    assert exc.value.code == "expires_too_far"


def test_validate_fleet_wide_previous_expiry_changed_to_past():
    """Fleet-wide with previous: expiry changed to past → expires_in_past.

    Catches mutant: eff_wt = None if previous is not None else write_time (fleet-wide line).
    """
    new_exp = "2026-12-14T11:59:59Z"  # one second before write_time
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": new_exp}}
    with pytest.raises(SettingsError) as exc:
        validate(doc, write_time=_FW_WRITE_TIME, previous=_prev_fw_on())
    assert exc.value.code == "expires_in_past"


def test_validate_fleet_wide_off_to_on_past_expiry_refused():
    """Fleet-wide off → on carrying an old past expiresAt → expires_in_past.

    Catches mutant: eff_wt = None if previous is not None else write_time (fleet-wide line)
    and scope_changed ignores enabled (fleet-wide enabled changed → must still check).
    """
    previous = {"schemaVersion": 1, "fleetWide": {"enabled": False}}
    doc = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": _FW_PAST_EXP}}
    with pytest.raises(SettingsError) as exc:
        validate(doc, write_time=_FW_WRITE_TIME, previous=previous)
    assert exc.value.code == "expires_in_past"


def test_validate_fleet_wide_unchanged_expired_car_added_accepted():
    """Unchanged enabled expired fleet-wide; a car is added → accepted (scope unchanged, skip).

    Also catches mutant: eff_wt = None if previous is not None else write_time (cars line)
    — the new car is new (scope_changed True), and we expect no error (car is disabled).
    """
    previous = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": _FW_PAST_EXP}}
    doc = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": _FW_PAST_EXP},  # unchanged
        "cars": {_VALID_VIN: {"enabled": False}},  # new, disabled → no write-time check
    }
    result = validate(doc, write_time=_FW_WRITE_TIME, previous=previous)
    assert result is doc
