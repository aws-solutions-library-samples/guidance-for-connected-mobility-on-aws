"""Slices the refresh publishes must be readable by the functions the routes call
(Group 6 architect check after fix round 1).

Every other test hands the readers a hand-made dict. Fix 1 made VIN shards omit
``fleet_summary`` while ``load_recall_cache`` started requiring it, so every VIN shard
read as unavailable: the vehicle page could never show recalls and return to service
was refused for every vehicle, with all unit tests green. These tests take the real
output of ``slice_cache`` and feed it to the real readers.
"""
from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest

import services.fleet_intelligence.recall_source as rs

_NOW = datetime.datetime(2026, 10, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)
_VIN_A = "MRDAZ2024CGA00001"
_VIN_B = "MRDAZ2024CGA00002"


def _recall_group() -> dict:
    return {
        "computed_at": "2026-10-05T11:00:00+00:00",
        "managed_as_of": "2026-10-05",
        "cohort": [
            {"vin": _VIN_A, "fleet_id": "fleet-a", "vehicle_id": "VEH-A"},
            {"vin": _VIN_B, "fleet_id": "fleet-b", "vehicle_id": "VEH-B"},
        ],
        "campaigns": [{
            "campaign_id": "MRD-2026-004", "recall_class": "safety", "do_not_drive": True,
            "park_outside": False, "component": "HV battery", "safety_text": "Do not drive.",
        }],
        "fleet_summary": [
            {"fleet_id": "fleet-a", "campaign_id": "MRD-2026-004", "confirmed": 1,
             "population": 0, "remedied": 0},
        ],
        "vehicle_status": [
            {"campaign_id": "MRD-2026-004", "vin": _VIN_A, "fleet_id": "fleet-a",
             "match_basis": "CONFIRMED", "remedied": False},
        ],
    }


def _warranty_group() -> dict:
    return {
        "computed_at": "2026-10-05T11:00:00+00:00",
        "managed_as_of": "2026-10-05",
        "cohort": [
            {"vin": _VIN_A, "fleet_id": "fleet-a", "vehicle_id": "VEH-A"},
            {"vin": _VIN_B, "fleet_id": "fleet-b", "vehicle_id": "VEH-B"},
        ],
        "coverage": [{"vin": _VIN_A, "fleet_id": "fleet-a", "coverage_group": "basic",
                      "expires_within_30d": True}],
        "claims": [],
        "candidates": [],
    }


def _slice(cache: dict, name: str) -> dict:
    bodies = {n: b for n, _scope, b in rs.slice_cache(cache)}
    assert name in bodies, f"no slice named {name}"
    return bodies[name]


def _shard_of(vin: str) -> str:
    import hashlib
    return f"vin-shard-{int.from_bytes(hashlib.sha256(vin.encode()).digest()[:4], 'big') % 16:02d}"


@pytest.fixture(autouse=True)
def _clock():
    with patch.object(rs, "_utcnow", return_value=_NOW):
        yield


def test_vin_shard_of_the_recall_group_reads_as_available():
    body = _slice(_recall_group(), _shard_of(_VIN_A))
    got = rs.get_vehicle_recalls(_VIN_A, body)
    assert got.get("available") is True, got
    assert [c["campaign_id"] for c in got["campaigns"]] == ["MRD-2026-004"]


def test_return_to_service_gate_reads_a_real_vin_shard():
    shard = _slice(_recall_group(), _shard_of(_VIN_A))
    assert rs.blocking_recalls(_VIN_A, shard) == ["MRD-2026-004"]
    other = _slice(_recall_group(), _shard_of(_VIN_B))
    assert rs.blocking_recalls(_VIN_B, other) == []


def test_fleet_slice_of_the_recall_group_reads_as_available_and_holds_only_its_fleet():
    from services.fleet_intelligence import lifecycle_cache
    body = _slice(_recall_group(), lifecycle_cache.scope_name("fleet-a"))
    got = rs.get_fleet_summary("fleet-a", body)
    assert got.get("available") is True, got
    assert {r["fleet_id"] for r in body.get("fleet_summary", [])} <= {"fleet-a"}
    assert {r["vin"] for r in body["cohort"]} == {_VIN_A}


def test_warranty_vin_shard_reads_as_available():
    body = _slice(_warranty_group(), _shard_of(_VIN_A))
    got = rs.get_vehicle_coverage(_VIN_A, body)
    assert got.get("available") is True, got
    assert got["coverage"][0]["coverage_group"] == "basic"


def test_warranty_fleet_slice_reads_as_available():
    from services.fleet_intelligence import lifecycle_cache
    body = _slice(_warranty_group(), lifecycle_cache.scope_name("fleet-a"))
    got = rs.get_warranty_summary("fleet-a", body, today=datetime.date(2026, 10, 5))
    assert got.get("available") is True, got
    assert got["coverage_expiring_30d_vehicles"] == 1


def test_recall_slice_missing_vehicle_status_is_unavailable_not_empty():
    shard = dict(_slice(_recall_group(), _shard_of(_VIN_A)))
    shard.pop("vehicle_status", None)
    assert rs.blocking_recalls(_VIN_A, shard) is None
    assert rs.get_vehicle_recalls(_VIN_A, shard).get("available") is not True
