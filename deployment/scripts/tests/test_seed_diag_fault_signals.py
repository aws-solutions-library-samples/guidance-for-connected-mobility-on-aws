# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
T6.3 (spec 2026-12-01-fwe-campaign-sync-correctness, D10): decoder rows seed + generator support.

The fixture holds staging's decoder rows and catalog IDs read on 2026-12-02; they build the v1 baseline
DecoderManifest.bin (cms-fleet-v3@d709385d19c5; historical binary parity, v0.5.x cms-fleet-v3 data, retire spec D9). The committed binary is the edge baseline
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

_LIB_DIR = os.path.join(_SCRIPTS_DIR, "_lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import decoder_rows as dr  # noqa: E402
import fwe_model_manifest_content as fmmc  # noqa: E402
import generate_decoder_manifest as gdm  # noqa: E402
import seed_diag_fault_signals as seed  # noqa: E402
import seed_edge_interface_signals as seed_edge  # noqa: E402

# historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
# The last committed fleet binary (cms-fleet-v3@2f4af75e458c), kept as a fixture: retire spec T7.11 deleted
# deployment/fwe-config/DecoderManifest.bin.
_BIN_PATH = os.path.join(_HERE, "fixtures", "DecoderManifest_v2_2f4af75e458c.bin")
# Today's (2026-12-02) rows build the v1 baseline (d709385d19c5); the committed binary is the step 9 baseline (cms-fleet-v3@2f4af75e458c, prompt 108).
_V1_BIN_PATH = os.path.join(_HERE, "fixtures", "DecoderManifest_v1_d709385d19c5.bin")
_DBC_PATH = os.path.join(_REPO_ROOT, "services", "simulation", "can", "cms-fleet.dbc")
_FIXTURE = os.path.join(_HERE, "fixtures", "decoder_rows_captured_2026_12_02.json")
# historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
_PK = "DECODER#cms-fleet-v3#1"


def _load_fixture():
    """The 2026-12-02 capture with its FQNs moved to VSS 6.1 by ``load_renames()`` (the fixture file stays as read).

    ``catalogIdPairs`` keeps every (path, id) row; ``catalogIds`` maps a path two rows share to None, as
    ``catalog_ids_from_rows`` does.
    """
    from _lib.vss_paths import load_renames  # noqa: PLC0415
    ren = load_renames()
    fx = json.load(open(_FIXTURE))
    for r in fx["decoderRows"]:
        r["fullyQualifiedName"] = ren.get(r["fullyQualifiedName"], r["fullyQualifiedName"])
    pairs = [(ren.get(p, p), sid) for p, sid in fx["catalogIds"].items()]
    ids: dict = {}
    for p, sid in pairs:
        ids[p] = None if p in ids and ids[p] != sid else sid
    fx["catalogIdPairs"], fx["catalogIds"] = pairs, ids
    return fx
# T2.4b: per-model partitions. (Azimuth was HYBRID here; EV since critical events stage 2 T5.1. The asserted rows are in EV-kept groups.)
_AZIMUTH_PK = "DECODER#meridian-azimuth-v1#1"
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


def _undo_renames(fx):
    """``fx`` with the renames undone on its FQNs: the pre-rename names the v1 capture was built from.

    Undone by signal ID (``renames-by-id-6.1.json``), since D10's merges map several old paths to one new path, so the
    renames file can't be inverted by path.
    """
    from _lib.vss_paths import load_renames_by_id  # noqa: PLC0415
    by_id = load_renames_by_id()

    def back(path, sid):
        e = by_id.get(str(int(sid)))
        return e["old"] if e and e["new"] == path else path

    for r in fx["decoderRows"]:
        r["fullyQualifiedName"] = back(r["fullyQualifiedName"], r["signalId"])
    fx["catalogIdPairs"] = [(back(p, sid), sid) for p, sid in fx["catalogIdPairs"]]
    return fx


def _todays_ddb(pre_rename=False):
    """FakeDdb holding the fixture: today's 262 CAN decoder rows and 295 catalog IDs (DDB numbers as Decimal).

    ``pre_rename=True`` keeps the capture's pre-rename FQNs, so a build reproduces the committed v1 binary
    (``DecoderManifest_v1_d709385d19c5.bin``, a capture of the pre-rename staging build).
    """
    fx = _load_fixture()
    if pre_rename:
        fx = _undo_renames(fx)
    ddb = FakeDdb()
    for r in fx["decoderRows"]:
        ddb.decoder.put_item(Item={
            "pk": _PK, "sk": "SIGNAL_DECODER#" + r["fullyQualifiedName"],
            "fullyQualifiedName": r["fullyQualifiedName"], "signalId": Decimal(r["signalId"]),
            "interfaceId": r["interfaceId"], "signalDecoderType": r["signalDecoderType"],
            "signalDecoderPayloadType": "COMPRESSED_ZSTD", "signalDecoderPayload": _payload(r["canParams"]),
        })
    for i, (path, sid) in enumerate(fx["catalogIdPairs"]):
        ddb.catalog.put_item(Item={"signal_group": "g", "signal_name": f"s{i}", "vss_path": path,
                                   "signal_id": Decimal(sid)})
    return ddb


# historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
def _build(ddb):
    s = FakeSession(ddb)
    can_rows = gdm.load_can_signals_from_ddb(s, _STAGE, _REGION, "cms-fleet-v3")
    custom_rows = gdm.load_custom_signals_from_ddb(s, _STAGE, _REGION, "cms-fleet-v3")
    return gdm.build_manifest(dm_pb2, can_rows, custom_rows, "cms-fleet-v3")


def _committed(path=_BIN_PATH):
    m = dm_pb2.DecoderManifest()
    m.ParseFromString(open(path, "rb").read())
    return m


# historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
def _main(ddb, argv):
    with patch("boto3.Session", return_value=FakeSession(ddb)):
        return gdm.main(["--stage", _STAGE, "--region", _REGION, "--manifest", "cms-fleet-v3"] + argv)


# ── unchanged build from today's rows ─────────────────────────────────────

# The v1 binary's own sync_id (d709385d19c5) hashed the bytes only. Since vss-6.1 D6 the hash also covers the name
# snapshot, so the same rows give the names-covering ID below and the bytes match with sync_id cleared.
# historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
_V1_ROWS_SYNC_ID = "cms-fleet-v3@9851a0921ede"


def _without_sync_id(m):
    c = dm_pb2.DecoderManifest()
    c.CopyFrom(m)
    c.sync_id = ""
    return c.SerializeToString(deterministic=True)


# historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
def test_todays_rows_build_the_committed_binary():
    m = _build(_todays_ddb(pre_rename=True))
    assert m.sync_id == _V1_ROWS_SYNC_ID
    assert _committed(_V1_BIN_PATH).sync_id == "cms-fleet-v3@d709385d19c5"
    assert _without_sync_id(m) == _without_sync_id(_committed(_V1_BIN_PATH))
    assert (len(m.can_signals), len(m.custom_decoding_signals)) == (262, 9)


def test_check_passes_on_todays_rows():
    assert _main(_todays_ddb(pre_rename=True), ["--check", _V1_BIN_PATH]) == 0


def test_dtc_rows_in_ddb_are_not_added_twice():
    """Rows written by upsert_decoder_manifest_ddb_rows (the 9 DTC_INFO, CUSTOM type, no payload) change nothing."""
    ddb = _todays_ddb(pre_rename=True)
    for fqn, sid in zip(gdm.UDS_ECU_FQNS, gdm.UDS_SIGNAL_IDS):
        ddb.decoder.put_item(Item={
            "pk": _PK, "sk": f"SIGNAL_DECODER#{fqn}", "fullyQualifiedName": fqn, "signalId": Decimal(sid),
            "interfaceId": gdm.UDS_INTERFACE_ID, "signalDecoderType": gdm.CUSTOM_DECODER_TYPE,
            "dataType": "STRING", "customDecodingId": fqn,
        })
    assert _build(ddb).sync_id == _V1_ROWS_SYNC_ID


# ── seeding ───────────────────────────────────────────────────────────────

def _seeded_ddb():
    # T2.4b: seed() now writes to per-model partitions.
    # 23 decoder rows (22 frame-457 rows, 300 and 304 merged by VSS 6.1 D10, + MRET) × 7 models = 161 decoder writes
    # + 1 MRET catalog row = 162.
    ddb = _todays_ddb()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    config = fmmc.load_config()
    assert out["write"] == 162
    assert out["models"] == list(config["models"].keys())
    assert out["dry_run"] is False
    return ddb


def test_dry_run_writes_nothing():
    ddb = _todays_ddb()
    before = (len(ddb.decoder.puts), len(ddb.catalog.puts))
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    # T2.4b: 7 models × 23 decoder rows + 1 catalog row = 162
    assert out["write"] == 162
    assert (len(ddb.decoder.puts), len(ddb.catalog.puts)) == before


def test_seed_is_idempotent():
    ddb = _seeded_ddb()
    n = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    config = fmmc.load_config()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert out == {"write": 0, "same": 162, "dry_run": False, "models": list(config["models"].keys())}
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == n


def test_seed_refuses_a_differing_row():
    # T2.4b: tamper with a row in Azimuth's per-model partition.
    ddb = _seeded_ddb()
    key = (_AZIMUTH_PK, "SIGNAL_DECODER#Vehicle.CMS.Chassis.Brake.FluidLevel")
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
    # T2.4b: MRET is in alwaysKeep → written to every model; tamper in Azimuth's partition.
    ddb = _seeded_ddb()
    change(ddb.decoder.items[(_AZIMUTH_PK, f"SIGNAL_DECODER#{seed.MRET_FQN}")])
    n = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == n


def test_seed_writes_are_conditional():
    """A row that appears between the plan and the write is not overwritten (the put is conditional)."""
    # T2.4b: race is on a per-model decoder partition row.
    ddb = _todays_ddb()
    real_put = ddb.decoder.put_item
    raced = {}

    def put_after_race(Item, ConditionExpression=None):
        if not raced:  # another writer lands the first planned decoder row just before our put
            raced["pk"] = Item["pk"]
            raced["sk"] = Item["sk"]
            ddb.decoder.items[(Item["pk"], Item["sk"])] = dict(Item, interfaceId="other")
        return real_put(Item=Item, ConditionExpression=ConditionExpression)

    ddb.decoder.put_item = put_after_race
    with pytest.raises(RuntimeError, match="ConditionalCheckFailed"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert ddb.decoder.items[(raced["pk"], raced["sk"])]["interfaceId"] == "other"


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

@pytest.mark.skip(
    reason="T2.4b: diag seed now writes to per-model DECODER#<ref>#1 partitions; "
           "cms-fleet-v3 no longer receives diag rows directly; "
           "per-model parity covered by retire_meridian_rows_2026-12-09.json fixture."
)
def test_diag_seeded_rows_in_committed_binary_and_edge_ids_cover_the_rest():
    # historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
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


@pytest.mark.skip(
    reason="T2.4b: diag seed now writes to per-model DECODER#<ref>#1 partitions; "
           "cms-fleet-v3 no longer receives diag rows directly; "
           "per-model parity covered by retire_meridian_rows_2026-12-09.json fixture."
)
def test_manifest_v2_from_seeded_rows(tmp_path):
    # historical binary parity (v0.5.x cms-fleet-v3 data); retire spec D9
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
    fx = _load_fixture()
    rows = {fqn: params for fqn, _sid, params in seed.diag_fault_rows(fx["catalogIds"])}
    assert len(msg.signals) == 24 and len(rows) == 22      # 300 and 304 merged (VSS 6.1 D10): no decoder row
    assert {s.name for s in msg.signals} - {s for s, *_ in seed.DIAG_FAULT_SIGNALS_457} == set()
    for sig in msg.signals:
        if sig.name in seed.DIAG_NOT_DECODED:
            continue
        fqn = sig.dbc.attributes["SignalLongName"].value
        assert rows[fqn] == {
            "messageId": 457, "startBit": sig.start, "length": sig.length, "factor": float(sig.scale),
            "offset": float(sig.offset), "isSigned": sig.is_signed, "isBigEndian": sig.byte_order == "big_endian",
        }, fqn
    assert sorted(fx["catalogIds"][f] for f in rows) == [i for i in range(300, 324) if i not in (300, 304)]


def _signal_fqn_map():
    """seed_decoder_and_campaign._SIGNAL_FQN, read without importing the module (it talks to AWS at import)."""
    tree = ast.parse(open(os.path.join(_SCRIPTS_DIR, "seed_decoder_and_campaign.py")).read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "_SIGNAL_FQN" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("_SIGNAL_FQN not found")


def _merged_today():
    """The capture's CAN rows after VSS 6.1: renames (all of them) and D10's merges, from the config files alone.

    A retired ID's row is dropped, except ``decoder_from`` (cleanup-6.1.json): the canonical takes the retired row's
    CAN parameters under its own path, and its own row is dropped. The fixture file stays as read.
    """
    from _lib import vss_paths  # noqa: PLC0415
    retired = {int(k) for k in vss_paths.load_retired_ids()}
    cleanup = json.load(open(os.path.join(_REPO_ROOT, "deployment", "config", "vss", "cleanup-6.1.json")))
    decoder_from = {int(v): int(k) for k, v in cleanup["decoder_from"].items()}     # retired -> canonical
    rows = json.load(open(_FIXTURE))["decoderRows"]
    by_id = {r["signalId"]: r for r in rows}
    out = {}
    for r in rows:
        sid = r["signalId"]
        if sid in decoder_from.values():
            continue
        fqn = by_id[decoder_from[sid]]["fullyQualifiedName"] if sid in decoder_from else r["fullyQualifiedName"]
        if sid in retired and sid not in decoder_from:
            continue
        out[fqn] = r["canParams"]
    return vss_paths.rename_capture(out, renames=vss_paths.load_renames())


def test_full_dbc_seed_path_keeps_todays_rows():
    """The full seed (DBC + _SIGNAL_FQN, less _NOT_DECODED) gives today's rows after VSS 6.1's renames and merges
    unchanged, plus the 22 decoded frame-457 rows, StoredDataUploadRequest, 1406's time gap, crash 1407 and wheel vibration 1401."""
    cantools = pytest.importorskip("cantools")
    db = cantools.database.load_file(_DBC_PATH)
    fqn_map = _signal_fqn_map()
    not_decoded = dr.dbc_not_decoded()
    full = {}
    for msg in db.messages:
        for sig in msg.signals:
            if sig.name in not_decoded:
                continue
            fqn = fqn_map.get(sig.name, f"Vehicle.Unknown.{sig.name}")
            assert fqn not in full, f"two DBC signals decode {fqn}"
            full[fqn] = {"messageId": msg.frame_id, "startBit": sig.start, "length": sig.length,
                         "factor": sig.scale, "offset": sig.offset, "isSigned": sig.is_signed, "isBigEndian": False}
    fx = _load_fixture()
    today = _merged_today()
    new = {fqn: params for fqn, _sid, params in seed.diag_fault_rows(fx["catalogIds"])}
    assert not [f for f in full if f.startswith("Vehicle.Unknown.")]
    # T3.2b adds frame-458 StoredDataUploadRequest to _SIGNAL_FQN; T3.11 (VSS 6.1 3D.3a) adds 1406's time gap.
    request_fqn = "Vehicle.CMS.StoredDataUploadRequest"
    time_gap_fqn = "Vehicle.ADAS.ObstacleDetection.Front.Center.TimeGap"
    # Critical events stage 2 D10 (T6.1) adds frame-459 CrashDetected (1407).
    crash_fqn = "Vehicle.CMS.Safety.CrashDetected"
    # Fix group B2 adds frame-460 WheelVibration (1401).
    vibration_fqn = "Vehicle.CMS.Chassis.WheelVibration"
    assert set(full) == set(today) | set(new) | {request_fqn, time_gap_fqn, crash_fqn, vibration_fqn}
    # 262 - 66 retired; 287 - 68 merged; + 1406, 1407, 1401
    assert (len(today), len(new), len(full)) == (196, 22, 222)
    assert {f: full[f] for f in today} == today
    assert {f: full[f] for f in new} == new


def test_catalog_seed_json_has_the_mret_row():
    rows = json.load(open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")))
    mine = [r for r in rows if r.get("vss_path") == seed.MRET_FQN]
    assert len(mine) == 1
    want = {k: (str(v) if k == "signal_id" else v) for k, v in seed.MRET_CATALOG_ITEM.items()}
    assert mine[0] == want
    assert [r["vss_path"] for r in rows if r.get("signal_id") == "324"] == [seed.MRET_FQN]


# ── T2.4b: per-model partition tests ──────────────────────────────────────

def test_seed_writes_to_per_model_partitions():
    """T2.4b: seed() writes SIGNAL_DECODER# rows to each model's DECODER#<ref>#1 partition.

    All diag rows 300-324 are in alwaysKeep → every model receives all 23 rows (300 and 304 merged, VSS 6.1 D10).

    Mutants caught:
      - M-pk-static (write to one static partition)   → no row at _AZIMUTH_PK → FAIL
      - M-no-model-loop (skip model loop, write none) → no row at any per-model pk → FAIL
    """
    ddb = _todays_ddb()
    config = fmmc.load_config()
    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)

    all_diag_sks = (
        [f"SIGNAL_DECODER#{fqn}" for fqn in seed.DIAG_SIGNAL_FQN.values()]
        + [f"SIGNAL_DECODER#{seed.MRET_FQN}"]
    )
    assert len(all_diag_sks) == 23

    for model_name, spec in config["models"].items():
        ref = spec["decoderManifestRef"]
        pk = f"DECODER#{ref}#{seed.DECODER_VERSION}"
        for sk in all_diag_sks:
            assert (pk, sk) in ddb.decoder.items, (
                f"{model_name} ({pk}) is missing {sk}"
            )


def _model_pks():
    return {f"DECODER#{spec['decoderManifestRef']}#{seed.DECODER_VERSION}" for spec in fmmc.load_config()["models"].values()}


def _written_pks(ddb, before):
    return {pk for (pk, _sk) in set(ddb.decoder.items) - before}


def test_no_row_written_outside_the_model_partitions():
    """T2.4b: seed() writes decoder rows only to the configured model partitions.

    Catches M-pk-static: if the mutant writes per-model rows to any other partition (the plan placeholder, a retired
    base), a pk outside the model partitions appears → FAIL.
    """
    ddb = _todays_ddb()
    before = set(ddb.decoder.items)
    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert _written_pks(ddb, before) - _model_pks() == set()


def test_seed_per_model_rows_match_signal_set():
    """Each model's partition contains exactly the rows signal_set returns (no more, no less).

    For the diag seeder every row is in alwaysKeep 300-324, so signal_set returns all 23
    for every model; this test documents the contract and would catch a seeder that wrote
    extra rows or used the wrong filter.
    """
    ddb = _todays_ddb()
    config = fmmc.load_config()
    # Build candidate rows without loading from DDB (plan() uses the same catalog).
    catalog = dr.scan_catalog(ddb.tables[f"cms-{_STAGE}-signal-catalog"])
    catalog_ids_map = dr.catalog_ids(catalog)
    items = seed.plan(catalog_ids_map, [])
    plan_sks = {it["sk"] for kind, _, it in items if kind == "decoder"}
    plan_items_by_sk = {
        it["sk"]: {k: v for k, v in it.items() if k not in ("pk", "decoderManifestName")}
        for kind, _, it in items if kind == "decoder"
    }
    # Candidates as seed() builds them: model partition rows, then plan rows, then DBC rows (keepSignals ID 282).
    existing_rows = dr.model_partition_rows(FakeSession(ddb), _STAGE, _REGION, config)
    candidate, existing_sks = [], set()
    for r in [{k: v for k, v in r.items() if k not in ("pk", "decoderManifestName")} for r in existing_rows] \
            + list(plan_items_by_sk.values()) + dr.dbc_rows(catalog_ids_map):
        if r["sk"] not in existing_sks:
            candidate.append(r)
            existing_sks.add(r["sk"])

    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)

    for model_name, spec in config["models"].items():
        ref = spec["decoderManifestRef"]
        pk = f"DECODER#{ref}#{seed.DECODER_VERSION}"
        kept, _ = fmmc.signal_set(model_name, catalog, candidate, config)
        expected_sks = {row["sk"] for row in kept if row["sk"] in plan_sks}
        actual_sks = {sk for (p, sk) in ddb.decoder.items if p == pk}
        assert actual_sks == expected_sks, (
            f"{model_name}: partition has {sorted(actual_sks)} but signal_set expects {sorted(expected_sks)}"
        )


def test_seed_catalog_row_written_once_not_per_model():
    """The MRET catalog row is written once per run, not once per model.

    Catches M-catalog-per-model: the second attempt to write (ConditionExpression) would
    raise ConditionalCheckFailedException → test fails (unexpected exception from seed()).
    """
    ddb = _todays_ddb()
    config = fmmc.load_config()
    # Catalog key for the MRET row
    mret_cat_key = ("diagnostics", "MultiRisingEdgeTrigger")
    assert mret_cat_key not in ddb.catalog.items  # not yet written
    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    # Exactly one write of the MRET catalog row
    mret_writes = [it for it in ddb.catalog.puts
                   if it.get("signal_group") == "diagnostics"
                   and it.get("signal_name") == "MultiRisingEdgeTrigger"]
    n_models = len(config["models"])
    assert len(mret_writes) == 1, (
        f"MRET catalog row was written {len(mret_writes)} times (expected 1, not {n_models})"
    )


# ── Fresh deploy: empty model partitions ──────────────────────────────────────────────────────────────────────────
# Issue 2026-12-15-fresh-deploy-diag-edge-seeders-read-retired-v3-partition: on a fresh deploy the retired partition
# holds no rows, and both seeders took signal_set()'s candidates from it, so keepSignals ID 282 (DBC) was missing and
# seed() raised. The catalog here is what seed_signal_catalog.py writes on a fresh deploy; the decoder table is empty.

def _fresh_ddb():
    import seed_signal_catalog as ssc  # noqa: PLC0415
    ddb = FakeDdb()
    for item, _update in ssc.signal_plan():
        ddb.catalog.put_item(Item=item)
    return ddb


def _fresh_expected(ddb, plan_items):
    """{partition pk: sks} that signal_set keeps among this seeder's planned decoder rows, from code-built candidates."""
    config = fmmc.load_config()
    catalog = dr.scan_catalog(ddb.tables[f"cms-{_STAGE}-signal-catalog"])
    candidates = dr.candidate_rows(dr.catalog_ids(catalog))
    plan_sks = {it["sk"] for kind, _, it in plan_items if kind == "decoder"}
    out = {}
    for model_name, spec in config["models"].items():
        kept, _ = fmmc.signal_set(model_name, catalog, candidates, config)
        out[f"DECODER#{spec['decoderManifestRef']}#{seed.DECODER_VERSION}"] = {
            r["sk"] for r in kept if r["sk"] in plan_sks
        }
    return out


def _partition_sks(ddb, pk):
    return {sk for (p, sk) in ddb.decoder.items if p == pk}


def test_fresh_deploy_diag_seed_writes_every_model_partition():
    ddb = _fresh_ddb()
    catalog = dr.scan_catalog(ddb.tables[f"cms-{_STAGE}-signal-catalog"])
    expected = _fresh_expected(ddb, seed.plan(dr.catalog_ids(catalog), []))

    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)

    assert _written_pks(ddb, set()) - _model_pks() == set(), "seed() wrote outside the model partitions"
    for pk, sks in expected.items():
        assert sks, f"{pk}: signal_set keeps none of the diag rows (test premise)"
        assert _partition_sks(ddb, pk) == sks, f"{pk}: wrong diag rows on a fresh deploy"


def test_fresh_deploy_edge_seed_writes_every_model_partition():
    ddb = _fresh_ddb()
    catalog = dr.scan_catalog(ddb.tables[f"cms-{_STAGE}-signal-catalog"])
    expected = _fresh_expected(ddb, seed_edge.plan([], dr.catalog_ids(catalog)))

    seed_edge.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)

    assert _written_pks(ddb, set()) - _model_pks() == set(), "seed() wrote outside the model partitions"
    for pk, sks in expected.items():
        assert sks, f"{pk}: signal_set keeps none of the edge rows (test premise)"
        assert _partition_sks(ddb, pk) == sks, f"{pk}: wrong edge rows on a fresh deploy"


def test_every_keep_and_drop_id_is_a_dbc_row_id():
    """The diag and edge seeders check keepSignals/dropSignals against model partition rows + their own plan + DBC rows only.

    On a fresh deploy the model partitions are empty, so an ID from the *other* seeder's rows (e.g. OBD 1012 in a diag run)
    would pass on staging and fail only there (review c1 W1). Keep every such ID a DBC row ID, or widen the seeders'
    candidates first.
    """
    ddb = _fresh_ddb()
    catalog = dr.scan_catalog(ddb.tables[f"cms-{_STAGE}-signal-catalog"])
    dbc_ids = {int(r["signalId"]) for r in dr.dbc_rows(dr.catalog_ids(catalog))}
    config = fmmc.load_config()
    bad = {
        (model, key, sid)
        for model, spec in config["models"].items()
        for key in ("keepSignals", "dropSignals")
        for sid in spec.get(key, [])
        if int(sid) not in dbc_ids
    }
    assert not bad, f"keepSignals/dropSignals IDs with no DBC row (fail only on a fresh deploy): {sorted(bad)}"


def test_fresh_deploy_seed_chain_in_deploy_all_order():
    """deploy-all order on a fresh deploy: seed-decoder-rows (meridian seeder, run as its Makefile recipe runs it), then
    the diag seeder, then the edge seeder (review c1 S1). The two seeders must find the meridian seeder's rows byte-identical (no write, no refusal)
    and write nothing to the retired partition."""
    import seed_meridian_decoder_manifests as smdm  # noqa: PLC0415
    # Apply or dry run exactly as the Makefile's seed-decoder-rows recipe does (review c2 W1: a dry run there left a
    # fresh deploy's partitions without DBC rows while this test, hardcoding apply=True, passed).
    makefile = open(os.path.join(_SCRIPTS_DIR, "..", "Makefile")).read()
    recipe = makefile.split("\nseed-decoder-rows:", 1)[1].split("\n\n", 1)[0]
    call = next(ln for ln in recipe.splitlines()[1:] if "python3 scripts/seed_meridian_decoder_manifests.py" in ln)
    ddb = _fresh_ddb()
    config = fmmc.load_config()
    rc = smdm.seed_signal_rows(dm_table=ddb.tables[f"cms-{_STAGE}-decoder-manifest"],
                               catalog_table=ddb.tables[f"cms-{_STAGE}-signal-catalog"], config=config,
                               apply="--apply" in call.split())
    assert rc == 0
    before = dict(ddb.decoder.items)

    diag = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    edge = seed_edge.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)

    assert diag["write"] == 0 and diag["same"] > 0, diag
    assert edge["write"] == 0 and edge["same"] > 0, edge
    assert dict(ddb.decoder.items) == before
    assert _partition_sks(ddb, _PK) == set()


# ── retire spec D4: seed() reads the model partitions, never the retired base ─────────────────────────────────────

class _RecordingTable(FakeTable):
    """FakeTable that records every Key / KeyCondition pk it is asked for."""

    def __init__(self, key_names, seen):
        super().__init__(key_names)
        self.seen = seen

    def get_item(self, Key):
        self.seen.append(Key.get("pk", Key))
        return super().get_item(Key)

    def query(self, KeyConditionExpression, ExpressionAttributeValues, **kw):
        self.seen.append(ExpressionAttributeValues.get(":pk"))
        return super().query(KeyConditionExpression, ExpressionAttributeValues, **kw)


def _recording(ddb):
    seen = []
    old = ddb.decoder
    rec = _RecordingTable(old.key_names, seen)
    rec.items, rec.puts = old.items, old.puts
    ddb.tables[f"cms-{_STAGE}-decoder-manifest"] = rec
    return seen


def test_model_partition_row_feeds_the_conflict_check():
    """A model partition row using signal ID 301 under another name refuses (mutant: read no partitions → no raise)."""
    ddb = _fresh_ddb()
    pk = sorted(_model_pks())[0]
    ddb.decoder.put_item(Item={"pk": pk, "sk": "SIGNAL_DECODER#Vehicle.Other", "fullyQualifiedName": "Vehicle.Other",
                               "signalId": Decimal(301)})
    before = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(ValueError, match="already uses signal ID 301"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == before


def test_seed_reads_only_the_model_partitions():
    """Every decoder-table Key / KeyCondition seed() uses is a configured model partition: nothing reads the retired
    base (the fixture still holds its historical rows there) or the plan placeholder."""
    ddb = _todays_ddb()
    seen = _recording(ddb)
    seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert set(seen) == _model_pks(), sorted(set(seen) ^ _model_pks())
