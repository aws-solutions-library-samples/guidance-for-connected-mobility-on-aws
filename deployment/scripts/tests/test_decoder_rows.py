# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/_lib/decoder_rows.py (spec 2026-12-07-retire-cms-fleet-model T1.2, D4, D12, D14).

Parity (mutant M7): candidate_rows equals, row for row and byte for byte, what the three seeders of the old baseline
partition write for the same catalog: seed_decoder_and_campaign.seed_decoder_manifest() (imported with boto3 stubbed,
its table recorded), then seed_diag_fault_signals.plan() and seed_edge_interface_signals.plan() items, which replace a
DBC row with the same sk (they hold the bytes staging has; decisions.md 2026-12-09 20:16Z).
"""
from __future__ import annotations

import ast
import base64
import importlib
import json
import os
import shutil
import sys
from unittest.mock import MagicMock

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_LIB = os.path.join(_SCRIPTS, "_lib")
for _p in (_SCRIPTS, _LIB):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import decoder_rows  # noqa: E402
import seed_diag_fault_signals as diag  # noqa: E402
import seed_edge_interface_signals as edge  # noqa: E402

_SEED_JSON = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
_FIXTURE_PATH = os.path.join(_HERE, "fixtures", "retire_meridian_rows_2026-12-09.json")
_CALLER_KEYS = ("pk", "decoderManifestName")


# ── fixtures ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def catalog():
    with open(_SEED_JSON) as fh:
        return json.load(fh)


@pytest.fixture(scope="module")
def ids(catalog):
    return decoder_rows.catalog_ids(catalog)


class _RecordingTable:
    def __init__(self):
        self.items = []

    def put_item(self, *, Item, **_kw):
        self.items.append(dict(Item))
        return {}


@pytest.fixture(scope="module")
def dbc_seeder():
    """seed_decoder_and_campaign imported with boto3 stubbed (its import calls STS)."""
    mock_boto3 = MagicMock()
    mock_boto3.Session.return_value.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "boto3", mock_boto3)
        sys.modules.pop("seed_decoder_and_campaign", None)
        mod = importlib.import_module("seed_decoder_and_campaign")
    sys.modules.pop("seed_decoder_and_campaign", None)
    return mod


def _strip(item):
    return {k: v for k, v in item.items() if k not in _CALLER_KEYS}


def _dbc_seeder_rows(dbc_seeder, ids, monkeypatch):
    """The SIGNAL_DECODER# items seed_decoder_manifest() writes for this catalog."""
    table = _RecordingTable()
    monkeypatch.setattr(dbc_seeder, "_catalog_ids", lambda: dict(ids))
    monkeypatch.setattr(dbc_seeder, "dynamodb", MagicMock(Table=MagicMock(return_value=table)))
    dbc_seeder.seed_decoder_manifest()
    return [i for i in table.items if i["sk"].startswith("SIGNAL_DECODER#")]


def _seeders_end_state(dbc_seeder, ids, monkeypatch):
    rows = {i["sk"]: _strip(i) for i in _dbc_seeder_rows(dbc_seeder, ids, monkeypatch)}
    for plan in (diag.plan(ids, []), edge.plan([], ids)):
        for kind, _key, item in plan:
            if kind == "decoder":
                rows[item["sk"]] = _strip(item)
    return [rows[sk] for sk in sorted(rows)]


def _decode(row):
    return decoder_rows._decode(row)


def _converted(row):
    """``row`` with the VSS 6.1 conversion applied to its CAN payload when its signal ID has an entry (T3.10)."""
    conv = decoder_rows.load_conversions().get(row.get("signalId"))
    if conv is None or row.get("signalDecoderType") != "CAN_SIGNAL_DECODER":
        return row
    params = _decode(row)
    params["factor"], params["offset"] = decoder_rows.converted_scaling(params["factor"], params["offset"], *conv)
    return {**row, "signalDecoderPayload": decoder_rows._encode(params)}


# ── the FQN table and the DBC parse match the seeder's own ─────────────────

def test_dbc_signal_fqn_equals_the_seeders_table(dbc_seeder):
    assert decoder_rows.dbc_signal_fqn() == dbc_seeder._SIGNAL_FQN


def test_load_can_signals_equals_the_seeders(dbc_seeder):
    assert decoder_rows.load_can_signals() == dbc_seeder.CAN_SIGNALS


# ── parity (M7) ────────────────────────────────────────────────────────────

def test_candidate_rows_equal_what_the_three_seeders_write(ids):
    # Parity (M7): candidate_rows must match the fixture captured from staging 2026-12-09.
    # seed_decoder_manifest() is now a no-op (spec D4/T2.4); the fixture is the reference.
    # The fixture is a pre-rename capture (it stays as read): merge_capture_rows applies the renames and D10's merges.
    from _lib.vss_paths import merge_capture_rows  # noqa: PLC0415
    with open(_FIXTURE_PATH) as fh:
        baseline_rows = merge_capture_rows(json.load(fh)["baseline_rows"])
    # The capture predates VSS 6.1 D1.2: the edge seeder's OBD rows for the block's 228 signals beyond stage 4's ten
    # are added, with the bytes the seeder plans (spec D9).
    import obd_block  # noqa: PLC0415
    captured = {r["sk"] for r in baseline_rows}
    d12 = [_strip(it) for kind, _k, it in edge.plan([], ids)
           if kind == "decoder" and it["signalDecoderType"] == "OBD_SIGNAL" and it["sk"] not in captured]
    assert {r["signalId"] for r in d12} == set(obd_block.signal_ids(obd_block.load_block())) - set(obd_block.STAGE4_ROWS)
    # VSS 6.1 T3.11 added one DBC row the capture predates: 1406's time gap (FollowingTimeGap, frame 321); its bytes
    # are pinned by test_1406_decodes_the_time_gap_signal.
    got = decoder_rows.candidate_rows(ids)
    t311 = [r for r in got if r["signalId"] == 1406]
    assert len(t311) == 1 and t311[0]["sk"] not in captured
    # Critical events stage 2 D10 (T6.1) adds crash 1407 (CrashDetected, frame 459); pinned by
    # test_1407_decodes_the_crash_signal.
    t61 = [r for r in got if r["signalId"] == 1407]
    assert len(t61) == 1 and t61[0]["sk"] not in captured
    # Critical events stage 2 fix group B2 adds wheel vibration 1401 (WheelVibration, frame 460); pinned by
    # test_1401_decodes_the_wheel_vibration_signal.
    b2 = [r for r in got if r["signalId"] == 1401]
    assert len(b2) == 1 and b2[0]["sk"] not in captured
    # VSS 6.1 T3.10 (D11): the capture holds DBC units; a CAN row whose ID has a conversion entry now carries the
    # converted factor/offset (from conversions-6.1.json, not literals; pinned per unit by test_vss_decoder_conversion).
    baseline_rows = [_converted(r) for r in baseline_rows]
    expected = sorted([_strip(r) for r in baseline_rows] + d12 + t311 + t61 + b2, key=lambda r: r["sk"])
    assert [r["sk"] for r in got] == [r["sk"] for r in expected]
    for g, e in zip(got, expected):
        assert _strip(g) == e, g["sk"]   # every field, payload bytes included


def test_candidate_rows_cover_all_four_row_kinds(ids):
    rows = decoder_rows.candidate_rows(ids)
    kinds = {}
    for r in rows:
        kinds[(r["signalDecoderType"], r["interfaceId"])] = kinds.get((r["signalDecoderType"], r["interfaceId"]), 0) + 1
    # staging's baseline partition, read 2026-12-09 20:14Z: 287 CAN, 38 SOME/IP, 10 OBD, 1 named = 336;
    # VSS 6.1 D1.2 makes OBD the default block's 238 (10 + 228); D10's merges drop 68 CAN rows (one per retired ID)
    # = 496; T3.11 adds 1406's time gap (FollowingTimeGap) = 220 CAN, 497; critical events stage 2 D10 (T6.1) adds
    # crash 1407 (CrashDetected, frame 459) = 221 CAN, 498; fix group B2 adds wheel vibration 1401 (WheelVibration,
    # frame 460) = 222 CAN, 499
    assert kinds == {("CAN_SIGNAL_DECODER", "1"): 222, ("CUSTOM_DECODING_SIGNAL", "SOMEIP"): 38,
                     ("OBD_SIGNAL", "0"): 238, ("CUSTOM_DECODING_SIGNAL", "NAMED_SIGNAL"): 1}
    assert len(rows) == 499
    assert all("pk" not in r and "decoderManifestName" not in r for r in rows)


def test_overlapping_rows_carry_the_seeded_bytes_and_decode_equal(ids):
    # seed_decoder_manifest() is now a no-op; use decoder_rows._dbc_rows directly.
    # Rows with signalIds 301-323 (less merged 304) and 1350 appear in both DBC and diag/edge plans.
    dbc = decoder_rows._dbc_rows(ids)
    seeded = {i["sk"]: i for _k, _key, i in diag.plan(ids, []) + edge.plan([], ids) if _k == "decoder"}
    overlap = sorted(set(dbc) & set(seeded))
    assert len(overlap) == 23                                   # 301-323 less 304, and 1350
    got = {r["sk"]: r for r in decoder_rows.candidate_rows(ids)}
    for sk in overlap:
        assert got[sk]["signalDecoderPayload"] == seeded[sk]["signalDecoderPayload"], sk
        assert _decode(got[sk]) == _decode(dbc[sk]), sk
    # the bytes differ in JSON number form only (1 vs 1.0): proof the precedence matters
    assert any(dbc[sk]["signalDecoderPayload"] != seeded[sk]["signalDecoderPayload"] for sk in overlap)


def test_seed_decoder_manifest_writes_nothing(dbc_seeder, monkeypatch):
    """M-retire: seed_decoder_manifest() must write zero put_item calls (spec D4/T2.4)."""
    table = _RecordingTable()
    monkeypatch.setattr(dbc_seeder, "dynamodb", MagicMock(Table=MagicMock(return_value=table)))
    dbc_seeder.seed_decoder_manifest()
    assert len(table.items) == 0, (
        f"Expected 0 put_item calls; got {len(table.items)}: "
        f"{[i.get('sk', i.get('pk', '?')) for i in table.items]}"
    )


def test_a_dbc_row_that_disagrees_with_the_seeded_row_is_refused(ids, monkeypatch):
    real = decoder_rows._dbc_rows

    def shifted(catalog_ids):
        rows = real(catalog_ids)
        sk = "SIGNAL_DECODER#" + diag.DIAG_SIGNAL_FQN["MisfireCount"]
        params = _decode(rows[sk])
        params["startBit"] += 1
        rows[sk]["signalDecoderPayload"] = decoder_rows._encode(params)
        return rows

    monkeypatch.setattr(decoder_rows, "_dbc_rows", shifted)
    with pytest.raises(decoder_rows.CandidateRowsError, match="differ"):
        decoder_rows.candidate_rows(ids)


# ── refusals (D12: no row without its catalog ID) ──────────────────────────

def test_a_dbc_fqn_missing_from_the_catalog_is_refused(ids):
    bad = dict(ids)
    del bad["Vehicle.Speed"]
    with pytest.raises(decoder_rows.CandidateRowsError, match=r"Vehicle\.Speed: no catalog signal_id"):
        decoder_rows.candidate_rows(bad)


def test_an_ambiguous_catalog_path_is_refused(catalog, ids):
    speed = next(r for r in catalog if r.get("vss_path") == "Vehicle.Speed")
    twin = dict(speed, signal_id=int(speed["signal_id"]) + 5000)
    amb = decoder_rows.catalog_ids(list(catalog) + [twin])
    assert amb["Vehicle.Speed"] is None
    # the edge seeder refuses any ambiguous catalog path first
    with pytest.raises(ValueError, match=r"'Vehicle\.Speed' different signal IDs"):
        decoder_rows.candidate_rows(amb)


def test_decoder_rows_refuses_an_ambiguous_path_itself(catalog, monkeypatch):
    # second guard behind the edge seeder's: with the seeders' plans out of the way, decoder_rows' own check refuses
    speed = next(r for r in catalog if r.get("vss_path") == "Vehicle.Speed")
    amb = decoder_rows.catalog_ids(list(catalog) + [dict(speed, signal_id=int(speed["signal_id"]) + 5000)])
    monkeypatch.setattr(decoder_rows, "_planned_rows", lambda _ids, _rows: [])
    with pytest.raises(decoder_rows.CandidateRowsError,
                       match=r"Vehicle\.Speed: catalog rows give this path different signal IDs"):
        decoder_rows.candidate_rows(amb)


def test_two_rows_with_one_signal_id_are_refused(ids):
    # a catalog that gives a DBC path the ID of another path (the positional-ID collision class)
    bad = dict(ids)
    bad["Vehicle.Speed"] = ids["Vehicle.Powertrain.CombustionEngine.Speed"]
    with pytest.raises((decoder_rows.CandidateRowsError, ValueError), match=r"signal ID|already"):
        decoder_rows.candidate_rows(bad)


def test_the_seeders_own_existing_row_check_sees_the_dbc_rows(ids, monkeypatch):
    seen = []
    real = diag.plan
    monkeypatch.setattr(diag, "plan", lambda c, rows: seen.append(len(rows)) or real(c, rows))
    decoder_rows.candidate_rows(ids)
    assert seen == [222]   # 220 + crash 1407 (critical events stage 2 D10) + wheel vibration 1401 (fix group B2)


def test_the_named_signal_missing_from_the_catalog_is_refused(ids):
    bad = dict(ids)
    del bad[diag.MRET_FQN]
    with pytest.raises(decoder_rows.CandidateRowsError, match="MultiRisingEdgeTrigger: no catalog signal_id"):
        decoder_rows.candidate_rows(bad)


def test_an_edge_row_whose_catalog_id_differs_is_refused(ids):
    bad = dict(ids)
    bad[edge.REQUEST_FQN] = 1399
    with pytest.raises(ValueError, match=r"StoredDataUploadRequest' as signal_id 1399, not 1350"):
        decoder_rows.candidate_rows(bad)


def test_an_edge_row_missing_from_the_catalog_is_refused(ids):
    bad = dict(ids)
    del bad["Vehicle.OBD.EngineLoad"]
    with pytest.raises(decoder_rows.CandidateRowsError, match=r"Vehicle\.OBD\.EngineLoad: no catalog signal_id"):
        decoder_rows.candidate_rows(bad)


# ── D14: FQNs come only from the seeders' tables ──────────────────────────

def test_no_fqn_literal_in_decoder_rows():
    tree = ast.parse(open(decoder_rows.__file__).read())
    docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                  if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                  and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    literals = {n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings
                and n.value.startswith("Vehicle.")}
    assert literals == {"Vehicle.Unknown."}     # the DBC seeder's own fallback for an unmapped signal


def test_a_rename_in_the_dbc_seeder_table_reaches_the_rows(tmp_path, ids, monkeypatch):
    src = open(decoder_rows.DBC_SEEDER_PATH).read()
    assert src.count("'Vehicle.Speed'") == 1
    copy = tmp_path / "seed_decoder_and_campaign.py"
    copy.write_text(src.replace("'Vehicle.Speed'", "'Vehicle.Cms.SpeedRenamed'"))
    monkeypatch.setattr(decoder_rows, "DBC_SEEDER_PATH", str(copy))
    renamed = dict(ids)
    renamed["Vehicle.Cms.SpeedRenamed"] = renamed.pop("Vehicle.Speed")
    sks = {r["sk"] for r in decoder_rows.candidate_rows(renamed)}
    assert "SIGNAL_DECODER#Vehicle.Cms.SpeedRenamed" in sks and "SIGNAL_DECODER#Vehicle.Speed" not in sks


def test_dbc_signal_fqn_refuses_a_second_or_non_literal_assignment(tmp_path):
    two = tmp_path / "two.py"
    two.write_text("_SIGNAL_FQN = {'A': 'Vehicle.A'}\n_SIGNAL_FQN = {'B': 'Vehicle.B'}\n")
    with pytest.raises(decoder_rows.CandidateRowsError, match="found 2"):
        decoder_rows.dbc_signal_fqn(str(two))
    built = tmp_path / "built.py"
    built.write_text("_SIGNAL_FQN = dict(A='Vehicle.A')\n")
    with pytest.raises(decoder_rows.CandidateRowsError, match="literal"):
        decoder_rows.dbc_signal_fqn(str(built))


# ── catalog helpers ────────────────────────────────────────────────────────

class _PagedTable:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def scan(self, **kw):
        self.calls.append(kw)
        i = len(self.calls) - 1
        resp = {"Items": self.pages[i]}
        if i + 1 < len(self.pages):
            resp["LastEvaluatedKey"] = {"k": i}
        return resp


def test_scan_catalog_follows_every_page():
    t = _PagedTable([[{"vss_path": "Vehicle.A", "signal_id": 1}], [], [{"vss_path": "Vehicle.B", "signal_id": 2}]])
    items = decoder_rows.scan_catalog(t)
    assert [i["vss_path"] for i in items] == ["Vehicle.A", "Vehicle.B"]
    assert t.calls[1] == {"ExclusiveStartKey": {"k": 0}} and t.calls[2] == {"ExclusiveStartKey": {"k": 1}}


def test_catalog_ids_maps_a_path_with_two_ids_to_none():
    out = decoder_rows.catalog_ids([{"vss_path": "Vehicle.A", "signal_id": 1},
                                    {"vss_path": "Vehicle.A", "signal_id": 2},
                                    {"vss_path": "Vehicle.B", "signal_id": 3}])
    assert out == {"Vehicle.A": None, "Vehicle.B": 3}


def test_the_seeders_still_import_and_plan_unchanged(ids):
    # T1.2 constraint: the existing seeders keep working unchanged in this group.
    assert len([1 for k, _key, _i in diag.plan(ids, []) if k == "decoder"]) == 23   # 22 CAN (300, 304 merged) + MRET
    # 238 OBD block rows (VSS 6.1 D1.2) + 38 SOME/IP + StoredDataUploadRequest
    assert len([1 for k, _key, _i in edge.plan([], ids) if k == "decoder"]) == 277
    assert diag._PLAN_PARTITION == edge._PLAN_PARTITION == "plan"   # placeholder pk DECODER#plan#1, never written


# ── D10 merges (spec 2026-12-07-vss-6-1-signal-alignment T3.9, 3D.2b) ────────

def test_merged_ids_keep_one_decoder_and_decoder_from_picks_the_frame(ids):
    """No row for a retired ID or a _NOT_DECODED DBC signal; 243/257 decode the retired 61/50's frames 258/257."""
    import cantools  # noqa: PLC0415
    from _lib import vss_paths  # noqa: PLC0415

    rows = decoder_rows.candidate_rows(ids)
    retired = {int(k) for k in vss_paths.load_retired_ids()}
    assert sorted({r["signalId"] for r in rows} & retired) == []
    db = cantools.database.load_file(decoder_rows.DBC_PATH)
    layout = {(m.frame_id, s.start, s.length): s.name for m in db.messages for s in m.signals}
    decoded = {layout[(p["messageId"], p["startBit"], p["length"])]: r["signalId"]
               for r in rows if r["signalDecoderType"] == "CAN_SIGNAL_DECODER"
               for p in [_decode(r)]}
    assert set(decoded) & decoder_rows.dbc_not_decoded() == set()
    assert len(decoded) + len(decoder_rows.dbc_not_decoded()) == len(layout)
    assert (decoded["Odometer"], decoded["CoolantTemp"]) == (243, 257)
    by_id = {r["signalId"]: r for r in rows}
    assert by_id[243]["fullyQualifiedName"] == "Vehicle.TraveledDistance"
    assert by_id[257]["fullyQualifiedName"] == "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"
    assert (_decode(by_id[243])["messageId"], _decode(by_id[257])["messageId"]) == (258, 257)


# ── T3.11 (3D.3a): frames 424/425 lose their merged signals; 1406's time gap ───

def test_frames_424_425_lost_odometer2_and_engine_coolant_temperature():
    """Odometer2/EngineCoolantTemperature are in neither the DBC nor the seeder's tables (mutant: Odometer2 back in the
    seed's _SIGNAL_FQN or _NOT_DECODED, or back in the DBC -> caught)."""
    import cantools  # noqa: PLC0415

    gone = {"Odometer2", "EngineCoolantTemperature"}
    db = cantools.database.load_file(decoder_rows.DBC_PATH)
    assert gone & {s.name for m in db.messages for s in m.signals} == set()
    assert gone & set(decoder_rows.dbc_signal_fqn()) == set()
    assert gone & decoder_rows.dbc_not_decoded() == set()
    assert {m.name for m in db.messages} >= {"CORE_TELEMETRY", "CORE_TELEMETRY_1"}   # the frames stay


def test_1406_decodes_the_time_gap_signal(ids):
    """1406 decodes frame 321 FollowingTimeGap in seconds; frame 321 FollowingDistance (metres) stays undecoded, 112
    decoding frame 446 (mutant: 1406's row dropped, or pointed at FollowingDistance's bits -> caught)."""
    rows = {r["signalId"]: r for r in decoder_rows.candidate_rows(ids)}
    assert rows[1406]["fullyQualifiedName"] == "Vehicle.ADAS.ObstacleDetection.Front.Center.TimeGap"
    a, b = decoder_rows.load_conversions()[1406]   # s -> ms (T3.10)
    assert _decode(rows[1406]) == {"messageId": 321, "startBit": 22, "length": 10, "factor": 0.01 * a,
                                   "offset": 0 * a + b, "isSigned": False, "isBigEndian": False}
    assert (_decode(rows[112])["messageId"], _decode(rows[112])["startBit"]) == (446, 0)
    assert "FollowingDistance" in decoder_rows.dbc_not_decoded()


# ── Critical events stage 2 D10 (T6.1): crash 1407 ───────────────────────────

def test_1407_decodes_the_crash_signal(ids):
    """1407 decodes frame 459 CrashDetected, one unsigned bit; airbag warning 285 is not its input (mutant: 1407 pointed
    at frame 320 AirbagWarning, or its DBC signal widened -> caught)."""
    rows = {r["signalId"]: r for r in decoder_rows.candidate_rows(ids)}
    assert rows[1407]["fullyQualifiedName"] == "Vehicle.CMS.Safety.CrashDetected"
    assert _decode(rows[1407]) == {"messageId": 459, "startBit": 0, "length": 1, "factor": 1.0, "offset": 0.0,
                                   "isSigned": False, "isBigEndian": False}
    assert 1407 not in decoder_rows.load_conversions()


# ── Critical events stage 2 fix group B2: wheel vibration 1401 ───────────────

def test_1401_decodes_the_wheel_vibration_signal(ids):
    """1401 decodes frame 460 WheelVibration, 16 unsigned bits at 0.01 g (0-20 g), no unit conversion (mutant: frame
    460 removed from the DBC -> no 1401 row -> caught)."""
    rows = {r["signalId"]: r for r in decoder_rows.candidate_rows(ids)}
    assert rows[1401]["fullyQualifiedName"] == "Vehicle.CMS.Chassis.WheelVibration"
    assert _decode(rows[1401]) == {"messageId": 460, "startBit": 0, "length": 16, "factor": 0.01, "offset": 0.0,
                                   "isSigned": False, "isBigEndian": False}
    assert 1401 not in decoder_rows.load_conversions()
