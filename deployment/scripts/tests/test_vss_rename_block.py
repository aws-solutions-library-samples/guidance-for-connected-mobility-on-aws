# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for vss_rename.py --block-api-writes and --unblock-api-writes modes.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D7 "Guards on the
bans", D8, task T3.1 (Group 3B --block/--unblock bullets).

All tests use fake DDB/Lambda/STS clients; no real AWS calls.
No MagicMock.

Mutation proof (run from /tmp/vss-block-mutants/):
1. Principal widened to {"AWS": "*"}
   → test_block_principal_is_specific_role_arn_not_wildcard  FAIL
2. Drop "dynamodb:PutItem" from Action list
   → test_block_policy_denies_all_four_write_actions  FAIL
3. --unblock deletes whole policy without filtering other Sids
   → test_unblock_preserves_other_sids  FAIL
4. Skip audit JSON write
   → test_block_writes_audit_json  FAIL
5. Install readonly_guard on --block-api-writes path
   → test_block_is_not_under_readonly_guard  FAIL
"""
from __future__ import annotations

import json
import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import readonly_guard  # noqa: E402
import vss_rename  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_STAGE = "staging"
_REGION = "us-west-2"
_FUNCTION_NAME = f"cms-{_STAGE}-data-processing-api"
_TABLE_NAME = f"cms-{_STAGE}-decoder-manifest"
_ROLE_ARN = (
    "arn:aws:iam::123456789012:role/"
    "cms-staging-data-processi-DataProcessingAPIServiceR-HWZdRs9AwgkB"
)
_TABLE_ARN = (
    f"arn:aws:dynamodb:us-west-2:123456789012:table/{_TABLE_NAME}"
)
_PRINCIPAL_ARN = "arn:aws:iam::123456789012:user/test-user"
_BLOCK_SID = "VssRenameBlockDataProcessingApiWrites"

_OTHER_SID = "SomeOtherPolicyStatement"
_OTHER_STMT: dict = {
    "Sid": _OTHER_SID,
    "Effect": "Allow",
    "Principal": {"AWS": "arn:aws:iam::123456789012:role/some-other-role"},
    "Action": ["dynamodb:GetItem"],
    "Resource": _TABLE_ARN,
}

_BLOCK_POLICY: dict = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": _BLOCK_SID,
            "Effect": "Deny",
            "Principal": {"AWS": _ROLE_ARN},
            "Action": [
                "dynamodb:PutItem",
                "dynamodb:UpdateItem",
                "dynamodb:DeleteItem",
                "dynamodb:BatchWriteItem",
            ],
            "Resource": _TABLE_ARN,
        }
    ],
}


# ---------------------------------------------------------------------------
# Autouse: tear down process guard after every test
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_process_guard():
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


# ---------------------------------------------------------------------------
# Fake clients
# ---------------------------------------------------------------------------


class _FakeLambdaClient:
    """Fake Lambda client for block/unblock tests."""

    def __init__(
        self,
        role_arn: str | None = _ROLE_ARN,
        *,
        missing: bool = False,
    ):
        self._role_arn = role_arn
        self._missing = missing

    def get_function_configuration(self, FunctionName: str) -> dict:
        if self._missing:
            raise ClientError(
                {
                    "Error": {
                        "Code": "ResourceNotFoundException",
                        "Message": f"Function not found: {FunctionName}",
                    }
                },
                "GetFunctionConfiguration",
            )
        config: dict = {"FunctionName": FunctionName}
        if self._role_arn is not None:
            config["Role"] = self._role_arn
        return config


class _FakeDDBClient:
    """Fake DynamoDB client for block/unblock tests."""

    def __init__(
        self,
        existing_policy: dict | None = None,
        *,
        put_error: ClientError | None = None,
        delete_error: ClientError | None = None,
    ):
        self._existing_policy = existing_policy
        self._put_error = put_error
        self._delete_error = delete_error

        self.put_resource_policy_calls: list[dict] = []
        self.delete_resource_policy_calls: list[dict] = []

    def describe_table(self, TableName: str) -> dict:
        return {
            "Table": {
                "TableArn": _TABLE_ARN,
                "TableName": TableName,
            }
        }

    def get_resource_policy(self, ResourceArn: str) -> dict:
        if self._existing_policy is None:
            raise ClientError(
                {
                    "Error": {
                        "Code": "PolicyNotFoundException",
                        "Message": "No resource-based policy found for the resource.",
                    }
                },
                "GetResourcePolicy",
            )
        return {"Policy": json.dumps(self._existing_policy)}

    def put_resource_policy(self, ResourceArn: str, Policy: str, **kwargs) -> dict:
        if self._put_error is not None:
            raise self._put_error
        self.put_resource_policy_calls.append(
            {"ResourceArn": ResourceArn, "Policy": json.loads(Policy)}
        )
        return {}

    def delete_resource_policy(self, ResourceArn: str, **kwargs) -> dict:
        if self._delete_error is not None:
            raise self._delete_error
        self.delete_resource_policy_calls.append({"ResourceArn": ResourceArn})
        return {}


class _FakeSTSClient:
    def get_caller_identity(self) -> dict:
        return {
            "Arn": _PRINCIPAL_ARN,
            "UserId": "AIDAXYZ123",
            "Account": "123456789012",
        }


class _FakeSession:
    def __init__(
        self,
        ddb: _FakeDDBClient,
        lam: _FakeLambdaClient | None = None,
        sts: _FakeSTSClient | None = None,
    ):
        self._ddb = ddb
        self._lam = lam or _FakeLambdaClient()
        self._sts = sts or _FakeSTSClient()

    def client(self, service_name: str, **kwargs):
        if service_name == "dynamodb":
            return self._ddb
        if service_name == "lambda":
            return self._lam
        if service_name == "sts":
            return self._sts
        raise ValueError(f"unexpected service: {service_name!r}")


# ---------------------------------------------------------------------------
# Convenience runners
# ---------------------------------------------------------------------------


def _run(argv: list[str], *, ddb: _FakeDDBClient | None = None,
         lam: _FakeLambdaClient | None = None,
         sts: _FakeSTSClient | None = None):
    ddb = ddb or _FakeDDBClient()
    session = _FakeSession(ddb, lam or _FakeLambdaClient(), sts or _FakeSTSClient())
    rc = vss_rename.main(argv, session=session)
    return rc, ddb


# ---------------------------------------------------------------------------
# T1: dry run exits 0, no writes (block)
# ---------------------------------------------------------------------------


def test_block_dry_run_exits_0_no_writes():
    """Dry run --block-api-writes (no --yes): exits 0, no PutResourcePolicy."""
    rc, ddb = _run(["--block-api-writes", "--stage", _STAGE, "--region", _REGION])
    assert rc == 0
    assert ddb.put_resource_policy_calls == [], "PutResourcePolicy must not be called in dry run"
    assert ddb.delete_resource_policy_calls == [], "DeleteResourcePolicy must not be called in dry run"


# ---------------------------------------------------------------------------
# T2: dry run exits 0, no writes (unblock)
# ---------------------------------------------------------------------------


def test_unblock_dry_run_exits_0_no_writes():
    """Dry run --unblock-api-writes (no --yes): exits 0, no DeleteResourcePolicy."""
    ddb = _FakeDDBClient(existing_policy=_BLOCK_POLICY)
    rc, ddb = _run(["--unblock-api-writes", "--stage", _STAGE, "--region", _REGION], ddb=ddb)
    assert rc == 0
    assert ddb.put_resource_policy_calls == [], "PutResourcePolicy must not be called in dry run"
    assert ddb.delete_resource_policy_calls == [], "DeleteResourcePolicy must not be called in dry run"


# ---------------------------------------------------------------------------
# T3: --block-api-writes --yes with no existing policy → PutResourcePolicy once
# ---------------------------------------------------------------------------


def test_block_yes_no_existing_policy_calls_put_once(tmp_path):
    """--block --yes with no existing policy: exactly one PutResourcePolicy call."""
    audit = str(tmp_path / "audit.json")
    rc, ddb = _run(
        ["--block-api-writes", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--audit", audit],
    )
    assert rc == 0
    assert len(ddb.put_resource_policy_calls) == 1, "exactly one PutResourcePolicy"
    assert ddb.delete_resource_policy_calls == []


# ---------------------------------------------------------------------------
# T4: Principal in block policy is the specific role ARN, not wildcard
#
# Mutation proof: change Principal to {"AWS": "*"} in _block_api_writes_mode →
# the assertion below fails (Principal is "*" not _ROLE_ARN).
# ---------------------------------------------------------------------------


def test_block_principal_is_specific_role_arn_not_wildcard(tmp_path):
    """PutResourcePolicy must use the specific role ARN, never {"AWS": "*"}."""
    audit = str(tmp_path / "audit.json")
    rc, ddb = _run(
        ["--block-api-writes", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--audit", audit],
    )
    assert rc == 0
    policy = ddb.put_resource_policy_calls[0]["Policy"]
    stmt = policy["Statement"][0]
    principal = stmt["Principal"]
    # Must be the exact role ARN discovered from Lambda
    assert principal == {"AWS": _ROLE_ARN}, (
        f"Principal must be the specific role ARN; got {principal!r}"
    )
    # Explicit: wildcard must not appear
    assert principal != {"AWS": "*"}, "wildcard principal would deny everyone"
    assert principal != "*", "wildcard principal would deny everyone"


# ---------------------------------------------------------------------------
# T5: Block policy denies all five write actions
#
# Mutation proof: drop "dynamodb:PutItem" from the Action list →
# the assertion below fails ("dynamodb:PutItem" missing from actions).
# ---------------------------------------------------------------------------


def test_block_policy_denies_all_four_write_actions(tmp_path):
    """Block policy must deny all five DynamoDB write actions."""
    audit = str(tmp_path / "audit.json")
    rc, ddb = _run(
        ["--block-api-writes", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--audit", audit],
    )
    assert rc == 0
    policy = ddb.put_resource_policy_calls[0]["Policy"]
    stmt = policy["Statement"][0]
    actions = set(stmt["Action"])
    expected = {
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:BatchWriteItem",
    }
    # Exactly these: PutResourcePolicy rejects a non-IAM action such as dynamodb:TransactWriteItems (live staging
    # 2026-12-13), whose writes are authorized as PutItem/UpdateItem/DeleteItem anyway.
    assert actions == expected, f"block policy actions: missing {expected - actions}, not IAM/unwanted {actions - expected}"


# ---------------------------------------------------------------------------
# T6: --unblock --yes with our statement only → DeleteResourcePolicy
# ---------------------------------------------------------------------------


def test_unblock_yes_removes_our_statement_delete_when_no_others(tmp_path):
    """--unblock --yes: when only our statement exists, calls DeleteResourcePolicy."""
    ddb = _FakeDDBClient(existing_policy=_BLOCK_POLICY)
    audit = str(tmp_path / "audit.json")
    rc, ddb = _run(
        ["--unblock-api-writes", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--audit", audit],
        ddb=ddb,
    )
    assert rc == 0
    assert len(ddb.delete_resource_policy_calls) == 1, "must call DeleteResourcePolicy"
    assert ddb.put_resource_policy_calls == [], "must NOT call PutResourcePolicy when empty"


# ---------------------------------------------------------------------------
# T7: --unblock --yes with another statement present → PutResourcePolicy, not Delete
#
# Mutation proof: replace filtered-put with delete-whole-policy →
# _OTHER_SID disappears from the remaining policy → assertion fails.
# ---------------------------------------------------------------------------


def test_unblock_preserves_other_sids(tmp_path):
    """--unblock --yes with another statement: PutResourcePolicy keeps the other Sid."""
    combined_policy = {
        "Version": "2012-10-17",
        "Statement": [
            _OTHER_STMT,
            _BLOCK_POLICY["Statement"][0],
        ],
    }
    ddb = _FakeDDBClient(existing_policy=combined_policy)
    audit = str(tmp_path / "audit.json")
    rc, ddb = _run(
        ["--unblock-api-writes", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--audit", audit],
        ddb=ddb,
    )
    assert rc == 0
    assert ddb.delete_resource_policy_calls == [], (
        "must NOT call DeleteResourcePolicy when other statements remain"
    )
    assert len(ddb.put_resource_policy_calls) == 1, "must call PutResourcePolicy"
    policy = ddb.put_resource_policy_calls[0]["Policy"]
    sids = [s["Sid"] for s in policy["Statement"]]
    assert _OTHER_SID in sids, f"{_OTHER_SID!r} must be preserved"
    assert _BLOCK_SID not in sids, f"{_BLOCK_SID!r} must be removed"


# ---------------------------------------------------------------------------
# T8: --unblock --yes idempotent when no policy exists
# ---------------------------------------------------------------------------


def test_unblock_idempotent_when_no_policy():
    """--unblock --yes when no policy exists: exits 0 (idempotent, no error)."""
    ddb = _FakeDDBClient(existing_policy=None)
    rc, _ = _run(
        ["--unblock-api-writes", "--yes", "--stage", _STAGE, "--region", _REGION],
        ddb=ddb,
    )
    assert rc == 0


# ---------------------------------------------------------------------------
# T9: missing Lambda function → exit 2
# ---------------------------------------------------------------------------


def test_missing_lambda_function_exits_2():
    """Lambda function not found: --block-api-writes exits 2 (fail-closed)."""
    lam = _FakeLambdaClient(missing=True)
    rc, ddb = _run(
        ["--block-api-writes", "--stage", _STAGE, "--region", _REGION, "--yes"],
        lam=lam,
    )
    assert rc == 2
    assert ddb.put_resource_policy_calls == []


# ---------------------------------------------------------------------------
# T10: Lambda exists but no Role field → exit 2
# ---------------------------------------------------------------------------


def test_missing_role_field_exits_2():
    """Lambda has no Role field: --block-api-writes exits 2 (fail-closed)."""
    lam = _FakeLambdaClient(role_arn=None)
    rc, ddb = _run(
        ["--block-api-writes", "--stage", _STAGE, "--region", _REGION, "--yes"],
        lam=lam,
    )
    assert rc == 2
    assert ddb.put_resource_policy_calls == []


# ---------------------------------------------------------------------------
# T11: audit JSON written with all required keys
#
# Mutation proof: skip the audit write in _block_api_writes_mode →
# the open() call never happens → audit file missing → FileNotFoundError → fails.
# ---------------------------------------------------------------------------


def test_block_writes_audit_json(tmp_path):
    """--block-api-writes --yes writes an audit JSON with all required keys."""
    audit_path = str(tmp_path / "block-audit.json")
    rc, _ = _run(
        ["--block-api-writes", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--audit", audit_path],
    )
    assert rc == 0
    assert os.path.exists(audit_path), "audit file must be written"
    with open(audit_path) as fh:
        data = json.load(fh)
    required = {"at", "principal", "stage", "region", "role_arn", "table_arn",
                "mode", "policy_before", "policy_after"}
    missing = required - data.keys()
    assert not missing, f"audit JSON missing keys: {missing}"
    assert data["mode"] == "block"
    assert data["stage"] == _STAGE
    assert data["region"] == _REGION
    assert data["role_arn"] == _ROLE_ARN
    assert data["table_arn"] == _TABLE_ARN
    assert data["principal"] == _PRINCIPAL_ARN


# ---------------------------------------------------------------------------
# T12: neither mode installs readonly_guard
#
# Mutation proof: add readonly_guard.install_process_guard() inside
# _block_api_writes_mode → process_guard_installed() returns True → fails.
# ---------------------------------------------------------------------------


def test_block_is_not_under_readonly_guard(tmp_path):
    """--block-api-writes must NOT install the read-only process guard."""
    assert not readonly_guard.process_guard_installed(), "guard must be off before run"

    audit_path = str(tmp_path / "block-audit.json")
    rc, _ = _run(
        ["--block-api-writes", "--yes", "--stage", _STAGE, "--region", _REGION,
         "--audit", audit_path],
    )
    assert rc == 0
    assert not readonly_guard.process_guard_installed(), (
        "read-only guard must NOT be installed on --block-api-writes path"
    )
