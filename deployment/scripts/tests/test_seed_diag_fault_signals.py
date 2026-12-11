# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
T6.3 (spec 2026-12-01-fwe-campaign-sync-correctness, D10): decoder rows seed + generator support.

The fixture holds staging's decoder rows and catalog IDs read on 2026-12-02; they build the v1 baseline
DecoderManifest.bin (cms-fleet-v3@d709385d19c5). The committed binary is the edge baseline
(cms-fleet-v3@2f4af75e458c, prompt 108 step 9); see test_seed_fleetwise_rows_converge.py for that pin.
All DDB access goes through FakeDdb.

Mutants these tests catch (run 2026-12-02, decisions.md):
  - MRET hard-coded into build_manifest            -> test_todays_rows_build_the_committed_binary
  - frame-457 row with a wrong start bit            -> test_frame_457_rows_match_the_dbc
  - MRET seeded on interface UDS_DTC                -> test_manifest_v2_from_seeded_rows
  - the 9 DTC_INFO rows in DDB duplicate 901-909    -> test_dtc_rows_in_ddb_are_not_added_twice
  - CUSTOM rows read as CAN rows                    -> test_dtc_rows_in_ddb_are_not_added_twice
  - seed overwrites a differing row                 -> test_seed_refuses_a_differing_row
"""
from __future__ import annotations

import ast
import base64
import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import zstandard

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "../../.."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

_PROTO_SRC = os.path.join(_REPO_ROOT, "modules", "fwe-decode", "src", "main", "proto", "decoder_manifest.proto")
_PROTO_TMPDIR = tempfile.mkdtemp(prefix="t63_dm_pb2_")
subprocess.check_call(["protoc", f"--python_out={_PROTO_TMPDIR}",
                       f"--proto_path={os.path.dirname(_PROTO_SRC)}", _PROTO_SRC])
if _PROTO_TMPDIR not in sys.path:
    sys.path.insert(0, _PROTO_TMPDIR)
import decoder_manifest_pb2 as dm_pb2  # noqa: E402

import generate_decoder_manifest as gdm  # noqa: E402
import seed_diag_fault_signals as seed  # noqa: E402
import seed_edge_interface_signals as seed_edge  # noqa: E402

_BIN_PATH = os.path.join(_REPO_ROOT, "deployment", "fwe-config", "DecoderManifest.bin")
# Today's (2026-12-02) rows build the v1 baseline (d709385d19c5); the committed binary is the step 9 baseline (cms-fleet-v3@2f4af75e458c, prompt 108).
_V1_BIN_PATH = os.path.join(_HERE, "fixtures", "DecoderManifest_v1_d709385d19c5.bin")
_DBC_PATH = os.path.join(_REPO_ROOT, "services", "simulation", "can", "cms-fleet.dbc")
_FIXTURE = os.path.join(_HERE, "fixtures", "decoder_rows_cms_fleet_v3_2026_12_02.json")
_PK = "DECODER#cms-fleet-v3#1"
_STAGE, _REGION = "staging", "us-west-2"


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

    def get_item(self, Key):
        it = self.items.get(self._key(Key))
        return {"Item": dict(it)} if it else {}

    def query(self, KeyConditionExpression, ExpressionAttributeValues, **_):
        pk, prefix = ExpressionAttributeValues[":pk"], ExpressionAttributeValues.get(":prefix", "")
        return {"Items": [dict(i) for i in self.items.values()
                          if i.get("pk") == pk and i.get("sk", "").startswith(prefix)]}

    def scan(self, **_):
        return {"Items": [dict(i) for i in self.items.values()]}


class FakeDdb:
    def __init__(self):
        self.tables = {
            f"cms-{_STAGE}-decoder-manifest": FakeTable(("pk", "sk")),
            f"cms-{_STAGE}-signal-catalog": FakeTable(("signal_group", "signal_name")),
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

    def client(self, service=None, *_a, **_k):
        # 2c: --snapshot-only uploads the content-addressed object, so the generator reads the Flink jar bucket from
        # the flink stack's outputs (generate_decoder_manifest._flink_bucket). Serve that output; S3 calls are mocks.
        c = MagicMock()
        if service == "cloudformation":
            c.describe_stacks.return_value = {"Stacks": [{"Outputs": [
                {"OutputKey": "FlinkJarBucketOutput", "OutputValue": "test-flink-jars"}]}]}
        self.clients = getattr(self, "clients", {})
        self.clients[service] = c
        return c


def _payload(params):
    return base64.b64encode(zstandard.ZstdCompressor().compress(json.dumps(params).encode())).decode()


def _todays_ddb():
    """FakeDdb holding the fixture: today's 262 CAN decoder rows and 295 catalog IDs (DDB numbers as Decimal)."""
    fx = json.load(open(_FIXTURE))
    ddb = FakeDdb()
    for r in fx["decoderRows"]:
        ddb.decoder.put_item(Item={
            "pk": _PK, "sk": "SIGNAL_DECODER#" + r["fullyQualifiedName"],
            "fullyQualifiedName": r["fullyQualifiedName"], "signalId": Decimal(r["signalId"]),
            "interfaceId": r["interfaceId"], "signalDecoderType": r["signalDecoderType"],
            "signalDecoderPayloadType": "COMPRESSED_ZSTD", "signalDecoderPayload": _payload(r["canParams"]),
        })
    for i, (path, sid) in enumerate(fx["catalogIds"].items()):
        ddb.catalog.put_item(Item={"signal_group": "g", "signal_name": f"s{i}", "vss_path": path,
                                   "signal_id": Decimal(sid)})
    return ddb


def _build(ddb):
    s = FakeSession(ddb)
    can_rows = gdm.load_can_signals_from_ddb(s, _STAGE, _REGION)
    custom_rows = gdm.load_custom_signals_from_ddb(s, _STAGE, _REGION)
    return gdm.build_manifest(dm_pb2, can_rows, custom_rows)


def _committed(path=_BIN_PATH):
    m = dm_pb2.DecoderManifest()
    m.ParseFromString(open(path, "rb").read())
    return m


def _main(ddb, argv):
    with patch("boto3.Session", return_value=FakeSession(ddb)):
        return gdm.main(["--stage", _STAGE, "--region", _REGION] + argv)


# ── unchanged build from today's rows ─────────────────────────────────────

def test_todays_rows_build_the_committed_binary():
    m = _build(_todays_ddb())
    assert m.sync_id == "cms-fleet-v3@d709385d19c5"
    assert m.SerializeToString(deterministic=True) == _committed(_V1_BIN_PATH).SerializeToString(deterministic=True)
    assert (len(m.can_signals), len(m.custom_decoding_signals)) == (262, 9)


def test_check_passes_on_todays_rows():
    assert _main(_todays_ddb(), ["--check", _V1_BIN_PATH]) == 0


def test_dtc_rows_in_ddb_are_not_added_twice():
    """Rows written by upsert_decoder_manifest_ddb_rows (the 9 DTC_INFO, CUSTOM type, no payload) change nothing."""
    ddb = _todays_ddb()
    for fqn, sid in zip(gdm.UDS_ECU_FQNS, gdm.UDS_SIGNAL_IDS):
        ddb.decoder.put_item(Item={
            "pk": _PK, "sk": f"SIGNAL_DECODER#{fqn}", "fullyQualifiedName": fqn, "signalId": Decimal(sid),
            "interfaceId": gdm.UDS_INTERFACE_ID, "signalDecoderType": gdm.CUSTOM_DECODER_TYPE,
            "dataType": "STRING", "customDecodingId": fqn,
        })
    assert _build(ddb).sync_id == "cms-fleet-v3@d709385d19c5"


# ── seeding ───────────────────────────────────────────────────────────────

def _seeded_ddb():
    ddb = _todays_ddb()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert out == {"write": 26, "same": 0, "dry_run": False}
    return ddb


def test_dry_run_writes_nothing():
    ddb = _todays_ddb()
    before = (len(ddb.decoder.puts), len(ddb.catalog.puts))
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert out["write"] == 26
    assert (len(ddb.decoder.puts), len(ddb.catalog.puts)) == before


def test_seed_is_idempotent():
    ddb = _seeded_ddb()
    n = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    assert seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False) == {"write": 0, "same": 26, "dry_run": False}
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == n


def test_seed_refuses_a_differing_row():
    ddb = _seeded_ddb()
    key = (_PK, "SIGNAL_DECODER#Vehicle.Chassis.Brake.FluidLevel")
    it = ddb.decoder.items[key]
    params = json.loads(zstandard.ZstdDecompressor().decompress(base64.b64decode(it["signalDecoderPayload"])))
    params["startBit"] += 1
    it["signalDecoderPayload"] = _payload(params)
    n = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == n


@pytest.mark.parametrize("change", [
    lambda it: it.__setitem__("interfaceId", "UDS_DTC"),          # the addendum's old placeholder
    lambda it: it.__setitem__("customDecodingId", "Vehicle.Other"),
    lambda it: it.__setitem__("signalId", Decimal(325)),
    lambda it: it.__setitem__("extra", "x"),
    lambda it: it.pop("dataType"),
], ids=["interfaceId", "customDecodingId", "signalId", "extra-attribute", "missing-attribute"])
def test_seed_refuses_a_differing_mret_row(change):
    """Any difference on an existing MRET row is refused, not reported identical (review G6 c1 W3)."""
    ddb = _seeded_ddb()
    change(ddb.decoder.items[(_PK, f"SIGNAL_DECODER#{seed.MRET_FQN}")])
    n = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == n


def test_seed_writes_are_conditional():
    """A row that appears between the plan and the write is not overwritten (the put is conditional)."""
    ddb = _todays_ddb()
    real_put = ddb.decoder.put_item
    raced = {}

    def put_after_race(Item, ConditionExpression=None):
        if not raced:  # another writer lands the first planned row just before our put
            raced["sk"] = Item["sk"]
            ddb.decoder.items[(Item["pk"], Item["sk"])] = dict(Item, interfaceId="other")
        return real_put(Item=Item, ConditionExpression=ConditionExpression)

    ddb.decoder.put_item = put_after_race
    with pytest.raises(RuntimeError, match="ConditionalCheckFailed"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert ddb.decoder.items[(_PK, raced["sk"])]["interfaceId"] == "other"


def test_seed_refuses_a_taken_signal_id():
    ddb = _todays_ddb()
    ddb.catalog.put_item(Item={"signal_group": "g", "signal_name": "other", "vss_path": "Vehicle.Other",
                               "signal_id": Decimal(324)})
    with pytest.raises(ValueError, match="324"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)


def test_custom_row_signal_id_must_match_catalog():
    rows = [{"signalDecoderType": gdm.CUSTOM_DECODER_TYPE, "fullyQualifiedName": seed.MRET_FQN,
             "signalId": Decimal(325), "interfaceId": "NAMED_SIGNAL", "dataType": "STRING"}]
    with pytest.raises(RuntimeError, match="325"):
        gdm.custom_rows_from_items(rows, {seed.MRET_FQN: 324})


# ── seeded manifest and edge-baseline coverage ────────────────────────────

def test_diag_seeded_rows_in_committed_binary_and_edge_ids_cover_the_rest():
    """
    Two properties after the edge-interface seed (seed_edge_interface_signals.py) extended
    the committed binary from 296 to 345 IDs (338 at prompt 103 step 0, 345 with T12.1's actuators at step 9):

    (1) Every signal the diag seed builds (286 CAN + 10 custom = 296 IDs) is present in the
        committed binary cms-fleet-v3@2f4af75e458c with an identical serialized decoder entry
        (CAN and custom proto messages compared signal-by-signal, deterministic=True).

    (2) The committed binary's signal IDs minus the diag-built signal IDs equal exactly the ID
        set of seed_edge_interface_signals.plan() (the 49 edge-interface IDs: 10 OBD + 31
        SOME/IP custom + 7 SOME/IP actuators + 1 CAN), computed live from the plan — not hardcoded.

    Mutants caught:
      - old binary (296 IDs) in place of committed (345 IDs) → property (2) fails (empty remainder vs. 49 IDs)
      - one diag-seeded row's start bit changed → property (1) fails (CAN entry serialization differs)

    Whole-file properties (duplicate IDs, edge-row contents, sync_id byte equality, --check CLI) live in
    test_seed_fleetwise_rows_converge.py::test_combined_rows_build_committed_binary and siblings.
    """
    diag_m = _build(_seeded_ddb())
    committed_m = _committed()

    # (1) Every diag-seeded CAN signal is in the committed binary with identical bytes.
    committed_can = {s.signal_id: s for s in committed_m.can_signals}
    for s in diag_m.can_signals:
        assert s.signal_id in committed_can, (
            f"CAN signal_id {s.signal_id} from diag seed missing from committed binary"
        )
        assert (
            s.SerializeToString(deterministic=True)
            == committed_can[s.signal_id].SerializeToString(deterministic=True)
        ), f"CAN signal {s.signal_id} decoder entry differs between diag manifest and committed binary"

    # Every diag-seeded custom signal is in the committed binary with identical bytes.
    committed_custom = {s.signal_id: s for s in committed_m.custom_decoding_signals}
    for s in diag_m.custom_decoding_signals:
        assert s.signal_id in committed_custom, (
            f"custom signal_id {s.signal_id} from diag seed missing from committed binary"
        )
        assert (
            s.SerializeToString(deterministic=True)
            == committed_custom[s.signal_id].SerializeToString(deterministic=True)
        ), f"custom signal {s.signal_id} decoder entry differs between diag manifest and committed binary"

    # (2) committed_ids − diag_ids == edge_plan_ids (derived from seed_edge_interface_signals.plan).
    diag_ids = (
        {s.signal_id for s in diag_m.can_signals}
        | {s.signal_id for s in diag_m.custom_decoding_signals}
    )
    committed_ids = (
        {s.signal_id for s in committed_m.can_signals}
        | {s.signal_id for s in committed_m.custom_decoding_signals}
        | {s.signal_id for s in committed_m.obd_pid_signals}
    )

    # Compute edge plan IDs from the plan — no conflicts when passed empty existing rows.
    edge_items = seed_edge.plan([], {})
    edge_plan_ids = {it["signalId"] for kind, _k, it in edge_items if kind == "decoder"}

    assert committed_ids - diag_ids == edge_plan_ids, (
        f"committed - diag IDs != edge plan IDs:\n"
        f"  committed-diag = {sorted(committed_ids - diag_ids)}\n"
        f"  edge_plan      = {sorted(edge_plan_ids)}"
    )


def test_manifest_v2_from_seeded_rows(tmp_path):
    ddb = _seeded_ddb()
    m = _build(ddb)
    assert (len(m.can_signals), len(m.custom_decoding_signals)) == (286, 10)
    assert m.sync_id != "cms-fleet-v3@d709385d19c5"
    mret = [c for c in m.custom_decoding_signals if c.signal_id == 324]
    assert len(mret) == 1
    assert (mret[0].interface_id, mret[0].custom_decoding_id, mret[0].primitive_type) == (
        "NAMED_SIGNAL", "Vehicle.MultiRisingEdgeTrigger", dm_pb2.STRING)
    assert [c.signal_id for c in m.custom_decoding_signals] == list(range(901, 910)) + [324]

    # Snapshot through main(): signalIds 300-324, a SIGNAL_NAME item for 324, none for 901-909.
    assert _main(ddb, ["--snapshot-only", "--out", str(tmp_path / "v2.bin")]) == 0
    snap_pk = f"DECODER#{m.sync_id}#1"
    items = {sk: it for (pk, sk), it in ddb.decoder.items.items() if pk == snap_pk}
    assert set(range(300, 325)) <= set(items["MANIFEST"]["signalIds"])
    assert len(items["MANIFEST"]["signalIds"]) == 296
    assert items["SIGNAL_NAME#00324"]["fullyQualifiedName"] == "Vehicle.MultiRisingEdgeTrigger"
    assert all(f"SIGNAL_NAME#{i:05d}" in items for i in range(300, 324))
    assert not any(f"SIGNAL_NAME#{i:05d}" in items for i in range(901, 910))
    assert (_PK, "CURRENT_BUILD") not in ddb.decoder.items
    # 2c D3: the snapshot names its content-addressed object (fwe-manifests/<base>/<hash12>.bin).
    assert items["MANIFEST"]["s3Key"] == f"fwe-manifests/cms-fleet-v3/{m.sync_id.split('@', 1)[1]}.bin"
    built = dm_pb2.DecoderManifest()
    built.ParseFromString((tmp_path / "v2.bin").read_bytes())
    assert built.sync_id == m.sync_id


# ── layout against the DBC ────────────────────────────────────────────────

def _dbc_457():
    cantools = pytest.importorskip("cantools")
    db = cantools.database.load_file(_DBC_PATH)
    return db.get_message_by_frame_id(457)


def test_frame_457_rows_match_the_dbc():
    """Each seeded CAN row carries the DBC's layout and the DBC's SignalLongName as its FQN."""
    msg = _dbc_457()
    fx = json.load(open(_FIXTURE))
    rows = {fqn: params for fqn, _sid, params in seed.diag_fault_rows(fx["catalogIds"])}
    assert len(msg.signals) == 24 and len(rows) == 24
    for sig in msg.signals:
        fqn = sig.dbc.attributes["SignalLongName"].value
        assert rows[fqn] == {
            "messageId": 457, "startBit": sig.start, "length": sig.length, "factor": float(sig.scale),
            "offset": float(sig.offset), "isSigned": sig.is_signed, "isBigEndian": sig.byte_order == "big_endian",
        }, fqn
    assert sorted(fx["catalogIds"][f] for f in rows) == list(range(300, 324))


def _signal_fqn_map():
    """seed_decoder_and_campaign._SIGNAL_FQN, read without importing the module (it talks to AWS at import)."""
    tree = ast.parse(open(os.path.join(_SCRIPTS_DIR, "seed_decoder_and_campaign.py")).read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "_SIGNAL_FQN" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("_SIGNAL_FQN not found")


def test_full_dbc_seed_path_keeps_todays_rows():
    """The existing full seed (DBC + _SIGNAL_FQN) gives today's 262 rows unchanged plus the 24 frame-457 rows."""
    cantools = pytest.importorskip("cantools")
    db = cantools.database.load_file(_DBC_PATH)
    fqn_map = _signal_fqn_map()
    full = {}
    for msg in db.messages:
        for sig in msg.signals:
            fqn = fqn_map.get(sig.name, f"Vehicle.Unknown.{sig.name}")
            full[fqn] = {"messageId": msg.frame_id, "startBit": sig.start, "length": sig.length,
                         "factor": sig.scale, "offset": sig.offset, "isSigned": sig.is_signed, "isBigEndian": False}
    fx = json.load(open(_FIXTURE))
    today = {r["fullyQualifiedName"]: r["canParams"] for r in fx["decoderRows"]}
    new = {fqn: params for fqn, _sid, params in seed.diag_fault_rows(fx["catalogIds"])}
    assert not [f for f in full if f.startswith("Vehicle.Unknown.")]
    # T3.2b adds frame-458 StoredDataUploadRequest to _SIGNAL_FQN; total is now 287.
    request_fqn = "Vehicle.Cms.StoredDataUploadRequest"
    assert set(full) == set(today) | set(new) | {request_fqn}
    assert len(full) == 287
    assert {f: full[f] for f in today} == today
    assert {f: full[f] for f in new} == new


def test_catalog_seed_json_has_the_mret_row():
    rows = json.load(open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")))
    mine = [r for r in rows if r.get("vss_path") == seed.MRET_FQN]
    assert len(mine) == 1
    want = {k: (str(v) if k == "signal_id" else v) for k, v in seed.MRET_CATALOG_ITEM.items()}
    assert mine[0] == want
    assert [r["vss_path"] for r in rows if r.get("signal_id") == "324"] == [seed.MRET_FQN]
