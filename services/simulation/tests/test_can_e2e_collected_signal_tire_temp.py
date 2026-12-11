# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""End-to-end test: the collected tire-temperature signal reaches CAN correctly.

Spec: .kiro/specs/2026-10-22-vehicle-data-consistency/ F25.7 (review C1 fix,
option a).  Issue: the drive path sets tireTempMaxExp on every tick; the CAN
encoder maps tireTempMaxExp → TireTemperatureMax on frame 0x1B9 (441).
FleetWise decodes signal 211 (Vehicle.Chassis.Tire.TemperatureMax) from that
frame and writes the value under json_field 'tire_temp_max'.

Frame and signal name are derived from the authoritative data sources at import
time — d8_signals.D8_LIVE_CAMPAIGN_SIGNALS (the FQN) and
seed_decoder_and_campaign.CAN_SIGNALS / _SIGNAL_FQN (the CAN row) — so that
any mismatch between D8 and the manifest is caught by the test rather than
masked by a hard-coded constant.

This test ensures:
  E1  generate_telemetry_data emits 'tireTempMaxExp' with a non-zero value.
  E2  CANEncoder.encode produces the frame that carries the D8 FQN.
  E3  Decoding that frame gives the collected-signal name equal to the dict's
      tireTempMaxExp value (non-zero).
  E4  The committed deployment/fwe-config/DecoderManifest.bin encodes signal 211
      at message_id 441, start_bit 32, length 16, factor 0.1, is_signed.

If E3 fails the campaign collects a zero tire temperature (the original C1
defect). If E4 fails the binary manifest diverges from the DBC / catalog
and a re-deploy would ship the wrong layout.

Mutations demonstrated
-----------------------
M17 (D8 back to Vehicle.Tires.MaxTemp):
    D8_LIVE_CAMPAIGN_SIGNALS[-1] → 'Vehicle.Tires.MaxTemp'.
    The derived frame becomes 0x130 / TireTempMax (decoded value always 0).
    → E3 / test_e3_* fail because TireTempMax=0 ≠ tireTempMaxExp (90-130).

M20b (swap _SIGNAL_FQN tire entries):
    'TireTempMax' ↔ 'TireTemperatureMax' FQNs swapped in _SIGNAL_FQN.
    CAN_SIGNALS row for Vehicle.Chassis.Tire.TemperatureMax becomes frame
    0x130 / TireTempMax (always 0).
    → E3 / test_e3_* fail because TireTempMax=0 ≠ tireTempMaxExp.

Binary mutant (signal 211 → message 304 in DecoderManifest.bin):
    → test_manifest_signal_211_layout fails (message_id=304 ≠ 441).

E3-mutant-e2e (remove 'tireTempMaxExp' from the telemetry dict):
    → E1 and E3 fail (key absent / TireTemperatureMax = 0).
"""
from __future__ import annotations

import os
import random
import struct
import sys
import unittest
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.dirname(os.path.dirname(_SIM_DIR))
_SCRIPTS = os.path.join(_REPO_ROOT, "deployment", "scripts")
_LIB = os.path.join(_SCRIPTS, "_lib")

if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

# ── W1 fix (c3): stub boto3 and zstandard BEFORE importing seed_decoder_and_campaign ─
# The seed module runs sts.GetCallerIdentity() with an explicit profile_name on
# import (`:24`, `:28`, `:36`), so without AWS config the import fails collection
# and no `services/simulation/tests` test runs in CI (`drift-guards`, lint.yml).
# The explicit profile_name defeats the fake env credentials above (botocore
# skips the env-var provider when a profile is pinned). Stub the same way as
# `deployment/scripts/tests/test_live_d8_signals._load_seed_module`.
import d8_signals  # noqa: E402
import realtime_telemetry_simulator as rts  # noqa: E402
_mock_boto3 = MagicMock()
_mock_boto3.Session.return_value.client.return_value.get_caller_identity.return_value = {
    "Account": "123456789012"
}
_mock_boto3.Session.return_value.resource.return_value.Table.return_value = MagicMock()
_mock_zstandard = MagicMock()  # avoids subprocess install if the package is missing
_orig_boto3 = sys.modules.get("boto3")
_orig_zstandard = sys.modules.get("zstandard")
sys.modules["boto3"] = _mock_boto3
sys.modules["zstandard"] = _mock_zstandard
try:
    import seed_decoder_and_campaign as _sdc  # noqa: E402
finally:
    # Restore the real modules so the stubs don't leak to any sibling tests.
    if _orig_boto3 is not None:
        sys.modules["boto3"] = _orig_boto3
    else:
        sys.modules.pop("boto3", None)
    if _orig_zstandard is not None:
        sys.modules["zstandard"] = _orig_zstandard
    else:
        sys.modules.pop("zstandard", None)
from can_encoder import CANEncoder  # noqa: E402

# ── Derive the collected tire-temperature frame from authoritative sources ──
#
# D8_LIVE_CAMPAIGN_SIGNALS[-1] is the tire-temperature FQN the D8 campaign
# collects.  We look up its CAN row in CAN_SIGNALS (built from the DBC at
# import time of seed_decoder_and_campaign) to find the frame_id and the
# signal name that the encoder/decoder uses.
#
# If M20b is applied (_SIGNAL_FQN entries swapped), CAN_SIGNALS for the D8
# FQN will point to frame 0x130 / TireTempMax (always 0) → E3 fails.
# If M17 is applied (D8 FQN → Vehicle.Tires.MaxTemp), the same lookup
# resolves to frame 0x130 / TireTempMax → E3 fails.

_D8_TIRE_FQN: str = d8_signals.D8_LIVE_CAMPAIGN_SIGNALS[-1]
# Inverse of _SIGNAL_FQN: FQN → DBC signal name
_INV_FQN: dict[str, str] = {v: k for k, v in _sdc._SIGNAL_FQN.items()}
_COLLECTED_SIGNAL_NAME: str = _INV_FQN[_D8_TIRE_FQN]
# CAN row: (fqn, msg_id, start, length, factor, offset, is_signed, is_big_endian)
_COLLECTED_CAN_ROW: tuple = next(
    r for r in _sdc.CAN_SIGNALS if r[0] == _D8_TIRE_FQN
)
_COLLECTED_FRAME_ID: int = _COLLECTED_CAN_ROW[1]

# Negative probe — the "wrong" frame (signal 71, Vehicle.Tires.MaxTemp on 0x130)
# is always 0 on the drive path; this is the original C1 symptom.
_FRAME_0x130 = 0x130  # 304

# Committed manifest binary path — E4 reads this to verify signal 211 layout.
_MANIFEST_BIN = os.path.join(_REPO_ROOT, "deployment", "fwe-config", "DecoderManifest.bin")


def _parse_can_signals_from_bin(bin_path: str) -> dict[int, dict]:
    """Parse a DecoderManifest.bin and return {signal_id: attrs dict}.

    Uses raw protobuf wire format (no generated code required):
      DecoderManifest { sync_id=1 (str), can_signals=2 repeated CANSignal }
      CANSignal {
        signal_id=1, interface_id=2, message_id=3,
        is_big_endian=4, is_signed=5, start_bit=6,
        offset=7 (double), factor=8 (double), length=9
      }
    """

    def read_varint(buf: bytearray, pos: int) -> tuple[int, int]:
        result, shift = 0, 0
        while True:
            b = buf[pos]; pos += 1
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        return result, pos

    def parse_message(buf: bytearray, start: int, end: int) -> dict[int, object]:
        pos = start
        fields: dict[int, object] = {}
        while pos < end:
            tag, pos = read_varint(buf, pos)
            field_num = tag >> 3
            wire_type = tag & 0x7
            if wire_type == 0:  # VARINT
                val, pos = read_varint(buf, pos)
                fields[field_num] = val
            elif wire_type == 1:  # I64 (double)
                val = struct.unpack_from("<d", buf, pos)[0]; pos += 8
                fields[field_num] = val
            elif wire_type == 2:  # LEN
                length, pos = read_varint(buf, pos)
                raw = bytes(buf[pos: pos + length])
                try:
                    fields[field_num] = raw.decode("utf-8")
                except Exception:
                    fields[field_num] = raw
                pos += length
            elif wire_type == 5:  # I32
                pos += 4
            else:
                break  # unknown wire type, stop parsing sub-message
        return fields

    with open(bin_path, "rb") as f:
        buf = bytearray(f.read())

    signals: dict[int, dict] = {}
    pos = 0
    while pos < len(buf):
        try:
            tag, pos = read_varint(buf, pos)
        except IndexError:
            break
        field_num = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 2:  # LEN
            length, pos = read_varint(buf, pos)
            if field_num == 2:  # can_signals repeated field
                sub = parse_message(buf, pos, pos + length)
                sid = sub.get(1)  # signal_id
                if sid is not None:
                    signals[sid] = {
                        "signal_id": sid,
                        "message_id": sub.get(3, 0),
                        "is_big_endian": bool(sub.get(4, 0)),
                        "is_signed": bool(sub.get(5, 0)),
                        "start_bit": sub.get(6, 0),
                        "offset": sub.get(7, 0.0),
                        "factor": sub.get(8, 1.0),
                        "length": sub.get(9, 0),
                    }
            pos += length
        elif wire_type == 0:
            _, pos = read_varint(buf, pos)
        elif wire_type == 1:
            pos += 8
        elif wire_type == 5:
            pos += 4
        else:
            break  # unknown top-level wire type
    return signals


_EV = {
    "vehicleId": "VEH-E2E-TIRETEMP",
    "vin": "MRDE2ETIRETEMP001",
    "make": "Meridian",
    "model": "Azimuth",
    "mileage": 5000,
    "fuelType": "electric",
    "location": {"latitude": 47.6062, "longitude": -122.3321},
}

_ICE = {
    "vehicleId": "VEH-E2E-TIRETEMP-ICE",
    "vin": "MRDE2ETIRETEMP002",
    "make": "Meridian",
    "model": "Meridian",
    "mileage": 12000,
    "fuelType": "gasoline",
    "location": {"latitude": 47.6062, "longitude": -122.3321},
}


def _make_sim(**attrs):
    """Minimal simulator without subprocesses or AWS calls."""
    with patch("realtime_telemetry_simulator._spawn_uds_responder"):
        s = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    # S4: use 'can' so the test follows the real FleetWise drive path.
    # If generate_telemetry_data ever branches on mode, 'mqtt_direct' would
    # miss any CAN-specific initialisation.
    s.mode = "can"
    s.running = True
    s.vehicle_states = {}
    s.logger = MagicMock()
    s.route_length = 10
    s.city_lat, s.city_lng = 47.6062, -122.3321
    s.current_city = "SEATTLE"
    s.telemetry_interval = 15
    s.iot_rule_name = "test_rule"
    s.skip_mqtt = True
    s.force_tire_blowout = False
    s.force_engine_overheat = False
    s.force_battery_critical = False
    s.force_brake_failure = False
    s.force_oil_pressure_low = False
    s.force_hv_battery_degradation = False
    s.force_safety_event = None
    s.tire_slow_leak = False
    s.tire_pressure_imbalance = False
    s.safety_rate = 1.0
    s.progressive_degradation = False
    s.random_maintenance_rate = 0.0
    s.min_soc = None
    s.start_soc = None
    s.start_odometer = None
    s.trip_miles = None
    s.can_encoder = None
    s.can_writer = None
    s.can_writers = {}
    s.driver_selection_mode = "consistent"
    s.specific_driver_id = None
    s.drivers_loaded = True
    s.real_drivers = [{"driverId": "DRV-E2E-1", "name": "E2E Driver",
                        "safetyScore": 95, "hireDate": "2020-01-01"}]
    for k, v in attrs.items():
        setattr(s, k, v)
    return s


def _vs(**state_attrs):
    """Fresh VehicleState with pre-set driver and route."""
    vs = rts.VehicleState()
    vs.current_driver_id = "DRV-E2E-1"
    vs.trip_started = True
    vs.engine_on = True
    vs.route = [{"lat": 47.6062 + i * 1e-4, "lng": -122.3321} for i in range(15)]
    vs.route_index = 0
    for k, v in state_attrs.items():
        setattr(vs, k, v)
    return vs


def _frames_by_id(enc: CANEncoder, td: dict) -> dict:
    """Encode telemetry dict and return {frame_id: decoded_signals}."""
    raw_frames = enc.encode(td)
    return {
        frame.arbitration_id: enc.decode(frame)
        for frame in raw_frames
    }


class TestTireTempE2E(unittest.TestCase):
    """End-to-end path: generate_telemetry_data → CANEncoder → collected frame.

    All assertions use the derived _COLLECTED_FRAME_ID / _COLLECTED_SIGNAL_NAME
    so a change to either D8_LIVE_CAMPAIGN_SIGNALS or _SIGNAL_FQN immediately
    breaks the test rather than silently passing.
    """

    def setUp(self):
        # Use a fixed seed so tireTempMaxExp is deterministic across runs.
        random.seed(7)
        self.enc = CANEncoder()
        self.sim = _make_sim()
        self.vs = _vs()

    def _telemetry(self, vehicle=None):
        v = vehicle if vehicle is not None else _EV
        return self.sim.generate_telemetry_data(v, self.vs, False)

    # ── E1: generate_telemetry_data emits tireTempMaxExp ────────────────────

    def test_e1_tire_temp_max_exp_in_telemetry(self):
        """generate_telemetry_data must emit 'tireTempMaxExp' with a non-zero value.

        Mutation E3-mutant-e2e: remove 'tireTempMaxExp' from the telemetry dict
        → TireTemperatureMax defaults to 0 in the encoder → E3 fails.
        """
        td = self._telemetry()
        self.assertIn(
            "tireTempMaxExp", td,
            "Key 'tireTempMaxExp' is absent from generate_telemetry_data output.  "
            "The CAN encoder maps tireTempMaxExp → TireTemperatureMax on the "
            "collected frame.",
        )
        val = td["tireTempMaxExp"]
        self.assertGreater(
            val, 0,
            f"tireTempMaxExp={val!r} must be positive (range 90–130 °F).  "
            "A zero value would produce a zero TireTemperatureMax on CAN.",
        )

    # ── E2: CANEncoder.encode produces the collected frame ───────────────────

    def test_e2_collected_frame_produced(self):
        """encode(telemetry) must produce the frame carrying the D8 signal.

        The frame is derived from CAN_SIGNALS for _D8_TIRE_FQN — currently
        0x1B9 (441) / TireTemperatureMax.

        M17 (D8 → Vehicle.Tires.MaxTemp): derived frame becomes 0x130.
        The drive path never sets 'tireTempMax', so frame 0x130 TireTempMax = 0
        → E3 fails (below).

        M20b (_SIGNAL_FQN swap): same — derived frame becomes 0x130.
        """
        td = self._telemetry()
        frames = self.enc.encode(td)
        frame_ids = {f.arbitration_id for f in frames}
        self.assertIn(
            _COLLECTED_FRAME_ID, frame_ids,
            f"Frame {hex(_COLLECTED_FRAME_ID)} ({_COLLECTED_FRAME_ID}) not produced.  "
            f"D8 FQN={_D8_TIRE_FQN!r} → signal={_COLLECTED_SIGNAL_NAME!r} "
            f"→ frame_id={_COLLECTED_FRAME_ID} (from CAN_SIGNALS).  "
            f"Frame IDs produced: {sorted(hex(x) for x in frame_ids)}.",
        )

    # ── E3: decoded signal equals dict's tireTempMaxExp ─────────────────────

    def test_e3_tire_temperature_max_nonzero_and_equals_dict(self):
        """After encode → decode of the collected frame, the collected signal must be
        non-zero and equal to the tireTempMaxExp value from the telemetry dict.

        This is the end-to-end path FleetWise follows:
          simulator → tireTempMaxExp in dict
          → CAN encoder → _COLLECTED_SIGNAL_NAME on _COLLECTED_FRAME_ID
          → FleetWise decoder manifest signal 211 → json_field 'tire_temp_max'

        M17 (D8 → Vehicle.Tires.MaxTemp): derived frame 0x130, TireTempMax = 0.
        The drive path never sets 'tireTempMax' → assertion fails (got=0 ≠ 90-130).

        M20b (_SIGNAL_FQN swap): same — TireTempMax on 0x130 is 0.

        E3-mutant-e2e: remove tireTempMaxExp from the telemetry dict
        → TireTemperatureMax defaults to 0 → assertion fails.
        """
        td = self._telemetry()
        expected_value = td.get("tireTempMaxExp")
        self.assertIsNotNone(expected_value, "tireTempMaxExp absent from telemetry")
        self.assertGreater(expected_value, 0, "tireTempMaxExp must be positive")

        decoded_by_id = _frames_by_id(self.enc, td)

        self.assertIn(
            _COLLECTED_FRAME_ID, decoded_by_id,
            f"Frame {hex(_COLLECTED_FRAME_ID)} not found in encoded frames "
            f"(D8 FQN={_D8_TIRE_FQN!r}, signal={_COLLECTED_SIGNAL_NAME!r}).  "
            f"frame_ids={sorted(hex(x) for x in decoded_by_id)}",
        )
        decoded_frame = decoded_by_id[_COLLECTED_FRAME_ID]
        got = decoded_frame.get(_COLLECTED_SIGNAL_NAME)
        self.assertIsNotNone(
            got,
            f"{_COLLECTED_SIGNAL_NAME!r} absent from decoded frame "
            f"{hex(_COLLECTED_FRAME_ID)}.  decoded={decoded_frame}",
        )
        self.assertGreater(
            got, 0,
            f"{_COLLECTED_SIGNAL_NAME!r}={got!r} is zero — the collected tire "
            f"temperature (signal 211) would always read 0 in FleetWise.  "
            f"Drive dict tireTempMaxExp={expected_value!r} must reach the frame.",
        )
        self.assertAlmostEqual(
            got, expected_value, delta=1.0,
            msg=(
                f"Decoded {_COLLECTED_SIGNAL_NAME!r}={got!r} differs from "
                f"tireTempMaxExp={expected_value!r} by more than 1 unit.  "
                f"The encoder should preserve the dict value on the wire."
            ),
        )

    # ── E3 ICE: same path on a gasoline vehicle ──────────────────────────────

    def test_e3_tire_temperature_max_nonzero_ice_vehicle(self):
        """Same E3 assertion on an ICE (gasoline) vehicle (S4 extension).

        The simulator's tireTempMaxExp is set on every drive tick regardless of
        fuelType; this confirms no fuelType branch suppresses the value.
        """
        random.seed(42)
        sim = _make_sim()
        vs = _vs()
        td = sim.generate_telemetry_data(_ICE, vs, False)
        expected = td.get("tireTempMaxExp")
        self.assertIsNotNone(expected, "tireTempMaxExp absent from ICE telemetry")
        self.assertGreater(expected, 0, f"ICE tireTempMaxExp={expected!r} must be > 0")

        decoded_by_id = _frames_by_id(self.enc, td)
        self.assertIn(_COLLECTED_FRAME_ID, decoded_by_id,
                      f"ICE: frame {hex(_COLLECTED_FRAME_ID)} not produced.")
        got = decoded_by_id[_COLLECTED_FRAME_ID].get(_COLLECTED_SIGNAL_NAME)
        self.assertGreater(
            got, 0,
            f"ICE: {_COLLECTED_SIGNAL_NAME!r}={got!r} is zero; "
            f"expected ≈{expected!r}.",
        )
        self.assertAlmostEqual(got, expected, delta=1.0,
                               msg=f"ICE: decoded {got!r} ≠ dict {expected!r}.")

    # ── E3 parked: tireTempMaxExp present on a parked=True tick (S4) ─────────

    def test_e3_tire_temperature_max_nonzero_parked_tick(self):
        """tireTempMaxExp is set even when ``parked=True`` (S4 extension; W2 fix c3).

        A charge stop calls ``generate_telemetry_data(..., parked=True)``
        (`realtime_telemetry_simulator.py:6583`), which sets ignition off and
        speed 0 but still emits ``tireTempMaxExp``. If MPARK zeros the tire
        temperature on parked ticks the FleetWise campaign would collect 0 at
        every charge stop and the newest value wins on the page (C1 symptom on
        a sub-path).

        W2 fix (c3): previous cycles set ``vs.parked`` as an unused attribute
        and called ``generate_telemetry_data(_EV, vs, False)`` without the
        keyword-only ``parked``. That took the drive path (speed 49, ignition
        on) and MPARK survived every assertion. The call now passes
        ``parked=True`` as the kwarg and the test asserts speed=0 /
        ignitionOn=False so the parked path is proved before the frame check.
        """
        random.seed(13)
        sim = _make_sim()
        vs = _vs()  # fresh state; parked is a per-call kwarg, not vehicle state
        td = sim.generate_telemetry_data(_EV, vs, False, parked=True)

        # Prove this is actually the parked path, not a drive tick.
        self.assertEqual(
            td.get("speed"), 0,
            f"parked: speed={td.get('speed')!r} must be 0; "
            f"generate_telemetry_data was not on the parked path.",
        )
        self.assertFalse(
            td.get("ignitionOn"),
            f"parked: ignitionOn={td.get('ignitionOn')!r} must be False; "
            f"generate_telemetry_data was not on the parked path.",
        )

        expected = td.get("tireTempMaxExp")
        self.assertIsNotNone(expected, "tireTempMaxExp absent from parked telemetry")
        self.assertGreater(expected, 0,
                           f"parked: tireTempMaxExp={expected!r} must be > 0")

        decoded_by_id = _frames_by_id(self.enc, td)
        self.assertIn(_COLLECTED_FRAME_ID, decoded_by_id,
                      f"parked: frame {hex(_COLLECTED_FRAME_ID)} not produced.")
        got = decoded_by_id[_COLLECTED_FRAME_ID].get(_COLLECTED_SIGNAL_NAME)
        self.assertGreater(
            got, 0,
            f"parked: {_COLLECTED_SIGNAL_NAME!r}={got!r} is zero; "
            f"expected ≈{expected!r}.",
        )
        self.assertAlmostEqual(got, expected, delta=1.0,
                               msg=f"parked: decoded {got!r} ≠ dict {expected!r}.")

    # ── Negative probe: 0x130 TireTempMax is always 0 ───────────────────────

    def test_negative_0x130_tire_temp_max_is_zero(self):
        """Frame 0x130 TireTempMax is 0 on every drive tick.

        This probe confirms why the D8 campaign collects signal 211 (0x1B9)
        and not signal 71 (0x130). The drive path never sets 'tireTempMax',
        so the encoder fills 0x130 TireTempMax with the default value 0.

        If this probe ever fails (TireTempMax becomes non-zero on 0x130), the
        choice between signal 71 and 211 should be re-evaluated.
        """
        td = self._telemetry()
        decoded_by_id = _frames_by_id(self.enc, td)

        self.assertIn(
            _FRAME_0x130, decoded_by_id,
            f"Frame 0x130 not found; cannot verify TireTempMax=0.  "
            f"Frame IDs: {sorted(hex(x) for x in decoded_by_id)}",
        )
        decoded_0x130 = decoded_by_id[_FRAME_0x130]
        tire_temp_max_0x130 = decoded_0x130.get("TireTempMax", None)
        self.assertEqual(
            tire_temp_max_0x130, 0,
            f"TireTempMax on 0x130 is {tire_temp_max_0x130!r}; expected 0.  "
            f"If the drive path has been updated to set 'tireTempMax', revisit "
            f"whether signal 71 vs 211 is the correct collection choice.",
        )

    # ── Multi-tick: consistently non-zero across 5 drive ticks ──────────────

    def test_e3_multi_tick_tire_temperature_nonzero(self):
        """Over 5 drive ticks, the collected signal on _COLLECTED_FRAME_ID is
        always non-zero.

        Catches a race where only occasional ticks carry a valid value.
        Each tick: generate fresh telemetry → encode → decode _COLLECTED_FRAME_ID
        → assert signal == tireTempMaxExp and > 0.
        """
        sim = self.sim
        vs = _vs()

        for tick in range(5):
            td = sim.generate_telemetry_data(_EV, vs, False)
            expected = td.get("tireTempMaxExp")
            self.assertIsNotNone(
                expected,
                f"Tick {tick}: tireTempMaxExp absent from telemetry dict.",
            )
            self.assertGreater(
                expected, 0,
                f"Tick {tick}: tireTempMaxExp={expected!r} must be > 0.",
            )

            decoded_by_id = _frames_by_id(self.enc, td)
            self.assertIn(
                _COLLECTED_FRAME_ID, decoded_by_id,
                f"Tick {tick}: frame {hex(_COLLECTED_FRAME_ID)} not produced.",
            )
            got = decoded_by_id[_COLLECTED_FRAME_ID].get(_COLLECTED_SIGNAL_NAME)
            self.assertGreater(
                got, 0,
                f"Tick {tick}: {_COLLECTED_SIGNAL_NAME!r}={got!r} is 0 (or missing); "
                f"expected ≈{expected!r}.",
            )
            self.assertAlmostEqual(
                got, expected, delta=1.0,
                msg=(
                    f"Tick {tick}: {_COLLECTED_SIGNAL_NAME!r}={got!r} ≠ "
                    f"tireTempMaxExp={expected!r}."
                ),
            )

    # ── E4: committed DecoderManifest.bin encodes signal 211 correctly ───────

    def test_manifest_signal_211_layout(self):
        """deployment/fwe-config/DecoderManifest.bin must encode signal 211 at
        message_id 441, start_bit 32, length 16, factor 0.1, is_signed=True.

        This pins the binary that CDK deploys to S3 and FWE reads.
        If generate_decoder_manifest.py regenerates the .bin with a changed DBC
        or a _SIGNAL_FQN swap, the new binary is rejected here before it ships.

        Binary mutant (signal 211 → message 304):
        → message_id=304 ≠ 441 → assertion fails (caught).

        M20b (_SIGNAL_FQN swap, then regenerate):
        → signal 211 would come from DBC TireTempMax (frame 0x130=304, start 40,
          length 8, factor 1.0) → all layout fields differ → assertion fails.
        """
        self.assertTrue(
            os.path.exists(_MANIFEST_BIN),
            f"DecoderManifest.bin not found at {_MANIFEST_BIN}.  "
            f"Commit the regenerated binary per the generate_decoder_manifest.py "
            f"regen + commit workflow.",
        )
        signals = _parse_can_signals_from_bin(_MANIFEST_BIN)
        self.assertIn(
            211, signals,
            f"Signal 211 not found in DecoderManifest.bin.  "
            f"Total signals parsed: {len(signals)}.  "
            f"Re-run: DRY_RUN=1 python3 deployment/scripts/generate_decoder_manifest.py",
        )
        s = signals[211]
        self.assertEqual(
            s["message_id"], 441,
            f"Signal 211 message_id={s['message_id']}; expected 441 (0x1B9).  "
            f"The DBC TireTemperatureMax is on BO_ 441 MAINTENANCE_1.  "
            f"A mismatch means FleetWise reads a different frame than the simulator "
            f"writes.",
        )
        self.assertEqual(
            s["start_bit"], 32,
            f"Signal 211 start_bit={s['start_bit']}; expected 32 (DBC: 32|16@1-).",
        )
        self.assertEqual(
            s["length"], 16,
            f"Signal 211 length={s['length']}; expected 16 (DBC: 32|16@1-).",
        )
        self.assertAlmostEqual(
            s["factor"], 0.1, places=6,
            msg=f"Signal 211 factor={s['factor']}; expected 0.1 (DBC: (0.1,0)).",
        )
        self.assertTrue(
            s["is_signed"],
            f"Signal 211 is_signed={s['is_signed']}; expected True (DBC: @1-).",
        )


if __name__ == "__main__":
    unittest.main()
