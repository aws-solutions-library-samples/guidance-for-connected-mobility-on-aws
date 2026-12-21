# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""clear_false_coolant_dtcs.py reads the reading from ``triggerDetail`` on rows written since
2026-12-08, when Flink stopped appending it to the description
(issues/2026-12-08-alert-text-engineering-suffix/).

Without this, a new row (clean description) has no reading, and a genuine overheat P0217 from
the coolant rule is classified "residue" and cleared by ``--include-residue``.
Mutant caught: row_actual ignores triggerDetail -> test_new_genuine_overheat_is_kept_not_residue.
"""
import os
import sys

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, _SCRIPTS)
import clear_false_coolant_dtcs as mod  # noqa: E402

OVERHEAT = "maintenance.coolant_critical_overheat"
WORDS = "Engine coolant critically overheated — stop driving"


def _new_row(actual, trigger=OVERHEAT):
    return {"vehicleId": "VEH-A", "timestamp": 1, "code": "P0217", "status": "ACTIVE", "clearedDate": "",
            "description": WORDS, "source": "flink-maintenance-processor", "triggerEventId": trigger,
            "triggerDetail": f"coolant_temp > 257.0 (actual: {actual:.1f})"}


def test_new_false_row_is_false():
    threshold = mod.COOLANT_RULES["P0217"][1]
    assert mod.classify(_new_row(threshold - 50)) == "false"


def test_new_genuine_overheat_is_kept_not_residue():
    threshold = mod.COOLANT_RULES["P0217"][1]
    assert mod.classify(_new_row(threshold + 3)) is None


def test_trigger_detail_wins_over_an_old_suffix():
    threshold = mod.COOLANT_RULES["P0217"][1]
    row = _new_row(threshold + 3)
    row["description"] = f"{WORDS} — coolant_temp > 125.0 (actual: 185.1)"
    assert mod.row_actual(row) == threshold + 3
    assert mod.classify(row) is None


def test_row_without_either_reading_is_still_residue():
    row = _new_row(0)
    del row["triggerDetail"]
    assert mod.row_actual(row) is None
    assert mod.classify(row) == "residue"
