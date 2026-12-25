"""Tests for internal_diagnostic_reads.py (spec 2026-11-10-quality-agent-sovd-reads task 2.1 / FA2a).

Mutation guards (each mutant must fail a test; recorded per testing.md):
  (a) add clear_dtcs to _ALLOWED_COMMAND_TYPES → test_allowed_command_types_exact,
                                                   test_unknown_phase_is_400
  (b) skip the allowlist check                 → test_unknown_phase_is_400
  (c) raise _CEILING from 15                   → test_ceiling_exact,
                                                   test_ceiling_truncates_to_15
  (d) drop the daily counter condition         → test_daily_cap_at_limit_returns_429
  (e) treat 20-min-old lastSeenAt as online    → test_20_min_old_is_offline
  (f) return a non-maker row from results      → test_non_maker_row_returns_not_found
  (g) include issuedBy in results projection   → test_results_key_set_exact
  (h) publish again on a repeat dispatch       → test_repeat_dispatch_no_new_publish

FA2a mutant guards:
  candidates accepted on identity              → test_identity_with_candidates_is_400
  attempt 2 accepted                           → test_bad_attempt_is_400 (parametrized)
  include_freeze_frame dropped                 → test_dtcs_publish_topic_and_payload
  topic ...sovd/clear                          → test_dtcs_publish_topic_and_payload
  topic in results projection                  → test_results_key_set_exact
  ineligible candidate published to            → test_unknown_vin_skipped_and_counted
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from moto import mock_aws

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from services.fleet_intelligence import internal_diagnostic_reads as _mod  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ACCT = "123456789012"
_ROLE_NAME = "vsa-staging-tier2-scheduler-us-west-2"
_ROLE_ARN = f"arn:aws:iam::{_ACCT}:role/{_ROLE_NAME}"
_SESSION_ARN = f"arn:aws:sts::{_ACCT}:assumed-role/{_ROLE_NAME}/tier2-session"
_OTHER_SESSION = f"arn:aws:sts::{_ACCT}:assumed-role/some-other-role/session"

_VEHICLES_TABLE = "cms-staging-storage-vehicles"
_COMMANDS_TABLE = "cms-staging-storage-commands"
_TABLES = {"vehicles": _VEHICLES_TABLE, "commands": _COMMANDS_TABLE}

_FLEET_ID = "demo-rental-carshare"
_NON_DEMO_FLEET = "prod-meridian-range-001"

# 17-char VINs (all chars in [A-HJ-NPR-Z0-9])
_VIN_A = "MRDAZ01S0SR033L7G"
_VIN_B = "MRDAZ01S1RC018WEX"
_VIN_C = "MRDN0000000000015"

_INV_ID = "inv-test-001"
_NOW = datetime(2026, 11, 10, 15, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakeIoT:
    """Records IoT publishes; no real AWS calls."""

    def __init__(self) -> None:
        self.publishes: list[dict] = []

    def publish(self, *, topic: str, qos: int, payload: str) -> None:
        self.publishes.append({"topic": topic, "qos": qos, "payload": json.loads(payload)})


def _iam_event(session_arn: str = _SESSION_ARN) -> dict:
    return {
        "httpMethod": "POST",
        "requestContext": {"identity": {"userArn": session_arn, "accountId": _ACCT}},
    }


def _create_tables(ddb) -> None:
    ddb.create_table(
        TableName=_VEHICLES_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=_COMMANDS_TABLE,
        KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


def _seed_vehicle(ddb, vin: str, fleet_id: str = _FLEET_ID,
                  connected: bool = True, age_seconds: float = 0) -> None:
    last_seen = _NOW - timedelta(seconds=age_seconds)
    ddb.Table(_VEHICLES_TABLE).put_item(Item={
        "vehicleId": vin,
        "vin": vin,
        "fleetId": fleet_id,
        "connectionStatus": "connected" if connected else "disconnected",
        "lastSeenAt": last_seen.isoformat(),
    })


def _dispatch(ddb_unused, iot: FakeIoT, body: dict,
              role_arn: str = _ROLE_ARN, session_arn: str = _SESSION_ARN) -> dict:
    resp = _mod.dispatch_reads(
        _iam_event(session_arn), body,
        role_arn=role_arn, tables=dict(_TABLES), iot_client=iot, now=_NOW,
    )
    resp["json"] = json.loads(resp["body"])
    return resp


def _results(body: dict, role_arn: str = _ROLE_ARN, session_arn: str = _SESSION_ARN) -> dict:
    resp = _mod.read_results(
        _iam_event(session_arn), body,
        role_arn=role_arn, tables=dict(_TABLES),
    )
    resp["json"] = json.loads(resp["body"])
    return resp


def _dtcs_body(affected: list, controls: list, want_a: int = 10, want_c: int = 5) -> dict:
    return {
        "investigation_id": _INV_ID,
        "phase": "dtcs",
        "attempt": 0,
        "affected": affected,
        "controls": controls,
        "want": {"affected": want_a, "controls": want_c},
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def world():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-west-2")
        _create_tables(ddb)
        iot = FakeIoT()
        yield {"ddb": ddb, "iot": iot}


# ---------------------------------------------------------------------------
# Constant guards (mutant a, c)
# ---------------------------------------------------------------------------

class TestConstants:
    def test_allowed_command_types_exact(self):
        """(a) Adding clear_dtcs must fail this assertion."""
        assert _mod._ALLOWED_COMMAND_TYPES == frozenset({"read_dtcs", "read_identity"}), (
            f"_ALLOWED_COMMAND_TYPES must be exactly {{read_dtcs, read_identity}}; "
            f"got {sorted(_mod._ALLOWED_COMMAND_TYPES)!r}. This is a security allowlist."
        )

    def test_ceiling_exact(self):
        """(c) Raising the ceiling from 15 must fail this assertion."""
        assert _mod._CEILING == 15, (
            f"_CEILING must be 15; got {_mod._CEILING!r}. "
            "Hard per-investigation cap per spec D3."
        )

    def test_correlation_id_test_vector(self):
        """Pin the shared test vector from facts.md (both repos)."""
        cid = _mod._correlation_id("inv-123", "MRDN0000000000015", "read_dtcs", 0)
        assert cid == "qr-276334894a82c8208373db8d4d94466a83f37c10"


# ---------------------------------------------------------------------------
# Caller check
# ---------------------------------------------------------------------------

class TestCallerCheck:
    def test_wrong_role_is_403_dispatch(self, world):
        body = _dtcs_body([_VIN_A], [])
        resp = _dispatch(world["ddb"], world["iot"], body, session_arn=_OTHER_SESSION)
        assert resp["statusCode"] == 403
        assert world["iot"].publishes == []

    def test_wrong_role_is_403_results(self, world):
        resp = _results({"command_ids": []}, session_arn=_OTHER_SESSION)
        assert resp["statusCode"] == 403

    def test_cognito_claims_is_403(self, world):
        event = {
            "httpMethod": "POST",
            "requestContext": {
                "identity": {"userArn": _SESSION_ARN},
                "authorizer": {"claims": {"sub": "u-123"}},
            },
        }
        resp = _mod.dispatch_reads(
            event, _dtcs_body([_VIN_A], []),
            role_arn=_ROLE_ARN, tables=dict(_TABLES), iot_client=world["iot"], now=_NOW,
        )
        assert resp["statusCode"] == 403


# ---------------------------------------------------------------------------
# Allowlist check (mutants a, b)
# ---------------------------------------------------------------------------

class TestAllowlist:
    def test_unknown_phase_is_400(self, world):
        """(a) add clear_dtcs + (b) skip check: either mutant makes this fail."""
        body = _dtcs_body([], [])
        body["phase"] = "unknown"
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        # No VIN lookup or publish happened
        assert world["iot"].publishes == []

    def test_no_phase_is_400(self, world):
        body = _dtcs_body([], [])
        del body["phase"]
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400

    def test_dtcs_phase_allowed(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [], want_a=1, want_c=0))
        assert resp["statusCode"] == 200

    def test_identity_phase_allowed(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        assert _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [], want_a=1))["statusCode"] == 200
        body = {
            "investigation_id": _INV_ID,
            "phase": "identity",
            "attempt": 0,
            "vins": [_VIN_A],
        }
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 200


# ---------------------------------------------------------------------------
# attempt validation (FA2a MUSTs: int in {0,1}; bool refused)
# ---------------------------------------------------------------------------

class TestAttemptValidation:
    @pytest.mark.parametrize("attempt", [True, False, 2, -1, "0", 1.0])
    def test_bad_attempt_is_400(self, world, attempt):
        """Mutant: attempt 2 accepted → test_bad_attempt_is_400(attempt=2) catches it."""
        body = _dtcs_body([_VIN_A], [])
        body["attempt"] = attempt
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400, (
            f"attempt={attempt!r} must be refused; got {resp['statusCode']}"
        )
        assert world["iot"].publishes == []

    def test_attempt_0_allowed(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        body = _dtcs_body([_VIN_A], [], want_a=1, want_c=0)
        body["attempt"] = 0
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 200

    def test_attempt_1_requires_vins(self, world):
        """attempt=1 goes to the vins path and requires vins."""
        _seed_vehicle(world["ddb"], _VIN_A)
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        body = {"investigation_id": _INV_ID, "phase": "dtcs", "attempt": 1, "vins": [_VIN_A]}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 200


# ---------------------------------------------------------------------------
# Phase/attempt routing (FA2a MUSTs: identity/attempt1 require vins; dtcs attempt0 refuses vins)
# ---------------------------------------------------------------------------

class TestPhaseAttemptRouting:
    def test_identity_without_vins_is_400(self, world):
        body = {"investigation_id": _INV_ID, "phase": "identity", "attempt": 0,
                "affected": [_VIN_A], "controls": []}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        assert world["iot"].publishes == []

    def test_identity_with_candidates_is_400(self, world):
        """Mutant: candidates accepted on identity → this test fails."""
        _seed_vehicle(world["ddb"], _VIN_A)
        # First do dtcs to create the row
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        body = {"investigation_id": _INV_ID, "phase": "identity", "attempt": 0,
                "affected": [_VIN_A], "controls": []}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400, (
            "identity phase with candidate lists (affected/controls) must be 400"
        )
        # Still only 1 publish from the initial dtcs dispatch
        assert len(world["iot"].publishes) == 1

    def test_identity_with_vins_and_candidates_is_400(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        body = {"investigation_id": _INV_ID, "phase": "identity", "attempt": 0,
                "vins": [_VIN_A], "affected": [_VIN_A], "controls": []}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400

    def test_attempt1_without_vins_is_400(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        body = {"investigation_id": _INV_ID, "phase": "dtcs", "attempt": 1,
                "affected": [_VIN_A], "controls": []}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400

    def test_dtcs_attempt0_with_vins_is_400(self, world):
        body = {"investigation_id": _INV_ID, "phase": "dtcs", "attempt": 0,
                "vins": [_VIN_A]}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        assert world["iot"].publishes == []


# ---------------------------------------------------------------------------
# Wrong-typed inputs answer 400, never 500
# ---------------------------------------------------------------------------

class TestWrongTypedInputs:
    def test_list_phase_is_400(self, world):
        """P11 from review: list phase raised TypeError; must be 400."""
        body = _dtcs_body([_VIN_A], [])
        body["phase"] = ["dtcs"]
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        assert world["iot"].publishes == []

    def test_int_phase_is_400(self, world):
        body = _dtcs_body([_VIN_A], [])
        body["phase"] = 1
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400

    def test_non_str_candidate_entries_is_400(self, world):
        body = _dtcs_body([_VIN_A, 123], [])
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        assert world["iot"].publishes == []


# ---------------------------------------------------------------------------
# Happy path dispatch
# ---------------------------------------------------------------------------

class TestDispatchHappyPath:
    def test_dtcs_online_cars_chosen_and_published(self, world):
        ddb = world["ddb"]
        iot = world["iot"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)

        resp = _dispatch(ddb, iot, _dtcs_body([_VIN_A], [_VIN_B], want_a=1, want_c=1))

        assert resp["statusCode"] == 200
        data = resp["json"]
        assert len(data["chosen"]) == 2
        assert len(iot.publishes) == 2

        # Check rows were written correctly
        commands = ddb.Table(_COMMANDS_TABLE).scan()["Items"]
        maker_rows = [r for r in commands if r.get("purpose") == "quality_investigation"]
        assert len(maker_rows) == 2
        for row in maker_rows:
            assert row["issuedBy"] == "avx-quality-agent"
            assert row["type"] == "sovd"
            assert row["status"] == "SENT"
            assert row["commandType"] == "read_dtcs"
            assert row["includeFreezeFrame"] is True
            assert isinstance(row["components"], list)  # never a set (memory trap)
            assert row["components"] == ["*"]

    def test_roles_in_chosen(self, world):
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [_VIN_B], want_a=1, want_c=1))
        roles = {c["role"] for c in resp["json"]["chosen"]}
        assert roles == {"affected", "control"}

    def test_identity_phase_no_freeze_frame(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        assert _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [], want_a=1))["statusCode"] == 200
        body = {
            "investigation_id": _INV_ID, "phase": "identity", "attempt": 0, "vins": [_VIN_A],
        }
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 200
        # Row must not carry includeFreezeFrame
        commands = world["ddb"].Table(_COMMANDS_TABLE).scan()["Items"]
        maker_rows = [r for r in commands if r.get("purpose") == "quality_investigation"
                      and r.get("commandType") == "read_identity"]
        assert len(maker_rows) == 1
        assert "includeFreezeFrame" not in maker_rows[0]

    def test_offline_car_not_chosen(self, world):
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A, connected=False)
        _seed_vehicle(ddb, _VIN_B)
        resp = _dispatch(ddb, world["iot"], _dtcs_body([_VIN_A, _VIN_B], [], want_a=2))
        assert resp["statusCode"] == 200
        vins_chosen = {c["vin"] for c in resp["json"]["chosen"]}
        assert _VIN_A not in vins_chosen
        assert _VIN_B in vins_chosen
        assert resp["json"]["offline"]["affected"] == 1


# ---------------------------------------------------------------------------
# Online window (mutant e)
# ---------------------------------------------------------------------------

class TestOnlineWindow:
    def test_9_min_old_is_online(self, world):
        _seed_vehicle(world["ddb"], _VIN_A, age_seconds=9 * 60)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [], want_a=1))
        assert resp["statusCode"] == 200
        assert len(resp["json"]["chosen"]) == 1

    def test_10_min_old_is_online_boundary(self, world):
        """Exactly 10 min is still online (<=)."""
        _seed_vehicle(world["ddb"], _VIN_A, age_seconds=10 * 60)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [], want_a=1))
        assert resp["statusCode"] == 200
        assert len(resp["json"]["chosen"]) == 1

    def test_20_min_old_is_offline(self, world):
        """(e) Mutant: treating 20-min-old as online would add this car; test expects empty."""
        _seed_vehicle(world["ddb"], _VIN_A, age_seconds=20 * 60)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [], want_a=1))
        assert resp["statusCode"] == 200
        assert resp["json"]["chosen"] == []
        assert resp["json"]["offline"]["affected"] == 1


# ---------------------------------------------------------------------------
# Hard ceiling (mutant c)
# ---------------------------------------------------------------------------

class TestCeiling:
    def test_ceiling_truncates_to_15(self, world):
        """(c) Raising the ceiling would let 16 cars through; test expects 15."""
        ddb = world["ddb"]
        # Seed 16 online vehicles
        vins = [f"MRDN000000000{i:04d}" for i in range(1, 17)]
        for vin in vins:
            _seed_vehicle(ddb, vin)
        # 10 affected + 6 controls = 16 candidates
        resp = _dispatch(ddb, world["iot"],
                         _dtcs_body(vins[:10], vins[10:], want_a=10, want_c=6))
        assert resp["statusCode"] == 200
        assert len(resp["json"]["chosen"]) == 15


# ---------------------------------------------------------------------------
# Daily cap (mutant d)
# ---------------------------------------------------------------------------

class TestDailyCap:
    def test_daily_cap_at_limit_returns_429(self, world):
        """(d) Dropping the condition allows the counter past 60; test expects 429."""
        ddb = world["ddb"]
        # Seed the counter at 59 (one slot left)
        today = _NOW.strftime("%Y-%m-%d")
        ddb.Table(_COMMANDS_TABLE).put_item(Item={
            "commandId": f"maker-read-cap#{today}",
            "count": 59,
            "ttl": 9999999999,
        })
        # One car request → counter goes 59 → 60 → OK
        _seed_vehicle(ddb, _VIN_A)
        resp1 = _dispatch(ddb, world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        assert resp1["statusCode"] == 200

        # Different investigation_id → fresh marker → picks VIN_B → counter would go 60→61 → 429
        # (must use a different investigation_id; same id would replay from VIN_A's marker)
        _seed_vehicle(ddb, _VIN_B)
        body2 = _dtcs_body([_VIN_B], [], want_a=1)
        body2["investigation_id"] = "inv-cap-second"
        resp2 = _dispatch(ddb, world["iot"], body2)
        assert resp2["statusCode"] == 429

    def test_row_put_lost_race_means_no_publish(self, world, monkeypatch):
        """A commands row that appears between the existence check and the put (another
        delivery wrote it, and so published) must not get a second publish (architect, after
        FA2b). Simulated by hiding the row from the module's get_item once.
        Mutant: publish despite the ConditionalCheckFailed → a publish happens → fails."""
        import boto3
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        cid = _mod._correlation_id(_INV_ID, _VIN_A, "read_dtcs", 0)
        ddb.Table(_COMMANDS_TABLE).put_item(Item={"commandId": cid, "vehicleId": _VIN_A,
                                                  "purpose": "quality_investigation"})
        real_resource = boto3.resource

        class _Table:
            def __init__(self, t):
                self._t = t

            def get_item(self, **kw):
                if kw.get("Key", {}).get("commandId") == cid:
                    return {}   # the race: not there at the check
                return self._t.get_item(**kw)

            def __getattr__(self, name):
                return getattr(self._t, name)

        class _Res:
            def __init__(self, r):
                self._r = r

            def Table(self, name):
                return _Table(self._r.Table(name))

        monkeypatch.setattr(boto3, "resource", lambda *a, **k: _Res(real_resource(*a, **k)))
        resp = _dispatch(ddb, world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        assert resp["statusCode"] == 200
        assert world["iot"].publishes == []

    def test_429_leaves_no_marker_so_redelivery_is_429_again(self, world):
        """At the daily cap no car is asked, so the investigation's marker must not stay:
        a redelivery must answer 429 again, not replay reads that were never sent
        (architect, after FA2b). Mutant: no marker cleanup on 429 → the second call
        replays the marker (200, chosen non-empty) and this test fails."""
        ddb = world["ddb"]
        today = _NOW.strftime("%Y-%m-%d")
        ddb.Table(_COMMANDS_TABLE).put_item(Item={
            "commandId": f"maker-read-cap#{today}", "count": 60, "ttl": 9999999999,
        })
        _seed_vehicle(ddb, _VIN_A)
        for _ in range(2):
            resp = _dispatch(ddb, world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
            assert resp["statusCode"] == 429
        assert ddb.Table(_COMMANDS_TABLE).get_item(
            Key={"commandId": _mod._marker_id(_INV_ID)}).get("Item") is None
        assert world["iot"].publishes == []

    def test_daily_cap_response_contains_used_and_cap(self, world):
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        resp = _dispatch(ddb, world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        assert resp["statusCode"] == 200
        daily = resp["json"]["daily"]
        assert "used" in daily
        assert daily["cap"] == 60


# ---------------------------------------------------------------------------
# Idempotency / repeat dispatch (mutant h)
# ---------------------------------------------------------------------------

class TestRepeatDispatch:
    def test_repeat_dispatch_no_new_publish(self, world):
        """(h) Publishing again on replay would double the publish count."""
        ddb = world["ddb"]
        iot = world["iot"]
        _seed_vehicle(ddb, _VIN_A)
        body = _dtcs_body([_VIN_A], [], want_a=1)

        resp1 = _dispatch(ddb, iot, body)
        assert resp1["statusCode"] == 200
        publishes_after_first = len(iot.publishes)

        resp2 = _dispatch(ddb, iot, body)
        assert resp2["statusCode"] == 200
        # No new publish on replay
        assert len(iot.publishes) == publishes_after_first

    def test_repeat_dispatch_returns_same_command_ids(self, world):
        ddb = world["ddb"]
        iot = world["iot"]
        _seed_vehicle(ddb, _VIN_A)
        body = _dtcs_body([_VIN_A], [], want_a=1)

        resp1 = _dispatch(ddb, iot, body)
        resp2 = _dispatch(ddb, iot, body)
        ids1 = {c["command_id"] for c in resp1["json"]["chosen"]}
        ids2 = {c["command_id"] for c in resp2["json"]["chosen"]}
        assert ids1 == ids2


# ---------------------------------------------------------------------------
# Ineligible candidates (D5 amended: skip + count, never refuse the whole request)
# ---------------------------------------------------------------------------

class TestIneligibleCandidates:
    def test_unknown_vin_skipped_and_counted(self, world):
        """Mutant: ineligible candidate published to → topic check catches it."""
        _seed_vehicle(world["ddb"], _VIN_B)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body(["UNKNOWNVINXXXXXX1", _VIN_B], [], want_a=2))
        assert resp["statusCode"] == 200
        # Only VIN_B was chosen; unknown VIN skipped
        vins_chosen = {c["vin"] for c in resp["json"]["chosen"]}
        assert "UNKNOWNVINXXXXXX1" not in vins_chosen
        assert _VIN_B in vins_chosen
        # No publish to the unknown VIN
        topics = {p["topic"] for p in world["iot"].publishes}
        assert not any("UNKNOWNVINXXXXXX1" in t for t in topics), (
            "Ineligible candidate must not be published to"
        )
        # Counted as ineligible
        assert resp["json"]["ineligible"]["affected"] == 1

    def test_non_demo_fleet_vin_skipped_and_counted(self, world):
        _seed_vehicle(world["ddb"], _VIN_A, fleet_id=_NON_DEMO_FLEET)
        _seed_vehicle(world["ddb"], _VIN_B)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A, _VIN_B], [], want_a=2))
        assert resp["statusCode"] == 200
        vins_chosen = {c["vin"] for c in resp["json"]["chosen"]}
        assert _VIN_A not in vins_chosen
        assert _VIN_B in vins_chosen
        assert resp["json"]["ineligible"]["affected"] == 1
        topics = {p["topic"] for p in world["iot"].publishes}
        assert not any(_VIN_A in t for t in topics)

    def test_all_ineligible_returns_200_with_no_chosen(self, world):
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body(["UNKNOWNVINXXXXXX1"], [], want_a=1))
        assert resp["statusCode"] == 200
        assert resp["json"]["chosen"] == []
        assert resp["json"]["ineligible"]["affected"] == 1

    def test_ineligible_controls_counted_separately(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], ["UNKNOWNVINXXXXXX1"], want_a=1, want_c=1))
        assert resp["statusCode"] == 200
        assert resp["json"]["ineligible"]["controls"] == 1
        assert resp["json"]["ineligible"]["affected"] == 0

    def test_eligible_and_ineligible_mixed(self, world):
        """Eligible cars fill the want; ineligibles are counted but don't block."""
        _seed_vehicle(world["ddb"], _VIN_A)
        _seed_vehicle(world["ddb"], _VIN_B)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body(["UNKNOWNVINXXXXXX1", _VIN_A, _VIN_B], [], want_a=2))
        assert resp["statusCode"] == 200
        vins_chosen = {c["vin"] for c in resp["json"]["chosen"]}
        assert _VIN_A in vins_chosen
        assert _VIN_B in vins_chosen
        assert resp["json"]["ineligible"]["affected"] == 1


# ---------------------------------------------------------------------------
# Publish pins (G2 W5 / FA2a MUST 5)
# ---------------------------------------------------------------------------

class TestPublishPins:
    """Pin the exact topic and payload for every publish."""

    _EXPECTED_DISPATCH_PAYLOAD_KEYS = frozenset({
        "command_type", "correlation_id", "vin", "vehicle_id",
        "components", "include_freeze_frame", "issued_by", "issued_at_ms",
    })
    _EXPECTED_IDENTITY_PAYLOAD_KEYS = frozenset({
        "command_type", "correlation_id", "vin", "vehicle_id",
        "components", "issued_by", "issued_at_ms",
    })

    def test_dtcs_publish_topic_and_payload(self, world):
        """Mutants: include_freeze_frame dropped; topic ...sovd/clear."""
        _seed_vehicle(world["ddb"], _VIN_A)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [], want_a=1, want_c=0))
        assert resp["statusCode"] == 200
        assert len(world["iot"].publishes) == 1

        pub = world["iot"].publishes[0]
        cid = resp["json"]["chosen"][0]["command_id"]

        # Exact topic (mutant: ...sovd/clear would change this)
        expected_topic = f"cms/commands/things/{_VIN_A}/executions/{cid}/sovd/request"
        assert pub["topic"] == expected_topic, (
            f"expected topic {expected_topic!r}, got {pub['topic']!r}"
        )

        payload = pub["payload"]
        assert payload["command_type"] == "read_dtcs"
        assert payload["correlation_id"] == cid
        assert payload["vin"] == _VIN_A
        assert payload["vehicle_id"] == _VIN_A
        assert payload["components"] == ["*"]
        assert payload["include_freeze_frame"] is True, (
            "include_freeze_frame must be True on read_dtcs (mutant: dropped)"
        )
        assert payload["issued_by"] == "avx-quality-agent"
        assert set(payload.keys()) == self._EXPECTED_DISPATCH_PAYLOAD_KEYS, (
            f"unexpected dtcs payload keys: {set(payload.keys())}"
        )

    def test_identity_publish_topic_and_payload(self, world):
        """include_freeze_frame must be absent on read_identity."""
        _seed_vehicle(world["ddb"], _VIN_A)
        # Dispatch dtcs first so the identity phase can reference it
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        world["iot"].publishes.clear()

        body = {"investigation_id": _INV_ID, "phase": "identity", "attempt": 0, "vins": [_VIN_A]}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 200
        assert len(world["iot"].publishes) == 1

        pub = world["iot"].publishes[0]
        cid = resp["json"]["chosen"][0]["command_id"]

        expected_topic = f"cms/commands/things/{_VIN_A}/executions/{cid}/sovd/request"
        assert pub["topic"] == expected_topic

        payload = pub["payload"]
        assert payload["command_type"] == "read_identity"
        assert payload["correlation_id"] == cid
        assert payload["vin"] == _VIN_A
        assert payload["vehicle_id"] == _VIN_A
        assert payload["components"] == ["*"]
        assert payload["issued_by"] == "avx-quality-agent"
        assert "include_freeze_frame" not in payload, (
            "include_freeze_frame must be absent on read_identity"
        )
        assert set(payload.keys()) == self._EXPECTED_IDENTITY_PAYLOAD_KEYS, (
            f"unexpected identity payload keys: {set(payload.keys())}"
        )

    def test_two_cars_two_distinct_topics(self, world):
        """Each car gets its own topic with its own correlation id."""
        _seed_vehicle(world["ddb"], _VIN_A)
        _seed_vehicle(world["ddb"], _VIN_B)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [_VIN_B], want_a=1, want_c=1))
        assert resp["statusCode"] == 200
        topics = {p["topic"] for p in world["iot"].publishes}
        assert len(topics) == 2
        for pub in world["iot"].publishes:
            vin = pub["payload"]["vin"]
            cid = pub["payload"]["correlation_id"]
            assert pub["topic"] == f"cms/commands/things/{vin}/executions/{cid}/sovd/request"


# ---------------------------------------------------------------------------
# Results route — basic
# ---------------------------------------------------------------------------

class TestResults:
    def _dispatch_and_get_id(self, world) -> str:
        _seed_vehicle(world["ddb"], _VIN_A)
        resp = _dispatch(world["ddb"], world["iot"],
                         _dtcs_body([_VIN_A], [], want_a=1))
        assert resp["statusCode"] == 200
        return resp["json"]["chosen"][0]["command_id"]

    def test_results_happy_path(self, world):
        cid = self._dispatch_and_get_id(world)
        resp = _results({"command_ids": [cid]})
        assert resp["statusCode"] == 200
        results = resp["json"]["results"]
        assert len(results) == 1
        assert results[0]["command_id"] == cid
        assert results[0]["vin"] == _VIN_A
        assert results[0]["status"] == "SENT"

    def test_results_key_set_exact(self, world):
        """Mutants: (g) issuedBy in projection; topic in projection → both caught here."""
        cid = self._dispatch_and_get_id(world)
        resp = _results({"command_ids": [cid]})
        assert resp["statusCode"] == 200
        result = resp["json"]["results"][0]

        expected_keys = {"command_id", "vin", "command_type", "status",
                         "issued_at", "responded_at", "answer"}
        assert set(result.keys()) == expected_keys, (
            f"results key set must be exactly {expected_keys}; "
            f"got {set(result.keys())}"
        )

    def test_results_no_issued_by(self, world):
        """(g) Including issuedBy in the projection must fail this test."""
        cid = self._dispatch_and_get_id(world)
        resp = _results({"command_ids": [cid]})
        result = resp["json"]["results"][0]
        assert "issuedBy" not in result, (
            "issuedBy must not be in the results projection (spec D5)."
        )

    def test_non_maker_row_returns_not_found(self, world):
        """(f) Returning non-maker rows would make this fail."""
        # Seed a row WITHOUT purpose=quality_investigation
        world["ddb"].Table(_COMMANDS_TABLE).put_item(Item={
            "commandId": "qr-" + "a" * 40,
            "vin": _VIN_A,
            "commandType": "read_dtcs",
            "status": "SENT",
            "issuedAt": _NOW.isoformat(),
            "issuedBy": "fleet-operator",
            # No "purpose" field
        })
        resp = _results({"command_ids": ["qr-" + "a" * 40]})
        assert resp["statusCode"] == 200
        result = resp["json"]["results"][0]
        assert result["status"] == "not_found"

    def test_unknown_command_id_returns_not_found(self, world):
        resp = _results({"command_ids": ["qr-" + "b" * 40]})
        assert resp["statusCode"] == 200
        assert resp["json"]["results"][0]["status"] == "not_found"

    def test_results_caller_check(self, world):
        resp = _results({"command_ids": []}, session_arn=_OTHER_SESSION)
        assert resp["statusCode"] == 403

    def test_results_mixed_maker_and_non_maker(self, world):
        cid = self._dispatch_and_get_id(world)
        # Seed a valid-format non-maker id
        other_cid = "qr-" + "c" * 40
        world["ddb"].Table(_COMMANDS_TABLE).put_item(Item={
            "commandId": other_cid,
            "vin": _VIN_B,
            "commandType": "read_dtcs",
            "status": "SENT",
        })
        resp = _results({"command_ids": [cid, other_cid]})
        results = resp["json"]["results"]
        assert len(results) == 2
        found = {r["command_id"]: r["status"] for r in results}
        assert found[cid] != "not_found"
        assert found[other_cid] == "not_found"


# ---------------------------------------------------------------------------
# Results: command_id format validation (FA2a MUST 4)
# ---------------------------------------------------------------------------

class TestResultsCommandIdValidation:
    """command_ids entries not matching ^qr-[0-9a-f]{40}$ → 400, never 500."""

    @pytest.mark.parametrize("bad_id", [
        "not-a-valid-id",
        "qr-short",
        "QR-" + "a" * 40,       # uppercase Q
        "qr-" + "g" * 40,       # 'g' not hex
        123,                     # int
        {"id": "qr-abc"},        # dict
    ])
    def test_bad_command_id_format_is_400(self, world, bad_id):
        resp = _results({"command_ids": [bad_id]})
        assert resp["statusCode"] == 400, (
            f"command_id {bad_id!r} must be refused with 400"
        )

    def test_valid_command_id_format_accepted(self, world):
        """A well-formed id that doesn't exist returns not_found (not 400)."""
        resp = _results({"command_ids": ["qr-" + "0" * 40]})
        assert resp["statusCode"] == 200
        assert resp["json"]["results"][0]["status"] == "not_found"


# ---------------------------------------------------------------------------
# Architect additions (review of 2.1): numbers in a responded row, input caps
# ---------------------------------------------------------------------------

class TestArchitectAdditions:
    def test_results_serialise_a_responded_row_with_numbers(self, world):
        """A responded row's ``response`` map holds DynamoDB numbers (Decimal); the route
        must still answer 200 with plain JSON numbers."""
        from decimal import Decimal
        _seed_vehicle(world["ddb"], _VIN_A)
        resp = _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        cid = resp["json"]["chosen"][0]["command_id"]
        world["ddb"].Table(_COMMANDS_TABLE).update_item(
            Key={"commandId": cid},
            UpdateExpression="SET #s = :s, respondedAt = :r, #resp = :m",
            ExpressionAttributeNames={"#s": "status", "#resp": "response"},
            ExpressionAttributeValues={
                ":s": "SUCCEEDED", ":r": _NOW.isoformat(),
                ":m": {"status": "SUCCEEDED", "latency_ms": Decimal("3400"),
                       "components": {"ECU_ENGINE": {"id": "ECU_ENGINE", "dtcs": [
                           {"code": "P1AB2", "status": "confirmed",
                            "occurrence_count": Decimal("1"),
                            "first_seen_ms": Decimal("1762786800000"),
                            "freeze_frame": {"v": {"value": Decimal("12.5"), "unit": "V"}}}]}}},
            },
        )
        out = _results({"command_ids": [cid]})
        assert out["statusCode"] == 200
        answer = out["json"]["results"][0]["answer"]
        dtc = answer["components"]["ECU_ENGINE"]["dtcs"][0]
        assert dtc["occurrence_count"] == 1 and isinstance(dtc["occurrence_count"], int)
        assert dtc["freeze_frame"]["v"]["value"] == 12.5
        assert out["json"]["results"][0]["status"] == "SUCCEEDED"

    def test_identity_vins_over_ceiling_is_400(self, world):
        vins = [f"MRDN000000000{i:04d}" for i in range(1, 17)]
        for v in vins:
            _seed_vehicle(world["ddb"], v)
        body = {"investigation_id": _INV_ID, "phase": "identity", "attempt": 0, "vins": vins}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        assert world["iot"].publishes == []

    def test_candidates_over_200_is_400(self, world):
        body = _dtcs_body([f"MRDN00000000{i:05d}" for i in range(201)], [])
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        assert world["iot"].publishes == []

    @pytest.mark.parametrize("want", [{"affected": 16, "controls": 0}, {"affected": -1, "controls": 0},
                                      {"affected": "10", "controls": 5}, {"affected": True, "controls": 0}])
    def test_bad_want_is_400(self, world, want):
        _seed_vehicle(world["ddb"], _VIN_A)
        body = _dtcs_body([_VIN_A], [])
        body["want"] = want
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        assert world["iot"].publishes == []


class TestIdentityAndCap:
    """The vins path (identity, retries) is only for cars the dtcs phase chose, and it
    doesn't count against the daily cap again (architect, review of 2.1)."""

    def _counter(self, world):
        today = _NOW.strftime("%Y-%m-%d")
        item = world["ddb"].Table(_COMMANDS_TABLE).get_item(
            Key={"commandId": f"maker-read-cap#{today}"}).get("Item") or {}
        return int(item.get("count", 0))

    def test_identity_for_a_car_not_chosen_is_400(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        _seed_vehicle(world["ddb"], _VIN_B)
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        n = len(world["iot"].publishes)
        body = {"investigation_id": _INV_ID, "phase": "identity", "attempt": 0, "vins": [_VIN_B]}
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 400
        assert len(world["iot"].publishes) == n

    def test_identity_for_another_investigations_car_is_400(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        body = {"investigation_id": "inv-other", "phase": "identity", "attempt": 0, "vins": [_VIN_A]}
        assert _dispatch(world["ddb"], world["iot"], body)["statusCode"] == 400

    def test_identity_and_retry_dont_count(self, world):
        _seed_vehicle(world["ddb"], _VIN_A)
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        assert self._counter(world) == 1
        for phase, attempt in (("identity", 0), ("dtcs", 1), ("identity", 1)):
            body = {"investigation_id": _INV_ID, "phase": phase, "attempt": attempt, "vins": [_VIN_A]}
            assert _dispatch(world["ddb"], world["iot"], body)["statusCode"] == 200
        assert self._counter(world) == 1
        assert len(world["iot"].publishes) == 4

    def test_four_full_investigations_fit_the_daily_cap(self, world):
        """60 cars a day = four investigations of 15, each with its identity phase."""
        vins = [f"MRDN000000000{i:04d}" for i in range(1, 16)]
        for v in vins:
            _seed_vehicle(world["ddb"], v)
        for k in range(4):
            inv = f"inv-cap-{k}"
            b = _dtcs_body(vins[:10], vins[10:], want_a=10, want_c=5)
            b["investigation_id"] = inv
            assert _dispatch(world["ddb"], world["iot"], b)["statusCode"] == 200
            ib = {"investigation_id": inv, "phase": "identity", "attempt": 0, "vins": vins}
            assert _dispatch(world["ddb"], world["iot"], ib)["statusCode"] == 200
        assert self._counter(world) == 60
        b = _dtcs_body(vins[:1], [], want_a=1)
        b["investigation_id"] = "inv-cap-5"
        assert _dispatch(world["ddb"], world["iot"], b)["statusCode"] == 429


# ---------------------------------------------------------------------------
# FA2b: idempotency marker — written before publish; replays on redelivery
# ---------------------------------------------------------------------------

class TestMarker:
    """dtcs attempt-0 idempotency marker: written before publish, replays on redelivery.

    Mutation guards:
      no marker read (re-pick on redelivery)   → test_redelivery_replays_first_pick_even_if_online_set_changed
      marker written after the publishes        → test_marker_exists_before_first_publish
      publish before row put                    → test_row_exists_before_publish
      marker returned by results               → test_marker_id_in_results_is_400
    """

    def test_marker_written_on_first_dispatch(self, world):
        """Marker row exists in commands table after a successful dtcs dispatch."""
        _seed_vehicle(world["ddb"], _VIN_A)
        body = _dtcs_body([_VIN_A], [], want_a=1)
        resp = _dispatch(world["ddb"], world["iot"], body)
        assert resp["statusCode"] == 200

        marker_key = _mod._marker_id(_INV_ID)
        item = world["ddb"].Table(_COMMANDS_TABLE).get_item(
            Key={"commandId": marker_key}
        ).get("Item")
        assert item is not None, "Marker row must exist after dispatch"
        assert item["purpose"] == _mod._MARKER_PURPOSE
        assert "vehicleId" not in item, "Marker must not have vehicleId (stays out of vehicleId-index)"
        assert "chosen" in item
        assert "createdAt" in item
        assert "ttl" in item
        assert any(e["vin"] == _VIN_A for e in item["chosen"])

    def test_marker_has_no_vehicle_id(self, world):
        """Marker must not carry vehicleId — keeps it out of vehicleId-index."""
        _seed_vehicle(world["ddb"], _VIN_A)
        _dispatch(world["ddb"], world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        mk = _mod._marker_id(_INV_ID)
        item = world["ddb"].Table(_COMMANDS_TABLE).get_item(Key={"commandId": mk}).get("Item")
        assert item is not None
        assert "vehicleId" not in item

    def test_marker_chosen_stores_vin_and_role(self, world):
        """Marker's {vin: role} matches first dispatch, and replay preserves it (MUST 4).

        Mutation guard: replay labels every car 'affected' (NM2) → role map mismatch.
        Test uses one affected car (_VIN_A) and one control (_VIN_B).
        """
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        resp1 = _dispatch(ddb, world["iot"],
                          _dtcs_body([_VIN_A], [_VIN_B], want_a=1, want_c=1))
        assert resp1["statusCode"] == 200

        first_role_map = {c["vin"]: c["role"] for c in resp1["json"]["chosen"]}
        assert first_role_map == {_VIN_A: "affected", _VIN_B: "control"}, (
            f"First dispatch role map: {first_role_map}"
        )

        # Marker's {vin: role} must match the first dispatch
        mk = _mod._marker_id(_INV_ID)
        item = ddb.Table(_COMMANDS_TABLE).get_item(Key={"commandId": mk}).get("Item")
        marker_role_map = {e["vin"]: e["role"] for e in item["chosen"]}
        assert marker_role_map == first_role_map, (
            f"Marker role map {marker_role_map} must equal first dispatch's {first_role_map}"
        )

        # Replay's {vin: role} must also match (MUST 4; mutant: all 'affected' → fails here)
        resp2 = _dispatch(ddb, world["iot"],
                          _dtcs_body([_VIN_A], [_VIN_B], want_a=1, want_c=1))
        assert resp2["statusCode"] == 200
        replay_role_map = {c["vin"]: c["role"] for c in resp2["json"]["chosen"]}
        assert replay_role_map == first_role_map, (
            f"Replay role map {replay_role_map} must equal first dispatch's {first_role_map}. "
            f"Mutant 'replay labels every car affected' would change {{VIN_B: control}} to "
            f"{{VIN_B: affected}}."
        )
        vins_in_marker = {e["vin"] for e in item["chosen"]}
        assert vins_in_marker == {_VIN_A, _VIN_B}

    def test_redelivery_replays_first_pick_even_if_online_set_changed(self, world):
        """
        Mutant: 'marker never read' — without the marker read, a redelivery re-picks
        and can choose different cars when the online set has changed.
        """
        ddb = world["ddb"]
        iot = world["iot"]
        _seed_vehicle(ddb, _VIN_A, connected=True)
        _seed_vehicle(ddb, _VIN_B, connected=False)  # VIN_B offline initially

        body = _dtcs_body([_VIN_A, _VIN_B], [], want_a=2)
        resp1 = _dispatch(ddb, iot, body)
        assert resp1["statusCode"] == 200
        first_chosen_vins = {c["vin"] for c in resp1["json"]["chosen"]}
        first_cids = {c["command_id"] for c in resp1["json"]["chosen"]}
        first_publish_count = len(iot.publishes)

        # Flip online set: VIN_B now online, VIN_A offline
        _seed_vehicle(ddb, _VIN_A, connected=False)
        _seed_vehicle(ddb, _VIN_B, connected=True)

        # Redelivery with same body
        resp2 = _dispatch(ddb, iot, body)
        assert resp2["statusCode"] == 200

        second_chosen_vins = {c["vin"] for c in resp2["json"]["chosen"]}
        second_cids = {c["command_id"] for c in resp2["json"]["chosen"]}

        assert second_chosen_vins == first_chosen_vins, (
            f"Redelivery must replay first pick {first_chosen_vins}, "
            f"not new online set; got {second_chosen_vins}"
        )
        assert second_cids == first_cids, "Redelivery must return same command ids as first dispatch"
        assert len(iot.publishes) == first_publish_count, "No new publish on redelivery"

    def test_redelivery_no_counter_change(self, world):
        """Redelivery (marker present) must not increment the daily counter."""
        ddb = world["ddb"]
        iot = world["iot"]
        _seed_vehicle(ddb, _VIN_A)
        body = _dtcs_body([_VIN_A], [], want_a=1)
        _dispatch(ddb, iot, body)

        today = _NOW.strftime("%Y-%m-%d")

        def _counter():
            item = ddb.Table(_COMMANDS_TABLE).get_item(
                Key={"commandId": f"maker-read-cap#{today}"}
            ).get("Item") or {}
            return int(item.get("count", 0))

        count_after_first = _counter()
        _dispatch(ddb, iot, body)  # redelivery
        assert _counter() == count_after_first, (
            "Daily counter must not change on redelivery (marker replay)"
        )

    def test_concurrent_delivery_winner_replays(self, world):
        """Pre-seed the marker (another instance won) → this call replays, no new pick/publish."""
        ddb = world["ddb"]
        iot = world["iot"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_C)

        mk = _mod._marker_id(_INV_ID)
        cid_a = _mod._correlation_id(_INV_ID, _VIN_A, "read_dtcs", 0)

        # Winning instance's marker and row already in DB
        ddb.Table(_COMMANDS_TABLE).put_item(Item={
            "commandId": mk,
            "purpose": _mod._MARKER_PURPOSE,
            "chosen": [{"vin": _VIN_A, "role": "affected"}],
            "createdAt": _NOW.isoformat(),
            "ttl": 9999999999,
        })
        ddb.Table(_COMMANDS_TABLE).put_item(Item={
            "commandId": cid_a,
            "vehicleId": _VIN_A,
            "vin": _VIN_A,
            "type": "sovd",
            "commandType": "read_dtcs",
            "status": "SENT",
            "correlationId": cid_a,
            "purpose": "quality_investigation",
            "issuedAt": _NOW.isoformat(),
            "timestamp": int(_NOW.timestamp() * 1000),
            "topic": f"cms/commands/things/{_VIN_A}/executions/{cid_a}/sovd/request",
            "issuedBy": "avx-quality-agent",
            "ttl": 9999999999,
            "components": ["*"],
        })

        # This call: reads marker → replays VIN_A; must NOT pick VIN_C
        body = _dtcs_body([_VIN_A, _VIN_C], [], want_a=2)
        resp = _dispatch(ddb, iot, body)
        assert resp["statusCode"] == 200
        chosen_vins = {c["vin"] for c in resp["json"]["chosen"]}
        assert chosen_vins == {_VIN_A}, (
            f"Concurrent replay must return exactly the marker's cars {{VIN_A}}, got {chosen_vins}"
        )
        # Command id matches what the winning instance wrote
        assert resp["json"]["chosen"][0]["command_id"] == cid_a
        assert len(iot.publishes) == 0, "No publish on replay from pre-seeded marker"

    def test_marker_exists_before_first_publish(self, world):
        """
        Mutant: 'marker written after publishing' — if the marker put happens after
        publishes, it won't exist in the DB when publish fires.
        A verifying IoT client checks the DB at publish time.
        """
        class _VerifyingIoT:
            def __init__(self, ddb_, table_name, marker_k):
                self._ddb = ddb_
                self._table = table_name
                self._mk = marker_k
                self.publishes: list[dict] = []
                self.marker_found: list[bool] = []

            def publish(self, *, topic, qos, payload):
                tbl = self._ddb.Table(self._table)
                found = tbl.get_item(Key={"commandId": self._mk}).get("Item") is not None
                self.marker_found.append(found)
                self.publishes.append({"topic": topic, "qos": qos, "payload": json.loads(payload)})

        _seed_vehicle(world["ddb"], _VIN_A)
        mk = _mod._marker_id(_INV_ID)
        iot = _VerifyingIoT(world["ddb"], _COMMANDS_TABLE, mk)

        body = _dtcs_body([_VIN_A], [], want_a=1)
        resp = _dispatch(world["ddb"], iot, body)
        assert resp["statusCode"] == 200
        assert len(iot.publishes) == 1
        assert all(iot.marker_found), (
            "Marker must be written to the commands table BEFORE any IoT publish "
            "(marker-after-publish mutant would make this False)"
        )

    def test_row_exists_before_publish(self, world):
        """
        Mutant: 'publish before row put' — if publish fires before put_item,
        the commands row doesn't exist yet when the IoT message is sent.
        A verifying IoT client checks the row at publish time.
        """
        class _RowCheckIoT:
            def __init__(self, ddb_, table_name):
                self._ddb = ddb_
                self._table = table_name
                self.publishes: list[dict] = []
                self.row_found: list[bool] = []

            def publish(self, *, topic, qos, payload):
                p = json.loads(payload)
                tbl = self._ddb.Table(self._table)
                found = tbl.get_item(Key={"commandId": p["correlation_id"]}).get("Item") is not None
                self.row_found.append(found)
                self.publishes.append({"topic": topic, "qos": qos, "payload": p})

        _seed_vehicle(world["ddb"], _VIN_A)
        iot = _RowCheckIoT(world["ddb"], _COMMANDS_TABLE)

        resp = _dispatch(world["ddb"], iot, _dtcs_body([_VIN_A], [], want_a=1))
        assert resp["statusCode"] == 200
        assert len(iot.publishes) == 1
        assert all(iot.row_found), (
            "Commands row must be written BEFORE IoT publish "
            "(publish-before-put mutant would make this False)"
        )

    def test_marker_id_in_results_is_400(self, world):
        """MUST 5: marker id sent to read_results → 400 (doesn't match ^qr-[0-9a-f]{40}$)."""
        mk = _mod._marker_id(_INV_ID)
        resp = _results({"command_ids": [mk]})
        assert resp["statusCode"] == 400, (
            f"marker id {mk!r} must be rejected with 400 by read_results"
        )

    def test_marker_row_never_returned_by_results(self, world):
        """MUST 5: even if a marker row exists in DDB, read_results rejects the key with 400."""
        mk = _mod._marker_id(_INV_ID)
        world["ddb"].Table(_COMMANDS_TABLE).put_item(Item={
            "commandId": mk,
            "purpose": _mod._MARKER_PURPOSE,
            "chosen": [{"vin": _VIN_A, "role": "affected"}],
            "createdAt": _NOW.isoformat(),
            "ttl": 9999999999,
        })
        resp = _results({"command_ids": [mk]})
        assert resp["statusCode"] == 400

    def test_marker_id_format(self):
        """Marker key starts with 'qr-inv-' (not 'qr-' + pure hex) so fullmatch rejects it."""
        mk = _mod._marker_id("inv-abc")
        assert mk.startswith("qr-inv-"), f"expected 'qr-inv-' prefix, got {mk!r}"
        assert not _mod._COMMAND_ID_RE.fullmatch(mk), (
            "Marker id must NOT match _COMMAND_ID_RE (would allow it into results)"
        )

    def test_identity_phase_no_marker_written(self, world):
        """Identity and retry dispatches do not write a marker (markers only for dtcs attempt 0)."""
        ddb = world["ddb"]
        iot = world["iot"]
        inv2 = "inv-identity-no-marker"
        _seed_vehicle(ddb, _VIN_B)

        # dtcs first
        b = _dtcs_body([_VIN_B], [], want_a=1)
        b["investigation_id"] = inv2
        _dispatch(ddb, iot, b)

        mk2 = _mod._marker_id(inv2)
        assert ddb.Table(_COMMANDS_TABLE).get_item(
            Key={"commandId": mk2}
        ).get("Item") is not None, "dtcs must write marker"

        # count commands rows before identity
        rows_before = len(ddb.Table(_COMMANDS_TABLE).scan()["Items"])

        # identity dispatch
        b_id = {"investigation_id": inv2, "phase": "identity", "attempt": 0, "vins": [_VIN_B]}
        resp = _dispatch(ddb, iot, b_id)
        assert resp["statusCode"] == 200

        # Confirm no second marker was written (identity doesn't use marker_key)
        rows_after = len(ddb.Table(_COMMANDS_TABLE).scan()["Items"])
        # identity adds 1 row (the identity command), not 2 (which would mean a second marker)
        assert rows_after == rows_before + 1, (
            "Identity phase must add exactly one commands row; "
            "extra rows would indicate an unexpected marker write"
        )


# ---------------------------------------------------------------------------
# FC2a — MUST 1 & 2: cleanup on exception after marker put
# ---------------------------------------------------------------------------

class _RaisingIoT:
    """IoT client that raises on every publish — used to test MUST 1 & 2."""
    def publish(self, *, topic: str, qos: int, payload: str) -> None:
        raise RuntimeError("simulated IoT failure")


class _RaisingAfterFirstIoT:
    """IoT client that publishes the first call OK and raises on the second."""
    def __init__(self) -> None:
        self.publishes: list[dict] = []

    def publish(self, *, topic: str, qos: int, payload: str) -> None:
        if len(self.publishes) == 0:
            self.publishes.append({"topic": topic, "qos": qos, "payload": json.loads(payload)})
        else:
            raise RuntimeError("simulated IoT failure on second publish")


class TestFailureCleanup:
    """MUST 1 & MUST 2: cleanup when an exception occurs after the marker is put.

    FC2a mutation guards:
      marker kept after publish error on car 1   → test_exception_before_first_publish_deletes_marker
      row kept after publish failed              → test_failed_publish_deletes_cars_row
    """

    def test_exception_before_first_publish_deletes_marker(self, world):
        """MUST 1: exception before the first successful publish deletes the marker.

        Mutant: marker kept after publish error on car 1 → redelivery would replay rows
        that were never published; this test checks the marker is gone so that cannot happen.
        """
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)

        body = _dtcs_body([_VIN_A], [], want_a=1)
        with pytest.raises(RuntimeError, match="simulated IoT failure"):
            _mod.dispatch_reads(
                _iam_event(), body,
                role_arn=_ROLE_ARN, tables=dict(_TABLES),
                iot_client=_RaisingIoT(), now=_NOW,
            )

        # Marker must be deleted (MUST 1)
        marker_key = _mod._marker_id(_INV_ID)
        item = ddb.Table(_COMMANDS_TABLE).get_item(Key={"commandId": marker_key}).get("Item")
        assert item is None, (
            "Marker must be deleted after exception before first publish. "
            "Mutant 'marker kept after publish error on car 1' leaves it present."
        )

    def test_failed_publish_deletes_cars_row(self, world):
        """MUST 2: a publish that raises deletes that car's row (conditional on status=SENT).

        Mutant: row kept after publish failed → that car's row stays SENT; a replay would
        include it even though no read was ever published.
        """
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)

        body = _dtcs_body([_VIN_A], [], want_a=1)
        with pytest.raises(RuntimeError, match="simulated IoT failure"):
            _mod.dispatch_reads(
                _iam_event(), body,
                role_arn=_ROLE_ARN, tables=dict(_TABLES),
                iot_client=_RaisingIoT(), now=_NOW,
            )

        # The car's commands row must be deleted (MUST 2)
        cid = _mod._correlation_id(_INV_ID, _VIN_A, "read_dtcs", 0)
        item = ddb.Table(_COMMANDS_TABLE).get_item(Key={"commandId": cid}).get("Item")
        assert item is None, (
            "Car's row must be deleted after publish failure (MUST 2). "
            "Mutant 'row kept after publish failed' leaves it present."
        )

    def test_second_publish_failure_keeps_marker(self, world):
        """MUST 1: if the first publish succeeded, the marker is kept on a later failure.

        Two cars: car 1 publishes OK, car 2 raises. The marker must NOT be deleted
        because car 1 was already successfully dispatched.
        """
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        iot = _RaisingAfterFirstIoT()

        body = _dtcs_body([_VIN_A], [_VIN_B], want_a=1, want_c=1)
        with pytest.raises(RuntimeError, match="simulated IoT failure"):
            _mod.dispatch_reads(
                _iam_event(), body,
                role_arn=_ROLE_ARN, tables=dict(_TABLES),
                iot_client=iot, now=_NOW,
            )

        assert len(iot.publishes) == 1  # car 1 published successfully

        # Marker must be KEPT (car 1 was published successfully)
        marker_key = _mod._marker_id(_INV_ID)
        item = ddb.Table(_COMMANDS_TABLE).get_item(Key={"commandId": marker_key}).get("Item")
        assert item is not None, (
            "Marker must be kept after a second-publish failure (first publish succeeded)."
        )

        # Car 1's row must exist; car 2's row must be deleted (MUST 2)
        cid_a = _mod._correlation_id(_INV_ID, _VIN_A, "read_dtcs", 0)
        cid_b = _mod._correlation_id(_INV_ID, _VIN_B, "read_dtcs", 0)
        assert ddb.Table(_COMMANDS_TABLE).get_item(
            Key={"commandId": cid_a}).get("Item") is not None, "Car 1 row must exist"
        assert ddb.Table(_COMMANDS_TABLE).get_item(
            Key={"commandId": cid_b}).get("Item") is None, "Car 2 row must be deleted"


# ---------------------------------------------------------------------------
# Review g2 c3 W1 — any error between the marker put and the first publish drops the
# marker (one handler around steps 5c-7), and a redelivery picks and publishes again.
# ---------------------------------------------------------------------------

def _fail_commands_op_once(monkeypatch, op: str, pred, exc: BaseException,
                           write_first: bool = False) -> dict:
    """Make the commands table's `op` raise `exc` once, on the first call where pred(kwargs).

    write_first: perform the real call, then raise (a put that wrote but timed out).
    """
    state = {"fired": False}
    real_resource = boto3.resource  # dispatch_reads imports boto3 inside the function

    def resource(*a, **k):
        r = real_resource(*a, **k)
        real_table = r.Table

        def table(name):
            t = real_table(name)
            if name == _COMMANDS_TABLE:
                real_op = getattr(t, op)

                def wrapped(**kw):
                    if not state["fired"] and pred(kw):
                        state["fired"] = True
                        if write_first:
                            real_op(**kw)
                        raise exc
                    return real_op(**kw)
                setattr(t, op, wrapped)
            return t
        r.Table = table
        return r

    monkeypatch.setattr(boto3, "resource", resource)
    return state


def _is_car_row_key(kw) -> bool:
    cid = str((kw.get("Key") or kw.get("Item") or {}).get("commandId", ""))
    return cid.startswith("qr-") and cid != _mod._marker_id(_INV_ID)


def _is_counter_key(kw) -> bool:
    return str((kw.get("Key") or {}).get("commandId", "")).startswith("maker-read-cap#")


class TestFailureCleanupWrap:
    """Review g2 c3 W1: the marker is dropped for every error before the first publish.

    Mutation guards (each must fail at least one test here):
      the handler's marker delete removed          → all four tests
      the row-put error's row delete removed       → test_row_put_timeout_drops_marker_and_row
    """

    def _assert_clean_then_redelivery_publishes(self, ddb, monkeypatch, n: int) -> None:
        marker = ddb.Table(_COMMANDS_TABLE).get_item(
            Key={"commandId": _mod._marker_id(_INV_ID)}).get("Item")
        assert marker is None, "a failure before the first publish must drop the marker"
        # The injected failure fires once, so the redelivery runs on the real table.
        iot2 = FakeIoT()
        resp = _dispatch(ddb, iot2, _dtcs_body([_VIN_A, _VIN_B], [], want_a=2))
        assert resp["statusCode"] == 200
        assert len(resp["json"]["chosen"]) == n, (
            "the redelivery must pick again, not replay an empty dispatch (AVX would record "
            "none_online for cars that were online)")
        assert len(iot2.publishes) == n

    def _first(self, ddb, exc_type):
        with pytest.raises(exc_type):
            _mod.dispatch_reads(
                _iam_event(), _dtcs_body([_VIN_A, _VIN_B], [], want_a=2),
                role_arn=_ROLE_ARN, tables=dict(_TABLES), iot_client=FakeIoT(), now=_NOW,
            )

    def test_counter_client_error_drops_marker(self, world, monkeypatch):
        from botocore.exceptions import ClientError
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        _fail_commands_op_once(monkeypatch, "update_item", _is_counter_key, ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}},
            "UpdateItem"))
        self._first(ddb, ClientError)
        self._assert_clean_then_redelivery_publishes(ddb, monkeypatch, 2)

    def test_counter_botocore_error_drops_marker(self, world, monkeypatch):
        from botocore.exceptions import EndpointConnectionError
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        _fail_commands_op_once(monkeypatch, "update_item", _is_counter_key,
                               EndpointConnectionError(endpoint_url="https://dynamodb"))
        self._first(ddb, EndpointConnectionError)
        self._assert_clean_then_redelivery_publishes(ddb, monkeypatch, 2)

    def test_row_exists_get_item_error_drops_marker(self, world, monkeypatch):
        from botocore.exceptions import ClientError
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        _fail_commands_op_once(monkeypatch, "get_item", _is_car_row_key, ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "x"}}, "GetItem"))
        self._first(ddb, ClientError)
        self._assert_clean_then_redelivery_publishes(ddb, monkeypatch, 2)

    def test_row_put_timeout_drops_marker_and_row(self, world, monkeypatch):
        """A put that wrote the row and then timed out: the row and the marker are dropped."""
        from botocore.exceptions import ReadTimeoutError
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        _fail_commands_op_once(monkeypatch, "put_item", _is_car_row_key,
                               ReadTimeoutError(endpoint_url="https://dynamodb"),
                               write_first=True)
        self._first(ddb, ReadTimeoutError)
        cid_a = _mod._correlation_id(_INV_ID, _VIN_A, "read_dtcs", 0)
        assert ddb.Table(_COMMANDS_TABLE).get_item(
            Key={"commandId": cid_a}).get("Item") is None, (
            "a timed-out put that wrote the row must be undone: the car was never published to")
        self._assert_clean_then_redelivery_publishes(ddb, monkeypatch, 2)


# ---------------------------------------------------------------------------
# FC2a — MUST 3: replay filters to cars with existing rows; returns stored counts
# ---------------------------------------------------------------------------

class TestReplayFC2a:
    """MUST 3: replay skips cars whose row was deleted and returns stored offline/ineligible.

    FC2a mutation guard:
      replay returns cars without rows → test_replay_skips_cars_without_rows
    """

    def test_replay_skips_cars_without_rows(self, world):
        """MUST 3: replay returns only marker cars whose attempt-0 commands row exists.

        Mutant: replay returns ALL marker cars regardless of row existence →
        this test fails because the deleted row's VIN still appears in chosen.
        """
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        body = _dtcs_body([_VIN_A], [_VIN_B], want_a=1, want_c=1)

        resp1 = _dispatch(ddb, world["iot"], body)
        assert resp1["statusCode"] == 200
        assert len(resp1["json"]["chosen"]) == 2

        # Simulate a failed publish for VIN_B by deleting its row
        cid_b = _mod._correlation_id(_INV_ID, _VIN_B, "read_dtcs", 0)
        ddb.Table(_COMMANDS_TABLE).delete_item(Key={"commandId": cid_b})

        # Replay: only VIN_A (whose row still exists) should appear
        resp2 = _dispatch(ddb, world["iot"], body)
        assert resp2["statusCode"] == 200
        chosen_vins = {c["vin"] for c in resp2["json"]["chosen"]}
        assert chosen_vins == {_VIN_A}, (
            f"Replay must only include cars with existing rows; got {chosen_vins}. "
            "Mutant 'replay returns cars without rows' would include VIN_B."
        )

    def test_replay_returns_stored_offline_ineligible(self, world):
        """MUST 3: replay returns the first dispatch's offline/ineligible counts.

        The marker stores them at put time; replay reads them back.
        """
        ddb = world["ddb"]
        # VIN_A online, VIN_B offline
        _seed_vehicle(ddb, _VIN_A, connected=True)
        _seed_vehicle(ddb, _VIN_B, connected=False)
        # VIN_C outside the demo fleets: ineligible (review g2 c3 S1: pins the stored count)
        _seed_vehicle(ddb, _VIN_C, fleet_id=_NON_DEMO_FLEET)
        body = _dtcs_body([_VIN_A, _VIN_B, _VIN_C], [], want_a=3)

        resp1 = _dispatch(ddb, world["iot"], body)
        assert resp1["statusCode"] == 200
        first_offline = resp1["json"]["offline"]
        first_ineligible = resp1["json"]["ineligible"]
        assert first_offline["affected"] == 1  # VIN_B was offline
        assert first_ineligible == {"affected": 1, "controls": 0}  # VIN_C outside the demo fleets

        # Replay must return the stored counts (not 0/0)
        resp2 = _dispatch(ddb, world["iot"], body)
        assert resp2["statusCode"] == 200
        assert resp2["json"]["offline"] == first_offline, (
            f"Replay offline {resp2['json']['offline']} must equal first dispatch's {first_offline}"
        )
        assert resp2["json"]["ineligible"] == first_ineligible


# ---------------------------------------------------------------------------
# FC2a — MUST 5: deduplication across roles
# ---------------------------------------------------------------------------

class TestDeduplication:
    """MUST 5: candidates deduplicated across both roles before the pick; first role wins.

    FC2a mutation guard:
      duplicates not removed → test_duplicate_across_roles_deduplicated
    """

    def test_duplicate_across_roles_deduplicated(self, world):
        """MUST 5: a VIN in both affected and controls appears once; first role wins.

        Mutant: duplicates not removed → VIN_A appears twice (once as 'affected',
        once as 'control'), counter adds 2 for 1 car, and the role may be wrong.
        """
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        _seed_vehicle(ddb, _VIN_B)
        # VIN_A in both affected (first) and controls
        resp = _dispatch(ddb, world["iot"],
                         _dtcs_body([_VIN_A, _VIN_B], [_VIN_A], want_a=2, want_c=1))
        assert resp["statusCode"] == 200
        chosen = resp["json"]["chosen"]
        vins_chosen = [c["vin"] for c in chosen]

        assert vins_chosen.count(_VIN_A) == 1, (
            f"VIN_A must appear exactly once; got {vins_chosen}. "
            "Mutant 'duplicates not removed' would yield two entries for VIN_A."
        )
        vin_a_role = next(c["role"] for c in chosen if c["vin"] == _VIN_A)
        assert vin_a_role == "affected", (
            f"VIN_A must have role 'affected' (first role wins); got {vin_a_role!r}"
        )

    def test_within_role_duplicates_deduplicated(self, world):
        """MUST 5: duplicates within a single role list are also removed."""
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)
        # VIN_A ×5 in affected; should be counted/dispatched once
        body = _dtcs_body([_VIN_A] * 5, [], want_a=5, want_c=0)
        resp = _dispatch(ddb, world["iot"], body)
        assert resp["statusCode"] == 200
        vins_chosen = [c["vin"] for c in resp["json"]["chosen"]]
        assert vins_chosen.count(_VIN_A) == 1, (
            f"Within-role dedup: VIN_A appears {vins_chosen.count(_VIN_A)} times; expected 1"
        )
        assert len(world["iot"].publishes) == 1


# ---------------------------------------------------------------------------
# FC2a — MUST 6: validation before marker read
# ---------------------------------------------------------------------------

class TestValidationOrder:
    """MUST 6: the whole body is validated before the marker is read.

    FC2a mutation guard:
      marker read before validation → test_validation_before_marker_read
    """

    def test_validation_before_marker_read(self, world):
        """MUST 6: a malformed body is rejected with 400 even when a marker exists.

        Mutant: marker read before validation → the same body answers 200 (a replay)
        instead of 400 for the investigation that already has a marker.
        """
        ddb = world["ddb"]
        _seed_vehicle(ddb, _VIN_A)

        # Create a valid first dispatch (writes the marker)
        resp1 = _dispatch(ddb, world["iot"], _dtcs_body([_VIN_A], [], want_a=1))
        assert resp1["statusCode"] == 200

        # Now send a malformed body for the same investigation:
        # want.affected = 99 > _CEILING (15) → invalid; must be 400, not 200 (replay)
        bad_body = {
            "investigation_id": _INV_ID,
            "phase": "dtcs",
            "attempt": 0,
            "affected": [_VIN_A],
            "controls": [],
            "want": {"affected": 99, "controls": 0},  # 99 > 15 = _CEILING
        }
        resp2 = _dispatch(ddb, world["iot"], bad_body)
        assert resp2["statusCode"] == 400, (
            f"Malformed body must be rejected with 400 even when a marker exists; "
            f"got {resp2['statusCode']}. "
            "Mutant 'marker read before validation' returns 200 (replay)."
        )
