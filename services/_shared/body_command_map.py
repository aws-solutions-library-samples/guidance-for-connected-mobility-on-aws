# SPDX-License-Identifier: Apache-2.0
"""
Body-command map: one row per remote body command a car executes through FWE.

WHY THIS EXISTS
---------------
Spec `2026-12-10-one-cloud-connection-per-car` § "Command map (D3)": FWE resolves
an actuator command by signal ID in its custom-decoder map and forwards it on CAN
to the body responder. The decoder-manifest seed, the commands-catalog rows, the
SDV extension build and the responder all need the same signal IDs, FQNs and CAN
IDs, so they all read `body_command_map.json` next to this module. This module is
the Python reader; it holds no data of its own.

Design and clash checks: `.kiro/specs/2026-12-10-one-cloud-connection-per-car/
research/command-map.md`. The drift guard is `tests/test_body_command_map.py`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

MAP_PATH = Path(__file__).with_name("body_command_map.json")

# FWE SignalType -> argument width on the CAN FD request (FWE src/CanCommandDispatcher.cpp:87-131).
ARG_BYTES = {"BOOLEAN": 1, "INT32": 4}
KINDS = {"state", "transient", "upload"}

_ROW_KEYS = {
    "name", "aliases", "signalId", "fqn", "customDecoder", "vssCounterpart",
    "fweType", "argument", "canRequestId", "canResponseId", "kind",
}


@dataclass(frozen=True)
class VssCounterpart:
    signal_id: int
    vss_path: str


@dataclass(frozen=True)
class BodyCommand:
    name: str
    aliases: tuple[str, ...]
    signal_id: int
    fqn: str
    custom_decoder: str
    vss_counterpart: Optional[VssCounterpart]
    fwe_type: str
    arg_min: Optional[int]
    arg_max: Optional[int]
    can_request_id: int
    can_response_id: int
    kind: str


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _row(raw: object, i: int) -> BodyCommand:
    if not isinstance(raw, dict) or set(raw) != _ROW_KEYS:
        got = sorted(raw) if isinstance(raw, dict) else type(raw).__name__
        raise ValueError(f"row {i}: keys must be {sorted(_ROW_KEYS)}, got {got}")
    name = raw["name"]
    if not isinstance(name, str) or not name:
        raise ValueError(f"row {i}: name must be a non-empty string")
    aliases = raw["aliases"]
    if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
        raise ValueError(f"{name}: aliases must be a list of non-empty strings")
    for key in ("signalId", "canRequestId", "canResponseId"):
        if not _is_int(raw[key]):
            raise ValueError(f"{name}: {key} must be an int")
    for key in ("fqn", "customDecoder"):
        if not isinstance(raw[key], str) or not raw[key]:
            raise ValueError(f"{name}: {key} must be a non-empty string")
    fwe_type = raw["fweType"]
    if fwe_type not in ARG_BYTES:
        raise ValueError(f"{name}: fweType must be one of {sorted(ARG_BYTES)}")
    if raw["kind"] not in KINDS:
        raise ValueError(f"{name}: kind must be one of {sorted(KINDS)}")

    vc = raw["vssCounterpart"]
    counterpart: Optional[VssCounterpart] = None
    if vc is not None:
        if (not isinstance(vc, dict) or set(vc) != {"signalId", "vssPath"}
                or not _is_int(vc["signalId"]) or not isinstance(vc["vssPath"], str)):
            raise ValueError(f"{name}: vssCounterpart must be null or {{signalId: int, vssPath: str}}")
        counterpart = VssCounterpart(vc["signalId"], vc["vssPath"])

    arg = raw["argument"]
    if fwe_type == "BOOLEAN":
        if arg is not None:
            raise ValueError(f"{name}: BOOLEAN rows take argument null")
        arg_min = arg_max = None
    else:
        if (not isinstance(arg, dict) or set(arg) != {"min", "max"}
                or not _is_int(arg["min"]) or not _is_int(arg["max"]) or arg["min"] > arg["max"]):
            raise ValueError(f"{name}: {fwe_type} rows need argument {{min: int, max: int}}, min <= max")
        arg_min, arg_max = arg["min"], arg["max"]

    return BodyCommand(
        name=name,
        aliases=tuple(aliases),
        signal_id=raw["signalId"],
        fqn=raw["fqn"],
        custom_decoder=raw["customDecoder"],
        vss_counterpart=counterpart,
        fwe_type=fwe_type,
        arg_min=arg_min,
        arg_max=arg_max,
        can_request_id=raw["canRequestId"],
        can_response_id=raw["canResponseId"],
        kind=raw["kind"],
    )


def load_file(path: Path = MAP_PATH) -> dict:
    """Parse and shape-check the map file; return the top-level dict with `rows` as BodyCommand tuple."""
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: cannot read body command map: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: top level must be an object")
    for key in ("interfaceId", "interfaceType", "reasonCodes", "maxReasonTextBytes", "rows"):
        if key not in doc:
            raise ValueError(f"{path}: missing {key}")
    if not isinstance(doc["rows"], list) or not doc["rows"]:
        raise ValueError(f"{path}: rows must be a non-empty list")
    rows = tuple(_row(r, i) for i, r in enumerate(doc["rows"]))
    return {**doc, "rows": rows}


@lru_cache(maxsize=1)
def load() -> tuple[BodyCommand, ...]:
    """The map's rows. Raises ValueError if the file is missing or malformed."""
    return load_file()["rows"]


def by_name(name: str) -> Optional[BodyCommand]:
    """The row whose name or alias is `name`, or None."""
    for row in load():
        if name == row.name or name in row.aliases:
            return row
    return None


def request_bytes(row: BodyCommand, command_id_len: int = 12) -> int:
    """CAN FD request size: command ID + NUL, 8-byte issued time, 8-byte timeout, argument."""
    return command_id_len + 1 + 8 + 8 + ARG_BYTES[row.fwe_type]
