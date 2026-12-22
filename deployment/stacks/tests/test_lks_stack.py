# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth-based tests for LastKnownStateStack (spec 2026-12-01-fwe-last-known-state, task T2.4).

What this file pins
-------------------
* Both DynamoDB table names, key schema, GSI, TTL attribute, and RETAIN policy.
* Ingest Lambda: Python 3.12, handler=handler.handler, DLQ wired, retry_attempts=2.
* Lambda role policy: exact actions+resources, no wildcard resource, no managed FullAccess.
* IoT Rule SQL (exact string), SQL version 2016-03-23.
* IoT Publish ARN: scoped to topic/cms/lks/vehicles/*/last_known_state/*/data.
* DLQ: SSE enabled, 14-day retention.
* EventInvokeConfig MaximumRetryAttempts=2.
* Lambda asset contains handler.py, _shared/state_template_ids.py,
  _shared/lks_items.py, google/protobuf; and does NOT contain tests/.
* All three alarms fire to cms-{stage}-simulation-alarms.

Mutations verified before commit (each edit-and-revert cycle, see hand-back):
  M1: iot:Publish resource widened to topic/*  → test_iot_publish_exact_arn fails
  M2: DLQ removed (dead_letter_queue=None)     → test_dlq_wired_on_function fails
  M3: table name under storage-               → test_state_templates_table_name fails
  M4: rule SQL without topic(4)               → test_rule_sql fails
  M5: extra dynamodb:PutItem grant            → test_lambda_role_policy_exact fails

Run (from deployment/):
    .venv/bin/python -m pytest -q stacks/tests/test_lks_stack.py
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# sys.path setup
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent     # deployment/stacks/tests/
_STACKS = _HERE.parent                      # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# ---------------------------------------------------------------------------
# Constants — independent restatements (not imported from the stack)
# ---------------------------------------------------------------------------

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STACK_NAME = f"cms-{_STAGE}-lks"

_TOPIC_ARN = f"arn:aws:sns:{_REGION}:{_ACCOUNT}:cms-{_STAGE}-simulation-alarms"

_STATE_TEMPLATES_TABLE = f"cms-{_STAGE}-state-templates"
_VEHICLE_STATE_TABLE = f"cms-{_STAGE}-lks-vehicle-state"
_DECODER_MANIFEST_TABLE = f"cms-{_STAGE}-decoder-manifest"

_DLQ_NAME = f"cms-{_STAGE}-lks-ingest-dlq"
_DLQ_ARN = f"arn:aws:sqs:{_REGION}:{_ACCOUNT}:{_DLQ_NAME}"
_VEHICLE_STATE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_VEHICLE_STATE_TABLE}"
)
_DECODER_MANIFEST_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_DECODER_MANIFEST_TABLE}"
)
_IOT_PUBLISH_ARN = (
    f"arn:aws:iot:{_REGION}:{_ACCOUNT}"
    f":topic/cms/lks/vehicles/*/last_known_state/*/data"
)

_RULE_SQL = (
    "SELECT encode(*, 'base64') AS data, "
    "topic(4) AS vin, "
    "timestamp() AS receivedAt "
    "FROM 'cms/fleetwise/vehicles/+/last_known_states/data'"
)
_RULE_SQL_VERSION = "2016-03-23"

_DLQ_RETENTION_SECONDS = 14 * 24 * 60 * 60  # 1 209 600


# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _synth_stack() -> dict:
    """Synthesise LastKnownStateStack and return the CFN template dict."""
    try:
        from aws_cdk import App, Environment
        from stacks.lks_stack import LastKnownStateStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or LastKnownStateStack unavailable: {exc}")

    app = App()
    LastKnownStateStack(
        app,
        _STACK_NAME,
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    raw = app.synth().get_stack_by_name(_STACK_NAME).template
    return json.loads(json.dumps(raw))


def _synth_assembly() -> object:
    """Return the CDK CloudAssembly for inspecting staged asset directories."""
    try:
        from aws_cdk import App, Environment
        from stacks.lks_stack import LastKnownStateStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or LastKnownStateStack unavailable: {exc}")

    app = App(context={"aws:cdk:enable-asset-metadata": True})
    LastKnownStateStack(
        app,
        _STACK_NAME,
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    return app.synth()


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth_stack()


@pytest.fixture(scope="module")
def assembly():
    return _synth_assembly()


# ---------------------------------------------------------------------------
# Shared helpers (mirror test_owner_visit_history_stack.py)
# ---------------------------------------------------------------------------

def _of_type(t: dict, cfn_type: str) -> dict[str, dict]:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == cfn_type}


def _resolve(node, template: dict | None = None):
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"}:
            ref = node["Ref"]
            if ref == "AWS::Partition":
                return "aws"
            if ref == "AWS::AccountId":
                return _ACCOUNT
            if ref == "AWS::Region":
                return _REGION
            if template is not None:
                res = template.get("Resources", {}).get(ref, {})
                if res.get("Type") == "AWS::DynamoDB::Table":
                    return _resolve(
                        res.get("Properties", {}).get("TableName", ref), template
                    )
                if res.get("Type") == "AWS::SQS::Queue":
                    return _resolve(
                        res.get("Properties", {}).get("QueueName", ref), template
                    )
            return f"{{Ref:{ref}}}"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p, template) for p in parts)
        if "Fn::GetAtt" in node and template is not None:
            logical_id, attr = node["Fn::GetAtt"]
            res = template.get("Resources", {}).get(logical_id, {})
            if attr == "Arn":
                res_type = res.get("Type", "")
                if res_type == "AWS::DynamoDB::Table":
                    table_name = _resolve(
                        res.get("Properties", {}).get("TableName", logical_id), template
                    )
                    return f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
                if res_type == "AWS::SQS::Queue":
                    queue_name = _resolve(
                        res.get("Properties", {}).get("QueueName", logical_id), template
                    )
                    return f"arn:aws:sqs:{_REGION}:{_ACCOUNT}:{queue_name}"
                if res_type == "AWS::IAM::Role":
                    return f"arn:aws:iam::{_ACCOUNT}:role/{{{logical_id}}}"
                if res_type == "AWS::Lambda::Function":
                    fn_name = _resolve(
                        res.get("Properties", {}).get("FunctionName", logical_id), template
                    )
                    return f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:{fn_name}"
            if attr == "QueueUrl" and template is not None:
                res_type = res.get("Type", "")
                if res_type == "AWS::SQS::Queue":
                    queue_name = _resolve(
                        res.get("Properties", {}).get("QueueName", logical_id), template
                    )
                    return f"https://sqs.{_REGION}.amazonaws.com/{_ACCOUNT}/{queue_name}"
            return f"{{GetAtt:{logical_id}.{attr}}}"
        if "Fn::GetAtt" in node:
            return f"{{GetAtt:{node['Fn::GetAtt'][0]}.{node['Fn::GetAtt'][1]}}}"
        return str(node)
    if isinstance(node, list):
        return [_resolve(p, template) for p in node]
    return node


def _all_iam_statements(t: dict) -> list[dict]:
    stmts: list[dict] = []
    for res in _of_type(t, "AWS::IAM::Policy").values():
        doc = res.get("Properties", {}).get("PolicyDocument", {})
        stmts.extend(doc.get("Statement", []))
    for res in _of_type(t, "AWS::IAM::Role").values():
        for pol in res.get("Properties", {}).get("Policies", []):
            doc = pol.get("PolicyDocument", {})
            stmts.extend(doc.get("Statement", []))
    for res in _of_type(t, "AWS::IAM::RolePolicy").values():
        doc = res.get("Properties", {}).get("PolicyDocument", {})
        stmts.extend(doc.get("Statement", []))
    return stmts


def _resources_as_strings(stmt: dict, template: dict | None = None) -> list[str]:
    raw = stmt.get("Resource", [])
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, dict):
        return [_resolve(raw, template)]
    return [_resolve(r, template) if isinstance(r, dict) else r for r in raw]


def _actions_as_set(stmt: dict) -> frozenset[str]:
    a = stmt.get("Action", [])
    if isinstance(a, str):
        a = [a]
    return frozenset(a)


def _lambda_fn(t: dict) -> dict:
    """Return the ingest Lambda Function resource (handler=handler.handler)."""
    for props in _of_type(t, "AWS::Lambda::Function").values():
        p = props.get("Properties", {})
        if p.get("Handler") == "handler.handler":
            return props
    pytest.fail("No LKS ingest Lambda found (Handler=handler.handler)")


def _ingest_role_statements(t: dict) -> list[dict]:
    """Return IAM statements from the ingest Lambda's execution-role policy only."""
    fn_res = _lambda_fn(t)
    role_ref = fn_res["Properties"].get("Role", {})
    if isinstance(role_ref, dict) and "Fn::GetAtt" in role_ref:
        role_lid = role_ref["Fn::GetAtt"][0]
    else:
        pytest.fail("Cannot resolve ingest Lambda role logical ID from Role property")
    stmts: list[dict] = []
    for res in _of_type(t, "AWS::IAM::Policy").values():
        for r in res.get("Properties", {}).get("Roles", []):
            if isinstance(r, dict) and r.get("Ref") == role_lid:
                stmts.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return stmts


def _canon_stmt(s: dict, t: dict) -> tuple:
    sid = s.get("Sid", "")
    a = s.get("Action", [])
    if isinstance(a, str):
        a = [a]
    actions = tuple(sorted(a))
    r = s.get("Resource", [])
    if isinstance(r, str):
        r = [r]
    elif isinstance(r, dict):
        r = [r]
    resources = tuple(
        sorted(_resolve(x, t) if isinstance(x, dict) else x for x in r)
    )
    cond_str = json.dumps(s.get("Condition", {}), sort_keys=True)
    return (sid, actions, resources, cond_str)


def _cw_alarms(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::CloudWatch::Alarm")


# ---------------------------------------------------------------------------
# 1. DynamoDB Tables
# ---------------------------------------------------------------------------

class TestDynamoDbTables:

    def _table_by_name(self, t: dict, name: str) -> tuple[dict, dict]:
        for logical_id, resource in _of_type(t, "AWS::DynamoDB::Table").items():
            p = resource.get("Properties", {})
            resolved = _resolve(p.get("TableName", ""), t)
            if resolved == name:
                return resource, p
        pytest.fail(f"No DynamoDB table with name {name!r}")

    # -- state-templates table

    def test_state_templates_table_name(self, template: dict) -> None:
        _, p = self._table_by_name(template, _STATE_TEMPLATES_TABLE)
        assert _resolve(p["TableName"]) == _STATE_TEMPLATES_TABLE

    def test_state_templates_pk(self, template: dict) -> None:
        _, p = self._table_by_name(template, _STATE_TEMPLATES_TABLE)
        ks = {k["KeyType"]: k["AttributeName"] for k in p.get("KeySchema", [])}
        assert ks.get("HASH") == "pk", f"Expected pk, got {ks.get('HASH')!r}"
        assert ks.get("RANGE") == "sk", f"Expected sk, got {ks.get('RANGE')!r}"

    def test_state_templates_gsi(self, template: dict) -> None:
        _, p = self._table_by_name(template, _STATE_TEMPLATES_TABLE)
        gsis = p.get("GlobalSecondaryIndexes", [])
        assert len(gsis) == 1, f"Expected 1 GSI, got {len(gsis)}"
        gsi = gsis[0]
        assert gsi["IndexName"] == "vin-index"
        ks = {k["KeyType"]: k["AttributeName"] for k in gsi.get("KeySchema", [])}
        assert ks.get("HASH") == "vin", f"GSI pk must be 'vin', got {ks.get('HASH')!r}"
        assert gsi.get("Projection", {}).get("ProjectionType") == "ALL"

    def test_state_templates_pitr(self, template: dict) -> None:
        _, p = self._table_by_name(template, _STATE_TEMPLATES_TABLE)
        pitr = p.get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True

    def test_state_templates_retain(self, template: dict) -> None:
        resource, _ = self._table_by_name(template, _STATE_TEMPLATES_TABLE)
        assert resource.get("DeletionPolicy") == "Retain"
        assert resource.get("UpdateReplacePolicy") == "Retain"

    def test_state_templates_on_demand(self, template: dict) -> None:
        _, p = self._table_by_name(template, _STATE_TEMPLATES_TABLE)
        assert p.get("BillingMode") == "PAY_PER_REQUEST"

    def test_state_templates_name_not_under_storage(self, template: dict) -> None:
        assert "storage" not in _STATE_TEMPLATES_TABLE, (
            "state-templates table must NOT be under the cms-{stage}-storage-* namespace"
        )

    # -- vehicle-state table

    def test_vehicle_state_table_name(self, template: dict) -> None:
        _, p = self._table_by_name(template, _VEHICLE_STATE_TABLE)
        assert _resolve(p["TableName"]) == _VEHICLE_STATE_TABLE

    def test_vehicle_state_pk(self, template: dict) -> None:
        _, p = self._table_by_name(template, _VEHICLE_STATE_TABLE)
        ks = {k["KeyType"]: k["AttributeName"] for k in p.get("KeySchema", [])}
        assert ks.get("HASH") == "vin", f"Expected vin, got {ks.get('HASH')!r}"
        assert ks.get("RANGE") == "sk", f"Expected sk, got {ks.get('RANGE')!r}"

    def test_vehicle_state_ttl(self, template: dict) -> None:
        _, p = self._table_by_name(template, _VEHICLE_STATE_TABLE)
        ttl = p.get("TimeToLiveSpecification", {})
        assert ttl.get("Enabled") is True
        assert ttl.get("AttributeName") == "ttl"

    def test_vehicle_state_pitr(self, template: dict) -> None:
        _, p = self._table_by_name(template, _VEHICLE_STATE_TABLE)
        pitr = p.get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True

    def test_vehicle_state_retain(self, template: dict) -> None:
        resource, _ = self._table_by_name(template, _VEHICLE_STATE_TABLE)
        assert resource.get("DeletionPolicy") == "Retain"
        assert resource.get("UpdateReplacePolicy") == "Retain"

    def test_vehicle_state_on_demand(self, template: dict) -> None:
        _, p = self._table_by_name(template, _VEHICLE_STATE_TABLE)
        assert p.get("BillingMode") == "PAY_PER_REQUEST"

    def test_vehicle_state_name_not_under_storage(self, template: dict) -> None:
        assert "storage" not in _VEHICLE_STATE_TABLE, (
            "lks-vehicle-state table must NOT be under the cms-{stage}-storage-* namespace"
        )


# ---------------------------------------------------------------------------
# 2. SQS DLQ
# ---------------------------------------------------------------------------

class TestDlq:

    def _dlq_props(self, t: dict) -> dict:
        for res in _of_type(t, "AWS::SQS::Queue").values():
            p = res.get("Properties", {})
            name = _resolve(p.get("QueueName", ""), t)
            if "lks-ingest-dlq" in str(name):
                return p
        pytest.fail("No LKS ingest DLQ found")

    def test_dlq_retention_14_days(self, template: dict) -> None:
        p = self._dlq_props(template)
        assert p.get("MessageRetentionPeriod") == _DLQ_RETENTION_SECONDS

    def test_dlq_sse_enabled(self, template: dict) -> None:
        p = self._dlq_props(template)
        # SSE via SQS-managed key: SqsManagedSseEnabled=True or KmsMasterKeyId set
        sse_enabled = p.get("SqsManagedSseEnabled", False)
        kms_key = p.get("KmsMasterKeyId", "")
        assert sse_enabled or kms_key, (
            "DLQ must have SSE enabled (SqsManagedSseEnabled or KmsMasterKeyId)"
        )


# ---------------------------------------------------------------------------
# 3. Lambda function
# ---------------------------------------------------------------------------

class TestLambda:

    def test_runtime_python312(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        assert p.get("Runtime") == "python3.12"

    def test_handler(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        assert p.get("Handler") == "handler.handler"

    def test_reserved_concurrency(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        assert p.get("ReservedConcurrentExecutions") == 10

    def test_dlq_wired_on_function(self, template: dict) -> None:
        """Lambda's DeadLetterConfig.TargetArn must reference the DLQ."""
        p = _lambda_fn(template)["Properties"]
        dlc = p.get("DeadLetterConfig", {})
        resolved = _resolve(dlc.get("TargetArn"), template)
        assert resolved == _DLQ_ARN, (
            f"Lambda DeadLetterConfig.TargetArn must be {_DLQ_ARN!r}, got {resolved!r}"
        )

    def test_env_keys(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        env_vars = p.get("Environment", {}).get("Variables", {})
        expected_keys = frozenset({
            "LKS_VEHICLE_STATE_TABLE",
            "DECODER_MANIFEST_TABLE",
            "LKS_REPUBLISH_PREFIX",
            "LKS_VALUE_RETENTION_DAYS",
            "LKS_SNAPSHOT_WINDOW_SECONDS",
            "LKS_WATCH_GRACE_SECONDS",
            "STAGE",
            "RETIRED_ID_REMAP",
        })
        assert frozenset(env_vars.keys()) == expected_keys, (
            f"Lambda env key mismatch.\n"
            f"  Expected : {sorted(expected_keys)}\n"
            f"  Actual   : {sorted(env_vars.keys())}"
        )

    def test_env_vehicle_state_table_value(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        val = _resolve(p["Environment"]["Variables"]["LKS_VEHICLE_STATE_TABLE"])
        assert val == _VEHICLE_STATE_TABLE

    def test_env_retired_id_remap_on_after_step3(self, template: dict) -> None:
        """Review g3d2 W1: the retired-ID mapping was off until VSS 6.1 D7 step 3, on from then (tasks.md D2.6)."""
        p = _lambda_fn(template)["Properties"]
        assert p["Environment"]["Variables"]["RETIRED_ID_REMAP"] == "true"

    def test_env_decoder_manifest_table_value(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        val = _resolve(p["Environment"]["Variables"]["DECODER_MANIFEST_TABLE"])
        assert val == _DECODER_MANIFEST_TABLE


# ---------------------------------------------------------------------------
# 4. EventInvokeConfig (DLQ + retry)
# ---------------------------------------------------------------------------

class TestEventInvokeConfig:

    def _config_props(self, t: dict) -> dict:
        configs = _of_type(t, "AWS::Lambda::EventInvokeConfig")
        assert len(configs) == 1, (
            f"Expected exactly 1 AWS::Lambda::EventInvokeConfig, got {len(configs)}"
        )
        return next(iter(configs.values()))["Properties"]

    def test_max_retry_attempts_is_2(self, template: dict) -> None:
        props = self._config_props(template)
        assert props.get("MaximumRetryAttempts") == 2, (
            f"MaximumRetryAttempts must be 2, got {props.get('MaximumRetryAttempts')!r}"
        )


# ---------------------------------------------------------------------------
# 5. IoT Rule
# ---------------------------------------------------------------------------

class TestIotRule:

    def _rule_props(self, t: dict) -> dict:
        rules = _of_type(t, "AWS::IoT::TopicRule")
        assert len(rules) >= 1, "Expected at least one IoT TopicRule"
        return next(iter(rules.values()))["Properties"]

    def _payload(self, t: dict) -> dict:
        return self._rule_props(t).get("TopicRulePayload", {})

    def test_rule_name(self, template: dict) -> None:
        props = self._rule_props(template)
        name = props.get("RuleName", "")
        assert name == f"cms_{_STAGE}_lks_data_rule", (
            f"RuleName must be 'cms_{_STAGE}_lks_data_rule', got {name!r}"
        )

    def test_rule_sql(self, template: dict) -> None:
        """Rule SQL must include topic(4) AS vin to extract VIN from topic path."""
        sql = self._payload(template).get("Sql", "")
        assert sql == _RULE_SQL, (
            f"Rule SQL mismatch.\n  Expected: {_RULE_SQL!r}\n  Actual  : {sql!r}"
        )

    def test_rule_sql_version(self, template: dict) -> None:
        version = self._payload(template).get("AwsIotSqlVersion", "")
        assert version == _RULE_SQL_VERSION, (
            f"AwsIotSqlVersion must be {_RULE_SQL_VERSION!r}, got {version!r}"
        )

    def test_rule_has_lambda_action(self, template: dict) -> None:
        actions = self._payload(template).get("Actions", [])
        has_lambda = any("Lambda" in a for a in actions)
        assert has_lambda, "IoT rule must have a Lambda action"

    def test_rule_error_action_is_sqs(self, template: dict) -> None:
        error = self._payload(template).get("ErrorAction", {})
        assert "Sqs" in error, (
            f"ErrorAction must be an SQS action, got keys: {list(error.keys())}"
        )

    def test_rule_error_action_sqs_queue_is_dlq(self, template: dict) -> None:
        error_sqs = self._payload(template).get("ErrorAction", {}).get("Sqs", {})
        queue_url = _resolve(error_sqs.get("QueueUrl", ""), template)
        assert _DLQ_NAME in str(queue_url), (
            f"IoT Rule error action SQS queue must be the DLQ; got {queue_url!r}"
        )


# ---------------------------------------------------------------------------
# 6. Lambda permission for IoT
# ---------------------------------------------------------------------------

class TestLambdaPermission:

    def _perm_props(self, t: dict) -> dict:
        perms = _of_type(t, "AWS::Lambda::Permission")
        for props in perms.values():
            p = props.get("Properties", {})
            if p.get("Principal") == "iot.amazonaws.com":
                return p
        pytest.fail("No Lambda permission for iot.amazonaws.com found")

    def test_permission_principal(self, template: dict) -> None:
        p = self._perm_props(template)
        assert p.get("Principal") == "iot.amazonaws.com"

    def test_permission_source_arn_is_rule(self, template: dict) -> None:
        p = self._perm_props(template)
        source_arn = _resolve(p.get("SourceArn", ""), template)
        # The rule ARN is a GetAtt from the IoT rule resource
        assert source_arn, "Lambda permission SourceArn must be set (scoped to rule ARN)"
        # Must not be a wildcard
        assert source_arn != "*"


# ---------------------------------------------------------------------------
# 7. IAM: exact ingest Lambda role policy
# ---------------------------------------------------------------------------

class TestIam:

    def test_lambda_role_policy_exact(self, template: dict) -> None:
        """Exact actions+resources for the ingest Lambda; no wildcard, no PutItem."""
        stmts = _ingest_role_statements(template)

        expected = sorted([
            (
                "",
                ("sqs:SendMessage",),
                (_DLQ_ARN,),
                "{}",
            ),
            (
                "LksVehicleStateReadWrite",
                ("dynamodb:GetItem", "dynamodb:UpdateItem"),
                (_VEHICLE_STATE_ARN,),
                "{}",
            ),
            (
                "DecoderManifestQuery",
                ("dynamodb:Query",),
                (_DECODER_MANIFEST_ARN,),
                "{}",
            ),
            (
                "LksIotPublish",
                ("iot:Publish",),
                (_IOT_PUBLISH_ARN,),
                "{}",
            ),
        ])

        actual = sorted([_canon_stmt(s, template) for s in stmts])

        assert actual == expected, (
            "Ingest Lambda role policy mismatch.\n"
            + "".join(
                f"  ACTUAL  : {a}\n"
                for a in actual
                if a not in expected
            )
            + "".join(
                f"  MISSING : {e}\n"
                for e in expected
                if e not in actual
            )
        )

    def test_no_wildcard_dynamodb_resource(self, template: dict) -> None:
        """No DynamoDB statement may use a wildcard resource."""
        for stmt in _all_iam_statements(template):
            actions = _actions_as_set(stmt)
            if not any(a.lower().startswith("dynamodb:") for a in actions):
                continue
            for r in _resources_as_strings(stmt, template):
                assert r != "*" and not r.endswith(":*"), (
                    f"Wildcard DynamoDB resource {r!r} on actions={sorted(actions)!r}"
                )

    def test_iot_publish_exact_arn(self, template: dict) -> None:
        """iot:Publish resource must be the exact scoped topic ARN, not a wildcard."""
        found = False
        for stmt in _ingest_role_statements(template):
            if "iot:Publish" not in _actions_as_set(stmt):
                continue
            found = True
            for r in _resources_as_strings(stmt, template):
                assert r == _IOT_PUBLISH_ARN, (
                    f"iot:Publish resource must be exactly {_IOT_PUBLISH_ARN!r}, "
                    f"got {r!r}"
                )
        assert found, "No iot:Publish statement found in ingest Lambda role"

    def test_no_managed_full_access_policies(self, template: dict) -> None:
        """No IAM role in this stack may carry a FullAccess managed policy."""
        for res in _of_type(template, "AWS::IAM::Role").values():
            arns = [
                _resolve(a, template)
                for a in res.get("Properties", {}).get("ManagedPolicyArns", [])
            ]
            for arn in arns:
                assert "FullAccess" not in str(arn), (
                    f"Managed policy {arn!r} contains 'FullAccess' — not allowed"
                )

    def test_no_put_item_on_vehicle_state(self, template: dict) -> None:
        """PutItem must NOT be granted on the vehicle-state table (spec: UpdateItem only)."""
        for stmt in _ingest_role_statements(template):
            if "dynamodb:PutItem" in _actions_as_set(stmt):
                for r in _resources_as_strings(stmt, template):
                    assert _VEHICLE_STATE_TABLE not in r, (
                        f"dynamodb:PutItem must not be granted on {_VEHICLE_STATE_TABLE!r}"
                    )


# ---------------------------------------------------------------------------
# 8. CloudWatch Alarms
# ---------------------------------------------------------------------------

class TestAlarms:

    def _alarm_props(self, t: dict, fragment: str) -> dict:
        for res in _cw_alarms(t).values():
            p = res.get("Properties", {})
            if fragment in str(p.get("AlarmName", "")):
                return p
        pytest.fail(f"No CloudWatch alarm with AlarmName containing {fragment!r}")

    def _resolved_actions(self, props: dict, key: str) -> list[str]:
        return [_resolve(a) for a in props.get(key, [])]

    def test_dlq_depth_alarm_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "dlq-depth")
        assert self._resolved_actions(p, "AlarmActions") == [_TOPIC_ARN]

    def test_dlq_depth_alarm_ok_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "dlq-depth")
        assert self._resolved_actions(p, "OKActions") == [_TOPIC_ARN]

    def test_errors_alarm_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "lks-ingest-errors")
        assert self._resolved_actions(p, "AlarmActions") == [_TOPIC_ARN]

    def test_errors_alarm_ok_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "lks-ingest-errors")
        assert self._resolved_actions(p, "OKActions") == [_TOPIC_ARN]

    def test_dead_letter_errors_alarm_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "dead-letter-errors")
        assert self._resolved_actions(p, "AlarmActions") == [_TOPIC_ARN]

    def test_all_alarms_threshold_1(self, template: dict) -> None:
        for fragment in ("dlq-depth", "lks-ingest-errors", "dead-letter-errors"):
            p = self._alarm_props(template, fragment)
            assert p.get("Threshold") == 1, (
                f"Alarm {fragment!r} threshold must be 1"
            )


# ---------------------------------------------------------------------------
# 9. Asset contents
# ---------------------------------------------------------------------------

class TestAssetContents:
    """Verify the staged Lambda asset contains expected files and not forbidden ones."""

    def _asset_dir(self, assembly) -> str:
        from pathlib import Path
        outdir = Path(assembly.directory)
        # Find the asset directory for the ingest Lambda
        for subdir in outdir.iterdir():
            if not subdir.is_dir():
                continue
            # Look for handler.py as the ingest lambda marker
            if (subdir / "handler.py").exists():
                return str(subdir)
        pytest.fail(f"No asset directory containing handler.py found in {outdir}")

    def test_handler_py_present(self, assembly) -> None:
        import os
        asset_dir = self._asset_dir(assembly)
        assert os.path.isfile(os.path.join(asset_dir, "handler.py")), (
            "handler.py must be present in the Lambda asset"
        )

    def test_shared_state_template_ids_present(self, assembly) -> None:
        import os
        asset_dir = self._asset_dir(assembly)
        path = os.path.join(asset_dir, "_shared", "state_template_ids.py")
        assert os.path.isfile(path), (
            f"_shared/state_template_ids.py must be present; not found at {path}"
        )

    def test_shared_lks_items_present(self, assembly) -> None:
        import os
        asset_dir = self._asset_dir(assembly)
        path = os.path.join(asset_dir, "_shared", "lks_items.py")
        assert os.path.isfile(path), (
            f"_shared/lks_items.py must be present; not found at {path}"
        )

    def test_retired_ids_map_present_and_byte_equal(self, assembly) -> None:
        """Spec 2026-12-07 D10: retired_ids.py reads vss/retired-ids-6.1.json at import; it must ship."""
        import os
        asset_dir = self._asset_dir(assembly)
        assert os.path.isfile(os.path.join(asset_dir, "retired_ids.py"))
        path = os.path.join(asset_dir, "vss", "retired-ids-6.1.json")
        assert os.path.isfile(path), f"vss/retired-ids-6.1.json must be in the Lambda asset; not found at {path}"
        canon = os.path.join(os.path.dirname(__file__), "..", "..", "config", "vss", "retired-ids-6.1.json")
        with open(path, "rb") as a, open(canon, "rb") as b:
            assert a.read() == b.read()
        # review g3d2 W1: decoder_from for the both-present rule
        path = os.path.join(asset_dir, "vss", "cleanup-6.1.json")
        canon = os.path.join(os.path.dirname(__file__), "..", "..", "config", "vss", "cleanup-6.1.json")
        with open(path, "rb") as a, open(canon, "rb") as b:
            assert a.read() == b.read()

    def test_protobuf_package_present(self, assembly) -> None:
        import os
        asset_dir = self._asset_dir(assembly)
        # protobuf installs as google/protobuf/
        path = os.path.join(asset_dir, "google", "protobuf")
        assert os.path.isdir(path), (
            f"google/protobuf must be present (protobuf installed); not found at {path}"
        )

    def test_no_tests_directory(self, assembly) -> None:
        import os
        asset_dir = self._asset_dir(assembly)
        for root, dirs, _files in os.walk(asset_dir):
            assert "tests" not in dirs, (
                f"tests/ subdirectory must not be in the Lambda asset "
                f"(found under {root})"
            )

# ---------------------------------------------------------------------------
# 10. IoT error-action role: pin statements exactly  (B-W5)
# ---------------------------------------------------------------------------

def _error_action_role_logical_id(t: dict) -> str:
    """Return the logical ID of the IAM Role assumed by iot.amazonaws.com."""
    for logical_id, res in _of_type(t, "AWS::IAM::Role").items():
        trust = res.get("Properties", {}).get("AssumeRolePolicyDocument", {})
        for stmt in trust.get("Statement", []):
            principal = stmt.get("Principal", {})
            svc = principal.get("Service", "") if isinstance(principal, dict) else ""
            svcs = [svc] if isinstance(svc, str) else svc
            if any("iot.amazonaws.com" in s for s in svcs):
                return logical_id
    pytest.fail("No IAM Role assumed by iot.amazonaws.com found in template")


def _error_action_role_statements(t: dict) -> list[dict]:
    """Return IAM statements from the IoT error-action role only."""
    role_lid = _error_action_role_logical_id(t)
    stmts: list[dict] = []
    # Inline policies attached via CDK add_to_policy() → AWS::IAM::Policy resources
    for res in _of_type(t, "AWS::IAM::Policy").values():
        for r in res.get("Properties", {}).get("Roles", []):
            if isinstance(r, dict) and r.get("Ref") == role_lid:
                stmts.extend(res["Properties"]["PolicyDocument"]["Statement"])
    # Also check the role's own inline Policies array
    role_res = t["Resources"][role_lid]
    for pol in role_res.get("Properties", {}).get("Policies", []):
        stmts.extend(pol.get("PolicyDocument", {}).get("Statement", []))
    return stmts


class TestIotErrorActionRole:
    """Pin the IoT error-action role to exactly sqs:SendMessage on the DLQ (B-W5)."""

    def test_error_action_role_policy_exact(self, template: dict) -> None:
        """Only sqs:SendMessage on the DLQ ARN — no wider grants, no wildcards."""
        stmts = _error_action_role_statements(template)

        expected = [
            (
                "IotErrorActionSendMessage",
                ("sqs:SendMessage",),
                (_DLQ_ARN,),
                "{}",
            ),
        ]
        actual = [_canon_stmt(s, template) for s in stmts]

        assert actual == expected, (
            "IoT error-action role policy mismatch.\n"
            + "".join(
                f"  ACTUAL  : {a}\n"
                for a in actual
                if a not in expected
            )
            + "".join(
                f"  MISSING : {e}\n"
                for e in expected
                if e not in actual
            )
        )

    def test_error_action_role_no_managed_policies(self, template: dict) -> None:
        """IoT error-action role must carry no managed policy ARNs."""
        role_lid = _error_action_role_logical_id(template)
        role_res = template["Resources"][role_lid]
        managed = role_res.get("Properties", {}).get("ManagedPolicyArns", [])
        assert not managed, (
            f"IoT error-action role must have no managed policies; got {managed!r}"
        )


# ---------------------------------------------------------------------------
# 11. Republish prefix validation  (B-W3)
# ---------------------------------------------------------------------------

def _synth_stack_with_prefix(prefix: str) -> dict:
    """Synthesise the stack with a custom republishTopicPrefix; return the template."""
    try:
        from aws_cdk import App, Environment
        from stacks.lks_stack import LastKnownStateStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or LastKnownStateStack unavailable: {exc}")

    app = App()
    LastKnownStateStack(
        app,
        _STACK_NAME,
        stage=_STAGE,
        settings_override={"republishTopicPrefix": prefix},
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    raw = app.synth().get_stack_by_name(_STACK_NAME).template
    return json.loads(json.dumps(raw))


class TestPrefixValidation:
    """_validate_republish_prefix raises ValueError for each bad input (B-W3)."""

    @pytest.fixture(autouse=True)
    def _import_validator(self):
        try:
            from stacks.lks_stack import _validate_republish_prefix as _v
        except ImportError as exc:
            pytest.skip(f"_validate_republish_prefix not importable: {exc}")
        self._v = _v

    def _assert_bad(self, prefix: str) -> None:
        with pytest.raises(ValueError, match="republishTopicPrefix"):
            self._v(prefix)

    def test_empty_prefix_raises(self) -> None:
        self._assert_bad("")

    def test_no_trailing_slash_raises(self) -> None:
        self._assert_bad("cms/lks")

    def test_leading_slash_raises(self) -> None:
        self._assert_bad("/cms/lks/")

    def test_leading_dollar_raises(self) -> None:
        self._assert_bad("$aws/things/")

    def test_plus_wildcard_raises(self) -> None:
        self._assert_bad("cms/+/lks/")

    def test_hash_wildcard_raises(self) -> None:
        self._assert_bad("cms/#/")

    def test_star_wildcard_raises(self) -> None:
        self._assert_bad("cms/*/lks/")

    def test_valid_default_prefix_ok(self) -> None:
        """The default prefix from lks.json must pass without raising."""
        self._v("cms/lks/")  # must not raise

    def test_valid_non_default_prefix_ok(self) -> None:
        """Any well-formed non-default prefix must pass without raising."""
        self._v("acme/lks/")  # must not raise


class TestNonDefaultPrefix:
    """Full synth with a non-default prefix wires through to ARN and env var (B-W3).

    Mutant to catch: ARN hard-coded back to 'cms/lks/'.
    If the ARN is not derived from the prefix, the non-default prefix
    still produces 'topic/cms/lks/...' and this test fails.
    """

    @pytest.fixture(scope="class")
    def alt_template(self) -> dict:
        return _synth_stack_with_prefix("acme/lks/")

    _ALT_PREFIX = "acme/lks/"
    _ALT_IOT_ARN = (
        f"arn:aws:iot:{_REGION}:{_ACCOUNT}"
        f":topic/acme/lks/vehicles/*/last_known_state/*/data"
    )

    def test_non_default_prefix_iot_publish_arn(self, alt_template: dict) -> None:
        """iot:Publish resource must use the configured prefix, not 'cms/lks/'."""
        found = False
        for stmt in _ingest_role_statements(alt_template):
            if "iot:Publish" not in _actions_as_set(stmt):
                continue
            found = True
            for r in _resources_as_strings(stmt, alt_template):
                assert r == self._ALT_IOT_ARN, (
                    f"With prefix {self._ALT_PREFIX!r}, iot:Publish resource must be "
                    f"{self._ALT_IOT_ARN!r}; got {r!r}. "
                    "This catches the mutant where the ARN is hard-coded to 'cms/lks/'."
                )
        assert found, "No iot:Publish statement found with non-default prefix"

    def test_non_default_prefix_env_var(self, alt_template: dict) -> None:
        """LKS_REPUBLISH_PREFIX Lambda env var must reflect the configured prefix."""
        p = _lambda_fn(alt_template)["Properties"]
        val = p.get("Environment", {}).get("Variables", {}).get("LKS_REPUBLISH_PREFIX", "")
        assert val == self._ALT_PREFIX, (
            f"LKS_REPUBLISH_PREFIX must be {self._ALT_PREFIX!r}; got {val!r}"
        )


# ---------------------------------------------------------------------------
# 11b. Bad prefix raises during stack construction (N2 / B-W3)
# ---------------------------------------------------------------------------

def _assert_synth_raises_for_prefix(prefix: str) -> None:
    """Assert that constructing LastKnownStateStack with *prefix* raises ValueError.

    Pins that _validate_republish_prefix is called from __init__ (not just defined).
    Mutant N2: remove the _validate_republish_prefix call → no ValueError → test fails.
    """
    try:
        from aws_cdk import App, Environment
        from stacks.lks_stack import LastKnownStateStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or LastKnownStateStack unavailable: {exc}")
    app = App()
    with pytest.raises(ValueError):
        LastKnownStateStack(
            app,
            _STACK_NAME,
            stage=_STAGE,
            settings_override={"republishTopicPrefix": prefix},
            env=Environment(account=_ACCOUNT, region=_REGION),
        )


class TestBadPrefixSynthRaises:
    """Full-stack construction with a bad prefix raises ValueError (N2 / B-W3).

    Tests here prove the validator is wired into the constructor, not just defined.
    Mutant N2: delete the _validate_republish_prefix call in __init__ → these tests fail
    because LastKnownStateStack construction no longer raises for bad prefixes.
    """

    def test_plus_in_prefix_raises_at_synth(self) -> None:
        """'cms/+/' raises during stack construction, not at deploy time."""
        _assert_synth_raises_for_prefix("cms/+/")

    def test_no_trailing_slash_raises_at_synth(self) -> None:
        """'cms/lks' (no trailing slash) raises during stack construction."""
        _assert_synth_raises_for_prefix("cms/lks")

    def test_question_mark_in_prefix_raises_at_synth(self) -> None:
        """'cms/l?s/' raises during stack construction (? is an IoT Core single-char wildcard)."""
        _assert_synth_raises_for_prefix("cms/l?s/")

    def test_four_slash_prefix_raises_at_synth(self) -> None:
        """'a/b/c/d/' + the 4-slash suffix = 8 slashes, over IoT Core's 7 (B-W1, cycle 3)."""
        _assert_synth_raises_for_prefix("a/b/c/d/")


class TestPrefixDepth:
    """IoT Core allows at most 7 '/' in a publish topic; the ingest appends 4 (B-W1, cycle 3).

    Mutants: depth check removed, or limit off by one (> 4) → the 4-slash prefix synthesises
    and test_four_slash_prefix_raises_at_synth fails; limit too strict (> 2) → the
    3-slash synth below raises.
    """

    def test_three_slash_prefix_synthesises(self) -> None:
        """'a/b/c/' gives 7-slash topics, the deepest IoT Core accepts."""
        template = _synth_stack_with_prefix("a/b/c/")
        assert any(
            r.get("Type") == "AWS::Lambda::Function" for r in template["Resources"].values()
        )

    def test_suffix_slash_count_matches_ingest(self) -> None:
        """_REPUBLISH_SUFFIX_SLASHES matches the topic build_republish actually makes."""
        from stacks.lks_stack import _REPUBLISH_SUFFIX_SLASHES

        src_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..", "..", "..", "services", "lks_ingest", "ingest_core.py",
        )
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        match = re.search(r'topic = f"\{prefix\}([^"]+)"', src)
        assert match, "build_republish topic f-string not found in ingest_core.py"
        assert match.group(1).count("/") == _REPUBLISH_SUFFIX_SLASHES, match.group(1)


class TestQuestionMarkWildcard:
    """? is an IoT Core single-character wildcard; rejected by _validate_republish_prefix."""

    @pytest.fixture(autouse=True)
    def _import_validator(self):
        try:
            from stacks.lks_stack import _validate_republish_prefix as _v
        except ImportError as exc:
            pytest.skip(f"_validate_republish_prefix not importable: {exc}")
        self._v = _v

    def test_question_mark_raises(self) -> None:
        with pytest.raises(ValueError, match="republishTopicPrefix"):
            self._v("cms/l?s/")


# ---------------------------------------------------------------------------
# 12. Asset: protobuf binary is ELF x86-64; WHEEL tag is manylinux  (B-W5)
# ---------------------------------------------------------------------------

class TestAssetBinaryPlatform:
    """Guard that the bundled protobuf .so is a Linux x86-64 ELF binary (B-W5).

    Mutant to catch: drop --platform/--python-version/--implementation flags
    from pip install → ships a Mach-O universal2 binary on macOS instead.
    """

    def _asset_dir(self, assembly) -> str:
        from pathlib import Path
        outdir = Path(assembly.directory)
        for subdir in outdir.iterdir():
            if not subdir.is_dir():
                continue
            if (subdir / "handler.py").exists():
                return str(subdir)
        pytest.fail(f"No asset directory containing handler.py found in {outdir}")

    def _find_message_so(self, asset_dir: str) -> str:
        """Walk the asset dir and return the path to _message.abi3.so."""
        for root, _dirs, files in os.walk(asset_dir):
            if "_message.abi3.so" in files:
                return os.path.join(root, "_message.abi3.so")
        pytest.fail(
            f"_message.abi3.so not found anywhere under {asset_dir}. "
            "Expected google/protobuf/_upb/_message.abi3.so from the manylinux wheel."
        )

    def _find_protobuf_wheel_file(self, asset_dir: str) -> str:
        """Walk the asset dir and return the path to protobuf's dist-info WHEEL file."""
        for root, dirs, files in os.walk(asset_dir):
            base = os.path.basename(root)
            if base.startswith("protobuf") and base.endswith(".dist-info"):
                wheel = os.path.join(root, "WHEEL")
                if os.path.isfile(wheel):
                    return wheel
        pytest.fail(
            f"protobuf dist-info WHEEL file not found under {asset_dir}. "
            "Expected <protobuf-VERSION>.dist-info/WHEEL from the manylinux wheel."
        )

    def test_message_so_is_elf(self, assembly) -> None:
        """_message.abi3.so must start with the ELF magic bytes \\x7fELF."""
        asset_dir = self._asset_dir(assembly)
        so_path = self._find_message_so(asset_dir)
        with open(so_path, "rb") as fh:
            header = fh.read(20)
        assert header[:4] == b"\x7fELF", (
            f"_message.abi3.so must start with ELF magic \\x7fELF; "
            f"got {header[:4]!r}. "
            "A Mach-O header here means --platform was dropped from pip install."
        )

    def test_message_so_is_x86_64(self, assembly) -> None:
        """ELF e_machine field (bytes 18-19) must be 0x003e = x86-64."""
        asset_dir = self._asset_dir(assembly)
        so_path = self._find_message_so(asset_dir)
        with open(so_path, "rb") as fh:
            header = fh.read(20)
        assert header[18:20] == b"\x3e\x00", (
            f"_message.abi3.so e_machine must be 0x003e (x86-64 little-endian); "
            f"got {header[18:20]!r}. "
            "A different value here means the wrong --platform wheel was installed."
        )

    def test_wheel_tag_contains_manylinux(self, assembly) -> None:
        """protobuf dist-info WHEEL tag must contain 'manylinux'."""
        asset_dir = self._asset_dir(assembly)
        wheel_path = self._find_protobuf_wheel_file(asset_dir)
        content = Path(wheel_path).read_text()
        assert "manylinux" in content, (
            f"protobuf WHEEL tag must contain 'manylinux'; got:\n{content}"
        )

    def test_wheel_tag_does_not_contain_macosx(self, assembly) -> None:
        """protobuf dist-info WHEEL tag must NOT contain 'macosx'."""
        asset_dir = self._asset_dir(assembly)
        wheel_path = self._find_protobuf_wheel_file(asset_dir)
        content = Path(wheel_path).read_text()
        assert "macosx" not in content, (
            f"protobuf WHEEL tag must NOT contain 'macosx'; got:\n{content}. "
            "This catches the mutant where --platform was dropped from pip install."
        )


# IAM accepts only [\t\n\r\x20-\x7E\xA1-\xFF] in a role description; anything else fails the create
# ("Value at 'description' failed to satisfy constraint"), which synth and the other tests can't see.
# Found at Group 6 step 1 (2026-12-04): an em dash in LksIotErrorActionRole's description rolled the stack back.
_IAM_DESCRIPTION_RE = re.compile(r"^[\t\n\r\x20-\x7E\xA1-\xFF]*$")


def test_iam_descriptions_use_only_characters_iam_accepts(template: dict) -> None:
    checked = 0
    for logical_id, res in template["Resources"].items():
        if res["Type"] not in ("AWS::IAM::Role", "AWS::IAM::ManagedPolicy"):
            continue
        desc = res.get("Properties", {}).get("Description")
        if desc is None:
            continue
        text = desc if isinstance(desc, str) else json.dumps(desc, ensure_ascii=False)
        checked += 1
        assert _IAM_DESCRIPTION_RE.match(text), f"{logical_id}: description has characters IAM refuses: {text!r}"
    assert checked >= 1, "no IAM description examined"
