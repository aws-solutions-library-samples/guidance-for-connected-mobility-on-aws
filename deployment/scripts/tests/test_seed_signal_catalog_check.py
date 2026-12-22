"""seed_signal_catalog.check_seed_rows (spec 2026-12-07-vss-6-1-signal-alignment D10, Group 3D.2a D2.1).

The load-time check refuses a seed with a retired signal ID, a numeric primary row without a unit (outside the
overlay's unit_exempt, the 1331-1337 SOME/IP actuators and the default OBD block), or an emit_json_field that isn't
one of its ID's json_fields, or an ID with more than one json_field and no emit_json_field on its primary (review
g3d2 C1); seed_signals() runs it before any write. No AWS calls.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))

import seed_signal_catalog as ssc  # noqa: E402

SEED = _SCRIPTS / "signal_catalog_seed.json"


@pytest.fixture(scope="module")
def inputs():
    return ssc._load_check_inputs()


def _row(**kw):
    r = {"signal_group": "g", "signal_name": "n", "signal_id": "5000", "data_type": "float", "unit": "km",
         "json_field": "f"}
    r.update(kw)
    return r


def test_shipped_seed_passes(inputs):
    assert ssc.check_seed_rows(json.loads(SEED.read_text()), *inputs) == []


def test_retired_id_refused(inputs):
    retired, ov = inputs
    rid = next(iter(retired))
    assert any("retired" in p for p in ssc.check_seed_rows([_row(signal_id=rid)], retired, ov))
    assert any("retired" in p for p in ssc.check_seed_rows([_row(signal_id=int(rid))], retired, ov))


@pytest.mark.parametrize("dt", sorted(ssc.NUMERIC_DATA_TYPES))
def test_numeric_without_unit_refused(inputs, dt):
    probs = ssc.check_seed_rows([_row(data_type=dt, unit="")], *inputs)
    assert any("without a unit" in p for p in probs)
    probs = ssc.check_seed_rows([{k: v for k, v in _row(data_type=dt).items() if k != "unit"}], *inputs)
    assert any("without a unit" in p for p in probs)


def test_unit_exemptions(inputs):
    retired, ov = inputs
    g, n = ov["unit_exempt"][0].split("|", 1)
    ok = [
        _row(unit="", signal_group=g, signal_name=n),            # overlay unit_exempt
        _row(unit="", signal_id="1334"),                          # SOME/IP actuator added after the overlay
        _row(unit="", source="fwe-obd", json_field=None),         # default OBD block (spec D9)
        _row(unit="", alias_of_signal_id="5000"),                 # alias rows take their canonical's unit
        _row(unit="", data_type="boolean"),                       # not numeric
    ]
    assert ssc.check_seed_rows(ok, retired, ov) == []
    # 1333 and 1336 are not in the ID exemption
    assert ssc.check_seed_rows([_row(unit="", signal_id="1333")], retired, ov)


def test_emit_json_field_must_be_a_json_field_of_its_id(inputs):
    rows = [_row(emit_json_field="f2"), _row(signal_name="m", json_field="f2", alias_of_signal_id="5000")]
    assert ssc.check_seed_rows(rows, *inputs) == []
    rows = [_row(emit_json_field="other"), _row(signal_name="m", signal_id="5001", json_field="other")]
    assert any("emit_json_field" in p for p in ssc.check_seed_rows(rows, *inputs))


def test_id_with_two_json_fields_needs_emit_json_field(inputs):
    alias = _row(signal_name="m", json_field="f2", alias_of_signal_id="5000")
    probs = ssc.check_seed_rows([_row(), alias], *inputs)
    assert any("no emit_json_field" in p and "5000" in p for p in probs)
    assert ssc.check_seed_rows([_row(emit_json_field="f"), alias], *inputs) == []
    # one field shared by both rows (263 fuel_pressure before 3D.2's emit) is not ambiguous
    assert ssc.check_seed_rows([_row(), dict(alias, json_field="f")], *inputs) == []
    # a pre-D10 `<name>_JsonAlias` pair is exempt; a second alias row ends the exemption (265's case)
    pair = dict(alias, signal_name="n_JsonAlias")
    assert ssc.check_seed_rows([_row(), pair], *inputs) == []
    assert any("no emit_json_field" in p for p in ssc.check_seed_rows([_row(), pair, dict(alias, signal_name="o",
                                                                                         json_field="f3")], *inputs))


def test_mutant_305_without_emit_json_field_refused(inputs):
    """Review g3d2 C1 mutant: drop 305's emit_json_field from the shipped seed -> the check refuses it."""
    rows = json.loads(SEED.read_text())
    prim = [r for r in rows if str(r.get("signal_id")) == "305" and not r.get("alias_of_signal_id")]
    assert len(prim) == 1 and prim[0]["emit_json_field"] == "misfire_count"
    del prim[0]["emit_json_field"]
    assert any("signal_id 305" in p for p in ssc.check_seed_rows(rows, *inputs))


def test_emit_json_field_on_alias_row_refused(inputs):
    rows = [_row(), _row(signal_name="m", json_field="f2", alias_of_signal_id="5000", emit_json_field="f2")]
    assert any("alias row" in p for p in ssc.check_seed_rows(rows, *inputs))


def test_seed_signals_checks_before_any_write(tmp_path, inputs):
    """A bad snapshot raises in snapshot_items(), which signal_plan() calls before seed_table() reads or
    writes either table (dry run and --apply alike)."""
    bad = json.loads(SEED.read_text())
    bad[0] = dict(bad[0], signal_id=next(iter(inputs[0])))
    (tmp_path / "signal_catalog_seed.json").write_text(json.dumps(bad))
    with pytest.raises(ValueError, match="D10 catalog check"):
        ssc.snapshot_items(str(tmp_path / "signal_catalog_seed.json"))


def test_contract_rows_match_the_seeds_alias_attribute():
    """Review g3d2 S1: seed_contract_signals writes 285/222's contract rows as the seed's alias rows, and every other
    contract row as a primary, so a fallback write never adds a second primary row of an ID. Mutant: the
    alias_of_signal_id line dropped -> FAILs."""
    seed = {r["signal_name"]: r for r in json.loads(SEED.read_text()) if r.get("source") == "event-contract-gap"}
    items = [ssc.contract_signal_item(*row) for row in ssc.EVENT_CONTRACT_SIGNALS]
    assert len(items) == 24
    for it in items:
        want = seed[it["signal_name"]]
        assert it.get("alias_of_signal_id") == want.get("alias_of_signal_id"), it["signal_name"]
        assert str(it["signal_id"]) == str(want["signal_id"]) and it["vss_path"] == want["vss_path"]
        assert it["json_field"] == want["json_field"]
    assert {it["signal_name"] for it in items if "alias_of_signal_id" in it} == {"AirbagSystemStatus", "MILStatus"}


# Security review g3d2 S3: a retired-IDs file without a non-empty "retired" object raises, instead of the check
# passing vacuously on {"about": ...}. Mutation proof (2026-12-11, run in place and restored): restore
# data.get('retired', data) -> test_load_check_inputs_refuses_missing_or_empty_retired fails.

def _config_copy(tmp_path, monkeypatch, retired_doc):
    import shutil
    src = Path(ssc.VSS_CONFIG_DIR)
    shutil.copy(src / "cleanup-6.1.json", tmp_path / "cleanup-6.1.json")
    (tmp_path / "retired-ids-6.1.json").write_text(json.dumps(retired_doc))
    monkeypatch.setattr(ssc, "VSS_CONFIG_DIR", str(tmp_path))


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("retired"),
    lambda d: d.update(retired={}),
    lambda d: d.update(retired=["67"]),
], ids=["missing", "empty", "not-an-object"])
def test_load_check_inputs_refuses_missing_or_empty_retired(tmp_path, monkeypatch, mutate):
    doc = json.loads((Path(ssc.VSS_CONFIG_DIR) / "retired-ids-6.1.json").read_text())
    mutate(doc)
    _config_copy(tmp_path, monkeypatch, doc)
    with pytest.raises(ValueError, match='"retired"'):
        ssc._load_check_inputs()


def test_load_check_inputs_copy_of_shipped_file_loads(tmp_path, monkeypatch):
    doc = json.loads((Path(ssc.VSS_CONFIG_DIR) / "retired-ids-6.1.json").read_text())
    _config_copy(tmp_path, monkeypatch, doc)
    retired, _ = ssc._load_check_inputs()
    assert len(retired) == len(doc["retired"]) > 0
