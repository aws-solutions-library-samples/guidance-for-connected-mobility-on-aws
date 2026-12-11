# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Consolidation guard: audit and clear scripts must both derive from the shared classifier.

Spec: .kiro/specs/2026-09-29-dtc-clear-and-injection-truth-model/ (Fix Group 15, task 15.7)

WHY THIS TEST EXISTS
--------------------
Before task 15.7, three copies of the vehicle-classification rule existed:

  1. ``services/_shared/vehicle_data_source.classify_vehicle_data_source``
     (the shared source of truth, introduced by task 15.1)
  2. ``audit_dtc_active_rows._vehicle_data_source``
     (an inline copy with its own ``_FWE_DATA_SOURCES`` / ``_OEM1_DATA_SOURCES``)
  3. ``clear_stale_dtc_rows._is_cloud_classified``
     (which imported copy 2 via ``from audit_dtc_active_rows import _vehicle_data_source``)

After task 15.7 both scripts import the shared module directly.  This file
asserts that the mapping is consistent across the full decision matrix, so a
future refactor cannot silently fork the logic again.

DECISION MATRIX
---------------
Input: (dataSource value, oem_source value) → expected shared result

  ('cloud-telemetry', absent)  → 'cloud'
  ('cloud-oem1',      absent)  → 'cloud'    ← non-vacuous cloud-oem1 check
  ('vehicle-telemetry', absent)→ 'vehicle'
  ('onboard-fwe',     absent)  → 'vehicle'
  (absent,            'oem1')  → 'cloud'    ← dual-read legacy fallback
  (absent,            absent)  → None       ← fail-closed
  ('unrecognised',    absent)  → None       ← fail-closed

The same inputs are passed to ``audit_dtc_active_rows._vehicle_data_source``
(the TSV-display wrapper) and ``clear_stale_dtc_rows._is_cloud_classified``
(the eligibility guard) to verify both scripts produce the expected behaviour
for every case.
"""
from __future__ import annotations

import os
import sys

import pytest

# conftest.py (one directory up) already adds _SERVICES_ROOT to sys.path before
# any test file is collected, so the _shared import below is always resolvable.
# The scripts directory is added here so the script modules are importable even
# when this file is run standalone (e.g. pytest tests/test_vehicle_data_source_consolidation.py).
_SCRIPTS = os.path.join(os.path.dirname(__file__), "..")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import audit_dtc_active_rows as audit_mod  # noqa: E402
import clear_stale_dtc_rows as clear_mod   # noqa: E402
from _shared.vehicle_data_source import classify_vehicle_data_source  # noqa: E402


# ── Helpers ───────────────────────────────────────────────────────────────────

def _veh(data_source=None, oem_source=None) -> dict:
    """Build a minimal vehicle item with the given attribute values."""
    item: dict = {"vehicleId": "MATRIX-VEH"}
    if data_source is not None:
        item["dataSource"] = data_source
    if oem_source is not None:
        item["oem_source"] = oem_source
    return item


# ── Decision matrix (shared module) ──────────────────────────────────────────

@pytest.mark.parametrize("item,expected_shared", [
    (_veh("cloud-telemetry"),          "cloud"),
    (_veh("cloud-oem1"),               "cloud"),    # non-vacuous cloud-oem1
    (_veh("vehicle-telemetry"),        "vehicle"),
    (_veh("onboard-fwe"),              "vehicle"),
    (_veh(oem_source="oem1"),          "cloud"),    # legacy dual-read fallback
    (_veh(),                           None),       # absent → fail closed
    (_veh("unrecognised-source"),      None),       # unrecognised → fail closed
])
def test_shared_module_classification(item, expected_shared):
    """Verify classify_vehicle_data_source returns the expected value for each matrix row."""
    assert classify_vehicle_data_source(item) == expected_shared


# ── Audit wrapper (display string mapping) ────────────────────────────────────

@pytest.mark.parametrize("item,expected_audit", [
    (_veh("cloud-telemetry"),          "cloud-telemetry"),
    (_veh("cloud-oem1"),               "cloud-telemetry"),   # cloud-oem1 maps to 'cloud-telemetry' display
    (_veh("vehicle-telemetry"),        "vehicle-telemetry"),
    (_veh("onboard-fwe"),              "vehicle-telemetry"),
    (_veh(oem_source="oem1"),          "cloud-telemetry"),   # dual-read fallback
    (_veh(),                           "(missing)"),          # absent with no fallback
    (_veh("unrecognised-source"),      "unknown(unrecognised-source)"),  # unrecognised
])
def test_audit_wrapper_maps_shared_output(item, expected_audit):
    """audit_dtc_active_rows._vehicle_data_source must map the shared module's output
    to the TSV display strings it has always produced.

    This test ensures the wrapper is not only consistent with the shared module
    but also preserves the exact string values expected by the TSV column and the
    _verdict() check (``== "vehicle-telemetry"``).
    """
    assert audit_mod._vehicle_data_source(item) == expected_audit


# ── Clear script cloud guard ──────────────────────────────────────────────────

@pytest.mark.parametrize("item,expected_is_cloud", [
    (_veh("cloud-telemetry"),          True),
    (_veh("cloud-oem1"),               True),    # non-vacuous cloud-oem1 check
    (_veh("vehicle-telemetry"),        False),
    (_veh("onboard-fwe"),              False),
    (_veh(oem_source="oem1"),          True),    # dual-read fallback: refused
    (_veh(),                           False),   # absent → not cloud → eligible
    (_veh("unrecognised-source"),      False),   # unrecognised → not cloud → eligible
])
def test_clear_script_is_cloud_classified(item, expected_is_cloud):
    """clear_stale_dtc_rows._is_cloud_classified must return True for every cloud case.

    Vehicles with absent or unrecognised dataSource are NOT cloud-classified
    and therefore ARE eligible for clearing (the refuse-on-None behaviour is
    the audit script's responsibility for its CLEAR_STALE verdict, not the
    clear script's cloud-vehicle guard).
    """
    assert clear_mod._is_cloud_classified(item) == expected_is_cloud


def test_clear_script_none_vehicle_is_not_cloud_classified():
    """_is_cloud_classified(None) must return False (orphan rows are eligible)."""
    assert clear_mod._is_cloud_classified(None) is False


# ── Cross-script agreement ────────────────────────────────────────────────────

@pytest.mark.parametrize("item", [
    _veh("cloud-telemetry"),
    _veh("cloud-oem1"),
    _veh("vehicle-telemetry"),
    _veh("onboard-fwe"),
    _veh(oem_source="oem1"),
    _veh(),
    _veh("unrecognised-source"),
])
def test_audit_and_clear_scripts_agree_on_cloud_classification(item):
    """Both scripts must agree on whether a vehicle is cloud-classified.

    ``audit_dtc_active_rows._vehicle_data_source(item) == "cloud-telemetry"``
    and ``clear_stale_dtc_rows._is_cloud_classified(item)`` must be consistent:
    when the audit says cloud, the clear script must refuse; when the audit says
    vehicle, the clear script must not refuse.

    Since both now delegate to ``classify_vehicle_data_source``, this is an
    end-to-end regression guard: a future fork of either script's logic will
    cause this test to fail.
    """
    audit_says_cloud = audit_mod._vehicle_data_source(item) == "cloud-telemetry"
    clear_says_cloud = clear_mod._is_cloud_classified(item)
    assert audit_says_cloud == clear_says_cloud, (
        f"Scripts disagree for item={item!r}: "
        f"audit={audit_mod._vehicle_data_source(item)!r} "
        f"clear._is_cloud_classified={clear_says_cloud}"
    )



# ── 4th copy: reinject_demo_dtcs._is_fwe_class (review Cycle 2, Warning 1) ────
#
# This function was the 4th copy of the classification rule and it diverged
# FAIL-OPEN on two of the seven matrix cases: an absent dataSource with no
# oem_source, and an unrecognised dataSource value. Both returned True, i.e.
# "inject a fault into this vehicle", where the shared classifier returns None
# and every other caller refuses. It had no test coverage at all, so nothing
# failed when it drifted. These tests close that gap and pin the fail-closed
# direction, which is the safe one for a write.

import reinject_demo_dtcs as reinject_mod  # noqa: E402


@pytest.mark.parametrize("item,expected_is_fwe", [
    (_veh("vehicle-telemetry"),   True),    # the one injectable class
    (_veh("onboard-fwe"),         True),    # legacy spelling, same class
    (_veh("cloud-telemetry"),     False),
    (_veh("cloud-oem1"),          False),   # legacy cloud spelling
    (_veh(oem_source="oem1"),     False),   # legacy dual-read fallback
    (_veh(),                      False),   # absent → FAIL CLOSED (was True)
    (_veh("unrecognised-source"), False),   # unrecognised → FAIL CLOSED (was True)
])
def test_reinject_is_fwe_class(item, expected_is_fwe):
    """_is_fwe_class must admit only 'vehicle'-classified vehicles.

    The two previously-divergent cases are the last two rows. A regression to the
    old ``return vehicle_item.get("oem_source") != "oem1"`` tail flips both to
    True and fails here.
    """
    assert reinject_mod._is_fwe_class(item) is expected_is_fwe


@pytest.mark.parametrize("item", [
    _veh("cloud-telemetry"),
    _veh("cloud-oem1"),
    _veh("vehicle-telemetry"),
    _veh("onboard-fwe"),
    _veh(oem_source="oem1"),
    _veh(),
    _veh("unrecognised-source"),
])
def test_all_four_copies_agree_on_injectability(item):
    """All four callers must derive the same answer from the shared classifier.

    Injectable (reinject) and clearable-by-the-bulk-script are complements of
    'cloud' in different directions, so the invariant is stated in terms of the
    shared classifier rather than by comparing the two booleans directly:

      _is_fwe_class(item) is True   iff  classify(item) == 'vehicle'
      _is_cloud_classified(item)    iff  classify(item) == 'cloud'

    An unclassifiable vehicle (classify → None) must be refused by BOTH — that is
    the property Warning 1 found broken, and the one a future 'simplification'
    would break again.
    """
    shared = classify_vehicle_data_source(item)
    assert reinject_mod._is_fwe_class(item) is (shared == "vehicle"), (
        f"reinject disagrees with shared classifier on {item!r}: shared={shared!r}"
    )
    assert clear_mod._is_cloud_classified(item) is (shared == "cloud"), (
        f"clear script disagrees with shared classifier on {item!r}: shared={shared!r}"
    )
    if shared is None:
        assert reinject_mod._is_fwe_class(item) is False
        assert clear_mod._is_cloud_classified(item) is False
