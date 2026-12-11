# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red-phase tests for _manifest_sync_id_for_vehicle (spec D2, 2c T1.4b).

Each resolution vector in manifest_resolution_vectors.json is exercised by
injecting a _FakeStore and asserting _manifest_sync_id_for_vehicle returns
expectCommandsSyncId (null -> bare baseline name).

Cache tests verify the per-vehicle logic's caching contract:
  - pointer re-read after 60 s, not before
  - model rows re-read after 10 min, not before

One integration test checks that the actuator request path at line ~1265
uses the per-vehicle value, not the fleet-wide _current_manifest_sync_id().

All assertion tests FAIL in the red phase because the stub delegates to
_current_manifest_sync_id() which is unaware of _manifest_store.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import types
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

# ---------------------------------------------------------------------------
# Path setup — pytest is invoked from services/commands/
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.normpath(os.path.join(_HERE, "..", "..", ".."))

_VECTORS_PATH = os.path.join(
    _REPO, "modules", "flink", "src", "test", "resources",
    "manifest_resolution_vectors.json",
)

# ---------------------------------------------------------------------------
# Load vectors at import time
# ---------------------------------------------------------------------------
with open(_VECTORS_PATH, encoding="utf-8") as _f:
    _VD = json.load(_f)

_BASELINE: str = _VD["baseline"]
_VECTORS: list = _VD["vectors"]

# ---------------------------------------------------------------------------
# Environment — no DECODER_MANIFEST_TABLE so _current_manifest_sync_id
# returns the bare name (pre-versioning fallback); tests inject _manifest_store.
# ---------------------------------------------------------------------------
_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ.pop("DECODER_MANIFEST_TABLE", None)


# ---------------------------------------------------------------------------
# Fake store built from a resolution vector
# ---------------------------------------------------------------------------

class _FakeStore:
    """In-memory manifest store; tracks read counts for cache assertions."""

    def __init__(self, v: dict) -> None:
        self._vehicle = v.get("vehicle")
        self._models: list = v.get("models", [])
        self._pointers: dict = v.get("pointers", {})
        self.model_reads: int = 0
        self.pointer_reads: dict[str, int] = {}
        self.vehicle_reads: dict[str, int] = {}

    def vehicle(self, vin: str) -> dict | None:
        # Only the vector's own VIN finds the row: a helper that looks up the wrong VIN gets None (review g1 W3).
        self.vehicle_reads[vin] = self.vehicle_reads.get(vin, 0) + 1
        if self._vehicle and vin == self._vehicle.get("vehicleId"):
            return self._vehicle
        return None

    def model_rows(self) -> list:
        self.model_reads += 1
        return self._models

    def pointer(self, base: str) -> dict | None:
        self.pointer_reads[base] = self.pointer_reads.get(base, 0) + 1
        return self._pointers.get(base)


# ---------------------------------------------------------------------------
# Module fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def mod_fixture():
    """Fresh commands_lambda module inside a moto context.

    DECODER_MANIFEST_TABLE is unset so _current_manifest_sync_id returns the
    bare baseline name; tests override _manifest_store with a _FakeStore.
    """
    os.environ.pop("DECODER_MANIFEST_TABLE", None)
    with mock_aws():
        boto3.client("dynamodb", region_name=_REGION).create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        sys.modules.pop("commands_lambda", None)
        import commands_lambda as mod
        importlib.reload(mod)
        os.environ.pop("DECODER_MANIFEST_TABLE", None)
        mod._manifest_time_fn = lambda: 0.0
        mod._manifest_sync_id_cache["value"] = None
        mod._manifest_sync_id_cache["ts"] = 0.0
        yield mod
    os.environ.pop("DECODER_MANIFEST_TABLE", None)


# ---------------------------------------------------------------------------
# 1. Parametrized resolution-vector tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("v", _VECTORS, ids=[v["name"] for v in _VECTORS])
def test_resolution_vector(mod_fixture, v):
    """Each vector: inject _FakeStore, assert _manifest_sync_id_for_vehicle result."""
    mod = mod_fixture
    mod._manifest_store = _FakeStore(v)
    mod._manifest_sync_id_cache["value"] = None
    mod._manifest_sync_id_cache["ts"] = 0.0

    result = mod._manifest_sync_id_for_vehicle(v["vin"])

    expected = v.get("expectCommandsSyncId") or _BASELINE
    assert result == expected, (
        f"[{v['name']}] expected {expected!r}, got {result!r}; "
        "stub returns _current_manifest_sync_id() which ignores _manifest_store"
    )


# ---------------------------------------------------------------------------
# 2. Count test: every vector in the file ran
# ---------------------------------------------------------------------------


def test_all_vectors_covered():
    """Guard against silent vector truncation: count must match the JSON file."""
    assert len(_VECTORS) >= 14, (
        f"Expected at least 14 resolution vectors, got {len(_VECTORS)}; "
        "did manifest_resolution_vectors.json lose entries?"
    )


# ---------------------------------------------------------------------------
# 3. Cache tests
# ---------------------------------------------------------------------------


def test_pointer_not_reread_before_60s(mod_fixture):
    """pointer() must not be called a second time within 60 s of the first read."""
    mod = mod_fixture
    # Use the AZIMUTH-published vector (pointer is present)
    az_vector = next(v for v in _VECTORS if v["name"] == "azimuth published")
    store = _FakeStore(az_vector)
    mod._manifest_store = store
    mod._manifest_sync_id_cache["value"] = None
    mod._manifest_sync_id_cache["ts"] = 0.0

    mod._manifest_time_fn = lambda: 0.0
    mod._manifest_sync_id_for_vehicle(az_vector["vin"])
    reads_after_first = dict(store.pointer_reads)

    mod._manifest_time_fn = lambda: 30.0  # within 60 s
    mod._manifest_sync_id_for_vehicle(az_vector["vin"])

    baseline_base = _BASELINE
    for base, count in store.pointer_reads.items():
        # The pointer for the car's model must not have been re-read within 60 s
        assert count == reads_after_first.get(base, 0), (
            f"pointer({base!r}) re-read within 60 s; count went from "
            f"{reads_after_first.get(base, 0)} to {count}"
        )


def test_pointer_reread_after_60s(mod_fixture):
    """pointer() must be called again after the 60 s TTL expires."""
    mod = mod_fixture
    az_vector = next(v for v in _VECTORS if v["name"] == "azimuth published")
    store = _FakeStore(az_vector)
    mod._manifest_store = store
    mod._manifest_sync_id_cache["value"] = None
    mod._manifest_sync_id_cache["ts"] = 0.0

    mod._manifest_time_fn = lambda: 0.0
    mod._manifest_sync_id_for_vehicle(az_vector["vin"])
    reads_after_first = dict(store.pointer_reads)

    mod._manifest_time_fn = lambda: 61.0  # beyond 60 s TTL
    mod._manifest_sync_id_for_vehicle(az_vector["vin"])

    total_reads = sum(store.pointer_reads.values())
    first_reads = sum(reads_after_first.values())
    assert total_reads > first_reads, (
        "pointer() was not called again after 60 s; "
        "stub returns _current_manifest_sync_id() which has its own cache, not _manifest_store"
    )


def test_model_rows_not_reread_before_10min(mod_fixture):
    """model_rows() must not be called a second time within 10 min."""
    mod = mod_fixture
    az_vector = next(v for v in _VECTORS if v["name"] == "azimuth published")
    store = _FakeStore(az_vector)
    mod._manifest_store = store
    mod._manifest_sync_id_cache["value"] = None
    mod._manifest_sync_id_cache["ts"] = 0.0

    mod._manifest_time_fn = lambda: 0.0
    mod._manifest_sync_id_for_vehicle(az_vector["vin"])
    reads_after_first = store.model_reads

    mod._manifest_time_fn = lambda: 300.0  # 5 min — within 10 min
    mod._manifest_sync_id_for_vehicle(az_vector["vin"])

    assert store.model_reads == reads_after_first, (
        f"model_rows() called {store.model_reads} times within 10 min (was {reads_after_first}); "
        "cache window for model rows is 10 min"
    )


def test_model_rows_reread_after_10min(mod_fixture):
    """model_rows() must be called again after the 10-min TTL expires."""
    mod = mod_fixture
    az_vector = next(v for v in _VECTORS if v["name"] == "azimuth published")
    store = _FakeStore(az_vector)
    mod._manifest_store = store
    mod._manifest_sync_id_cache["value"] = None
    mod._manifest_sync_id_cache["ts"] = 0.0

    mod._manifest_time_fn = lambda: 0.0
    mod._manifest_sync_id_for_vehicle(az_vector["vin"])
    reads_after_first = store.model_reads

    mod._manifest_time_fn = lambda: 601.0  # beyond 10 min
    mod._manifest_sync_id_for_vehicle(az_vector["vin"])

    assert store.model_reads > reads_after_first, (
        f"model_rows() not re-read after 10 min; "
        "stub uses _current_manifest_sync_id() which is unaware of model_rows"
    )


# ---------------------------------------------------------------------------
# 4. Actuator request path uses per-vehicle value
# ---------------------------------------------------------------------------


def test_actuator_request_uses_per_vehicle_syncid(mod_fixture):
    """The actuator command path sends the per-vehicle manifest syncId.

    Uses the AZIMUTH-published resolution vector: the AZIMUTH car's pointer
    resolves to 'meridian-azimuth-v1@3f1c2a9b7e04', not the fleet-wide value.
    The stub returns _current_manifest_sync_id() (fleet-wide), so this FAILS
    until _manifest_sync_id_for_vehicle is called with the request's vehicle.
    """
    mod = mod_fixture

    # AZIMUTH-published vector
    az_vector = next(v for v in _VECTORS if v["name"] == "azimuth published")
    expected_sync_id = az_vector["expectCommandsSyncId"]
    # vehicleId = VIN (spec 2026-10-28-vehicleid-equals-vin); the fake store finds only this VIN (review g1 W3)
    vehicle_id = az_vector["vin"]
    vin = az_vector["vin"]

    mod._manifest_store = _FakeStore(az_vector)
    mod._manifest_sync_id_cache["value"] = None
    mod._manifest_sync_id_cache["ts"] = 0.0

    # Create the vehicles table with the AZIMUTH car
    vehicles_table_name = f"cms-{_STAGE}-storage-vehicles"
    boto3.client("dynamodb", region_name=_REGION).create_table(
        TableName=vehicles_table_name,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    boto3.resource("dynamodb", region_name=_REGION).Table(vehicles_table_name).put_item(
        Item={"vehicleId": vehicle_id, "vin": vin}
    )

    mock_iot = MagicMock()
    mod.iot_data = mock_iot

    mock_req = MagicMock()
    mock_req.SerializeToString.return_value = b"\x08\x01"

    mock_pb = types.ModuleType("command_request_pb2")
    mock_pb.CommandRequest = MagicMock(return_value=mock_req)

    original_pb = sys.modules.get("command_request_pb2")
    sys.modules["command_request_pb2"] = mock_pb
    try:
        resp = mod.handler(
            {
                "path": f"/api/commands/{vehicle_id}",
                "httpMethod": "POST",
                "body": json.dumps({"commandName": "SetLockState", "value": True, "signalId": 42}),
                "requestContext": {
                    "authorizer": {
                        "claims": {
                            "cognito:groups": "platform-admin",
                            "email": "test@example.com",
                            "custom:fleetIds": "",
                        }
                    }
                },
            },
            None,
        )
    finally:
        if original_pb is None:
            sys.modules.pop("command_request_pb2", None)
        else:
            sys.modules["command_request_pb2"] = original_pb

    assert resp["statusCode"] == 200, resp
    assert mock_req.actuator_command.decoder_manifest_sync_id == expected_sync_id, (
        f"Expected per-vehicle syncId {expected_sync_id!r} but got "
        f"{mock_req.actuator_command.decoder_manifest_sync_id!r}; "
        "stub returns _current_manifest_sync_id() (fleet-wide) instead of "
        "_manifest_sync_id_for_vehicle(vehicle_id)"
    )


def test_read_error_is_not_cached(mod_fixture):
    """Review g3 W11: a store read that raises once must not be cached; the next call inside the TTL resolves the model.
    Mutant: the error result cached for the full TTL (the call keeps returning the baseline)."""
    mod = mod_fixture
    az = next(v for v in _VECTORS if v["name"] == "azimuth published")
    store = _FakeStore(az)
    calls = {"n": 0}
    real_rows = store.model_rows

    def flaky_rows():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("ProvisionedThroughputExceededException")
        return real_rows()

    store.model_rows = flaky_rows
    mod._manifest_store = store
    t = {"now": 1000.0}
    mod._manifest_time_fn = lambda: t["now"]
    for c in (mod._veh_cache, mod._ptr_cache):
        c.clear()
    mod._model_map_cache.update({"rows": None, "ts": 0.0})
    first = mod._manifest_sync_id_for_vehicle(az["vin"])
    assert first == "cms-fleet-v3@d709385d19c5", "a failed model read falls back to the baseline for this call"
    t["now"] += 5.0
    assert mod._manifest_sync_id_for_vehicle(az["vin"]) == az["expectCommandsSyncId"]
    assert calls["n"] == 2, "the failed read was retried, not cached"
