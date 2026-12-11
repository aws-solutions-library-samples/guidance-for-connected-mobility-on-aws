# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
T3.2b (spec 2026-12-02-fwe-edge-interfaces, D3, D7 and D6):
seed_edge_interface_signals.py — OBD (IDs 1000+PID), SOME/IP sensors (IDs 1300-1330), SOME/IP actuators
(IDs 1331-1337, T12.1, D10), StoredDataUploadRequest (ID 1350).

No AWS; all DDB access goes through FakeDdb / FakeSession.

Mutants tested (each must fail a test):
  - OBD row with startByte dropped                 → test_obd_fields_match_fwe_fixture
  - SOME/IP row on interface NAMED_SIGNAL           → test_someip_rows_use_someip_interface
  - StoredDataUploadRequest on ID 324               → test_all_ids_in_range_and_unique
  - conditional put without its condition           → test_seed_writes_are_conditional
  Added by the architect: the generator-readiness guard removed →
  test_apply_refuses_with_todays_generator; SOME/IP list drifting from FWE's files →
  test_someip_sensors_match_fwe_files; a PID missing from the seed →
  test_obd_pids_match_the_simulator; a wrong catalog unit → test_obd_units_match_fwe.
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

_STAGE, _REGION = "staging", "us-west-2"
_PK = "DECODER#cms-fleet-v3#1"
_FIXTURE = os.path.join(_HERE, "fixtures", "decoder_rows_cms_fleet_v3_2026_12_02.json")
_OBD_FIXTURE = os.path.join(
    _REPO_ROOT, "services", "simulation", "tests", "fixtures", "fwe_obd_decoders_subset.json"
)
_DBC_PATH = os.path.join(_REPO_ROOT, "services", "simulation", "can", "cms-fleet.dbc")
_EDGE_FIXTURE = os.path.join(_HERE, "fixtures", "fwe_edge_nodes_subset.json")


class _ReadyGenerator:
    """A generator that carries every planned row (what T3.1 must provide)."""

    @staticmethod
    def custom_rows_from_items(rows, _ids):
        return [(r["fullyQualifiedName"],) for r in rows if r.get("signalDecoderType") == "CUSTOM_DECODING_SIGNAL"]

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

def _base_ddb():
    """FakeDdb with the existing 262 CAN + 9 UDS decoder rows and their catalog IDs."""
    fx = json.load(open(_FIXTURE))
    ddb = FakeDdb()
    for r in fx["decoderRows"]:
        ddb.decoder.put_item(Item={
            "pk": _PK, "sk": f"SIGNAL_DECODER#{r['fullyQualifiedName']}",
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


def _seeded_ddb():
    """FakeDdb after a successful apply-seed of the edge interface rows."""
    ddb = _base_ddb()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    # 10 OBD + 31 SOMEIP sensors + 7 SOMEIP actuators + 1 CAN = 49 decoder rows and 49 catalog rows = 98 writes
    # (7 actuators × decoder + catalog)
    assert out["write"] == 98, f"expected 98 writes, got {out['write']}"
    assert out["dry_run"] is False
    return ddb


# ── 1. dry-run writes nothing ──────────────────────────────────────────────

def test_dry_run_writes_nothing():
    ddb = _base_ddb()
    before_dec = len(ddb.decoder.puts)
    before_cat = len(ddb.catalog.puts)
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert out["write"] == 98
    assert out["dry_run"] is True
    assert len(ddb.decoder.puts) == before_dec
    assert len(ddb.catalog.puts) == before_cat


# ── 2. all IDs in [1000, 1399] ∪ {1350}, unique ───────────────────────────

def test_all_ids_in_range_and_unique():
    items = seed.plan([], {})
    decoder_items = [it for kind, _k, it in items if kind == "decoder"]
    ids = [it["signalId"] for it in decoder_items]
    assert len(ids) == len(set(ids)), "duplicate signal IDs"
    for sid in ids:
        assert 1000 <= sid <= 1399 or sid == 1350, (
            f"signal ID {sid} outside allowed range (must be 1000-1399 or 1350)"
        )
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
    assert "Vehicle.Cms.StoredDataUploadRequest" in dbc_fqns, (
        "'StoredDataUploadRequest' missing from _SIGNAL_FQN in seed_decoder_and_campaign.py"
    )
    # All other edge-interface FQNs must NOT collide with the DBC seeder's existing entries
    other_fqns = our_fqns - {"Vehicle.Cms.StoredDataUploadRequest"}
    assert other_fqns.isdisjoint(dbc_fqns - {"Vehicle.Cms.StoredDataUploadRequest"}), (
        f"FQN collision with DBC seeder: {other_fqns & dbc_fqns}"
    )


# ── 4. OBD fields match the FWE fixture for each PID ─────────────────────

def test_obd_fields_match_fwe_fixture():
    """
    MUTANT: drop 'startByte' from one OBD row → this test fails because the
    decoded payload won't have startByte while the fixture entry does.
    """
    fixture_map = json.load(open(_OBD_FIXTURE))
    obd_by_fqn = {row["fullyQualifiedName"]: row["obdSignal"] for row in fixture_map["rows"]}

    items = seed.plan([], {})
    obd_decoder_items = [
        it for kind, _k, it in items
        if kind == "decoder" and it.get("signalDecoderType") == "OBD_SIGNAL"
    ]
    assert len(obd_decoder_items) == 10, f"expected 10 OBD rows, got {len(obd_decoder_items)}"

    for it in obd_decoder_items:
        fqn = it["fullyQualifiedName"]
        assert fqn in obd_by_fqn, f"{fqn} not in OBD fixture"
        expected = obd_by_fqn[fqn]
        actual = _decode_payload(it)
        assert actual == expected, (
            f"OBD fields mismatch for {fqn}:\n  expected {expected}\n  got {actual}"
        )
        # Key structural fields must all be present
        for field in ("pid", "pidResponseLength", "serviceMode", "scaling",
                      "offset", "startByte", "byteLength", "bitRightShift", "bitMaskLength"):
            assert field in actual, f"OBD field {field!r} missing for {fqn}"


def test_obd_signal_ids_are_1000_plus_pid():
    items = seed.plan([], {})
    obd_items = [it for kind, _k, it in items if kind == "decoder" and it.get("signalDecoderType") == "OBD_SIGNAL"]
    for it in obd_items:
        fqn = it["fullyQualifiedName"]
        pid = _decode_payload(it)["pid"]
        assert it["signalId"] == 1000 + pid, (
            f"{fqn}: signalId {it['signalId']} != 1000 + pid {pid}"
        )


def test_obd_interface_id_is_zero():
    items = seed.plan([], {})
    for kind, _k, it in items:
        if kind == "decoder" and it.get("signalDecoderType") == "OBD_SIGNAL":
            assert it["interfaceId"] == "0", f"{it['fullyQualifiedName']} has interfaceId {it['interfaceId']!r}"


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
    """IDs test: all 98 signal IDs are unique; actuators are exactly 1331-1337 in table order."""
    items = seed.plan([], {})
    decoder_items = [it for kind, _k, it in items if kind == "decoder"]
    all_ids = [it["signalId"] for it in decoder_items]
    assert len(all_ids) == len(set(all_ids)), "duplicate signal IDs in 98-item plan"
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
    """
    ddb = _seeded_ddb()
    # Tamper with the CoolantTemperature decoder row
    sk = "SIGNAL_DECODER#Vehicle.OBD.CoolantTemperature"
    it = ddb.decoder.items[(_PK, sk)]
    params = _decode_payload(it)
    params["scaling"] = 0.5  # wrong
    it["signalDecoderPayload"] = _payload(params)

    before = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == before


def test_seed_refuses_a_differing_someip_row():
    ddb = _seeded_ddb()
    # Tamper with a SOME/IP row: change data_type
    sk = "SIGNAL_DECODER#Vehicle.ExampleSomeipInterface.X"
    it = ddb.decoder.items[(_PK, sk)]
    it["dataType"] = "INT64"  # wrong

    before = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    with pytest.raises(RuntimeError, match="differ"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == before


# ── 8. identical rows skipped ─────────────────────────────────────────────

def test_seed_is_idempotent():
    ddb = _seeded_ddb()
    n = len(ddb.decoder.puts) + len(ddb.catalog.puts)
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    assert out == {"write": 0, "same": 98, "dry_run": False}
    assert len(ddb.decoder.puts) + len(ddb.catalog.puts) == n


# ── 9. conditional-put required ───────────────────────────────────────────

def test_seed_writes_are_conditional():
    """
    MUTANT: remove ConditionExpression from put_item → another writer's row
    would be silently overwritten; this test catches that by ensuring
    the race-condition path raises ConditionalCheckFailedException.
    """
    ddb = _base_ddb()
    real_put = ddb.decoder.put_item
    raced = {}

    def put_after_race(Item, ConditionExpression=None):
        if not raced:
            # Simulate another writer landing the same row just before us
            raced["sk"] = Item["sk"]
            ddb.decoder.items[(Item["pk"], Item["sk"])] = dict(Item, interfaceId="other")
        return real_put(Item=Item, ConditionExpression=ConditionExpression)

    ddb.decoder.put_item = put_after_race
    with pytest.raises(RuntimeError, match="ConditionalCheckFailed"):
        seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=False)
    # The row installed by the other writer is preserved, not overwritten
    assert ddb.decoder.items[(_PK, raced["sk"])]["interfaceId"] == "other"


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
    assert out["write"] == 98
    assert out["dry_run"] is False


@todays_generator
def test_dry_run_does_not_report_refusal(capsys):
    """T3.1 implemented: the real generator carries the rows; dry-run no longer reports a refusal."""
    ddb = _base_ddb()
    out = seed.seed(FakeSession(ddb), _STAGE, _REGION, dry_run=True)
    assert out["write"] == 98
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


def test_obd_pids_are_the_simulators_plus_the_real_car_only_ones():
    """The catalog carries what real cars answer: the simulated ECU's PIDs plus engine load
    (user, 2026-12-03). The simulated ECU must not answer a real-car-only PID."""
    sys.path.insert(0, os.path.join(_REPO_ROOT, "services", "simulation"))
    import obd_pids
    assert set(seed._OBD_PIDS) == set(obd_pids.PIDS) | seed.REAL_CAR_ONLY_PIDS
    assert seed.REAL_CAR_ONLY_PIDS == {0x04}
    assert not (seed.REAL_CAR_ONLY_PIDS & set(obd_pids.PIDS))
    assert all(sid == 1000 + pid for pid, (_fqn, sid) in seed._OBD_PIDS.items())


def test_obd_units_match_fwe():
    fwe_to_catalog = {"percent": "%", "celsius": "°C", "rpm": "rpm", "km/h": "km/h", "V": "V"}
    fx = json.load(open(_EDGE_FIXTURE))
    assert {f: fwe_to_catalog[u] for f, u in fx["obdUnits"].items()} == seed.OBD_UNITS
    items = seed.plan([], {})
    for kind, _k, it in items:
        if kind == "catalog" and it["source"] == "fwe-obd":
            assert it["unit"] == seed.OBD_UNITS[it["vss_path"]]


def test_catalog_data_types_use_the_catalog_vocabulary():
    items = seed.plan([], {})
    types = {it["data_type"] for kind, _k, it in items if kind == "catalog"}
    assert types <= {"boolean", "float", "integer", "string"}


def test_catalog_rows_match_the_catalog_seed_snapshot():
    """signal_catalog_seed.json (what seed_signal_catalog.py writes on a clean deploy) carries the
    same 49 catalog rows, signal_id as a string, as the MRET row does."""
    rows = {r.get("vss_path"): r for r in json.load(open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json")))}
    for kind, _k, it in seed.plan([], {}):
        if kind == "catalog":
            want = {k: (str(v) if k == "signal_id" else v) for k, v in it.items()}
            assert rows.get(it["vss_path"]) == want, it["vss_path"]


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
