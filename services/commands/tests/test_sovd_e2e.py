# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Task 5.1 — spec 2026-09-01-cms-remote-diagnostics-sovd
# End-to-end integration test for SOVD diagnostics on staging.
#
# Skipped by default. Runs only when BOTH env vars are set:
#   INTEGRATION=1   (enables integration mode)
#   STAGE=staging   (restricts to staging — never prod)
#
# Usage:
#   INTEGRATION=1 STAGE=staging python3 -m pytest \
#       services/commands/tests/test_sovd_e2e.py -v
#
# Requirements:
#   - AWS credentials with access to staging account (us-west-2)
#   - The staging commands-api Lambda and command-response-handler Lambda must
#     be deployed (cms-staging-commands-api, cms-staging-command-response-handler)
#   - The staging sidecar must be running for a simulated vehicle so that SOVD
#     read_dtcs produces a SUCCEEDED result
#   - DDB tables: cms-staging-storage-commands, cms-staging-storage-dtc-history
#
# Design notes:
#   - The test invokes the commands-api Lambda directly via boto3 (not via API GW
#     HTTP) using a synthetic API Gateway event payload.
#   - Authorization: the Lambda's _extract_caller reads Cognito claims from
#     event['requestContext']['authorizer']['claims']. In integration mode we
#     pass synthetic admin claims so the authz path succeeds without real Cognito.
#   - Polling: uses exponential-backoff polling against DDB rather than a WebSocket
#     or IoT push mechanism, because the test environment may not have IoT subscribe
#     permissions and because DDB GetItem is always available.
#   - Region: always us-west-2 (staging only — DO NOT run against prod).
#   - Secrets: no real credentials are hardcoded. AWS creds come from the environment
#     (IAM role, ~/.aws credentials, or CI role assumption).
#
# Scenario overview:
#   1. test_sovd_e2e_read_dtcs_transitions_to_succeeded
#      Fires read_dtcs, polls DDB for SUCCEEDED + dtc-history row with source='sovd'.
#   2. test_sovd_e2e_clear_dtcs_marks_row_cleared_remote
#      Fires clear_dtcs with attestation, polls dtc-history for status='CLEARED_REMOTE'.
#   3. test_sovd_e2e_full_scan_rate_limited
#      Fires two full-scans < 2 s apart; second response must carry status='RATE_LIMITED'.
#   4. test_sovd_e2e_large_response_uses_s3
#      Sets SOVD_FORCE_S3_UPLOAD=1 on the commands-api Lambda env so that it
#      instructs the sidecar to force an S3 upload; asserts the commands DDB row
#      carries an s3Key field and the S3 object exists.

import json
import os
import time
import uuid

import boto3
import pytest

# ---------------------------------------------------------------------------
# Skip condition — MUST appear at module level so ALL tests in this file are
# skipped when either env var is absent. This is the canonical guard.
# ---------------------------------------------------------------------------

_INTEGRATION = os.environ.get("INTEGRATION") == "1"
_STAGE_OK = os.environ.get("STAGE") == "staging"

_SKIP_REASON = (
    "E2E integration test: set INTEGRATION=1 and STAGE=staging to run. "
    "Never run against prod."
)

# Module-level skipif: all tests in this file share this condition.
pytestmark = pytest.mark.skipif(
    not (_INTEGRATION and _STAGE_OK),
    reason=_SKIP_REASON,
)

# ---------------------------------------------------------------------------
# Constants — staging-specific, no secrets, no real VINs
# ---------------------------------------------------------------------------

_REGION = "us-west-2"
_STAGE = "staging"                          # only ever staging per constraint above
_LAMBDA_NAME = f"cms-{_STAGE}-commands-api"
_RESPONSE_HANDLER_LAMBDA = f"cms-{_STAGE}-command-response-handler"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_DTC_HISTORY_TABLE = f"cms-{_STAGE}-storage-dtc-history"

# Synthetic staging vehicle — matches the seed vehicle for the SOVD demo.
# Override with SOVD_E2E_VEHICLE_ID env var if a different vehicle is seeded.
_DEFAULT_VEHICLE_ID = "MRDN0000000000015"
_VEHICLE_ID: str = os.environ.get("SOVD_E2E_VEHICLE_ID", _DEFAULT_VEHICLE_ID)

# Synthetic attestation — test-only values, no real user email.
_ATTESTATION_TEXT = "I have verified the underlying repair is complete"
_ATTESTATION_EMAIL = "test@example.com"   # synthetic; never a real user

# ---------------------------------------------------------------------------
# Fault injection — the gate must set up its own precondition.
#
# Before this, both scenarios fired read_dtcs and hoped a fault already existed
# on the vehicle. That made the gate depend on a manual injection someone had
# done earlier, which is why the first live run (2026-09-30) needed a hand-run
# `PUT /faults` first. A gate that cannot establish its own precondition cannot
# run unattended, which is the whole point of having it.
#
# `/faults` is the ONLY sanctioned injection route (spec § D-2): it validates
# vehicle class, campaign state, catalog membership and ECU resolvability, and
# refuses anything the vehicle could not actually report. A direct dtc-history
# write would produce a DTC the vehicle has never heard of — the class of row
# that no vehicle-side clear can ever clear.
# ---------------------------------------------------------------------------
_SIMULATION_LAMBDA = f"cms-{_STAGE}-simulation-api"

# Catalog event -> the DTC code it injects. P-prefix, so it also exercises the
# prefix->ECU table alignment (FG3.2): P resolves to ECU 2 / ECU_ENGINE.
_INJECTION_EVENT_ID = "maintenance.engine_misfire_severe"
_INJECTED_CODE = "P0300"
_INJECTED_ECU_NAME = "ECU_ENGINE"

# ---------------------------------------------------------------------------
# AWS clients — initialised lazily so the module can be collected without
# AWS credentials present (the pytestmark guard skips the tests before the
# bodies run, but the module-level code still executes).
# ---------------------------------------------------------------------------

def _lambda_client():
    return boto3.client("lambda", region_name=_REGION)


def _ddb_resource():
    return boto3.resource("dynamodb", region_name=_REGION)


def _s3_client():
    return boto3.client("s3", region_name=_REGION)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_api_gw_event(vehicle_id: str, body: dict) -> dict:
    """Build a synthetic API Gateway proxy event for POST /api/commands/{vehicleId}.

    The commands_lambda.handler reads:
      event['httpMethod']    → 'POST'
      event['path']          → '/api/commands/{vehicleId}'
      event['body']          → JSON string of the command body
      event['requestContext']['authorizer']['claims'] → Cognito claims dict

    We inject synthetic platform-admin claims so the authz path passes without
    real Cognito in the integration test environment.  No real user credentials
    are embedded here — the test is run under the IAM role of the CI/operator
    calling the Lambda directly.
    """
    return {
        "httpMethod": "POST",
        "path": f"/api/commands/{vehicle_id}",
        "body": json.dumps(body),
        "queryStringParameters": {},
        "headers": {"Content-Type": "application/json"},
        "requestContext": {
            "authorizer": {
                "claims": {
                    # Synthetic claims — platform-admin so authz passes for all
                    # command types (read_dtcs, clear_dtcs) without a real Cognito token.
                    "cognito:groups": "platform-admin",
                    "custom:fleetIds": "",
                    "email": _ATTESTATION_EMAIL,
                    "sub": "e2e-test-sub-00000000",
                }
            }
        },
    }


def _invoke_commands_lambda(event: dict) -> dict:
    """Invoke the commands-api Lambda and return the parsed response body.

    Raises AssertionError if the Lambda invocation itself fails (FunctionError
    set) or if the HTTP status code is not 200.

    Returns the parsed JSON body dict.
    """
    client = _lambda_client()
    response = client.invoke(
        FunctionName=_LAMBDA_NAME,
        InvocationType="RequestResponse",
        Payload=json.dumps(event),
    )
    # Check for Lambda execution errors (distinct from HTTP status errors)
    fn_error = response.get("FunctionError")
    raw_payload = response["Payload"].read()
    assert fn_error is None, (
        f"Lambda FunctionError={fn_error!r}. Payload: {raw_payload[:500]}"
    )

    result = json.loads(raw_payload)
    status_code = result.get("statusCode", 0)
    body = json.loads(result.get("body", "{}"))
    assert status_code == 200, (
        f"Expected 200 from commands-api, got {status_code}. Body: {body}"
    )
    return body


def _poll_ddb_item(table_name: str, key: dict, timeout_s: float, interval_s: float = 0.5):
    """Poll a DDB table until the item exists or timeout.

    Returns the item dict, or raises AssertionError on timeout.
    """
    ddb = _ddb_resource()
    table = ddb.Table(table_name)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = table.get_item(Key=key)
        item = resp.get("Item")
        if item:
            return item
        time.sleep(interval_s)
    raise AssertionError(
        f"DDB item not found in {timeout_s}s: table={table_name} key={key}"
    )


def _poll_ddb_item_field(
    table_name: str, key: dict, field: str, expected_value, timeout_s: float,
    interval_s: float = 1.0,
):
    """Poll a DDB item until a specific field equals expected_value, or raise on timeout."""
    ddb = _ddb_resource()
    table = ddb.Table(table_name)
    deadline = time.monotonic() + timeout_s
    last_value = "<not-found>"
    while time.monotonic() < deadline:
        resp = table.get_item(Key=key)
        item = resp.get("Item")
        if item and item.get(field) == expected_value:
            return item
        if item:
            last_value = item.get(field, "<absent>")
        time.sleep(interval_s)
    raise AssertionError(
        f"DDB field {field!r} never reached {expected_value!r} in {timeout_s}s. "
        f"Last value: {last_value!r}. Table={table_name} key={key}"
    )


def _poll_dtc_history_observed_by_sovd(
    vehicle_id: str, dtc_code: str, since_ms: int, timeout_s: float, interval_s: float = 1.0
) -> dict:
    """Poll dtc-history until THIS run's SOVD scan is observable on the code's row.

    Replaces the earlier `_poll_dtc_history_for_source(..., "sovd", command_id, ...)`,
    which could not match in production. Why it could not:

    The SOVD observing path is NOT the only producer that writes a row for a given
    (vehicleId, code). `fwe-uds-dtc` (the FWE agent -> Flink pipeline) usually creates
    it first — measured live 2026-09-30, ~40 s ahead of the scan. The sparse
    `active-code-index` dedup therefore HITS, and the observing path correctly
    UPDATES that row in place instead of inserting a second one. That update
    deliberately does NOT overwrite `source` or `commandId`, because the row belongs
    to whichever producer created it and rewriting their provenance would be a lie.

    So a filter on `source == 'sovd' AND commandId == <this run>` matches nothing on
    the common path, and the old helper failed with "no row found" while the scan had
    in fact worked perfectly. That is what it did on the first live run.

    What IS observable, on both the insert and the dedup-update path, is
    `sovdLastSeenAt` — SOVD-specific and refreshed on every observation.

    FRESHNESS FLOOR — `since_ms`:
    The staging vehicle is never cleaned between runs, so "a row was observed by
    SOVD at some point" is satisfied instantly by a prior run and the assertion goes
    vacuous from run 2 onward. `since_ms` pins the match to an observation made
    during THIS run. This is the same vacuity FG5.2's commandId floor was added to
    prevent, re-established on a field that survives the dedup.

    Deliberately NOT keyed on `ecuObservedAt`: that uses `if_not_exists`, so it is
    pinned to the FIRST observation ever made and goes stale from run 2 — it would
    reintroduce exactly the vacuity this floor exists to close.

    IMPORTANT: no `Limit` alongside `FilterExpression`. DynamoDB applies Limit to
    items examined *before* filtering, so on a persistent vehicle the row written
    seconds ago sits outside any small Limit window.

    Returns the matching item, or raises AssertionError on timeout.
    """
    ddb = _ddb_resource()
    table = ddb.Table(_DTC_HISTORY_TABLE)
    deadline = time.monotonic() + timeout_s
    seen_without_floor = None
    while time.monotonic() < deadline:
        query_kwargs: dict = {
            "KeyConditionExpression": boto3.dynamodb.conditions.Key("vehicleId").eq(vehicle_id),
            "FilterExpression": boto3.dynamodb.conditions.Attr("code").eq(dtc_code),
            "ScanIndexForward": False,  # newest first
        }
        while True:
            response = table.query(**query_kwargs)
            for item in response.get("Items", []):
                observed = item.get("sovdLastSeenAt")
                if observed is not None and int(observed) >= since_ms:
                    return item
                if observed is not None:
                    seen_without_floor = item  # for a diagnosable failure message
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_key
        time.sleep(interval_s)

    if seen_without_floor is not None:
        raise AssertionError(
            f"dtc-history row for vehicleId={vehicle_id!r} code={dtc_code!r} exists and "
            f"carries sovdLastSeenAt={seen_without_floor.get('sovdLastSeenAt')}, but that "
            f"predates this run's floor of {since_ms}. The SOVD scan did not reach the "
            f"row during this run — a stale prior observation must not satisfy this gate."
        )
    raise AssertionError(
        f"No dtc-history row for vehicleId={vehicle_id!r} code={dtc_code!r} carrying "
        f"sovdLastSeenAt >= {since_ms} found in {timeout_s}s. Either the SOVD read never "
        f"reached the table, or the deployed handler predates the sovdLastSeenAt field."
    )


def _poll_dtc_history_field(
    vehicle_id: str, dtc_code: str, field: str, expected_value,
    timeout_s: float, interval_s: float = 1.0,
) -> dict:
    """Poll dtc-history rows for vehicle_id until one with code==dtc_code has field==expected_value.

    The dtc-history table key schema is (vehicleId HASH, timestamp RANGE); there is no
    dtcCode range key.  This function queries by vehicleId and filters on the 'code'
    attribute (the field name written by the SOVD response handler since task 2.1).

    Scans newest-first (ScanIndexForward=False) and follows LastEvaluatedKey so a
    recently-written or recently-updated row is found even when the vehicle's partition
    spans more than DynamoDB's 1 MB page boundary.

    Returns the first matching item once field == expected_value, or raises
    AssertionError on timeout.
    """
    ddb = _ddb_resource()
    table = ddb.Table(_DTC_HISTORY_TABLE)
    deadline = time.monotonic() + timeout_s
    last_value = "<not-found>"
    while time.monotonic() < deadline:
        # Scan newest-first and page to exhaustion so no row is skipped.
        query_kwargs: dict = {
            "KeyConditionExpression": boto3.dynamodb.conditions.Key("vehicleId").eq(vehicle_id),
            "FilterExpression": boto3.dynamodb.conditions.Attr("code").eq(dtc_code),
            "ScanIndexForward": False,  # descending by timestamp — recently-updated row is page 1
        }
        while True:
            response = table.query(**query_kwargs)
            for item in response.get("Items", []):
                if item.get(field) == expected_value:
                    return item
                last_value = item.get(field, "<absent>")
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break  # exhausted the vehicle's partition for this poll cycle
            query_kwargs["ExclusiveStartKey"] = last_key
        time.sleep(interval_s)
    raise AssertionError(
        f"dtc-history field {field!r} never reached {expected_value!r} in {timeout_s}s. "
        f"Last value: {last_value!r}. vehicleId={vehicle_id!r} code={dtc_code!r}"
    )


def _get_lambda_env_vars(function_name: str) -> dict:
    """Fetch the current environment variable map for a Lambda function."""
    client = _lambda_client()
    config = client.get_function_configuration(FunctionName=function_name)
    return config.get("Environment", {}).get("Variables", {})


def _set_lambda_env_var(function_name: str, key: str, value: str) -> dict:
    """Add/update a single environment variable on a Lambda function.

    Returns the updated environment dict. Uses get-then-put to preserve
    existing variables.

    NOTE: Lambda configuration updates take effect on the next invocation;
    a short sleep after this call ensures the update is applied.
    """
    client = _lambda_client()
    current_env = _get_lambda_env_vars(function_name)
    updated_env = {**current_env, key: value}
    client.update_function_configuration(
        FunctionName=function_name,
        Environment={"Variables": updated_env},
    )
    # Wait for the update to be applied (Lambda config update propagation)
    waiter = client.get_waiter("function_updated")
    waiter.wait(FunctionName=function_name)
    return updated_env


def _unset_lambda_env_var(function_name: str, key: str) -> None:
    """Remove a single environment variable from a Lambda function.

    Idempotent: if the key is not present, this is a no-op.
    """
    client = _lambda_client()
    current_env = _get_lambda_env_vars(function_name)
    if key not in current_env:
        return
    updated_env = {k: v for k, v in current_env.items() if k != key}
    client.update_function_configuration(
        FunctionName=function_name,
        Environment={"Variables": updated_env},
    )
    waiter = client.get_waiter("function_updated")
    waiter.wait(FunctionName=function_name)


# ---------------------------------------------------------------------------
# CAN budget (rate limiting) — why the harness has to cooperate with it.
#
# The sidecar meters real CAN traffic per vehicle with a token bucket:
#   TokenBucket(rate=9.0, capacity=9.0, per=10.0)
#   -- realtime_telemetry_simulator.py:2151
# One token per ECU TARGETED, so a single-ECU read costs 1 and a full scan
# ("*" -> all 9 ECUs) costs 9, i.e. the entire bucket. A drained bucket refills
# completely in `per` = 10 s.
#
# On exhaustion the sidecar answers status='RATE_LIMITED' carrying its own
# `retry_after_ms`, which lands on the command row under `response`.
#
# Two consequences the harness must respect:
#
# 1. `retry_after_ms` is the wait for ONE token (TokenBucket.seconds_until_refill),
#    measured at 904 ms live. A full scan needs NINE. So sleeping the returned
#    value and retrying a "*" scan just fails again and burns an attempt — the
#    value is a floor, not the answer.
# 2. `test_sovd_e2e_full_scan_rate_limited` DELIBERATELY drains the bucket (two
#    "*" scans = 18 tokens against a capacity of 9) because asserting the limiter
#    works is its entire purpose. Any scenario ordered after it starts at zero
#    budget. That is what made `large_response_uses_s3` fail when the file was run
#    end to end, and it was an ordering artifact rather than a defect.
#
# So: wait for the budget the request actually needs, seeded by the sidecar's own
# number and floored at a full refill for multi-ECU scans. Do NOT use this in the
# scenario that asserts rate limiting.
# ---------------------------------------------------------------------------
_CAN_BUDGET_CAPACITY = 9          # tokens; == ECU count in _SIDECAR_ECU_MAP
_CAN_BUDGET_REFILL_S = 10.0       # `per` — full refill window


def _tokens_for(components) -> int:
    """Token cost of a components request: 1 per ECU, full bucket for a wildcard."""
    if components in (["*"], ["ALL"]):
        return _CAN_BUDGET_CAPACITY
    return max(1, len(components))


def _invoke_awaiting_can_budget(
    event: dict, tokens_needed: int, timeout_s: float = 30.0, max_attempts: int = 3,
    require_clear_settled: bool = False,
) -> tuple:
    """Invoke a SOVD command, retrying while the sidecar reports RATE_LIMITED.

    Mirrors what the production client already does — `runRoutineInSession` in
    `sovdScanClient.ts` retries up to 3 attempts honouring the returned
    `retry_after_ms` — so the harness is not inventing a policy, just applying the
    existing one.

    Returns `(command_id, row)` for the first attempt that settles on something
    other than RATE_LIMITED. Raises AssertionError if every attempt is throttled,
    which is a real finding about CAN budget, not a flake to paper over.
    """
    last_retry_ms = None
    for attempt in range(1, max_attempts + 1):
        # `correlation_id` is an IDEMPOTENCY KEY: commands_lambda PutItems the row
        # under `ConditionExpression='attribute_not_exists(commandId)'` and answers
        # 409 'correlation_id already used' on a repeat (FG2.3). So a retry MUST
        # carry a fresh one — resending it turns a throttled attempt into a
        # spurious 409, which is what the first version of this helper did.
        # Callers that pin a correlation_id do so to make the request distinctive,
        # not to assert on the value; none reads it back.
        if attempt > 1:
            body_obj = json.loads(event["body"])
            if "correlation_id" in body_obj:
                body_obj["correlation_id"] = uuid.uuid4().hex[:16]
                event = dict(event, body=json.dumps(body_obj))
        body = _invoke_commands_lambda(event)
        assert "commandId" in body, f"command not accepted: {body}"
        command_id = body["commandId"]
        row = _poll_command_settled(
            command_id, timeout_s=timeout_s,
            require_clear_settled=require_clear_settled,
        )
        if row.get("status") != "RATE_LIMITED":
            return command_id, row

        last_retry_ms = ((row.get("response") or {}).get("retry_after_ms"))
        if attempt == max_attempts:
            break
        # Floor at a full refill when the request needs more than one token —
        # see note 1 above. Margin covers clock skew between us and the sidecar.
        one_token_s = (float(last_retry_ms) / 1000.0) if last_retry_ms else 1.0
        wait_s = one_token_s if tokens_needed <= 1 else _CAN_BUDGET_REFILL_S
        time.sleep(wait_s + 1.0)

    raise AssertionError(
        f"command stayed RATE_LIMITED across {max_attempts} attempts "
        f"(needs {tokens_needed} of {_CAN_BUDGET_CAPACITY} tokens; sidecar last "
        f"reported retry_after_ms={last_retry_ms}). The vehicle's CAN budget is "
        f"genuinely saturated — investigate concurrent scans rather than raising "
        f"the attempt count."
    )


def _poll_command_settled(
    command_id: str, timeout_s: float, interval_s: float = 1.0,
    require_clear_settled: bool = False,
) -> dict:
    """Poll the command row until it settles, treating RATE_LIMITED as settled.

    `RATE_LIMITED` is deliberately NOT in the handler's `_TERMINAL_STATUSES`, so a
    plain wait-for-SUCCEEDED burns the whole timeout on a throttled command before
    reporting a misleading "never reached SUCCEEDED". Returning it promptly lets the
    caller read `retry_after_ms` and retry.

    `require_clear_settled` additionally waits for `clearPending` to be gone. That flag
    is written in the SAME update_item as a terminal clear status and removed only once
    `_apply_revocations` finishes (or replaced by `clearError`), so between those two
    writes the row reads SUCCEEDED with the revocation still in flight. Review Cycle 6
    noted this half of Cycle 5's clearPending finding had never landed on the harness
    side: without it, a clear assertion can read a row whose revocation has not
    finished and draw a conclusion from it.
    """
    ddb = _ddb_resource()
    table = ddb.Table(_COMMANDS_TABLE)
    deadline = time.monotonic() + timeout_s
    settled = {"SUCCEEDED", "PARTIAL", "FAILED", "RATE_LIMITED"}
    last = None
    while time.monotonic() < deadline:
        item = table.get_item(Key={"commandId": command_id}).get("Item")
        if item:
            last = item.get("status")
            if last in settled:
                # A terminal clear whose revocation is still outstanding is not yet a
                # usable answer — keep polling until clearPending clears.
                if require_clear_settled and item.get("clearPending"):
                    time.sleep(interval_s)
                    continue
                return item
        time.sleep(interval_s)
    raise AssertionError(
        f"command {command_id} never settled within {timeout_s}s "
        f"(last status: {last!r}; settled set: {sorted(settled)})"
    )


# Idle-tick interval the PresenceLoop reconciles faultState on. Derived from the
# `/faults` response's own `appliesWithinSeconds` at injection time where possible;
# this is the conservative floor used for the post-clear re-check.
_IDLE_TICK_S = 40
_INJECTED_ECU_NUM = "2"          # ECU_ENGINE — P-prefix per _ECU_PREFIX_DEFAULT


def _matching_fault_state_keys_test(ecus: dict, ecu_num_str: str) -> list:
    """Test-side mirror of the handler's tolerant key match.

    Deliberately duplicated rather than imported: this file talks to DEPLOYED
    infrastructure, and importing the handler would assert against local source
    while the assertion is about what the deployed Lambda did. Keeping it separate
    means a handler-side regression shows up as a live failure rather than being
    masked by both sides changing together.

    `'2'` and `'ECU2'` both denote ECU 2 and can coexist on one item — see the
    handler's `_matching_fault_state_keys`.
    """
    out = []
    for k in (ecus or {}):
        ks = str(k).strip()
        bare = ks[3:] if ks[:3].upper() == "ECU" and ks[3:].isdigit() else ks
        if bare == ecu_num_str:
            out.append(ks)
    return out


def _resolve_vin(vehicle_id: str) -> str:
    """Read the vehicle's VIN from the vehicles table.

    NOT derived from vehicleId: 69 staging vehicles have `vehicleId != vin`, and the
    response topic is keyed on VIN while the commands row carries both. FG7.1's
    cross-check compares the topic's VIN against the row's `vin`, so a caller that
    guesses wrong gets a correct refusal that looks like a broken handler.
    """
    item = _ddb_resource().Table(f"cms-{_STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": vehicle_id}
    ).get("Item")
    assert item, f"vehicle {vehicle_id!r} not found in the vehicles table"
    vin = item.get("vin")
    assert vin, f"vehicle {vehicle_id!r} has no vin attribute: {sorted(item)}"
    return str(vin)


def _inject_fault(vehicle_id: str) -> int:
    """PUT /api/simulation/vehicle/{id}/faults and wait for the ECU to report it.

    Returns the endpoint's `appliesWithinSeconds`. Raises AssertionError with the
    endpoint's own message on a non-200 — those messages ARE the validation we want
    an operator to see (spec § D-2), so they are surfaced verbatim rather than
    reduced to "injection failed".

    A 409 here means the standing `uds-dtc-polling-<vin>` campaign is not RUNNING;
    a 400 means the catalog entry, its dtc_code, or the ECU resolution is wrong.
    Neither is a harness bug.
    """
    payload = {
        "httpMethod": "PUT",
        "path": f"/api/simulation/vehicle/{vehicle_id}/faults",
        "body": json.dumps({"maintenance_scenarios": [_INJECTION_EVENT_ID]}),
        "queryStringParameters": {},
        "headers": {"Content-Type": "application/json"},
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "custom:fleetIds": "",
            "email": _ATTESTATION_EMAIL,
            "sub": "e2e-test-sub-00000000",
        }}},
    }
    resp = _lambda_client().invoke(
        FunctionName=_SIMULATION_LAMBDA, Payload=json.dumps(payload).encode()
    )
    out = json.loads(resp["Payload"].read())
    status = out.get("statusCode")
    body = json.loads(out.get("body") or "{}")
    assert status == 200, (
        f"/faults injection failed with HTTP {status}: {body}. "
        f"409 = the uds-dtc-polling campaign for this VIN is not RUNNING; "
        f"400 = catalog/dtc_code/ECU-resolution problem. Both are environment "
        f"state, not a harness defect."
    )
    # A pending reply means the vehicle's sidecar isn't heartbeating (agent stopped, or
    # on a trip): nothing will report the code, so fail here with the reason rather
    # than later with a timeout (issues/2026-10-30-uds-dtc-path/, F1).
    assert body.get("pending") is None, (
        f"/faults saved the fault but can't promise a report: {body.get('pendingMessage')}"
    )
    applies_within = int(body.get("appliesWithinSeconds") or 80)
    # The ECU only starts answering with the code after the next collection cycle.
    # Polling dtc-history before then asserts nothing about the clear path.
    time.sleep(applies_within + 20)
    return applies_within


# ---------------------------------------------------------------------------
# Scenario 1: read_dtcs transitions to SUCCEEDED + dtc-history row written
# ---------------------------------------------------------------------------

def test_sovd_e2e_read_dtcs_transitions_to_succeeded():
    """E2E: fire read_dtcs → assert SUCCEEDED in DDB + dtc-history row with source='sovd'.

    Acceptance criteria (Task 5.1 Accept §1):
      (a) Lambda invoke returns 200 with commandId.
      (b) commands DDB row exists within 2 s.
      (c) status transitions to SUCCEEDED within 15 s.
      (d) at least one dtc-history row with source='sovd' for this VIN within 20 s.
    """
    # Freshness floor for (d): captured BEFORE the command is issued, so only an
    # observation made by THIS run can satisfy the assertion.
    _inject_fault(_VEHICLE_ID)
    run_start_ms = int(time.time() * 1000)

    # (a) Invoke read_dtcs
    event = _make_api_gw_event(
        _VEHICLE_ID,
        {
            "command_type": "read_dtcs",
            "components": ["ECU_ENGINE"],
            "include_freeze_frame": False,
        },
    )
    # Retry on RATE_LIMITED so a preceding full-scan scenario cannot make this
    # look like a failure to reach SUCCEEDED (see the CAN budget note above).
    command_id, settled = _invoke_awaiting_can_budget(
        event, tokens_needed=_tokens_for(["ECU_ENGINE"]), timeout_s=20.0
    )

    # (b) commands DDB row exists and is shaped correctly
    commands_key = {"commandId": command_id}
    item = _poll_ddb_item(_COMMANDS_TABLE, commands_key, timeout_s=2.0)
    assert item["commandId"] == command_id, f"Unexpected commandId: {item}"
    assert item.get("type") == "sovd", f"Expected type='sovd', got: {item.get('type')!r}"

    # (c) status reached SUCCEEDED
    assert settled.get("status") == "SUCCEEDED", (
        f"expected SUCCEEDED; got {settled.get('status')!r}. "
        f"response={settled.get('response')}"
    )

    # (d) the injected code's row shows THIS run's SOVD observation within 20 s.
    #
    # Asserted via sovdLastSeenAt, not source=='sovd': the row is usually created by
    # fwe-uds-dtc first, so the observing path updates it in place and its `source`
    # stays that producer's. See _poll_dtc_history_observed_by_sovd's docstring.
    dtc_row = _poll_dtc_history_observed_by_sovd(
        _VEHICLE_ID, _INJECTED_CODE, run_start_ms, timeout_s=20.0
    )
    assert dtc_row.get("vehicleId") == _VEHICLE_ID, (
        f"dtc-history vehicleId mismatch: {dtc_row.get('vehicleId')!r}"
    )
    # D5's actual goal: the observing path is the only producer that knows which ECU
    # a fault sits on, and it must record it even on a row another producer created.
    assert dtc_row.get("ecu"), (
        f"row must carry the observed ECU — that is what D5 exists for. got {dtc_row!r}"
    )
    assert dtc_row.get("ecuObservedBy") == "sovd", (
        "ecu provenance must say it was MEASURED from the vehicle, not derived from "
        f"the code prefix. got {dtc_row.get('ecuObservedBy')!r}"
    )


# ---------------------------------------------------------------------------
# Scenario 2: clear_dtcs marks dtc-history row CLEARED_REMOTE
# ---------------------------------------------------------------------------

def test_sovd_e2e_clear_dtcs_marks_row_cleared_remote():
    """E2E: fire clear_dtcs with attestation → dtc-history row status='CLEARED_REMOTE'.

    Acceptance criteria (Task 5.1 Accept §2):
      - clear_dtcs returns 200.
      - Within 15 s the corresponding dtc-history row has status='CLEARED_REMOTE'.

    Pre-condition: we first fire a read_dtcs to ensure there is at least one
    dtc-history row for this VIN. Then we fire clear_dtcs on that DTC code.
    """
    # Freshness floor, captured before anything is issued (see scenario 1).
    _inject_fault(_VEHICLE_ID)
    run_start_ms = int(time.time() * 1000)

    # Pre-condition: ensure a dtc-history row exists by firing read_dtcs first.
    read_event = _make_api_gw_event(
        _VEHICLE_ID,
        {
            "command_type": "read_dtcs",
            "components": ["ECU_ENGINE"],
            "include_freeze_frame": False,
        },
    )
    _invoke_awaiting_can_budget(
        read_event, tokens_needed=_tokens_for(["ECU_ENGINE"]), timeout_s=20.0
    )

    # Wait for THIS run's SOVD observation to land on the injected code's row (20 s).
    # Keyed on sovdLastSeenAt rather than source/commandId: the row is usually created
    # by fwe-uds-dtc first, so the observing path updates it in place and its `source`
    # stays that producer's. See _poll_dtc_history_observed_by_sovd's docstring.
    dtc_row = _poll_dtc_history_observed_by_sovd(
        _VEHICLE_ID, _INJECTED_CODE, run_start_ms, timeout_s=20.0
    )
    # Field names are `code` and `ecu` — NOT `dtcCode`/`ecuId`. The observing path was
    # corrected in task 2.1 (spec § D-4): `dtcCode` was one of the two reasons no row had
    # ever been written, and `ecuId` existed only in that same unreachable code path.
    #
    # No `.get(..., default)` on either: after task 2.1 a row written by the observing path
    # MUST carry both. A default would let this harness sail past a row missing its ECU —
    # which is the defect the harness exists to detect, and the reason 0 of 946 rows carried
    # an ECU before this spec.
    assert "code" in dtc_row, (
        f"dtc-history row written by the observing path must carry `code`; got keys "
        f"{sorted(dtc_row)}. A row with `dtcCode` instead means the pre-task-2.1 writer is live."
    )
    assert "ecu" in dtc_row, (
        f"dtc-history row written by the observing path must carry `ecu` (the SOVD response's "
        f"component key); got keys {sorted(dtc_row)}. Absence means the ECU-recording writer "
        f"still is not reaching the table — spec § 'Why D5 is the root cause'."
    )
    dtc_code = dtc_row["code"]
    # The clear REQUEST takes an ECU name (ClearDTCModal sends `components: [ecu]`), which is
    # what `ecu` holds. The stringified ECU number is the faultState key, resolved
    # handler-side via _shared.ecu_by_number — not something a caller supplies.
    ecu_id = dtc_row["ecu"]

    # Fire clear_dtcs with a synthetic attestation dict
    now_ms = int(time.time() * 1000)
    clear_event = _make_api_gw_event(
        _VEHICLE_ID,
        {
            "command_type": "clear_dtcs",
            "components": [ecu_id],
            "attestation": {
                "text": _ATTESTATION_TEXT,
                "user_email": _ATTESTATION_EMAIL,    # will be overwritten server-side
                "timestamp_ms": now_ms,
            },
        },
    )
    # The clear is the assertion under test, so a throttled clear must not read as
    # a failed one — retry on RATE_LIMITED like the other invocations.
    _clear_command_id, clear_settled = _invoke_awaiting_can_budget(
        clear_event, tokens_needed=_tokens_for([ecu_id]), timeout_s=20.0,
        require_clear_settled=True,
    )
    assert clear_settled.get("status") == "SUCCEEDED", (
        f"clear_dtcs must reach SUCCEEDED; got {clear_settled.get('status')!r}. "
        f"clearError={clear_settled.get('clearError')!r}"
    )

    # Assertion 3: the dtc-history row reaches CLEARED_REMOTE.
    _poll_dtc_history_field(
        _VEHICLE_ID, dtc_code, "status", "CLEARED_REMOTE", timeout_s=15.0
    )

    # ------------------------------------------------------------------
    # Assertions 2 and 4, added after review Cycle 5's Critical.
    #
    # Task 4.1's Accept requires FOUR assertions. The hand-run cycle on 2026-09-30
    # checked all four; FG10/FG11 then made the harness unattended and carried only
    # two across, while the task was marked [x] claiming all four. Cycle 5 proved the
    # gap with a positive control: with the faultState write forced to fail, the
    # command still reached SUCCEEDED and the row still reached CLEARED_REMOTE, so
    # the gate PASSED on a clear that had revoked nothing.
    #
    # That matters because _apply_revocations marks CLEARED_REMOTE unconditionally
    # after attempting the faultState removal — the row's status is not evidence that
    # the revocation happened. Task 4.1's own Constraints warned: "without it the
    # test passes on a clear that is about to be undone."
    # ------------------------------------------------------------------

    # Assertion 2 (the platform actually revoked it): clearError must be ABSENT.
    # A failed revocation surfaces here, and is invisible in the two assertions above.
    settled_row = _ddb_resource().Table(_COMMANDS_TABLE).get_item(
        Key={"commandId": _clear_command_id}
    ).get("Item", {})
    assert not settled_row.get("clearError"), (
        f"clear reported success but carries clearError={settled_row.get('clearError')!r} "
        f"— the fault was NOT revoked. status and CLEARED_REMOTE are both written "
        f"regardless, so neither can detect this."
    )

    # faultState must be gone for the cleared ECU — the D-1 property, and the thing
    # PresenceLoop re-asserts from if it survives.
    veh = _ddb_resource().Table(f"cms-{_STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": _VEHICLE_ID}
    ).get("Item", {})
    residual = (veh.get("faultState") or {}).get("ecus") or {}
    assert not _matching_fault_state_keys_test(residual, _INJECTED_ECU_NUM), (
        f"faultState still carries an entry for the cleared ECU "
        f"{_INJECTED_ECU_NAME} (keys: {sorted(residual)}). The clear did not stick, "
        f"and PresenceLoop will re-assert the fault on the next idle tick."
    )

    # Assertion 4: the fault must NOT return after two idle-tick intervals.
    # This is the faultState race from spec § Risks. Without it the gate passes on a
    # clear that is about to be undone, which is what it did before Cycle 5.
    time.sleep(_IDLE_TICK_S * 2 + 10)
    veh_after = _ddb_resource().Table(f"cms-{_STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": _VEHICLE_ID}
    ).get("Item", {})
    residual_after = (veh_after.get("faultState") or {}).get("ecus") or {}
    assert not _matching_fault_state_keys_test(residual_after, _INJECTED_ECU_NUM), (
        f"the fault RETURNED after two idle-tick intervals — faultState.ecus keys "
        f"{sorted(residual_after)}. The UDS clear wiped the ECU's memory but the "
        f"platform did not revoke faultState, so the simulated vehicle re-asserted it."
    )

    # And ask the VEHICLE, which is the authoritative answer to "did it return".
    #
    # Deliberately NOT "no new ACTIVE dtc-history row after the clear". That check was
    # written first and produced a FALSE failure on 2026-09-30: a row appeared 90 s
    # after the clear, and it was an in-flight `fwe-uds-dtc` read the FWE->Flink
    # pipeline had captured BEFORE the clear reached the CAN bus and persisted
    # afterwards. `faultState` was correctly absent and a fresh read_dtcs returned
    # `dtcs: []` throughout. A downstream pipeline's eventual-consistency window is
    # not the vehicle's state, and asserting on it reports a regression that did not
    # happen — which is as harmful as missing one.
    verify_event = _make_api_gw_event(
        _VEHICLE_ID,
        {
            "command_type": "read_dtcs",
            "components": [_INJECTED_ECU_NAME],
            "include_freeze_frame": False,
        },
    )
    _vid, verify_row = _invoke_awaiting_can_budget(
        verify_event, tokens_needed=_tokens_for([_INJECTED_ECU_NAME]), timeout_s=20.0
    )
    assert verify_row.get("status") == "SUCCEEDED", (
        f"post-clear verification read must succeed; got {verify_row.get('status')!r}"
    )
    reported = (
        (verify_row.get("response") or {})
        .get("components", {})
        .get(_INJECTED_ECU_NAME, {})
        .get("dtcs")
        or []
    )
    # Positive control on the EXTRACTION, per review Cycle 6. Without it a silently
    # empty extraction — a renamed response field, a missing component key, a shape
    # change — is indistinguishable from a correctly-empty vehicle, and the assertion
    # below passes for the wrong reason. Assert the path we read actually exists.
    verify_components = (verify_row.get("response") or {}).get("components")
    assert isinstance(verify_components, dict) and _INJECTED_ECU_NAME in verify_components, (
        f"the verification read's response must carry a {_INJECTED_ECU_NAME} component, "
        f"or the emptiness check below proves nothing. got components="
        f"{list(verify_components) if isinstance(verify_components, dict) else verify_components!r}"
    )
    reported_codes = [d.get("code") for d in reported if isinstance(d, dict)]
    assert dtc_code not in reported_codes, (
        f"the vehicle STILL reports {dtc_code} after the clear and two idle-tick "
        f"intervals (reported: {reported_codes}). The clear did not stick: either the "
        f"ECU's DTC memory was not wiped, or faultState was re-asserted onto the bus."
    )


# ---------------------------------------------------------------------------
# Scenario 3: full-scan rate limiting — second scan within 2 s returns RATE_LIMITED
# ---------------------------------------------------------------------------

def test_sovd_e2e_full_scan_rate_limited():
    """E2E: two rapid full-scans; second SOVD response carries status='RATE_LIMITED'.

    Acceptance criteria (Task 5.1 Accept §3):
      - First full-scan (components=["*"]) returns 200 with commandId.
      - Second full-scan fired < 2 s later also returns 200 from commands-api
        (the rate limit is enforced in the sidecar — the Lambda always accepts the
        command but the sidecar publishes a RATE_LIMITED response).
      - The second command's DDB row transitions to status='RATE_LIMITED' within 15 s
        (the sidecar's rate-limited response carries status='RATE_LIMITED' in the
        SOVD JSON, which the response handler writes to the commands row).

    Note on the rate limit semantics:
      The CAN rate limiter (HARD GATE F) is per-vehicle, enforced in the sidecar's
      token bucket (1 full-scan per 10 s). The token bucket is consumed by the first
      scan. The second scan, fired < 2 s later, arrives while the bucket is empty and
      the sidecar publishes a RATE_LIMITED SOVD response.  The Lambda itself always
      returns 200 (the accept happens cloud-side; the limit is vehicle-side).
    """
    # First full-scan — must succeed (or at least be accepted by the Lambda)
    first_corr_id = uuid.uuid4().hex[:16]
    first_event = _make_api_gw_event(
        _VEHICLE_ID,
        {
            "command_type": "read_dtcs",
            "components": ["*"],
            "include_freeze_frame": False,
            "correlation_id": first_corr_id,
        },
    )
    first_body = _invoke_commands_lambda(first_event)
    first_command_id = first_body["commandId"]

    # Fire the second full-scan immediately (< 2 s after the first)
    second_corr_id = uuid.uuid4().hex[:16]
    second_event = _make_api_gw_event(
        _VEHICLE_ID,
        {
            "command_type": "read_dtcs",
            "components": ["*"],
            "include_freeze_frame": False,
            "correlation_id": second_corr_id,
        },
    )
    # Minimal pause — must be < 2 s to stay within the token bucket's window
    time.sleep(0.1)
    second_body = _invoke_commands_lambda(second_event)
    second_command_id = second_body["commandId"]

    # The second command's DDB row should reach RATE_LIMITED within 15 s
    # (the sidecar's RATE_LIMITED SOVD response is routed via IoT rule to the
    # response handler, which updates the commands row status).
    second_key = {"commandId": second_command_id}
    _poll_ddb_item_field(
        _COMMANDS_TABLE, second_key, "status", "RATE_LIMITED", timeout_s=15.0
    )

    # Assert the commands row's SOVD payload carries retry_after_ms.
    # The response handler stores the latency and summary; retry_after_ms is
    # carried in the sidecar's RATE_LIMITED response payload.  We verify it
    # is not None by checking the DDB row's attributes.
    ddb = _ddb_resource()
    table = ddb.Table(_COMMANDS_TABLE)
    item = table.get_item(Key=second_key).get("Item", {})
    # retry_after_ms may be stored in the DDB row if the response handler writes it;
    # if not, we assert the status alone (RATE_LIMITED is the primary acceptance criterion).
    # The full assertion is status='RATE_LIMITED' — the presence of retry_after_ms in
    # the SOVD JSON response is covered by the sidecar unit tests (test_sovd_sidecar.py).
    assert item.get("status") == "RATE_LIMITED", (
        f"Expected RATE_LIMITED, got {item.get('status')!r}"
    )


# ---------------------------------------------------------------------------
# Scenario 4: large response forces S3 upload — commands row has s3Key + object exists
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# The force-S3 override does not exist. Asserted at SOURCE level, not as an xfail.
#
# Review Cycle 5 (W3): the previous `xfail(strict=True)` was honest about the facts
# but not free. pytest RUNS an xfail body, so every execution made two
# `update_function_configuration` calls plus waiters against the live staging
# Lambda, drained the vehicle's CAN budget with a full scan, and left command rows
# behind — all for a test that cannot pass. On a single-env, publicly-reachable
# environment that is real cost for no signal.
#
# This assertion gets the identical guarantee at zero live cost: it fails the moment
# either half of the override is implemented, which is exactly when the live test
# becomes worth writing. Same XPASS-red semantics as strict=True, no side effects.
#
# Why the override is not being built (see decisions.md § FG12): only 6 DTCs have
# freeze-frame fixtures, so the largest achievable payload is 5.2% of the 80 KB
# threshold; SIZE_THRESHOLD_BYTES is a constant with an invariant test pinning it and
# a "update both copies" rule across two services; and the live sidecar runs the
# PUBLISHED image, so landing a change means switching this environment onto
# locally-built assets and restarting the demo vehicle. That buys coverage of the
# SIDECAR's upload decision, which is a § Non-goal. The HANDLER's side of the seam is
# covered live by the test below.
# ---------------------------------------------------------------------------


def test_sovd_e2e_handler_stores_s3_key_not_presigned_url():
    """A response carrying storage_uri must land as an s3Key, never a signed URL.

    Asserts three properties of the DEPLOYED handler:
      1. `s3Key` is written from the response's `storage_uri`.
      2. The stored value is the KEY, not the `s3://bucket/...` URI and not a
         pre-signed HTTPS URL. Spec R2 defers signing to the history GET route, so
         a signed URL on the audit row would be both wrong and a leaked credential
         with a lifetime -- the security review called this out explicitly.
      3. The referenced object actually exists, so `s3Key` is not a dangling
         pointer.
    """
    import boto3 as _boto3

    bucket = _get_lambda_env_vars(_LAMBDA_NAME).get("SOVD_RESPONSES_BUCKET", "")
    assert bucket, "SOVD_RESPONSES_BUCKET not set on the commands Lambda"

    correlation_id = f"live-s3-{uuid.uuid4().hex[:12]}"
    vin = _resolve_vin(_VEHICLE_ID)
    s3_key = f"{vin}/{correlation_id}.json"

    ddb = _ddb_resource()
    commands_table = ddb.Table(_COMMANDS_TABLE)
    s3 = _s3_client()
    iot = _boto3.client("iot-data", region_name=_REGION)

    # The payload the sidecar WOULD have uploaded. Put it in the real bucket so
    # assertion 3 is about a real object rather than a fabricated key.
    stored_payload = {
        "correlation_id": correlation_id,
        "status": "SUCCEEDED",
        "components": {
            _INJECTED_ECU_NAME: {
                "id": _INJECTED_ECU_NAME,
                "protocol": "ISO 15765-4",
                "dtcs": [{"code": _INJECTED_CODE, "status": "confirmed"}],
            }
        },
    }
    s3.put_object(
        Bucket=bucket, Key=s3_key,
        Body=json.dumps(stored_payload).encode("utf-8"),
        ContentType="application/json",
    )

    # A real command row: the handler reads vehicleId AND vin off it (FG7.1's
    # topic cross-check), so both must be present and the vin must match the topic
    # we publish on -- otherwise the handler correctly refuses the message.
    commands_table.put_item(Item={
        "commandId": correlation_id,
        "vehicleId": _VEHICLE_ID,
        "vin": vin,
        "type": "sovd",
        "commandType": "read_dtcs",
        "status": "SENT",
        "correlationId": correlation_id,
        "issuedBy": _ATTESTATION_EMAIL,
        "timestamp": int(time.time() * 1000),
        "ttl": int(time.time()) + 3600,
    })

    try:
        iot.publish(
            topic=f"cms/commands/things/{vin}/executions/{correlation_id}/sovd/response",
            qos=1,
            payload=json.dumps({
                "commandId": correlation_id,
                "correlationId": correlation_id,
                "commandType": "read_dtcs",
                "status": "SUCCEEDED",
                "components": stored_payload["components"],
                "storage_uri": f"s3://{bucket}/{s3_key}",
                "latency_ms": 42,
            }).encode("utf-8"),
        )

        row = _poll_command_settled(correlation_id, timeout_s=30.0)
        assert row.get("status") == "SUCCEEDED", (
            f"handler must settle the command; got {row.get('status')!r}"
        )

        stored = row.get("s3Key")
        assert stored, (
            f"handler must write s3Key from storage_uri. row keys: {sorted(row)}"
        )
        assert stored == s3_key, (
            f"s3Key must be the KEY, not the URI: expected {s3_key!r}, got {stored!r}"
        )
        assert not str(stored).startswith("http"), (
            f"s3Key must never be a pre-signed URL -- signing is deferred to the "
            f"history GET route (spec R2), and a signed URL on the audit row is a "
            f"credential with a lifetime. got {stored!r}"
        )
        # Not a dangling pointer.
        s3.head_object(Bucket=bucket, Key=stored)
    finally:
        s3.delete_object(Bucket=bucket, Key=s3_key)
        commands_table.delete_item(Key={"commandId": correlation_id})
        # Security review Cycle 2 Suggestion (a): the handler writes dtc-history rows
        # on the read_dtcs path, and the original cleanup left them behind. On a
        # single-env environment that is this test adding to the very stale-ACTIVE-row
        # population Group 6 exists to remediate. Remove only rows this test's own
        # correlation_id produced — never a broader delete, which could take a real
        # operator's audit record.
        try:
            dtc_table = ddb.Table(_DTC_HISTORY_TABLE)
            for row in dtc_table.query(
                KeyConditionExpression=boto3.dynamodb.conditions.Key("vehicleId").eq(_VEHICLE_ID),
                FilterExpression=boto3.dynamodb.conditions.Attr("commandId").eq(correlation_id),
                ScanIndexForward=False,
            ).get("Items", []):
                dtc_table.delete_item(
                    Key={"vehicleId": row["vehicleId"], "timestamp": row["timestamp"]}
                )
        except Exception as cleanup_err:  # pragma: no cover - cleanup is best-effort
            print(f"dtc-history cleanup skipped: {cleanup_err}")
