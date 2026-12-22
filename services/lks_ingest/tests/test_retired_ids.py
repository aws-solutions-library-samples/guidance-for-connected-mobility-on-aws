# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Retired signal IDs mapped at LKS ingest (spec 2026-12-07-vss-6-1-signal-alignment D10).

A value carrying a retired ID is stored under the canonical's item; between a retired-ID and a canonical-ID value
for one car the newer ``carTimeMs`` wins (the existing conditional write, ``handler.py`` signal update).

The mapping is gated on env ``RETIRED_ID_REMAP`` (review g3d2 W1): the tests below run with it on (autouse
fixture) except the ``flag off`` section, which pins today's behaviour (wire IDs kept). While on, a block carrying
both a retired ID and its canonical keeps the new decoder seed's source: the canonical's own sample, or the retired
one for decoder_from's 243 <- 61 / 257 <- 50.

Mutation guards:
  M-LKS-RETIRED-OFF  ``retired_ids.canonical`` returns its argument (mapping off)
        → test_retired_id_stored_under_canonical, test_older_retired_does_not_overwrite_newer_canonical,
          test_plan_maps_retired_wire_id FAIL
  M-LKS-FLAG-IGNORED  ``remap_enabled`` returns True regardless of the env
        → test_flag_off_* FAIL
  M-LKS-KEEP-WRONG  ``keep_wire_id`` keeps the other wire ID (canonical over decoder_from source, or retired over
        canonical) → test_both_present_* FAIL
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal

import pytest

_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LKS_INGEST = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for _p in (_SERVICES, _LKS_INGEST):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import retired_ids  # noqa: E402
from _shared import lks_items  # noqa: E402
from ingest_core import plan_message  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_handler import (  # noqa: E402
    _CAR_TIME,
    _MANIFEST,
    _SYNC_ID,
    _make_event,
    _make_lks_data,
    _run,
    _sent_entry,
    _sync_item,
)

_REPO = os.path.abspath(os.path.join(_SERVICES, ".."))
_RETIRED, _CANON = 67, 196
_TIRE_FL = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"
_VIN = "TESTVIN1"


@pytest.fixture(autouse=True)
def _remap_on(monkeypatch, request):
    if "flag_off" in request.node.name:
        monkeypatch.delenv(retired_ids.REMAP_ENV, raising=False)
    else:
        monkeypatch.setenv(retired_ids.REMAP_ENV, "true")


def _seed(signal_ids, canonical_item: dict | None = None) -> dict:
    seed = {(_VIN, lks_items.SYNC_SK): _sync_item({_SYNC_ID: _sent_entry(signal_ids=signal_ids)})}
    if canonical_item is not None:
        seed[(_VIN, lks_items.signal_sk(_CANON))] = canonical_item
    return seed


# ── The bundled file ──────────────────────────────────────────────────────────

def test_bundled_map_loads_every_entry():
    with open(os.path.join(_REPO, "deployment/config/vss/retired-ids-6.1.json"), encoding="utf-8") as fh:
        canon = {int(k): int(v) for k, v in json.load(fh)["retired"].items()}
    assert len(canon) == 68
    assert dict(retired_ids.RETIRED_TO_CANONICAL) == canon


def test_load_failure_is_identity(tmp_path, caplog):
    bad = tmp_path / "r.json"
    bad.write_text("{not json")
    assert retired_ids.load(str(bad)) == {}
    assert retired_ids.load(str(tmp_path / "missing.json")) == {}
    (tmp_path / "e.json").write_text('{"about": "x"}')
    assert retired_ids.load(str(tmp_path / "e.json")) == {}
    assert any(r.levelname == "ERROR" for r in caplog.records)


# ── plan_message ──────────────────────────────────────────────────────────────

def test_plan_maps_retired_wire_id():
    msg = _make_lks_data(_SYNC_ID, _CAR_TIME, [(_RETIRED, "double_value", 31.5), (9_999, "double_value", 1.0)])
    plan = plan_message(_VIN, msg, _sync_item({_SYNC_ID: _sent_entry(signal_ids=[_RETIRED, 9_999])}))
    assert [sv.id for sv in plan.blocks[0].signals] == [_CANON, 9_999]
    assert not plan.rejected


def test_plan_retired_wire_id_kept_when_template_lists_canonical():
    msg = _make_lks_data(_SYNC_ID, _CAR_TIME, [(_RETIRED, "double_value", 31.5)])
    plan = plan_message(_VIN, msg, _sync_item({_SYNC_ID: _sent_entry(signal_ids=[_CANON])}))
    assert [sv.id for sv in plan.blocks[0].signals] == [_CANON]


# ── handler: stored under the canonical, newer carTimeMs wins ─────────────────

def test_retired_id_stored_under_canonical():
    event = _make_event(signals=[(_RETIRED, "double_value", 31.5)])
    st, _, iot, emit = _run(event, state_seed=_seed([_RETIRED]),
                            decoder_names={_MANIFEST: {_RETIRED: _TIRE_FL}})
    assert emit.last["LksValuesWritten"] == 1
    assert st.get(_VIN, lks_items.signal_sk(_RETIRED)) is None
    item = st.get(_VIN, lks_items.signal_sk(_CANON))
    assert item is not None
    assert item[lks_items.F_VALUE] == Decimal("31.5")
    assert item[lks_items.F_SIGNAL_NAME] == _TIRE_FL  # manifest named only the retired ID
    assert len(iot.calls) == 1  # republished: the canonical has a name


def test_canonical_name_kept_when_manifest_has_it():
    event = _make_event(signals=[(_RETIRED, "double_value", 31.5)])
    st, _, _, _ = _run(event, state_seed=_seed([_RETIRED]),
                       decoder_names={_MANIFEST: {_RETIRED: "Vehicle.Old.TireFL", _CANON: _TIRE_FL}})
    assert st.get(_VIN, lks_items.signal_sk(_CANON))[lks_items.F_SIGNAL_NAME] == _TIRE_FL


def test_older_retired_does_not_overwrite_newer_canonical():
    newer = {lks_items.STATE_PK: _VIN, lks_items.STATE_SK: lks_items.signal_sk(_CANON),
             lks_items.F_VALUE: Decimal("33.0"), lks_items.F_CAR_TIME: Decimal(_CAR_TIME + 60_000)}
    event = _make_event(signals=[(_RETIRED, "double_value", 31.5)])
    st, _, _, emit = _run(event, state_seed=_seed([_RETIRED], canonical_item=newer),
                          decoder_names={_MANIFEST: {_RETIRED: _TIRE_FL}})
    assert emit.last["LksValuesStale"] == 1
    assert emit.last["LksValuesWritten"] == 0
    assert st.get(_VIN, lks_items.signal_sk(_CANON))[lks_items.F_VALUE] == Decimal("33.0")
    assert st.get(_VIN, lks_items.signal_sk(_RETIRED)) is None


def test_newer_retired_overwrites_older_canonical():
    older = {lks_items.STATE_PK: _VIN, lks_items.STATE_SK: lks_items.signal_sk(_CANON),
             lks_items.F_VALUE: Decimal("33.0"), lks_items.F_CAR_TIME: Decimal(_CAR_TIME - 60_000)}
    event = _make_event(signals=[(_RETIRED, "double_value", 31.5)])
    st, _, _, emit = _run(event, state_seed=_seed([_RETIRED], canonical_item=older),
                          decoder_names={_MANIFEST: {_RETIRED: _TIRE_FL}})
    assert emit.last["LksValuesWritten"] == 1
    assert st.get(_VIN, lks_items.signal_sk(_CANON))[lks_items.F_VALUE] == Decimal("31.5")


def test_unknown_id_unchanged():
    event = _make_event(signals=[(9_999, "double_value", 2.0)])
    st, _, _, _ = _run(event, state_seed=_seed([9_999]), decoder_names={_MANIFEST: {9_999: "Vehicle.Custom.X"}})
    assert st.get(_VIN, lks_items.signal_sk(9_999))[lks_items.F_VALUE] == Decimal("2.0")


# ── flag off (the default until D7 step 3): today's behaviour ─────────────────

def test_flag_off_keeps_wire_ids(monkeypatch):
    msg = _make_lks_data(_SYNC_ID, _CAR_TIME, [(_RETIRED, "double_value", 31.5), (_CANON, "double_value", 30.0)])
    plan = plan_message(_VIN, msg, _sync_item({_SYNC_ID: _sent_entry(signal_ids=[_RETIRED, _CANON])}))
    assert [(sv.id, sv.value) for sv in plan.blocks[0].signals] == [(_RETIRED, 31.5), (_CANON, 30.0)]
    assert not plan.rejected
    for v in ("false", "", "1", "yes"):
        monkeypatch.setenv(retired_ids.REMAP_ENV, v)
        assert not retired_ids.remap_enabled() and retired_ids.canonical(_RETIRED) == _RETIRED
    monkeypatch.setenv(retired_ids.REMAP_ENV, "TRUE")
    assert retired_ids.canonical(_RETIRED) == _CANON


def test_flag_off_retired_id_stored_under_its_wire_id():
    event = _make_event(signals=[(_RETIRED, "double_value", 31.5)])
    st, _, _, emit = _run(event, state_seed=_seed([_RETIRED]), decoder_names={_MANIFEST: {_RETIRED: _TIRE_FL}})
    assert emit.last["LksValuesWritten"] == 1
    assert st.get(_VIN, lks_items.signal_sk(_RETIRED))[lks_items.F_VALUE] == Decimal("31.5")
    assert st.get(_VIN, lks_items.signal_sk(_CANON)) is None


def test_flag_off_retired_wire_id_not_in_a_canonical_template_is_dropped():
    msg = _make_lks_data(_SYNC_ID, _CAR_TIME, [(_RETIRED, "double_value", 31.5)])
    plan = plan_message(_VIN, msg, _sync_item({_SYNC_ID: _sent_entry(signal_ids=[_CANON])}))
    assert plan.blocks[0].signals == [] and plan.rejected["signal_not_in_template"] == 1


def test_flag_off_canonical_names_unchanged():
    names = {_RETIRED: _TIRE_FL}
    assert retired_ids.canonical_names(names) is names


# ── flag on, one block carrying a retired ID and its canonical (review g3d2 W1) ──

def test_both_present_canonical_sample_kept():
    """67 -> 196 has no decoder_from: the new decoder seed decodes 196's own signal, so 196's sample is kept."""
    for order in ([(_RETIRED, "double_value", 31.5), (_CANON, "double_value", 30.0)],
                  [(_CANON, "double_value", 30.0), (_RETIRED, "double_value", 31.5)]):
        msg = _make_lks_data(_SYNC_ID, _CAR_TIME, order)
        plan = plan_message(_VIN, msg, _sync_item({_SYNC_ID: _sent_entry(signal_ids=[_RETIRED, _CANON])}))
        assert [(sv.id, sv.value) for sv in plan.blocks[0].signals] == [(_CANON, 30.0)], order
        assert plan.rejected == {"retired_duplicate": 1}


def test_both_present_decoder_from_source_kept():
    """243 <- 61 and 257 <- 50 (decoder_from): the retired ID's sample is the one kept, under the canonical."""
    assert retired_ids.DECODER_FROM == {243: 61, 257: 50}
    for retired, canon in ((61, 243), (50, 257)):
        for order in ([(retired, "double_value", 1000.0), (canon, "double_value", 7.0)],
                      [(canon, "double_value", 7.0), (retired, "double_value", 1000.0)]):
            msg = _make_lks_data(_SYNC_ID, _CAR_TIME, order)
            plan = plan_message(_VIN, msg, _sync_item({_SYNC_ID: _sent_entry(signal_ids=[retired, canon])}))
            assert [(sv.id, sv.value) for sv in plan.blocks[0].signals] == [(canon, 1000.0)], (retired, order)


def test_both_present_stores_one_value_in_the_handler():
    event = _make_event(signals=[(61, "double_value", 1000.0), (243, "double_value", 7.0)])
    seed = {(_VIN, lks_items.SYNC_SK): _sync_item({_SYNC_ID: _sent_entry(signal_ids=[61, 243])})}
    st, _, _, emit = _run(event, state_seed=seed, decoder_names={_MANIFEST: {61: "Vehicle.Old", 243: "Vehicle.New"}})
    assert emit.last["LksValuesWritten"] == 1
    assert st.get(_VIN, lks_items.signal_sk(243))[lks_items.F_VALUE] == Decimal("1000.0")
    assert st.get(_VIN, lks_items.signal_sk(61)) is None


def test_keep_wire_id_fallbacks():
    assert retired_ids.keep_wire_id(243, {243}) == 243          # decoder_from source absent: the canonical's own
    assert retired_ids.keep_wire_id(139, {7, 27}) == 7            # two retired IDs, no canonical: the lowest
    assert retired_ids.keep_wire_id(139, {7, 27, 139}) == 139


def test_decoder_from_load_failure_is_empty(tmp_path, caplog):
    assert retired_ids.load_decoder_from(str(tmp_path / "missing.json")) == {}
    (tmp_path / "c.json").write_text('{"merges": {}}')
    assert retired_ids.load_decoder_from(str(tmp_path / "c.json")) == {}
    assert any(r.levelname == "ERROR" for r in caplog.records)


# ── RETIRED_ID_REMAP parsing (security review g3d2 S4) ─────────────────────────
# true/false case-insensitive and stripped; empty or unset = off; anything else = off with one ERROR log per
# distinct value. Mutation proof (2026-12-11, run in place and restored): drop the logger.error call ->
# test_flag_off_invalid_value_logs_error_and_is_off fails; accept "1" as on -> it fails too.

@pytest.mark.parametrize("raw", ["true", "TRUE", " True ", "tRuE\n"])
def test_flag_true_spellings_are_on(monkeypatch, raw):
    monkeypatch.setenv(retired_ids.REMAP_ENV, raw)
    assert retired_ids.remap_enabled()


@pytest.mark.parametrize("raw", ["false", "FALSE", " False ", "", "   "])
def test_flag_off_false_and_empty_are_off_without_error(monkeypatch, caplog, raw):
    monkeypatch.setenv(retired_ids.REMAP_ENV, raw)
    with caplog.at_level("ERROR", logger=retired_ids.logger.name):
        assert not retired_ids.remap_enabled()
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


@pytest.mark.parametrize("raw", ["1", "yes", "ture", "on", "true-ish"])
def test_flag_off_invalid_value_logs_error_and_is_off(monkeypatch, caplog, raw):
    monkeypatch.setattr(retired_ids, "_INVALID_FLAG_VALUES_LOGGED", set())
    monkeypatch.setenv(retired_ids.REMAP_ENV, raw)
    with caplog.at_level("ERROR", logger=retired_ids.logger.name):
        assert not retired_ids.remap_enabled()
        assert retired_ids.canonical(_RETIRED) == _RETIRED
        assert not retired_ids.remap_enabled()
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1, "logged once per distinct value, not per record"
    assert retired_ids.REMAP_ENV in errors[0].getMessage() and repr(raw) in errors[0].getMessage()
