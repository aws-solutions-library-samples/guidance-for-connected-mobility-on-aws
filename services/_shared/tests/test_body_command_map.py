"""Drift and clash guard for `services/_shared/body_command_map.json`.

WHY THIS TEST EXISTS
--------------------
The body-command map (spec `2026-12-10-one-cloud-connection-per-car` § "Command
map (D3)") is read by the decoder-manifest seed, the commands catalog, the SDV
extension build and the CAN responder. A duplicate signal ID or CAN ID, a CAN ID
on top of a telemetry frame or the OBD/UDS range, or a command the simulator
accepts but the map lacks, breaks commands on the car with no error in the cloud.
The rules and ranges come from `research/check_command_map.py` (T1.7); this file
re-implements them against the committed map so they run in CI.

Sources are parsed, not hard-coded: the simulator's command names
(`_ACTUATOR_MAP`, `_TRANSIENT_ACTUATORS`), the DBC `BO_` IDs and the signal
catalog. Each parsed source is asserted non-empty so a parse miss cannot make a
clash check pass vacuously.
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[2]
_SERVICES_ROOT = _REPO_ROOT / "services"
if str(_SERVICES_ROOT) not in sys.path:
    sys.path.insert(0, str(_SERVICES_ROOT))

from _shared import body_command_map as bcm  # noqa: E402

SIMULATOR = _SERVICES_ROOT / "simulation" / "realtime_telemetry_simulator.py"
DBC = _SERVICES_ROOT / "simulation" / "can" / "cms-fleet.dbc"
CATALOG = _REPO_ROOT / "deployment" / "scripts" / "signal_catalog_seed.json"

SIGNAL_ID_BLOCK = range(1500, 1532)
CAN_ID_BLOCK = range(0x300, 0x340)
OBD_UDS_IDS = {0x7DF} | set(range(0x7E0, 0x7F0))
CANFD_MAX_DLEN = 64


@pytest.fixture(scope="module")
def rows():
    return bcm.load()


def _dups(seq):
    return {x for x in seq if list(seq).count(x) > 1}


# ── parsed sources ──────────────────────────────────────────────────────────

def _simulator_command_names() -> set[str]:
    """`_ACTUATOR_MAP` keys + `_TRANSIENT_ACTUATORS` + `request_stored_data_upload`, by AST."""
    tree = ast.parse(SIMULATOR.read_text())
    found: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id in ("_ACTUATOR_MAP", "_TRANSIENT_ACTUATORS"):
                if isinstance(node.value, ast.Dict):
                    found[t.id] = {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
                elif isinstance(node.value, ast.Set):
                    found[t.id] = {e.value for e in node.value.elts if isinstance(e, ast.Constant)}
    assert set(found) == {"_ACTUATOR_MAP", "_TRANSIENT_ACTUATORS"}, f"simulator parse found {sorted(found)}"
    assert found["_ACTUATOR_MAP"] and found["_TRANSIENT_ACTUATORS"], "simulator command sets parsed empty"
    # request_stored_data_upload is handled by its own branch, not the maps; require it exists by name.
    assert "'request_stored_data_upload'" in SIMULATOR.read_text() or \
        '"request_stored_data_upload"' in SIMULATOR.read_text(), "simulator no longer handles request_stored_data_upload"
    return found["_ACTUATOR_MAP"] | found["_TRANSIENT_ACTUATORS"] | {"request_stored_data_upload"}


def _dbc_ids() -> set[int]:
    ids = {int(m.group(1)) & 0x1FFFFFFF for m in re.finditer(r"^BO_\s+(\d+)\s", DBC.read_text(), re.M)}
    assert ids, "DBC BO_ IDs parsed empty"
    return ids


def _catalog() -> tuple[set[int], set[str]]:
    data = json.loads(CATALOG.read_text())
    ids = {int(r["signal_id"]) for r in data if str(r.get("signal_id", "")).strip()}
    paths = {r["vss_path"] for r in data if r.get("vss_path")}
    assert ids and paths, "signal catalog parsed empty"
    return ids, paths


# ── file shape ──────────────────────────────────────────────────────────────

def test_top_level_fields():
    doc = bcm.load_file()
    assert doc["interfaceId"] == "CMS_BODY_CMD"
    assert doc["interfaceType"] == "cmsCanCommandInterface"
    assert doc["reasonCodes"] == {"notSupported": 8, "argumentOutOfRange": 12, "preconditionFailed": 1}
    assert doc["maxReasonTextBytes"] == 45


def test_load_rejects_bad_file(tmp_path):
    good = json.loads(bcm.MAP_PATH.read_text())
    bad_row = json.loads(json.dumps(good))
    del bad_row["rows"][0]["signalId"]
    bad_arg = json.loads(json.dumps(good))
    bad_arg["rows"][-1]["argument"] = None
    bool_id = json.loads(json.dumps(good))
    bool_id["rows"][0]["signalId"] = True
    for i, doc in enumerate((bad_row, bad_arg, bool_id, {"rows": []})):
        p = tmp_path / f"bad{i}.json"
        p.write_text(json.dumps(doc))
        with pytest.raises(ValueError):
            bcm.load_file(p)
    p = tmp_path / "notjson.json"
    p.write_text("{")
    with pytest.raises(ValueError):
        bcm.load_file(p)


def test_types_and_arguments(rows):
    for r in rows:
        if r.name == "request_stored_data_upload":
            assert (r.fwe_type, r.arg_min, r.arg_max, r.kind) == ("INT32", 1, 86400, "upload")
        else:
            assert (r.fwe_type, r.arg_min, r.arg_max) == ("BOOLEAN", None, None), r.name


def test_honk_horn_has_no_counterpart(rows):
    assert {r.name for r in rows if r.vss_counterpart is None} == {"honk_horn"}


# ── uniqueness ──────────────────────────────────────────────────────────────

def test_names_and_aliases_unique(rows):
    handles = [r.name for r in rows] + [a for r in rows for a in r.aliases]
    assert _dups(handles) == set()


def test_signal_ids_unique(rows):
    assert _dups([r.signal_id for r in rows]) == set()


def test_fqns_unique(rows):
    assert _dups([r.fqn for r in rows]) == set()


def test_can_ids_unique(rows):
    assert _dups([c for r in rows for c in (r.can_request_id, r.can_response_id)]) == set()


# ── ranges and pairing ──────────────────────────────────────────────────────

def test_signal_ids_in_block(rows):
    assert {r.name for r in rows if r.signal_id not in SIGNAL_ID_BLOCK} == set()


def test_can_ids_in_block_and_11_bit(rows):
    bad = {r.name for r in rows for c in (r.can_request_id, r.can_response_id)
           if c not in CAN_ID_BLOCK or c > 0x7FF}
    assert bad == set()


def test_can_pairs_even_and_plus_one(rows):
    bad = {r.name for r in rows
           if r.can_request_id % 2 or r.can_response_id != r.can_request_id + 1}
    assert bad == set()


def test_custom_decoder_equals_fqn(rows):
    assert {r.name for r in rows if r.custom_decoder != r.fqn} == set()


def test_fqn_prefix(rows):
    assert {r.name for r in rows if not r.fqn.startswith("Vehicle.CMS.Command.")} == set()


def test_request_bytes_fit_canfd(rows):
    sizes = {r.name: bcm.request_bytes(r) for r in rows}
    assert {n for n, s in sizes.items() if s > CANFD_MAX_DLEN} == set()
    assert set(sizes.values()) == {30, 33}


# ── against the simulator ───────────────────────────────────────────────────

def test_simulator_names_resolve_and_match(rows):
    sim = _simulator_command_names()
    assert {n for n in sim if bcm.by_name(n) is None} == set()
    handles = {r.name for r in rows} | {a for r in rows for a in r.aliases}
    assert handles == sim
    assert bcm.by_name("trunk_lock") is bcm.by_name("lock_trunk")
    assert bcm.by_name("not_a_command") is None


# ── clash checks ────────────────────────────────────────────────────────────

def test_no_can_clash_with_dbc_or_obd_uds(rows):
    can = {c for r in rows for c in (r.can_request_id, r.can_response_id)}
    assert can & _dbc_ids() == set()
    assert can & OBD_UDS_IDS == set()


def test_no_signal_id_or_fqn_in_catalog(rows):
    ids, paths = _catalog()
    assert {r.signal_id for r in rows} & ids == set()
    assert {r.fqn for r in rows} & paths == set()


# ── row count and VSS counterparts ──────────────────────────────────────────

def test_row_count(rows):
    assert len(rows) == 14


def test_vss_counterpart_ids_in_catalog(rows):
    # IDs only: the counterpart paths are VSS 6.1 paths, which differ from this catalog's paths.
    ids, _ = _catalog()
    counterparts = {r.name: r.vss_counterpart.signal_id for r in rows if r.vss_counterpart is not None}
    assert len(counterparts) == len(rows) - 1
    assert {n for n, sid in counterparts.items() if sid not in ids} == set()
