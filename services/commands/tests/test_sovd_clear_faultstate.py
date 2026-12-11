# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# RED TESTS — spec 2026-09-29-dtc-clear-and-injection-truth-model, Fix Group 2.1
#
# Five path-level tests that drive command_response_handler.handler() with a
# clear_dtcs response payload and assert on TABLE STATE only.
#
# This file replaces FG1.1's version, which used three fixture shapes that do
# not exist in production.  See decisions.md
# § "Fix Group 1 FAILED architect verification" and
# § "User decisions on all four open questions" (DU-1 is settled; do not
# re-open the ECU-scoped-vs-code-scoped question).
#
# ── The three corrections (FG2.1) ─────────────────────────────────────────
#
# 1. faultState.ecus is keyed by STRINGIFIED ECU NUMBER, not ECU name.
#    simulation_lambda._set_faults writes:  ecus[str(ecu_num)] = {...}
#    (simulation_lambda.py:3209; _ECU_BY_NUMBER table at :1064).
#    ECU_ENGINE → "2",  ECU_BODY → "9".
#    FG1.1's fixture used the ECU name as key ("ECU_ENGINE"), matching the
#    current handler's direct look-up.  After FG2.2 resolves names→numbers,
#    a name-keyed faultState would be  "ECU_ENGINE" in {"2": …}  → False →
#    silent no-op.  Key shape is asserted in _make_fault_state so a future
#    edit cannot accidentally reintroduce ECU-name keys.
#
# 2. Real SOVD clear responses carry NO dtcs list under any component.
#    Spec § Context D3: "clear response carries no dtcs".
#    FG1.1's event had  "ECU_ENGINE": {"status": "CLEARED", "dtcs": [...]}
#    and FG1.2 resolved codes from that synthetic list.  HANDOFF.md §5 names
#    this exact fixture as the reason D3/D4/D5 all passed green suites.
#    The corrected fixture has  "ECU_ENGINE": {"status": "CLEARED"}  only.
#    _make_clear_event asserts no component carries 'dtcs'.
#
# 3. A clear is ECU-SCOPED (DU-1, settled — do not re-litigate).
#    UDS service 0x14 (ClearDiagnosticInformation) wipes the addressed ECU's
#    entire DTC memory.  FG1.1's test (a) asserted that P0430 survives a clear
#    of ECU_ENGINE while P0420 is removed — a vehicle state that cannot exist
#    after a real 0x14.  The corrected test (a) seeds P0300 as code Z on a
#    DIFFERENT ECU (ECU_BODY / "9"), so the blast-radius guard becomes "codes
#    on other ECUs are untouched", which is both true of the transport and
#    enforceable.
#
# ── Why all five are RED against current code ─────────────────────────────
#
# _revoke_cleared_dtcs (command_response_handler.py) reads the DTC codes to
# revoke from  component.get('dtcs', []).  With no dtcs list in the corrected
# response fixture (correction 2), dtcs = [] → "if not dtcs: continue" →
# the entire revocation block is skipped.  faultState is unchanged;
# dtc-history is unchanged.  Every test fails on a missing TABLE STATE EFFECT,
# not on an import error or a missing attribute name.
#
# ── Invariant each test encodes ───────────────────────────────────────────
# (a) ECU-scoped clear: entire ECU entry removed from faultState.ecus[num]
# (b) matching dtc-history row reaches CLEARED_REMOTE with all audit fields
# (c) blast-radius guard: code Z on a DIFFERENT ECU is untouched and ACTIVE
# (d) [D4 lesson] CLEAR_FAILED component revokes nothing
# (e) PROGRESS revokes nothing; subsequent terminal SUCCEEDED clears
#
# Constraint: assert on TABLE STATE only.  Never call, patch, or assert-called
# any private helper — a mock-call assertion reintroduces the exact blind spot
# that let the Group 3 regression ship green (decisions.md §"Group 3 FAILED").

import importlib
import os
import sys
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

# ---------------------------------------------------------------------------
# Environment bootstrap — must happen before command_response_handler is
# imported because it runs module-scope boto3/DDB calls on import.
# ---------------------------------------------------------------------------

_STAGE = "test"
_REGION = "us-west-2"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
_DTC_HISTORY_TABLE = f"cms-{_STAGE}-storage-dtc-history"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ["DTC_HISTORY_TABLE"] = _DTC_HISTORY_TABLE
os.environ["VEHICLES_TABLE"] = _VEHICLES_TABLE

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_VID = "VEH-TEST-CLEAR-001"
# Actual VIN — distinct from _VID (_VID is the vehicleId / DDB partition key).
# production vehicles have vehicleId != vin (issues/2026-09-05-vehicleid-diverges-from-vin/).
# Used in FG7.1 tests to prove the cross-check uses 'vin', not 'vehicleId'.
_VIN = "WME4530001K000099"
_TS_P0420 = 1785900000001  # unique timestamps so (vehicleId, timestamp) is distinct
_TS_C0035 = 1785900000002
_TS_P0300 = 1785900000003

# Stringified ECU numbers — production faultState.ecus key shape.
# simulation_lambda._ECU_BY_NUMBER maps integer → {name, req, resp, target}
# simulation_lambda._set_faults writes: ecus[str(ecu_num)] = {...}
# (simulation_lambda.py:3209).
#
#   _ECU_BY_NUMBER[2] = {"name": "ECU_ENGINE",  "req": "0x7E1",        "resp": "0x7E9"}
#   _ECU_BY_NUMBER[9] = {"name": "ECU_BODY",    "req": "0x18DA09F1",   "resp": "0x18DAF109"}
_ECU_ENGINE_NUM  = "2"
_ECU_BODY_NUM    = "9"

# ECU names as used in SOVD response component keys (what the vehicle sends).
# The handler (FG2.2) must resolve name → number to look up faultState.ecus.
_ECU_ENGINE_NAME = "ECU_ENGINE"
_ECU_BODY_NAME   = "ECU_BODY"

# Realistic req/resp addresses from _ECU_BY_NUMBER, for faultState fixture fidelity.
_ECU_ADDRS = {
    "2": {"req": "0x7E1",      "resp": "0x7E9"},
    "9": {"req": "0x18DA09F1", "resp": "0x18DAF109"},
}

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _make_fault_state(ecu_dtcs: dict) -> dict:
    """Return a faultState map in the exact shape _set_faults writes.

    Args:
        ecu_dtcs: {ecu_num_str: [dtc_code, ...]}
                  Keys MUST be stringified ECU numbers (e.g. "2" for ECU_ENGINE,
                  "9" for ECU_BODY) exactly as simulation_lambda._set_faults
                  writes them (simulation_lambda.py:3209).  Do NOT use ECU names
                  ("ECU_ENGINE") — that was correction 1 of FG2.1.

    Key-shape assertion: the assertion below fires immediately if a caller passes
    an ECU name, preventing silent reintroduction of the defect that let FG1.1's
    fixtures certify non-production behaviour.
    """
    for ecu_num_str in ecu_dtcs:
        assert ecu_num_str.isdigit(), (
            f"faultState.ecus key must be a stringified ECU number "
            f"(e.g. '2' for ECU_ENGINE, '9' for ECU_BODY), not an ECU name; "
            f"got {ecu_num_str!r}. "
            "simulation_lambda._set_faults writes  ecus[str(ecu_num)] = {{…}}  "
            "(simulation_lambda.py:3209; _ECU_BY_NUMBER table at :1064)."
        )
    ecus = {}
    for ecu_num_str, dtcs in ecu_dtcs.items():
        addr = _ECU_ADDRS.get(ecu_num_str, {"req": "0x7E0", "resp": "0x7E8"})
        ecus[ecu_num_str] = {
            "req": addr["req"],
            "resp": addr["resp"],
            "dtcs": list(dtcs),
        }
    return {
        "ecus": ecus,
        "eventIds": ["ev-test-fg2-001"],
        "setAt": "2026-09-29T10:00:00+00:00",
        "setBy": "test-operator",
        "requestId": "deadbeef",
    }


def _seed_vehicle(vehicles_table, vehicle_id: str, ecu_dtcs: dict) -> None:
    """Seed a vehicle item with a faultState.

    ecu_dtcs: {ecu_num_str: [dtc_code, ...]} — passed through to _make_fault_state,
    which asserts the key shape.
    """
    vehicles_table.put_item(Item={
        "vehicleId": vehicle_id,
        "vin": "WME4530001K000099",
        "dataSource": "vehicle-telemetry",
        "faultState": _make_fault_state(ecu_dtcs),
    })


def _seed_history_row(dtc_history_table, vehicle_id: str, code: str,
                      ecu_id: str, ts: int) -> None:
    """Seed an ACTIVE dtc-history row on the real key schema
    (vehicleId HASH, timestamp RANGE).

    ecu_id: ECU identifier stored in the 'ecu' attribute.  The observing path
    (_write_dtc_history_rows after task 2.1) writes the response component key,
    which is the ECU name (e.g. "ECU_ENGINE").  The 'ecu' attribute is metadata
    and is not part of the key schema; it does not affect query paths.
    """
    dtc_history_table.put_item(Item={
        "vehicleId": vehicle_id,
        "timestamp": Decimal(str(ts)),
        "code": code,
        "ecu": ecu_id,
        "status": "ACTIVE",
        "activeCode": code,       # sparse GSI key — must be REMOVEd on clear
        "source": "sovd",
        "firstSeenAt": ts,
        "lastSeenAt": ts,
        "occurrenceCount": 1,
    })


def _seed_command(commands_table, command_id: str, vehicle_id: str,
                  requested_by: str = "operator@test.com",
                  vin: str = None) -> None:
    """Seed a commands table row as the API Lambda would.

    commands_lambda.py writes 'issuedBy' (not 'requestedBy') at issue time
    (commands_lambda.py:972).  The handler reads 'issuedBy' for clearedBy —
    not the vehicle's response echo (not an authoritative audit source).
    The parameter is named `requested_by` for backward compatibility; it is
    written as 'issuedBy' to match the production writer.

    FG7.1: vin is written onto the commands row by commands_lambda at issue
    time.  Defaults to vehicle_id so all existing tests keep their current
    topic/row alignment.  Pass vin=_VIN when testing the "vin differs from
    vehicleId" scenario required for mutation-2 catching.
    """
    commands_table.put_item(Item={
        "commandId": command_id,
        "vehicleId": vehicle_id,
        "vin": vin if vin is not None else vehicle_id,
        "commandType": "sovd_clear_dtcs",
        "commandName": "clear_dtcs",
        "status": "SENT",
        "issuedBy": requested_by,
        "attestation": {
            "text": "I have verified the underlying repair is complete",
            "user_email": requested_by,
            "timestamp_ms": 1785854347000,
        },
        "timestamp": 1785854347000,
    })


def _make_clear_event(command_id: str, vehicle_id: str,
                      components: dict,
                      overall_status: str = "SUCCEEDED") -> dict:
    """Build an IoT SELECT * event for a sovd_clear_dtcs terminal response.

    All payload fields are inlined into the event (the IoT rule's SELECT *
    projection puts everything at the top level; no nested 'payload' key).

    Production shape: the SOVD IoT rule at commands_stack.py:389 projects only
    topic() — NOT vehicleId.  vehicleId is intentionally absent from this event
    so the handler's read of the commands row is the only path that yields a
    vehicle_id.  Do NOT add 'vehicleId' back here — that is the defect this
    fixture was corrected to close.  vehicle_id is kept as a parameter only so
    callers can omit it or pass it for _seed_command; it is NOT injected into
    the returned event.

    Args:
        components: {ecu_name: {"status": "CLEARED"|"CLEAR_FAILED"}}
                    MUST NOT carry a 'dtcs' list under any component.
                    Correction 2 of FG2.1: a real SOVD clear response carries
                    no dtcs list.  HANDOFF.md §5 names the synthetic dtcs list
                    as the reason D3/D4/D5 all passed green suites.  Codes in
                    scope come from faultState (the vehicle's source of truth),
                    not from the response.
        overall_status: command-level status (may be SUCCEEDED even if some
                        ECUs reported CLEAR_FAILED — see test (d)).
    """
    for ecu_name, comp in components.items():
        assert "dtcs" not in comp, (
            f"Component {ecu_name!r} carries a 'dtcs' list. Real SOVD clear "
            "responses carry NO dtcs list under any component (spec §D3; "
            "HANDOFF.md §5 names this synthetic list as the reason D3/D4/D5 "
            "all passed green suites). Remove 'dtcs' from the component — "
            "codes in scope come from faultState, not the response."
        )
    # vehicle_id NOT included — production SOVD IoT rule never projects vehicleId.
    # See field-provenance block in command_response_handler._handle_sovd_response.
    return {
        "topic": (
            f"cms/commands/things/{vehicle_id}"
            f"/executions/{command_id}/sovd/response"
        ),
        "commandId": command_id,
        "correlationId": command_id,
        "commandType": "sovd_clear_dtcs",
        "status": overall_status,
        "components": components,
    }


def _make_progress_event(command_id: str, vehicle_id: str,
                         ecu_name: str = "ECU_ENGINE",
                         ecu_index: int = 0, ecu_total: int = 1) -> dict:
    """Build an IoT SELECT * event for a PROGRESS message.

    Production shape: vehicleId is intentionally absent — the SOVD IoT rule
    projects only topic(), not vehicleId.  vehicle_id is kept as a parameter
    only for callers that also need to seed the commands row.
    """
    # vehicle_id NOT included — see _make_clear_event docstring.
    return {
        "topic": (
            f"cms/commands/things/{vehicle_id}"
            f"/executions/{command_id}/sovd/response"
        ),
        "commandId": command_id,
        "correlationId": command_id,
        "commandType": "sovd_clear_dtcs",
        "status": "PROGRESS",
        "progress": {
            "ecu_name": ecu_name,
            "ecu_index": ecu_index,
            "ecu_total": ecu_total,
        },
    }


def _get_history_rows(dtc_history_table, vehicle_id: str, code: str) -> list:
    """Scan dtc-history for rows matching (vehicleId, code)."""
    return dtc_history_table.scan(
        FilterExpression=(
            boto3.dynamodb.conditions.Attr("vehicleId").eq(vehicle_id)
            & boto3.dynamodb.conditions.Attr("code").eq(code)
        )
    )["Items"]


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def ctx():
    """Three-table moto context; loads command_response_handler inside the mock.

    Tables created:
      - vehicles    (vehicleId HASH)
      - dtc-history (vehicleId HASH, timestamp RANGE) + active-code-index GSI
      - commands    (commandId HASH)

    The handler is reloaded inside the mock_aws() context so its module-level
    ddb.Table(...) calls bind to the mock backend.

    Schema assertion: the dtc-history RANGE key is 'timestamp' (Number).
    A 'dtcCode' RANGE key would silently match broken writes that omit
    'timestamp' — exactly the mechanism that hid D5 across 946 rows.
    """
    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        ddb = boto3.resource("dynamodb", region_name=_REGION)

        # vehicles table — HASH only
        client.create_table(
            TableName=_VEHICLES_TABLE,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # dtc-history — real schema with active-code-index GSI
        client.create_table(
            TableName=_DTC_HISTORY_TABLE,
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "timestamp",  "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId",  "AttributeType": "S"},
                {"AttributeName": "timestamp",  "AttributeType": "N"},
                {"AttributeName": "activeCode", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "active-code-index",
                "KeySchema": [
                    {"AttributeName": "vehicleId",  "KeyType": "HASH"},
                    {"AttributeName": "activeCode", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )

        # Schema assertion — wrong RANGE key would let broken writes pass silently
        desc = client.describe_table(TableName=_DTC_HISTORY_TABLE)["Table"]
        key_map = {k["AttributeName"]: k["KeyType"] for k in desc["KeySchema"]}
        assert key_map.get("vehicleId") == "HASH", (
            f"dtc-history HASH key must be 'vehicleId'; got {key_map}"
        )
        assert key_map.get("timestamp") == "RANGE", (
            f"dtc-history RANGE key must be 'timestamp'; got {key_map}. "
            "A dtcCode RANGE key matches the broken write path — that is how D5 "
            "survived 946 rows without any ECU."
        )

        # commands table
        client.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "commandId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # Reload handler inside mock so module-level Table() calls bind here.
        sys.modules.pop("command_response_handler", None)
        import command_response_handler as mod
        importlib.reload(mod)

        yield {
            "mod": mod,
            "vehicles":    ddb.Table(_VEHICLES_TABLE),
            "dtc_history": ddb.Table(_DTC_HISTORY_TABLE),
            "commands":    ddb.Table(_COMMANDS_TABLE),
        }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_clear_removes_entire_ecu_from_fault_state(ctx):
    """(a) ECU-scoped clear: entire ECU entry removed from faultState.ecus[num].

    DU-1 (settled, do not re-litigate): UDS 0x14 wipes the addressed ECU's
    entire DTC memory.  After a SUCCEEDED clear of ECU_ENGINE, ALL codes under
    faultState.ecus["2"] are revoked and the "2" entry is removed entirely.
    Code Z (P0300) on ECU_BODY ("9") — a different ECU — must be untouched.

    This replaces FG1.1's test which asserted P0430 survives on the SAME ECU
    as P0420.  That pinned a vehicle state that cannot exist after a real 0x14
    and would have kept faultState asserting P0430 for a fault the ECU no
    longer reports (re-opening the divergence this spec closes, from the
    opposite side — decisions.md § "Fix Group 1 FAILED").

    Scenario: ECU_ENGINE ("2") = [P0420]; ECU_BODY ("9") = [P0300] (Z).
    Clear targets ECU_ENGINE only.

    FAILS because: the handler reads codes from component.get('dtcs', []).
    The corrected fixture carries no 'dtcs' list → dtcs = [] →
    "if not dtcs: continue" → revocation skipped → ecus["2"] still present →
    assertion fails on a missing TABLE STATE EFFECT.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    # Correction 1: faultState keyed by ECU number string, not ECU name.
    # Correction 3: Z (P0300) is on a different ECU (ECU_BODY / "9"),
    #               because a 0x14 wipes all codes on the addressed ECU.
    _seed_vehicle(vehicles, _VID, {
        _ECU_ENGINE_NUM: ["P0420"],   # "2": the ECU being cleared
        _ECU_BODY_NUM:   ["P0300"],   # "9": Z — must survive on a different ECU
    })
    _seed_command(commands, "cmd-clear-a", _VID)

    # Correction 2: no 'dtcs' list in the component.
    event = _make_clear_event(
        "cmd-clear-a", _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )
    mod.handler(event, None)

    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]

    # faultState must still exist — ECU_BODY's P0300 was not cleared.
    fault_state = item.get("faultState")
    assert fault_state is not None, (
        "faultState must remain on the vehicle item because ECU_BODY's P0300 "
        "(code Z on a different ECU) was not cleared"
    )

    ecus = fault_state.get("ecus", {})

    # ECU_ENGINE's entire entry must be absent.
    # ECU-scoped clear (UDS 0x14): all codes on the ECU are revoked and the
    # ECU key is removed from faultState.ecus.
    assert _ECU_ENGINE_NUM not in ecus, (
        f"faultState.ecus must not contain key {_ECU_ENGINE_NUM!r} (ECU_ENGINE) "
        f"after an ECU-scoped clear — UDS 0x14 wipes the entire ECU's DTC memory. "
        f"Got ecus keys: {sorted(ecus.keys())!r}. "
        "FAILING on a missing TABLE STATE EFFECT: the handler skips revocation "
        "when component.get('dtcs', []) is empty."
    )

    # Z (P0300 on ECU_BODY / "9") must be untouched.
    body_dtcs = ecus.get(_ECU_BODY_NUM, {}).get("dtcs", [])
    assert "P0300" in body_dtcs, (
        f"P0300 (code Z on ECU_BODY / key {_ECU_BODY_NUM!r}) must remain in "
        f"faultState — the clear targeted ECU_ENGINE only; "
        f"got body_dtcs={body_dtcs!r}"
    )


def test_clear_succeeded_marks_history_row_cleared_remote(ctx):
    """(b) SUCCEEDED component: dtc-history row reaches CLEARED_REMOTE.

    After handler() processes a terminal clear_dtcs SUCCEEDED response for
    ECU_ENGINE, the matching ACTIVE dtc-history row for P0420 must have:
      - status == 'CLEARED_REMOTE'
      - clearedAt set (the handler's current timestamp)
      - clearedBy set (from the commands table row's issuedBy field — not
        from the vehicle's response payload, per FG1.2/FG4.1 spec)
      - clearedAttestation set (from the commands table row)
      - activeCode absent (REMOVEd so the row leaves the sparse GSI)

    Mutation 1 catch: reverting to requestedBy in the handler yields
    clearedBy='' because no production component writes requestedBy.
    The fixture writes issuedBy to match commands_lambda.py:972.
    """
    dtc_history = ctx["dtc_history"]
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_command(commands, "cmd-clear-b", _VID)

    # Correction 2: no 'dtcs' list in the component.
    event = _make_clear_event(
        "cmd-clear-b", _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )
    mod.handler(event, None)

    rows = _get_history_rows(dtc_history, _VID, "P0420")
    assert len(rows) == 1, (
        f"Expected exactly 1 P0420 dtc-history row; got {len(rows)}"
    )
    row = rows[0]

    assert row.get("status") == "CLEARED_REMOTE", (
        f"dtc-history row must reach status='CLEARED_REMOTE' after a SUCCEEDED "
        f"clear; got {row.get('status')!r}. "
        "FAILING on a missing TABLE STATE EFFECT: the handler skips revocation "
        "when component.get('dtcs', []) is empty."
    )
    assert "clearedAt" in row, (
        "dtc-history row must carry 'clearedAt' after a SUCCEEDED clear"
    )
    assert "clearedBy" in row, (
        "dtc-history row must carry 'clearedBy' (read from commands row's "
        "issuedBy — not from the vehicle echo, per review Cycle 2 Critical)"
    )
    assert "clearedAttestation" in row, (
        "dtc-history row must carry 'clearedAttestation' (read from commands row)"
    )
    # Value assertions — presence alone cannot catch mutation 3 (attestation from
    # response/empty dict instead of commands row), because an empty {} also passes
    # a presence check.  Assert the actual value from the seeded commands row.
    assert row.get("clearedBy") == "operator@test.com", (
        f"clearedBy must be the issuedBy from the commands row ('operator@test.com'), "
        f"not an empty string or a response-echo; got {row.get('clearedBy')!r}. "
        f"Mutation 1 catch: reverting to requestedBy would yield '' (no production "
        f"writer for requestedBy) and fail this assertion."
    )
    expected_attestation_text = "I have verified the underlying repair is complete"
    actual_text = row.get("clearedAttestation", {}).get("text")
    assert actual_text == expected_attestation_text, (
        f"clearedAttestation must match the commands row attestation (text: "
        f"{expected_attestation_text!r}); got text={actual_text!r}. "
        "If this field is an empty dict, the attestation was read from the response "
        "(which carries none) rather than the commands row — mutation 3 caught."
    )
    assert "activeCode" not in row, (
        "dtc-history row must have 'activeCode' REMOVEd so the row leaves the "
        f"sparse active-code-index GSI; got row keys: {sorted(row.keys())!r}"
    )


def test_clear_leaves_unrelated_code_z_active(ctx):
    """(c) Blast-radius guard: clearing X (ECU_ENGINE) leaves code Z on a
    different ECU (ECU_BODY) completely untouched.

    X = P0420 on ECU_ENGINE ("2") — being cleared.
    Z = C0035 on ECU_BODY   ("9") — must survive untouched.

    After handler() processes a clear for ECU_ENGINE only:
      - ECU_ENGINE entry ("2") must be absent from faultState.ecus
      - ECU_BODY entry  ("9") must still carry C0035
      - C0035's dtc-history row must remain ACTIVE with no CLEARED_REMOTE fields

    This replaces FG1.1's same-ECU blast-radius test, which pinned a state
    (P0430 surviving on ECU_ENGINE while P0420 was removed) that cannot exist
    after a real UDS 0x14.  See DU-1 in decisions.md.

    FAILS because: the handler reads codes from component.get('dtcs', []).
    The corrected fixture carries no 'dtcs' list → dtcs = [] →
    "if not dtcs: continue" → ECU_ENGINE revocation skipped →
    ecus["2"] still present with P0420 → assertion fails on a missing
    TABLE STATE EFFECT.  The Z assertions document the blast-radius contract
    for when FG2.2 ships.
    """
    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    # X on ECU_ENGINE ("2"), Z on ECU_BODY ("9") — different ECUs.
    _seed_vehicle(vehicles, _VID, {
        _ECU_ENGINE_NUM: ["P0420"],   # X — being cleared
        _ECU_BODY_NUM:   ["C0035"],   # Z — must survive on different ECU
    })
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_history_row(dtc_history, _VID, "C0035", _ECU_BODY_NAME,   _TS_C0035)
    _seed_command(commands, "cmd-clear-c", _VID)

    # Clear only ECU_ENGINE (X); ECU_BODY is not in the request.
    # Correction 2: no 'dtcs' list in the component.
    event = _make_clear_event(
        "cmd-clear-c", _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )
    mod.handler(event, None)

    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    ecus = item.get("faultState", {}).get("ecus", {})

    # X (ECU_ENGINE / "2") must be GONE — this is the missing effect that
    # makes the test RED.
    assert _ECU_ENGINE_NUM not in ecus, (
        f"faultState.ecus must not contain key {_ECU_ENGINE_NUM!r} (ECU_ENGINE) "
        f"after a SUCCEEDED clear of ECU_ENGINE; "
        f"got ecus keys: {sorted(ecus.keys())!r}. "
        "FAILING on a missing TABLE STATE EFFECT."
    )

    # Z (C0035 / ECU_BODY / "9") must be UNTOUCHED in faultState.
    body_dtcs = ecus.get(_ECU_BODY_NUM, {}).get("dtcs", [])
    assert "C0035" in body_dtcs, (
        f"C0035 (code Z on ECU_BODY / key {_ECU_BODY_NUM!r}) must remain in "
        f"faultState — the clear was scoped to ECU_ENGINE only; "
        f"got body_dtcs={body_dtcs!r}"
    )

    # Z's dtc-history row must still be ACTIVE.
    z_rows = _get_history_rows(dtc_history, _VID, "C0035")
    assert len(z_rows) == 1, "Expected exactly 1 C0035 dtc-history row"
    assert z_rows[0]["status"] == "ACTIVE", (
        f"C0035 (code Z on ECU_BODY, named explicitly) must remain ACTIVE — "
        f"the clear was scoped to ECU_ENGINE; got status={z_rows[0]['status']!r}"
    )


def test_clear_failed_component_revokes_nothing(ctx):
    """(d) [D4 / commit 1aa5d8a1] CLEAR_FAILED component revokes nothing.

    A command whose vehicle-level status is SUCCEEDED can still have individual
    ECUs that report CLEAR_FAILED.  Those ECUs must NOT be revoked — the
    revocation must gate on per-component status, not command-level status.

    Scenario: two ECUs in the same terminal response.
      ECU_ENGINE ("2"): CLEAR_FAILED for P0420 → must NOT be revoked
      ECU_BODY   ("9"): CLEARED     for C0035 → must be revoked

    Assertions (why each makes the test RED or enforces D4):
      C0035 → CLEARED_REMOTE          ← FAILS (missing effect) → RED
      ECU_BODY entry gone from ecus   ← FAILS (missing effect) → RED
      P0420 still ACTIVE              ← passes; will guard an FG2.2 that
      ECU_ENGINE entry still in ecus  ←   ignores per-ECU status

    The test is RED because the positive CLEARED effects are missing.
    It will catch an FG2.2 implementation that revokes P0420 too — making
    the P0420 assertion fail and surfacing the per-ECU-status bug.
    """
    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    _seed_vehicle(vehicles, _VID, {
        _ECU_ENGINE_NUM: ["P0420"],   # CLEAR_FAILED — must NOT be revoked
        _ECU_BODY_NUM:   ["C0035"],   # CLEARED      — must be revoked
    })
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_history_row(dtc_history, _VID, "C0035", _ECU_BODY_NAME,   _TS_C0035)
    _seed_command(commands, "cmd-clear-d", _VID)

    # Correction 2: no 'dtcs' list in either component.
    event = _make_clear_event(
        "cmd-clear-d", _VID,
        components={
            _ECU_ENGINE_NAME: {"status": "CLEAR_FAILED"},
            _ECU_BODY_NAME:   {"status": "CLEARED"},
        },
        overall_status="SUCCEEDED",  # command-level SUCCEEDED; per-ECU statuses differ
    )
    mod.handler(event, None)

    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    ecus = item.get("faultState", {}).get("ecus", {})

    # --- ECU_BODY (CLEARED): positive effects must have happened ---
    c0035_rows = _get_history_rows(dtc_history, _VID, "C0035")
    assert len(c0035_rows) == 1, "Expected exactly 1 C0035 dtc-history row"
    assert c0035_rows[0].get("status") == "CLEARED_REMOTE", (
        f"C0035 (ECU_BODY / {_ECU_BODY_NUM!r}: CLEARED) must reach CLEARED_REMOTE; "
        f"got {c0035_rows[0].get('status')!r}. "
        "A CLEARED component must be revoked regardless of other ECUs' outcomes. "
        "FAILING on a missing TABLE STATE EFFECT: handler skips revocation when "
        "component.get('dtcs', []) is empty."
    )
    assert _ECU_BODY_NUM not in ecus, (
        f"faultState.ecus must not contain key {_ECU_BODY_NUM!r} (ECU_BODY) — "
        f"component was CLEARED; got ecus keys: {sorted(ecus.keys())!r}"
    )

    # --- ECU_ENGINE (CLEAR_FAILED): must NOT be revoked [D4] ---
    p0420_rows = _get_history_rows(dtc_history, _VID, "P0420")
    assert len(p0420_rows) == 1, "Expected exactly 1 P0420 dtc-history row"
    assert p0420_rows[0].get("status") == "ACTIVE", (
        f"P0420 (ECU_ENGINE / {_ECU_ENGINE_NUM!r}: CLEAR_FAILED) must remain "
        f"ACTIVE — a CLEAR_FAILED ECU must revoke nothing; "
        f"got {p0420_rows[0].get('status')!r}"
    )
    engine_dtcs = ecus.get(_ECU_ENGINE_NUM, {}).get("dtcs", [])
    assert "P0420" in engine_dtcs, (
        f"P0420 must remain in faultState.ecus[{_ECU_ENGINE_NUM!r}] (ECU_ENGINE "
        f"reported CLEAR_FAILED); got engine_dtcs={engine_dtcs!r}"
    )


def test_progress_message_revokes_nothing(ctx):
    """(e) PROGRESS revokes nothing; subsequent terminal SUCCEEDED DOES clear.

    Phase 1 — PROGRESS message:
      - faultState unchanged: P0420 still in ecus["2"] (ECU_ENGINE)
      - dtc-history row still ACTIVE
      (Both trivially pass; they document that PROGRESS specifically does not
      trigger the clear, even after FG2.2 adds clear logic.)

    Phase 2 — terminal SUCCEEDED message:
      - faultState.ecus["2"] (ECU_ENGINE) entry must be absent (ECU-scoped)
      - dtc-history row must reach CLEARED_REMOTE

    FAILS because: Phase 2 effects are missing.  The handler reads codes from
    component.get('dtcs', []).  No 'dtcs' in the corrected fixture →
    dtcs = [] → "if not dtcs: continue" → revocation skipped →
    "P0420 still in ecus['2']" (or entry still present) and
    "status == CLEARED_REMOTE" are both FALSE → failure on missing TABLE
    STATE EFFECTS.
    """
    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_command(commands, "cmd-clear-e", _VID)

    # ---- Phase 1: PROGRESS ----
    progress_event = _make_progress_event(
        "cmd-clear-e", _VID, ecu_name=_ECU_ENGINE_NAME, ecu_index=0, ecu_total=1
    )
    mod.handler(progress_event, None)

    # PROGRESS must not have touched faultState or the dtc-history row.
    item_after_progress = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    assert "faultState" in item_after_progress, (
        "faultState must remain after a PROGRESS message — PROGRESS revokes nothing"
    )
    engine_dtcs_progress = (
        item_after_progress["faultState"]
        .get("ecus", {})
        .get(_ECU_ENGINE_NUM, {})
        .get("dtcs", [])
    )
    assert "P0420" in engine_dtcs_progress, (
        "P0420 must remain in faultState after PROGRESS — PROGRESS revokes nothing"
    )
    rows_after_progress = _get_history_rows(dtc_history, _VID, "P0420")
    assert len(rows_after_progress) == 1, (
        "dtc-history row must still exist after PROGRESS"
    )
    assert rows_after_progress[0].get("status") == "ACTIVE", (
        "dtc-history row must remain ACTIVE after PROGRESS — PROGRESS revokes nothing"
    )

    # ---- Phase 2: terminal SUCCEEDED ----
    # Correction 2: no 'dtcs' list in the component.
    succeeded_event = _make_clear_event(
        "cmd-clear-e", _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
        overall_status="SUCCEEDED",
    )
    mod.handler(succeeded_event, None)

    # After terminal SUCCEEDED, ECU_ENGINE entry must be absent from faultState.
    item_after_succeeded = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    # faultState may be absent entirely (only ECU_ENGINE existed, now cleared),
    # or if present, must not have the "2" entry.
    fault_state_after = item_after_succeeded.get("faultState")
    ecus_after = (fault_state_after or {}).get("ecus", {})
    assert _ECU_ENGINE_NUM not in ecus_after, (
        f"faultState.ecus must not contain key {_ECU_ENGINE_NUM!r} (ECU_ENGINE) "
        f"after terminal SUCCEEDED clear; got ecus keys: {sorted(ecus_after.keys())!r}. "
        "PROGRESS correctly revoked nothing (Phase 1 passed); "
        "the missing effect is the SUCCEEDED terminal response not clearing."
    )

    rows_after_succeeded = _get_history_rows(dtc_history, _VID, "P0420")
    assert len(rows_after_succeeded) == 1, (
        "dtc-history row must still exist after SUCCEEDED"
    )
    assert rows_after_succeeded[0].get("status") == "CLEARED_REMOTE", (
        f"dtc-history row must reach CLEARED_REMOTE after terminal SUCCEEDED clear; "
        f"got {rows_after_succeeded[0].get('status')!r}. "
        "PROGRESS revokes nothing (Phase 1 passed); only SUCCEEDED should trigger "
        "the clear — and it currently does not."
    )



# ---------------------------------------------------------------------------
# Test: Critical 2a — CLEARED ECU absent from faultState must surface clearError
# ---------------------------------------------------------------------------

def test_clear_ecu_absent_from_fault_state_surfaces_clearerror(ctx):
    """Critical 2a: a component reporting CLEARED whose ECU key is absent from
    faultState must surface clearError — not silently no-op.

    Mutation 2 verification: reverting the if-not-ecu_entry block to
    logger.info(...); continue (without calling _surface_clear_error) would
    leave clearError absent from the command row and fail this assertion.

    Setup: vehicle has faultState with ECU_BODY ("9") only, but the clear
    event addresses ECU_ENGINE ("ECU_ENGINE" → "2").  The ECU resolution
    succeeds (ECU_ENGINE IS in _ECU_NAME_TO_NUM_STR), but there is no "2"
    entry in faultState.ecus.  This is the disagreement case: the vehicle
    reports CLEARED for an ECU the platform's faultState knows nothing about.
    """
    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    cmd_id = "cmd-ecu-absent-001"

    # Seed a vehicle with faultState containing ECU_BODY ("9") only.
    _seed_vehicle(vehicles, _VID, {_ECU_BODY_NUM: ["C0035"]})
    _seed_history_row(dtc_history, _VID, "C0035", _ECU_BODY_NAME, _TS_C0035)
    _seed_command(commands, cmd_id, _VID)

    # Clear event addresses ECU_ENGINE — absent from this vehicle's faultState.
    event = _make_clear_event(
        cmd_id, _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )
    mod.handler(event, None)

    # Must surface clearError (not silently no-op).
    cmd_row = commands.get_item(Key={"commandId": cmd_id}).get("Item", {})
    assert "clearError" in cmd_row, (
        "A CLEARED ECU absent from faultState must surface clearError on the command "
        "row — a silent no-op lets the operator believe the clear succeeded when "
        "faultState still disagrees with the vehicle. "
        "Mutation test: reverting to logger.info + continue would leave clearError "
        "absent and fail this assertion."
    )
    assert _ECU_ENGINE_NAME in cmd_row["clearError"] or "CLEARED" in cmd_row["clearError"], (
        f"clearError must name the offending ECU or state; got {cmd_row['clearError']!r}"
    )

    # C0035 on ECU_BODY must be completely untouched (blast-radius guard).
    veh_item = vehicles.get_item(Key={"vehicleId": _VID}).get("Item", {})
    ecus = (veh_item.get("faultState") or {}).get("ecus", {})
    assert _ECU_BODY_NUM in ecus, (
        f"ECU_BODY ('{_ECU_BODY_NUM}') faultState entry must survive the failed clear "
        f"of ECU_ENGINE; got ecus keys: {sorted(ecus.keys())!r}"
    )
    assert "C0035" in ecus[_ECU_BODY_NUM].get("dtcs", []), (
        "C0035 on ECU_BODY must remain in faultState.ecus"
    )
    c0035_rows = _get_history_rows(dtc_history, _VID, "C0035")
    assert len(c0035_rows) == 1 and c0035_rows[0]["status"] == "ACTIVE", (
        "C0035 dtc-history row must remain ACTIVE — the absent-ECU case must not "
        "touch other ECUs or their history rows."
    )



# ── FG4.1 — new tests for mutations 2, 3, 4 ──────────────────────────────


def test_vehicle_id_from_commands_row_not_event(ctx):
    """FG4.1 mutation 2: vehicle_id comes from the commands row, never the event.

    Mutation: event.get('vehicleId') or cmd_item.get('vehicleId', '') for
    vehicle_id.  A fallback would let a vehicle that injects vehicleId into its
    response payload write dtc-history rows into a different vehicle's partition.

    Setup: commands row carries REAL_VID; the clear event injects a WRONG_VID
    that differs.  After the handler, the dtc-history row must land on REAL_VID.

    Mutation 2 catch: with the fallback, the clear would resolve codes from
    faultState on REAL_VID but then attempt to look up dtc-history rows keyed by
    WRONG_VID, producing a no-op (WRONG_VID has no history).  The assertion that
    REAL_VID's row reached CLEARED_REMOTE would then fail.
    """
    REAL_VID = "VEH-REAL-001"
    WRONG_VID = "VEH-WRONG-999"

    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    _seed_vehicle(vehicles, REAL_VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_history_row(dtc_history, REAL_VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_command(commands, "cmd-vid-001", REAL_VID)

    # Build event with WRONG vehicleId — should be ignored by the handler.
    event = _make_clear_event(
        "cmd-vid-001", REAL_VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )
    # Inject a wrong vehicleId directly onto the event dict.
    event["vehicleId"] = WRONG_VID

    mod.handler(event, None)

    # dtc-history row on REAL_VID must reach CLEARED_REMOTE.
    real_rows = _get_history_rows(dtc_history, REAL_VID, "P0420")
    assert len(real_rows) == 1, (
        f"dtc-history row must exist on REAL_VID ({REAL_VID!r})"
    )
    assert real_rows[0]["status"] == "CLEARED_REMOTE", (
        f"dtc-history row on REAL_VID must reach CLEARED_REMOTE; "
        f"got {real_rows[0].get('status')!r}. "
        "Mutation 2 catch: if event vehicleId were used (fallback), the GSI query "
        "would look up WRONG_VID and find no row → CLEARED_REMOTE never written."
    )

    # No dtc-history rows must exist on WRONG_VID.
    wrong_rows = _get_history_rows(dtc_history, WRONG_VID, "P0420")
    assert len(wrong_rows) == 0, (
        f"No dtc-history rows must land on WRONG_VID ({WRONG_VID!r}). "
        "Mutation 2 catch: a vehicleId fallback would write rows into the wrong "
        "partition, violating the spec's 'vehicle echo is not authoritative' rule."
    )


def test_clear_error_written_before_terminal_status(ctx):
    """FG5.1: clearError and terminal status are committed in the same atomic update_item.

    FG4.1 (Cycle 2) asked that clearError be observable no later than the terminal
    status so that a poller that wakes on status=SUCCEEDED always sees clearError.
    FG4.1 answered this by moving the DTC block before the terminal write — two
    separate update_item calls — which created Critical 2 (DTC side effects escaped
    the idempotency guard).

    FG5.1 fixes it atomically: clearError, revokedEcus, response, and status are
    folded into ONE update_item inside the guard.  A single call is strictly better
    than ordered-calls: there is no inter-call window at all.

    Carve-out from the "assert on TABLE STATE only" rule: ordering cannot be
    observed from final table state (the row looks the same regardless of whether
    clearError landed in the same call as status or a separate one).  Recording
    update_item calls is the only observable for this property — see Cycle 3
    Suggestion note in review.md.

    Mutation 3 catch: if clearError is moved to a SEPARATE write issued AFTER the
    terminal update_item, this test fails because no single update_item call would
    contain both 'clearError' in its UpdateExpression AND ':s' == 'SUCCEEDED' in
    its ExpressionAttributeValues.
    """
    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    cmd_id = "cmd-order-001"

    # absent-ECU scenario: triggers clearError on the absent-ECU branch.
    _seed_vehicle(vehicles, _VID, {_ECU_BODY_NUM: ["C0035"]})
    _seed_history_row(dtc_history, _VID, "C0035", _ECU_BODY_NAME, _TS_C0035)
    _seed_command(commands, cmd_id, _VID)

    # Record update_item calls in order by patching the handler module's COMMANDS_TABLE.
    update_calls: list = []
    original_update_item = mod.COMMANDS_TABLE.update_item

    def recording_update_item(**kwargs):
        update_calls.append(kwargs)
        return original_update_item(**kwargs)

    mod.COMMANDS_TABLE.update_item = recording_update_item
    try:
        event = _make_clear_event(
            cmd_id, _VID,
            components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
        )
        mod.handler(event, None)
    finally:
        mod.COMMANDS_TABLE.update_item = original_update_item

    # Find the ONE atomic call that must contain both clearError and the terminal status.
    atomic_idx = next(
        (i for i, c in enumerate(update_calls)
         if "clearError" in c.get("UpdateExpression", "")
         and c.get("ExpressionAttributeValues", {}).get(":s") == "SUCCEEDED"),
        None,
    )

    assert atomic_idx is not None, (
        "No single update_item call contained both 'clearError' in UpdateExpression "
        "and ':s' == 'SUCCEEDED' in ExpressionAttributeValues.  FG5.1 requires "
        "clearError and the terminal status to be committed in ONE atomic write so "
        "that no reader can observe SUCCEEDED without also seeing clearError.\n"
        f"update_calls recorded: {len(update_calls)} call(s).\n"
        "Mutation 3 catch: separating clearError into its own update_item (before or "
        "after the terminal write) means no single call satisfies both predicates — "
        "this assertion then fails."
    )


def test_redelivered_successful_clear_writes_no_clearerror(ctx):
    """FG4.1 mutation 4: a duplicate QoS-1 delivery of a succeeded clear does
    not write clearError on the second invocation (multi-ECU vehicle).

    After the first delivery, faultState.ecus["2"] is removed.  Without the
    revokedEcus guard, the second delivery finds that key absent and surfaces a
    clearError — reporting "Fault not revoked" on a clear that worked.

    Single-ECU vehicles are incidentally safe (faultState is fully removed, so
    the handler returns early on "no faultState").  Multi-ECU vehicles keep
    faultState for the surviving ECU, so the absent-ECU branch fires on the
    cleared ECU's key.  The fixture seeds ECU_ENGINE + ECU_BODY to cover this.

    Mutation 4 catch: if the already-revoked check is removed (treating
    already-revoked the same as never-in-faultState), the second invocation
    would surface clearError and the second assertion below would fail.
    """
    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    cmd_id = "cmd-redeliver-001"

    # Multi-ECU vehicle: ECU_ENGINE (cleared) + ECU_BODY (survives).
    _seed_vehicle(vehicles, _VID, {
        _ECU_ENGINE_NUM: ["P0420"],
        _ECU_BODY_NUM: ["C0035"],
    })
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_history_row(dtc_history, _VID, "C0035", _ECU_BODY_NAME, _TS_C0035)
    _seed_command(commands, cmd_id, _VID)

    event = _make_clear_event(
        cmd_id, _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )

    # First delivery — clear succeeds.
    mod.handler(event, None)

    cmd_row = commands.get_item(Key={"commandId": cmd_id}).get("Item", {})
    assert "clearError" not in cmd_row, (
        "First delivery: no clearError expected on a successful ECU_ENGINE clear. "
        f"Got clearError={cmd_row.get('clearError')!r}"
    )
    # Confirm ECU_ENGINE is removed from faultState (clear worked).
    veh_item = vehicles.get_item(Key={"vehicleId": _VID}).get("Item", {})
    ecus = (veh_item.get("faultState") or {}).get("ecus", {})
    assert _ECU_ENGINE_NUM not in ecus, (
        f"ECU_ENGINE ('{_ECU_ENGINE_NUM}') must be absent from faultState after clear"
    )

    # Second delivery (duplicate QoS-1) — must NOT write clearError.
    mod.handler(event, None)

    cmd_row = commands.get_item(Key={"commandId": cmd_id}).get("Item", {})
    assert "clearError" not in cmd_row, (
        "Second delivery (redelivery): clearError must NOT be written on a clear that "
        "already succeeded.  ECU_ENGINE was revoked by the first delivery — a second "
        "pass finding ecus['2'] absent is a completed revoke, not a source disagreement. "
        "Mutation 4 catch: removing the already-revoked check would surface clearError "
        "here and fail this assertion."
    )



# ---------------------------------------------------------------------------
# FG5.1 mutations 2, 3, 4 — Atomic write and guard enforcement
# ---------------------------------------------------------------------------

def test_stale_failed_does_not_revoke_or_change_faultstate(ctx):
    """FG5.1 mutations 2 and 4: DTC side effects only run when the idempotency guard passes.

    Scenario: SUCCEEDED arrives first and revokes ECU_ENGINE.  A stale FAILED
    then arrives for the same commandId.  The guard rejects the FAILED (SUCCEEDED
    already committed) — _apply_revocations must NOT run for the rejected delivery.

    Two-ECU vehicle (ECU_ENGINE + ECU_BODY): after SUCCEEDED, ECU_ENGINE's faultState
    entry is removed.  The stale FAILED carries ECU_BODY as CLEARED; if the DTC block
    runs outside the guard it would revoke ECU_BODY — this test catches that.

    Mutation 2 catch: move _apply_revocations to BEFORE the guard.  The stale FAILED
    then finds ECU_BODY in faultState and removes it.  The assertion below (ECU_BODY
    still in faultState after the FAILED delivery) fails.

    Mutation 4 catch: same scenario — direct test that a guard-rejected message
    leaves faultState unchanged.
    """
    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    cmd_id = "cmd-stale-failed-001"

    # Two-ECU vehicle: ECU_ENGINE will be CLEARED by SUCCEEDED, ECU_BODY survives.
    _seed_vehicle(vehicles, _VID, {
        _ECU_ENGINE_NUM: ["P0420"],
        _ECU_BODY_NUM: ["C0035"],
    })
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_history_row(dtc_history, _VID, "C0035", _ECU_BODY_NAME, _TS_C0035)
    _seed_command(commands, cmd_id, _VID)

    # Delivery 1: SUCCEEDED — ECU_ENGINE reports CLEARED.
    succeeded_event = _make_clear_event(
        cmd_id, _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
        overall_status="SUCCEEDED",
    )
    mod.handler(succeeded_event, None)

    # Verify SUCCEEDED was recorded and ECU_ENGINE was revoked.
    cmd_row = commands.get_item(Key={"commandId": cmd_id}).get("Item", {})
    assert cmd_row.get("status") == "SUCCEEDED", (
        f"Status must be SUCCEEDED after first delivery; got {cmd_row.get('status')!r}"
    )
    veh_after_succeeded = vehicles.get_item(Key={"vehicleId": _VID}).get("Item", {})
    ecus_after_succeeded = (veh_after_succeeded.get("faultState") or {}).get("ecus", {})
    assert _ECU_ENGINE_NUM not in ecus_after_succeeded, (
        "ECU_ENGINE must be absent from faultState after SUCCEEDED"
    )
    assert _ECU_BODY_NUM in ecus_after_succeeded, (
        "ECU_BODY must still be in faultState after SUCCEEDED (not touched)"
    )

    # Delivery 2: stale FAILED — ECU_BODY reports CLEARED.
    # The guard must reject this (SUCCEEDED already committed) and _apply_revocations
    # must NOT run — ECU_BODY must remain in faultState.
    stale_failed_event = _make_clear_event(
        cmd_id, _VID,
        components={_ECU_BODY_NAME: {"status": "CLEARED"}},
        overall_status="FAILED",
    )
    mod.handler(stale_failed_event, None)

    # Status must still be SUCCEEDED — the guard blocked the FAILED write.
    cmd_row_after_failed = commands.get_item(Key={"commandId": cmd_id}).get("Item", {})
    assert cmd_row_after_failed.get("status") == "SUCCEEDED", (
        f"Status must remain SUCCEEDED after stale FAILED; "
        f"got {cmd_row_after_failed.get('status')!r}.  "
        "The guard must prevent any non-SUCCEEDED terminal from overwriting SUCCEEDED."
    )

    # ECU_BODY must still be in faultState — the guard-rejected FAILED must not revoke.
    veh_after_failed = vehicles.get_item(Key={"vehicleId": _VID}).get("Item", {})
    ecus_after_failed = (veh_after_failed.get("faultState") or {}).get("ecus", {})
    assert _ECU_BODY_NUM in ecus_after_failed, (
        f"ECU_BODY ('{_ECU_BODY_NUM}') must remain in faultState after a guard-rejected "
        f"stale FAILED.  Got ecus={list(ecus_after_failed.keys())!r}.  "
        "Mutation 2 catch: moving _apply_revocations before the guard would allow the "
        "stale FAILED to revoke ECU_BODY, removing it from faultState — this assertion "
        "would then fail.  "
        "Mutation 4 catch: a guard-rejected message must produce no faultState change."
    )


def test_response_written_atomically_with_terminal_status(ctx):
    """FG5.1 mutation 3: response is committed in the same update_item as status.

    A poller that wakes on status=SUCCEEDED must see response.components in the
    same read — not in a subsequent write that may not have landed yet.

    Mutation 3 catch: if response is moved to a SEPARATE update_item issued AFTER
    the terminal write, no single update_item call would contain both
    ':resp_map' (or '#resp') in its ExpressionAttributeNames AND ':s' == 'SUCCEEDED'.
    This assertion would then fail.

    Carve-out: this uses call-recording (same carve-out as
    test_clear_error_written_before_terminal_status) because atomicity is not
    observable from final table state.
    """
    vehicles = ctx["vehicles"]
    dtc_history = ctx["dtc_history"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    cmd_id = "cmd-atomic-resp-001"

    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_command(commands, cmd_id, _VID)

    update_calls: list = []
    original_update_item = mod.COMMANDS_TABLE.update_item

    def recording_update_item(**kwargs):
        update_calls.append(kwargs)
        return original_update_item(**kwargs)

    mod.COMMANDS_TABLE.update_item = recording_update_item
    try:
        event = _make_clear_event(
            cmd_id, _VID,
            components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
        )
        mod.handler(event, None)
    finally:
        mod.COMMANDS_TABLE.update_item = original_update_item

    # Find the ONE call that carries both response ('#resp' in expr names) AND
    # terminal status (':s' == 'SUCCEEDED').
    atomic_idx = next(
        (i for i, c in enumerate(update_calls)
         if c.get("ExpressionAttributeNames", {}).get("#resp") == "response"
         and c.get("ExpressionAttributeValues", {}).get(":s") == "SUCCEEDED"),
        None,
    )

    assert atomic_idx is not None, (
        "No single update_item call contained both '#resp' -> 'response' in "
        "ExpressionAttributeNames AND ':s' == 'SUCCEEDED' in ExpressionAttributeValues.  "
        "FG5.1 requires response and terminal status to be committed in ONE atomic write.  "
        f"update_calls recorded: {len(update_calls)} call(s).  "
        "Mutation 3 catch: separating response into its own update_item (e.g. calling "
        "_persist_response_payload after the terminal write) means no single call "
        "satisfies both predicates — this assertion then fails."
    )



# ---------------------------------------------------------------------------
# FG6.2 — NaN/Infinity in payload must not cost the terminal status
# ---------------------------------------------------------------------------


def test_nan_in_payload_does_not_lose_terminal_status(ctx):
    """FG6.2 Warning 1: a NaN float in the response payload must not prevent
    the terminal status from being written.

    Without allow_nan=False, json.dumps produces a non-standard JSON string
    ("NaN" or "Infinity").  json.loads with parse_float=Decimal routes these
    through parse_constant, which returns them as Python floats.  boto3's
    TypeSerializer raises TypeError: Float types are not supported for any
    Python float, which propagates out of the update_item call, past the
    except ConditionalCheckFailedException clause, and leaves status='SENT'.

    With allow_nan=False, json.dumps raises ValueError which the existing
    except (TypeError, ValueError) in the serialisation block catches.
    The response attribute is silently skipped; the update_item proceeds
    without it and the terminal status commits.

    Mutation catch: remove allow_nan=False (or set allow_nan=True).
    json.dumps then emits {"_nan_float": NaN, ...}.  json.loads round-trips
    the NaN back as a Python float.  boto3 TypeSerializer raises TypeError in
    update_item.  The outer handler's except Exception re-raises it.
    mod.handler() raises instead of returning normally, and the status
    assertion is never reached — pytest marks the test FAILED.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    cmd_id = "cmd-nan-fg62-001"
    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_command(commands, cmd_id, _VID)

    # Inject a NaN float into the event.  The SOVD handler uses the event dict
    # as the payload (standard IoT SELECT * path), so this extra key is present
    # in the payload dict that json.dumps(payload, allow_nan=False) inspects.
    event = _make_clear_event(
        cmd_id, _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )
    event["_nan_float"] = float("nan")  # inject NaN — must not reach update_item

    # Should return normally, not raise.
    mod.handler(event, None)

    row = commands.get_item(Key={"commandId": cmd_id})["Item"]
    assert row.get("status") == "SUCCEEDED", (
        f"Terminal status must be 'SUCCEEDED' even when the response payload "
        f"contains a NaN float (allow_nan=False raises ValueError, response "
        f"attribute is skipped, and the status write proceeds).  "
        f"Got status={row.get('status')!r}.  "
        "Mutation catch: removing allow_nan=False causes json.dumps to succeed "
        "with a non-standard NaN string; json.loads returns a Python float; "
        "boto3 TypeSerializer raises TypeError in update_item; the outer handler "
        "re-raises it; mod.handler() raises and this assertion is never reached."
    )
    # Response attribute must have been skipped, not written with a NaN inside.
    assert "response" not in row, (
        "response attribute must be absent when the payload contains NaN "
        "(allow_nan=False → ValueError → response silently skipped)"
    )


# ---------------------------------------------------------------------------
# FG6.2 — StringSet revokedEcus row must not cost the terminal status
# ---------------------------------------------------------------------------


def test_string_set_revoked_ecus_does_not_lose_terminal_status(ctx):
    """FG6.2 Warning 3: a legacy StringSet revokedEcus attribute on the commands
    row must not prevent the terminal status from being written.

    list_append(if_not_exists(revokedEcus, :empty_list), :new_rev) raises
    ValidationException when revokedEcus is an SS: DynamoDB rejects the operand
    type mismatch.  That exception is not caught by the ConditionalCheckFailed
    handler, so it propagates and the terminal status is never committed.

    The fix uses SET revokedEcus = :full_revoked instead.  :full_revoked is a
    full Python list built from sorted(already_revoked) + new_revoked_ecus.
    A SET expression replaces the attribute regardless of its existing type,
    so SS rows are handled transparently.

    Mutation catch: revert the update expression to list_append.  If the DDB
    backend (real DDB or an enforcing moto build) raises ValidationException,
    the outer handler re-raises it and mod.handler() fails with an exception,
    causing the status assertion to be unreachable.  If the backend accepts
    list_append on SS (lenient moto), revokedEcus stays as a set rather than
    being replaced by a list, and the isinstance(list) assertion fails.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    mod = ctx["mod"]

    cmd_id = "cmd-ss-fg62-001"
    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})

    # Seed the commands row with revokedEcus as a Python set.
    # boto3 / moto stores a Python set of strings as a DynamoDB StringSet (SS).
    # This simulates a row that was written by the old ADD :ecu_set path (FG4,
    # never deployed) or a direct pre-test seed for regression purposes.
    commands.put_item(Item={
        "commandId": cmd_id,
        "vehicleId": _VID,
        "vin": _VID,             # FG7.1: match the topic VIN from _make_clear_event
        "commandType": "sovd_clear_dtcs",
        "commandName": "clear_dtcs",
        "status": "SENT",
        "issuedBy": "operator@test.com",
        "attestation": {
            "text": "I have verified the underlying repair is complete",
            "user_email": "operator@test.com",
            "timestamp_ms": 1785854347000,
        },
        "timestamp": 1785854347000,
        "revokedEcus": {"ECU_PRIOR"},  # Python set → DynamoDB SS
    })

    event = _make_clear_event(
        cmd_id, _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )

    # Should return normally; must not raise ValidationException.
    mod.handler(event, None)

    row = commands.get_item(Key={"commandId": cmd_id})["Item"]
    assert row.get("status") == "SUCCEEDED", (
        f"Terminal status must be 'SUCCEEDED' even when the existing revokedEcus "
        f"attribute is a StringSet (SET :full_revoked tolerates any existing type).  "
        f"Got status={row.get('status')!r}.  "
        "Mutation catch: reverting to list_append causes ValidationException on a "
        "real DDB SS attribute; the outer handler re-raises it; status stays 'SENT'."
    )
    # The SET expression must have produced a list-typed revokedEcus.
    revoked = row.get("revokedEcus")
    assert isinstance(revoked, list), (
        f"revokedEcus must be a list after SET :full_revoked (replaced the SS with "
        f"a proper DynamoDB L).  Got type={type(revoked).__name__!r}, value={revoked!r}.  "
        "Mutation catch: list_append on an SS (if the backend accepts it) leaves "
        "the attribute as a set, not a list — this isinstance assertion then fails."
    )
    assert "ECU_PRIOR" in revoked, (
        f"Existing revokedEcus entries must be preserved in the merged list; "
        f"got revoked={revoked!r}"
    )
    assert _ECU_ENGINE_NAME in revoked, (
        f"Newly revoked ECU_ENGINE must appear in revokedEcus; got revoked={revoked!r}"
    )


# ---------------------------------------------------------------------------
# FG6.3 — revokedEcus must not grow without bound across repeated deliveries
# ---------------------------------------------------------------------------


def test_repeated_deliveries_do_not_duplicate_revoked_ecus(ctx):
    """FG6.3 Warning 2: repeated deliveries of the same clear must leave at most
    one entry per ECU in revokedEcus.

    Before the fix, the already_revoked guard lived only in the `not ecu_entry`
    branch of _compute_clear_plan.  When the ECU entry *is* present (e.g. after
    an apply-time faultState failure that wrote revokedEcus but did not remove
    the entry), the handler fell through to new_revoked_ecus.append() with no
    membership test — each redelivery appended a duplicate.

    The fix adds `if ecu_name in already_revoked: continue` before the append
    in the ecu_entry-present branch.  Combined with FG6.2's change from
    list_append to SET :full_revoked, repeated deliveries leave exactly one
    entry per ECU.

    The probe that caught this: 6 deliveries → len == 5.  The realistic trigger
    is an apply-time faultState write failure (not operator re-injection):
    _apply_revocations fails, revokedEcus is written but the ECU entry remains,
    and the next QoS-1 redelivery sees ecu_entry present and appends again.

    Mutation catch: remove the `if ecu_name in already_revoked: continue` guard
    in the ecu_entry-present branch of _compute_clear_plan.  A second delivery
    that still sees the ECU entry (simulated here by not calling _apply_revocations
    between deliveries — not possible with real moto, so we seed the condition
    manually) would append again, and the len == 1 assertion fails.

    Test structure: deliver the same clear twice with the faultState reset
    between deliveries so the second delivery still sees ecu_entry and hits
    the ecu_entry-present code path (not the `not ecu_entry` guard).
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    cmd_id = "cmd-dedup-fg63-001"

    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_command(commands, cmd_id, _VID)

    # First delivery — ECU_ENGINE is revoked and the faultState entry is removed.
    event = _make_clear_event(
        cmd_id, _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    )
    mod.handler(event, None)

    row_after_1 = commands.get_item(Key={"commandId": cmd_id})["Item"]
    assert row_after_1.get("status") == "SUCCEEDED"
    revoked_1 = row_after_1.get("revokedEcus", [])
    assert revoked_1 == [_ECU_ENGINE_NAME], (
        f"After first delivery, revokedEcus should be [{_ECU_ENGINE_NAME!r}]; "
        f"got {revoked_1!r}"
    )

    # Re-seed the faultState so the second delivery sees ecu_entry present.
    # This simulates the apply-time failure scenario: revokedEcus was written
    # but _remove_fault_state_for_ecu failed, leaving the entry in place.
    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})

    # Second delivery — same command, same ECU.  The idempotency guard passes
    # because SUCCEEDED may always overwrite SUCCEEDED (Rule 3).
    mod.handler(event, None)

    row_after_2 = commands.get_item(Key={"commandId": cmd_id})["Item"]
    revoked_2 = row_after_2.get("revokedEcus", [])
    assert len(revoked_2) == 1, (
        f"revokedEcus must have exactly 1 entry after two deliveries of the same "
        f"clear (dedup guard prevents double-append even when ecu_entry is present).  "
        f"Got len={len(revoked_2)}, value={revoked_2!r}.  "
        "Mutation catch: removing the `if ecu_name in already_revoked: continue` "
        "guard in the ecu_entry-present branch causes a second delivery (with the "
        "faultState entry still present) to append ECU_ENGINE again → len becomes 2 "
        "and this assertion fails."
    )
    assert revoked_2 == [_ECU_ENGINE_NAME], (
        f"revokedEcus after two deliveries must be exactly [{_ECU_ENGINE_NAME!r}]; "
        f"got {revoked_2!r}"
    )



# ---------------------------------------------------------------------------
# FG7.1 — VIN cross-check tests (security-review Cycle 1 Warning 1)
# ---------------------------------------------------------------------------

def test_vin_mismatch_on_clear_rejects_revocation(ctx):
    """(FG7.1 mutation-1 catch) A clear whose topic VIN does not match the
    commands-row vin is rejected: faultState is unchanged, no dtc-history
    row is marked CLEARED_REMOTE, and clearError is written to the command row.

    Attack scenario reproduced: an attacker with a valid IoT cert publishes a
    forged CLEARED response to another vehicle's topic while reusing an
    outstanding commandId.  The handler must detect the topic VIN mismatch and
    surface it rather than revoking the wrong vehicle's faultState.

    Mutation catch (1): drop the VIN comparison → mismatch passes → P0420 is
    revoked on _VID even though the topic names "FOREIGN-VIN-99" → the
    `faultState` assertion below fails.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    cmd_id = "cmd-vin-mismatch-clear-001"

    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    # Command row vin is _VIN; the event topic will carry "FOREIGN-VIN-99".
    _seed_command(commands, cmd_id, _VID, vin=_VIN)

    # Forged event: topic VIN is "FOREIGN-VIN-99", not _VIN.
    forged_event = {
        "topic": f"cms/commands/things/FOREIGN-VIN-99/executions/{cmd_id}/sovd/response",
        "commandId": cmd_id,
        "correlationId": cmd_id,
        "commandType": "sovd_clear_dtcs",
        "status": "SUCCEEDED",
        "components": {_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    }
    mod.handler(forged_event, None)

    # faultState must be UNCHANGED — no revocation on the wrong vehicle.
    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    assert _ECU_ENGINE_NUM in item.get("faultState", {}).get("ecus", {}), (
        f"faultState.ecus[{_ECU_ENGINE_NUM!r}] must still be present after a "
        "VIN-mismatch clear is rejected (the wrong vehicle must not be revoked). "
        "FG7.1 mutation-1 catch: if the comparison is dropped, the revocation "
        "proceeds and this assertion fails."
    )

    # dtc-history row must remain ACTIVE.
    rows = _get_history_rows(dtc_history, _VID, "P0420")
    assert rows, "P0420 dtc-history row must still exist"
    assert rows[0].get("status") == "ACTIVE", (
        f"P0420 history row status must be ACTIVE after a mismatch rejection; "
        f"got {rows[0].get('status')!r}"
    )
    assert rows[0].get("activeCode") is not None, (
        "activeCode must still be present (row must not have been CLEARED_REMOTE)"
    )

    # clearError must be written on the command row.
    cmd_row = commands.get_item(Key={"commandId": cmd_id})["Item"]
    assert "clearError" in cmd_row, (
        "clearError must be set on the command row when a VIN mismatch is detected"
    )
    assert "FOREIGN-VIN-99" in cmd_row["clearError"] or "mismatch" in cmd_row["clearError"].lower() or _VIN in cmd_row["clearError"], (
        f"clearError should reference the mismatched VINs; got {cmd_row['clearError']!r}"
    )


def test_missing_topic_on_clear_rejects_revocation(ctx):
    """(FG7.1 mutation-3 catch) A clear with no topic field is rejected: fail closed.

    A missing topic makes it impossible to verify the VIN.  Treating a missing
    topic as a pass would allow any message (e.g. a crafted test event without
    a topic) to bypass the cross-check.

    Mutation catch (3): treat a missing topic as a pass → revocation proceeds →
    faultState is revoked → the unchanged-faultState assertion below fails.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    cmd_id = "cmd-no-topic-clear-001"

    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    _seed_command(commands, cmd_id, _VID, vin=_VIN)

    # Event with no topic — cannot be routed via the SOVD handler normally, but
    # we call _handle_sovd_response directly to probe the guard.  The IoT rule
    # injects topic() as event['topic']; we omit it to simulate a misconfigured
    # rule or a direct invocation without a topic.
    no_topic_event = {
        # "topic" intentionally absent
        "commandId": cmd_id,
        "correlationId": cmd_id,
        "commandType": "sovd_clear_dtcs",
        "status": "SUCCEEDED",
        "components": {_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    }
    import datetime as _dt
    mod._handle_sovd_response(no_topic_event, no_topic_event,
                              _dt.datetime.now(_dt.timezone.utc))

    # faultState must be UNCHANGED.
    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    assert _ECU_ENGINE_NUM in item.get("faultState", {}).get("ecus", {}), (
        f"faultState.ecus[{_ECU_ENGINE_NUM!r}] must still be present when topic "
        "is absent (fail-closed policy). "
        "FG7.1 mutation-3 catch: treating a missing topic as a pass would let the "
        "revocation proceed and this assertion would fail."
    )

    # clearError must be written.
    cmd_row = commands.get_item(Key={"commandId": cmd_id}).get("Item") or {}
    assert "clearError" in cmd_row, (
        "clearError must be set when the topic is absent and the check fails closed"
    )


def test_vin_check_uses_vin_not_vehicleid(ctx):
    """(FG7.1 mutation-2 catch) The cross-check compares topic VIN against the
    commands-row 'vin' field, NOT 'vehicleId'.

    Scenario: vehicleId=_VID, vin=_VIN (they differ — 69 staging vehicles have
    vehicleId != vin, per issues/2026-09-05-vehicleid-diverges-from-vin/).
    The topic carries _VIN (the correct VIN).

    Normal flow: topic VIN (_VIN) == cmd row vin (_VIN) → cross-check passes →
    revocation proceeds → P0420 is cleared from faultState ✓

    Mutation catch (2): compare topic VIN (_VIN) against vehicleId (_VID) instead
    of vin → _VIN != _VID → check fails → revocation skipped → faultState still
    contains P0420 → the cleared-ECU assertion below FAILS.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    cmd_id = "cmd-vin-diverges-001"

    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, _TS_P0420)
    # vehicleId=_VID, vin=_VIN — they differ, as in 69 staging vehicles.
    _seed_command(commands, cmd_id, _VID, vin=_VIN)

    # Topic carries _VIN (the actual VIN the command was issued for).
    event = {
        "topic": f"cms/commands/things/{_VIN}/executions/{cmd_id}/sovd/response",
        "commandId": cmd_id,
        "correlationId": cmd_id,
        "commandType": "sovd_clear_dtcs",
        "status": "SUCCEEDED",
        "components": {_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    }
    mod.handler(event, None)

    # Revocation MUST succeed: topic VIN matches cmd row vin.
    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    ecus = item.get("faultState", {}).get("ecus", {})
    assert _ECU_ENGINE_NUM not in ecus, (
        f"ECU_ENGINE ({_ECU_ENGINE_NUM!r}) must be removed from faultState after "
        f"a clear where topic VIN ({_VIN!r}) matches cmd row vin ({_VIN!r}). "
        "FG7.1 mutation-2 catch: if the check compares against vehicleId "
        f"({_VID!r}) instead of vin ({_VIN!r}), the cross-check fails, "
        "revocation is skipped, and this assertion fails."
    )



# ---------------------------------------------------------------------------
# FG8: the faultState.ecus key is a LABEL, and live data uses a second spelling.
#
# Found 2026-09-29 by reading LIVE staging data after this spec's code had been
# deployed — four review cycles, one security cycle and eleven mutation batteries
# had all passed first. `MRDN0000000000014`, the only vehicle in staging actually
# holding a fault, carries:
#
#     faultState.ecus = {"ECU2": {"req": "0x7E1", "resp": "0x7E9",
#                                 "dtcs": ["P0420"]}}
#
# while `simulation_lambda._set_faults` (the `/faults` API) writes
# `ecus[str(ecu_num)]` → `"2"`. The resolver matched the key literally, so a
# clear on that vehicle found nothing, revoked nothing, and reported success —
# and `PresenceLoop` would re-assert the fault on the next idle tick. That is
# exactly the defect this spec exists to close, and it would have hit the one
# vehicle anyone could actually have tried a clear on.
#
# `uds_dtc_responder._parse_map` (~line 182) is why both are valid: it takes the
# ECU's identity from the explicit req/resp CAN addresses, or from the entry's
# POSITION in short form, and never interprets the key. The key is a label.
#
# Every fixture in this file used the `"2"` spelling, because that is what the
# writer we read produces — so no amount of mutating the CODE could surface this.
# The mutation that finds it perturbs the FIXTURE toward production.
# ---------------------------------------------------------------------------


def _make_fault_state_label_keyed(ecu_dtcs: dict) -> dict:
    """faultState in the LIVE `MRDN0000000000014` shape: keys are 'ECU<n>' labels.

    Deliberately NOT routed through `_make_fault_state`, which asserts bare
    numeric keys. Both shapes exist in staging and the resolver must handle both;
    pinning only one is what let this through.
    """
    ecus = {}
    for ecu_num_str, dtcs in ecu_dtcs.items():
        assert ecu_num_str.isdigit(), "pass the bare number; this helper adds the ECU prefix"
        cfg = _ECU_ADDRS[ecu_num_str]
        ecus[f"ECU{ecu_num_str}"] = {
            "req": cfg["req"],
            "resp": cfg["resp"],
            "dtcs": list(dtcs),
        }
    return {
        "ecus": ecus,
        "eventIds": ["maintenance.catalyst_efficiency_low"],
        "setAt": "2026-08-05T22:41:28.445138+00:00",
        "setBy": "seed",
        "requestId": "live0001",
    }


def test_clear_revokes_a_label_keyed_fault_state(ctx):
    """A clear must revoke an 'ECU2'-keyed entry, not silently miss it.

    This is the live `MRDN0000000000014` shape. Mutation catch: restrict the resolver
    to an exact `ecus.get(ecu_num_str)` and this fails while every other test in
    the file still passes — which is exactly the state the deployed code was in.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    vehicles.put_item(Item={
        "vehicleId": _VID,
        "vin": _VIN,
        "faultState": _make_fault_state_label_keyed({_ECU_ENGINE_NUM: ["P0420"]}),
    })
    _seed_command(commands, "cmd-label-key", _VID)
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, 1_700_000_000_000)

    mod.handler(_make_clear_event(
        "cmd-label-key", _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    ), None)

    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    remaining = (item.get("faultState") or {}).get("ecus", {})
    assert "ECU2" not in remaining, (
        "P0420 must be revoked from the label-keyed entry 'ECU2'. Still present "
        f"means the resolver matched the key literally and missed it: {remaining!r}"
    )

    rows = _get_history_rows(dtc_history, _VID, "P0420")
    assert rows and rows[0]["status"] == "CLEARED_REMOTE", (
        f"the dtc-history row must reach CLEARED_REMOTE; got {rows and rows[0].get('status')!r}"
    )

    cmd_row = commands.get_item(Key={"commandId": "cmd-label-key"})["Item"]
    assert "clearError" not in cmd_row, (
        "a label-keyed entry is findable, so no clearError is warranted: "
        f"{cmd_row.get('clearError')!r}"
    )


def test_label_key_normalisation_does_not_match_a_different_ecu(ctx):
    """'ECU9' must not satisfy a clear addressed to ECU_ENGINE ('2').

    Normalising must strip the prefix, not ignore the number. A loose match could
    revoke a different ECU's faults than the operator cleared — worse than
    revoking none.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    vehicles.put_item(Item={
        "vehicleId": _VID,
        "vin": _VIN,
        "faultState": _make_fault_state_label_keyed({_ECU_BODY_NUM: ["B0001"]}),
    })
    _seed_command(commands, "cmd-label-wrong", _VID)
    _seed_history_row(dtc_history, _VID, "B0001", _ECU_BODY_NAME, 1_700_000_000_001)

    mod.handler(_make_clear_event(
        "cmd-label-wrong", _VID,
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    ), None)

    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    ecus = (item.get("faultState") or {}).get("ecus", {})
    assert "ECU9" in ecus, (
        f"ECU_BODY's entry must survive a clear addressed to ECU_ENGINE; got {ecus!r}"
    )
    assert "B0001" in ecus["ECU9"]["dtcs"], "B0001 must be untouched"

    rows = _get_history_rows(dtc_history, _VID, "B0001")
    assert rows and rows[0]["status"] == "ACTIVE", (
        f"B0001's row must stay ACTIVE; got {rows and rows[0].get('status')!r}"
    )



# ---------------------------------------------------------------------------
# FG13: review Cycle 5's two key-matching Warnings.
#
# W1 — `_find_fault_state_entry` returned the FIRST match only. Two spellings for
# the same ECU can legitimately coexist on one item ('2' from `_set_faults`,
# 'ECU2' from the older label convention), because `_parse_map` derives an ECU's
# identity from its req/resp addresses and never reads the key. With both present a
# clear revoked one, left the other live, and reported SUCCEEDED with no clearError
# — so the fault returned on the next idle tick, which is the defect this spec
# exists to close. The original helper's own docstring argued "a third spelling
# could appear"; if that is true then ALL matches must be revoked.
#
# W2 — `_remove_fault_state_for_ecu` re-read faultState and matched the key
# LITERALLY, with none of the planning step's tolerance, logging a miss at INFO and
# reporting success. FG8's defect verbatim, one function down.
# ---------------------------------------------------------------------------


def test_clear_revokes_every_key_spelling_for_the_same_ecu(ctx):
    """Both '2' and 'ECU2' denote ECU 2 — a clear must revoke BOTH.

    Mutation catch: revert `_remove_fault_state_for_ecu` to first-match-only and the
    surviving entry assertion fails.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    # Both spellings present, same ECU, same code — the coexistence case.
    cfg = _ECU_ADDRS[_ECU_ENGINE_NUM]
    vehicles.put_item(Item={
        "vehicleId": _VID,
        "vin": _VIN,
        "faultState": {
            "ecus": {
                _ECU_ENGINE_NUM: {"req": cfg["req"], "resp": cfg["resp"], "dtcs": ["P0420"]},
                f"ECU{_ECU_ENGINE_NUM}": {"req": cfg["req"], "resp": cfg["resp"], "dtcs": ["P0420"]},
            },
            "eventIds": [], "setAt": "2026-09-30T00:00:00+00:00",
            "setBy": "test", "requestId": "coexist1",
        },
    })
    _seed_command(commands, "cmd-coexist", _VID)
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, 1_700_000_500_000)

    mod.handler(_make_clear_event(
        "cmd-coexist", _VID, components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    ), None)

    item = vehicles.get_item(Key={"vehicleId": _VID})["Item"]
    residual = (item.get("faultState") or {}).get("ecus", {})
    assert not residual, (
        "BOTH '2' and 'ECU2' must be revoked — they denote the same ECU. Leaving "
        f"either live means the fault returns on the next idle tick. residual={residual!r}"
    )
    cmd = commands.get_item(Key={"commandId": "cmd-coexist"})["Item"]
    assert "clearError" not in cmd, (
        f"both entries were findable, so no clearError is warranted: "
        f"{cmd.get('clearError')!r}"
    )


def test_clear_surfaces_an_error_when_faultstate_vanishes_before_revocation(ctx):
    """A revocation that finds nothing must surface, not log at INFO.

    W2's shape: the planning step found an entry, and by revocation time no key
    matches. Previously that path logged INFO and returned, so the operator was told
    the clear succeeded while nothing was revoked.

    Mutation catch: revert the miss branch to `logger.info(...) + return` and the
    clearError assertion fails.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    _seed_vehicle(vehicles, _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_command(commands, "cmd-vanish", _VID)
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, 1_700_000_600_000)

    # Between planning and revocation, the entry disappears (a concurrent /faults
    # clear, or key threading breaking between the two steps).
    real_remove = mod._remove_fault_state_for_ecu

    def _remove_after_wipe(vehicle_id, ecu_key, codes, command_id):
        vehicles.update_item(
            Key={"vehicleId": vehicle_id}, UpdateExpression="REMOVE faultState",
        )
        vehicles.put_item(Item={
            "vehicleId": vehicle_id, "vin": _VIN,
            "faultState": {"ecus": {"9": {"req": "0x18DA09F1", "resp": "0x18DAF109",
                                          "dtcs": ["B0001"]}}},
        })
        return real_remove(vehicle_id, ecu_key, codes, command_id)

    mod._remove_fault_state_for_ecu = _remove_after_wipe
    try:
        mod.handler(_make_clear_event(
            "cmd-vanish", _VID, components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
        ), None)
    finally:
        mod._remove_fault_state_for_ecu = real_remove

    cmd = commands.get_item(Key={"commandId": "cmd-vanish"})["Item"]
    assert cmd.get("clearError"), (
        "a revocation that matched no faultState key must surface clearError — "
        "otherwise the operator is told a clear succeeded while nothing was revoked, "
        f"which is this spec's whole subject. command row keys: {sorted(cmd)}"
    )



# ---------------------------------------------------------------------------
# FG14: review Cycle 6's Critical — _compute_clear_plan's tuple arity.
#
# Three of its four exit paths returned a 3-tuple while the docstring documented
# four and the call site unpacked four. Pre-existing since 89598795 and untouched by
# every fix group since, because the live gate structurally cannot reach it: every
# scenario calls _inject_fault first, which guarantees the faultState that hides it.
#
# The reachable path is "vehicle has no faultState", and that is not an edge case —
# it is MOST of the 179 table-only ACTIVE rows this spec measured. An operator
# clearing one of those hits a ValueError BEFORE the terminal-status write, the
# handler re-raises, and the command row is stuck at SENT. So the operator is told
# the clear failed on a vehicle where there was nothing to revoke, which is the
# honest-reporting property this spec exists to establish, inverted.
# ---------------------------------------------------------------------------


def test_clear_on_a_vehicle_with_no_faultstate_settles_instead_of_crashing(ctx):
    """A clear where the vehicle holds no faultState must settle, not raise.

    Mutation catch: revert any of _compute_clear_plan's early returns to a 3-tuple
    and this fails with `ValueError: not enough values to unpack`.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    # Vehicle exists but carries NO faultState — the table-only-row case.
    vehicles.put_item(Item={"vehicleId": _VID, "vin": _VIN})
    _seed_command(commands, "cmd-nofs", _VID)
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, 1_700_000_700_000)

    # Must not raise.
    mod.handler(_make_clear_event(
        "cmd-nofs", _VID, components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    ), None)

    cmd = commands.get_item(Key={"commandId": "cmd-nofs"})["Item"]
    assert cmd.get("status") == "SUCCEEDED", (
        f"the command must reach a terminal status even when there is nothing to "
        f"revoke; got {cmd.get('status')!r}. Stuck at SENT means _compute_clear_plan "
        f"raised before the terminal write and the operator sees a timeout."
    )


def test_clear_on_a_missing_vehicle_settles_instead_of_crashing(ctx):
    """Same arity trap on the vehicle-not-found path."""
    commands = ctx["commands"]
    mod = ctx["mod"]

    _seed_command(commands, "cmd-novehicle", "VEH-DOES-NOT-EXIST")
    # _seed_command writes vin=_VIN, and _make_clear_event's topic uses the same vin,
    # so FG7.1's cross-check passes and we reach the plan step — which is the point.
    mod.handler(_make_clear_event(
        "cmd-novehicle", "VEH-DOES-NOT-EXIST",
        components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    ), None)

    cmd = commands.get_item(Key={"commandId": "cmd-novehicle"})["Item"]
    assert cmd.get("status") == "SUCCEEDED", (
        f"a clear for an absent vehicle must still settle; got {cmd.get('status')!r}"
    )



def test_clear_revokes_divergent_codes_across_coexisting_key_spellings(ctx):
    """Two spellings of one ECU carrying DIFFERENT codes — all of them must go.

    Review Cycle 6: W1 was closed for KEYS but not CODES. The planning step reads one
    representative entry, so `codes_to_clear` came from that entry alone; a second
    spelling carrying a different code kept it, and the clear still reported SUCCEEDED.
    Same live-fault-after-success shape as W1, one level down.

    A 0x14 wipes the addressed ECU's whole memory (DU-1), so every code under every key
    denoting that ECU is revoked regardless of what the plan named.

    Mutation catch: restore the `remaining_dtcs` filter so only planned codes are
    removed, and the residual assertion fails.
    """
    vehicles = ctx["vehicles"]
    commands = ctx["commands"]
    dtc_history = ctx["dtc_history"]
    mod = ctx["mod"]

    cfg = _ECU_ADDRS[_ECU_ENGINE_NUM]
    body = _ECU_ADDRS[_ECU_BODY_NUM]
    vehicles.put_item(Item={
        "vehicleId": _VID,
        "vin": _VIN,
        "faultState": {
            "ecus": {
                # Same ECU, two spellings, DIVERGENT codes.
                _ECU_ENGINE_NUM: {"req": cfg["req"], "resp": cfg["resp"], "dtcs": ["P0420"]},
                f"ECU{_ECU_ENGINE_NUM}": {"req": cfg["req"], "resp": cfg["resp"], "dtcs": ["P0300"]},
                # A different ECU — must survive (blast-radius guard).
                _ECU_BODY_NUM: {"req": body["req"], "resp": body["resp"], "dtcs": ["B0001"]},
            },
            "eventIds": [], "setAt": "2026-09-30T00:00:00+00:00",
            "setBy": "test", "requestId": "diverge1",
        },
    })
    _seed_command(commands, "cmd-diverge", _VID)
    _seed_history_row(dtc_history, _VID, "P0420", _ECU_ENGINE_NAME, 1_700_000_800_000)

    mod.handler(_make_clear_event(
        "cmd-diverge", _VID, components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
    ), None)

    ecus = (vehicles.get_item(Key={"vehicleId": _VID})["Item"].get("faultState") or {}).get("ecus", {})
    assert _ECU_ENGINE_NUM not in ecus and f"ECU{_ECU_ENGINE_NUM}" not in ecus, (
        f"every key denoting ECU_ENGINE must be revoked, including the one carrying "
        f"P0300 which the plan did not name. residual={ecus!r}"
    )
    # The other ECU is untouched — ECU scope, not vehicle scope.
    assert _ECU_BODY_NUM in ecus, f"ECU_BODY must survive; residual={ecus!r}"
    assert "B0001" in ecus[_ECU_BODY_NUM]["dtcs"], "B0001 must be untouched"



def test_clear_settles_when_the_vehicles_read_itself_fails(ctx, monkeypatch):
    """The third arity path — a failed vehicles `get_item` — must also settle.

    Review Cycle 7 mutation M3: reverting THIS exit to a 3-tuple survived the whole
    suite, so the path was fixed but unguarded. An untested arity path is precisely
    what produced Cycle 6's Critical, so it is closed rather than left as a Suggestion.

    Mutation catch: revert the `get_item`-failure exit to a 3-tuple and this fails on
    `ValueError: not enough values to unpack`.
    """
    commands = ctx["commands"]
    mod = ctx["mod"]

    _seed_vehicle(ctx["vehicles"], _VID, {_ECU_ENGINE_NUM: ["P0420"]})
    _seed_command(commands, "cmd-readfail", _VID)

    real_get = mod.VEHICLES_TABLE.get_item

    def _boom(*a, **kw):
        raise RuntimeError("simulated DynamoDB read failure")

    monkeypatch.setattr(mod.VEHICLES_TABLE, "get_item", _boom)
    try:
        mod.handler(_make_clear_event(
            "cmd-readfail", _VID, components={_ECU_ENGINE_NAME: {"status": "CLEARED"}},
        ), None)
    finally:
        monkeypatch.setattr(mod.VEHICLES_TABLE, "get_item", real_get)

    cmd = commands.get_item(Key={"commandId": "cmd-readfail"})["Item"]
    assert cmd.get("status") == "SUCCEEDED", (
        f"the command must still reach a terminal status when the vehicles read "
        f"fails; got {cmd.get('status')!r}. Stuck at SENT means the plan step raised "
        f"before the terminal write."
    )
    assert cmd.get("clearError"), (
        "a failed vehicles read means nothing was revoked — that must surface as "
        f"clearError, not be swallowed. command row keys: {sorted(cmd)}"
    )
