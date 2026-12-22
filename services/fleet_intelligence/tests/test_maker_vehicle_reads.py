"""Tests for _project_vehicle_reads and the vehicleReads field on
project_investigation_result (spec 2026-11-10-quality-agent-sovd-reads D6/D8).

Mutants exercised manually in the hand-back:
  (a) remove the skip in command_response_handler → not relevant to this file.
  (b) read purpose from payload → not relevant to this file.
  (c) pass an unknown evidence field into vehicleReads: inject an extra key
      (e.g., 'secretFleetId') into the evidence dict and verify it does NOT
      appear in the vehicleReads output.
"""
from __future__ import annotations

import sys
import os
import pytest

# ---------------------------------------------------------------------------
# Path setup — same pattern as test_maker_scope.py
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SVC_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
if _SVC_ROOT not in sys.path:
    sys.path.insert(0, _SVC_ROOT)

from services.fleet_intelligence import maker as _mk


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------

def _vehicle_reads_evidence(
    *,
    asked_at: str = "2026-11-10T14:00:00+00:00",
    sample: str = "online_only",
    wanted: dict | None = None,
    candidates_offline: dict | None = None,
    cars: list | None = None,
    summary: dict | None = None,
    codes_matched: bool = False,
    **extra,
) -> dict:
    """Minimal valid quality.vehicle_reads evidence entry value."""
    ev: dict = {
        "asked_at": asked_at,
        "sample": sample,
        "wanted": wanted or {"affected": 10, "controls": 5},
        "candidates_offline": candidates_offline or {"affected": 2, "controls": 1},
        "cars": cars if cars is not None else [_one_car()],
        "summary": summary or {
            "affected_asked": 8, "affected_answered": 7, "affected_with_code": 5,
            "controls_asked": 4, "controls_answered": 4, "controls_with_code": 0,
        },
        "codes_matched": codes_matched,
    }
    ev.update(extra)  # inject extra unknown fields for mutant-c test
    return ev


def _one_car(
    vin: str = "MRDAZ01S0SR033L7G",
    role: str = "affected",
    answered: bool = True,
    answer_status: str = "SUCCEEDED",
) -> dict:
    return {
        "vin": vin,
        "role": role,
        "answered": answered,
        "answer_status": answer_status,
        "read_at": "2026-11-10T14:00:05+00:00",
        "codes": [
            {
                "code": "P1AB",
                "status": "confirmed",
                "ecu": "ECU_ENGINE",
                "freeze_frame": {
                    "engineRpm": {"value": 2800, "unit": "rpm",
                                  "timestamp": "2026-11-10T14:00:05Z"},
                },
            }
        ],
        "identity": {
            "TCU": {
                "sw": "a1b2c3d4",
                "hw": "00112233",
                "expected_sw": "a1b2c3d4",
                "expected_hw": "00112233",
            }
        },
    }


def _finding_with_reads(ev_value) -> dict:
    """Minimal Finding that carries a quality.vehicle_reads evidence entry."""
    return {
        "finding_id": "FIND-vr-0001",
        "finding_key": "dummy-key",
        "agent_id": "agent-fi-quality",
        "finding_kind": "quality.investigation",
        "scope": {"population_id": "meridian-motors"},
        "severity": "soon",
        "confidence": "medium",
        "headline": "P1AB in lot L",
        "computed_at": "2026-11-10T14:00:00+00:00",
        "evidence": [
            {"kind": "quality.root_cause",
             "value": {"candidate_id": "cand-1", "failure_mode_id": "fm-1",
                       "diagnosis_source": "model", "confidence": "medium",
                       "reasoning": "Lot shows wear."}},
            {"kind": "quality.vehicle_reads", "value": ev_value},
        ],
        "recommended_action": {"action_kind": "record_engineering_decision",
                               "parameters": {"option_id": "opt-1"}},
    }


# ---------------------------------------------------------------------------
# _project_vehicle_reads unit tests
# ---------------------------------------------------------------------------

class TestProjectVehicleReads:
    def test_none_when_evidence_absent(self):
        """No quality.vehicle_reads evidence → vehicleReads is None."""
        assert _mk._project_vehicle_reads(None) is None

    def test_none_when_evidence_not_dict(self):
        assert _mk._project_vehicle_reads("not-a-dict") is None
        assert _mk._project_vehicle_reads([]) is None

    def test_basic_structure(self):
        ev = _vehicle_reads_evidence()
        result = _mk._project_vehicle_reads(ev)
        assert result is not None
        assert result["askedAt"] == "2026-11-10T14:00:00+00:00"
        assert result["sample"] == "online_only"
        assert result["wanted"] == {"affected": 10, "controls": 5}
        assert result["candidatesOffline"] == {"affected": 2, "controls": 1}
        assert result["codesMatched"] is False

    def test_summary_counts_projected(self):
        ev = _vehicle_reads_evidence()
        result = _mk._project_vehicle_reads(ev)
        s = result["summary"]
        assert s["affectedAsked"] == 8
        assert s["affectedAnswered"] == 7
        assert s["affectedWithCode"] == 5
        assert s["controlsAsked"] == 4
        assert s["controlsAnswered"] == 4
        assert s["controlsWithCode"] == 0

    def test_car_fields_allowlisted(self):
        ev = _vehicle_reads_evidence()
        result = _mk._project_vehicle_reads(ev)
        assert len(result["cars"]) == 1
        car = result["cars"][0]
        assert car["vin"] == "MRDAZ01S0SR033L7G"
        assert car["role"] == "affected"
        assert car["answered"] is True
        assert car["answerStatus"] == "SUCCEEDED"
        assert car["readAt"] == "2026-11-10T14:00:05+00:00"

    def test_code_fields_allowlisted(self):
        ev = _vehicle_reads_evidence()
        result = _mk._project_vehicle_reads(ev)
        code = result["cars"][0]["codes"][0]
        assert code["code"] == "P1AB"
        assert code["status"] == "confirmed"
        assert code["ecu"] == "ECU_ENGINE"
        assert isinstance(code["freezeFrame"], dict)
        assert "engineRpm" in code["freezeFrame"]

    def test_identity_fields_allowlisted(self):
        ev = _vehicle_reads_evidence()
        result = _mk._project_vehicle_reads(ev)
        identity = result["cars"][0]["identity"]
        assert "TCU" in identity
        ecu = identity["TCU"]
        assert ecu["sw"] == "a1b2c3d4"
        assert ecu["hw"] == "00112233"
        assert ecu["expectedSw"] == "a1b2c3d4"
        assert ecu["expectedHw"] == "00112233"

    def test_at_most_15_cars(self):
        """Hard ceiling at 15 cars (spec D3)."""
        cars = [_one_car(vin=f"MRDAZ01S0SR0{i:05d}") for i in range(20)]
        ev = _vehicle_reads_evidence(cars=cars)
        result = _mk._project_vehicle_reads(ev)
        assert len(result["cars"]) == 15, (
            f"Expected at most 15 cars; got {len(result['cars'])}. "
            "Mutant: raise the ceiling → test fails."
        )

    def test_unknown_evidence_field_excluded(self):
        """Mutant (c): unknown evidence fields must NOT appear in vehicleReads.

        If the helper naively passes through the evidence dict (not allowlisting),
        an extra field like 'secretFleetId' would appear in the output.
        """
        ev = _vehicle_reads_evidence(secretFleetId="flt-secret-internal",
                                     internalNote="do not expose")
        result = _mk._project_vehicle_reads(ev)
        assert result is not None
        # Unknown top-level keys must be absent
        assert "secretFleetId" not in result, (
            "Unknown field 'secretFleetId' leaked into vehicleReads. "
            "Mutant (c) [pass unknown field through] would cause this failure."
        )
        assert "internalNote" not in result, (
            "Unknown field 'internalNote' leaked into vehicleReads. "
            "Mutant (c) [pass unknown field through] would cause this failure."
        )
        # Only known fields are present
        allowed_top_keys = {
            "askedAt", "sample", "wanted", "candidatesOffline",
            "cars", "summary", "codesMatched", "sentence", "notAskedReason",
        }
        extra = set(result.keys()) - allowed_top_keys
        assert not extra, f"Unexpected keys in vehicleReads: {extra}"

    def test_absent_evidence_returns_none(self):
        """Evidence value that is not a dict returns None (no vehicleReads key)."""
        assert _mk._project_vehicle_reads(None) is None
        assert _mk._project_vehicle_reads({}) is not None  # empty dict → present (empty structure)

    def test_empty_cars_list(self):
        ev = _vehicle_reads_evidence(cars=[])
        result = _mk._project_vehicle_reads(ev)
        assert result["cars"] == []

    def test_no_answer_car(self):
        """A car that did not answer still appears in the list."""
        car = _one_car(answered=False, answer_status="no_answer")
        car["codes"] = []
        car["identity"] = {}
        ev = _vehicle_reads_evidence(cars=[car])
        result = _mk._project_vehicle_reads(ev)
        assert len(result["cars"]) == 1
        assert result["cars"][0]["answered"] is False
        assert result["cars"][0]["codes"] == []

    def test_non_dict_summary_gives_none(self):
        ev = _vehicle_reads_evidence()
        ev["summary"] = "not-a-dict"
        result = _mk._project_vehicle_reads(ev)
        assert result["summary"] is None

    def test_codes_matched_true(self):
        ev = _vehicle_reads_evidence(codes_matched=True)
        result = _mk._project_vehicle_reads(ev)
        assert result["codesMatched"] is True


# ---------------------------------------------------------------------------
# project_investigation_result integration tests
# ---------------------------------------------------------------------------

class TestProjectInvestigationResultVehicleReads:
    def test_vehicle_reads_present_when_evidence_exists(self):
        ev = _vehicle_reads_evidence()
        finding = _finding_with_reads(ev)
        result = _mk.project_investigation_result(finding)
        assert "vehicleReads" in result
        vr = result["vehicleReads"]
        assert vr is not None
        assert vr["askedAt"] == "2026-11-10T14:00:00+00:00"
        assert len(vr["cars"]) == 1

    def test_vehicle_reads_none_when_evidence_absent(self):
        """Finding without quality.vehicle_reads evidence → vehicleReads is None."""
        finding = {
            "finding_id": "FIND-novr-0001",
            "finding_key": "dummy",
            "agent_id": "agent-fi-quality",
            "finding_kind": "quality.investigation",
            "scope": {"population_id": "meridian-motors"},
            "severity": "soon",
            "confidence": "medium",
            "headline": "No reads",
            "computed_at": "2026-11-10T14:00:00+00:00",
            "evidence": [
                {"kind": "quality.root_cause",
                 "value": {"candidate_id": "cand-1", "failure_mode_id": "fm-1",
                           "diagnosis_source": "rules", "confidence": "low",
                           "reasoning": "Rules fallback."}},
            ],
            "recommended_action": {"parameters": {"option_id": None}},
        }
        result = _mk.project_investigation_result(finding)
        assert "vehicleReads" in result
        assert result["vehicleReads"] is None

    def test_vehicle_reads_does_not_leak_forbidden_tokens(self):
        """FORBIDDEN_TOKENS must not appear as keys anywhere in vehicleReads."""
        car = _one_car()
        # inject a forbidden field that the allowlist should block at the car level
        car["fleetId"] = "flt-secret"   # forbidden key — must be dropped
        car["driverId"] = "drv-secret"  # forbidden key — must be dropped
        ev = _vehicle_reads_evidence(cars=[car])
        finding = _finding_with_reads(ev)
        result = _mk.project_investigation_result(finding)
        vr = result["vehicleReads"]
        assert vr is not None

        import json
        vr_str = json.dumps(vr)
        for tok in ("fleetId", "driverId", "fleet_id", "driver_id"):
            assert tok not in vr_str, (
                f"Forbidden token '{tok}' appeared in vehicleReads: {vr_str[:200]}"
            )


# ---------------------------------------------------------------------------
# freezeFrame per-signal projection tests (spec FB2 / review W3)
# ---------------------------------------------------------------------------

class TestProjectFreezeFrame:
    def test_non_dict_freeze_frame_gives_none(self):
        """Non-dict freeze_frame → freezeFrame is None."""
        car = _one_car()
        car["codes"][0]["freeze_frame"] = ["not", "a", "dict"]
        ev = _vehicle_reads_evidence(cars=[car])
        result = _mk._project_vehicle_reads(ev)
        assert result["cars"][0]["codes"][0]["freezeFrame"] is None, (
            "Mutant: pass freeze_frame through raw → test fails."
        )

    def test_signal_projected_per_field(self):
        """freeze_frame signal is projected as {name: {value, unit, timestamp}}."""
        car = _one_car()
        car["codes"][0]["freeze_frame"] = {
            "engineRpm": {"value": 2800, "unit": "rpm", "timestamp": "2026-11-10T14:00:05Z"},
        }
        ev = _vehicle_reads_evidence(cars=[car])
        result = _mk._project_vehicle_reads(ev)
        ff = result["cars"][0]["codes"][0]["freezeFrame"]
        assert isinstance(ff, dict)
        sig = ff["engineRpm"]
        assert sig["value"] == 2800
        assert sig["unit"] == "rpm"
        assert sig["timestamp"] == "2026-11-10T14:00:05Z"
        assert set(sig.keys()) == {"value", "unit", "timestamp"}, (
            "Signal must have exactly value/unit/timestamp keys."
        )

    def test_bool_value_gives_none(self):
        """bool value is not a number (_n rejects bools) → value is None."""
        car = _one_car()
        car["codes"][0]["freeze_frame"] = {
            "boolSignal": {"value": True, "unit": "flag", "timestamp": None},
        }
        ev = _vehicle_reads_evidence(cars=[car])
        result = _mk._project_vehicle_reads(ev)
        ff = result["cars"][0]["codes"][0]["freezeFrame"]
        assert ff["boolSignal"]["value"] is None, (
            "bool is not a number; value must be None."
        )

    def test_non_dict_signal_skipped(self):
        """Non-dict signal is skipped; dict signal is projected."""
        car = _one_car()
        car["codes"][0]["freeze_frame"] = {
            "good": {"value": 100, "unit": "rpm", "timestamp": None},
            "bad": "not-a-dict",
        }
        ev = _vehicle_reads_evidence(cars=[car])
        result = _mk._project_vehicle_reads(ev)
        ff = result["cars"][0]["codes"][0]["freezeFrame"]
        assert "good" in ff
        assert "bad" not in ff, "Non-dict signal must be skipped."

    def test_signal_name_rejected_by_code_is_dropped(self):
        """Signal names not passing _code (forbidden tokens) are dropped."""
        car = _one_car()
        car["codes"][0]["freeze_frame"] = {
            "latitude": {"value": 51.5074, "unit": "deg", "timestamp": None},
            "engineRpm": {"value": 2800, "unit": "rpm", "timestamp": None},
        }
        ev = _vehicle_reads_evidence(cars=[car])
        result = _mk._project_vehicle_reads(ev)
        ff = result["cars"][0]["codes"][0]["freezeFrame"]
        assert "latitude" not in ff, (
            "Signal name 'latitude' (forbidden) must be dropped. "
            "Mutant: skip _code on signal names → test fails."
        )
        assert "engineRpm" in ff

    def test_at_most_20_signals(self):
        """At most 20 signals are projected from a freeze_frame."""
        car = _one_car()
        car["codes"][0]["freeze_frame"] = {
            f"signal{i:03d}": {"value": i, "unit": "unit", "timestamp": None}
            for i in range(25)
        }
        ev = _vehicle_reads_evidence(cars=[car])
        result = _mk._project_vehicle_reads(ev)
        ff = result["cars"][0]["codes"][0]["freezeFrame"]
        assert len(ff) <= 20, (
            f"Expected at most 20 signals; got {len(ff)}. "
            "Mutant: remove the 20-signal cap → test fails."
        )
        assert len(ff) == 20, f"Expected exactly 20 signals; got {len(ff)}."

    def test_freeze_frame_does_not_leak_forbidden_tokens(self):
        """Extended leak test: forbidden tokens in freeze_frame must not appear in json.dumps."""
        import json
        car = _one_car()
        car["codes"][0]["freeze_frame"] = {
            # forbidden as signal names
            "latitude":          {"value": 51.5074, "unit": "deg", "timestamp": "2026-11-10T14:00:05Z"},
            "longitude":         {"value": -0.1278, "unit": "deg", "timestamp": "2026-11-10T14:00:05Z"},
            "fleetId":           {"value": 100,     "unit": "none", "timestamp": None},
            "demo-rental-carshare": {"value": 1,    "unit": "none", "timestamp": None},
            "driver_id":         {"value": 42,      "unit": "none", "timestamp": None},
            # coordinate pair as signal name
            "48.1234, 11.5678":  {"value": 2800,    "unit": "rpm",  "timestamp": "2026-11-10T14:00:05Z"},
            # forbidden fleet id as unit
            "engineLoad":        {"value": 85,      "unit": "demo-rental-carshare", "timestamp": None},
            # coordinate pair as unit
            "throttlePos":       {"value": 50,      "unit": "48.1234, 11.5678",     "timestamp": None},
            # coordinate pair as string value (must not appear: _n rejects strings)
            "speed":             {"value": "48.1234, 11.5678", "unit": "km/h",      "timestamp": None},
        }
        ev = _vehicle_reads_evidence(cars=[car])
        result = _mk._project_vehicle_reads(ev)
        assert result is not None

        result_str = json.dumps(result)
        for tok in ("latitude", "longitude", "fleetId", "demo-rental-carshare", "driver_id"):
            assert tok not in result_str, (
                f"Forbidden token '{tok}' leaked into vehicleReads freeze_frame: "
                f"{result_str[:300]}"
            )
        assert "48.1234" not in result_str, (
            f"Coordinate pair leaked into vehicleReads freeze_frame: {result_str[:300]}"
        )


# ---------------------------------------------------------------------------
# sentence and notAskedReason fields (spec FB2 / review W4)
# ---------------------------------------------------------------------------

class TestVehicleReadsSentenceAndNotAskedReason:
    def test_sentence_projected_through_safe_text(self):
        """sentence from evidence value is projected via safe_text."""
        ev = _vehicle_reads_evidence()
        ev["sentence"] = "10 cars were asked; 8 answered."
        result = _mk._project_vehicle_reads(ev)
        assert result["sentence"] == "10 cars were asked; 8 answered."

    def test_sentence_forbidden_token_rejected(self):
        """sentence containing a forbidden token → None (mutant: skip safe_text → test fails)."""
        ev = _vehicle_reads_evidence()
        ev["sentence"] = "fleetId is exposed here"
        result = _mk._project_vehicle_reads(ev)
        assert result["sentence"] is None, (
            "Sentence with forbidden token must be rejected by safe_text. "
            "Mutant: pass sentence without safe_text → test fails."
        )

    def test_sentence_absent_gives_none(self):
        """No sentence key in evidence → None."""
        ev = _vehicle_reads_evidence()
        ev.pop("sentence", None)
        result = _mk._project_vehicle_reads(ev)
        assert "sentence" in result
        assert result["sentence"] is None

    def test_not_asked_reason_valid_enum_values(self):
        """All five valid not_asked_reason values are passed through."""
        for reason in ("disabled", "daily_limit", "service_error", "none_online", "step_failed"):
            ev = _vehicle_reads_evidence()
            ev["not_asked_reason"] = reason
            result = _mk._project_vehicle_reads(ev)
            assert result["notAskedReason"] == reason, (
                f"Valid not_asked_reason '{reason}' was rejected."
            )

    def test_not_asked_reason_invalid_rejected(self):
        """not_asked_reason not in the enum → None (mutant: skip enum check → test fails)."""
        ev = _vehicle_reads_evidence()
        ev["not_asked_reason"] = "some_undeclared_reason"
        result = _mk._project_vehicle_reads(ev)
        assert result["notAskedReason"] is None, (
            "Invalid not_asked_reason must be None. "
            "Mutant: pass not_asked_reason without enum check → test fails."
        )

    def test_not_asked_reason_unhashable_is_none_not_an_error(self):
        """A list or dict value is None, never a TypeError (architect, after FB2).

        Mutant: drop the isinstance(str) guard → TypeError (unhashable) → test fails.
        """
        for bad in (["daily_limit"], {"daily_limit": 1}, 3, True):
            ev = _vehicle_reads_evidence()
            ev["not_asked_reason"] = bad
            assert _mk._project_vehicle_reads(ev)["notAskedReason"] is None

    def test_not_asked_reason_absent_gives_none(self):
        """No not_asked_reason key → None."""
        ev = _vehicle_reads_evidence()
        result = _mk._project_vehicle_reads(ev)
        assert "notAskedReason" in result
        assert result["notAskedReason"] is None


# ---------------------------------------------------------------------------
# FC2b (architect, review g2 c2 W-C and suggestions): timestamp, location names, code cap
#
# Mutants (each fails a test here; recorded in the spec's decisions.md):
#   timestamp passed raw / through _code only    -> test_freeze_frame_timestamp_number_or_iso_only
#   ISO check with match, not fullmatch (c3 W2) -> test_freeze_frame_timestamp_number_or_iso_only
#   location-name check dropped                   -> test_location_signal_names_dropped
#   location check as a substring (drops
#     throttlePosition)                           -> test_simulator_signals_all_survive
#   50-code cap removed                           -> test_at_most_50_codes_per_car
# ---------------------------------------------------------------------------

def _ff_projection(freeze_frame: dict) -> dict | None:
    car = _one_car()
    car["codes"][0]["freeze_frame"] = freeze_frame
    ev = _vehicle_reads_evidence()
    ev["cars"] = [car]
    return _mk._project_vehicle_reads(ev)["cars"][0]["codes"][0]["freezeFrame"]


def test_freeze_frame_timestamp_number_or_iso_only():
    ff = _ff_projection({
        "a": {"value": 1, "unit": "rpm", "timestamp": 1731247205000},
        "b": {"value": 1, "unit": "rpm", "timestamp": "2026-11-10T14:00:05Z"},
        "c": {"value": 1, "unit": "rpm", "timestamp": "2026-11-10T14:00:05.123+00:00"},
        "d": {"value": 1, "unit": "rpm", "timestamp": "42.3601, -71.0589"},
        "e": {"value": 1, "unit": "rpm", "timestamp": "driver at 12 Elm St"},
        "f": {"value": 1, "unit": "rpm", "timestamp": {"latitude": 42.36}},
        "g": {"value": 1, "unit": "rpm", "timestamp": "demo-rental-carshare"},
        # An ISO prefix followed by a payload (review g2 c3 W2: pins fullmatch, not match).
        "h": {"value": 1, "unit": "rpm", "timestamp": "2026-11-10T14:00:05Z 42.3601, -71.0589"},
        "i": {"value": 1, "unit": "rpm", "timestamp": "2026-11-10T14:00:05Z driver at 12 Elm St"},
    })
    assert ff["a"]["timestamp"] == 1731247205000
    assert ff["b"]["timestamp"] == "2026-11-10T14:00:05Z"
    assert ff["c"]["timestamp"] == "2026-11-10T14:00:05.123+00:00"
    for k in "defghi":
        assert ff[k]["timestamp"] is None, k


def test_location_signal_names_dropped():
    ff = _ff_projection({
        "vehicleLat": {"value": 42.36}, "vehicleLng": {"value": -71.05},
        "GPS_Longitude": {"value": -71.05}, "gpsLatitude": {"value": 42.36},
        "lon": {"value": 1}, "geoLocation": {"value": 1}, "homeAddress": {"value": 1},
        "coords": {"value": 1}, "engineRpm": {"value": 2800},
    })
    assert set(ff) == {"engineRpm"}


def test_simulator_signals_all_survive():
    """Every signal name the simulator's freeze frames use reaches CS (none is a location)."""
    names = ["coolantTemp", "engineLoad", "engineRpm", "fuelTrim", "throttlePosition",
             "vehicleSpeed"]   # services/simulation/uds_freeze_frame_fixtures.py, 2026-11-10
    ff = _ff_projection({n: {"value": 1.5, "unit": "u", "timestamp": "2026-11-10T14:00:05Z"}
                         for n in names})
    assert sorted(ff) == names


def test_at_most_50_codes_per_car():
    car = _one_car()
    car["codes"] = [{"code": f"P1A{i:02d}", "status": "confirmed", "ecu": "ECU_ENGINE",
                     "freeze_frame": None} for i in range(80)]
    ev = _vehicle_reads_evidence()
    ev["cars"] = [car]
    assert len(_mk._project_vehicle_reads(ev)["cars"][0]["codes"]) == 50


# ---------------------------------------------------------------------------
# Security review g2 c1 W1: joined lowercase names are refused too; the simulator's names pass.
#   Mutants: substring check dropped (back to per-word) -> test_joined_lowercase_names_dropped;
#            allowlist bypass dropped -> test_simulator_signals_all_survive (throttlePosition)
# ---------------------------------------------------------------------------

def test_joined_lowercase_names_dropped():
    names = ["gpslatitude", "latlng", "lonlat", "vehiclelatitude", "driverposition", "myposition",
             "poslat", "gpspos", "posLong", "driverid", "tripid", "homeaddress", "streetname"]
    ff = _ff_projection({n: {"value": 42.3601, "unit": "deg", "timestamp": 1} for n in names})
    assert ff == {}, sorted(ff)


def test_freeze_frame_signal_allowlist_matches_simulator():
    from services.simulation import uds_freeze_frame_fixtures as fx
    # Collect all signal names from both tables (combustion and EV).
    names = set()
    for sigs in fx._SIM_INPUT_ONLY_FREEZE_FRAME_BY_DTC.values():
        names |= set(sigs)
    for sigs in fx._SIM_INPUT_ONLY_EV_FREEZE_FRAME_BY_DTC.values():
        names |= set(sigs)
    # Both the maker's filter set and the vocabulary must equal the union.
    assert _mk._FREEZE_FRAME_SIGNALS == names == fx._ALL_SIGNALS, (
        f"_FREEZE_FRAME_SIGNALS ({sorted(_mk._FREEZE_FRAME_SIGNALS)}) must equal "
        f"union of all table signals ({sorted(names)}) and fx._ALL_SIGNALS ({sorted(fx._ALL_SIGNALS)})"
    )


def test_freeze_frame_signal_allowlist_every_vocabulary_signal_survives_projection():
    """Every signal in _ALL_SIGNALS must pass through _project_vehicle_reads.

    Builds a fake vehicleReads evidence with every vocabulary signal in every
    code's freeze_frame and verifies none is dropped.
    """
    from services.simulation import uds_freeze_frame_fixtures as fx

    units = fx._SIGNAL_UNITS
    # Build a code entry carrying every vocabulary signal
    fake_freeze_frame = {
        name: {'value': 1.0, 'unit': unit, 'timestamp': '2026-11-11T12:00:00Z'}
        for name, unit in units.items()
    }

    car = _one_car()
    car["codes"] = [
        {
            "code": sig,
            "status": "confirmed",
            "ecu": "ECU_ENGINE",
            "freeze_frame": fake_freeze_frame,
        }
        for sig in ("C0035", "U0100")  # one combustion+chassis, one comms code
    ]

    ev = _vehicle_reads_evidence(cars=[car])
    result = _mk._project_vehicle_reads(ev)

    # Every vocabulary signal must be present in at least one projected code entry
    all_projected_signals = set()
    for code_entry in result.get("cars", [])[0].get("codes", []):
        ff = code_entry.get("freezeFrame") or {}
        all_projected_signals |= set(ff.keys())

    for sig_name in fx._ALL_SIGNALS:
        assert sig_name in all_projected_signals, (
            f"Vocabulary signal {sig_name!r} was dropped by _project_vehicle_reads. "
            "Check _FREEZE_FRAME_SIGNALS and _project_freeze_frame logic."
        )
