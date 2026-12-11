"""The diag-fault and edge-interface seeds refuse a catalog path that maps to None.

``generate_decoder_manifest.catalog_ids_from_rows`` (via ``_decoder_rows_and_catalog_ids``) maps a vss_path that two
catalog rows give different IDs to None (issues/2026-12-08-generator-obd-custom-trust-row-id). Before, the seeds got
the last row's ID; now they must refuse instead of planning a row with ``signalId: None`` or crashing on ``int(None)``.

Mutants (each caught here): S1 diag seed checks only ``in`` again; S2 edge seed skips None paths.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import seed_diag_fault_signals as diag  # noqa: E402
import seed_edge_interface_signals as edge  # noqa: E402

# The same fixture test_seed_diag_fault_signals.py reads (its catalogIds hold the 24 diag FQNs).
_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "decoder_rows_cms_fleet_v3_2026_12_02.json")


def _diag_ids():
    return dict(json.load(open(_FIXTURE))["catalogIds"])


def test_diag_seed_refuses_an_ambiguous_fqn():
    ids = _diag_ids()
    assert len(diag.diag_fault_rows(ids)) == 24   # control
    fqn = diag.DIAG_SIGNAL_FQN[diag.DIAG_FAULT_SIGNALS_457[0][0]]   # one of the 24 diag FQNs
    assert fqn in ids
    ids[fqn] = None
    with pytest.raises(ValueError, match="Missing catalog IDs"):
        diag.diag_fault_rows(ids)


def test_edge_seed_refuses_an_ambiguous_catalog_path():
    assert edge.plan([], {})   # control: the plan builds from an empty catalog
    with pytest.raises(ValueError, match=r"'Vehicle\.Some\.Path' different signal IDs"):
        edge.plan([], {"Vehicle.Some.Path": None})
