# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Verify that seed_meridian_owner_data derives its row ids from _HISTORICAL_VEHICLE_ID.

Warning 2 (review-cutover-cycle1.md): tripIds, alertIds and the RNG seed were
derived from VEHICLE_ID (the VIN after migration), so a re-run would add duplicate
rows instead of overwriting the migrated ones.  The fix introduces _HISTORICAL_VEHICLE_ID
= "VEH-MRDN-0015" and uses it as the key source.

This test verifies:
  1. _HISTORICAL_VEHICLE_ID is "VEH-MRDN-0015" — the pre-migration token whose ids
     the migrated rows carry in staging (D2 opaque history).
  2. Every tripId from _build_trips starts with that token.
  3. Every alertId from _build_alerts starts with that token.
  4. _RNG_SEED is derived from _HISTORICAL_VEHICLE_ID, not from VEHICLE_ID.
     (Mutation: derive RNG from VEHICLE_ID → _RNG_SEED differs → this fails.)
"""
from __future__ import annotations

import hashlib
import importlib
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_SCRIPTS))


def _load_seed():
    """Import seed_meridian_owner_data with boto3 stubbed."""
    mock_boto3 = MagicMock()
    with patch.dict("sys.modules", {"boto3": mock_boto3}):
        if "seed_meridian_owner_data" in sys.modules:
            del sys.modules["seed_meridian_owner_data"]
        return importlib.import_module("seed_meridian_owner_data")


@pytest.fixture(scope="module")
def seed():
    return _load_seed()


def test_historical_vehicle_id_is_the_pretransition_token(seed):
    """_HISTORICAL_VEHICLE_ID must be 'VEH-MRDN-0015' — the key the migrated rows carry."""
    assert seed._HISTORICAL_VEHICLE_ID == "VEH-MRDN-0015", (
        f"Expected 'VEH-MRDN-0015'; got {seed._HISTORICAL_VEHICLE_ID!r}. "
        "Changing this breaks idempotency: re-run would add rows instead of overwriting."
    )
    # Pin the current vehicleId (post-migration VIN) separately so a rename is visible.
    assert seed.VEHICLE_ID == "MRDN0000000000015", (
        f"Expected VEHICLE_ID='MRDN0000000000015'; got {seed.VEHICLE_ID!r}."
    )


def test_trip_ids_start_with_historical_token(seed):
    """Every tripId _build_trips produces starts with _HISTORICAL_VEHICLE_ID.

    Also pins one exact tripId to catch N2 (slot format change from :03d to :02d).
    """
    trips = seed._build_trips(int(1e12))  # arbitrary now_ms
    bad = [
        t["tripId"]
        for t in trips
        if not t["tripId"].startswith(seed._HISTORICAL_VEHICLE_ID)
    ]
    assert not bad, (
        f"These trip ids do not start with {seed._HISTORICAL_VEHICLE_ID!r}: {bad[:3]}"
    )
    trip_ids = {t["tripId"] for t in trips}
    assert "VEH-MRDN-0015-meridian-seed-001" in trip_ids, (
        "Exact tripId 'VEH-MRDN-0015-meridian-seed-001' missing. "
        "N2 guard: changing slot format from :03d to :02d produces '…-01' not '…-001'."
    )


def test_alert_ids_start_with_historical_token(seed):
    """Every alertId _build_alerts produces starts with _HISTORICAL_VEHICLE_ID.

    Also pins one exact alertId to catch N2 (slot format change from :02d to :01d etc.).
    """
    alerts = seed._build_alerts(int(1e12))
    bad = [
        a["alertId"]
        for a in alerts
        if not a["alertId"].startswith(seed._HISTORICAL_VEHICLE_ID)
    ]
    assert not bad, (
        f"These alert ids do not start with {seed._HISTORICAL_VEHICLE_ID!r}: {bad[:3]}"
    )
    alert_ids = {a["alertId"] for a in alerts}
    assert "VEH-MRDN-0015-meridian-seed-alert-01" in alert_ids, (
        "Exact alertId 'VEH-MRDN-0015-meridian-seed-alert-01' missing. "
        "N2 guard: changing slot format would produce a different suffix."
    )


def test_rng_seed_derived_from_historical_not_current_vehicle_id(seed):
    """_RNG_SEED must equal sha256(_HISTORICAL_VEHICLE_ID) & 0xFFFFFFFF.

    Mutation: if _RNG_SEED used VEHICLE_ID (the VIN), this assertion would fail
    because sha256('MRDN0000000000015') != sha256('VEH-MRDN-0015').
    """
    expected = int(hashlib.sha256(seed._HISTORICAL_VEHICLE_ID.encode()).hexdigest(), 16) & 0xFFFFFFFF
    assert seed._RNG_SEED == expected, (
        f"_RNG_SEED={seed._RNG_SEED:#010x} but sha256({seed._HISTORICAL_VEHICLE_ID!r}) "
        f"gives {expected:#010x}. "
        "RNG must be seeded from _HISTORICAL_VEHICLE_ID so re-runs produce the same rows."
    )
    # Also verify it differs from what VEHICLE_ID would give (guards against
    # the case where VEH-MRDN-0015 == VEHICLE_ID by coincidence).
    vin_seed = int(hashlib.sha256(seed.VEHICLE_ID.encode()).hexdigest(), 16) & 0xFFFFFFFF
    assert seed._RNG_SEED != vin_seed, (
        "Collision: _RNG_SEED is the same whether derived from VEHICLE_ID or "
        "_HISTORICAL_VEHICLE_ID — the mutation test cannot distinguish them. "
        f"VEHICLE_ID={seed.VEHICLE_ID!r}, _HISTORICAL_VEHICLE_ID={seed._HISTORICAL_VEHICLE_ID!r}"
    )
