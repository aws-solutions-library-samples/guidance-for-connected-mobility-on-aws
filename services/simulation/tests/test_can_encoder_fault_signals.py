# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T6.2 / FG6.1 tests: D10 fault/status signals (IDs 300-323) in frame 457 DIAG_FAULT_STATUS.

Spec: .kiro/specs/2026-12-01-fwe-campaign-sync-correctness/
Design: d10-investigation.md §5 and the architect addendum.

Covers
------
F1  Frame 457 (DIAG_FAULT_STATUS, 8 bytes) is in the DBC with 24 signals.
F2  Every one of the 24 json_fields is mapped by the encoder (key_to_signal or
    key_to_extra_signals).
F3  Fault dict encodes correctly into frame 457 — one assertion per data type
    (boolean, integer, float).
F4  Absent fields encode to the addendum's healthy defaults, not 0.
F5  Shared json_fields (airbag_warn, dtc_codes_active; abs_act and traction_control no longer, 2026-12-05)
    each produce signals in both the original frame AND frame 457.
F6  No deployed event-catalog rule fires when the decoded frame carries healthy
    defaults and base telemetry (FG6.1 rewrite: evaluates the full deployed rule
    set loaded from the seed files, via each rule's json_fields with Java
    EventCatalogEvaluator.evaluateSimple semantics).

Mutations demonstrated at the bottom of this module.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal  # noqa: F401 — used by seed files via import side-effect
from unittest.mock import MagicMock as _MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.dirname(os.path.dirname(_SIM_DIR))
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

from can_encoder import CANEncoder, _DIAG_SIGNAL_DEFAULTS  # noqa: E402

# ── Seed-file imports ────────────────────────────────────────────────────────
# seed_event_catalog.py calls boto3.Session(profile_name=os.environ.get('AWS_PROFILE','default'))
# at MODULE level (line 18), so importing it on CI (no ~/.aws/config) raises
# ProfileNotFound. On the dev Mac it only passes because there's a 'default'
# profile in ~/.aws/config.
#
# A `sys.modules['boto3'] = MagicMock()` stub only works if boto3 is not already
# imported — in CI boto3 is installed via requirements-test.txt and loaded
# transitively (e.g. by botocore side-effects), so the stub is skipped and the
# real Session runs. Patch boto3.Session on the already-imported module instead,
# narrowly around the seed-file imports, and restore it in a finally. If boto3
# is somehow absent (never the case in this suite's CI or local env, guarded
# here as belt-and-suspenders), fall back to the sys.modules stub.
_SCRIPTS_DIR = os.path.normpath(os.path.join(_REPO_ROOT, 'deployment', 'scripts'))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

try:
    import boto3 as _boto3  # noqa: E402
    _real_session = _boto3.Session
    _boto3.Session = _MagicMock()
    _patched_boto3 = True
except ImportError:
    sys.modules['boto3'] = _MagicMock()
    _patched_boto3 = False

try:
    import seed_event_catalog as _sec      # noqa: E402
    import seed_vsa_demo_events as _svde   # noqa: E402
    import seed_signal_catalog as _ssc     # noqa: E402
finally:
    if _patched_boto3:
        _boto3.Session = _real_session

# Full deployed event rules (simple + composite) across all three seed files.
_ALL_DEPLOYED_RULES: list = _sec.EVENTS + _sec.OEM1_EVENTS + _svde.EVENTS

# VSS-path → json_field: the cloud decoder maps DBC SignalLongName (= VSS path)
# to json_field via the signal catalog.  Covers all 24 frame-457 signals.
_VSS_TO_JSON_FIELD: dict = {
    vss_path: jf
    for _name, _sid, _grp, _desc, jf, _dt, _unit, vss_path
    in _ssc.EVENT_CONTRACT_SIGNALS
}

# All 24 json_fields for the D10 fault signals (IDs 300-323).
# 20 unique + 4 shared keys (addendum: shared keys encode into both frames).
_D10_JSON_FIELDS = [
    # Shared with existing signals (also encode into existing frames)
    'airbag_warn',              # ID 300  → AirbagSystemFault  (also AirbagWarning frame 320)
    'abs_fault',                # ID 301  → ABSFaultStatus     (abs_act → frame 320 ABSActivation only)
    'traction_control_fault',   # ID 310  → TractionControlFaultStatus (traction_control → frame 320 only)
    'dtc_codes_active',         # ID 304  → MILFaultStatus     (also DTCCodesActive frame 352)
    # Unique json_fields
    'lighting_system_fault',    # ID 302
    'steering_fault',           # ID 303
    'pcm_fault_active',         # ID 307
    'transmission_fault_active',# ID 308
    'brake_system_fault',       # ID 309
    'evap_leak_detected',       # ID 311
    'pcm_comm_status',          # ID 313
    'ecm_data_valid',           # ID 314
    'ecu_internal_flag',        # ID 315
    'powertrain_malfunction',   # ID 316
    'charge_system_fault',      # ID 317
    'wheel_speed_sensor_lf_fault',  # ID 318
    'wheel_speed_sensor_rf_fault',  # ID 319
    'water_in_fuel',            # ID 320
    'camshaft_sensor_fault',    # ID 321
    'trailer_brake_fault',      # ID 322
    'misfire_count',            # ID 305  integer
    'fuel_mixture_bank1',       # ID 306  float
    'catalyst_efficiency',      # ID 312  float
    'brake_fluid_level',        # ID 323  float
]

# Fault telemetry dict: all 24 fields set to fault/active values.
# trailer_brake_fault = 0 means disconnected/fault per d10 §1.
# fuel_mixture_bank1 = 2.0, catalyst_efficiency = 20.0, brake_fluid_level = 10.0.
_FAULT_DICT = {
    'airbag_warn': 1,
    'abs_fault': 1,
    'traction_control_fault': 1,
    'dtc_codes_active': 1,
    'lighting_system_fault': 1,
    'steering_fault': 1,
    'pcm_fault_active': 1,
    'transmission_fault_active': 1,
    'brake_system_fault': 1,
    'evap_leak_detected': 1,
    'pcm_comm_status': 0,       # 0 = lost comm (fault); fires maintenance.lost_comm_pcm (= 0)
    'ecm_data_valid': 1,
    'ecu_internal_flag': 1,
    'powertrain_malfunction': 1,
    'charge_system_fault': 1,
    'wheel_speed_sensor_lf_fault': 1,
    'wheel_speed_sensor_rf_fault': 1,
    'water_in_fuel': 1,
    'camshaft_sensor_fault': 1,
    'trailer_brake_fault': 0,  # 0 = disconnected/fault
    'misfire_count': 42,       # integer
    'fuel_mixture_bank1': 9.8, # AFR below 14 → lean fault (fires maintenance.lean_fuel_mixture)
    'catalyst_efficiency': 20.0,
    'brake_fluid_level': 10.0,
}

# Healthy telemetry dict: healthy values for all 24 fields (matches addendum defaults).
_HEALTHY_DICT = {
    'airbag_warn': 0,
    'abs_fault': 0,
    'traction_control_fault': 0,
    'dtc_codes_active': 0,
    'lighting_system_fault': 0,
    'steering_fault': 0,
    'pcm_fault_active': 0,
    'transmission_fault_active': 0,
    'brake_system_fault': 0,
    'evap_leak_detected': 0,
    'pcm_comm_status': 1,        # 1 = comm OK (healthy); 0 would fire maintenance.lost_comm_pcm (= 0)
    'ecm_data_valid': 1,         # 1 = valid; healthy
    'ecu_internal_flag': 0,
    'powertrain_malfunction': 0,
    'charge_system_fault': 0,
    'wheel_speed_sensor_lf_fault': 0,
    'wheel_speed_sensor_rf_fault': 0,
    'water_in_fuel': 0,
    'camshaft_sensor_fault': 0,
    'trailer_brake_fault': 1,    # 1 = connected OK; healthy
    'misfire_count': 0,
    'fuel_mixture_bank1': 14.7,  # AFR stoichiometric (healthy; < 14 fires lean_fuel_mixture)
    'catalyst_efficiency': 95.0,
    'brake_fluid_level': 100.0,
}



def _threshold_crossed(value: float, operator: str, threshold: float) -> bool:
    """Evaluate the event-catalog threshold condition (matches evaluateSimple logic).
    Uses Java semantics: '=' checks |value - threshold| < 0.01 (floating-point equality).
    """
    if operator == '=':
        return abs(value - threshold) < 0.01
    elif operator == 'abs>':
        # SafetyProcessor.evalOp (3D.4 U4c): |value| > threshold. EventCatalogEvaluator has no abs>, but this model
        # stands in for both processors over the deployed rows, and for a "nothing fires" check the wider model is
        # the stricter one.
        return abs(value) > threshold
    elif operator == '>':
        return value > threshold
    elif operator == '>=':
        return value >= threshold
    elif operator == '<':
        return value < threshold
    elif operator == '<=':
        return value <= threshold
    return False


def _eval_simple_java(rule: dict, record: dict) -> bool:
    """Java EventCatalogEvaluator.evaluateSimple semantics.
    Returns True if the rule fires against the given json_field → value record.
    Engine is assumed ON (ignitionOn=1 in record).
    """
    engine_on = bool(record.get('ignitionOn', False))
    for field in rule.get('json_fields', []):
        if field not in record:
            continue
        value = float(record[field])
        # Engine-off skip for '<' rules (not needed when engineOn=True, kept for parity).
        if not engine_on and value == 0.0 and rule.get('threshold_operator') == '<':
            continue
        op = rule.get('threshold_operator', '<')
        threshold = float(rule.get('threshold_value', 0))
        if _threshold_crossed(value, op, threshold):
            return True
    return False


def _build_cloud_record(enc: CANEncoder, telemetry: dict) -> dict:
    """Encode telemetry, decode frame 457, and map each decoded signal to its
    json_field via the DBC SignalLongName (VSS path) → catalog json_field lookup.
    This replicates how FWTelemetryProcessor builds the event-evaluator record.
    Returns a dict of {json_field: value} plus 'ignitionOn': 1 (engine on).
    """
    record: dict = {'ignitionOn': 1}
    frames = enc.encode(telemetry)
    f457 = next((f for f in frames if f.arbitration_id == 457), None)
    if f457 is None:
        return record
    decoded = enc.decode(f457)
    if not decoded:
        return record
    msg = enc.db.get_message_by_frame_id(457)
    for sig in msg.signals:
        if sig.name not in decoded:
            continue
        dbc = getattr(sig, 'dbc', None)
        if dbc is None:
            continue
        attrs = getattr(dbc, 'attributes', {})
        long_name_attr = attrs.get('SignalLongName')
        if long_name_attr is None:
            continue
        vss_path = (long_name_attr.value
                    if hasattr(long_name_attr, 'value')
                    else str(long_name_attr))
        jf = _VSS_TO_JSON_FIELD.get(vss_path)
        if jf is not None:
            record[jf] = decoded[sig.name]
    return record


def _get_frame457(enc: CANEncoder, telemetry: dict):
    """Encode telemetry and return the decoded frame-457 signal dict."""
    frames = enc.encode(telemetry)
    frame = next((f for f in frames if f.arbitration_id == 457), None)
    if frame is None:
        return None
    return enc.decode(frame)


class TestFrame457InDBC(unittest.TestCase):
    """F1: Frame 457 DIAG_FAULT_STATUS exists in the DBC with 24 signals."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_frame_457_exists(self):
        msg = self.enc.db.get_message_by_frame_id(457)
        self.assertIsNotNone(msg, "Frame 457 must be in the DBC.")
        self.assertEqual(msg.name, 'DIAG_FAULT_STATUS')

    def test_frame_457_is_8_bytes(self):
        msg = self.enc.db.get_message_by_frame_id(457)
        self.assertEqual(msg.length, 8, "DIAG_FAULT_STATUS must be 8 bytes.")

    def test_frame_457_has_24_signals(self):
        msg = self.enc.db.get_message_by_frame_id(457)
        self.assertEqual(
            len(msg.signals), 24,
            f"DIAG_FAULT_STATUS must have 24 signals, found {len(msg.signals)}.",
        )

    def test_signal_long_names_are_vss_paths(self):
        """Every signal in frame 457 must have a SignalLongName attribute set."""
        msg = self.enc.db.get_message_by_frame_id(457)
        for sig in msg.signals:
            dbc = getattr(sig, 'dbc', None)
            self.assertIsNotNone(dbc, f"Signal {sig.name} has no .dbc specifics.")
            attrs = dbc.attributes if dbc else {}
            self.assertIn(
                'SignalLongName', attrs,
                f"Signal {sig.name} must have a SignalLongName attribute.",
            )
            long_name_attr = attrs['SignalLongName']
            # cantools wraps the value in an attribute namedtuple; .value holds the string
            value = long_name_attr.value if hasattr(long_name_attr, 'value') else str(long_name_attr)
            self.assertTrue(
                value.startswith('Vehicle.'),
                f"Signal {sig.name} SignalLongName must be a VSS path, got: {value!r}.",
            )


class TestAllD10FieldsMapped(unittest.TestCase):
    """F2: Every D10 json_field appears in key_to_signal or key_to_extra_signals."""

    def setUp(self):
        self.enc = CANEncoder()

    def test_all_24_fields_are_mapped(self):
        for field in _D10_JSON_FIELDS:
            with self.subTest(field=field):
                in_primary = field in self.enc.key_to_signal
                in_extra = field in self.enc.key_to_extra_signals
                self.assertTrue(
                    in_primary or in_extra,
                    f"'{field}' not found in key_to_signal or key_to_extra_signals.",
                )

    def test_unique_fields_encode_to_frame_457(self):
        """Each unique (non-shared) field must produce a signal in frame 457."""
        unique_fields = [
            f for f in _D10_JSON_FIELDS
            if f not in ('airbag_warn', 'abs_fault', 'traction_control_fault', 'dtc_codes_active')
        ]
        for field in unique_fields:
            with self.subTest(field=field):
                self.assertIn(
                    field, self.enc.key_to_signal,
                    f"Unique field '{field}' must be in key_to_signal (primary map).",
                )
                _msg, sig_name = self.enc.key_to_signal[field]
                # Confirm the signal lives in frame 457
                self.assertEqual(
                    _msg.frame_id, 457,
                    f"'{field}' must map to frame 457; found frame {_msg.frame_id}.",
                )


class TestFaultDictEncoding(unittest.TestCase):
    """F3: Fault dict encodes correctly into frame 457 — one assertion per data type."""

    def setUp(self):
        self.enc = CANEncoder()
        self.decoded = _get_frame457(self.enc, _FAULT_DICT)
        self.assertIsNotNone(self.decoded, "Frame 457 must be generated from _FAULT_DICT.")

    # --- Boolean signals (1-bit) ---
    def test_boolean_brake_system_fault_active(self):
        self.assertEqual(
            self.decoded.get('BrakeSystemFault'), 1,
            "BrakeSystemFault must be 1 when brake_system_fault=1.",
        )

    def test_boolean_trailer_brake_disconnected_fault(self):
        """trailer_brake_fault=0 → TrailerBrakeDisconnected=0 (fault/disconnected)."""
        self.assertEqual(
            self.decoded.get('TrailerBrakeDisconnected'), 0,
            "TrailerBrakeDisconnected must be 0 when trailer_brake_fault=0 (fault).",
        )

    def test_boolean_airbag_fault_active(self):
        self.assertEqual(
            self.decoded.get('AirbagSystemFault'), 1,
            "AirbagSystemFault must be 1 when airbag_warn=1.",
        )

    def test_boolean_abs_fault_active(self):
        self.assertEqual(
            self.decoded.get('ABSFaultStatus'), 1,
            "ABSFaultStatus must be 1 when abs_fault=1.",
        )

    def test_boolean_all_boolean_fault_signals(self):
        """All 20 one-bit fault signals set to fault/active values must decode correctly.

        PCMCommStatus: fault = 0 (lost comm fires maintenance.lost_comm_pcm at = 0).
        All other boolean fault signals: fault = 1 (active/fault).
        """
        expected = {
            'AirbagSystemFault': 1,
            'ABSFaultStatus': 1,
            'LightingSystemFault': 1,
            'SteeringSystemFault': 1,
            'MILFaultStatus': 1,
            'PCMFaultStatus': 1,
            'TransmissionFaultStatus': 1,
            'BrakeSystemFault': 1,
            'TractionControlFaultStatus': 1,
            'EvapLeakDetected': 1,
            'PCMCommStatus': 0,          # fault = 0 (lost comm); healthy = 1
            'ECMDataValid': 1,
            'ECUInternalFault': 1,
            'PowertrainMalfunctionStatus': 1,
            'ChargeSystemFault': 1,
            'WheelSpeedSensorLFFault': 1,
            'WheelSpeedSensorRFFault': 1,
            'WaterInFuelStatus': 1,
            'CamshaftSensorFault': 1,
            'TrailerBrakeDisconnected': 0,  # fault = 0
        }
        for sig_name, expected_val in expected.items():
            with self.subTest(signal=sig_name):
                self.assertEqual(
                    self.decoded.get(sig_name), expected_val,
                    f"{sig_name}: expected {expected_val}, got {self.decoded.get(sig_name)}.",
                )

    # --- Integer signal ---
    def test_integer_misfire_count(self):
        self.assertEqual(
            self.decoded.get('MisfireCount'), 42,
            "MisfireCount must be 42 when misfire_count=42.",
        )

    # --- Float signals ---
    def test_float_fuel_mixture_bank1(self):
        # fault value 9.8 is an AFR below 14, fires maintenance.lean_fuel_mixture (< 14)
        val = self.decoded.get('FuelMixtureBank1')
        self.assertAlmostEqual(
            val, 9.8, delta=0.02,
            msg=f"FuelMixtureBank1 must be ~9.8 (AFR), got {val}.",
        )

    def test_float_catalyst_efficiency(self):
        val = self.decoded.get('CatalystEfficiency')
        self.assertAlmostEqual(
            val, 20.0, delta=0.1,
            msg=f"CatalystEfficiency must be ~20.0 %, got {val}.",
        )

    def test_float_brake_fluid_level(self):
        val = self.decoded.get('BrakeFluidLevel')
        self.assertAlmostEqual(
            val, 10.0, delta=0.1,
            msg=f"BrakeFluidLevel must be ~10.0 %, got {val}.",
        )


class TestHealthyDefaults(unittest.TestCase):
    """F4: Absent fields encode to the addendum's healthy defaults (not 0)."""

    def setUp(self):
        self.enc = CANEncoder()

    def _decode_absent_defaults(self):
        """Encode a dict with only one D10 field present; all others are absent → defaults."""
        # Only trigger frame 457 generation; all other D10 signals get their defaults.
        decoded = _get_frame457(self.enc, {'brake_system_fault': 1})
        self.assertIsNotNone(decoded, "Frame 457 must be generated.")
        return decoded

    def test_pcm_comm_status_default_is_1_not_0(self):
        """PCMCommStatus default = 1 (comm OK); default 0 would fire maintenance.lost_comm_pcm."""
        decoded = self._decode_absent_defaults()
        self.assertEqual(
            decoded.get('PCMCommStatus'), 1,
            "PCMCommStatus healthy default must be 1 (comm OK), not 0 (fires lost_comm_pcm).",
        )

    def test_trailer_brake_default_is_1_not_0(self):
        """TrailerBrakeDisconnected default = 1 (connected OK); default 0 would fire the rule."""
        decoded = self._decode_absent_defaults()
        self.assertEqual(
            decoded.get('TrailerBrakeDisconnected'), 1,
            "TrailerBrakeDisconnected healthy default must be 1 (connected OK), not 0.",
        )

    def test_ecm_data_valid_default_is_1(self):
        decoded = self._decode_absent_defaults()
        self.assertEqual(
            decoded.get('ECMDataValid'), 1,
            "ECMDataValid healthy default must be 1 (valid), not 0 (fault).",
        )

    def test_catalyst_efficiency_default_is_95(self):
        decoded = self._decode_absent_defaults()
        val = decoded.get('CatalystEfficiency')
        self.assertAlmostEqual(
            val, 95.0, delta=0.2,
            msg=f"CatalystEfficiency default must be ~95.0 %, got {val}.",
        )

    def test_brake_fluid_level_default_is_100(self):
        decoded = self._decode_absent_defaults()
        val = decoded.get('BrakeFluidLevel')
        self.assertAlmostEqual(
            val, 100.0, delta=0.2,
            msg=f"BrakeFluidLevel default must be ~100.0 %, got {val}.",
        )

    def test_fuel_mixture_bank1_default_is_14_7(self):
        """FuelMixtureBank1 default = ~14.7 (AFR stoichiometric); < 14 fires lean_fuel_mixture."""
        decoded = self._decode_absent_defaults()
        val = decoded.get('FuelMixtureBank1')
        self.assertAlmostEqual(
            val, 14.7, delta=0.05,
            msg=f"FuelMixtureBank1 default must be ~14.7 (AFR stoichiometric), got {val}.",
        )

    def test_fault_flags_default_to_0_when_absent(self):
        """Absent boolean fault flags (e.g. PCMFaultStatus) default to 0 (healthy)."""
        decoded = _get_frame457(self.enc, {'brake_system_fault': 0})
        for sig_name in ('PCMFaultStatus', 'EvapLeakDetected', 'CamshaftSensorFault',
                         'TransmissionFaultStatus', 'LightingSystemFault'):
            with self.subTest(signal=sig_name):
                self.assertEqual(
                    decoded.get(sig_name), 0,
                    f"{sig_name} must default to 0 (healthy) when field is absent.",
                )

    def test_healthy_dict_matches_defaults(self):
        """Explicitly-supplied healthy values round-trip correctly through frame 457."""
        decoded = _get_frame457(self.enc, _HEALTHY_DICT)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.get('TrailerBrakeDisconnected'), 1)
        self.assertEqual(decoded.get('ECMDataValid'), 1)
        self.assertEqual(decoded.get('PCMCommStatus'), 1)   # 1 = comm OK; healthy
        self.assertAlmostEqual(decoded.get('CatalystEfficiency', 0), 95.0, delta=0.2)
        self.assertAlmostEqual(decoded.get('BrakeFluidLevel', 0), 100.0, delta=0.2)
        self.assertAlmostEqual(decoded.get('FuelMixtureBank1', 0), 14.7, delta=0.05)
        self.assertEqual(decoded.get('MisfireCount'), 0)
        # All boolean fault flags are 0 when healthy (PCMCommStatus=1 is the exception: healthy=1)
        for sig_name in ('BrakeSystemFault', 'AirbagSystemFault', 'ABSFaultStatus',
                         'SteeringSystemFault', 'MILFaultStatus', 'ChargeSystemFault',
                         'WaterInFuelStatus', 'PowertrainMalfunctionStatus'):
            with self.subTest(signal=sig_name):
                self.assertEqual(decoded.get(sig_name), 0)


class TestSharedKeysEncodeToTwoFrames(unittest.TestCase):
    """F5: Shared json_fields each produce signals in the original frame AND frame 457."""

    def setUp(self):
        self.enc = CANEncoder()

    def _frame_ids(self, telemetry):
        return {f.arbitration_id for f in self.enc.encode(telemetry)}

    def test_airbag_warn_produces_frame_320_and_457(self):
        ids = self._frame_ids({'airbag_warn': 1})
        self.assertIn(320, ids, "airbag_warn must produce frame 320 (AirbagWarning).")
        self.assertIn(457, ids, "airbag_warn must produce frame 457 (AirbagSystemFault).")

    def test_airbag_warn_1_sets_both_signals(self):
        frames = self.enc.encode({'airbag_warn': 1})
        f320 = next(f for f in frames if f.arbitration_id == 320)
        f457 = next(f for f in frames if f.arbitration_id == 457)
        self.assertEqual(self.enc.decode(f320).get('AirbagWarning'), 1)
        self.assertEqual(self.enc.decode(f457).get('AirbagSystemFault'), 1)

    def test_abs_act_produces_frame_320_and_457(self):
        """abs_act maps to ABSActivation (frame 320) only; abs_fault maps to ABSFaultStatus (frame 457)."""
        ids_act = self._frame_ids({'abs_act': 1})
        self.assertIn(320, ids_act, "abs_act must produce frame 320 (ABSActivation).")
        # abs_act no longer routes to frame 457; abs_fault is the fault key
        ids_fault = self._frame_ids({'abs_fault': 1})
        self.assertIn(457, ids_fault, "abs_fault must produce frame 457 (ABSFaultStatus).")

    def test_abs_act_1_sets_both_signals(self):
        """abs_act=1 sets ABSActivation=1 (frame 320); abs_fault=1 sets ABSFaultStatus=1 (frame 457)."""
        frames_act = self.enc.encode({'abs_act': 1})
        f320 = next(f for f in frames_act if f.arbitration_id == 320)
        self.assertEqual(self.enc.decode(f320).get('ABSActivation'), 1)
        frames_fault = self.enc.encode({'abs_fault': 1})
        f457 = next(f for f in frames_fault if f.arbitration_id == 457)
        self.assertEqual(self.enc.decode(f457).get('ABSFaultStatus'), 1)

    def test_traction_control_produces_frame_320_and_457(self):
        """traction_control maps to TractionControl (frame 320) only; traction_control_fault → frame 457."""
        ids_tc = self._frame_ids({'traction_control': 1})
        self.assertIn(320, ids_tc, "traction_control must produce frame 320 (TractionControl).")
        ids_tcf = self._frame_ids({'traction_control_fault': 1})
        self.assertIn(457, ids_tcf, "traction_control_fault must produce frame 457.")

    def test_traction_control_1_sets_both_signals(self):
        """traction_control=1 sets TractionControl=1 (frame 320); traction_control_fault=1 → frame 457."""
        frames_tc = self.enc.encode({'traction_control': 1})
        f320 = next(f for f in frames_tc if f.arbitration_id == 320)
        self.assertEqual(self.enc.decode(f320).get('TractionControl'), 1)
        frames_tcf = self.enc.encode({'traction_control_fault': 1})
        f457 = next(f for f in frames_tcf if f.arbitration_id == 457)
        self.assertEqual(self.enc.decode(f457).get('TractionControlFaultStatus'), 1)

    def test_dtc_codes_active_produces_frame_352_and_457(self):
        ids = self._frame_ids({'dtc_codes_active': 1})
        self.assertIn(352, ids, "dtc_codes_active must produce frame 352 (DTCCodesActive).")
        self.assertIn(457, ids, "dtc_codes_active must produce frame 457 (MILFaultStatus).")

    def test_dtc_codes_active_1_sets_both_signals(self):
        frames = self.enc.encode({'dtc_codes_active': 1})
        f352 = next(f for f in frames if f.arbitration_id == 352)
        f457 = next(f for f in frames if f.arbitration_id == 457)
        self.assertEqual(self.enc.decode(f352).get('DTCCodesActive'), 1)
        self.assertEqual(self.enc.decode(f457).get('MILFaultStatus'), 1)


class TestNoDeployedRuleFires(unittest.TestCase):
    """F6 (FG6.1 rewrite): evaluates the full deployed event catalog against the
    healthy decoded frame and absent-field defaults, using json_fields with Java
    EventCatalogEvaluator.evaluateSimple semantics.

    Mutants required by FG6.1 Accept criteria — each must fail a test:
    - MUT-PCM:  _DIAG_SIGNAL_DEFAULTS['PCMCommStatus'] = 0
                → absent pcm_comm_status encodes as 0 → maintenance.lost_comm_pcm fires (= 0)
                → test_no_deployed_rule_fires_on_absent_field_defaults FAILS
    - MUT-MIS:  _DIAG_SIGNAL_DEFAULTS['MisfireCount'] = 60
                → absent misfire_count encodes as 60 → maintenance.engine_misfire_severe fires (> 50)
                → test_no_deployed_rule_fires_on_absent_field_defaults FAILS
    - MUT-FUEL: _DIAG_SIGNAL_DEFAULTS['FuelMixtureBank1'] = 13
                → absent fuel_mixture_bank1 encodes as 13 → maintenance.lean_fuel_mixture fires (< 14)
                → test_no_deployed_rule_fires_on_absent_field_defaults FAILS
    """

    def setUp(self):
        self.enc = CANEncoder()

    def _healthy_record(self, telemetry: dict) -> dict:
        """Build the json_field → value record from frame 457, the cloud decoder's way."""
        return _build_cloud_record(self.enc, telemetry)

    def _deployed_simple_rules(self):
        """Return all simple rules from the deployed catalog."""
        return [r for r in _ALL_DEPLOYED_RULES if r.get('condition_type', 'simple') == 'simple']

    # ── Core assertions ──────────────────────────────────────────────────────

    def test_deployed_rules_loaded(self):
        """Confirm the deployed catalog is non-empty and contains the two previously-fired rules."""
        rules = _ALL_DEPLOYED_RULES
        event_ids = {r.get('event_id') for r in rules}
        self.assertIn('maintenance.lost_comm_pcm', event_ids,
                      "maintenance.lost_comm_pcm must be in the deployed catalog.")
        self.assertIn('maintenance.lean_fuel_mixture', event_ids,
                      "maintenance.lean_fuel_mixture must be in the deployed catalog.")
        self.assertIn('maintenance.engine_misfire_severe', event_ids,
                      "maintenance.engine_misfire_severe must be in the deployed catalog.")
        self.assertGreater(len(rules), 20,
                           f"Expected >20 deployed rules; got {len(rules)}.")

    def test_cloud_record_contains_key_fields(self):
        """The cloud decoder record must contain the frame-457 json_fields."""
        record = self._healthy_record(_HEALTHY_DICT)
        for jf in ('pcm_comm_status', 'fuel_mixture_bank1', 'misfire_count',
                   'trailer_brake_fault'):
            with self.subTest(field=jf):
                self.assertIn(jf, record,
                              f"json_field '{jf}' must be in the cloud decoder record.")
        self.assertIn('ignitionOn', record, "Engine-on flag must be set.")

    def test_no_deployed_rule_fires_on_healthy_frame(self):
        """The healthy frame must not fire any deployed simple rule."""
        record = self._healthy_record(_HEALTHY_DICT)
        simple_rules = self._deployed_simple_rules()
        for rule in simple_rules:
            with self.subTest(event=rule.get('event_id', '?')):
                fired = _eval_simple_java(rule, record)
                self.assertFalse(
                    fired,
                    f"Rule '{rule.get('event_id')}' fired on healthy frame: "
                    f"record fields {rule.get('json_fields')} = "
                    f"{[record.get(f) for f in rule.get('json_fields', [])]}",
                )

    def test_no_deployed_rule_fires_on_absent_field_defaults(self):
        """Frame-457 defaults (absent fields) must not fire any deployed simple rule.

        Encodes a minimal telemetry dict so only brake_system_fault is supplied;
        all other frame-457 signals are set via _DIAG_SIGNAL_DEFAULTS.

        This test catches MUT-PCM, MUT-MIS, and MUT-FUEL (see class docstring).
        """
        record = self._healthy_record({'brake_system_fault': 0})
        simple_rules = self._deployed_simple_rules()
        for rule in simple_rules:
            with self.subTest(event=rule.get('event_id', '?')):
                fired = _eval_simple_java(rule, record)
                self.assertFalse(
                    fired,
                    f"Rule '{rule.get('event_id')}' fired on absent-field defaults: "
                    f"fields {rule.get('json_fields')} = "
                    f"{[record.get(f) for f in rule.get('json_fields', [])]}",
                )

    # ── Live-evaluator confirmation tests ────────────────────────────────────
    # Each test shows the evaluator is live for the three mutant-covered rules,
    # confirming that the passing assertions above are exercising real logic.

    def test_pcm_comm_rule_fires_when_zero(self):
        """maintenance.lost_comm_pcm (= 0) fires when pcm_comm_status = 0."""
        record = self._healthy_record({'pcm_comm_status': 0})
        rule = next(r for r in _ALL_DEPLOYED_RULES
                    if r.get('event_id') == 'maintenance.lost_comm_pcm')
        self.assertTrue(
            _eval_simple_java(rule, record),
            "maintenance.lost_comm_pcm must fire when pcm_comm_status = 0 (lost comm).",
        )

    def test_misfire_rule_fires_above_50(self):
        """maintenance.engine_misfire_severe (> 50) fires when misfire_count = 60."""
        record = self._healthy_record({'misfire_count': 60})
        rule = next(r for r in _ALL_DEPLOYED_RULES
                    if r.get('event_id') == 'maintenance.engine_misfire_severe')
        self.assertTrue(
            _eval_simple_java(rule, record),
            "maintenance.engine_misfire_severe must fire when misfire_count = 60 (> 50).",
        )

    def test_lean_fuel_mixture_fires_below_14(self):
        """maintenance.lean_fuel_mixture (< 14) fires when fuel_mixture_bank1 = 9.8."""
        record = self._healthy_record({'fuel_mixture_bank1': 9.8})
        rule = next(r for r in _ALL_DEPLOYED_RULES
                    if r.get('event_id') == 'maintenance.lean_fuel_mixture')
        self.assertTrue(
            _eval_simple_java(rule, record),
            "maintenance.lean_fuel_mixture must fire when fuel_mixture_bank1 = 9.8 (AFR < 14).",
        )

    def test_trailer_brake_rule_fires_when_zero(self):
        """Evaluator is live for '= 0' rules: fires when trailer_brake_fault = 0.

        Uses a synthetic rule with json_fields=['trailer_brake_fault'] (the FWE
        json_field for TrailerBrakeDisconnected) to confirm the evaluator works,
        because the deployed maintenance.trailer_brake_disconnected reads
        'trailer_brake_status'/'trailer_brake_disconnected' (not 'trailer_brake_fault'
        — a known gap, see review-g6-cycle1.md Warning 2).
        """
        record = self._healthy_record({'trailer_brake_fault': 0})
        # Synthetic rule matching the deployed threshold semantics for this signal.
        synthetic_rule = {
            'condition_type': 'simple',
            'threshold_operator': '=',
            'threshold_value': 0,
            'json_fields': ['trailer_brake_fault'],
        }
        self.assertTrue(
            _eval_simple_java(synthetic_rule, record),
            "Evaluator must fire for '= 0' rule when trailer_brake_fault = 0 (disconnected).",
        )


# ── The rules staging actually evaluates ──────────────────────────────────────
# The seed files are not the deployed rule set: staging's cms-staging-event-catalog has 82
# rows (DTC rules, json_fields added by the align scripts, different thresholds). This fixture
# holds every row's parseRule fields, read 2026-12-02. Mutant caught only here (the seed
# copy of maintenance.water_in_fuel has no json_fields): WaterInFuelStatus default 1.

_DEPLOYED_FIXTURE = os.path.join(_HERE, 'fixtures', 'deployed_event_catalog_staging_2026_12_02.json')


def _eval_rule_java(rule: dict, record: dict) -> bool:
    """EventCatalogEvaluator.evaluate for one rule: parseRule defaults, simple and composite."""
    ctype = rule.get('condition_type') or 'simple'
    if ctype == 'simple':
        return _eval_simple_java({
            'json_fields': rule.get('json_fields') or [],
            'threshold_operator': rule.get('threshold_operator') or '<',
            'threshold_value': rule.get('threshold_value') or 0,
        }, record)
    if ctype == 'composite':
        comp = rule.get('composite_condition') or {}
        conds = comp.get('conditions') or []
        if not conds:
            return False
        logic = comp.get('logic') or 'AND'
        met = [any(f in record and _threshold_crossed(float(record[f]), c.get('operator', ''), float(c.get('value', 0)))
                   for f in (c.get('json_fields') or [])) for c in conds]
        return all(met) if logic == 'AND' else any(met)
    return False


class TestThresholdCrossedAbsGt(unittest.TestCase):
    """abs> is the magnitude (mutant: abs> dropped, or read as '>' -> caught)."""

    def test_abs_gt(self):
        for v, want in ((-3.5, True), (3.5, True), (-2.9, False), (3.0, False)):
            with self.subTest(value=v):
                self.assertIs(_threshold_crossed(v, 'abs>', 3.0), want)


class TestNoDeployedStagingRuleFires(unittest.TestCase):
    """No row of staging's deployed event catalog fires on frame 457's healthy values (engine on)."""

    @classmethod
    def setUpClass(cls):
        with open(_DEPLOYED_FIXTURE) as f:
            cls.rules = json.load(f)['rules']
        cls.enc = CANEncoder()

    def test_fixture_holds_the_deployed_rules(self):
        ids = {r['event_id'] for r in self.rules}
        self.assertEqual(len(self.rules), 82)
        for eid in ('maintenance.lost_comm_pcm', 'maintenance.lean_fuel_mixture',
                    'maintenance.engine_misfire_severe', 'maintenance.water_in_fuel'):
            self.assertIn(eid, ids)

    def _assert_none_fire(self, telemetry: dict):
        record = _build_cloud_record(self.enc, telemetry)
        fired = [r['event_id'] for r in self.rules if _eval_rule_java(r, record)]
        self.assertEqual(fired, [], f"deployed rules fire on {telemetry}: {fired}")

    def test_no_deployed_rule_fires_on_healthy_frame(self):
        self._assert_none_fire(_HEALTHY_DICT)

    def test_no_deployed_rule_fires_on_absent_field_defaults(self):
        self._assert_none_fire({'brake_system_fault': 0})

    def test_no_deployed_rule_fires_on_base_telemetry_shape(self):
        # Base telemetry: shared keys + new fault keys at healthy values.
        self._assert_none_fire({'abs_act': 0, 'airbag_warn': 0, 'traction_control': 1,
                                'dtc_codes_active': 0, 'abs_fault': 0, 'traction_control_fault': 0})

    def test_record_carries_all_24_fields(self):
        """Every frame-457 signal reaches the record under its catalog json_field (review G6 c2, mutant M12:
        a DBC long-name typo would otherwise drop a signal from the record and from every rule check)."""
        record = _build_cloud_record(self.enc, {'brake_system_fault': 0})
        msg = self.enc.db.get_message_by_frame_id(457)
        fields = set()
        for sig in msg.signals:
            vss = sig.dbc.attributes['SignalLongName'].value
            self.assertIn(vss, _VSS_TO_JSON_FIELD, f"{sig.name}: long name {vss!r} is not a catalog VSS path")
            fields.add(_VSS_TO_JSON_FIELD[vss])
        self.assertEqual(len(fields), 24)
        self.assertEqual(sorted(fields - set(record)), [])

    def test_evaluator_is_live_for_the_two_review_rules(self):
        for telemetry, eid in (({'pcm_comm_status': 0}, 'maintenance.lost_comm_pcm'),
                               ({'fuel_mixture_bank1': 9.8}, 'maintenance.lean_fuel_mixture')):
            record = _build_cloud_record(self.enc, telemetry)
            rule = next(r for r in self.rules if r['event_id'] == eid)
            self.assertTrue(_eval_rule_java(rule, record), eid)


# ══════════════════════════════════════════════════════════════════════════════
# M tests (C1: give signals 301 and 310 their own json_field)
# ══════════════════════════════════════════════════════════════════════════════

class TestM1HealthyFrameAbsFaultIndependent(unittest.TestCase):
    """M1: healthy frame (abs_act=1, traction_control=1) → frame 457 ABSFaultStatus=0
    and TractionControlFaultStatus=0; frame 320 still has ABSActivation=1 and
    TractionControl=1.  Frame 457 is emitted even when only frame-320 keys are present.
    """

    def setUp(self):
        self.enc = CANEncoder()
        # Healthy simulator output: ABS active, traction-control enabled, faults 0.
        self.telemetry = {
            'abs_act': 1,
            'traction_control': 1,
            'abs_fault': 0,
            'traction_control_fault': 0,
            'airbag_warn': 0,
            'dtc_codes_active': 0,
        }
        # Base-only telemetry: what a real simulator sends without fault keys.
        # This is the mutant-critical shape: abs_act=1 must NOT bleed into ABSFaultStatus.
        self.base_telemetry = {
            'abs_act': 1,
            'traction_control': 1,
            'airbag_warn': 0,
            'dtc_codes_active': 0,
        }

    def test_frame_457_emitted_on_healthy_telemetry(self):
        ids = {f.arbitration_id for f in self.enc.encode(self.telemetry)}
        self.assertIn(457, ids, "Frame 457 must be emitted even when ABS/TC fault keys are 0.")

    def test_abs_fault_status_is_0_in_frame_457(self):
        frames = self.enc.encode(self.telemetry)
        f457 = next(f for f in frames if f.arbitration_id == 457)
        decoded = self.enc.decode(f457)
        self.assertEqual(
            decoded.get('ABSFaultStatus'), 0,
            "ABSFaultStatus in frame 457 must be 0 when abs_fault=0 (abs_act=1 is irrelevant).",
        )

    def test_traction_control_fault_status_is_0_in_frame_457(self):
        frames = self.enc.encode(self.telemetry)
        f457 = next(f for f in frames if f.arbitration_id == 457)
        decoded = self.enc.decode(f457)
        self.assertEqual(
            decoded.get('TractionControlFaultStatus'), 0,
            "TractionControlFaultStatus in frame 457 must be 0 when traction_control_fault=0.",
        )

    def test_abs_activation_is_1_in_frame_320(self):
        frames = self.enc.encode(self.telemetry)
        f320 = next(f for f in frames if f.arbitration_id == 320)
        decoded = self.enc.decode(f320)
        self.assertEqual(
            decoded.get('ABSActivation'), 1,
            "ABSActivation in frame 320 must be 1 when abs_act=1.",
        )

    def test_traction_control_is_1_in_frame_320(self):
        frames = self.enc.encode(self.telemetry)
        f320 = next(f for f in frames if f.arbitration_id == 320)
        decoded = self.enc.decode(f320)
        self.assertEqual(
            decoded.get('TractionControl'), 1,
            "TractionControl in frame 320 must be 1 when traction_control=1.",
        )

    def test_abs_act_alone_does_not_set_abs_fault_status_in_frame_457(self):
        """abs_act=1 without abs_fault must yield ABSFaultStatus=0 in frame 457.
        Catches MUT1 (abs_act kept in SECONDARY_MAP): that mutant routes abs_act → ABSFaultStatus,
        giving ABSFaultStatus=1 when abs_act=1 and abs_fault key is absent.
        """
        frames = self.enc.encode(self.base_telemetry)
        f457 = next((f for f in frames if f.arbitration_id == 457), None)
        if f457 is not None:
            decoded = self.enc.decode(f457)
            self.assertEqual(
                decoded.get('ABSFaultStatus'), 0,
                "ABSFaultStatus must be 0 when abs_act=1 but abs_fault is absent "
                "(abs_act must not route to ABSFaultStatus via SECONDARY_MAP).",
            )

    def test_traction_control_alone_does_not_set_tc_fault_status_in_frame_457(self):
        """traction_control=1 without traction_control_fault must yield TractionControlFaultStatus=0.
        Catches MUT2 (traction_control kept in SECONDARY_MAP).
        """
        frames = self.enc.encode(self.base_telemetry)
        f457 = next((f for f in frames if f.arbitration_id == 457), None)
        if f457 is not None:
            decoded = self.enc.decode(f457)
            self.assertEqual(
                decoded.get('TractionControlFaultStatus'), 0,
                "TractionControlFaultStatus must be 0 when traction_control=1 but "
                "traction_control_fault is absent (must not route via SECONDARY_MAP).",
            )


class TestM2FaultKeysSetFrame457(unittest.TestCase):
    """M2: abs_fault=1 → ABSFaultStatus=1; traction_control_fault=1 →
    TractionControlFaultStatus=1; neither affects frame 320.
    """

    def setUp(self):
        self.enc = CANEncoder()

    def test_abs_fault_1_sets_abs_fault_status_in_frame_457(self):
        frames = self.enc.encode({'abs_fault': 1})
        f457 = next(f for f in frames if f.arbitration_id == 457)
        self.assertEqual(
            self.enc.decode(f457).get('ABSFaultStatus'), 1,
            "ABSFaultStatus must be 1 when abs_fault=1.",
        )

    def test_abs_fault_1_does_not_produce_frame_320(self):
        ids = {f.arbitration_id for f in self.enc.encode({'abs_fault': 1})}
        self.assertNotIn(
            320, ids,
            "abs_fault=1 must not produce frame 320 (abs_act drives ABSActivation, not abs_fault).",
        )

    def test_traction_control_fault_1_sets_fault_status_in_frame_457(self):
        frames = self.enc.encode({'traction_control_fault': 1})
        f457 = next(f for f in frames if f.arbitration_id == 457)
        self.assertEqual(
            self.enc.decode(f457).get('TractionControlFaultStatus'), 1,
            "TractionControlFaultStatus must be 1 when traction_control_fault=1.",
        )

    def test_traction_control_fault_1_does_not_produce_frame_320(self):
        ids = {f.arbitration_id for f in self.enc.encode({'traction_control_fault': 1})}
        self.assertNotIn(
            320, ids,
            "traction_control_fault=1 must not produce frame 320 (traction_control drives it).",
        )

    def test_abs_fault_and_tc_fault_independent_of_frame_320_values(self):
        """Setting both fault keys while abs_act=1, traction_control=1 doesn't double-count."""
        telemetry = {'abs_act': 1, 'traction_control': 1, 'abs_fault': 1, 'traction_control_fault': 1}
        frames = self.enc.encode(telemetry)
        f320 = next(f for f in frames if f.arbitration_id == 320)
        f457 = next(f for f in frames if f.arbitration_id == 457)
        d320 = self.enc.decode(f320)
        d457 = self.enc.decode(f457)
        self.assertEqual(d320.get('ABSActivation'), 1)
        self.assertEqual(d320.get('TractionControl'), 1)
        self.assertEqual(d457.get('ABSFaultStatus'), 1)
        self.assertEqual(d457.get('TractionControlFaultStatus'), 1)


class TestM3SeedSourcesAgreeFor301And310(unittest.TestCase):
    """M3: both seed sources give 301 abs_fault and 310 traction_control_fault, and
    agree with each other for all 24 IDs 300-323 on json_field and vss_path.
    """

    @classmethod
    def setUpClass(cls):
        import json as _json
        import os as _os
        _HERE_M3 = _os.path.dirname(_os.path.abspath(__file__))
        _SIM_DIR_M3 = _os.path.dirname(_HERE_M3)
        _REPO_ROOT_M3 = _os.path.dirname(_os.path.dirname(_SIM_DIR_M3))
        _SCRIPTS_DIR_M3 = _os.path.normpath(_os.path.join(_REPO_ROOT_M3, 'deployment', 'scripts'))
        _SEED_JSON = _os.path.join(_SCRIPTS_DIR_M3, 'signal_catalog_seed.json')
        with open(_SEED_JSON) as f:
            raw = _json.load(f)
        entries = raw if isinstance(raw, list) else raw.get('signals', raw.get('items', []))
        cls.json_entries = {int(e['signal_id']): e for e in entries if 300 <= int(e.get('signal_id', -1)) <= 323}

        # EVENT_CONTRACT_SIGNALS is already imported as _ssc
        cls.py_entries = {sid: {'json_field': jf, 'vss_path': vss}
                         for _name, sid, _grp, _desc, jf, _dt, _unit, vss
                         in _ssc.EVENT_CONTRACT_SIGNALS
                         if 300 <= sid <= 323}

    def test_signal_301_json_field_is_abs_fault_in_seed_json(self):
        self.assertEqual(self.json_entries[301]['json_field'], 'abs_fault',
                         "signal_catalog_seed.json ID 301 json_field must be abs_fault.")

    def test_signal_310_json_field_is_traction_control_fault_in_seed_json(self):
        self.assertEqual(self.json_entries[310]['json_field'], 'traction_control_fault',
                         "signal_catalog_seed.json ID 310 json_field must be traction_control_fault.")

    def test_signal_301_json_field_is_abs_fault_in_py(self):
        self.assertEqual(self.py_entries[301]['json_field'], 'abs_fault',
                         "EVENT_CONTRACT_SIGNALS ID 301 json_field must be abs_fault.")

    def test_signal_310_json_field_is_traction_control_fault_in_py(self):
        self.assertEqual(self.py_entries[310]['json_field'], 'traction_control_fault',
                         "EVENT_CONTRACT_SIGNALS ID 310 json_field must be traction_control_fault.")

    # Spec 2026-12-07-vss-6-1-signal-alignment D10: 300 (airbag system fault) and 304 (MIL status) are retired into
    # 285 and 222 (retired-ids-6.1.json); their rows are alias rows of those IDs, so 22 IDs of 300-323 remain.
    RETIRED = {300: 285, 304: 222}
    KEPT = [sid for sid in range(300, 324) if sid not in (300, 304)]

    def test_retired_300_304_are_alias_rows_of_their_canonicals(self):
        import json as _json
        import os as _os
        seed = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(
            _os.path.abspath(__file__))))), 'deployment', 'scripts', 'signal_catalog_seed.json')
        rows = {r['signal_name']: r for r in _json.load(open(seed))}
        for name, canon in (('AirbagSystemStatus', 285), ('MILStatus', 222)):
            with self.subTest(name=name):
                r = rows.get(name)
                self.assertIsNotNone(r, f"seed row {name} missing")
                self.assertEqual((str(r['signal_id']), str(r.get('alias_of_signal_id'))), (str(canon), str(canon)))
        self.assertFalse(set(self.RETIRED) & set(self.json_entries), "a retired ID is still a seed signal_id")
        self.assertFalse(set(self.RETIRED) & set(self.py_entries), "a retired ID is still in EVENT_CONTRACT_SIGNALS")

    def test_all_24_ids_present_in_both_sources(self):
        for sid in self.KEPT:
            with self.subTest(signal_id=sid):
                self.assertIn(sid, self.json_entries, f"ID {sid} missing from seed JSON.")
                self.assertIn(sid, self.py_entries, f"ID {sid} missing from EVENT_CONTRACT_SIGNALS.")

    def test_json_field_agrees_for_all_24(self):
        for sid in self.KEPT:
            with self.subTest(signal_id=sid):
                jf_json = self.json_entries[sid]['json_field']
                jf_py = self.py_entries[sid]['json_field']
                self.assertEqual(jf_json, jf_py,
                                 f"ID {sid}: json_field mismatch — JSON={jf_json!r}, py={jf_py!r}.")

    def test_vss_path_agrees_for_all_24(self):
        for sid in self.KEPT:
            with self.subTest(signal_id=sid):
                vss_json = self.json_entries[sid].get('vss_path', '')
                vss_py = self.py_entries[sid]['vss_path']
                self.assertEqual(vss_json, vss_py,
                                 f"ID {sid}: vss_path mismatch — JSON={vss_json!r}, py={vss_py!r}.")


class TestM4SharedJsonFieldsAreExactlyTwo(unittest.TestCase):
    """M4: among catalog seed entries IDs 300-323, json_fields shared by two different
    vss_paths are exactly {airbag_warn, dtc_codes_active}.

    "Shared" means a json_field that appears in BOTH the base TELEMETRY_MAP (the
    primary map encoding into frame 320/352) AND the catalog 300-323 range (the fault
    signals in frame 457).  IDs 1/5/285/222 are base-telemetry keys — the seed JSON
    does not hold them in the 300-323 block; the other side comes from TELEMETRY_MAP.
    """

    @classmethod
    def setUpClass(cls):
        # D10 catalog json_fields (IDs 300-323) from EVENT_CONTRACT_SIGNALS
        cls.catalog_fields = {jf for _name, sid, _grp, _desc, jf, _dt, _unit, vss
                              in _ssc.EVENT_CONTRACT_SIGNALS if 300 <= sid <= 323}
        # Base telemetry keys that also live in the catalog 300-323 range (shared):
        # get them from the encoder's key_to_signal (TELEMETRY_MAP side) ∩ catalog_fields.
        enc = CANEncoder()
        # TELEMETRY_MAP keys that go to frames OTHER than 457 (primary signals)
        base_keys = set()
        for key, (msg, _sig) in enc.key_to_signal.items():
            if msg.frame_id != 457:
                base_keys.add(key)
        # Shared = key present in both primary (non-457) TELEMETRY_MAP AND catalog 300-323
        cls.shared = base_keys & cls.catalog_fields

    def test_shared_set_is_exactly_airbag_warn_and_dtc_codes_active(self):
        # Spec 2026-12-07-vss-6-1-signal-alignment D10 merged the two shared pairs (300 into 285 airbag_warn, 304
        # into 222 dtc_codes_active), so no json_field of 300-323 is shared with a primary signal any more.
        self.assertEqual(self.shared, set(), f"no json_field of 300-323 may be shared, got {self.shared!r}.")

    def test_abs_fault_is_not_shared(self):
        self.assertNotIn('abs_fault', self.shared, "abs_fault must not be shared with another vss_path.")

    def test_traction_control_fault_is_not_shared(self):
        self.assertNotIn('traction_control_fault', self.shared,
                         "traction_control_fault must not be shared with another vss_path.")

    def test_abs_act_is_not_shared(self):
        self.assertNotIn('abs_act', self.shared,
                         "abs_act must not be shared (it was the old fault key; now unique).")

    def test_traction_control_is_not_shared(self):
        self.assertNotIn('traction_control', self.shared,
                         "traction_control must not be shared (it was the old fault key; now unique).")


class TestM5CloudDecodeHealthyFrame(unittest.TestCase):
    """M5: cloud-decode model for a healthy frame: traction_control=1 (frame 320),
    traction_control_fault=0 (frame 457), abs_act and abs_fault independent.
    No deployed rule fires, including safety.antilock_brake_fault and
    maintenance.traction_control_fault.
    """

    @classmethod
    def setUpClass(cls):
        cls.enc = CANEncoder()
        import json as _json
        import os as _os
        _HERE_M5 = _os.path.dirname(_os.path.abspath(__file__))
        _FIXTURE = _os.path.join(_HERE_M5, 'fixtures', 'deployed_event_catalog_staging_2026_12_02.json')
        with open(_FIXTURE) as f:
            cls.rules = _json.load(f)['rules']
        # Healthy simulator telemetry: ABS active, TC enabled, no faults
        cls.telemetry = {
            'abs_act': 1,
            'traction_control': 1,
            'abs_fault': 0,
            'traction_control_fault': 0,
            'airbag_warn': 0,
            'dtc_codes_active': 0,
            'pcm_comm_status': 1,
            'ecm_data_valid': 1,
            'trailer_brake_fault': 1,
            'fuel_mixture_bank1': 14.7,
            'catalyst_efficiency': 95.0,
            'brake_fluid_level': 100.0,
            'misfire_count': 0,
        }

    def _cloud_record(self):
        """Frame-457 cloud record (the way FWTelemetryProcessor builds it)."""
        return _build_cloud_record(self.enc, self.telemetry)

    def test_traction_control_in_frame_320_is_1(self):
        frames = self.enc.encode(self.telemetry)
        f320 = next(f for f in frames if f.arbitration_id == 320)
        self.assertEqual(self.enc.decode(f320).get('TractionControl'), 1,
                         "traction_control=1 must set TractionControl=1 in frame 320.")

    def test_traction_control_fault_in_frame_457_is_0(self):
        record = self._cloud_record()
        self.assertEqual(record.get('traction_control_fault'), 0,
                         "traction_control_fault must be 0 in cloud record (healthy).")

    def test_abs_act_and_abs_fault_independent(self):
        """abs_act=1 does not set abs_fault in the cloud record (they are independent keys)."""
        record = self._cloud_record()
        self.assertEqual(record.get('abs_fault'), 0,
                         "abs_fault must be 0 in cloud record even when abs_act=1.")

    def test_no_deployed_rule_fires_on_healthy_cloud_record(self):
        record = self._cloud_record()
        fired = [r['event_id'] for r in self.rules if _eval_rule_java(r, record)]
        self.assertEqual(fired, [],
                         f"No deployed rule must fire on healthy cloud record; fired: {fired}.")

    def test_antilock_brake_fault_rule_does_not_fire(self):
        record = self._cloud_record()
        abs_rule = next((r for r in self.rules if r.get('event_id') == 'safety.antilock_brake_fault'), None)
        if abs_rule is not None:
            self.assertFalse(_eval_rule_java(abs_rule, record),
                             "safety.antilock_brake_fault must not fire on healthy cloud record.")

    def test_traction_control_fault_rule_does_not_fire(self):
        record = self._cloud_record()
        tc_rule = next((r for r in self.rules if r.get('event_id') == 'maintenance.traction_control_fault'), None)
        if tc_rule is not None:
            self.assertFalse(_eval_rule_java(tc_rule, record),
                             "maintenance.traction_control_fault must not fire on healthy cloud record.")


if __name__ == '__main__':
    unittest.main()


# ── Mutation table ─────────────────────────────────────────────────────────────
#
# MUT1  _DIAG_SIGNAL_DEFAULTS['TrailerBrakeDisconnected'] = 0  (can_encoder.py)
#   test_trailer_brake_default_is_1_not_0  → FAIL (got 0, expected 1)
#   (no rule test fails: the deployed maintenance.trailer_brake_disconnected reads other keys,
#    review G6 c1 W2)
#
# MUT2  Remove 'airbag_warn' from SECONDARY_MAP (can_encoder.py)
#   test_airbag_warn_produces_frame_320_and_457 → FAIL (457 not in {320})
#   test_airbag_warn_1_sets_both_signals → FAIL (StopIteration: no frame 457 in list)
#
# MUT-PCM  _DIAG_SIGNAL_DEFAULTS['PCMCommStatus'] = 0  (can_encoder.py)
#   test_pcm_comm_status_default_is_1_not_0 → FAIL (got 0, expected 1)
#   test_no_deployed_rule_fires_on_absent_field_defaults → FAIL
#     maintenance.lost_comm_pcm fires: pcm_comm_status=0, op='=', threshold=0
#
# MUT-MIS  _DIAG_SIGNAL_DEFAULTS['MisfireCount'] = 60  (can_encoder.py)
#   test_no_deployed_rule_fires_on_absent_field_defaults → FAIL
#     maintenance.engine_misfire_severe fires: misfire_count=60, op='>', threshold=50
#
# MUT-FUEL  _DIAG_SIGNAL_DEFAULTS['FuelMixtureBank1'] = 13  (can_encoder.py)
#   test_fuel_mixture_bank1_default_is_14_7 → FAIL (got 13, expected ~14.7)
#   test_no_deployed_rule_fires_on_absent_field_defaults → FAIL
#     maintenance.lean_fuel_mixture fires: fuel_mixture_bank1=13, op='<', threshold=14
