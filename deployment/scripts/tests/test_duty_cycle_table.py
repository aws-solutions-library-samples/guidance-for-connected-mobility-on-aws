# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The shared duty-cycle table's CMS copy: byte pin, ADP copy, fields and the rental share.

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` task 4.1 (risk R5). The table lives in
ADP ``platform-foundation/source/data-products/_shared/duty_cycle.yaml``; this repo
vendors it at ``deployment/config/duty_cycle.yaml``. Both repos pin the same sha256 and each
compares against the other's copy when it is on disk (``ADP_REPO_ROOT`` points at an ADP
worktree; the default is the sibling checkout). Editing either copy fails both repos.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TABLE = _REPO_ROOT / "deployment" / "config" / "duty_cycle.yaml"

#: sha256 of duty_cycle.yaml. The same digest is pinned in ADP
#: platform-foundation/tests/test_duty_cycle_table.py.
_TABLE_SHA256 = "11fb5bcbf997c48c4687c83ec54696480eab821566890cb44ec8079139678cc1"

#: FI stage E calibrates rental on-rent days to the rental driving-day share (its D3).
_STAGE_E_RENTAL_TARGET = 0.73
_TOLERANCE = 0.05

_DEMO_FLEETS = ("demo-lastmile-delivery", "demo-field-service", "demo-city-public",
                "demo-rental-carshare")
_TRIP_FIELDS = {"trips_per_day", "miles_per_trip", "operating_hours", "timezone",
                "avg_speed_mph", "safety_event_rate"}


def _adp_copy() -> Path:
    root = Path(os.environ.get("ADP_REPO_ROOT", _REPO_ROOT.parent / "automotive-data-platform-on-aws"))
    return root / "platform-foundation" / "source" / "data-products" / "_shared" / "duty_cycle.yaml"


def _table() -> dict:
    return yaml.safe_load(_TABLE.read_text())


def _share(row: dict) -> float:
    if "weekdays" in row:
        return len(set(row["weekdays"])) / 7.0
    return float(row["days_per_week"]) / 7.0


def test_table_is_byte_pinned():
    assert hashlib.sha256(_TABLE.read_bytes()).hexdigest() == _TABLE_SHA256


def test_table_equals_the_adp_copy():
    """Skipped only when ADP's copy is not on disk (the public mirror, or before ADP's
    copy has landed); the pin above always runs."""
    adp = _adp_copy()
    if not adp.exists():
        pytest.skip(f"ADP copy not found at {adp}")
    assert adp.read_bytes() == _TABLE.read_bytes()


def test_rental_driving_day_share_matches_stage_e_calibration():
    share = _share(_table()["demo-rental-carshare"])
    assert abs(share - _STAGE_E_RENTAL_TARGET) <= _TOLERANCE, (
        f"rental driving-day share {share:.1%} is not within {_TOLERANCE:.0%} of stage E's "
        f"{_STAGE_E_RENTAL_TARGET:.0%} calibration; change both or neither"
    )


def test_each_demo_fleet_row_carries_every_trip_field():
    """The backfill, top-up and planner read these fields (tasks 5.x, 6.2); the planner
    passes ``safety_event_rate`` as the simulator's ``--safety-rate``, which must be in (0, 1)."""
    table = _table()
    assert set(table) == set(_DEMO_FLEETS) | {"default"}
    for fleet in _DEMO_FLEETS:
        row = table[fleet]
        assert _TRIP_FIELDS <= set(row), fleet
        assert ("weekdays" in row) != ("days_per_week" in row), fleet
        assert 0 < row["safety_event_rate"] < 1, fleet
        start, end = row["operating_hours"]
        assert 0 <= start < end <= 24, fleet
