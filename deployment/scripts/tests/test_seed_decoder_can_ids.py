"""seed_decoder_and_campaign: CAN signal IDs come only from the signal catalog.

A FQN the catalog lacks is refused before any decoder-manifest write; it is never given its
alphabetical position (issues/2026-12-07-signal-catalog-positional-id-collision).
"""
from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import MagicMock

import pytest

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


@pytest.fixture()
def seed_mod():
    """Import seed_decoder_and_campaign with boto3 replaced (no AWS calls)."""
    mock_boto3 = MagicMock()
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "boto3", mock_boto3)
        sys.modules.pop("seed_decoder_and_campaign", None)
        mod = importlib.import_module("seed_decoder_and_campaign")
    yield mod
    sys.modules.pop("seed_decoder_and_campaign", None)


class _Table:
    """A fake DDB Table: put_item records; scan pages through `pages`."""

    def __init__(self, pages=None):
        self.pages = pages or []
        self.puts = []
        self.scans = []

    def put_item(self, Item):
        self.puts.append(Item)

    def scan(self, **kwargs):
        self.scans.append(kwargs)
        return self.pages[len(self.scans) - 1]


def _sig(fqn):
    return (fqn, 291, 0, 16, 1.0, 0.0, False, False)


def test_can_signal_ids_uses_catalog_ids_in_order(seed_mod):
    ids = seed_mod.can_signal_ids([_sig("Vehicle.A"), _sig("Vehicle.B")], {"Vehicle.A": 9, "Vehicle.B": 4})
    assert ids == [9, 4]


def test_can_signal_ids_refuses_uncatalogued_fqn_not_given_its_position(seed_mod):
    # "Vehicle.A.Unknown" is position 1, and 1 is Vehicle.B.Real's catalog ID.
    with pytest.raises(RuntimeError, match=r"1 CAN signal FQN\(s\) have no signal_id .*: Vehicle\.A\.Unknown$"):
        seed_mod.can_signal_ids([_sig("Vehicle.A.Unknown"), _sig("Vehicle.B.Real")], {"Vehicle.B.Real": 1})


def test_seed_decoder_manifest_refuses_before_any_write(seed_mod, monkeypatch):
    catalog = _Table(pages=[{"Items": [{"vss_path": "Vehicle.B.Real", "signal_id": 1}]}])
    decoder = _Table()
    monkeypatch.setattr(seed_mod, "CAN_SIGNALS", [_sig("Vehicle.A.Unknown"), _sig("Vehicle.B.Real")])
    monkeypatch.setattr(seed_mod, "dynamodb", MagicMock(Table=lambda name: catalog if "signal-catalog" in name else decoder))

    with pytest.raises(RuntimeError, match=r"Vehicle\.A\.Unknown"):
        seed_mod.seed_decoder_manifest()
    assert decoder.puts == []


def test_seed_decoder_manifest_reads_every_catalog_page_and_writes_catalog_ids(seed_mod, monkeypatch):
    catalog = _Table(pages=[
        {"Items": [{"vss_path": "Vehicle.A", "signal_id": 7}], "LastEvaluatedKey": {"k": "1"}},
        {"Items": [{"vss_path": "Vehicle.B", "signal_id": 3}]},
    ])
    decoder = _Table()
    monkeypatch.setattr(seed_mod, "CAN_SIGNALS", [_sig("Vehicle.B"), _sig("Vehicle.A")])
    monkeypatch.setattr(seed_mod, "dynamodb", MagicMock(Table=lambda name: catalog if "signal-catalog" in name else decoder))

    seed_mod.seed_decoder_manifest()

    assert catalog.scans[1]["ExclusiveStartKey"] == {"k": "1"}
    written = {p["fullyQualifiedName"]: p["signalId"] for p in decoder.puts if p["sk"].startswith("SIGNAL_DECODER#")}
    assert written == {"Vehicle.A": 7, "Vehicle.B": 3}
