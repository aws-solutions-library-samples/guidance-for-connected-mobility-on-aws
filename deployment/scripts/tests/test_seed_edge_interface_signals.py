# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
T3.2b (spec 2026-12-02-fwe-edge-interfaces, D3, D7 and D6):
seed_edge_interface_signals.py — OBD (the default OBD block's 238 signals, VSS 6.1 D9: IDs 1000-1255 and
2000-6095), SOME/IP sensors (IDs 1300-1330), SOME/IP actuators
(IDs 1331-1337, T12.1, D10), StoredDataUploadRequest (ID 1350).

No AWS; all DDB access goes through FakeDdb / FakeSession.

Mutants tested (each must fail a test):
  - OBD row with startByte dropped                 → test_obd_payloads_are_the_blocks
  - SOME/IP row on interface NAMED_SIGNAL           → test_someip_rows_use_someip_interface
  - StoredDataUploadRequest on ID 324               → test_all_ids_in_range_and_unique
  - conditional put without its condition           → test_seed_writes_are_conditional
  Added by the architect: the generator-readiness guard removed →
  test_apply_refuses_with_todays_generator; SOME/IP list drifting from FWE's files →
  test_someip_sensors_match_fwe_files; a PID missing from the seed →
  test_obd_pids_match_the_simulator; a wrong catalog unit → test_obd_units_match_fwe.
  D1.2 (VSS 6.1 Group 3D.1): range update made a whole-row put → test_range_added_by_conditional_update;
  1050's payload without isSigned (old fixture) → test_obd_payloads_are_the_blocks.
"""
from __future__ import annotations

import ast
import base64
import json
import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
import zstandard

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "../../.."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import seed_edge_interface_signals as seed  # noqa: E402
import seed_diag_fault_signals as diag_seed  # noqa: E402
import fwe_model_manifest_content as fmmc  # noqa: E402

_LIB_DIR = os.path.join(_SCRIPTS_DIR, "_lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
import decoder_rows as dr  # noqa: E402
import obd_block  # noqa: E402


def _snapshot_item(row):
    """seed_signal_catalog.snapshot_item: the DDB item a clean deploy writes for one signal_catalog_seed.json row.

    The module opens a boto3 session at import unless --dry-run is in argv; import it with --dry-run so no
    profile is needed. A test that needs its write path monkeypatches DRY_RUN/dynamodb itself."""
    if "seed_signal_catalog" not in sys.modules:
        saved = sys.argv
        sys.argv = [*saved, "--dry-run"]
        try:
            import seed_signal_catalog  # noqa: F401, PLC0415
        finally:
            sys.argv = saved
    return sys.modules["seed_signal_catalog"].snapshot_item(row)

_BLOCK = obd_block.load_block()
_BLOCK_BY_FQN = {s["fullyQualifiedName"]: s for s in _BLOCK["signals"]}
_N_EDGE_NON_OBD = 39  # 31 SOME/IP sensors + 7 actuators + StoredDataUploadRequest, in every model


def _expected_writes():
    """Rows a first apply writes: one catalog row per signal, plus per model the block rows its
    powertrain keeps (D9 powertrain filter) and the 39 always-kept edge rows."""
    config = fmmc.load_config()
    n_catalog = len(_BLOCK["signals"]) + _N_EDGE_NON_OBD
    return n_catalog + sum(
        len(obd_block.signals_for_powertrain(_BLOCK, spec["powertrain"])) + _N_EDGE_NON_OBD
        for spec in config["models"].values()
    )

_STAGE, _REGION = "staging", "us-west-2"
# The 2026-12-02 capture's rows are historical (v0.5.x data). _base_ddb places them in every configured model partition,
# where seed() reads its candidates and conflict rows (retire spec D4); it never reads the retired baseline partition.
# T2.4b: per-model pks; a non-EV model receives all edge rows including all 10 OBD PIDs. The tamper tests used the
# Azimuth until it went EV (critical events stage 2 T5.1); the Mistral (ICE_GASOLINE) is the non-EV partition now.
_NON_EV_PK = "DECODER#meridian-mistral-v1#1"
# historical decoder rows captured from a v0.5.x deployment (retire spec D9)
_FIXTURE = os.path.join(_HERE, "fixtures", "decoder_rows_captured_2026_12_02.json")
_OBD_FIXTURE = os.path.join(
    _REPO_ROOT, "services", "simulation", "tests", "fixtures", "fwe_obd_decoders_subset.json"
)
_DBC_PATH = os.path.join(_REPO_ROOT, "services", "simulation", "can", "cms-fleet.dbc")
_EDGE_FIXTURE = os.path.join(_HERE, "fixtures", "fwe_edge_nodes_subset.json")


class _ReadyGenerator:
    """A generator that carries every planned row (what T3.1 must provide)."""

    _SOMEIP_PTYPE_MAP = {"BOOLEAN": 1, "INT32": 8, "INT64": 9, "FLOAT": 10, "DOUBLE": 11, "STRING": 12}

    @staticmethod
    def custom_rows_from_items(rows, _ids):
        return [(r["fullyQualifiedName"], r["signalId"], r["interfaceId"],
                 r.get("customDecodingId") or r["fullyQualifiedName"],
                 _ReadyGenerator._SOMEIP_PTYPE_MAP[r.get("dataType", "STRING")])
                for r in rows if r.get("signalDecoderType") == "CUSTOM_DECODING_SIGNAL"]

    @staticmethod
    def obd_rows_from_items(rows, _ids):
        return [(r["fullyQualifiedName"],) for r in rows if r.get("signalDecoderType") == "OBD_SIGNAL"]


def todays_generator(test):
    """Run this test against the real generate_decoder_manifest (no readiness stand-in)."""
    test._todays_generator = True
    return test


@pytest.fixture(autouse=True)
def _generator_ready(request, monkeypatch):
    """Apply-path tests run against a generator that can carry the rows; the readiness tests
    opt out with @todays_generator."""
    if not getattr(request.function, "_todays_generator", False):
        monkeypatch.setattr(seed, "_generator", lambda: _ReadyGenerator)


# ── fakes ─────────────────────────────────────────────────────────────────

class FakeTable:
    def __init__(self, key_names):
        self.key_names = key_names
        self.items = {}
        self.puts = []

    def _key(self, item):
        return tuple(item[k] for k in self.key_names)

    def put_item(self, Item, ConditionExpression=None):
        if ConditionExpression is not None and self._key(Item) in self.items:
            raise RuntimeError("ConditionalCheckFailedException")
        self.items[self._key(Item)] = dict(Item)
        self.puts.append(dict(Item))

    def update_item(self, Key, UpdateExpression, ConditionExpression=None, ExpressionAttributeValues=None):
        """Only the seeder's range SET: ``SET a = :x, b = :y`` under ``attribute_not_exists`` conditions."""
        self.updates = getattr(self, "updates", [])
        self.updates.append({"Key": dict(Key), "UpdateExpression": UpdateExpression,
                             "ConditionExpression": ConditionExpression,
                             "ExpressionAttributeValues": dict(ExpressionAttributeValues or {})})
        it = self.items.get(self._key(Key))
        if it is None:
            raise RuntimeError("update of an absent item")
        if ConditionExpression:
            import re
            for attr in re.findall(r"attribute_not_exists\((\w+)\)", ConditionExpression):
                if attr in it:
                    raise RuntimeError("ConditionalCheckFailedException")
        assert UpdateExpression.startswith("SET ")
        for part in UpdateExpression[4:].split(","):
            attr, val = (x.strip() for x in part.split("="))
            it[attr] = ExpressionAttributeValues[val]

    def get_item(self, Key):
        it = self.items.get(self._key(Key))
        return {"Item": dict(it)} if it else {}

    def query(self, KeyConditionExpression, ExpressionAttributeValues, **_):
        pk = ExpressionAttributeValues[":pk"]
        prefix = ExpressionAttributeValues.get(":prefix", "")
        return {"Items": [dict(i) for i in self.items.values()
                          if i.get("pk") == pk and i.get("sk", "").startswith(prefix)]}

    def scan(self, **_):
        return {"Items": [dict(i) for i in self.items.values()]}


class FakeDdb:
    def __init__(self):
        self.tables = {
            f"cms-{_STAGE}-decoder-manifest": FakeTable(("pk", "sk")),
            f"cms-{_STAGE}-signal-catalog":   FakeTable(("signal_group", "signal_name")),
        }

    def Table(self, name):
        return self.tables[name]

    @property
    def decoder(self):
        return self.tables[f"cms-{_STAGE}-decoder-manifest"]

    @property
    def catalog(self):
        return self.tables[f"cms-{_STAGE}-signal-catalog"]


class FakeSession:
    def __init__(self, ddb):
        self.ddb = ddb

    def resource(self, *_a, **_k):
        return self.ddb

    def client(self, *_a, **_k):
        return MagicMock()


def _payload(params: dict) -> str:
    return base64.b64encode(
        zstandard.ZstdCompressor().compress(json.dumps(params).encode())
    ).decode()


def _decode_payload(item: dict) -> dict:
    raw = item.get("signalDecoderPayload")
    if raw is None:
        return {}
    return json.loads(zstandard.ZstdDecompressor().decompress(base64.b64decode(raw)))


# ── base DDB with today's fixture rows ────────────────────────────────────

def _model_pks():
    return [f"DECODER#{spec['decoderManifestRef']}#{seed.DECODER_VERSION}"
            for spec in fmmc.load_config()["models"].values()]


def _base_ddb():
    """FakeDdb with the existing 262 CAN + 9 UDS decoder rows in every model partition, and their catalog IDs."""
    fx = json.load(open(_FIXTURE))
    ddb = FakeDdb()
    for pk, r in ((pk, r) for pk in _model_pks() for r in fx["decoderRows"]):
        ddb.decoder.put_item(Item={
            "pk": pk, "sk": f"SIGNAL_DECODER#{r['fullyQualifiedName']}",
            "fullyQualifiedName": r["fullyQualifiedName"],
            "signalId": Decimal(r["signalId"]),
            "interfaceId": r["interfaceId"],
            "signalDecoderType": r["signalDecoderType"],
            "signalDecoderPayloadType": "COMPRESSED_ZSTD",
            "signalDecoderPayload": _payload(r["canParams"]),
        })
    for i, (path, sid) in enumerate(fx["catalogIds"].items()):
        ddb.catalog.put_item(Item={
            "signal_group": "g", "signal_name": f"s{i}",
            "vss_path": path, "signal_id": Decimal(sid),
        })
    return ddb



@pytest.mark.parametrize("body_commands", [False, True])
def test_no_row_written_outside_the_model_partitions(body_commands):
    """seed() writes decoder rows only to the configured model partitions (never the DECODER#plan#1 placeholder or a
    retired base). Mutant: a write also put under the plan rows' own pk → a pk outside the model partitions → FAIL."""
    ddb = _base_ddb()
    before = set(ddb.decoder.items)
    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False, body_commands=body_commands)
    written = {pk for (pk, _sk) in set(ddb.decoder.items) - before}
    assert written, "the seed wrote no decoder rows; the check below would pass vacuously"
    assert written - set(_model_pks()) == set()


def _seeded_ddb():
    """FakeDdb after a successful apply-seed of the edge interface rows.

    Write count (_expected_writes): per model the block rows its powertrain keeps plus 39 edge
    rows (38 SOME/IP + 1 CAN, always kept), plus 277 catalog rows once per run.
    """
    ddb = _base_ddb()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    config = fmmc.load_config()
    assert out["write"] == _expected_writes(), f"expected {_expected_writes()} writes, got {out['write']}"
    assert out["dry_run"] is False
    assert out["models"] == list(config["models"].keys())
    return ddb


# ── 1. dry-run writes nothing ──────────────────────────────────────────────

def test_dry_run_writes_nothing():
    ddb = _base_ddb()
    before_dec = len(ddb.decoder.puts)
    before_cat = len(ddb.catalog.puts)
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert out["write"] == _expected_writes()
    assert out["dry_run"] is True
    assert len(ddb.decoder.puts) == before_dec
    assert len(ddb.catalog.puts) == before_cat


# ── 2. OBD IDs in D9's ranges, the others in 1300-1350, unique ────────────

def test_all_ids_in_range_and_unique():
    items = seed.plan([], {})
    decoder_items = [it for kind, _k, it in items if kind == "decoder"]
    ids = [it["signalId"] for it in decoder_items]
    assert len(ids) == len(set(ids)), "duplicate signal IDs"
    for it in decoder_items:
        sid = it["signalId"]
        if it["signalDecoderType"] == "OBD_SIGNAL":
            assert obd_block.is_obd_signal_id(sid), f"OBD signal ID {sid} outside {obd_block.OBD_ID_RANGES}"
        else:
            assert 1300 <= sid <= 1350, f"signal ID {sid} outside 1300-1350"
    obd_ids = {it["signalId"] for it in decoder_items if it["signalDecoderType"] == "OBD_SIGNAL"}
    assert obd_ids == set(obd_block.signal_ids(_BLOCK))
    assert not obd_ids & obd_block.reserved_ids(_BLOCK)
    # MUTANT: request signal on ID 324 would fail this assertion
    assert 324 not in ids


# ── 3. no collision with diag-fault or DBC seeder rows ────────────────────

def _diag_ids_and_fqns():
    """Signal IDs and FQNs that seed_diag_fault_signals.py produces."""
    ids = list(range(300, 325))
    fqns = list(diag_seed.DIAG_SIGNAL_FQN.values()) + [diag_seed.MRET_FQN]
    return set(ids), set(fqns)


def _dbc_fqns():
    """FQNs produced by the DBC seeder (seed_decoder_and_campaign.py _SIGNAL_FQN values)."""
    tree = ast.parse(open(os.path.join(_SCRIPTS_DIR, "seed_decoder_and_campaign.py")).read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            getattr(t, "id", None) == "_SIGNAL_FQN" for t in node.targets
        ):
            return set(ast.literal_eval(node.value).values())
    raise AssertionError("_SIGNAL_FQN not found in seed_decoder_and_campaign.py")


def test_no_id_collision_with_diag_seeder():
    items = seed.plan([], {})
    our_ids = {it["signalId"] for kind, _k, it in items if kind == "decoder"}
    diag_ids, _ = _diag_ids_and_fqns()
    assert our_ids.isdisjoint(diag_ids), f"ID collision with diag seeder: {our_ids & diag_ids}"


def test_no_fqn_collision_with_diag_seeder():
    items = seed.plan([], {})
    our_fqns = {it["fullyQualifiedName"] for kind, _k, it in items if kind == "decoder"}
    _, diag_fqns = _diag_ids_and_fqns()
    assert our_fqns.isdisjoint(diag_fqns), f"FQN collision with diag seeder: {our_fqns & diag_fqns}"


def test_no_fqn_collision_with_dbc_seeder():
    items = seed.plan([], {})
    our_fqns = {it["fullyQualifiedName"] for kind, _k, it in items if kind == "decoder"}
    dbc_fqns = _dbc_fqns()
    # StoredDataUploadRequest IS the new entry — verify it's now in _SIGNAL_FQN
    assert "Vehicle.CMS.StoredDataUploadRequest" in dbc_fqns, (
        "'StoredDataUploadRequest' missing from _SIGNAL_FQN in seed_decoder_and_campaign.py"
    )
    # All other edge-interface FQNs must NOT collide with the DBC seeder's existing entries
    other_fqns = our_fqns - {"Vehicle.CMS.StoredDataUploadRequest"}
    assert other_fqns.isdisjoint(dbc_fqns - {"Vehicle.CMS.StoredDataUploadRequest"}), (
        f"FQN collision with DBC seeder: {other_fqns & dbc_fqns}"
    )


# ── 4. OBD payloads are the block's, for every block signal ──────────────

def _obd_decoder_items():
    return [it for kind, _k, it in seed.plan([], {})
            if kind == "decoder" and it.get("signalDecoderType") == "OBD_SIGNAL"]


def test_obd_payloads_are_the_blocks():
    """
    MUTANTS: drop 'startByte' from one OBD row, or build 1050's payload from FWE's file (no isSigned)
    → the decoded payload no longer equals the block row's obdSignal.
    """
    obd_items = _obd_decoder_items()
    assert len(obd_items) == len(_BLOCK["signals"]) == 238
    for it in obd_items:
        fqn = it["fullyQualifiedName"]
        assert fqn in _BLOCK_BY_FQN, f"{fqn} not in the default OBD block"
        sig = _BLOCK_BY_FQN[fqn]
        assert it["signalId"] == sig["signalId"]
        actual = _decode_payload(it)
        assert actual == sig["obdSignal"], f"OBD payload mismatch for {fqn}:\n  expected {sig['obdSignal']}\n  got {actual}"
        for field in obd_block.OBD_SIGNAL_FIELDS:
            assert field in actual, f"OBD field {field!r} missing for {fqn}"
    by_id = {it["signalId"]: _decode_payload(it) for it in obd_items}
    assert by_id[1050]["isSigned"] is True  # J1979 PID 32 is signed; FWE's file decodes it unsigned


def test_stage4_obd_payloads_unchanged_from_fwe():
    """Stage 4's ten rows keep the payload they were seeded with (FWE v1.3.5's decoders)."""
    fixture_map = json.load(open(_OBD_FIXTURE))
    fwe = {row["fullyQualifiedName"]: row["obdSignal"] for row in fixture_map["rows"]}
    by_fqn = {it["fullyQualifiedName"]: _decode_payload(it) for it in _obd_decoder_items()}
    for sid, fqn in obd_block.STAGE4_ROWS.items():
        assert by_fqn[fqn] == fwe[fqn], fqn


def test_obd_signal_ids_follow_d9():
    """1000 + PID for a PID with one decoder in the block (signals plus reserved); else 2000 + 16*PID + k."""
    per_pid = {}
    for e in _BLOCK["signals"] + _BLOCK["reservedSignalIds"]:
        per_pid.setdefault(obd_block.pid_of_id(e["signalId"]), []).append(e["fweName"])
    for it in _obd_decoder_items():
        pid = _decode_payload(it)["pid"]
        sid = it["signalId"]
        names = sorted(per_pid[pid])
        if len(names) == 1:
            assert sid == 1000 + pid, f"{it['fullyQualifiedName']}: {sid} != 1000 + {pid}"
        else:
            k = names.index(_BLOCK_BY_FQN[it["fullyQualifiedName"]]["fweName"])
            assert sid == 2000 + 16 * pid + k, f"{it['fullyQualifiedName']}: {sid} != 2000 + 16*{pid} + {k}"


def test_obd_interface_id_is_zero():
    items = seed.plan([], {})
    for kind, _k, it in items:
        if kind == "decoder" and it.get("signalDecoderType") == "OBD_SIGNAL":
            assert it["interfaceId"] == "0", f"{it['fullyQualifiedName']} has interfaceId {it['interfaceId']!r}"
    assert _BLOCK["networkInterface"]["interfaceId"] == "0"


# ── 5. exactly 38 SOME/IP decoder rows (31 sensors + 7 actuators) ─────────

def test_someip_row_count():
    items = seed.plan([], {})
    someip_items = [
        it for kind, _k, it in items
        if kind == "decoder" and it.get("interfaceId") == "SOMEIP"
    ]
    assert len(someip_items) == 38, f"expected 38 SOME/IP rows (31 sensors + 7 actuators), got {len(someip_items)}"


def test_someip_ids_are_1300_to_1337():
    items = seed.plan([], {})
    someip_ids = sorted(
        it["signalId"] for kind, _k, it in items
        if kind == "decoder" and it.get("interfaceId") == "SOMEIP"
    )
    assert someip_ids == list(range(1300, 1338)), f"SOME/IP IDs: {someip_ids}"


def test_actuator_ids_are_1331_to_1337_in_table_order():
    """IDs test: all 277 signal IDs are unique; actuators are exactly 1331-1337 in table order."""
    items = seed.plan([], {})
    decoder_items = [it for kind, _k, it in items if kind == "decoder"]
    all_ids = [it["signalId"] for it in decoder_items]
    assert len(all_ids) == len(set(all_ids)), "duplicate signal IDs in the plan"
    # actuators in table order
    act_ids = [
        it["signalId"] for kind, _k, it in items
        if kind == "decoder"
        and it.get("interfaceId") == "SOMEIP"
        and it["fullyQualifiedName"].startswith("Vehicle.actuator")
    ]
    assert act_ids == list(range(1331, 1338)), f"actuator IDs: {act_ids}"


def test_someip_rows_use_someip_interface():
    """
    MUTANT: change interfaceId to 'NAMED_SIGNAL' on a SOME/IP row →
    test_someip_row_count + this test both fail.
    """
    items = seed.plan([], {})
    for kind, _k, it in items:
        if kind == "decoder" and it.get("signalDecoderType") == "CUSTOM_DECODING_SIGNAL":
            fqn = it.get("fullyQualifiedName", "")
            if fqn.startswith("Vehicle.ExampleSomeipInterface") or fqn.startswith("Vehicle.actuator"):
                assert it["interfaceId"] == "SOMEIP", (
                    f"{fqn} has interfaceId {it['interfaceId']!r}, expected 'SOMEIP'"
                )


def test_someip_custom_decoding_id_matches_fqn():
    items = seed.plan([], {})
    for kind, _k, it in items:
        if kind == "decoder" and it.get("interfaceId") == "SOMEIP":
            assert it.get("customDecodingId") == it["fullyQualifiedName"], (
                f"customDecodingId {it.get('customDecodingId')!r} != FQN {it['fullyQualifiedName']!r}"
            )


# ── 6. StoredDataUploadRequest CAN row ───────────────────────────────────

def test_request_row_id_1350():
    items = seed.plan([], {})
    req = [it for kind, _k, it in items
           if kind == "decoder" and it.get("fullyQualifiedName") == seed.REQUEST_FQN]
    assert len(req) == 1
    assert req[0]["signalId"] == 1350


def test_request_row_matches_dbc():
    """Read the DBC directly and compare."""
    cantools = pytest.importorskip("cantools")
    db = cantools.database.load_file(_DBC_PATH)
    msg = db.get_message_by_frame_id(seed.REQUEST_FRAME_ID)
    sigs = {s.name: s for s in msg.signals}
    s = sigs[seed.REQUEST_DBC_SIGNAL]
    expected = {
        "messageId": seed.REQUEST_FRAME_ID,
        "startBit": s.start,
        "length": s.length,
        "factor": float(s.scale),
        "offset": float(s.offset),
        "isSigned": s.is_signed,
        "isBigEndian": s.byte_order == "big_endian",
    }
    items = seed.plan([], {})
    req = [it for kind, _k, it in items
           if kind == "decoder" and it.get("fullyQualifiedName") == seed.REQUEST_FQN]
    assert len(req) == 1
    assert _decode_payload(req[0]) == expected


# ── 7. refuse on a differing existing row ────────────────────────────────

def test_seed_refuses_a_differing_obd_row():
    """
    MUTANT: change scaling on an existing OBD row → RuntimeError("differ"), nothing written.
    T2.4b: tamper in a non-EV partition (Mistral, keeps CoolantTemperature).
    """
    ddb = _seeded_ddb()
    # Tamper with the CoolantTemperature decoder row in the Mistral's partition
    sk = "SIGNAL_DECODER#Vehicle.OBD.CoolantTemperature"
    it = ddb.decoder.items[(_NON_EV_PK, sk)]
    params = _decode_payload(it)
    params["scaling"] = 0.5  # wrong
    it["signalDecoderPayload"] = _payload(params)

    before = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == before


def test_seed_refuses_a_differing_someip_row():
    # T2.4b: tamper in a non-EV partition (Mistral).
    ddb = _seeded_ddb()
    # Tamper with a SOME/IP row: change data_type
    sk = "SIGNAL_DECODER#Vehicle.ExampleSomeipInterface.X"
    it = ddb.decoder.items[(_NON_EV_PK, sk)]
    it["dataType"] = "INT64"  # wrong

    before = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == before


# ── 8. identical rows skipped ─────────────────────────────────────────────

def test_seed_is_idempotent():
    ddb = _seeded_ddb()
    n = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    config = fmmc.load_config()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert set(out["by_partition"].values()) == {0}
    del out["by_partition"]
    assert out == {"write": 0, "same": _expected_writes(), "range": 0, "dry_run": False,
                   "models": list(config["models"].keys())}
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == n


# ── 9. conditional-put required ───────────────────────────────────────────

def test_seed_writes_are_conditional():
    """
    MUTANT: remove ConditionExpression from put_item → another writer's row
    would be silently overwritten; this test catches that by ensuring
    the race-condition path raises ConditionalCheckFailedException.
    T2.4b: race is on a per-model decoder partition row.
    """
    ddb = _base_ddb()
    real_put = ddb.decoder.put_item
    raced = {}

    def put_after_race(Item, ConditionExpression=None):
        if not raced:
            # Simulate another writer landing the same row just before us
            raced["pk"] = Item["pk"]
            raced["sk"] = Item["sk"]
            ddb.decoder.items[(Item["pk"], Item["sk"])] = dict(Item, interfaceId="other")
        return real_put(Item=Item, ConditionExpression=ConditionExpression)

    ddb.decoder.put_item = put_after_race
    with pytest.raises(RuntimeError, match="ConditionalCheckFailed"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    # The row installed by the other writer is preserved, not overwritten
    assert ddb.decoder.items[(raced["pk"], raced["sk"])]["interfaceId"] == "other"


# ── 10. plan rejects a conflicting existing decoder ID ────────────────────

def test_plan_rejects_decoder_id_conflict():
    conflict_rows = [{"signalId": Decimal(1005), "fullyQualifiedName": "Vehicle.Other.Signal"}]
    with pytest.raises(ValueError, match="1005"):
        seed.plan(conflict_rows, {})


def test_plan_rejects_catalog_fqn_conflict():
    conflict_catalog = {"Vehicle.OBD.CoolantTemperature": 999}
    with pytest.raises(ValueError, match="Vehicle.OBD.CoolantTemperature"):
        seed.plan([], conflict_catalog)


# ── 11. --apply refuses until the generator carries the rows (T3.1) ───────

@todays_generator
def test_apply_succeeds_with_todays_generator():
    """T3.1 implemented: the real generator now carries every planned row; --apply succeeds."""
    ddb = _base_ddb()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert out["write"] == _expected_writes()
    assert out["dry_run"] is False


@todays_generator
def test_dry_run_does_not_report_refusal(capsys):
    """T3.1 implemented: the real generator carries the rows; dry-run no longer reports a refusal."""
    ddb = _base_ddb()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert out["write"] == _expected_writes()
    assert "--apply would refuse" not in capsys.readouterr().out


def test_guard_names_each_missing_capability():
    items = seed.plan([], {})

    class NoObd:
        custom_rows_from_items = staticmethod(_ReadyGenerator.custom_rows_from_items)

    with pytest.raises(RuntimeError, match="obd_rows_from_items"):
        seed.check_generator_carries(items, {}, gen=NoObd)
    seed.check_generator_carries(items, {}, gen=_ReadyGenerator)  # no raise


# ── 12. pinned against FWE's files and the simulator ─────────────────────

def test_someip_sensors_match_fwe_files():
    fx = json.load(open(_EDGE_FIXTURE))
    want = [(r["fullyQualifiedName"], r["customDecodingId"], r["dataType"]) for r in fx["someipSensors"]]
    assert list(seed._SOMEIP_SENSORS) == want


def test_someip_actuators_match_fixture():
    """Seed's actuator decoder rows equal the fixture's someipActuators list (fqn, cid, dataType).

    Also verifies against FWE source files if present (skipped when /tmp/fwe is absent).
    """
    fx = json.load(open(_EDGE_FIXTURE))
    want = [(r["fullyQualifiedName"], r["customDecodingId"], r["dataType"]) for r in fx["someipActuators"]]
    # Seed's actuator tuples: (fqn, signal_id, data_type, ...) — cid = fqn for all actuators
    got = [(fqn, fqn, dt) for fqn, _sid, dt, *_ in seed._SOMEIP_ACTUATORS]
    assert got == want

    _FWE_NODES = "/tmp/fwe/tools/cloud/custom-nodes-someip.json"
    _FWE_DECODERS = "/tmp/fwe/tools/cloud/custom-decoders-someip.json"
    if not (os.path.exists(_FWE_NODES) and os.path.exists(_FWE_DECODERS)):
        pytest.skip("FWE source files not present at /tmp/fwe")

    # Build fqn→dataType from custom-nodes-someip.json (actuator entries)
    nodes = json.load(open(_FWE_NODES))
    dt_by_fqn = {item["actuator"]["fullyQualifiedName"]: item["actuator"]["dataType"]
                 for item in nodes if "actuator" in item}
    # Build fqn→cid from custom-decoders-someip.json (actuator entries)
    decoders = json.load(open(_FWE_DECODERS))
    cid_by_fqn = {r["fullyQualifiedName"]: r["customDecodingSignal"]["id"]
                  for r in decoders if "actuator" in r["fullyQualifiedName"]}
    # Compare fixture against FWE source
    for entry in fx["someipActuators"]:
        fqn = entry["fullyQualifiedName"]
        assert entry["customDecodingId"] == cid_by_fqn[fqn], f"cid mismatch for {fqn}"
        assert entry["dataType"] == dt_by_fqn.get(fqn), f"dataType mismatch for {fqn}"


@todays_generator
def test_generator_carries_all_seven_actuators_with_correct_primitive_types():
    """MUST 2: custom_rows_from_items maps FLOAT→10, plus verifies all 7 actuator primitive types.

    Expected primitive types by table order: INT32=8, INT64=9, BOOLEAN=1, FLOAT=10, DOUBLE=11, STRING=12, INT32=8.
    M3 mutant: drop FLOAT from _SOMEIP_PTYPE_MAP → raises RuntimeError before returning.
    The generator reads the decoder row's dataType (M1 here); M4 (the catalog row's signalType) is caught by the
    catalog snapshot test and services/commands' table-parity test.
    """
    import generate_decoder_manifest as gen  # noqa: PLC0415
    # Build decoder items for the 7 actuators
    items = seed.plan([], {})
    catalog_ids = {it["vss_path"]: it["signal_id"] for kind, _k, it in items if kind == "catalog"}
    decoder_items = [it for kind, _k, it in items if kind == "decoder"]
    rows = gen.custom_rows_from_items(decoder_items, catalog_ids)
    # Filter to actuators only (1331-1337) sorted by signal_id
    act_rows = sorted(
        (r for r in rows if 1331 <= r[1] <= 1337),
        key=lambda r: r[1],
    )
    assert len(act_rows) == 7, f"expected 7 actuator rows, got {len(act_rows)}"
    expected_ptypes = [8, 9, 1, 10, 11, 12, 8]
    actual_ptypes = [r[4] for r in act_rows]
    assert actual_ptypes == expected_ptypes, (
        f"primitive types mismatch\n  expected: {expected_ptypes}\n  got:      {actual_ptypes}"
    )


def test_obd_pids_cover_the_simulators():
    """Every PID the simulated ECU answers has a block row with its path (the catalog carries what real
    cars answer, user 2026-12-03; the block is a superset of the simulator)."""
    sys.path.insert(0, os.path.join(_REPO_ROOT, "services", "simulation"))
    import obd_pids
    planned = {it["fullyQualifiedName"]: _decode_payload(it)["pid"] for it in _obd_decoder_items()}
    for pid, spec in obd_pids.PIDS.items():
        assert planned.get(spec.name) == pid, (hex(pid), spec.name)


def test_obd_units_match_fwe():
    """Stage 4's ten units stay FWE's obd-nodes.json units in the catalog's notation; every OBD catalog row
    carries its block row's unit, data type and range."""
    fwe_to_catalog = {"percent": "%", "celsius": "°C", "rpm": "rpm", "km/h": "km/h", "V": "V"}
    fx = json.load(open(_EDGE_FIXTURE))
    stage4 = {f: fwe_to_catalog[u] for f, u in fx["obdUnits"].items()}
    assert set(stage4) == set(obd_block.STAGE4_ROWS.values())
    n = 0
    for kind, _k, it in seed.plan([], {}):
        if kind == "catalog" and it["source"] == "fwe-obd":
            sig = _BLOCK_BY_FQN[it["vss_path"]]
            assert (it["unit"], it["data_type"], it["min_value"], it["max_value"]) == (
                sig["unit"], sig["dataType"], Decimal(sig["min"]), Decimal(sig["max"]))
            assert "json_field" not in it
            if it["vss_path"] in stage4:
                assert it["unit"] == stage4[it["vss_path"]]
            n += 1
    assert n == 238


def test_catalog_data_types_use_the_catalog_vocabulary():
    items = seed.plan([], {})
    types = {it["data_type"] for kind, _k, it in items if kind == "catalog"}
    assert types <= {"boolean", "float", "integer", "string"}


def test_catalog_rows_match_the_catalog_seed_snapshot():
    """signal_catalog_seed.json (what seed_signal_catalog.py writes on a clean deploy) carries the
    same 277 catalog rows. Both sides compared as DDB stores them: the snapshot row through
    seed_signal_catalog.snapshot_item (Number fields → Decimal), so a String range in the plan fails (review g3d1 C1)."""
    rows = {r.get("vss_path"): r for r in json.load(open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")))}
    for kind, _k, it in seed.plan([], {}):
        if kind == "catalog":
            assert it["vss_path"] in rows, it["vss_path"]
            stored = _snapshot_item(rows[it["vss_path"]])
            assert stored == it, it["vss_path"]
            assert {k: type(v) for k, v in stored.items() if k in seed.RANGE_FIELDS} == {
                k: type(v) for k, v in it.items() if k in seed.RANGE_FIELDS}, it["vss_path"]


def test_clean_deploy_catalog_seeded_first_is_identical():
    """Review g3d1 C1: on a clean deploy seed_signal_catalog.py writes signal_catalog_seed.json first, then this seeder
    runs. With the catalog holding the snapshot exactly as that loader converts it, no catalog row differs, nothing
    is written to the catalog and no range is added. Fails if plan() or the range SET uses String ranges."""
    ddb = _base_ddb()
    # A clean deploy's catalog is the snapshot alone: the fixture's catalog IDs are a 2026-12-02 (pre-D10) capture,
    # which gives retired 174 the path the snapshot gives 175 (spec D10, Group 3D.2a D2.1).
    ddb.catalog.items.clear()
    ddb.catalog.puts.clear()
    for row in json.load(open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json"))):
        ddb.catalog.put_item(Item=_snapshot_item(row))
    planned = [it for kind, _k, it in seed.plan([], {}) if kind == "catalog"]
    obd = [it for it in planned if it["source"] == "fwe-obd"]
    assert len(obd) == 238
    differ = [it["vss_path"] for it in planned
              if not seed._same(ddb.catalog.items[(it["signal_group"], it["signal_name"])], it)]
    assert differ == [], f"{len(differ)} catalog rows differ, e.g. {differ[:3]}"
    for v in ("65.535", "-40", "16383.75"):
        assert any(it["max_value"] == Decimal(v) or it["min_value"] == Decimal(v) for it in obd), v

    catalog_puts = len(ddb.catalog.puts)
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert out["range"] == 0
    assert out["same"] >= len(planned)
    assert len(ddb.catalog.puts) == catalog_puts and not getattr(ddb.catalog, "updates", [])
    # Every planned catalog row is already there, so the only writes are the per-model decoder rows.
    config = fmmc.load_config()
    assert out["write"] == _expected_writes() - len(planned)
    assert out["write"] == sum(len(obd_block.signals_for_powertrain(_BLOCK, s["powertrain"])) + _N_EDGE_NON_OBD
                               for s in config["models"].values())


def test_snapshot_item_converts_ranges_to_numbers():
    """The conversion the C1 test relies on is seed_signal_catalog's: range strings become Decimal."""
    item = _snapshot_item({"signal_id": "1050", "min_value": "-40", "max_value": "16383.75", "unit": "", "x": None})
    assert item == {"signal_id": Decimal(1050), "min_value": Decimal(-40), "max_value": Decimal("16383.75"), "unit": ""}


def test_plan_rejects_a_catalog_path_owning_a_planned_id():
    """Another catalog path on one of our IDs (review Groups 2-3 cycle 1): refuse, write nothing."""
    with pytest.raises(ValueError, match="1350"):
        seed.plan([], {"Vehicle.Other.Thing": 1350})


def test_apply_writes_nothing_when_a_catalog_path_owns_a_planned_id():
    ddb = _base_ddb()
    ddb.catalog.put_item(Item={"signal_group": "x", "signal_name": "Thing",
                               "vss_path": "Vehicle.Other.Thing", "signal_id": Decimal(1350)})
    before = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(ValueError, match="already belongs"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == before


def test_new_catalog_rows_attribute_by_group_not_by_a_dbc_name_match():
    """OBD rows → GW and SOME/IP rows → TCU through their group (none is on CAN); the request
    signal → TCU through frame 458's CONN node. A bare OBD name like "FuelLevel" would be
    credited to a CAN node (review Groups 2-3 cycle 1)."""
    sys.path.insert(0, os.path.join(_REPO_ROOT, "services", "simulation"))
    import signal_attribution as sa
    dbc = sa.parse_dbc(_DBC_PATH)
    got = {}
    for kind, _k, it in seed.plan([], {}):
        if kind == "catalog":
            a = sa.attribute_signal(it, dbc)
            got.setdefault(it["source"], set()).add((a.model_ecu, a.provenance))
    assert got == {
        "fwe-obd": {("GW", "signal_group")},
        "fwe-someip": {("TCU", "signal_group")},
        "can-dbc": {("TCU", "dbc_node")},
    }


# ── 13. StoredDataUploadRequest catalog row carries actuator.commandName (T7.1) ──

def test_request_catalog_row_has_actuator_command_name():
    """T7.1: the request signal's catalog row must carry actuator.commandName so
    _send_command's catalog lookup resolves signal 1350 for request_stored_data_upload.

    MUTANT: remove the actuator field → catalog lookup fails and the command cannot
    find signal 1350 by commandName.
    """
    items = seed.plan([], {})
    req_catalog = [
        it for kind, _k, it in items
        if kind == "catalog" and it.get("vss_path") == seed.REQUEST_FQN
    ]
    assert len(req_catalog) == 1, "exactly one catalog row for the request signal"
    act = req_catalog[0].get("actuator")
    assert isinstance(act, dict), f"actuator must be a dict, got {act!r}"
    assert act.get("commandName") == "request_stored_data_upload", (
        f"actuator.commandName must be 'request_stored_data_upload', got {act!r}"
    )


def test_request_catalog_seed_snapshot_has_actuator_command_name():
    """signal_catalog_seed.json must carry the actuator field for the request signal.

    test_catalog_rows_match_the_catalog_seed_snapshot verifies that the seed
    produces rows matching the snapshot; this test ensures the snapshot itself
    has the actuator field (a snapshot without it would cause the catalog lookup
    in _send_command to miss signal 1350).
    """
    rows = {r.get("vss_path"): r for r in json.load(open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")))}
    row = rows.get(seed.REQUEST_FQN)
    assert row is not None, f"{seed.REQUEST_FQN!r} not found in signal_catalog_seed.json"
    act = row.get("actuator")
    assert isinstance(act, dict), f"snapshot actuator must be a dict, got {act!r}"
    assert act.get("commandName") == "request_stored_data_upload", (
        f"snapshot actuator.commandName must be 'request_stored_data_upload', got {act!r}"
    )


# ── 14. Every actuator row in signal_catalog_seed.json has label/category/valueType (W3) ──

def test_all_actuator_rows_have_label_category_value_type():
    """W3: every actuator row in signal_catalog_seed.json has non-empty label, category, valueType.

    Without these fields _get_catalog emits label: null, category: 'other', valueType: 'boolean',
    and RemoteCommandsPanel renders an unlabeled row with On/Off buttons — unusable for integer commands.
    iOS CommandCatalogEntry.label is non-optional, so a null label breaks catalog decoding for
    non-driver-self callers.

    MUTANT target: label removed from the 1350 row → this test fails.
    """
    catalog_path = os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")
    rows = json.load(open(catalog_path))
    errors = []
    for row in rows:
        act = row.get("actuator")
        if not isinstance(act, dict):
            continue  # not an actuator row
        sid = row.get("signal_id", "?")
        name = row.get("signal_name", "?")
        if not act.get("label"):
            errors.append(f"signal_id={sid} ({name}): missing or empty 'label'")
        if not act.get("category"):
            errors.append(f"signal_id={sid} ({name}): missing or empty 'category'")
        if not act.get("valueType"):
            errors.append(f"signal_id={sid} ({name}): missing or empty 'valueType'")
    assert not errors, "Actuator rows missing required UI fields:\n" + "\n".join(errors)


# ── 15. Every actuator row's min/max/responseTimeout, when present, is a string (W2) ──

def test_all_actuator_min_max_response_timeout_are_strings():
    """W2 (cycle 2): min, max and responseTimeout in every actuator row must be strings.

    iOS CommandCatalogEntry.min/max are String? — a numeric JSON value makes Swift throw
    typeMismatch and breaks catalog decoding for non-driver-self callers, losing the whole
    command sheet. seed_signal_catalog.py writes ints as DynamoDB N, which _resp then
    encodes as int — so the wire type mirrors what is in the JSON file.

    MUTANT target: 'min': 1 (number) in the seed JSON → this test fails.
    """
    catalog_path = os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")
    rows = json.load(open(catalog_path))
    errors = []
    for row in rows:
        act = row.get("actuator")
        if not isinstance(act, dict):
            continue
        sid = row.get("signal_id", "?")
        name = row.get("signal_name", "?")
        for field in ("min", "max", "responseTimeout"):
            val = act.get(field)
            if val is not None and not isinstance(val, str):
                errors.append(
                    f"signal_id={sid} ({name}): actuator.{field}={val!r} is {type(val).__name__}, must be str"
                )
    assert not errors, "Actuator rows with non-string min/max/responseTimeout:\n" + "\n".join(errors)


# ── T2.4b: per-model partition tests ──────────────────────────────────────

def test_ev_models_drop_non_ev_obd_rows():
    """T2.4b M-filter-off catch: each model receives exactly the block rows its powertrain keeps (D9).

    Mutants caught:
      - M-filter-off: skip signal_set → EV models get all 10 OBD rows, not 4 → FAIL
      - M-pk-static: writes to one static partition → no rows at EV model pk → FAIL
      - M-no-model-loop: no rows at any model pk → FAIL
    """
    ddb = _seeded_ddb()
    config = fmmc.load_config()

    for model_name, spec in config["models"].items():
        ref = spec["decoderManifestRef"]
        pk = f"DECODER#{ref}#{seed.DECODER_VERSION}"
        pt = spec["powertrain"]
        for sig in _BLOCK["signals"]:
            sk = f"SIGNAL_DECODER#{sig['fullyQualifiedName']}"
            present = (pk, sk) in ddb.decoder.items
            assert present == (pt in sig["powertrains"]), (
                f"{model_name} ({pt}) {'has' if present else 'lacks'} OBD {sig['signalId']} "
                f"{sig['fullyQualifiedName']}, block powertrains {sig['powertrains']}"
            )
        if pt == "EV":
            for sid in obd_block.STAGE4_EV_IDS:
                assert (pk, f"SIGNAL_DECODER#{obd_block.STAGE4_ROWS[sid]}") in ddb.decoder.items


def test_someip_rows_in_all_models():
    """T2.4b: SOME/IP rows (1300-1337) are in alwaysKeep → present in every model's partition."""
    ddb = _seeded_ddb()
    config = fmmc.load_config()

    someip_sks = (
        [f"SIGNAL_DECODER#{fqn}" for fqn, _cid, _dt in seed._SOMEIP_SENSORS]
        + [f"SIGNAL_DECODER#{fqn}" for fqn, _sid, *_ in seed._SOMEIP_ACTUATORS]
        + [f"SIGNAL_DECODER#{seed.REQUEST_FQN}"]
    )
    assert len(someip_sks) == 39  # 31 + 7 + 1

    for model_name, spec in config["models"].items():
        ref = spec["decoderManifestRef"]
        pk = f"DECODER#{ref}#{seed.DECODER_VERSION}"
        for sk in someip_sks:
            assert (pk, sk) in ddb.decoder.items, f"{model_name} missing {sk}"


def test_seed_per_model_rows_match_signal_set():
    """Each model's partition has exactly the rows signal_set returns (not more, not less).

    M-filter-off (skip signal_set) writes every block row to EV models → assertion fails for EV models.
    """
    ddb = _base_ddb()
    config = fmmc.load_config()
    catalog = dr.scan_catalog(ddb.tables[f"cms-{_STAGE}-signal-catalog"])
    catalog_ids_map = dr.catalog_ids(catalog)
    items = seed.plan([], catalog_ids_map)
    plan_sks = {it["sk"] for kind, _, it in items if kind == "decoder"}
    plan_items_by_sk = {
        it["sk"]: {k: v for k, v in it.items() if k not in ("pk", "decoderManifestName")}
        for kind, _, it in items if kind == "decoder"
    }
    # The model partitions' rows head the candidates (ID 282 is in the fixture rows), first sk wins.
    existing_rows = dr.model_partition_rows(FakeSession(ddb), _STAGE, _REGION, config)
    candidate, existing_sks = [], set()
    for r in [{k: v for k, v in r.items() if k not in ("pk", "decoderManifestName")} for r in existing_rows] \
            + list(plan_items_by_sk.values()):
        if r["sk"] not in existing_sks:
            candidate.append(r)
            existing_sks.add(r["sk"])
    before = set(ddb.decoder.items)

    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)

    for model_name, spec in config["models"].items():
        ref = spec["decoderManifestRef"]
        pk = f"DECODER#{ref}#{seed.DECODER_VERSION}"
        kept, _ = fmmc.signal_set(model_name, catalog, candidate, config)
        expected_sks = {row["sk"] for row in kept if row["sk"] in plan_sks}
        actual_sks = {sk for (p, sk) in set(ddb.decoder.items) - before if p == pk}
        assert actual_sks == expected_sks, (
            f"{model_name}: expected {len(expected_sks)} rows, got {len(actual_sks)}"
        )


def test_seed_catalog_rows_written_once_not_per_model():
    """The 277 catalog rows are written once per run, not once per model.

    Catches M-catalog-per-model: the second conditional write of a catalog row (already present)
    would raise ConditionalCheckFailedException → test fails (unexpected exception from seed()).
    """
    ddb = _base_ddb()
    config = fmmc.load_config()
    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)

    # Count catalog puts per vss_path: each path must appear exactly once.
    from collections import Counter
    cat_counts = Counter(
        it.get("vss_path") for it in ddb.catalog.puts if it.get("vss_path")
    )
    n_models = len(config["models"])
    over_written = {p: c for p, c in cat_counts.items() if c > 1}
    assert not over_written, (
        f"catalog rows written more than once (M-catalog-per-model would cause this): {over_written}"
    )


# ── D1.2: stage 4's catalog rows get the block's range by a conditional update ──

def _stage4_catalog_without_range(ddb, unit_override=None):
    """Put stage 4's ten OBD catalog rows as staging holds them: no min_value/max_value."""
    for kind, key, it in seed.plan([], {}):
        if kind == "catalog" and it["signal_id"] in obd_block.STAGE4_ROWS:
            row = {k: v for k, v in it.items() if k not in seed.RANGE_FIELDS}
            row["signal_id"] = Decimal(row["signal_id"])
            if unit_override and it["signal_id"] == unit_override[0]:
                row["unit"] = unit_override[1]
            ddb.catalog.put_item(Item=row)


def test_range_added_by_conditional_update():
    """An existing stage-4 row lacking a range gets min_value/max_value by update_item under
    attribute_not_exists on both, not by a put. MUTANT: a whole-row put → no updates, puts of those rows."""
    ddb = _base_ddb()
    _stage4_catalog_without_range(ddb)
    puts_before = list(ddb.catalog.puts)
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert out["range"] == 10
    assert out["write"] == _expected_writes() - 10
    new_puts = ddb.catalog.puts[len(puts_before):]
    assert not [p for p in new_puts if int(p["signal_id"]) in obd_block.STAGE4_ROWS], "range rows must not be put"
    updates = getattr(ddb.catalog, "updates", [])
    assert len(updates) == 10
    for u in updates:
        assert u["UpdateExpression"] == "SET min_value = :lo, max_value = :hi"
        assert u["ConditionExpression"] == "attribute_not_exists(min_value) AND attribute_not_exists(max_value)"
        fqn = "Vehicle." + u["Key"]["signal_name"]
        sig = _BLOCK_BY_FQN[fqn]
        assert u["Key"] == {"signal_group": "OBD", "signal_name": fqn[len("Vehicle."):]}
        assert u["ExpressionAttributeValues"] == {":lo": Decimal(sig["min"]), ":hi": Decimal(sig["max"])}
        assert all(isinstance(v, Decimal) for v in u["ExpressionAttributeValues"].values()), "range must be a DDB Number"
        row = ddb.catalog.items[("OBD", u["Key"]["signal_name"])]
        assert (row["min_value"], row["max_value"]) == (Decimal(sig["min"]), Decimal(sig["max"]))
    # A second run finds them identical.
    again = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert again["write"] == 0 and again["range"] == 0


def test_range_update_condition_protects_a_concurrent_range():
    """Another writer sets a range between our read and our update → the condition fails, its range stays."""
    ddb = _base_ddb()
    _stage4_catalog_without_range(ddb)
    real_update = ddb.catalog.update_item

    def update_after_race(Key, **kw):
        ddb.catalog.items[(Key["signal_group"], Key["signal_name"])]["min_value"] = "other"
        return real_update(Key=Key, **kw)

    ddb.catalog.update_item = update_after_race
    with pytest.raises(RuntimeError, match="ConditionalCheckFailed"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert "other" in {r.get("min_value") for r in ddb.catalog.items.values()}


def test_range_added_dry_run_reports_and_writes_nothing(capsys):
    ddb = _base_ddb()
    _stage4_catalog_without_range(ddb)
    before = (len(ddb.decoder.puts), len(ddb.catalog.puts))
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert out["range"] == 10
    assert (len(ddb.decoder.puts), len(ddb.catalog.puts)) == before
    assert not getattr(ddb.catalog, "updates", [])
    assert capsys.readouterr().out.count("range added") == 10


def test_range_row_with_another_difference_is_refused():
    """A stage-4 row lacking a range AND with a different unit is a real difference: refuse, write nothing."""
    ddb = _base_ddb()
    _stage4_catalog_without_range(ddb, unit_override=(1005, "°F"))
    before = (len(ddb.decoder.puts), len(ddb.catalog.puts))
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert (len(ddb.decoder.puts), len(ddb.catalog.puts)) == before
    assert not getattr(ddb.catalog, "updates", [])


def test_range_row_with_a_different_range_is_refused():
    """An existing row whose range differs (not absent) is not overwritten."""
    ddb = _base_ddb()
    for kind, key, it in seed.plan([], {}):
        if kind == "catalog" and it["signal_id"] == 1005:
            ddb.catalog.put_item(Item=dict(it, signal_id=Decimal(1005), max_value="999"))
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert not getattr(ddb.catalog, "updates", [])


@todays_generator
def test_real_generator_carries_all_238_obd_rows():
    """check_generator_carries passes with the real generator, and its OBD reader returns every block row."""
    import generate_decoder_manifest as gen  # noqa: PLC0415
    items = seed.plan([], {})
    seed.check_generator_carries(items, {}, gen=gen)
    ids = {it["vss_path"]: it["signal_id"] for kind, _k, it in items if kind == "catalog"}
    rows = gen.obd_rows_from_items([it for kind, _k, it in items if kind == "decoder"], ids)
    assert {r[0] for r in rows} == set(_BLOCK_BY_FQN) and len(rows) == 238


# ── review g3d1 S2: the OBD entries in a built per-model manifest ─────────

def _dm_pb2():
    """decoder_manifest_pb2 compiled from the repo's proto, as test_generate_decoder_manifest_d6 does."""
    import subprocess  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    proto = os.path.join(_REPO_ROOT, "modules", "fwe-decode", "src", "main", "proto", "decoder_manifest.proto")
    out = tempfile.mkdtemp(prefix="edge_obd_manifest_pb2_")
    subprocess.check_call(["protoc", f"--python_out={out}", f"--proto_path={os.path.dirname(proto)}", proto])
    sys.path.insert(0, out)
    try:
        import decoder_manifest_pb2  # noqa: PLC0415
    finally:
        sys.path.remove(out)
    return decoder_manifest_pb2


def test_built_per_model_manifests_carry_the_obd_block():
    """Build one non-EV (ICE_GASOLINE; no HYBRID model since critical events stage 2 T5.1 made the Azimuth EV) and
    one EV manifest with the real generator (obd_rows_from_items → build_manifest) from the
    rows seed() writes to each model's partition (the real per-model filter, fmmc.signal_set). Pins the J1979
    corrections at the bytes FWE reads: 1050 signed, 1077/1078 two bytes, 4482 from byte 3."""
    import generate_decoder_manifest as gen  # noqa: PLC0415
    dm_pb2 = _dm_pb2()
    ddb = _seeded_ddb()
    ids = {it["vss_path"]: it["signal_id"] for kind, _k, it in seed.plan([], {}) if kind == "catalog"}
    models = fmmc.load_config()["models"]
    pick = {pt: next(n for n, s in models.items() if s["powertrain"] == pt) for pt in ("ICE_GASOLINE", "EV")}
    for pt, want in (("ICE_GASOLINE", 238), ("EV", 14)):
        ref = models[pick[pt]]["decoderManifestRef"]
        pk = f"DECODER#{ref}#{seed.DECODER_VERSION}"
        rows = [dict(it) for (p, _sk), it in ddb.decoder.items.items() if p == pk]
        m = gen.build_manifest(dm_pb2, [], [], ref, obd_rows=gen.obd_rows_from_items(rows, ids))
        assert len(m.obd_pid_signals) == want, (pick[pt], len(m.obd_pid_signals))
        by_id = {s.signal_id: s for s in m.obd_pid_signals}
        if pt == "ICE_GASOLINE":
            assert by_id[1050].is_signed is True
            assert by_id[1077].byte_length == 2 and by_id[1078].byte_length == 2
            assert by_id[4482].start_byte == 3
        else:
            assert set(by_id) == {s["signalId"] for s in obd_block.signals_for_powertrain(_BLOCK, "EV")}


# ── Group 5: body-command rows (spec 2026-12-10-one-cloud-connection-per-car T6.0) ──
# Mutants (each fails a test here; results in tasks.md T6.0):
#   - group 5 drops one map row                     → test_body_command_decoder_rows_are_the_map
#   - signal_set drops 1505 for one model           → test_every_model_keeps_every_body_command
#   - --model ignored                               → test_model_limits_decoder_writes_to_its_partition
#   - body metadata under `actuator`                → test_body_command_catalog_rows_add_no_actuator_command_name
#   - group 5 on by default                         → test_body_commands_are_opt_in

def _bcm():
    return seed._body_command_map()


def _body_decoder_rows(items):
    return [it for kind, _k, it in items if kind == "decoder" and it.get("interfaceId") == "CMS_BODY_CMD"]


def _body_catalog_rows(items):
    return [it for kind, _k, it in items if kind == "catalog" and it.get("source") == seed.BODY_COMMAND_SOURCE]


def test_body_commands_are_opt_in():
    """The Makefile runs this seeder with --apply on every deploy; group 5 must not ride along (T6.1 gate)."""
    items = seed.plan([], {})
    assert not _body_decoder_rows(items)
    assert not [it for kind, _k, it in items if kind == "decoder" and 1500 <= it["signalId"] <= 1531]


def test_body_command_decoder_rows_are_the_map():
    rows = _bcm().load()
    got = sorted((it["fullyQualifiedName"], it["signalId"], it["dataType"], it["customDecodingId"],
                  it["signalDecoderType"]) for it in _body_decoder_rows(seed.plan([], {}, body_commands=True)))
    want = sorted((r.fqn, r.signal_id, r.fwe_type, r.fqn, "CUSTOM_DECODING_SIGNAL") for r in rows)
    assert len(rows) == 14
    assert got == want


def test_body_command_catalog_rows_are_the_map():
    rows = {r.fqn: r for r in _bcm().load()}
    cat = _body_catalog_rows(seed.plan([], {}, body_commands=True))
    assert sorted(it["vss_path"] for it in cat) == sorted(rows)
    for it in cat:
        r = rows[it["vss_path"]]
        assert it["signal_group"] == "Command"
        assert it["signal_id"] == r.signal_id
        assert it["data_type"] == {"BOOLEAN": "boolean", "INT32": "integer"}[r.fwe_type]
        cmd = it["bodyCommand"]
        assert cmd["commandName"] == r.name
        assert cmd["interface"] == "CMS_BODY_CMD" and cmd["signalType"] == r.fwe_type
        if r.fwe_type == "INT32":
            assert (cmd["min"], cmd["max"]) == (str(r.arg_min), str(r.arg_max))
        else:
            assert "min" not in cmd and "max" not in cmd


def test_body_command_catalog_rows_add_no_actuator_command_name():
    """The sensor rows already carry actuator.commandName for these names; commands_lambda's generic path takes the
    first catalog row whose actuator.commandName matches, and the catalog API lists every actuator row."""
    snapshot = json.load(open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")))
    items = seed.plan([], {}, body_commands=True)
    plan_cat = [it for kind, _k, it in items if kind == "catalog"]
    rows_by_path = {(it.get("signal_group"), it.get("signal_name")): it for it in snapshot + plan_cat}  # snapshot holds groups 1-4
    names = [it["actuator"]["commandName"] for it in rows_by_path.values() if isinstance(it.get("actuator"), dict)]
    from collections import Counter
    dup = {n: c for n, c in Counter(names).items() if c > 1}
    assert not dup, f"actuator.commandName on more than one catalog row: {dup}"
    assert not [it for it in _body_catalog_rows(items) if "actuator" in it]


def test_ids_within_plan_bounds_with_body_commands():
    ids = [it["signalId"] for kind, _k, it in seed.plan([], {}, body_commands=True) if kind == "decoder"]
    assert len(ids) == len(set(ids))
    for sid in ids:
        assert obd_block.is_obd_signal_id(sid) or 1300 <= sid <= 1350 or 1500 <= sid <= 1531, sid


def test_body_command_rows_refuse_an_id_outside_1500_1531(monkeypatch):
    bcm = _bcm()
    doc = bcm.load_file(bcm.MAP_PATH)
    import dataclasses
    bad = dataclasses.replace(doc["rows"][0], signal_id=1532)
    monkeypatch.setattr(bcm, "load_file", lambda _p: {**doc, "rows": (bad,) + doc["rows"][1:]})
    with pytest.raises(ValueError, match="1532 outside 1500-1531"):
        seed.plan([], {}, body_commands=True)


def test_body_command_rows_refuse_another_interface(monkeypatch):
    bcm = _bcm()
    doc = bcm.load_file(bcm.MAP_PATH)
    monkeypatch.setattr(bcm, "load_file", lambda _p: {**doc, "interfaceId": "SOMEIP"})
    with pytest.raises(ValueError, match="interfaceId"):
        seed.plan([], {}, body_commands=True)


def test_every_model_keeps_every_body_command():
    """signal_set keeps all 14 for every Meridian model, against a catalog that doesn't have the Command rows yet."""
    ddb = _base_ddb()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False, body_commands=True)
    config = fmmc.load_config()
    sks = {f"SIGNAL_DECODER#{r.fqn}" for r in _bcm().load()}
    for model_name, spec in config["models"].items():
        pk = f"DECODER#{spec['decoderManifestRef']}#{seed.DECODER_VERSION}"
        missing = sks - {sk for (p, sk) in ddb.decoder.items if p == pk}
        assert not missing, f"{model_name} missing {sorted(missing)}"
        assert out["by_partition"][pk] == len(obd_block.signals_for_powertrain(_BLOCK, spec["powertrain"])) \
            + _N_EDGE_NON_OBD + 14
    assert out["by_partition"]["catalog"] == len(_BLOCK["signals"]) + _N_EDGE_NON_OBD + 14
    assert out["write"] == _expected_writes() + len(config["models"]) * 14 + 14


def test_model_limits_decoder_writes_to_its_partition():
    ddb = _base_ddb()
    before = set(ddb.decoder.items)
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False, model="MERIDIAN-WINDROSE",
                    body_commands=True)
    pks = {p for (p, _sk) in set(ddb.decoder.items) - before}
    assert pks == {"DECODER#meridian-windrose-v1#1"}
    assert out["models"] == ["MERIDIAN-WINDROSE"]
    windrose = fmmc.load_config()["models"]["MERIDIAN-WINDROSE"]
    assert out["by_partition"] == {
        "catalog": len(_BLOCK["signals"]) + _N_EDGE_NON_OBD + 14,
        "DECODER#meridian-windrose-v1#1": len(obd_block.signals_for_powertrain(_BLOCK, windrose["powertrain"]))
        + _N_EDGE_NON_OBD + 14,
    }
    assert len({it["vss_path"] for it in ddb.catalog.puts if it.get("vss_path")} & {r.fqn for r in _bcm().load()}) == 14


def test_unknown_model_refuses_before_any_read():
    ddb = _base_ddb()
    with pytest.raises(ValueError, match="unknown model"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False, model="CMS-NOPE", body_commands=True)


def test_partition_id_conflict_refuses_and_writes_nothing():
    """A model partition holding 1500 under another FQN refuses (plan()'s conflict check reads every model partition)."""
    ddb = _base_ddb()
    pk = "DECODER#meridian-windrose-v1#1"
    ddb.decoder.put_item(Item={"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Other", "fullyQualifiedName": "Vehicle.Other",
                               "signalId": Decimal(1500)})
    before = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(ValueError, match="already uses signal ID 1500"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False, body_commands=True)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == before


@todays_generator
def test_generator_carries_body_commands_as_custom_decoders_on_cms_body_cmd():
    import generate_decoder_manifest as gen  # noqa: PLC0415
    items = seed.plan([], {}, body_commands=True)
    seed.check_generator_carries(items, {})  # no raise
    ids = {it["vss_path"]: it["signal_id"] for kind, _k, it in items if kind == "catalog"}
    rows = {r[0]: r for r in gen.custom_rows_from_items([it for k, _k, it in items if k == "decoder"], ids)}
    for r in _bcm().load():
        assert rows[r.fqn][1:] == (r.signal_id, "CMS_BODY_CMD", r.fqn, {"BOOLEAN": 1, "INT32": 8}[r.fwe_type])


def test_generator_check_refuses_a_body_command_on_the_wrong_interface():
    class WrongInterface(_ReadyGenerator):
        @staticmethod
        def custom_rows_from_items(rows, ids):
            return [(r[0], r[1], "SOMEIP" if r[2] == "CMS_BODY_CMD" else r[2], *r[3:])
                    for r in _ReadyGenerator.custom_rows_from_items(rows, ids)]

    items = seed.plan([], {}, body_commands=True)
    with pytest.raises(RuntimeError, match="body command Vehicle.CMS.Command"):
        seed.check_generator_carries(items, {}, gen=WrongInterface)



def test_body_command_group_is_attributed_to_a_model_ecu():
    """Group 5's catalog rows must belong to an ECU, or derive_counts and DX28c/d see 14 orphans
    once T6.1 writes them (prompt 203). Mutant caught: the "command" mapping removed."""
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "services", "simulation"))
    import signal_attribution as sa  # noqa: PLC0415
    group = sa.normalise_signal_group(seed.BODY_COMMAND_SIGNAL_GROUP)
    assert sa.SIGNAL_GROUP_TO_MODEL_ECU.get(group) == "BCM"


def test_model_partition_row_feeds_the_plan_conflict_check():
    """retire spec D4: plan()'s conflict check reads every model partition. A row there using the StoredDataUploadRequest
    ID under another name makes plan() raise; mutant (read no partitions) → only the later per-partition check, or
    nothing, fires → the ValueError match fails."""
    ddb = _base_ddb()
    req_id = next(int(it["signalId"]) for kind, _k, it in seed.plan([], {}) if kind == "decoder"
                  and it["fullyQualifiedName"] == seed.REQUEST_FQN)
    ddb.decoder.put_item(Item={"pk": _NON_EV_PK, "sk": "SIGNAL_DECODER#Vehicle.Other",
                               "fullyQualifiedName": "Vehicle.Other", "signalId": Decimal(req_id)})
    with pytest.raises(ValueError, match=f"already uses signal ID {req_id}"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)


def test_seed_reads_only_the_model_partitions():
    """retire spec D4: every decoder-table Key / KeyCondition seed() uses is a configured model partition (nothing reads
    a retired base or the plan placeholder). Mutant: read one fixed partition → its pk shows up here."""
    seen = []

    class Recording(FakeTable):
        def get_item(self, Key):
            seen.append(Key["pk"])
            return super().get_item(Key)

        def query(self, KeyConditionExpression, ExpressionAttributeValues, **kw):
            seen.append(ExpressionAttributeValues[":pk"])
            return super().query(KeyConditionExpression, ExpressionAttributeValues, **kw)

    ddb = _base_ddb()
    rec = Recording(("pk", "sk"))
    rec.items, rec.puts = ddb.decoder.items, ddb.decoder.puts
    ddb.tables[f"cms-{_STAGE}-decoder-manifest"] = rec
    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert set(seen) == set(_model_pks()), sorted(set(seen) ^ set(_model_pks()))
