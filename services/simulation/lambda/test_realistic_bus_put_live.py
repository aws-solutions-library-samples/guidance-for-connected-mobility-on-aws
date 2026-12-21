"""Live-verification for the realistic-bus PUT fix.

Issue: 2026-12-10-a1b-sim-put-resource-client-double-wrap

A stubbed boto3 client cannot show the ``Type mismatch for key settingId
expected: S actual: M`` ValidationError this fix targets — the mismatch only
appears when the DynamoDB service receives a double-wrapped AttributeValue,
and only real DynamoDB validates key types. This test reproduces the failure
and the fix side by side against the real ``cms-{stage}-simulation-settings``
table.

Run from ``services/``:

    LIVE_TESTS=1 AWS_REGION=us-west-2 DEPLOYMENT_STAGE=staging \\
        ../.venv/bin/python -m pytest -s -v \\
        simulation/lambda/test_realistic_bus_put_live.py

Skipped by default. Writes a scratch pair of rows (unique ``settingId`` per
run) to the real settings table. The table's resource policy denies
``DeleteItem`` for every principal, so the scratch rows are never deleted
and persist as audit history. Each run picks a fresh ``settingId`` so runs
don't collide.
"""
from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("LIVE_TESTS") != "1",
    reason="live writes: set LIVE_TESTS=1",
)

_HERE = os.path.dirname(os.path.abspath(__file__))
_SVC_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_SHARED = os.path.join(_SVC_ROOT, "services", "_shared")
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)

import sim_realistic_bus as mod  # noqa: E402

_STAGE = os.environ.get("DEPLOYMENT_STAGE", "staging")
_REGION = os.environ.get("AWS_REGION", "us-west-2")
_TABLE = f"cms-{_STAGE}-simulation-settings"


def _tx_items(scratch_setting_id: str) -> list:
    """Return two TransactWriteItems entries for a fresh (``attribute_not_exists``)
    CURRENT put plus its AUDIT#0000000001, same shape ``change_items`` builds
    for the real PUT handler. The scratch settingId keeps real
    ``realistic-bus`` state untouched."""
    original_setting_id = mod.SETTING_ID
    mod.SETTING_ID = scratch_setting_id
    try:
        # Pick an expiresAt a few days out (within MAX_EXPIRY_DAYS) that is
        # also at least one minute in the future; the write-time validator
        # refuses in-past and too-far entries.
        now = datetime.now(timezone.utc)
        exp = (now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return mod.change_items(
            table=_TABLE,
            current=None,
            new_doc={
                "cars": {"MRDN0000000000003": {
                    "enabled": True,
                    "expiresAt": exp,
                }},
                "schemaVersion": 1,
            },
            who={"name": "live-test", "source": "api"},
            note="A1b fix live-test",
            now=now,
        )
    finally:
        mod.SETTING_ID = original_setting_id


def _settings_write_client_from_sim_lambda():
    """Import the Lambda module and return the low-level write client it
    uses for the PUT handler's ``transact_write_items`` call. Mutation gate:
    if someone reverts the PUT handler to ``ddb.meta.client``, this import
    still works, but the client has the DynamoDB serializers registered and
    the live write fails the same way the production bug did."""
    os.environ.setdefault("ECS_CLUSTER", "cms-staging-sim")
    os.environ.setdefault(
        "WORKER_TASK_DEF",
        f"arn:aws:ecs:{_REGION}:000000000000:task-definition/noop:1",
    )
    os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa")
    os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-xxx")
    os.environ.setdefault("SIMULATIONS_TABLE", f"cms-{_STAGE}-sim-simulations")
    os.environ.setdefault("DEPLOYMENT_STAGE", _STAGE)
    os.environ.setdefault("AWS_REGION", _REGION)
    os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
    os.environ.setdefault("FWE_TASK_DEF", "cms-staging-fwe-agent")
    os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-staging-fwe-simulator")
    sim_lambda_dir = os.path.join(_SVC_ROOT, "services", "simulation", "lambda")
    if sim_lambda_dir not in sys.path:
        sys.path.insert(0, sim_lambda_dir)
    import simulation_lambda as sl  # noqa: PLC0415
    return sl._ddb_ll


def test_resource_meta_client_double_wraps_rejected_by_ddb():
    """Pin the production bug: the resource layer's ``.meta.client`` registers
    DynamoDB serializers that wrap already-low-level items a second time, and
    DynamoDB rejects the key with ``Type mismatch for key settingId expected:
    S actual: M``. This test is the mutation gate for the fix — revert the
    PUT handler to ``ddb.meta.client`` and the deployed Lambda surfaces this
    exact error chain.
    """
    import boto3  # noqa: PLC0415

    scratch_id = f"scratch-double-wrap-{uuid.uuid4().hex[:8]}"
    tx = _tx_items(scratch_id)

    ddb_resource = boto3.resource("dynamodb", region_name=_REGION)
    typed_client = ddb_resource.meta.client  # the broken path

    try:
        typed_client.transact_write_items(TransactItems=tx)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        reasons = getattr(exc, "response", {}).get("CancellationReasons", [])
        assert "TransactionCanceledException" in msg, msg
        bad = [r for r in reasons if r.get("Code") == "ValidationError"]
        assert bad, f"expected a ValidationError cancellation reason, got {reasons}"
        assert any("Type mismatch for key settingId" in (r.get("Message") or "")
                   for r in bad), f"unexpected validation message in {reasons}"
        return
    pytest.fail("expected TransactionCanceledException, got success")


def test_non_resource_low_level_client_accepts_low_level_items():
    """Fix side: the simulation Lambda's module-level low-level client
    (``sl._ddb_ll``) sends low-level items intact — the write succeeds and
    writes a CURRENT + AUDIT#0000000001 for the scratch settingId.
    """
    low_level = _settings_write_client_from_sim_lambda()

    scratch_id = f"scratch-ll-ok-{uuid.uuid4().hex[:8]}"
    tx = _tx_items(scratch_id)

    r = low_level.transact_write_items(TransactItems=tx)
    assert r["ResponseMetadata"]["HTTPStatusCode"] == 200

    # Verify the written CURRENT row is actually shaped the way the handler
    # expects (settingId is S, version is N). Re-read with a plain low-level
    # GetItem so the resource layer doesn't hide a type bug.
    import boto3  # noqa: PLC0415

    ll2 = boto3.client("dynamodb", region_name=_REGION)
    got = ll2.get_item(
        TableName=_TABLE,
        Key={"settingId": {"S": scratch_id}, "sk": {"S": "CURRENT"}},
        ConsistentRead=True,
    )
    item = got.get("Item")
    assert item is not None, "scratch CURRENT row not written"
    assert "S" in item["settingId"] and item["settingId"]["S"] == scratch_id
    assert "N" in item["version"] and item["version"]["N"] == "1"


def test_deployed_lambda_put_round_trip_returns_200():
    """End-to-end gate: the deployed sim-api Lambda returns HTTP 200 on PUT
    (not HTTP 500 ``{"reason": "internal"}`` which is what L1 saw at
    2026-12-10T00:38:13Z before the fix).

    Uses the real ``realistic-bus`` settingId and leaves state at a short-
    expiring entry for ``MRDN0000000000003`` (the L1 car X). After this test,
    the L1 script's save-and-restore flow handles the state.
    """
    import boto3  # noqa: PLC0415
    import json  # noqa: PLC0415

    lam = boto3.client("lambda", region_name=_REGION)
    fn = os.environ.get("SIM_API_FN", f"cms-{_STAGE}-simulation-api")
    api_path = "/api/simulation/realistic-bus"
    claims = {
        "cognito:groups": "platform-admin",
        "custom:fleetIds": "",
        "email": "live-test+a1b-fix@script.cms.internal",
        "sub": "script-a1b-fix-live-test",
    }
    req_ctx = {"authorizer": {"claims": claims}}

    def invoke(method: str, body=None):
        ev = {
            "httpMethod": method,
            "path": api_path,
            "resource": api_path,
            "headers": {},
            "queryStringParameters": None,
            "pathParameters": None,
            "body": json.dumps(body) if body is not None else None,
            "requestContext": req_ctx,
        }
        r = lam.invoke(FunctionName=fn, Payload=json.dumps(ev).encode())
        p = json.loads(r["Payload"].read())
        return p.get("statusCode"), json.loads(p.get("body") or "{}")

    code_get, body_get = invoke("GET")
    assert code_get == 200, f"GET returned {code_get}: {body_get}"
    current_version = int(body_get.get("version", 0))

    # Pick an expiresAt ~5 minutes from now so the live state cleans itself up
    # if the subsequent L1 restore doesn't reset the row.
    exp_dt = datetime.now(timezone.utc).replace(microsecond=0)
    from datetime import timedelta  # noqa: PLC0415
    exp_dt = exp_dt + timedelta(minutes=5)
    exp_iso = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    code_put, body_put = invoke("PUT", body={
        "expectedVersion": current_version,
        "note": f"A1b fix live-test (expectedVersion={current_version})",
        "settings": {
            "cars": {"MRDN0000000000003": {"enabled": True, "expiresAt": exp_iso}},
            "schemaVersion": 1,
        },
    })
    # The new client path must not surface as HTTP 500 {"reason": "internal"}.
    assert code_put != 500, f"PUT returned 500 (double-wrap regression?): {body_put}"
    assert code_put == 200, f"PUT returned {code_put}: {body_put}"
