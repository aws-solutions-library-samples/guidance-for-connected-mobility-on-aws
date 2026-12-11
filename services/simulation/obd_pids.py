"""PID table and encoders for CMS's simulated OBD-II engine ECU.

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/ (D2). Pure module: no CAN I/O. The responder
(obd_responder.py) reads the source CAN frames or the sidecar's parked state, converts them with
`PidSpec.to_obd`, and answers FWE's requests with `encode_mode01` / `encode_mode03`.

Encodings follow SAE J1979 as FWE decodes them: each PID's data length, scaling and offset equal the
row in FWE's tools/cloud/obd-decoders.json (v1.3.5) that CMS's decoder manifest carries, so a value
round-trips within one OBD step (tests/test_obd_pids.py checks every PID against those rows).

The CMS DBC (services/simulation/can/cms-fleet.dbc) uses mph and degrees Fahrenheit; OBD-II uses
km/h and degrees Celsius, so `to_obd` converts. The DBC leaves HVACAmbientAirTemperature's unit blank;
the signal catalog (deployment/scripts/signal_catalog_seed.json) and the sidecar (60-90) say °F.

Powertrains: "ev" (registry fuelType electric), "ice", "hybrid". An EV answers only vehicle speed,
control module voltage, ambient air temperature and battery remaining; it has no engine PIDs.

Mode 03 (stored DTCs) reports the car's powertrain (P) codes only, as an engine ECU does: body,
chassis and network codes stay on UDS.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

POWERTRAINS = ("ev", "ice", "hybrid")
MODE01_RESPONSE = 0x41
MODE03_RESPONSE = 0x43
MAX_PIDS_PER_REQUEST = 6  # ISO 15765-4: at most six PIDs in one mode 01 request
SUPPORT_PIDS = (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0, 0xC0, 0xE0)


def _identity(v: float) -> float:
    return v


def _mph_to_kmh(v: float) -> float:
    return v * 1.609344


def _f_to_c(v: float) -> float:
    return (v - 32.0) * 5.0 / 9.0


@dataclass(frozen=True)
class PidSpec:
    """One mode 01 PID: J1979 encoding, its source on the CMS bus, and which powertrains have it."""
    pid: int
    name: str                      # FWE catalog name (tools/cloud/obd-nodes.json)
    length: int                    # data bytes after the PID byte (pidResponseLength)
    scaling: float                 # value = raw * scaling + offset
    offset: float
    raw_max: int
    source: tuple                  # (DBC message, DBC signal)
    to_obd: Callable[[float], float]
    powertrains: frozenset
    sample_values: tuple = field(default=())  # values the round-trip test encodes

    def encode(self, value: float) -> bytes:
        raw = round((value - self.offset) / self.scaling)
        raw = max(0, min(self.raw_max, raw))
        return raw.to_bytes(self.length, "big")


_ENGINE = frozenset({"ice", "hybrid"})
_ALL = frozenset(POWERTRAINS)
_PCT = 100.0 / 255.0

# What the simulated ECU answers: only PIDs whose source signal the simulator produces. Intake air
# temperature (0F) and throttle position (11) come from the POWERTRAIN frame's CombustionEngine
# signals, which trips set; the ECM_Engine_2 signals of the same names are never set. Engine load
# (04) has no producer, so the simulated ECU neither advertises nor answers it. Real cars do: it
# stays in the catalog and the decoder manifests (seed_edge_interface_signals.py; user,
# 2026-12-03). Add it here with a producer.
PIDS: dict[int, PidSpec] = {p.pid: p for p in (
    PidSpec(0x05, "Vehicle.OBD.CoolantTemperature", 1, 1, -40, 255, ("ECM_Engine_2", "CoolantTemp"),
            _f_to_c, _ENGINE, (-40.0, 0.0, 90.0, 215.0)),
    PidSpec(0x0C, "Vehicle.OBD.EngineSpeed", 2, 0.25, 0, 65535, ("ECM_Engine_1", "EngineRPM"),
            _identity, _ENGINE, (0.0, 750.0, 2501.25, 8000.0)),
    PidSpec(0x0D, "Vehicle.OBD.Speed", 1, 1, 0, 255, ("ECM_Engine_1", "VehicleSpeed"),
            _mph_to_kmh, _ALL, (0.0, 48.0, 129.0, 255.0)),
    PidSpec(0x0F, "Vehicle.OBD.IntakeTemp", 1, 1, -40, 255,
            ("POWERTRAIN", "CombustionEngineIntakeAirTemperature"), _f_to_c, _ENGINE, (-40.0, 25.0, 60.0)),
    PidSpec(0x11, "Vehicle.OBD.ThrottlePosition", 1, _PCT, 0, 255,
            ("POWERTRAIN", "CombustionEngineThrottlePosition"), _identity, _ENGINE, (0.0, 12.5, 100.0)),
    PidSpec(0x2F, "Vehicle.OBD.FuelLevel", 1, _PCT, 0, 255, ("BMS_Battery", "FuelLevel"),
            _identity, _ENGINE, (0.0, 61.2, 100.0)),
    PidSpec(0x42, "Vehicle.OBD.ControlModuleVoltage", 2, 0.001, 0, 65535, ("BMS_Battery", "BatteryVoltage"),
            _identity, _ALL, (0.0, 12.6, 14.2)),
    PidSpec(0x46, "Vehicle.OBD.AmbientAirTemperature", 1, 1, -40, 255, ("CABIN_CLIMATE", "HVACAmbientAirTemperature"),
            _f_to_c, _ALL, (-20.0, 21.0, 45.0)),
    PidSpec(0x5B, "Vehicle.OBD.HybridBatteryRemaining", 1, _PCT, 0, 255, ("BMS_EV", "StateOfCharge"),
            _identity, frozenset({"ev", "hybrid"}), (0.0, 85.0, 100.0)),
)}


def _check_powertrain(powertrain: str) -> None:
    if powertrain not in POWERTRAINS:
        raise ValueError(f"unknown powertrain {powertrain!r}; expected one of {POWERTRAINS}")


def supported_pids(powertrain: str) -> set[int]:
    """Data PIDs (not the support-bitmap PIDs) this powertrain's ECU answers."""
    _check_powertrain(powertrain)
    return {p for p, spec in PIDS.items() if powertrain in spec.powertrains}


def support_bitmap(base: int, powertrain: str) -> Optional[bytes]:
    """The 4-byte answer to support PID `base` (0x00, 0x20, ...): bit i set when PID base+1+i is
    supported; the last bit (PID base+0x20) when any PID above base+0x20 is supported. None when
    the range has nothing (the ECU then doesn't answer that support PID), except base 0x00, which
    a J1979 ECU always answers."""
    if base not in SUPPORT_PIDS:
        raise ValueError(f"{base:#04x} is not a support PID")
    supported = supported_pids(powertrain)
    bits = {p for p in supported if base < p < base + 0x20}
    if any(p > base + 0x20 for p in supported) or (base + 0x20) in supported:
        bits.add(base + 0x20)
    if not bits and base != 0x00:
        return None
    word = 0
    for p in bits:
        word |= 1 << (31 - (p - base - 1))
    return word.to_bytes(4, "big")


def encode_pid(pid: int, value: float) -> bytes:
    """Data bytes for one PID, value in OBD units, clamped to the PID's range."""
    return PIDS[pid].encode(value)


def encode_mode01(pids: Iterable[int], value_of: Callable[[int], Optional[float]], powertrain: str) -> Optional[bytes]:
    """Answer one mode 01 request: 0x41, then (PID, data) for each requested PID this ECU supports,
    in request order. `value_of(pid)` gives the value in OBD units, or None when unknown (that PID
    is left out). Support PIDs are answered with their bitmaps. None when nothing is answered."""
    pids = list(pids)
    if len(pids) > MAX_PIDS_PER_REQUEST:
        raise ValueError(f"{len(pids)} PIDs in one request; J1979 allows {MAX_PIDS_PER_REQUEST}")
    supported = supported_pids(powertrain)
    out = bytearray([MODE01_RESPONSE])
    for pid in pids:
        if pid in SUPPORT_PIDS:
            bitmap = support_bitmap(pid, powertrain)
            if bitmap is not None:
                out += bytes([pid]) + bitmap
        elif pid in supported:
            v = value_of(pid)
            if v is not None:
                out += bytes([pid]) + encode_pid(pid, v)
    return bytes(out) if len(out) > 1 else None


_DTC_RE = re.compile(r"([PCBU])([0-3])([0-9A-F])([0-9A-F])([0-9A-F])")


def encode_dtc(code: str) -> bytes:
    """Two J2012 bytes for a five-character code like P0562."""
    m = _DTC_RE.fullmatch(code.upper())
    if not m:
        raise ValueError(f"not a DTC: {code!r}")
    letter, d1, d2, d3, d4 = m.groups()
    b0 = ("PCBU".index(letter) << 6) | (int(d1) << 4) | int(d2, 16)
    return bytes([b0, (int(d3, 16) << 4) | int(d4, 16)])


def encode_mode03(codes: Iterable[str]) -> bytes:
    """Answer to mode 03: 0x43, count, two bytes per powertrain code. Catalog suffixes after the
    five-character code (for example P0217_HOT) are dropped; duplicates and malformed codes are
    left out. An empty answer (count 0) means "no stored DTCs"."""
    seen: list[str] = []
    for raw in codes:
        code = (raw or "").split("_", 1)[0].upper()
        if code.startswith("P") and _DTC_RE.fullmatch(code) and code not in seen:
            seen.append(code)
    seen = seen[:255]
    return bytes([MODE03_RESPONSE, len(seen)]) + b"".join(encode_dtc(c) for c in seen)
