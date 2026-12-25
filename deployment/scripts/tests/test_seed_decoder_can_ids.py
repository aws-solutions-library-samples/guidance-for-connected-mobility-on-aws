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


# test_seed_decoder_manifest_refuses_before_any_write: removed (retire spec T10.3). seed_decoder_manifest() no longer writes the retired baseline partition (retire spec D4); the same properties are tested on decoder_rows.candidate_rows in test_decoder_rows.py (catalog IDs only, missing or ambiguous FQN refused, unique IDs, seed_decoder_manifest writes nothing).


# test_seed_decoder_manifest_reads_every_catalog_page_and_writes_catalog_ids: removed (retire spec T10.3). seed_decoder_manifest() no longer writes the retired baseline partition (retire spec D4); the same properties are tested on decoder_rows.candidate_rows in test_decoder_rows.py (catalog IDs only, missing or ambiguous FQN refused, unique IDs, seed_decoder_manifest writes nothing).


