"""Tests for the EV offboard row constants in reshape_demo_fleets.py (task 2.16).

Spec: ADP `.kiro/specs/2026-09-30-cms-adp-convergence-stage1` task 2.16.

These tests pin the properties that matter after the U6 re-VIN rename:
- FLEET4_ID equals the Meridian EV offboard slug
- EV_ROWS has exactly 6 entries, all matching ``^MRDN\\d{13}$``
- EV_MODEL is one of the U6.1 working defaults
- No 5YJ literals, no Tesla brand strings, no Model 3 references

Run::

    cd ~/cms-wt-adp-convergence
    ~/connected-mobility-guidance-on-aws/.venv/bin/python -m pytest \\
        deployment/scripts/tests/test_reshape_demo_fleets_evrows.py -v
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

# Stub boto3 so reshape_demo_fleets can be imported without real credentials.
import unittest.mock as mock
sys.modules.setdefault("boto3", mock.MagicMock())
# Do NOT stub botocore itself — other tests in this directory need real botocore.stub
_botocore_exceptions = mock.MagicMock()
_botocore_exceptions.ClientError = Exception
sys.modules.setdefault("botocore.exceptions", _botocore_exceptions)
sys.modules.setdefault("seed_fleet_enrollment", mock.MagicMock(
    DEFAULT_BACKUP_DIR=".",
    reconcile=mock.MagicMock(),
))

import reshape_demo_fleets as rdf  # noqa: E402
import rename_tesla_fleet as rtf  # noqa: E402


_EV_ROWS_SOURCE = Path(_SCRIPTS / "reshape_demo_fleets.py").read_text(encoding="utf-8")


class TestFLEET4IdIsNewFleet:
    """FLEET4_ID must equal the Meridian EV offboard slug, not the legacy slug."""

    def test_fleet4_id_is_meridian_ev_offboard(self):
        assert rdf.FLEET4_ID == rtf._DEFAULT_NEW_FLEET_ID, (
            f"FLEET4_ID={rdf.FLEET4_ID!r} does not match rename_tesla_fleet default "
            f"{rtf._DEFAULT_NEW_FLEET_ID!r}"
        )

    def test_fleet4_id_starts_with_fleet_meridian(self):
        assert rdf.FLEET4_ID.startswith("FLEET-MERIDIAN"), (
            f"FLEET4_ID={rdf.FLEET4_ID!r} does not have FLEET-MERIDIAN prefix"
        )


class TestEVRowsShape:
    """EV_ROWS must have exactly 6 MRDN VINs."""

    def test_ev_rows_has_six_entries(self):
        assert len(rdf.EV_ROWS) == 6, (
            f"EV_ROWS has {len(rdf.EV_ROWS)} entries, expected 6"
        )

    def test_all_ev_rows_match_mrdn_pattern(self):
        pattern = re.compile(r'^MRDN\d{13}$')
        for vin in rdf.EV_ROWS:
            assert pattern.fullmatch(vin), (
                f"EV_ROWS entry {vin!r} does not match ^MRDN\\d{{13}}$"
            )

    def test_ev_rows_values_match_revin_map(self):
        """Each EV row VIN must equal new_vin_for_seed('5yj', k) for k in 1..6."""
        from revin_map import new_vin_for_seed
        for i, vin in enumerate(rdf.EV_ROWS):
            k = i + 1
            expected = new_vin_for_seed("5yj", k)
            assert vin == expected, (
                f"EV_ROWS[{i}]={vin!r} != new_vin_for_seed('5yj', {k})={expected!r}"
            )

    def test_ev_rows_are_unique(self):
        assert len(set(rdf.EV_ROWS)) == len(rdf.EV_ROWS), "EV_ROWS has duplicates"


class TestEVModelAndYear:
    """EV_MODEL must be one of the U6.1 working defaults."""

    def test_ev_model_is_valid_u6_choice(self):
        valid = {"Trailwind", "Voltaic"}
        assert rdf.EV_MODEL in valid, (
            f"EV_MODEL={rdf.EV_MODEL!r} is not in valid U6.1 choices {valid}"
        )

    def test_ev_year_is_2024(self):
        assert rdf.EV_YEAR == "2024", (
            f"EV_YEAR={rdf.EV_YEAR!r} should be '2024' per the original Tesla row creation"
        )


class TestNoLegacyLiteralsInSourceFile:
    """Guard: legacy VIN/brand strings must not appear in reshape_demo_fleets.py source."""

    def test_no_5yj_literal_in_source(self):
        """No 5YJ VIN literal (only referencing it as a non-MRD WMI concept in comments)."""
        # The literal 5YJ3E1EA1PF VIN shape must not appear
        forbidden = re.compile(r'5YJ3E1EA1PF\d{6}')
        assert not forbidden.search(_EV_ROWS_SOURCE), (
            "reshape_demo_fleets.py contains a literal 5YJ VIN string. "
            "Use EV_ROWS (populated from revin_map) instead."
        )

    def test_no_tesla_brand_in_source(self):
        # "Tesla" should not appear as a data value or identifier
        # Allow "non-MRD" style references but not "Tesla" as a make/brand/fleet
        matches = [m.start() for m in re.finditer(r'\bTesla\b', _EV_ROWS_SOURCE)]
        assert len(matches) == 0, (
            f"reshape_demo_fleets.py contains {len(matches)} 'Tesla' occurrence(s). "
            "Remove them; use 'Meridian' make."
        )

    def test_no_model_3_literal_in_source(self):
        assert "Model 3" not in _EV_ROWS_SOURCE, (
            "reshape_demo_fleets.py contains 'Model 3' literal — should be EV_MODEL"
        )

    def test_no_fleet_tesla_offboard_literal_in_source(self):
        # The historical fleet name must not appear as a code literal
        forbidden = "FLEET-" + "TESLA" + "-OFFBOARD"
        assert forbidden not in _EV_ROWS_SOURCE, (
            f"reshape_demo_fleets.py contains the literal legacy fleet ID. "
            "Use FLEET4_ID (imported from rename_tesla_fleet) instead."
        )
