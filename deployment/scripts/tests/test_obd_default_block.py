# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Default OBD block (spec 2026-12-07-vss-6-1-signal-alignment D9, task T3.8 / D1.0).

The shipped block's IDs follow D9's rule, are disjoint from every other catalog ID, the retired IDs
and SOME/IP's ranges, keep stage 4's ten rows, and don't move when the file is reordered.
"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from _lib import obd_block as ob  # noqa: E402

REPO = Path(_SCRIPTS).parent.parent
SEED = REPO / "deployment" / "scripts" / "signal_catalog_seed.json"
RETIRED = REPO / "deployment" / "config" / "vss" / "retired-ids-6.1.json"


@pytest.fixture(scope="module")
def block():
    return ob.load_block()


def _raw():
    with open(ob.BLOCK_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def test_shipped_block_loads_with_d9_counts(block):
    assert len(block["signals"]) == 238
    assert len(block["reservedSignalIds"]) == 37
    classes = [s["class"] for s in block["signals"]]
    assert classes.count("VSS_OBD") == 62 and classes.count("EXTENSION") == 176


def test_ids_are_in_obd_ranges_and_injective(block):
    ids = [s["signalId"] for s in block["signals"]] + [r["signalId"] for r in block["reservedSignalIds"]]
    assert len(ids) == len(set(ids))
    assert all(ob.is_obd_signal_id(i) for i in ids)


def test_k_stays_below_16_for_every_pid(block):
    """D9: k < 16, so a PID's decoders never spill into the next PID's IDs (review g3d1 W1)."""
    per_pid = {}
    for s in block["signals"]:
        per_pid[s["obdSignal"]["pid"]] = per_pid.get(s["obdSignal"]["pid"], 0) + 1
    for r in block["reservedSignalIds"]:
        pid = ob.pid_of_id(r["signalId"])
        per_pid[pid] = per_pid.get(pid, 0) + 1
    # k runs 0..count-1 over a multi-decoder PID's decoders.
    max_k = {pid: n - 1 for pid, n in per_pid.items() if n > 1}
    assert max_k and max(max_k.values()) < 16
    # Every 2000-range ID's k (from its PID) is that k, and below 16.
    for s in block["signals"]:
        if s["signalId"] >= 2000:
            k = s["signalId"] - 2000 - 16 * s["obdSignal"]["pid"]
            assert 0 <= k <= max_k[s["obdSignal"]["pid"]] < 16


def test_ids_disjoint_from_other_catalog_rows_retired_and_someip(block):
    seed = json.load(open(SEED, encoding="utf-8"))
    non_obd = {int(r["signal_id"]) for r in seed if "signal_id" in r and r.get("source") != "fwe-obd"}
    retired = {int(k) for k in json.load(open(RETIRED, encoding="utf-8"))["retired"]}
    someip_and_new = set(range(1300, 1351)) | set(range(1400, 1409))
    ids = ob.signal_ids(block) | ob.reserved_ids(block)
    assert not ids & non_obd
    assert not ids & retired
    assert not ids & someip_and_new


def test_stage4_rows_unchanged_against_catalog_seed(block):
    seed = {int(r["signal_id"]): r for r in json.load(open(SEED, encoding="utf-8")) if "signal_id" in r}
    rows = {s["signalId"]: s for s in block["signals"]}
    for sid, fqn in ob.STAGE4_ROWS.items():
        assert rows[sid]["fullyQualifiedName"] == fqn
        assert seed[sid]["vss_path"] == fqn
        assert seed[sid]["unit"] == rows[sid]["unit"]


def test_ev_keeps_stage4_ev_rows_and_14_in_all(block):
    ev = {s["signalId"] for s in ob.signals_for_powertrain(block, "EV")}
    assert ob.STAGE4_EV_IDS <= ev
    assert len(ev) == 14
    for pt in ("ICE_GASOLINE", "ICE_DIESEL", "HYBRID"):
        assert len(ob.signals_for_powertrain(block, pt)) == 238


def test_default_campaign_ids(block):
    assert block["defaultCampaign"]["name"] == "cms-fleet-telemetry-obd-heartbeat"
    assert ob.default_campaign_ids(block, "EV") == [1013, 1033, 1049, 1066, 1070, 1091]
    ice = ob.default_campaign_ids(block, "ICE_GASOLINE")
    assert len(ice) == 12 and set(ob.STAGE4_ROWS) | {1033, 1049} == set(ice)


def test_default_campaigns_two_templates_by_powertrain_set(block):
    """Review g3d1 W3: one template per set of equal per-powertrain ID lists."""
    got = ob.default_campaigns(block)
    assert got == [
        ("cms-fleet-telemetry-obd-heartbeat", ob.default_campaign_ids(block, "ICE_GASOLINE"),
         ["HYBRID", "ICE_DIESEL", "ICE_GASOLINE"]),
        ("cms-fleet-telemetry-obd-heartbeat-ev", [1013, 1033, 1049, 1066, 1070, 1091], ["EV"]),
    ]
    assert len(got[0][1]) == 12


def _split_diesel(raw):  # a third group: diesel drops one signal
    raw["defaultCampaign"]["signalsByPowertrain"]["ICE_DIESEL"].remove("Vehicle.OBD.EngineLoad")


def _merge_ev(raw):  # one group: EV takes the ICE set (validate refuses it too; this checks default_campaigns alone)
    raw["defaultCampaign"]["signalsByPowertrain"]["EV"] = list(
        raw["defaultCampaign"]["signalsByPowertrain"]["ICE_GASOLINE"])


@pytest.mark.parametrize("regroup", [_split_diesel, _merge_ev])
def test_default_campaigns_refuses_any_other_grouping(regroup):
    raw = copy.deepcopy(_raw())
    regroup(raw)
    with pytest.raises(ob.BlockError, match="two powertrain groups"):
        ob.default_campaigns(raw)


def test_default_campaign_pids_are_the_ice_set_pids(block):
    """Review g3d1 S4: ``defaultCampaign.pids`` is the ICE_GASOLINE set's sorted PIDs, as hex strings."""
    by_id = {s["signalId"]: s for s in block["signals"]}
    pids = sorted({by_id[i]["obdSignal"]["pid"] for i in ob.default_campaign_ids(block, "ICE_GASOLINE")})
    assert block["defaultCampaign"]["pids"] == [f"0x{p:02X}" for p in pids]


def test_reordered_file_keeps_every_id(tmp_path):
    """k is assigned by FWE name, not file position: reversing the file renumbers nothing."""
    raw = _raw()
    raw["signals"].reverse()
    raw["reservedSignalIds"].reverse()
    p = tmp_path / "b.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    assert ob.signal_ids(ob.load_block(p)) == ob.signal_ids(ob.load_block())


# ── mutants: each edit to the shipped block is refused ─────────────────────

def _multi_pid_pair(raw):
    by_pid = {}
    for i, s in enumerate(raw["signals"]):
        by_pid.setdefault(s["obdSignal"]["pid"], []).append(i)
    return next(v for v in by_pid.values() if len(v) >= 2)


def _mut_swap_k(raw):  # k by file order: two IDs of one PID swapped
    a, b = _multi_pid_pair(raw)[:2]
    raw["signals"][a]["signalId"], raw["signals"][b]["signalId"] = (
        raw["signals"][b]["signalId"], raw["signals"][a]["signalId"])


def _mut_stage4_renumbered(raw):
    s = next(s for s in raw["signals"] if s["signalId"] == 1013)
    s["signalId"] = 1255  # PID mismatch too, but the rule set must refuse it either way


def _mut_dup_id(raw):
    raw["signals"][1]["signalId"] = raw["signals"][0]["signalId"]


def _mut_reserved_reused(raw):
    raw["reservedSignalIds"][0]["signalId"] = raw["signals"][0]["signalId"]


def _mut_ev_drops_stage4(raw):
    s = next(s for s in raw["signals"] if s["signalId"] == 1066)
    s["powertrains"] = ["ICE_GASOLINE", "ICE_DIESEL", "HYBRID"]


def _mut_campaign_bad_powertrain(raw):
    raw["defaultCampaign"]["signalsByPowertrain"]["EV"].append("Vehicle.OBD.EngineLoad")


def _mut_campaign_name(raw):
    raw["defaultCampaign"]["name"] = "cms-obd-heartbeat"


def _mut_scaling_zero(raw):
    raw["signals"][0]["obdSignal"]["scaling"] = 0


def _mut_interval_zero(raw):
    raw["networkInterface"]["obdInterface"]["pidRequestIntervalSeconds"] = 0


def _mut_stage4_fqn_renamed(raw):  # review g3d1 S1: same ID, new path; only the stage-4 check sees it
    s = next(s for s in raw["signals"] if s["signalId"] == 1013)
    s["fullyQualifiedName"] = "Vehicle.OBD.SpeedX"
    for names in raw["defaultCampaign"]["signalsByPowertrain"].values():
        names[:] = ["Vehicle.OBD.SpeedX" if n == "Vehicle.OBD.Speed" else n for n in names]


def _mut_campaign_pids(raw):  # review g3d1 S4
    raw["defaultCampaign"]["pids"] = raw["defaultCampaign"]["pids"][:-1]


def _mut_campaign_pids_unsorted(raw):
    p = raw["defaultCampaign"]["pids"]
    p[0], p[1] = p[1], p[0]


def _mut_pid_17_decoders(raw):
    """Review g3d1 W1: one PID gets 17 decoders, each new row with the ID D9's formula gives it.

    New names sort after the PID's existing ones, so no existing ID moves; the 17th row's k is 16,
    whose ID (2000 + 16*PID + 16) would be the next PID's k = 0. Only the k < 16 rules catch it.
    """
    by_pid = {}
    for s in raw["signals"]:
        by_pid.setdefault(s["obdSignal"]["pid"], []).append(s)
    for r in raw["reservedSignalIds"]:
        by_pid.setdefault(ob.pid_of_id(r["signalId"]), []).append(r)
    used = {s["signalId"] for s in raw["signals"]} | {r["signalId"] for r in raw["reservedSignalIds"]}
    pid = next(p for p, rows in sorted(by_pid.items())
               if 1 < len(rows) < 16 and p < 255 and 2000 + 16 * p + 16 not in used)
    template = next(s for s in by_pid[pid] if "obdSignal" in s)
    for k in range(len(by_pid[pid]), 17):
        row = copy.deepcopy(template)
        row["fweName"] = f"zzzz-mutant-{k:02d}"
        row["fullyQualifiedName"] = f"Vehicle.CMS.OBD.ZzzzMutant{k:02d}"
        row["class"] = "EXTENSION"
        row["signalId"] = 2000 + 16 * pid + k
        raw["signals"].append(row)


def _mut_ext_path(raw):
    s = next(s for s in raw["signals"] if s["class"] == "EXTENSION")
    s["fullyQualifiedName"] = s["fullyQualifiedName"].replace("Vehicle.CMS.OBD.", "Vehicle.OBD.")


@pytest.mark.parametrize("mutate", [
    _mut_swap_k, _mut_stage4_renumbered, _mut_dup_id, _mut_reserved_reused, _mut_ev_drops_stage4,
    _mut_campaign_bad_powertrain, _mut_campaign_name, _mut_scaling_zero, _mut_interval_zero, _mut_ext_path,
    _mut_stage4_fqn_renamed, _mut_campaign_pids, _mut_campaign_pids_unsorted, _mut_pid_17_decoders,
])
def test_mutated_block_is_refused(mutate):
    raw = copy.deepcopy(_raw())
    mutate(raw)
    with pytest.raises(ob.BlockError):
        ob.validate(raw)


def test_is_obd_signal_id_covers_both_ranges():
    assert ob.is_obd_signal_id(1000) and ob.is_obd_signal_id(1255)
    assert ob.is_obd_signal_id(2000) and ob.is_obd_signal_id(6095)
    assert not ob.is_obd_signal_id(999) and not ob.is_obd_signal_id(1256)
    assert not ob.is_obd_signal_id(1350) and not ob.is_obd_signal_id(1999) and not ob.is_obd_signal_id(6096)


def test_notice_names_the_block_and_licence():
    notice = (REPO / "NOTICE").read_text(encoding="utf-8")
    assert "deployment/config/obd/obd_default_block.json" in notice
    assert "deployment/config/obd/LICENSE" in notice
    assert (REPO / "deployment" / "config" / "obd" / "LICENSE").read_text().lstrip().startswith("Apache License")
