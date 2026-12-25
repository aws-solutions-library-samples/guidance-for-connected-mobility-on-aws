# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Loader and checks for the default OBD block (``deployment/config/obd/obd_default_block.json``).

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md § D9
Task: T3.8 (Group 3D.1, D1.0)

The block lists one ``OBD_SIGNAL`` decoder per standard mode 01 PID signal from FWE v1.3.5's
``tools/cloud/obd-decoders.json`` (Apache-2.0, ``deployment/config/obd/LICENSE``), with CMS signal
IDs, names, units, ranges and the powertrains that keep each row. Every model's decoder manifest
carries the rows its powertrain keeps.

Signal IDs (D9), committed once in the file and never renumbered:

- a PID with one decoder in the pinned FWE file: ``1000 + PID``;
- a PID with several: ``2000 + 16 * PID + k``, where ``k`` is the decoder's index among that PID's
  decoders sorted by FWE name (``fweName``; excluded decoders count, their IDs are reserved).

So OBD IDs fall in 1000-1255 and 2000-6095 (``OBD_ID_RANGES``). ``load_block`` refuses a file that
breaks any of these rules, so a reordered file can't renumber a signal and an edited ID is caught.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

BLOCK_PATH: Path = (
    Path(__file__).resolve().parent.parent.parent / "config" / "obd" / "obd_default_block.json"
)

#: Inclusive ID ranges of OBD signals (spec D9). Readers that gate OBD signals by ID use these.
OBD_ID_RANGES: tuple[tuple[int, int], ...] = ((1000, 1255), (2000, 6095))

POWERTRAINS: frozenset[str] = frozenset({"ICE_GASOLINE", "ICE_DIESEL", "HYBRID", "EV"})

#: Stage 4's ten rows (spec 2026-12-02-fwe-edge-interfaces): ID → FQN, unchanged by the block.
STAGE4_ROWS: dict[int, str] = {
    1004: "Vehicle.OBD.EngineLoad",
    1005: "Vehicle.OBD.CoolantTemperature",
    1012: "Vehicle.OBD.EngineSpeed",
    1013: "Vehicle.OBD.Speed",
    1015: "Vehicle.OBD.IntakeTemp",
    1017: "Vehicle.OBD.ThrottlePosition",
    1047: "Vehicle.OBD.FuelLevel",
    1066: "Vehicle.OBD.ControlModuleVoltage",
    1070: "Vehicle.OBD.AmbientAirTemperature",
    1091: "Vehicle.OBD.HybridBatteryRemaining",
}

#: Stage 4's EV rows; the block's EV set must keep them (D9 "Powertrain filter").
STAGE4_EV_IDS: frozenset[int] = frozenset({1013, 1066, 1070, 1091})

OBD_SIGNAL_FIELDS = (
    "pidResponseLength", "serviceMode", "pid", "scaling", "offset",
    "startByte", "byteLength", "bitRightShift", "bitMaskLength",
)

CAMPAIGN_PREFIX = "cms-fleet-telemetry"


class BlockError(ValueError):
    """The block file breaks a D9 rule."""


def is_obd_signal_id(signal_id: int) -> bool:
    """True when ``signal_id`` is in an OBD range (D9). Fail-closed gates use this, not 1000-1255."""
    return any(lo <= int(signal_id) <= hi for lo, hi in OBD_ID_RANGES)


def pid_of_id(signal_id: int) -> int:
    """The PID an OBD signal ID encodes (``BlockError`` outside the OBD ranges)."""
    i = int(signal_id)
    if 1000 <= i <= 1255:
        return i - 1000
    if 2000 <= i <= 6095:
        return (i - 2000) // 16
    raise BlockError(f"signal ID {i} is not in an OBD range {OBD_ID_RANGES}")


def _expected_ids(entries: list[tuple[int, str]]) -> dict[str, int]:
    """{fweName: expected ID} from (pid, fweName) pairs over signals and reserved decoders."""
    by_pid: dict[int, list[str]] = {}
    for pid, name in entries:
        by_pid.setdefault(pid, []).append(name)
    out: dict[str, int] = {}
    for pid, names in by_pid.items():
        if len(names) != len(set(names)):
            raise BlockError(f"PID {pid:#04x} lists one FWE name twice")
        if len(names) == 1:
            out[names[0]] = 1000 + pid
            continue
        if len(names) > 16:
            raise BlockError(f"PID {pid:#04x} has {len(names)} decoders; k must stay below 16")
        for k, name in enumerate(sorted(names)):
            out[name] = 2000 + 16 * pid + k
    return out


def validate(block: dict[str, Any]) -> None:
    """Raise ``BlockError`` naming the first D9 rule ``block`` breaks."""
    iface = block.get("networkInterface") or {}
    if iface.get("type") != "OBD_INTERFACE" or "interfaceId" not in iface:
        raise BlockError("networkInterface must be an OBD_INTERFACE with an interfaceId")
    obd_if = iface.get("obdInterface") or {}
    for key in ("pidRequestIntervalSeconds", "dtcRequestIntervalSeconds"):
        if not (isinstance(obd_if.get(key), (int, float)) and obd_if[key] > 0):
            raise BlockError(f"obdInterface.{key} must be above 0 (FWE's OBD thread doesn't start at 0)")

    signals = block.get("signals")
    reserved = block.get("reservedSignalIds")
    if not isinstance(signals, list) or not signals or not isinstance(reserved, list):
        raise BlockError("signals must be a non-empty list and reservedSignalIds a list")

    ids: set[int] = set()
    fqns: set[str] = set()
    entries: list[tuple[int, str]] = []
    for s in signals:
        sid = s.get("signalId")
        if not isinstance(sid, int) or isinstance(sid, bool):
            raise BlockError(f"signalId must be an int: {sid!r}")
        if sid in ids:
            raise BlockError(f"signalId {sid} appears twice")
        ids.add(sid)
        fqn = s.get("fullyQualifiedName")
        cls = s.get("class")
        if cls == "VSS_OBD":
            if not (isinstance(fqn, str) and fqn.startswith("Vehicle.OBD.")):
                raise BlockError(f"{sid}: a VSS_OBD row's path starts Vehicle.OBD.: {fqn!r}")
        elif cls == "EXTENSION":
            if not (isinstance(fqn, str) and fqn.startswith("Vehicle.CMS.OBD.")):
                raise BlockError(f"{sid}: an EXTENSION row's path starts Vehicle.CMS.OBD.: {fqn!r}")
        else:
            raise BlockError(f"{sid}: class must be VSS_OBD or EXTENSION, not {cls!r}")
        if fqn in fqns:
            raise BlockError(f"path {fqn!r} appears twice")
        fqns.add(fqn)
        if s.get("type") != "OBD_SIGNAL" or s.get("interfaceId") != iface["interfaceId"]:
            raise BlockError(f"{sid}: type must be OBD_SIGNAL on interface {iface['interfaceId']!r}")
        obd = s.get("obdSignal") or {}
        missing = [f for f in OBD_SIGNAL_FIELDS if f not in obd]
        if missing:
            raise BlockError(f"{sid}: obdSignal lacks {missing}")
        if obd["serviceMode"] != 1:
            raise BlockError(f"{sid}: only service mode 01 is in the block")
        if obd["scaling"] == 0:
            raise BlockError(f"{sid}: scaling 0 decodes every sample to 0 (D9 excluded defect)")
        if pid_of_id(sid) != obd["pid"]:
            raise BlockError(f"{sid}: the ID encodes PID {pid_of_id(sid):#04x}, the decoder reads {obd['pid']:#04x}")
        pts = s.get("powertrains")
        if not pts or not set(pts) <= POWERTRAINS:
            raise BlockError(f"{sid}: powertrains must be a non-empty subset of {sorted(POWERTRAINS)}")
        name = s.get("fweName")
        if not isinstance(name, str) or not name:
            raise BlockError(f"{sid}: fweName is required (k is assigned by it)")
        entries.append((obd["pid"], name))

    for r in reserved:
        rid = r.get("signalId")
        if not isinstance(rid, int) or rid in ids:
            raise BlockError(f"reserved ID {rid!r} must be an int no signal uses")
        ids.add(rid)
        entries.append((pid_of_id(rid), r.get("fweName") or ""))

    expected = _expected_ids(entries)
    for s in signals:
        if expected[s["fweName"]] != s["signalId"]:
            raise BlockError(
                f"{s['fweName']}: signalId {s['signalId']} is not D9's {expected[s['fweName']]} "
                "(1000 + PID for a one-decoder PID, else 2000 + 16*PID + k by FWE name)"
            )
    for r in reserved:
        if expected[r["fweName"]] != r["signalId"]:
            raise BlockError(f"reserved {r['fweName']}: {r['signalId']} is not D9's {expected[r['fweName']]}")

    for sid, fqn in STAGE4_ROWS.items():
        row = next((s for s in signals if s["signalId"] == sid), None)
        if row is None or row["fullyQualifiedName"] != fqn:
            raise BlockError(f"stage 4's row {sid} {fqn} must stay unchanged")
    ev = {s["signalId"] for s in signals if "EV" in s["powertrains"]}
    if not STAGE4_EV_IDS <= ev:
        raise BlockError(f"EV rows must keep stage 4's {sorted(STAGE4_EV_IDS - ev)}")

    camp = block.get("defaultCampaign") or {}
    if not str(camp.get("name", "")).startswith(CAMPAIGN_PREFIX):
        raise BlockError(f"defaultCampaign.name must start {CAMPAIGN_PREFIX!r} (campaign_names.py)")
    by_fqn = {s["fullyQualifiedName"]: s for s in signals}
    for pt, names in (camp.get("signalsByPowertrain") or {}).items():
        if pt not in POWERTRAINS:
            raise BlockError(f"defaultCampaign: unknown powertrain {pt!r}")
        for n in names:
            if n not in by_fqn or pt not in by_fqn[n]["powertrains"]:
                raise BlockError(f"defaultCampaign: {n!r} is not a block row {pt} keeps")
    if set(camp.get("signalsByPowertrain") or {}) != POWERTRAINS:
        raise BlockError("defaultCampaign.signalsByPowertrain must name every powertrain")
    ice_pids = sorted({by_fqn[n]["obdSignal"]["pid"] for n in camp["signalsByPowertrain"]["ICE_GASOLINE"]})
    want_pids = [_pid_hex(p) for p in ice_pids]
    if camp.get("pids") != want_pids:
        raise BlockError(f"defaultCampaign.pids must be the ICE_GASOLINE set's sorted PIDs {want_pids}")


def _pid_hex(pid: int) -> str:
    """A PID as the block file writes it (``0x0C``)."""
    return f"0x{int(pid):02X}"


def load_block(path: Path | str | None = None) -> dict[str, Any]:
    """Load and ``validate`` the block (default: the shipped copy)."""
    p = Path(path) if path is not None else BLOCK_PATH
    with open(p, encoding="utf-8") as fh:
        block = json.load(fh)
    validate(block)
    return block


def signals_for_powertrain(block: dict[str, Any], powertrain: str) -> list[dict[str, Any]]:
    """The block rows a model of ``powertrain`` keeps, in file order."""
    if powertrain not in POWERTRAINS:
        raise BlockError(f"unknown powertrain {powertrain!r}")
    return [s for s in block["signals"] if powertrain in s["powertrains"]]


def signal_ids(block: dict[str, Any]) -> frozenset[int]:
    """Every block signal's ID (reserved IDs not included)."""
    return frozenset(s["signalId"] for s in block["signals"])


def reserved_ids(block: dict[str, Any]) -> frozenset[int]:
    """IDs reserved for decoders the block leaves out."""
    return frozenset(r["signalId"] for r in block["reservedSignalIds"])


def default_campaign_ids(block: dict[str, Any], powertrain: str) -> list[int]:
    """The default campaign's signal IDs for ``powertrain``, in the block's campaign order."""
    by_fqn = {s["fullyQualifiedName"]: s["signalId"] for s in block["signals"]}
    names: Iterable[str] = block["defaultCampaign"]["signalsByPowertrain"][powertrain]
    return [by_fqn[n] for n in names]


#: Suffix of the default campaign template for the EV group (review g3d1 W3).
EV_CAMPAIGN_SUFFIX = "-ev"


def default_campaigns(block: dict[str, Any]) -> list[tuple[str, list[int], list[str]]]:
    """The default campaign templates: ``[(name, signal_ids, powertrains), ...]``, ICE group first.

    Powertrains whose ``signalsByPowertrain`` ID lists are equal share one template. The group
    holding ``ICE_GASOLINE`` takes ``defaultCampaign.name``, the ``EV`` group ``<name>-ev``. Any
    other grouping raises ``BlockError``: a block change that splits the sets differently must
    choose the template names itself.
    """
    groups: dict[tuple[int, ...], list[str]] = {}
    for pt in sorted(POWERTRAINS):
        groups.setdefault(tuple(int(i) for i in default_campaign_ids(block, pt)), []).append(pt)
    name = block["defaultCampaign"]["name"]
    ice = next((ids for ids, pts in groups.items() if "ICE_GASOLINE" in pts), None)
    ev = next((ids for ids, pts in groups.items() if "EV" in pts), None)
    if len(groups) != 2 or ice is None or ev is None or ice == ev:
        raise BlockError(
            "default campaign: expected two powertrain groups (one with ICE_GASOLINE, one with EV), got "
            f"{sorted(groups.values())}; name the templates for the new grouping explicitly"
        )
    return [(name, list(ice), groups[ice]), (name + EV_CAMPAIGN_SUFFIX, list(ev), groups[ev])]
