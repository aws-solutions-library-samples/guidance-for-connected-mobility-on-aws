# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for _shared.vss_aliases (VSS 6.1 spec D8 input aliases).

Old paths come from the canonical renames file, never literals (spec D5).
"""
from __future__ import annotations

import json
import logging
import pathlib

import pytest

import _shared.vss_aliases as va

_CANONICAL = (pathlib.Path(__file__).resolve().parents[3]
              / "deployment" / "config" / "vss" / "renames-6.1.json")


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(va, "_CACHE", None)
    yield
    va._CACHE = None


def _renames() -> dict:
    return json.loads(_CANONICAL.read_text(encoding="utf-8"))


def test_source_copy_loads_and_equals_canonical(monkeypatch, tmp_path):
    monkeypatch.setattr(va, "_BUNDLED_PATH", tmp_path / "absent.json")
    assert va.load_renames() == _renames()


def test_bundled_copy_wins_over_source(monkeypatch, tmp_path):
    old, new = next(iter(_renames().items()))
    bundled = tmp_path / "renames-6.1.json"
    bundled.write_text(json.dumps({old: new}), encoding="utf-8")
    monkeypatch.setattr(va, "_BUNDLED_PATH", bundled)
    assert va.load_renames() == {old: new}


def test_neither_copy_is_an_error_not_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(va, "_BUNDLED_PATH", tmp_path / "a.json")
    monkeypatch.setattr(va, "_SOURCE_PATH", tmp_path / "b.json")
    with pytest.raises(va.RenamesUnavailable):
        va.load_renames()


@pytest.mark.parametrize("bad", [{}, [], {"Vehicle.A": "Vehicle.A"},
                                 {"Vehicle.A": "Vehicle.B", "Vehicle.B": "Vehicle.C"},
                                 {"Speed": "Vehicle.Speed"}])
def test_malformed_file_refused(monkeypatch, tmp_path, bad):
    p = tmp_path / "renames-6.1.json"
    p.write_text(json.dumps(bad), encoding="utf-8")
    monkeypatch.setattr(va, "_BUNDLED_PATH", p)
    with pytest.raises(va.RenamesUnavailable):
        va.load_renames()


def test_old_path_resolves_to_new_with_warn(caplog):
    old, new = next(iter(_renames().items()))
    with caplog.at_level(logging.WARNING, logger=va.__name__):
        assert va.resolve_alias(old, {new}, context="t") == (new, old)
    assert old in caplog.text and new in caplog.text


def test_current_path_wins_over_rename_entry():
    old, new = next(iter(_renames().items()))
    # Before a row's rename lands its old path is still current: keep it.
    assert va.resolve_alias(old, {old, new}) == (old, None)


def test_old_path_whose_new_path_is_unknown_is_not_aliased():
    old, _new = next(iter(_renames().items()))
    assert va.resolve_alias(old, {"Vehicle.Unrelated"}) == (old, None)


def test_unknown_path_passes_through():
    assert va.resolve_alias("Vehicle.Not.A.Signal", set()) == ("Vehicle.Not.A.Signal", None)
