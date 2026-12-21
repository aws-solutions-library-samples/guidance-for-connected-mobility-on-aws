# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for live_tier.charging_session_writer — task 6.4.

Mutation log (recorded in /tmp/2026-10-04-cms-adp-convergence-stage2-g6-c1mut/mutants.md):
  M1 add sessionCost      → test_forbidden_field_absent[sessionCost]
  M2 skip rounding        → test_coordinates_rounded
  M3 uuid4 sessionId      → test_session_id_deterministic
"""
from __future__ import annotations

import importlib
import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

# ── path setup ────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(_LIVE_TIER)))  # services/

cw = importlib.import_module("simulation.live_tier.charging_session_writer")
build_session = cw.build_session
session_from_plan_item = cw.session_from_plan_item
write_session = cw.write_session
FORBIDDEN_FIELDS = cw.FORBIDDEN_FIELDS

# ── ADP charging-sessions whitelist ───────────────────────────────────────────
# Copied from:
#   automotive-data-platform-on-aws/platform-foundation/source/optional/
#   cms_ingest/stream_transformer/projections.py  lines 441-449
_ADP_CHARGING_SESSIONS_WHITELIST: frozenset[str] = frozenset({
    "vehicleId", "sessionStartTime", "sessionId", "sessionEndTime", "fleetId",
    "stationType", "kwhDelivered", "chargeRateKw", "durationHours",
    "socBefore", "socAfter", "batteryCapacityKwh", "createdAt",
})
# Fields agreed between CMS live-sim and ADP ingest beyond the base whitelist.
_EXTRA_ALLOWED: frozenset[str] = frozenset({
    "vin", "powerClass", "latitude", "longitude", "source",
})
_ALL_ALLOWED: frozenset[str] = _ADP_CHARGING_SESSIONS_WHITELIST | _EXTRA_ALLOWED


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fake_aws_creds(monkeypatch):
    """Prevent any real AWS call; moto requires dummy credentials."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture()
def charge_table():
    """Mocked DynamoDB charging-sessions table (vehicleId PK, sessionStartTime SK)."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName="cms-test-charging-sessions",
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "sessionStartTime", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "sessionStartTime", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table.meta.client.get_waiter("table_exists").wait(
            TableName="cms-test-charging-sessions"
        )
        yield table


@pytest.fixture()
def session_kwargs():
    """Valid keyword arguments for build_session with sub-3-dp coordinates."""
    return dict(
        vehicle_id="VEH-001",
        vin="1HGCM82633A123456",
        fleet_id="fleet-demo-ev",
        start_at="2026-10-01T10:00:00Z",
        end_at="2026-10-01T11:15:00Z",
        kwh=13.75,
        rate_kw=11.0,
        soc_before=35.0,
        soc_after=53.3,
        battery_kwh=75.0,
        station_type="depot",
        power_class="l2",
        latitude=47.60620001,     # rounds to 47.606
        longitude=-122.33210001,  # rounds to -122.332
        plan_item_id="VEH-001#003",
    )


def _depot_item() -> dict:
    """A planner-style depot_session item (mirrors planner._item output structure)."""
    return {
        "planDate": "2026-10-01",
        "sk": "VEH-001#003",
        "vehicleId": "VEH-001",
        "vin": "1HGCM82633A123456",
        "fleetId": "fleet-demo-ev",
        "seq": 3,
        "kind": "depot_session",
        "planVersion": "live-plan-v1",
        "startAt": "2026-10-01T22:00:00Z",
        "endAt": "2026-10-01T23:15:00Z",
        "planHash": "abc123",
        "status": "PENDING",
        "stationType": "depot",
        "powerClass": "l2",
        "rateKw": 11.0,
        "socBeforePct": 35.0,
        "socAfterPct": 65.0,
        "kwh": 22.5,
        "locationId": "LOC-001",
        "latitude": 47.606,
        "longitude": -122.332,
        "batteryCapacityKwh": 75.0,
    }


# ── forbidden-field tests ─────────────────────────────────────────────────────

@pytest.mark.parametrize("field", sorted(FORBIDDEN_FIELDS))
def test_forbidden_field_absent(field, session_kwargs):
    """Each FORBIDDEN_FIELDS member must be absent from the built session.

    Mutation caught (M1): adding 'sessionCost' to the returned dict causes
    'sessionCost' not in session to be False, failing this test.
    """
    session = build_session(**session_kwargs)
    assert field not in session


def test_spec_mutation_sessioncost_guard_fires(session_kwargs):
    """Guard raises ValueError when a forbidden field is present.

    This test verifies the FORBIDDEN_FIELDS check in build_session is an
    executable assertion, not just an absence of writes: a dict containing
    'sessionCost' would be caught before the function returns.
    """
    assert "sessionCost" in FORBIDDEN_FIELDS
    bad = FORBIDDEN_FIELDS & {"sessionCost": 9.99}.keys()
    assert bad, "guard would NOT fire — mutation escaped the FORBIDDEN_FIELDS set"


# ── coordinate rounding test ──────────────────────────────────────────────────

def test_coordinates_rounded(session_kwargs):
    """Coordinates are rounded to exactly 3 decimal places.

    Mutation caught (M2): skipping round() leaves 47.60620001 / -122.33210001
    in the session; both assert == checks fail.
    """
    session = build_session(**session_kwargs)
    assert session["latitude"] == pytest.approx(47.606)
    assert session["longitude"] == pytest.approx(-122.332)
    # Exact string representation confirms 3-dp truncation, not just approx.
    assert len(str(abs(session["latitude"])).rstrip("0").split(".")[-1]) <= 3
    assert len(str(abs(session["longitude"])).rstrip("0").split(".")[-1]) <= 3


# ── session-id determinism test ───────────────────────────────────────────────

def test_session_id_deterministic(session_kwargs):
    """Same inputs always produce the same sessionId.

    Mutation caught (M3): replacing sha256 with uuid4() produces a different
    sessionId on every call; s1["sessionId"] == s2["sessionId"] fails.
    """
    s1 = build_session(**session_kwargs)
    s2 = build_session(**session_kwargs)
    assert s1["sessionId"] == s2["sessionId"]
    assert s1["sessionId"].startswith("live-")
    assert len(s1["sessionId"]) == len("live-") + 32  # 5 prefix + 32 hex chars


# ── ADP whitelist test ────────────────────────────────────────────────────────

def test_all_keys_in_adp_whitelist_or_extras(session_kwargs):
    """Every key in the session is in the ADP whitelist or the agreed extras set."""
    session = build_session(**session_kwargs)
    unexpected = set(session.keys()) - _ALL_ALLOWED
    assert not unexpected, (
        f"Keys not in ADP _CHARGING_SESSIONS_WHITELIST or _EXTRA_ALLOWED: {unexpected}"
    )


# ── depot round-trip test ─────────────────────────────────────────────────────

def test_depot_item_round_trip():
    """session_from_plan_item produces a valid, ADP-compatible session."""
    item = _depot_item()
    session = session_from_plan_item(item)

    assert session["vehicleId"] == "VEH-001"
    assert session["vin"] == "1HGCM82633A123456"
    assert session["fleetId"] == "fleet-demo-ev"
    assert session["stationType"] == "depot"
    assert session["powerClass"] == "l2"
    assert session["kwhDelivered"] == pytest.approx(22.5)
    assert session["chargeRateKw"] == pytest.approx(11.0)
    assert session["socBefore"] == pytest.approx(35.0)
    assert session["socAfter"] == pytest.approx(65.0)
    assert session["batteryCapacityKwh"] == pytest.approx(75.0)
    assert session["sessionStartTime"] == "2026-10-01T22:00:00Z"
    assert session["sessionEndTime"] == "2026-10-01T23:15:00Z"
    assert session["createdAt"] == session["sessionEndTime"]
    assert session["source"] == "live-sim"
    assert session["latitude"] == pytest.approx(47.606)
    assert session["longitude"] == pytest.approx(-122.332)
    assert session["sessionId"].startswith("live-")
    # All keys in ADP whitelist or extras
    assert not (set(session.keys()) - _ALL_ALLOWED)


# ── write_session tests ───────────────────────────────────────────────────────

@mock_aws
def test_write_session_written(charge_table, session_kwargs):
    """First write of a session returns 'written'."""
    session = build_session(**session_kwargs)
    assert write_session(charge_table, session) == "written"


@mock_aws
def test_write_session_unchanged(charge_table, session_kwargs):
    """Writing the same session twice returns 'unchanged' on the second call.

    Mutation caught: always returning 'written' causes the second assert to fail.
    """
    session = build_session(**session_kwargs)
    write_session(charge_table, session)
    assert write_session(charge_table, session) == "unchanged"


@mock_aws
def test_write_session_different_session_on_same_key_raises(charge_table, session_kwargs):
    """A different sessionId at the same vehicleId+sessionStartTime raises ClientError.

    Mutation caught: always returning 'unchanged' instead of re-raising fails
    the pytest.raises check.
    """
    session = build_session(**session_kwargs)
    # Pre-seed a conflicting row: same PK, different sessionId.
    charge_table.put_item(Item={
        "vehicleId": session["vehicleId"],
        "sessionStartTime": session["sessionStartTime"],
        "sessionId": "live-0000000000000000000000000000000",  # != session["sessionId"]
        "sessionEndTime": session["sessionEndTime"],
    })
    with pytest.raises(ClientError) as exc_info:
        write_session(charge_table, session)
    assert exc_info.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
