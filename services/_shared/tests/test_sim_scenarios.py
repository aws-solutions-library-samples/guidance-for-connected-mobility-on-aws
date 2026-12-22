# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for sim_scenarios validator, loader and helpers.

Coverage:
- Library loads (all three bundled scenarios)
- Each D3 rule refused with its own code
- Allowlist guard: a SoC track is refused (mutant M2)
- Name guard: path-injection and format violations refused (mutant M7)
- index() shape
- min_route_length()
"""
from __future__ import annotations

import json
import pathlib
import pytest

from _shared.sim_scenarios import (
    SCHEMA_VERSION,
    NAME_RE,
    MOTION_FQNS,
    TRACK_FQNS,
    STEADY_FIXED,
    STEADY_FIRST_TICK,
    ScenarioError,
    validate,
    load_library,
    index,
    min_route_length,
)


# ---------------------------------------------------------------------------
# Minimal valid documents used as fixtures throughout the file
# ---------------------------------------------------------------------------

def _cruise_doc() -> dict:
    """Minimal valid scenario with no events (cruise-style)."""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "name": "test_cruise",
        "title": "Test cruise",
        "description": "A test cruise scenario with no events.",
        "minTripSeconds": 90,
        "motion": "route",
        "steady": {},
        "events": [],
    }


def _doc_with_event(
    *,
    name: str = "test_braking",
    min_trip: int = 300,
    at_fraction: float = 0.5,
    lead_in: float = 15.0,
    duration: float = 2.6,
    accel_keys: list | None = None,
    tracks: dict | None = None,
    steady: dict | None = None,
) -> dict:
    """Minimal valid scenario with one event."""
    if accel_keys is None:
        accel_keys = [[0.0, 0.0], [0.3, -5.6], [2.6, 0.0]]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "name": name,
        "title": "Test event scenario",
        "description": "A test scenario with one event.",
        "minTripSeconds": min_trip,
        "motion": "route",
        "steady": steady if steady is not None else {},
        "events": [
            {
                "name": "evt",
                "atTripFraction": at_fraction,
                "entrySpeedMph": [30, 45],
                "leadInSeconds": lead_in,
                "durationSeconds": duration,
                "acceleration": {"keys": accel_keys},
                "tracks": tracks if tracks is not None else {},
            }
        ],
    }


# ---------------------------------------------------------------------------
# 1. Library loads
# ---------------------------------------------------------------------------

class TestLibraryLoads:
    """The bundled library loads and contains all three expected scenarios."""

    def test_load_returns_dict_with_three_scenarios(self) -> None:
        lib = load_library()
        assert isinstance(lib, dict)
        assert set(lib) == {"cruise", "hard_braking", "collision_avoidance"}

    def test_each_scenario_is_validated(self) -> None:
        lib = load_library()
        for name, doc in lib.items():
            assert doc["name"] == name
            assert doc["schemaVersion"] == SCHEMA_VERSION

    def test_cruise_has_no_events(self) -> None:
        lib = load_library()
        assert lib["cruise"]["events"] == []

    def test_hard_braking_has_one_event(self) -> None:
        lib = load_library()
        assert len(lib["hard_braking"]["events"]) == 1

    def test_collision_avoidance_has_one_event(self) -> None:
        lib = load_library()
        assert len(lib["collision_avoidance"]["events"]) == 1


# ---------------------------------------------------------------------------
# 2. Schema version
# ---------------------------------------------------------------------------

class TestSchemaVersion:
    def test_wrong_version_refused(self) -> None:
        doc = _cruise_doc()
        doc["schemaVersion"] = 99
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "schema_version_unsupported"

    def test_missing_version_refused(self) -> None:
        doc = _cruise_doc()
        del doc["schemaVersion"]
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "schema_version_unsupported"


# ---------------------------------------------------------------------------
# 3. Name validation (mutant M7)
#
# M7: a name that looks like a path (../x), carries an extension (cruise.json),
# is too short (A), or is too long (41 chars) must be refused with
# code="invalid_name".  Mutation: remove the NAME_RE check → these would pass
# or cause a downstream error instead of a clean "invalid_name" refusal.
# ---------------------------------------------------------------------------

class TestNameValidationM7:
    """Names that bypass NAME_RE are refused with code='invalid_name'. (M7)"""

    @pytest.mark.parametrize("bad_name", [
        "../x",           # path traversal attempt
        "cruise.json",    # has dot extension
        "A",              # single uppercase character (too short, uppercase)
        "a" * 41,         # 41 chars — exceeds max of 40
        "CruiseTest",     # starts with uppercase
        "2cruise",        # starts with digit
        "cruise-fast",    # hyphen not in allowlist
        "",               # empty
    ])
    def test_invalid_names_refused(self, bad_name: str) -> None:
        doc = _cruise_doc()
        doc["name"] = bad_name
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "invalid_name", (
            f"expected invalid_name for name {bad_name!r}, got {exc.value.code!r}"
        )

    def test_valid_name_accepted(self) -> None:
        doc = _cruise_doc()
        doc["name"] = "test_cruise"
        result = validate(doc)
        assert result["name"] == "test_cruise"

    def test_max_length_name_accepted(self) -> None:
        # 40 chars: 1 leading + 39 body
        name = "a" + "b" * 39
        doc = _cruise_doc()
        doc["name"] = name
        result = validate(doc)
        assert result["name"] == name

    def test_min_length_name_accepted(self) -> None:
        # 3 chars: 1 leading + 2 body (min {2,39})
        doc = _cruise_doc()
        doc["name"] = "abc"
        result = validate(doc)
        assert result["name"] == "abc"


# ---------------------------------------------------------------------------
# 4. Unknown top-level keys
# ---------------------------------------------------------------------------

class TestUnknownKeys:
    def test_extra_top_level_key_refused(self) -> None:
        doc = _cruise_doc()
        doc["unknownField"] = "oops"
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "unknown_key"

    def test_extra_event_key_refused(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["extra"] = "bad"
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "unknown_key"


# ---------------------------------------------------------------------------
# 5. Invalid signal keys: CAN IDs and non-Vehicle. prefixes
# ---------------------------------------------------------------------------

class TestInvalidSignalKeys:
    def test_can_id_hex_in_steady_refused(self) -> None:
        doc = _cruise_doc()
        doc["steady"] = {"0x100": 0}
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "invalid_signal_key"

    def test_can_id_decimal_in_steady_refused(self) -> None:
        doc = _cruise_doc()
        doc["steady"] = {"256": 0}
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "invalid_signal_key"

    def test_dbc_name_in_track_refused(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "FwdCollisionWarning": {"interp": "step", "keys": [[0.0, 1], [2.0, 0]]}
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "invalid_signal_key"

    def test_non_vehicle_prefix_in_track_refused(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Sensor.Speed": {"interp": "step", "keys": [[0.0, 1], [2.0, 0]]}
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "invalid_signal_key"


# ---------------------------------------------------------------------------
# 6. Allowlist: steady and track signals must be in the allowlist (mutant M2)
#
# M2: a SoC signal (Vehicle.Powertrain.TractionBattery.StateOfCharge) is NOT
# in TRACK_FQNS.  The validator must refuse it with code="signal_not_allowed".
# Mutation: remove the allowlist check → the SoC track would be accepted.
# ---------------------------------------------------------------------------

class TestAllowlistM2:
    """Non-allowlisted signals in tracks/steady are refused. (M2)"""

    def test_soc_track_refused(self) -> None:
        """Vehicle.Powertrain.TractionBattery.StateOfCharge is not in TRACK_FQNS."""
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.Powertrain.TractionBattery.StateOfCharge": {
                "interp": "linear",
                "keys": [[0.0, 80.0], [2.6, 79.0]],
            }
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "signal_not_allowed"

    def test_coolant_temp_in_track_refused(self) -> None:
        """Engine coolant temperature is not an allowed track signal."""
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.Powertrain.Engine.ECT": {
                "interp": "linear",
                "keys": [[0.0, 90.0], [2.6, 92.0]],
            }
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "signal_not_allowed"

    def test_allowed_track_accepted(self) -> None:
        """Vehicle.CMS.ADAS.AEB.Active is in TRACK_FQNS — must pass."""
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.AEB.Active": {"interp": "step", "keys": [[0.0, 1], [2.0, 0]]}
        }
        result = validate(doc)
        assert "Vehicle.CMS.ADAS.AEB.Active" in result["events"][0]["tracks"]

    def test_non_allowlisted_steady_refused(self) -> None:
        """A signal not in STEADY_FIXED or STEADY_FIRST_TICK is refused in steady."""
        doc = _cruise_doc()
        doc["steady"] = {"Vehicle.Powertrain.TractionBattery.StateOfCharge": 80.0}
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "signal_not_allowed"

    def test_steady_fixed_signal_accepted(self) -> None:
        """A key from STEADY_FIXED is accepted in steady."""
        doc = _cruise_doc()
        key = next(iter(STEADY_FIXED))  # e.g. Vehicle.CMS.ADAS.FCW.IsWarning
        doc["steady"] = {key: 0}
        result = validate(doc)
        assert result["steady"][key] == 0

    def test_steady_first_tick_signal_accepted(self) -> None:
        """A key from STEADY_FIRST_TICK is accepted in steady."""
        doc = _cruise_doc()
        key = next(iter(STEADY_FIRST_TICK))
        doc["steady"] = {key: 1}
        result = validate(doc)
        assert result["steady"][key] == 1

    # --- steady_not_quiet (Suggestion) ---

    def test_steady_fixed_signal_refuses_non_quiet_value(self) -> None:
        """A STEADY_FIXED signal in steady with a non-quiet value is refused (steady_not_quiet)."""
        doc = _cruise_doc()
        # AEB.Active is in STEADY_FIXED with quiet value 0; refuse any other value.
        doc["steady"] = {"Vehicle.CMS.ADAS.AEB.Active": 1}
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "steady_not_quiet"

    def test_steady_fixed_signal_refuses_non_quiet_value_other_key(self) -> None:
        """Horn.Active (STEADY_FIXED, quiet=0) refuses value 1 with steady_not_quiet."""
        doc = _cruise_doc()
        doc["steady"] = {"Vehicle.Body.Horn.IsActive": 1}
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "steady_not_quiet"

    def test_steady_fixed_signal_accepts_quiet_value(self) -> None:
        """A STEADY_FIXED signal in steady with the quiet value is accepted."""
        doc = _cruise_doc()
        doc["steady"] = {"Vehicle.CMS.ADAS.AEB.Active": 0}
        result = validate(doc)
        assert result["steady"]["Vehicle.CMS.ADAS.AEB.Active"] == 0

    def test_steady_first_tick_signal_accepts_non_quiet_value(self) -> None:
        """A STEADY_FIRST_TICK signal in steady can have any numeric value (not steady_not_quiet)."""
        doc = _cruise_doc()
        # OTA.IsUpdateAvailable is STEADY_FIRST_TICK — no quiet-value restriction
        doc["steady"] = {"Vehicle.CMS.Connectivity.OTA.IsUpdateAvailable": 1}
        result = validate(doc)
        assert result["steady"]["Vehicle.CMS.Connectivity.OTA.IsUpdateAvailable"] == 1


# ---------------------------------------------------------------------------
# 7. Acceleration validation
# ---------------------------------------------------------------------------

class TestAccelerationValidation:
    def test_acceleration_too_low_refused(self) -> None:
        doc = _doc_with_event(accel_keys=[[0.0, 0.0], [1.0, -9.5], [2.6, 0.0]])
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "acceleration_out_of_range"

    def test_acceleration_too_high_refused(self) -> None:
        doc = _doc_with_event(accel_keys=[[0.0, 0.0], [1.0, 5.0], [2.6, 0.0]])
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "acceleration_out_of_range"

    def test_acceleration_at_bounds_accepted(self) -> None:
        doc = _doc_with_event(accel_keys=[[0.0, -9.0], [1.0, 4.0], [2.6, 0.0]])
        result = validate(doc)
        assert result is not None


# ---------------------------------------------------------------------------
# 8. Track key time-ordering and bounds
# ---------------------------------------------------------------------------

class TestTrackKeyOrdering:
    def test_duplicate_times_refused(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.AEB.Active": {
                "interp": "step",
                "keys": [[0.5, 1], [0.5, 0]],  # duplicate time
            }
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "keys_not_strictly_increasing"

    def test_non_increasing_times_refused(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.AEB.Active": {
                "interp": "step",
                "keys": [[1.0, 1], [0.5, 0]],  # reversed
            }
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "keys_not_strictly_increasing"

    def test_key_before_zero_refused(self) -> None:
        doc = _doc_with_event(duration=2.6)
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.AEB.Active": {
                "interp": "step",
                "keys": [[-0.1, 1], [2.0, 0]],
            }
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "key_out_of_duration"

    def test_key_after_duration_refused(self) -> None:
        doc = _doc_with_event(duration=2.6)
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.AEB.Active": {
                "interp": "step",
                "keys": [[0.5, 1], [3.0, 0]],  # 3.0 > 2.6
            }
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "key_out_of_duration"


# ---------------------------------------------------------------------------
# 9. Null placement rule
# ---------------------------------------------------------------------------

class TestNullPlacement:
    def test_null_at_first_key_accepted(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.FollowingDistance": {
                "interp": "linear",
                "keys": [[0.0, None], [1.5, 8.0], [2.6, 12.0]],
            }
        }
        result = validate(doc)
        assert result is not None

    def test_null_at_second_key_refused(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.FollowingDistance": {
                "interp": "linear",
                "keys": [[0.0, 8.0], [1.0, None], [2.6, 12.0]],
            }
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "null_not_first"


# ---------------------------------------------------------------------------
# 10. Step track binary values
# ---------------------------------------------------------------------------

class TestStepTrackBinaryValues:
    def test_step_track_non_binary_refused(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.FCW.IsWarning": {
                "interp": "step",
                "keys": [[0.0, 0.5], [2.0, 0]],  # 0.5 is not 0 or 1
            }
        }
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "step_value_not_binary"

    def test_step_track_binary_values_accepted(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.FCW.IsWarning": {
                "interp": "step",
                "keys": [[0.0, 1], [2.0, 0]],
            }
        }
        result = validate(doc)
        assert result is not None


# ---------------------------------------------------------------------------
# 11. Event placement constraints
# ---------------------------------------------------------------------------

class TestEventPlacement:
    def test_event_too_early_refused(self) -> None:
        """atTripFraction × minTripSeconds − leadInSeconds < 90."""
        # 0.4 × 240 - 15 = 96 - 15 = 81 < 90
        doc = _doc_with_event(min_trip=240, at_fraction=0.4, lead_in=15.0)
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "event_too_early"

    def test_event_exactly_at_90s_accepted(self) -> None:
        """atTripFraction × minTripSeconds − leadInSeconds == 90 → accepted."""
        # 0.5 × 240 - 30 = 120 - 30 = 90 (exact boundary)
        doc = _doc_with_event(min_trip=240, at_fraction=0.5, lead_in=30.0, duration=2.6)
        result = validate(doc)
        assert result is not None

    def test_event_too_late_refused(self) -> None:
        """event end + 30 s > minTripSeconds."""
        # atTripFraction=0.95, minTripSeconds=240 → event at 228s, end at 230.6s, +30=260.6>240
        doc = _doc_with_event(min_trip=240, at_fraction=0.95, lead_in=10.0, duration=2.6)
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "event_too_late"

    def test_event_fits_exactly_accepted(self) -> None:
        """event end + 30 s == minTripSeconds → accepted."""
        # Need: at_fraction * min_trip + duration + 30 == min_trip
        # 0.5 * 300 + 2.6 + 30 = 150 + 32.6 = 182.6 ≤ 300 ✓, early: 0.5*300-15=135≥90 ✓
        doc = _doc_with_event(min_trip=300, at_fraction=0.5, lead_in=15.0, duration=2.6)
        result = validate(doc)
        assert result is not None


# ---------------------------------------------------------------------------
# 12. signal_ranges validation
# ---------------------------------------------------------------------------

class TestSignalRanges:
    def test_value_out_of_range_refused(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.FollowingDistance": {
                "interp": "linear",
                "keys": [[0.0, None], [1.5, 999.0], [2.6, 12.0]],
            }
        }
        signal_ranges = {"Vehicle.CMS.ADAS.FollowingDistance": (0.0, 200.0)}
        with pytest.raises(ScenarioError) as exc:
            validate(doc, signal_ranges=signal_ranges)
        assert exc.value.code == "value_out_of_range"

    def test_value_within_range_accepted(self) -> None:
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.FollowingDistance": {
                "interp": "linear",
                "keys": [[0.0, None], [1.5, 8.0], [2.6, 12.0]],
            }
        }
        signal_ranges = {"Vehicle.CMS.ADAS.FollowingDistance": (0.0, 200.0)}
        result = validate(doc, signal_ranges=signal_ranges)
        assert result is not None

    def test_no_signal_ranges_skips_range_check(self) -> None:
        """Without signal_ranges, range check is skipped."""
        doc = _doc_with_event()
        doc["events"][0]["tracks"] = {
            "Vehicle.CMS.ADAS.FollowingDistance": {
                "interp": "linear",
                "keys": [[0.0, None], [1.5, 999.0], [2.6, 12.0]],
            }
        }
        result = validate(doc)  # no signal_ranges — should NOT raise
        assert result is not None


# ---------------------------------------------------------------------------
# 13. load_library name mismatch
# ---------------------------------------------------------------------------

class TestLoadLibraryNameMismatch:
    def test_name_mismatch_refused(self, tmp_path) -> None:
        lib_dir = tmp_path / "library"
        lib_dir.mkdir()
        doc = {
            "schemaVersion": SCHEMA_VERSION,
            "name": "wrong_name",
            "title": "X",
            "description": "X",
            "minTripSeconds": 90,
            "motion": "route",
            "steady": {},
            "events": [],
        }
        (lib_dir / "cruise.json").write_text(json.dumps(doc))
        with pytest.raises(ScenarioError) as exc:
            load_library(str(lib_dir))
        assert exc.value.code == "name_mismatch"


# ---------------------------------------------------------------------------
# 14. index() shape
# ---------------------------------------------------------------------------

class TestIndexShape:
    def test_index_returns_list(self) -> None:
        lib = load_library()
        result = index(lib)
        assert isinstance(result, list)

    def test_index_has_correct_fields(self) -> None:
        lib = load_library()
        result = index(lib)
        for item in result:
            assert set(item.keys()) == {"name", "title", "description", "minRouteLength"}

    def test_index_length_matches_library(self) -> None:
        lib = load_library()
        result = index(lib)
        assert len(result) == len(lib)

    def test_index_min_route_length_values(self) -> None:
        lib = load_library()
        result = index(lib)
        by_name = {item["name"]: item for item in result}
        assert by_name["cruise"]["minRouteLength"] == min_route_length(lib["cruise"])
        assert by_name["hard_braking"]["minRouteLength"] == min_route_length(lib["hard_braking"])
        assert by_name["collision_avoidance"]["minRouteLength"] == min_route_length(
            lib["collision_avoidance"]
        )


# ---------------------------------------------------------------------------
# 15. min_route_length()
# ---------------------------------------------------------------------------

class TestMinRouteLength:
    def test_exact_multiple_of_15(self) -> None:
        """225 / 15 = 15.0 → ceil = 15, + 1 = 16."""
        doc = _cruise_doc()
        doc["minTripSeconds"] = 225
        assert min_route_length(doc) == 16

    def test_ceiling_applied(self) -> None:
        """226 / 15 = 15.066... → ceil = 16, + 1 = 17."""
        doc = _cruise_doc()
        doc["minTripSeconds"] = 226
        assert min_route_length(doc) == 17

    def test_cruise_library_scenario(self) -> None:
        """cruise minTripSeconds=75 → ceil(75/15) + 1 = 5 + 1 = 6."""
        lib = load_library()
        assert min_route_length(lib["cruise"]) == 6

    def test_hard_braking_library_scenario(self) -> None:
        """hard_braking minTripSeconds=240 → ceil(240/15) + 1 = 16 + 1 = 17."""
        lib = load_library()
        assert min_route_length(lib["hard_braking"]) == 17

    def test_collision_avoidance_library_scenario(self) -> None:
        """collision_avoidance minTripSeconds=240 → ceil(240/15) + 1 = 17."""
        lib = load_library()
        assert min_route_length(lib["collision_avoidance"]) == 17


# ---------------------------------------------------------------------------
# 16. Constants shape
# ---------------------------------------------------------------------------

class TestConstants:
    def test_schema_version_is_one(self) -> None:
        assert SCHEMA_VERSION == 1

    def test_name_re_accepts_valid(self) -> None:
        assert NAME_RE.match("cruise")
        assert NAME_RE.match("hard_braking")
        assert NAME_RE.match("collision_avoidance")

    def test_name_re_rejects_invalid(self) -> None:
        assert not NAME_RE.match("../x")
        assert not NAME_RE.match("cruise.json")
        assert not NAME_RE.match("A")
        assert not NAME_RE.match("a" * 41)

    def test_motion_fqns_contains_speed(self) -> None:
        assert "Vehicle.Speed" in MOTION_FQNS

    def test_track_fqns_contains_aeb(self) -> None:
        assert "Vehicle.CMS.ADAS.AEB.Active" in TRACK_FQNS

    def test_steady_fixed_all_zero(self) -> None:
        for v in STEADY_FIXED.values():
            assert v == 0

    def test_steady_first_tick_is_frozenset(self) -> None:
        assert isinstance(STEADY_FIRST_TICK, frozenset)


# ---------------------------------------------------------------------------
# 17. Structural refusals (architect review of T2.2): malformed input is a
#     ScenarioError with a code, never a TypeError/IndexError.
# ---------------------------------------------------------------------------

class TestStructuralRefusals:
    @pytest.mark.parametrize("mutate, code", [
        (lambda d: d.update(title=""), "text_invalid"),
        (lambda d: d.update(description=5), "text_invalid"),
        (lambda d: d.update(motion="replay"), "motion_unsupported"),
        (lambda d: d.update(minTripSeconds=0), "min_trip_invalid"),
        (lambda d: d.update(minTripSeconds=901), "min_trip_invalid"),
        (lambda d: d.update(minTripSeconds="300"), "min_trip_invalid"),
        (lambda d: d.update(steady=[]), "steady_invalid"),
        (lambda d: d.update(steady={"Vehicle.Body.Horn.IsActive": "0"}), "steady_invalid"),
        (lambda d: d.update(events={}), "events_invalid"),
        (lambda d: d["events"][0].update(name="Bad Name"), "event_name_invalid"),
        (lambda d: d["events"].append(dict(d["events"][0])), "event_name_duplicate"),
        (lambda d: d["events"][0].update(atTripFraction=1.0), "event_fraction_invalid"),
        (lambda d: d["events"][0].update(entrySpeedMph=[50, 40]), "entry_speed_invalid"),
        (lambda d: d["events"][0].update(entrySpeedMph=[45]), "entry_speed_invalid"),
        (lambda d: d["events"][0].update(entrySpeedMph=[45, 120]), "entry_speed_invalid"),
        (lambda d: d["events"][0].update(leadInSeconds=-1), "lead_in_invalid"),
        (lambda d: d["events"][0].update(durationSeconds=0), "duration_invalid"),
        (lambda d: d["events"][0].pop("acceleration"), "acceleration_missing"),
        (lambda d: d["events"][0].update(acceleration={"keys": [[0.0, -1.0]]}), "key_malformed"),
        (lambda d: d["events"][0].update(acceleration={"keys": [[0.0, None], [1.0, 0.0]]}), "key_malformed"),
        (lambda d: d["events"][0].update(acceleration={"keys": [0.0, 1.0]}), "key_malformed"),
        (lambda d: d["events"][0].update(tracks=[]), "tracks_invalid"),
        (lambda d: d["events"][0].update(tracks={"Vehicle.CMS.ADAS.AEB.Active": {"interp": "step", "keys": []}}),
         "key_malformed"),
        (lambda d: d["events"][0].update(tracks={"Vehicle.CMS.ADAS.AEB.Active": {"interp": "step", "keys": [[0.5]]}}),
         "key_malformed"),
    ])
    def test_refused_with_code(self, mutate, code) -> None:
        doc = _doc_with_event()
        mutate(doc)
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == code

    def test_non_object_doc_refused(self) -> None:
        with pytest.raises(ScenarioError) as exc:
            validate([])
        assert exc.value.code == "doc_invalid"

    def test_library_descriptions_read_as_plain_text(self) -> None:
        for name, doc in load_library().items():
            assert 40 <= len(doc["description"]) <= 500, name
            assert "CMS" not in doc["description"] and "campaign" not in doc["description"], name


# ---------------------------------------------------------------------------
# VSS 6.1 old-path aliases (spec 2026-12-07-vss-6-1-signal-alignment D8)
#
# Old paths come from the canonical renames file, never literals (spec D5).
# Mutants: alias lookup removed; key not rewritten (old key left in the doc);
# quiet-value / DBC-range checks run on the old key instead of the new one.
# ---------------------------------------------------------------------------

import logging  # noqa: E402

from _shared.sim_scenarios import _STEADY_ALLOWLIST  # noqa: E402

_RENAMES_FILE = (pathlib.Path(__file__).resolve().parents[3]
                 / "deployment" / "config" / "vss" / "renames-6.1.json")


def _renames() -> dict:
    return json.loads(_RENAMES_FILE.read_text(encoding="utf-8"))


def _pair(new_in, *, exclude_old=()) -> tuple:
    """First (old, new) renames entry whose new path is in *new_in* and whose old path is
    in no allowlist (so it can only be accepted as an alias)."""
    allowed = set(_STEADY_ALLOWLIST) | set(TRACK_FQNS) | set(exclude_old)
    for old, new in sorted(_renames().items()):
        if new in new_in and old not in allowed:
            return old, new
    pytest.fail(f"no renames entry with a new path in {sorted(new_in)}")


def _alias_warned(caplog, old: str) -> bool:
    return any(r.levelno == logging.WARNING and old in r.getMessage() for r in caplog.records)


class TestVssOldPathAliases:
    def test_old_track_path_accepted_as_new_and_key_rewritten(self, caplog) -> None:
        old, new = _pair(TRACK_FQNS)
        doc = _doc_with_event(tracks={old: {"interp": "step", "keys": [[0.0, 1], [2.0, 0]]}})
        with caplog.at_level(logging.WARNING):
            result = validate(doc)
        tracks = result["events"][0]["tracks"]
        assert list(tracks) == [new]
        assert tracks[new] == {"interp": "step", "keys": [[0.0, 1], [2.0, 0]]}
        assert _alias_warned(caplog, old)

    def test_old_steady_fixed_path_accepted_as_new_and_key_rewritten(self, caplog) -> None:
        old, new = _pair(set(STEADY_FIXED))
        doc = _cruise_doc()
        doc["steady"] = {old: STEADY_FIXED[new]}
        with caplog.at_level(logging.WARNING):
            result = validate(doc)
        assert result["steady"] == {new: STEADY_FIXED[new]}
        assert _alias_warned(caplog, old)

    def test_old_steady_first_tick_path_accepted(self, caplog) -> None:
        old, new = _pair(STEADY_FIRST_TICK)
        doc = _cruise_doc()
        doc["steady"] = {old: 3}
        with caplog.at_level(logging.WARNING):
            result = validate(doc)
        assert result["steady"] == {new: 3}
        assert _alias_warned(caplog, old)

    def test_rewrite_preserves_order_and_values(self) -> None:
        old, new = _pair(STEADY_FIRST_TICK)
        before = sorted(p for p in STEADY_FIRST_TICK if p not in (old, new))[:2]
        doc = _cruise_doc()
        doc["steady"] = {before[0]: 1, old: 2, before[1]: 4}
        steady_obj = doc["steady"]
        result = validate(doc)
        assert list(result["steady"].items()) == [(before[0], 1), (new, 2), (before[1], 4)]
        assert result["steady"] is steady_obj   # rewritten in place

    def test_allowlisted_path_never_remapped(self, caplog) -> None:
        # A path that is both a renames old path and itself allowlisted stays as written.
        both = [o for o in _renames() if o in _STEADY_ALLOWLIST or o in TRACK_FQNS]
        if not both:
            pytest.skip("no renames old path is currently allowlisted")
        doc = _cruise_doc()
        steady = [o for o in both if o in _STEADY_ALLOWLIST]
        if not steady:
            pytest.skip("no renames old path is in the steady allowlist")
        doc["steady"] = {steady[0]: 0}
        with caplog.at_level(logging.WARNING):
            result = validate(doc)
        assert list(result["steady"]) == [steady[0]]
        assert not _alias_warned(caplog, steady[0])

    def test_old_path_with_unallowlisted_new_path_refused(self) -> None:
        allowed = set(_STEADY_ALLOWLIST) | set(TRACK_FQNS)
        old = next(o for o, n in sorted(_renames().items()) if n not in allowed and o not in allowed)
        doc = _cruise_doc()
        doc["steady"] = {old: 0}
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "signal_not_allowed"
        doc = _doc_with_event(tracks={old: {"interp": "step", "keys": [[0.0, 1]]}})
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "signal_not_allowed"

    def test_quiet_value_checked_on_resolved_path(self) -> None:
        old, new = _pair(set(STEADY_FIXED))
        doc = _cruise_doc()
        doc["steady"] = {old: STEADY_FIXED[new] + 1}
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "steady_not_quiet"

    def test_dbc_range_checked_on_resolved_path(self) -> None:
        old, new = _pair(TRACK_FQNS)
        doc = _doc_with_event(tracks={old: {"interp": "step", "keys": [[0.0, 1]]}})
        with pytest.raises(ScenarioError) as exc:
            validate(doc, signal_ranges={new: (0, 0)})
        assert exc.value.code == "value_out_of_range"

    def test_old_and_new_path_in_one_block_refused(self) -> None:
        old, new = _pair(STEADY_FIRST_TICK)
        doc = _cruise_doc()
        doc["steady"] = {old: 1, new: 2}
        with pytest.raises(ScenarioError) as exc:
            validate(doc)
        assert exc.value.code == "signal_duplicate"
