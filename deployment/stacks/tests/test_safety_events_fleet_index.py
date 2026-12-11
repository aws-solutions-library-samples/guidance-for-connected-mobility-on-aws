# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the safety-events table's ``fleetId-timestamp-index``.

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` task 7F.2 (Fix Group 7:
Scope ``/safety-events`` by fleet). Before this, ``_list_scoped`` scanned the
whole safety-events table up to 16 pages; a caller whose fleet carried few
events read every page (decisions.md "2026-10-12 — 5.4 field-service chunk
done, delivery stopped": rental operator 1,539 ms, predicted ~5.4 s after
delivery). This index lets a scoped read fetch only the caller's events.

Mutation targets (each fails its own assertion):
  1. Index removed or renamed                   -> test_fleet_index_keys
  2. ``timestamp`` typed S                      -> test_fleet_index_keys (synth rejects)
  3. Projection INCLUDE or KEYS_ONLY            -> test_fleet_index_projects_all
  4. A second new GSI in the same deploy        -> test_safety_events_has_exactly_five_indexes
  5. Base table partition key changed from
     ``eventId``, or a range key added          -> test_safety_events_base_key_unchanged
  6. Stream turned off or shape changed         -> test_safety_events_stream_unchanged
  7. TTL attribute dropped or renamed           -> test_safety_events_ttl_unchanged

Run (from ``deployment/``):
    ../.venv/bin/python -m pytest stacks/tests/test_safety_events_fleet_index.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent      # deployment/stacks/tests/
_STACKS = _HERE.parent                       # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                 # deployment/

for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder
_REGION = "us-west-2"
_STORAGE_STACK = f"cms-{_STAGE}-storage"
_SAFETY_TABLE = f"{_STORAGE_STACK}-safety-events"
_INDEX = "fleetId-timestamp-index"


@pytest.fixture(scope="module")
def safety() -> dict:
    """Synthesize StorageStack and return the safety-events table's L1 properties."""
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION")}
    os.environ.update(DEPLOYMENT_STAGE=_STAGE, AWS_REGION=_REGION)
    try:
        app = App()
        StorageStack(app, _STORAGE_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        template = json.loads(json.dumps(app.synth().get_stack_by_name(_STORAGE_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    for resource in template["Resources"].values():
        props = resource.get("Properties", {})
        if resource.get("Type") == "AWS::DynamoDB::Table" and props.get("TableName") == _SAFETY_TABLE:
            return props
    raise AssertionError(f"{_SAFETY_TABLE} not in the synthesized storage stack")


def _gsi(table_props: dict, name: str) -> dict:
    found = [g for g in table_props.get("GlobalSecondaryIndexes", []) if g["IndexName"] == name]
    assert len(found) == 1, (
        f"{name} not found exactly once; "
        f"indexes: {[g['IndexName'] for g in table_props.get('GlobalSecondaryIndexes', [])]}"
    )
    return found[0]


def test_fleet_index_keys(safety) -> None:
    """HASH ``fleetId`` (string), RANGE ``timestamp`` (number)."""
    gsi = _gsi(safety, _INDEX)
    assert {k["AttributeName"]: k["KeyType"] for k in gsi["KeySchema"]} == {
        "fleetId": "HASH",
        "timestamp": "RANGE",
    }
    types = {a["AttributeName"]: a["AttributeType"] for a in safety["AttributeDefinitions"]}
    assert (types["fleetId"], types["timestamp"]) == ("S", "N"), types


def test_fleet_index_projects_all(safety) -> None:
    """ALL projection, with no attribute list: the route reads the full event row."""
    assert _gsi(safety, _INDEX)["Projection"] == {"ProjectionType": "ALL"}


def test_safety_events_has_exactly_five_indexes(safety) -> None:
    """One GSI create per CloudFormation update on an existing table.

    7F.2 deploys this index alone, so the other four must be unchanged in
    both name and key schema.
    """
    names = sorted(g["IndexName"] for g in safety["GlobalSecondaryIndexes"])
    assert names == [
        "driverId-index",
        _INDEX,
        "tripId-index",
        "vehicleId-index",
        "vehicleId-timestamp-index",
    ], names
    expected = {
        "driverId-index": {"driverId": "HASH", "timestamp": "RANGE"},
        "tripId-index": {"tripId": "HASH"},
        "vehicleId-index": {"vehicleId": "HASH"},
        "vehicleId-timestamp-index": {"vehicleId": "HASH", "timestamp": "RANGE"},
    }
    for other, schema in expected.items():
        gsi = _gsi(safety, other)
        assert {k["AttributeName"]: k["KeyType"] for k in gsi["KeySchema"]} == schema, other


def test_safety_events_base_key_unchanged(safety) -> None:
    """Base table key schema remains HASH ``eventId`` only.

    A range key here would reshape the restamp script's conditional writes and
    the fleet-index backfill behaviour.
    """
    keys = {k["AttributeName"]: k["KeyType"] for k in safety["KeySchema"]}
    assert keys == {"eventId": "HASH"}, keys


def test_safety_events_stream_unchanged(safety) -> None:
    """The stream the ``safety-events-latest`` updater reads is unchanged."""
    assert safety.get("StreamSpecification") == {"StreamViewType": "NEW_AND_OLD_IMAGES"}


def test_safety_events_ttl_unchanged(safety) -> None:
    """TTL attribute ``ttl`` stays — the dispatcher may rely on event expiry."""
    assert safety.get("TimeToLiveSpecification") == {
        "AttributeName": "ttl",
        "Enabled": True,
    }
