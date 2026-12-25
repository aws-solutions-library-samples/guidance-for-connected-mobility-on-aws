"""Tests for seed_demo_population.py VIN prefix change (task 2.6).

Spec: ADP `.kiro/specs/2026-09-30-cms-adp-convergence-stage1` task 2.6.
Guards that no VEH-CS-DEMO vehicle is emitted with a CSP-prefix VIN after the
re-VIN migration.  All emitted VINs must be MRDN-prefixed.

Run from ``deployment/``::

    ~/connected-mobility-guidance-on-aws/.venv/bin/python -m pytest scripts/tests/test_seed_demo_population_mrd.py -v
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent  # deployment/scripts/
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

# Stub boto3 so seed_demo_population can be imported without real credentials.
import unittest.mock as mock
sys.modules.setdefault("boto3", mock.MagicMock())
# Do NOT stub botocore itself — other tests in this directory need real botocore.stub
_botocore_exceptions = mock.MagicMock()
_botocore_exceptions.ClientError = Exception
sys.modules.setdefault("botocore.exceptions", _botocore_exceptions)


def _load_module():
    """Import seed_demo_population; re-import so each test gets a fresh state."""
    for mod in list(sys.modules.keys()):
        if "seed_demo_population" in mod:
            del sys.modules[mod]
    import seed_demo_population as sdp  # noqa: PLC0415
    return sdp


class TestOnboardVehicleVinPrefix:
    """_new_onboard_vehicles() must emit MRDN VINs, not CSPR."""

    def test_no_csp_prefix_in_onboard_vins(self):
        sdp = _load_module()
        vehicles = sdp._new_onboard_vehicles(79)  # CS-DEMO 0001..0069 onboard + overflow
        for v in vehicles:
            vin = v["vin"]
            assert not vin.startswith("CSPR"), (
                f"Onboard vehicle {v['vehicleId']} still has CSP-prefix VIN {vin!r}. "
                "Task 2.6 requires MRDN VINs."
            )

    def test_all_onboard_vins_start_with_mrdn(self):
        sdp = _load_module()
        vehicles = sdp._new_onboard_vehicles(69)
        for v in vehicles:
            assert v["vin"].startswith("MRDN"), (
                f"VEH {v['vehicleId']} vin={v['vin']!r} does not start with MRDN"
            )

    def test_onboard_vin_matches_revin_map(self):
        """Each emitted VIN must equal revin_map.new_vin_for_seed('csp', seq)."""
        from revin_map import new_vin_for_seed
        sdp = _load_module()
        vehicles = sdp._new_onboard_vehicles(69)
        for i, v in enumerate(vehicles):
            seq = i + 1
            expected = new_vin_for_seed("csp", seq)
            assert v["vin"] == expected, (
                f"Vehicle seq={seq} vin={v['vin']!r} != expected {expected!r}"
            )

    def test_onboard_vin_iso3779_shape(self):
        """All VINs must be 17 uppercase alphanumeric (no I, O, Q)."""
        import re
        pattern = re.compile(r'^[A-HJ-NPR-Z0-9]{17}$')
        sdp = _load_module()
        for v in sdp._new_onboard_vehicles(69):
            assert pattern.fullmatch(v["vin"]), (
                f"VIN {v['vin']!r} is not ISO 3779 shaped"
            )


class TestMistralVehicleVinPrefix:
    """_new_mistral_vehicles() must also emit MRDN VINs."""

    def test_no_csp_prefix_in_mistral_vins(self):
        sdp = _load_module()
        vehicles = sdp._new_mistral_vehicles(10)
        for v in vehicles:
            assert not v["vin"].startswith("CSPR"), (
                f"Mistral vehicle {v['vehicleId']} still has CSP-prefix VIN {v['vin']!r}"
            )

    def test_mistral_vins_start_with_mrdn(self):
        sdp = _load_module()
        for v in sdp._new_mistral_vehicles(10):
            assert v["vin"].startswith("MRDN"), (
                f"Mistral {v['vehicleId']} vin={v['vin']!r}"
            )

    def test_mistral_vin_matches_revin_map(self):
        from revin_map import new_vin_for_seed
        sdp = _load_module()
        for i, v in enumerate(sdp._new_mistral_vehicles(10)):
            seq = 70 + i
            expected = new_vin_for_seed("csp", seq)
            assert v["vin"] == expected, (
                f"Mistral seq={seq}: got {v['vin']!r}, expected {expected!r}"
            )


class TestRegressionNoCSPRAnywhere:
    """Regression guard: the VIN values in both generators must never contain CSPR."""

    def test_no_cspr_in_combined_output(self):
        sdp = _load_module()
        all_vehicles = sdp._new_onboard_vehicles(69) + sdp._new_mistral_vehicles(10)
        bad = [v["vin"] for v in all_vehicles if "CSPR" in v["vin"]]
        assert bad == [], f"Found CSP-prefix VINs: {bad}"

    def test_sequence_range_does_not_collide_with_mrdn_base(self):
        """VINs for seq 1..79 must be in the MRDN 1M+ block, not the base 0..999999 block."""
        from revin_map import new_vin_for_seed
        sdp = _load_module()
        for v in sdp._new_onboard_vehicles(69) + sdp._new_mistral_vehicles(10):
            vin = v["vin"]
            # MRDN 1M+ block: MRDN0001000001 .. MRDN0001999999
            seq_num = int(vin[4:])  # MRDN + 13 digits
            assert seq_num >= 1_000_001, (
                f"VIN {vin!r} seq_num {seq_num} is in the base MRD block (<1M), "
                "which would collide with live MRD vehicles"
            )
            assert seq_num < 2_000_000, (
                f"VIN {vin!r} seq_num {seq_num} is in the DEM block (2M+), "
                "indicating wrong offset"
            )
