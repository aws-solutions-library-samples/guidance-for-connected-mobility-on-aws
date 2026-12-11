# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# UDS Freeze-Frame Fixtures
# =========================
# Demo-grade freeze-frame data for the DTC codes the CVX KB ships.
# Values are physically plausible for each fault condition and powertrain —
# they are NOT real vehicle telemetry, NOT VINs, NOT customer data.
# They are synthetic demo constants for the staging simulator.
#
# ⚠️  SIM-RESPONDER INPUT ONLY — NEVER imported by clients.
# ──────────────────────────────────────────────────────────
# This file is consumed ONLY by:
#   • services/simulation/uds_dtc_responder.py  (UDS 0x19 04 on-CAN binary responder)
#   • services/simulation/realtime_telemetry_simulator.py  (SOVD sidecar read_dtcs path)
#
# The public symbol is intentionally prefixed with underscore (_SIM_INPUT_ONLY_*)
# to signal its narrow scope.  Client code (services/commands/, main_api/, UI)
# MUST NOT import from this file.  Clients obtain freeze-frame data by issuing a
# 'read_freeze_frames' SOVD command to the sidecar and reading its response.
#
# Spec: .kiro/specs/2026-09-01-cms-remote-diagnostics-sovd/spec.md § Design § 3
# Task: 3.2 — UDS responder extension for Clear and Freeze Frame
#       6.3 — read_freeze_frames command (retired from client-side use)
#
# Public-mirror clean: no VINs, no brand names, no account IDs.

from __future__ import annotations

from typing import Dict, Optional, Tuple, Union

# Type alias: signal_name → (value, unit)
_SignalValue = Tuple[Union[int, float], str]
_FreezeFrameEntry = Dict[str, _SignalValue]

# ── Signal vocabulary ─────────────────────────────────────────────────────
#
# Every signal used in either table must appear here with its canonical unit.
# The module-level validation below enforces this invariant at import time.
#
# Signals shared by both tables:
#   vehicleSpeed              — vehicle speed (km/h)
#   wheelSpeedFrontLeft       — front-left wheel speed (km/h)
#   wheelSpeedFrontRight      — front-right wheel speed (km/h)
#   wheelSpeedRearLeft        — rear-left wheel speed (km/h)
#   wheelSpeedRearRight       — rear-right wheel speed (km/h)
#   brakePressure             — hydraulic brake-line pressure (bar)
#
# Combustion/hybrid-only signals:
#   engineRpm                 — engine crankshaft speed (rpm)
#   coolantTemp               — engine coolant temperature (degC)
#   engineLoad                — calculated engine load (%)
#   throttlePosition          — throttle plate opening (%)
#   fuelTrim                  — short-term fuel trim bank 1 (%)
#
# EV-only signals:
#   motorSpeed                — electric motor speed (rpm)
#   hvBatteryVoltage          — high-voltage traction battery voltage (V)
#   stateOfCharge             — HV battery state of charge (%)
#   lvBatteryVoltage          — 12 V low-voltage auxiliary battery (V)
_SIGNAL_UNITS: Dict[str, str] = {
    "vehicleSpeed":         "km/h",
    "wheelSpeedFrontLeft":  "km/h",
    "wheelSpeedFrontRight": "km/h",
    "wheelSpeedRearLeft":   "km/h",
    "wheelSpeedRearRight":  "km/h",
    "brakePressure":        "bar",
    # combustion/hybrid
    "engineRpm":            "rpm",
    "coolantTemp":          "degC",
    "engineLoad":           "%",
    "throttlePosition":     "%",
    "fuelTrim":             "%",
    # EV
    "motorSpeed":           "rpm",
    "hvBatteryVoltage":     "V",
    "stateOfCharge":        "%",
    "lvBatteryVoltage":     "V",
}

#: Frozenset of every signal name the simulator may produce in a freeze frame.
#: Consumers (command_response_handler, fleet_intelligence.maker) pin their
#: allowlists / filter sets to this symbol.
_ALL_SIGNALS: frozenset = frozenset(_SIGNAL_UNITS)


# ── Combustion / hybrid freeze-frame table ────────────────────────────────
#
# Design rationale (physically plausible values per fault):
#
#   P0420 — Catalyst System Efficiency Below Threshold (Bank 1)
#     Engine warmed up, moderate highway cruise, fuelTrim slightly elevated
#     because the O2 sensor after the cat is reacting; catalyst borderline.
#
#   P0300 — Random/Multiple Cylinder Misfire Detected
#     Rough idle, RPM low/unsteady, load high (fighting misfire), fuelTrim
#     positive (ECU adding fuel to compensate for lean cylinders).
#
#   C0035 — Left Front Wheel Speed Sensor Circuit (Chassis)
#     Wheel-speed code on any powertrain: vehicle and wheel speeds at the
#     moment of fault, brake pressure (normal driving, no brake applied).
#     Engine parameters are irrelevant to a chassis code.
#
#   U0100 — Lost Communication with ECM/PCM "A" (Network)
#     Bus fault captured mid-drive; values are last-known-good readings
#     from the secondary module that logged the U code.
#
#   P0171 — System Too Lean (Bank 1)
#     Lean mixture: fuelTrim high-positive, engine compensating; elevated RPM
#     suggesting fuel starvation at cruise.
#
#   B0001 — Driver Frontal Stage 1 Deployment (Body)
#     Impact-triggered deployment event; speed at capture was highway speed,
#     engine off-cycle (airbag fired); RPM falling toward 0 at capture point.

# Renamed from FREEZE_FRAME_BY_DTC → _SIM_INPUT_ONLY_FREEZE_FRAME_BY_DTC (T6.3).
# The old public name is intentionally absent so any client-side import raises
# ImportError at import time, surfacing the defect immediately.
_SIM_INPUT_ONLY_FREEZE_FRAME_BY_DTC: Dict[str, _FreezeFrameEntry] = {
    "P0420": {
        # Catalyst efficiency low — warm engine, highway cruise
        "engineRpm":        (2350,   "rpm"),
        "coolantTemp":      (93,     "degC"),    # slightly elevated
        "vehicleSpeed":     (88,     "km/h"),
        "engineLoad":       (42.4,   "%"),
        "throttlePosition": (18.0,   "%"),
        "fuelTrim":         (2.3,    "%"),        # borderline lean correction
    },
    "P0300": {
        # Random misfire — rough idle, high load, positive fuelTrim
        "engineRpm":        (680,    "rpm"),      # unstable idle
        "coolantTemp":      (86,     "degC"),
        "vehicleSpeed":     (0,      "km/h"),     # stationary at idle
        "engineLoad":       (78.4,   "%"),        # high — fighting misfire
        "throttlePosition": (5.5,    "%"),
        "fuelTrim":         (12.5,   "%"),        # ECU adding fuel for lean cylinders
    },
    "C0035": {
        # Front wheel-speed sensor fault — chassis code, powertrain-agnostic
        # Engine params omitted: a wheel-speed sensor fault context is wheel
        # speeds and brake pressure, not engine internals.
        "vehicleSpeed":         (62,    "km/h"),
        "wheelSpeedFrontLeft":  (0,     "km/h"),    # sensor reporting 0 — the fault
        "wheelSpeedFrontRight": (62.4,  "km/h"),
        "wheelSpeedRearLeft":   (61.7,  "km/h"),
        "wheelSpeedRearRight":  (62.0,  "km/h"),
        "brakePressure":        (0.0,   "bar"),     # no braking at fault moment
    },
    "U0100": {
        # Lost ECM/PCM communication — last-known-good values at fault moment
        "engineRpm":        (1420,   "rpm"),
        "coolantTemp":      (91,     "degC"),
        "vehicleSpeed":     (45,     "km/h"),
        "engineLoad":       (31.2,   "%"),
        "throttlePosition": (10.0,   "%"),
        "fuelTrim":         (0.0,    "%"),        # no trim data available
    },
    "P0171": {
        # System lean bank 1 — high positive fuel trim, elevated RPM
        "engineRpm":        (2100,   "rpm"),
        "coolantTemp":      (87,     "degC"),
        "vehicleSpeed":     (72,     "km/h"),
        "engineLoad":       (44.0,   "%"),
        "throttlePosition": (16.5,   "%"),
        "fuelTrim":         (21.9,   "%"),        # significantly lean
    },
    "B0001": {
        # Airbag deployment event — captured at moment of impact
        "engineRpm":        (850,    "rpm"),      # engine decelerating post-impact
        "coolantTemp":      (88,     "degC"),
        "vehicleSpeed":     (104,    "km/h"),     # highway speed at impact
        "engineLoad":       (12.0,   "%"),        # throttle released
        "throttlePosition": (0.0,    "%"),
        "fuelTrim":         (0.0,    "%"),        # fuel cut active post-impact
    },
}


# ── EV freeze-frame table ─────────────────────────────────────────────────
#
# Electric vehicles have no engine, coolant, or fuel-trim signals.
# EV-specific powertrain codes use motor and battery signals; chassis codes
# (C-prefix) remain wheel/speed/brake data, identical to combustion.
#
# Covered codes:
#
#   C0035 — Left Front Wheel Speed Sensor Circuit (Chassis)
#     Identical to combustion: wheel speeds and brake pressure.
#     The wheel-speed sensor behaviour is powertrain-independent.
#
#   U0100 — Lost Communication with ECM/PCM "A" (Network)
#     On an EV the partner module is the BMS/inverter controller, not an ICE
#     ECM. Last-known-good values carry motor speed, HV battery state and
#     auxiliary battery voltage — the EV equivalents of RPM and coolant.
#
#   B0001 — Driver Frontal Stage 1 Deployment (Body)
#     Impact at highway speed; motor regen cut; battery voltage sagging
#     under abrupt load change; state-of-charge at impact moment.
#
# P0420, P0300, P0171 are combustion-specific codes; EVs do not have a
# catalyst, cylinder misfires, or a fuel trim concept.  Those codes are
# intentionally absent from this table.
_SIM_INPUT_ONLY_EV_FREEZE_FRAME_BY_DTC: Dict[str, _FreezeFrameEntry] = {
    "C0035": {
        # Front wheel-speed sensor fault — same chassis data as combustion
        "vehicleSpeed":         (62,    "km/h"),
        "wheelSpeedFrontLeft":  (0,     "km/h"),    # sensor reporting 0 — the fault
        "wheelSpeedFrontRight": (62.4,  "km/h"),
        "wheelSpeedRearLeft":   (61.7,  "km/h"),
        "wheelSpeedRearRight":  (62.0,  "km/h"),
        "brakePressure":        (0.0,   "bar"),
    },
    "U0100": {
        # Lost EV controller communication — last-known-good EV powertrain values
        "vehicleSpeed":     (45,    "km/h"),
        "motorSpeed":       (3900,  "rpm"),
        "hvBatteryVoltage": (372.5, "V"),
        "stateOfCharge":    (61,    "%"),
        "lvBatteryVoltage": (13.9,  "V"),
    },
    "B0001": {
        # Airbag deployment — EV state at impact moment
        "vehicleSpeed":     (104,   "km/h"),
        "motorSpeed":       (9200,  "rpm"),    # motor speed at highway cruise
        "brakePressure":    (96.0,  "bar"),    # emergency brake applied at impact
        "hvBatteryVoltage": (368.0, "V"),
        "stateOfCharge":    (64,    "%"),
    },
}


# ── Vocabulary validation ─────────────────────────────────────────────────
#
# Every signal used in either table must (a) appear in _SIGNAL_UNITS and
# (b) carry the canonical unit defined there.  This catches typos at import
# time — both for the simulator developer and for the CI test suite.

def _validate_table(table: Dict[str, _FreezeFrameEntry], table_name: str) -> None:
    for dtc, signals in table.items():
        for sig_name, (value, unit) in signals.items():
            if sig_name not in _SIGNAL_UNITS:
                raise ValueError(
                    f"uds_freeze_frame_fixtures: {table_name}[{dtc!r}] signal "
                    f"{sig_name!r} is not in _SIGNAL_UNITS vocabulary"
                )
            expected_unit = _SIGNAL_UNITS[sig_name]
            if unit != expected_unit:
                raise ValueError(
                    f"uds_freeze_frame_fixtures: {table_name}[{dtc!r}][{sig_name!r}] "
                    f"unit {unit!r} does not match vocabulary unit {expected_unit!r}"
                )


_validate_table(_SIM_INPUT_ONLY_FREEZE_FRAME_BY_DTC, "_SIM_INPUT_ONLY_FREEZE_FRAME_BY_DTC")
_validate_table(_SIM_INPUT_ONLY_EV_FREEZE_FRAME_BY_DTC, "_SIM_INPUT_ONLY_EV_FREEZE_FRAME_BY_DTC")


# ── Public accessor ───────────────────────────────────────────────────────

def freeze_frame_for(code: str, powertrain: Optional[str]) -> _FreezeFrameEntry:
    """Return a copy of the freeze-frame entry for *code* on the given *powertrain*.

    Args:
        code:       DTC code string (e.g. "C0035").
        powertrain: ``'ev'`` → EV table; any other value (including ``None``)
                    → combustion/hybrid table.

    Returns:
        A shallow copy of the matching entry dict, or ``{}`` when the code has
        no entry in the selected table.  Returns a copy so callers may mutate
        freely without affecting the module-level fixture constants.
    """
    if powertrain == 'ev':
        table = _SIM_INPUT_ONLY_EV_FREEZE_FRAME_BY_DTC
    else:
        table = _SIM_INPUT_ONLY_FREEZE_FRAME_BY_DTC
    return dict(table.get(code, {}))
