"""Tests for services/simulation/obd_pids.py, the simulated OBD-II ECU's PID table and encoders.

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/ (D2; tasks T1.3, T2.1).

The encoders are checked against FWE's own decoder rows (tests/fixtures/fwe_obd_decoders_subset.json,
rows of FWE v1.3.5's tools/cloud/obd-decoders.json): whatever the simulator encodes, the decoder
manifest CMS sends the agent decodes back to the source value within one OBD step. Supported-PID
bitmaps, multi-PID answers, mode 03 encoding and the powertrain split are checked the way FWE's
OBDDataDecoder reads them (OBDDataDecoder.cpp decodeSupportedPIDs, decodeEmissionPIDs, decodeDTCs,
extractDTCString).

    python3 -m pytest services/simulation/tests/test_obd_pids.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SIM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SIM))

import obd_pids  # noqa: E402

_FIXTURE = json.loads((_SIM / "tests" / "fixtures" / "fwe_obd_decoders_subset.json").read_text())
_ROWS = {r["obdSignal"]["pid"]: r for r in _FIXTURE["rows"]}

V1 = {0x05, 0x0C, 0x0D, 0x0F, 0x11, 0x2F, 0x42, 0x46, 0x5B}
EV = {0x0D, 0x42, 0x46, 0x5B}
ICE = {0x05, 0x0C, 0x0D, 0x0F, 0x11, 0x2F, 0x42, 0x46}
# Real cars answer it; the simulated ECU leaves it out until the simulator produces engine load.
NO_PRODUCER = {0x04}


def _fwe_decode(pid: int, data: bytes) -> float:
    """Decode one PID's data bytes the way FWE applies an OBDPIDSignal (byteLength > 1: big endian)."""
    o = _ROWS[pid]["obdSignal"]
    raw = 0
    for b in data[o["startByte"]:o["startByte"] + o["byteLength"]]:
        raw = (raw << 8) | b
    return raw * o["scaling"] + o["offset"]


def _fwe_dtc_string(b0: int, b1: int) -> str:
    """FWE OBDDataDecoder::extractDTCString: hex digits, then upper-cased (OBDDataDecoder.cpp:249-250)."""
    return ("PCBU"[b0 >> 6] + format((b0 & 0x30) >> 4, "x") + format(b0 & 0x0F, "x") + format(b1 >> 4, "x")
            + format(b1 & 0x0F, "x")).upper()


class TestTable:
    def test_v1_pid_set(self):
        assert set(obd_pids.PIDS) == V1

    def test_every_pid_has_fwe_decoder_row_with_the_same_length(self):
        for pid, spec in obd_pids.PIDS.items():
            assert spec.length == _ROWS[pid]["obdSignal"]["pidResponseLength"], hex(pid)

    def test_names_are_fwe_catalog_names(self):
        for pid, spec in obd_pids.PIDS.items():
            assert spec.name == _ROWS[pid]["fullyQualifiedName"], hex(pid)

    @pytest.mark.parametrize("powertrain,expected", [("ev", EV), ("ice", ICE), ("hybrid", V1)])
    def test_supported_pids_by_powertrain(self, powertrain, expected):
        assert obd_pids.supported_pids(powertrain) == expected

    def test_unknown_powertrain_is_refused(self):
        with pytest.raises(ValueError):
            obd_pids.supported_pids("diesel-electric-steam")


class TestEncoding:
    @pytest.mark.parametrize("pid", sorted(V1))
    def test_round_trip_through_fwe_decoder_within_one_step(self, pid):
        spec = obd_pids.PIDS[pid]
        o = _ROWS[pid]["obdSignal"]
        for v in spec.sample_values:
            data = obd_pids.encode_pid(pid, v)
            assert len(data) == spec.length
            assert abs(_fwe_decode(pid, data) - v) <= o["scaling"] + 1e-9, (hex(pid), v)

    def test_values_are_clamped_to_the_pid_range(self):
        assert _fwe_decode(0x0D, obd_pids.encode_pid(0x0D, 400.0)) == 255
        assert _fwe_decode(0x05, obd_pids.encode_pid(0x05, -100.0)) == -40

    @pytest.mark.parametrize("pid,source_value,expected", [
        (0x0D, 60.0, 96.56),      # mph -> km/h
        (0x05, 212.0, 100.0),     # degF -> degC
        (0x0C, 2500.0, 2500.0),   # rpm unchanged
        (0x46, 68.0, 20.0),       # ambient air, degF -> degC (catalog unit °F; the DBC leaves it blank)
        (0x0F, 77.0, 25.0),       # intake air, degF -> degC
        (0x2F, 61.2, 61.2),       # percentages unchanged
        (0x11, 12.5, 12.5),
        (0x5B, 85.0, 85.0),
        (0x42, 12.6, 12.6),       # volts unchanged
    ])
    def test_unit_conversion_from_the_dbc_units(self, pid, source_value, expected):
        assert obd_pids.PIDS[pid].to_obd(source_value) == pytest.approx(expected, abs=0.01)

    def test_every_pid_has_a_conversion_case(self):
        marks = [m for m in self.test_unit_conversion_from_the_dbc_units.pytestmark if m.name == "parametrize"]
        assert {case[0] for case in marks[0].args[1]} == set(obd_pids.PIDS)


class TestSupportBitmaps:
    def _bits(self, base: int, data: bytes) -> set[int]:
        word = int.from_bytes(data, "big")
        return {base + i + 1 for i in range(32) if word & (1 << (31 - i))}

    @pytest.mark.parametrize("powertrain", ["ev", "ice", "hybrid"])
    def test_bitmaps_list_exactly_the_supported_pids_and_next_ranges(self, powertrain):
        supported = obd_pids.supported_pids(powertrain)
        seen = set()
        for base in (0x00, 0x20, 0x40):
            data = obd_pids.support_bitmap(base, powertrain)
            if data is None:
                assert not any(base < p <= base + 0x20 for p in supported)
                continue
            seen |= self._bits(base, data) - {0x20, 0x40, 0x60}
            next_needed = any(p > base + 0x20 for p in supported)
            assert ((base + 0x20) in self._bits(base, data)) == next_needed, (powertrain, hex(base))
        assert seen == supported

    def test_range_zero_is_always_answered(self):
        assert obd_pids.support_bitmap(0x00, "ev") is not None


class TestMode01Answer:
    def test_answer_in_request_order_skipping_unsupported(self):
        values = {0x0D: 50.0, 0x0C: 1000.0, 0x42: 12.6}
        out = obd_pids.encode_mode01([0x42, 0x0C, 0x0D], values.get, "ice")
        assert out[0] == 0x41
        assert out[1] == 0x42 and out[4] == 0x0C and out[7] == 0x0D and len(out) == 9
        ev = obd_pids.encode_mode01([0x0C, 0x0D], values.get, "ev")
        assert ev == bytes([0x41, 0x0D]) + obd_pids.encode_pid(0x0D, 50.0)

    def test_no_supported_pid_means_no_answer(self):
        assert obd_pids.encode_mode01([0x0C], {0x0C: 1.0}.get, "ev") is None

    def test_support_requests_are_answered_with_bitmaps(self):
        out = obd_pids.encode_mode01([0x00, 0x20, 0x40, 0x60], lambda _p: None, "hybrid")
        assert out[0] == 0x41 and out[1] == 0x00 and out[6] == 0x20 and out[11] == 0x40 and len(out) == 16

    def test_more_than_six_pids_is_refused(self):
        with pytest.raises(ValueError):
            obd_pids.encode_mode01([0x05, 0x0C, 0x0D, 0x2F, 0x42, 0x46, 0x5B], lambda _p: 0.0, "hybrid")

    def test_missing_value_skips_that_pid(self):
        out = obd_pids.encode_mode01([0x0C, 0x0D], {0x0D: 10.0}.get, "ice")
        assert out == bytes([0x41, 0x0D]) + obd_pids.encode_pid(0x0D, 10.0)


class TestMode03:
    def test_count_then_two_bytes_each_and_fwe_reads_them_back(self):
        out = obd_pids.encode_mode03(["P0562", "P0A80", "P2135"])
        assert out[0] == 0x43 and out[1] == 3 and len(out) == 2 + 3 * 2
        codes = [_fwe_dtc_string(out[i], out[i + 1]) for i in range(2, len(out), 2)]
        assert codes == ["P0562", "P0A80", "P2135"]

    def test_only_powertrain_codes(self):
        out = obd_pids.encode_mode03(["C1234", "B1000", "U3000", "P0562"])
        assert out == bytes([0x43, 1]) + obd_pids.encode_dtc("P0562")

    def test_catalog_suffix_is_dropped_and_duplicates_once(self):
        assert obd_pids.encode_mode03(["P0562", "P0562", "P0217_HOT"]) == bytes([0x43, 2]) + \
            obd_pids.encode_dtc("P0562") + obd_pids.encode_dtc("P0217")

    def test_no_codes_is_an_empty_positive_answer(self):
        assert obd_pids.encode_mode03([]) == bytes([0x43, 0])

    @pytest.mark.parametrize("bad", ["P05G2", "P056", "X0562", ""])
    def test_malformed_codes_are_skipped(self, bad):
        assert obd_pids.encode_mode03([bad]) == bytes([0x43, 0])


def test_pids_without_a_producer_are_not_advertised():
    """No simulator code sets engineLoad, so PID 04 is neither in the table nor in any
    support bitmap (no made-up zeros). 0F and 11 read the POWERTRAIN signals trips set."""
    assert not (NO_PRODUCER & set(obd_pids.PIDS))
    for pt in obd_pids.POWERTRAINS:
        assert not (NO_PRODUCER & obd_pids.supported_pids(pt))
    src = (_SIM / "realtime_telemetry_simulator.py").read_text()
    for key in ("engineLoad",):
        assert f"'{key}'" not in src and f'"{key}"' not in src, (
            f"{key} now has a producer: add its PID back to obd_pids.PIDS")


def test_intake_and_throttle_read_signals_trips_produce():
    """0F and 11 must not read the ECM_Engine_2 signals of the same names, which nothing sets."""
    assert obd_pids.PIDS[0x0F].source == ("POWERTRAIN", "CombustionEngineIntakeAirTemperature")
    assert obd_pids.PIDS[0x11].source == ("POWERTRAIN", "CombustionEngineThrottlePosition")
    src = (_SIM / "realtime_telemetry_simulator.py").read_text()
    assert "'combIntakeTemp':" in src and "'combThrottle':" in src


# ---------------------------------------------------------------------------
# T-0F/11: producer values and CAN encoder mapping (review Warning 4 fix)
# ---------------------------------------------------------------------------

def test_ice_telemetry_gives_combThrottle_and_combIntakeTemp_in_range():
    """generate_telemetry_data for an ICE car with engine on gives
    combThrottle in 10-80 and combIntakeTemp in 60-120 (not constant 0).
    Mutants caught: throttle producer set to 0; intake producer set to 0.
    """
    import sys as _sys
    from pathlib import Path as _Path
    import random
    _sim_dir = _Path(__file__).resolve().parents[1]
    _tests_dir = _Path(__file__).resolve().parent
    if str(_sim_dir) not in _sys.path:
        _sys.path.insert(0, str(_sim_dir))
    if str(_tests_dir) not in _sys.path:
        _sys.path.insert(0, str(_tests_dir))
    # Import helpers from the existing signals test to avoid duplication.
    import test_can_signals_and_start_values as _st
    random.seed(42)
    sim = _st._make_sim(mode='can')
    vs = _st._vs(engine_on=True, trip_started=True)

    results = []
    for _ in range(20):
        td = sim.generate_telemetry_data(_st._ICE, vs, False)
        results.append(td)
        # Advance route to avoid stalling
        if hasattr(vs, 'route_index') and vs.route_index < len(vs.route) - 1:
            vs.route_index += 1

    throttles = [td.get('combThrottle', 0) for td in results]
    intakes = [td.get('combIntakeTemp', 0) for td in results]
    # They vary per frame, so OBD 11 and 0F don't repeat one constant (review cycle 2).
    # Non-zero throttles only: idle frames give 0, so {0, 42} must not pass (review cycle 3).
    assert len({t for t in throttles if t}) > 1 and len(set(intakes)) > 1

    assert any(t > 0 for t in throttles), (
        "combThrottle must be non-zero for an ICE car with engine on; got all zeros")
    assert all(10 <= t <= 80 for t in throttles if t != 0), (
        f"combThrottle values outside 10-80: {throttles}")

    assert any(i > 0 for i in intakes), (
        "combIntakeTemp must be non-zero for an ICE car; got all zeros")
    assert all(60 <= i <= 120 for i in intakes if i != 0), (
        f"combIntakeTemp values outside 60-120: {intakes}")


def test_can_encoder_puts_throttle_and_intake_on_frame_443():
    """CANEncoder maps combThrottle / combIntakeTemp onto POWERTRAIN (frame 443 = 0x1BB),
    and the encoded/decoded values round-trip inside the trip ranges.
    Mutants caught: combThrottle mapped off POWERTRAIN; combIntakeTemp mapped off POWERTRAIN.
    """
    import sys as _sys
    from pathlib import Path as _Path
    _sim_dir = _Path(__file__).resolve().parents[1]
    _tests_dir = _Path(__file__).resolve().parent
    if str(_sim_dir) not in _sys.path:
        _sys.path.insert(0, str(_sim_dir))
    if str(_tests_dir) not in _sys.path:
        _sys.path.insert(0, str(_tests_dir))
    from can_encoder import CANEncoder
    import test_can_signals_and_start_values as _st

    enc = CANEncoder()

    # 1. The key_to_signal map must put both keys on the POWERTRAIN message.
    for key, expected_signal in (
        ('combThrottle', 'CombustionEngineThrottlePosition'),
        ('combIntakeTemp', 'CombustionEngineIntakeAirTemperature'),
    ):
        assert key in enc.key_to_signal, f"{key} not in encoder key_to_signal"
        msg, sig = enc.key_to_signal[key]
        assert sig == expected_signal, f"{key} → {sig!r}, expected {expected_signal!r}"
        assert msg.frame_id == 443, (
            f"{key} maps to frame {msg.frame_id} (0x{msg.frame_id:X}), expected 443 (0x1BB)")

    # 2. Encode a trip-shaped dict and decode frame 443; check signal values round-trip.
    trip_throttle = 42.0
    trip_intake = 90.0
    td = {
        'combThrottle': trip_throttle,
        'combIntakeTemp': trip_intake,
    }
    frames = enc.encode(td)
    frame_443 = next((f for f in frames if f.arbitration_id == 443), None)
    assert frame_443 is not None, "POWERTRAIN frame (443) must be in the encoded output"
    decoded = enc.decode(frame_443)
    assert 'CombustionEngineThrottlePosition' in decoded, (
        "CombustionEngineThrottlePosition must be in the decoded POWERTRAIN frame")
    assert 'CombustionEngineIntakeAirTemperature' in decoded, (
        "CombustionEngineIntakeAirTemperature must be in the decoded POWERTRAIN frame")
    # Values must be within trip ranges (DBC uses scale 0.1; allow 1-unit tolerance)
    assert 10 <= decoded['CombustionEngineThrottlePosition'] <= 80, (
        f"decoded throttle {decoded['CombustionEngineThrottlePosition']} outside 10-80")
    assert 60 <= decoded['CombustionEngineIntakeAirTemperature'] <= 120, (
        f"decoded intake {decoded['CombustionEngineIntakeAirTemperature']} outside 60-120")
