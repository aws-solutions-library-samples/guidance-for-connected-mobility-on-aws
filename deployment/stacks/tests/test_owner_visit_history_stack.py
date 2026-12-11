# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth-based tests for OwnerVisitHistoryStack (task 2.2).

What this file pins
-------------------
* No bus → empty stack (no resources other than CDK internal).
* Rule event-pattern: source, detail-type, to_status = exactly
  ["Delivered", "Invoiced", "Closed"] — NOT "Ready".
* Rule bus comes from DMS_EVENT_BUS_NAME.
* Target RetryPolicy.MaximumRetryAttempts == 2 and DeadLetterConfig.Arn set.
* DLQ retention period == 1 209 600 s (14 days).
* Ledger table: PAY_PER_REQUEST, PITR enabled, DeletionPolicy Retain.
* Every IAM statement's (actions, resources) pair matches the expected set;
  no wildcard ``*`` on DynamoDB resources.
* Both alarms have AlarmActions and OKActions == [cms-{stage}-simulation-alarms].
* Lambda env keys are exactly the five names from the brief.
* Lambda runtime is python3.13, timeout 30 s.
* Lambda code asset path contains "owner_visit_history" (not a bundle) and
  does NOT stage the ``tests/`` subdirectory.

Mutations verified before commit (each edit-and-revert cycle):
  M1: PutItem resource widened to ``*`` → test_no_star_dynamodb_resource fails
  M2: to_status list gains "Ready" → test_rule_to_status_exactly fails
  M3: DLQ removed (dead_letter_queue=None) → test_target_has_dlq fails

Run with (from deployment/):
    .venv/bin/python -m pytest -q stacks/tests/test_owner_visit_history_stack.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# sys.path setup
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent     # deployment/stacks/tests/
_STACKS = _HERE.parent                      # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# ---------------------------------------------------------------------------
# Constants — independent restatements (not imported from the stack)
# ---------------------------------------------------------------------------

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STACK_NAME = f"cms-{_STAGE}-owner-visit-history"
_BUS_NAME = f"dms-{_STAGE}-events"

_TOPIC_ARN = f"arn:aws:sns:{_REGION}:{_ACCOUNT}:cms-{_STAGE}-simulation-alarms"

_DMS_RO_TABLE = f"dms-{_STAGE}-repair-orders"
_DMS_ROOFTOPS_TABLE = f"dms-{_STAGE}-rooftops"
_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
_SERVICE_HISTORY_TABLE = f"cms-{_STAGE}-storage-service-history"
_LEDGER_TABLE = f"cms-{_STAGE}-owner-visit-ledger"
_VIN_INDEX = "vin-index"
_DMS_KMS_ALIAS = f"alias/dms-{_STAGE}-storage"

_EXPECTED_ENV_KEYS = frozenset({
    "DMS_REPAIR_ORDERS_TABLE",
    "DMS_ROOFTOPS_TABLE",
    "VEHICLES_TABLE",
    "SERVICE_HISTORY_TABLE",
    "LEDGER_TABLE",
})

_EXPECTED_TO_STATUS = ["Delivered", "Invoiced", "Closed"]
_DLQ_RETENTION_SECONDS = 14 * 24 * 60 * 60  # 1 209 600


# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _synth_stack(bus_name: str = _BUS_NAME, extra_env: dict | None = None) -> dict:
    """Synthesise OwnerVisitHistoryStack and return the CFN template dict."""
    try:
        from aws_cdk import App, Environment
        from stacks.owner_visit_history_stack import OwnerVisitHistoryStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or OwnerVisitHistoryStack unavailable: {exc}")

    env_before = os.environ.copy()
    try:
        if bus_name:
            os.environ["DMS_EVENT_BUS_NAME"] = bus_name
        else:
            os.environ.pop("DMS_EVENT_BUS_NAME", None)
        if extra_env:
            os.environ.update(extra_env)

        app = App()
        OwnerVisitHistoryStack(
            app,
            _STACK_NAME,
            stage=_STAGE,
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
        raw = app.synth().get_stack_by_name(_STACK_NAME).template
        return json.loads(json.dumps(raw))
    finally:
        # Restore env — do not leak DMS_EVENT_BUS_NAME across test modules.
        os.environ.clear()
        os.environ.update(env_before)


def _synth_assembly(bus_name: str = _BUS_NAME):
    """Return the CDK CloudAssembly (needed to inspect staged asset directories)."""
    try:
        from aws_cdk import App, Environment
        from stacks.owner_visit_history_stack import OwnerVisitHistoryStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or OwnerVisitHistoryStack unavailable: {exc}")

    env_before = os.environ.copy()
    try:
        if bus_name:
            os.environ["DMS_EVENT_BUS_NAME"] = bus_name
        else:
            os.environ.pop("DMS_EVENT_BUS_NAME", None)

        app = App(context={"aws:cdk:enable-asset-metadata": True})
        OwnerVisitHistoryStack(
            app,
            _STACK_NAME,
            stage=_STAGE,
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
        return app.synth()
    finally:
        os.environ.clear()
        os.environ.update(env_before)


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth_stack()


@pytest.fixture(scope="module")
def template_no_bus() -> dict:
    return _synth_stack(bus_name="")


# ---------------------------------------------------------------------------
# Shared helpers (mirror test_vehicle_snapshot_stack.py)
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
            # DynamoDB tables: Ref → table name
            if template is not None:
                res = template.get("Resources", {}).get(ref, {})
                if res.get("Type") == "AWS::DynamoDB::Table":
                    return _resolve(
                        res.get("Properties", {}).get("TableName", ref), template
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


def _kms_stmts(t: dict) -> list[dict]:
    return [
        s for s in _all_iam_statements(t)
        if any(a.lower().startswith("kms:") for a in _actions_as_set(s))
    ]


def _events_rules(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::Events::Rule")


def _lambda_fn(t: dict) -> dict:
    """Return the Lambda Function resource properties for the writer function."""
    fns = _of_type(t, "AWS::Lambda::Function")
    for props in fns.values():
        p = props.get("Properties", {})
        # Identify our Lambda by handler name (not the log-retention custom resource)
        if p.get("Handler") == "handler.handler":
            return props
    pytest.fail("No owner-visit-history Lambda function found (handler=handler.handler)")


def _sqs_queues(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::SQS::Queue")


def _cw_alarms(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::CloudWatch::Alarm")


def _writer_role_statements(t: dict) -> list[dict]:
    """Return IAM statements from the writer Lambda's execution-role policy only."""
    fn_res = _lambda_fn(t)
    role_ref = fn_res["Properties"].get("Role", {})
    if isinstance(role_ref, dict) and "Fn::GetAtt" in role_ref:
        role_lid = role_ref["Fn::GetAtt"][0]
    else:
        pytest.fail("Cannot resolve writer Lambda role logical ID from Role property")
    stmts: list[dict] = []
    for res in _of_type(t, "AWS::IAM::Policy").values():
        for r in res.get("Properties", {}).get("Roles", []):
            if isinstance(r, dict) and r.get("Ref") == role_lid:
                stmts.extend(
                    res["Properties"]["PolicyDocument"]["Statement"]
                )
    return stmts


def _canon_stmt(s: dict, t: dict) -> tuple:
    """Canonical (sid, sorted-actions, sorted-resources, condition-json) tuple."""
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
    # CDK resolves region/account to concrete strings when env is specified;
    # the condition dict is already concrete.  json.dumps with sort_keys gives
    # a stable canonical string for comparison.
    cond_str = json.dumps(s.get("Condition", {}), sort_keys=True)
    return (sid, actions, resources, cond_str)


# ---------------------------------------------------------------------------
# 1. No bus → no user resources
# ---------------------------------------------------------------------------

class TestNoBus:

    def test_no_lambda_function(self, template_no_bus: dict) -> None:
        # Only CDK custom resources (log-retention etc.) should appear — none with
        # handler=handler.handler.
        fns = _of_type(template_no_bus, "AWS::Lambda::Function")
        writer_fns = [
            v for v in fns.values()
            if v.get("Properties", {}).get("Handler") == "handler.handler"
        ]
        assert not writer_fns, "Lambda writer must not be created when bus name is empty"

    def test_no_events_rule(self, template_no_bus: dict) -> None:
        assert not _events_rules(template_no_bus), (
            "No EventBridge rule should be created when bus name is empty"
        )

    def test_no_dynamodb_table(self, template_no_bus: dict) -> None:
        tables = _of_type(template_no_bus, "AWS::DynamoDB::Table")
        assert not tables, "No DynamoDB table should be created when bus name is empty"

    def test_no_sqs_queue(self, template_no_bus: dict) -> None:
        # Only the DLQ we create should be absent (no queue at all from this stack)
        queues = _sqs_queues(template_no_bus)
        # Strictly: when bus is empty the full stack body never runs, so no queue.
        assert not queues, "No SQS queue should be created when bus name is empty"


# ---------------------------------------------------------------------------
# 2. EventBridge rule pattern
# ---------------------------------------------------------------------------

class TestRulePattern:

    def _rule_props(self, t: dict) -> dict:
        rules = _events_rules(t)
        assert len(rules) >= 1, "Expected at least one EventBridge rule"
        # Only one rule is created by this stack
        return next(iter(rules.values()))["Properties"]

    def _event_pattern(self, t: dict) -> dict:
        raw = self._rule_props(t).get("EventPattern", {})
        if isinstance(raw, str):
            return json.loads(raw)
        return raw

    def test_rule_source(self, template: dict) -> None:
        ep = self._event_pattern(template)
        assert ep.get("source") == ["dms.service-lane"], (
            f"source mismatch: {ep.get('source')!r}"
        )

    def test_rule_detail_type(self, template: dict) -> None:
        ep = self._event_pattern(template)
        assert ep.get("detail-type") == ["dms.ro.status_changed"], (
            f"detail-type mismatch: {ep.get('detail-type')!r}"
        )

    def test_rule_to_status_exactly(self, template: dict) -> None:
        """to_status must be exactly Delivered/Invoiced/Closed — NOT Ready."""
        ep = self._event_pattern(template)
        actual = sorted(ep.get("detail", {}).get("to_status", []))
        expected = sorted(_EXPECTED_TO_STATUS)
        assert actual == expected, (
            f"to_status mismatch.\n"
            f"  Expected: {expected}\n"
            f"  Actual:   {actual}\n"
            f"  'Ready' must NOT appear in this list."
        )

    def test_rule_bus_name_from_env(self, template: dict) -> None:
        props = self._rule_props(template)
        event_bus = _resolve(props.get("EventBusName", ""))
        assert _BUS_NAME in str(event_bus), (
            f"Rule EventBusName {event_bus!r} does not contain {_BUS_NAME!r}"
        )


# ---------------------------------------------------------------------------
# 3. EventBridge target: retry + DLQ
# ---------------------------------------------------------------------------

class TestTarget:

    def _target(self, t: dict) -> dict:
        rule_props = next(iter(_events_rules(t).values()))["Properties"]
        targets_list = rule_props.get("Targets", [])
        assert len(targets_list) == 1, f"Expected 1 target, got {len(targets_list)}"
        return targets_list[0]

    def test_target_retry_is_2(self, template: dict) -> None:
        tgt = self._target(template)
        retry = tgt.get("RetryPolicy", {}).get("MaximumRetryAttempts")
        assert retry == 2, (
            f"RetryPolicy.MaximumRetryAttempts must be 2, got {retry!r}"
        )

    def test_target_has_dlq(self, template: dict) -> None:
        tgt = self._target(template)
        dlq_config = tgt.get("DeadLetterConfig", {})
        assert dlq_config.get("Arn"), (
            "Target DeadLetterConfig.Arn must be set (DLQ required by spec)"
        )

    def test_target_dlq_references_sqs_queue(self, template: dict) -> None:
        tgt = self._target(template)
        arn = _resolve(tgt.get("DeadLetterConfig", {}).get("Arn"), template)
        assert "sqs" in str(arn).lower(), (
            f"DeadLetterConfig.Arn {arn!r} does not reference an SQS queue"
        )


# ---------------------------------------------------------------------------
# 3b. Lambda async invoke config: retries + on_failure destination
# ---------------------------------------------------------------------------

class TestEventInvokeConfig:

    def _config_props(self, t: dict) -> dict:
        configs = _of_type(t, "AWS::Lambda::EventInvokeConfig")
        assert len(configs) == 1, (
            f"Expected exactly 1 AWS::Lambda::EventInvokeConfig, got {len(configs)}"
        )
        return next(iter(configs.values()))["Properties"]

    def test_max_retry_attempts_is_2(self, template: dict) -> None:
        """Lambda must retry the async invocation exactly 2 times before DLQ."""
        props = self._config_props(template)
        assert props.get("MaximumRetryAttempts") == 2, (
            f"MaximumRetryAttempts must be 2, got {props.get('MaximumRetryAttempts')!r}"
        )

    def test_no_on_failure_destination(self, template: dict) -> None:
        """Review cycle 2 W1: no destination (it would wrap the event under requestPayload)."""
        props = self._config_props(template)
        assert "DestinationConfig" not in props

    def test_function_dlq_is_the_queue(self, template: dict) -> None:
        """Failed async invocations land in the DLQ with the raw event as the body."""
        p = _lambda_fn(template)["Properties"]
        dest = _resolve(p.get("DeadLetterConfig", {}).get("TargetArn"), template)
        assert dest == f"arn:aws:sqs:{_REGION}:{_ACCOUNT}:cms-{_STAGE}-owner-visit-history-dlq"

    def test_role_managed_policies_basic_execution_only(self, template: dict) -> None:
        """Review cycle 2: only the basic execution managed policy, no inline Policies on the role."""
        fn = _lambda_fn(template)["Properties"]
        role_lid = fn["Role"]["Fn::GetAtt"][0]
        role = template["Resources"][role_lid]["Properties"]
        arns = [_resolve(a, template) for a in role.get("ManagedPolicyArns", [])]
        assert arns == ["arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"]
        assert "Policies" not in role


# ---------------------------------------------------------------------------
# 4. SQS DLQ properties
# ---------------------------------------------------------------------------

class TestDlq:

    def _dlq_props(self, t: dict) -> dict:
        queues = _sqs_queues(t)
        # Find the DLQ by name pattern
        for props in queues.values():
            p = props.get("Properties", {})
            name = _resolve(p.get("QueueName", ""))
            if "dlq" in str(name).lower() or "owner-visit-history" in str(name).lower():
                return p
        pytest.fail("No DLQ found in SQS queues")

    def test_dlq_retention_14_days(self, template: dict) -> None:
        p = self._dlq_props(template)
        retention = p.get("MessageRetentionPeriod")
        assert retention == _DLQ_RETENTION_SECONDS, (
            f"DLQ MessageRetentionPeriod must be {_DLQ_RETENTION_SECONDS} (14 days), "
            f"got {retention!r}"
        )


# ---------------------------------------------------------------------------
# 5. Ledger table
# ---------------------------------------------------------------------------

class TestLedgerTable:

    def _ledger_props(self, t: dict) -> tuple[dict, dict]:
        """Return (resource_dict, properties_dict) for the ledger table."""
        tables = _of_type(t, "AWS::DynamoDB::Table")
        for logical_id, resource in tables.items():
            p = resource.get("Properties", {})
            name = _resolve(p.get("TableName", ""))
            if "owner-visit-ledger" in str(name):
                return resource, p
        pytest.fail("No owner-visit-ledger DynamoDB table found")

    def test_ledger_billing_pay_per_request(self, template: dict) -> None:
        _, p = self._ledger_props(template)
        assert p.get("BillingMode") == "PAY_PER_REQUEST"

    def test_ledger_pitr_enabled(self, template: dict) -> None:
        _, p = self._ledger_props(template)
        pitr = p.get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True, (
            "Ledger table must have PITR enabled"
        )

    def test_ledger_retain(self, template: dict) -> None:
        resource, _ = self._ledger_props(template)
        assert resource.get("DeletionPolicy") == "Retain", (
            "Ledger table DeletionPolicy must be Retain"
        )
        assert resource.get("UpdateReplacePolicy") == "Retain", (
            "Ledger table UpdateReplacePolicy must be Retain"
        )

    def test_ledger_pk_is_ro_id(self, template: dict) -> None:
        _, p = self._ledger_props(template)
        key_schema = p.get("KeySchema", [])
        hash_key = next((k for k in key_schema if k["KeyType"] == "HASH"), None)
        assert hash_key is not None, "Ledger table has no HASH key"
        assert hash_key["AttributeName"] == "ro_id", (
            f"Expected PK ro_id, got {hash_key['AttributeName']!r}"
        )
        # Sort key must be absent (single-key table)
        range_key = next((k for k in key_schema if k["KeyType"] == "RANGE"), None)
        assert range_key is None, "Ledger table must have no sort key"


# ---------------------------------------------------------------------------
# 6. Alarms
# ---------------------------------------------------------------------------

class TestAlarms:

    def _alarm_props(self, t: dict, name_fragment: str) -> dict:
        for res in _cw_alarms(t).values():
            p = res.get("Properties", {})
            if name_fragment in str(p.get("AlarmName", "")):
                return p
        pytest.fail(f"No CloudWatch alarm containing {name_fragment!r} in AlarmName")

    def _resolved_actions(self, props: dict, key: str) -> list[str]:
        return [_resolve(a) for a in props.get(key, [])]

    def test_errors_alarm_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert self._resolved_actions(p, "AlarmActions") == [_TOPIC_ARN], (
            f"errors AlarmActions must be [{_TOPIC_ARN!r}]"
        )

    def test_errors_alarm_ok_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert self._resolved_actions(p, "OKActions") == [_TOPIC_ARN]

    def test_dlq_alarm_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "dlq-depth")
        assert self._resolved_actions(p, "AlarmActions") == [_TOPIC_ARN], (
            f"DLQ alarm AlarmActions must be [{_TOPIC_ARN!r}]"
        )

    def test_dlq_alarm_ok_actions(self, template: dict) -> None:
        p = self._alarm_props(template, "dlq-depth")
        assert self._resolved_actions(p, "OKActions") == [_TOPIC_ARN]

    def test_errors_alarm_threshold(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert p.get("Threshold") == 1

    def test_dlq_alarm_threshold(self, template: dict) -> None:
        p = self._alarm_props(template, "dlq-depth")
        assert p.get("Threshold") == 1


# ---------------------------------------------------------------------------
# 7. IAM statements
# ---------------------------------------------------------------------------

class TestIam:

    def _ddb_stmts(self, t: dict) -> list[dict]:
        return [
            s for s in _all_iam_statements(t)
            if any(a.lower().startswith("dynamodb:") for a in _actions_as_set(s))
        ]

    # ── exact writer-role policy (C2) ────────────────────────────────────

    def test_writer_role_policy_exact(self, template: dict) -> None:
        """Every statement in the writer role's policy matches the literal expected list.

        Sorted by (sid, actions, resources) so order-independent.  Catches IAM
        scope widening (S1 PutItem on RO table, S2 DeleteItem on service-history,
        S3 extra KMS alias) and an inadvertently widened sqs grant.
        """
        stmts = _writer_role_statements(template)

        _DLQ_ARN = (
            f"arn:aws:sqs:{_REGION}:{_ACCOUNT}:cms-{_STAGE}-owner-visit-history-dlq"
        )
        _LEDGER_ARN = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_LEDGER_TABLE}"
        )
        _KMS_COND = json.dumps(
            {
                "ForAnyValue:StringEquals": {
                    "kms:ResourceAliases": [_DMS_KMS_ALIAS],
                },
                "StringEquals": {
                    "kms:ViaService": f"dynamodb.{_REGION}.amazonaws.com",
                },
            },
            sort_keys=True,
        )

        expected = sorted([
            (
                "",
                ("sqs:SendMessage",),
                (_DLQ_ARN,),
                "{}",
            ),
            (
                "DmsRepairOrdersGetItem",
                ("dynamodb:GetItem",),
                (f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_DMS_RO_TABLE}",),
                "{}",
            ),
            (
                "DmsRooftopsGetItem",
                ("dynamodb:GetItem",),
                (f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_DMS_ROOFTOPS_TABLE}",),
                "{}",
            ),
            (
                "CmsVehiclesGetItem",
                ("dynamodb:GetItem",),
                (f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_VEHICLES_TABLE}",),
                "{}",
            ),
            (
                "CmsVehiclesQueryVinIndex",
                ("dynamodb:Query",),
                (
                    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}"
                    f":table/{_VEHICLES_TABLE}/index/{_VIN_INDEX}",
                ),
                "{}",
            ),
            (
                "CmsServiceHistoryPutGet",
                ("dynamodb:GetItem", "dynamodb:PutItem"),
                (f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_SERVICE_HISTORY_TABLE}",),
                "{}",
            ),
            (
                "LedgerReadWrite",
                ("dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"),
                (_LEDGER_ARN,),
                "{}",
            ),
            (
                "DmsTableKmsDecrypt",
                ("kms:Decrypt", "kms:DescribeKey"),
                (f"arn:aws:kms:{_REGION}:{_ACCOUNT}:key/*",),
                _KMS_COND,
            ),
        ])

        actual = sorted([_canon_stmt(s, template) for s in stmts])

        assert actual == expected, (
            "Writer role policy mismatch.\n"
            + "\n".join(
                f"  ACTUAL  : {a}"
                for a in actual
                if a not in expected
            )
            + "\n".join(
                f"  MISSING : {e}"
                for e in expected
                if e not in actual
            )
        )

    def test_sqs_send_message_scoped_to_dlq_only(self, template: dict) -> None:
        """The writer role may sqs:SendMessage only to the DLQ, not any other queue."""
        _DLQ_ARN = (
            f"arn:aws:sqs:{_REGION}:{_ACCOUNT}:cms-{_STAGE}-owner-visit-history-dlq"
        )
        for s in _writer_role_statements(template):
            actions = _actions_as_set(s)
            if "sqs:SendMessage" not in actions:
                continue
            for r in _resources_as_strings(s, template):
                assert r == _DLQ_ARN, (
                    f"sqs:SendMessage must be scoped to the DLQ {_DLQ_ARN!r} only, "
                    f"but found resource {r!r}"
                )

    # ── no wildcard on DynamoDB ───────────────────────────────────────────

    def test_no_star_dynamodb_resource(self, template: dict) -> None:
        """PutItem (and all DDB actions) must have exact table ARNs, never '*'."""
        for stmt in self._ddb_stmts(template):
            for r in _resources_as_strings(stmt, template):
                assert r != "*" and not r.endswith(":*"), (
                    f"Wildcard resource {r!r} on DynamoDB statement "
                    f"actions={sorted(_actions_as_set(stmt))!r}"
                )

    # ── DMS repair-orders ─────────────────────────────────────────────────

    def test_dms_repair_orders_get_item(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_DMS_RO_TABLE}"
        )
        found = any(
            "dynamodb:GetItem" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No GetItem grant on {expected_resource!r}"

    def test_dms_repair_orders_no_scan(self, template: dict) -> None:
        for stmt in _all_iam_statements(template):
            for r in _resources_as_strings(stmt, template):
                if _DMS_RO_TABLE in r and "index" not in r:
                    assert "dynamodb:Scan" not in _actions_as_set(stmt), (
                        "Scan must not be granted on the DMS repair-orders table"
                    )

    # ── DMS rooftops ──────────────────────────────────────────────────────

    def test_dms_rooftops_get_item(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_DMS_ROOFTOPS_TABLE}"
        )
        found = any(
            "dynamodb:GetItem" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No GetItem grant on {expected_resource!r}"

    # ── CMS vehicles ──────────────────────────────────────────────────────

    def test_cms_vehicles_get_item(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_VEHICLES_TABLE}"
        )
        found = any(
            "dynamodb:GetItem" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No GetItem grant on vehicles table {expected_resource!r}"

    def test_cms_vehicles_query_vin_index(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}"
            f":table/{_VEHICLES_TABLE}/index/{_VIN_INDEX}"
        )
        found = any(
            "dynamodb:Query" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No Query grant on vin-index {expected_resource!r}"

    def test_no_scan_on_vehicles_table(self, template: dict) -> None:
        """Scan must not be granted on the vehicles TABLE (index Query is fine)."""
        for stmt in _all_iam_statements(template):
            for r in _resources_as_strings(stmt, template):
                if _VEHICLES_TABLE in r and "index" not in r:
                    assert "dynamodb:Scan" not in _actions_as_set(stmt), (
                        "Scan must not be granted on the vehicles table"
                    )

    def test_no_query_on_vehicles_table(self, template: dict) -> None:
        """Query must be scoped to the VIN index, not the full table."""
        for stmt in _all_iam_statements(template):
            if "dynamodb:Query" not in _actions_as_set(stmt):
                continue
            for r in _resources_as_strings(stmt, template):
                if _VEHICLES_TABLE in r and "index" not in r:
                    pytest.fail(
                        f"dynamodb:Query granted on vehicles TABLE {r!r}; "
                        "must be scoped to the vin-index only"
                    )

    # ── CMS service-history ───────────────────────────────────────────────

    def test_service_history_put_item(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_SERVICE_HISTORY_TABLE}"
        )
        found = any(
            "dynamodb:PutItem" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No PutItem grant on service-history {expected_resource!r}"

    def test_service_history_get_item(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_SERVICE_HISTORY_TABLE}"
        )
        found = any(
            "dynamodb:GetItem" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No GetItem grant on service-history {expected_resource!r}"

    # ── Ledger ────────────────────────────────────────────────────────────

    def test_ledger_put_item(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_LEDGER_TABLE}"
        )
        found = any(
            "dynamodb:PutItem" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No PutItem grant on ledger {expected_resource!r}"

    def test_ledger_get_item(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_LEDGER_TABLE}"
        )
        found = any(
            "dynamodb:GetItem" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No GetItem grant on ledger {expected_resource!r}"

    def test_ledger_update_item(self, template: dict) -> None:
        expected_resource = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_LEDGER_TABLE}"
        )
        found = any(
            "dynamodb:UpdateItem" in _actions_as_set(s)
            and expected_resource in _resources_as_strings(s, template)
            for s in _all_iam_statements(template)
        )
        assert found, f"No UpdateItem grant on ledger {expected_resource!r}"

    # ── KMS ───────────────────────────────────────────────────────────────

    def test_dms_kms_decrypt(self, template: dict) -> None:
        """kms:Decrypt must exist scoped to the DMS CMK alias via ViaService."""
        expected_resource = f"arn:aws:kms:{_REGION}:{_ACCOUNT}:key/*"
        found = False
        for stmt in _kms_stmts(template):
            if "kms:Decrypt" not in _actions_as_set(stmt):
                continue
            resources = _resources_as_strings(stmt, template)
            if expected_resource not in resources:
                continue
            conds = stmt.get("Condition", {})
            via_service = conds.get("StringEquals", {}).get("kms:ViaService", "")
            aliases = conds.get("ForAnyValue:StringEquals", {}).get("kms:ResourceAliases", [])
            if f"dynamodb.{_REGION}.amazonaws.com" in str(via_service):
                if _DMS_KMS_ALIAS in aliases:
                    found = True
                    break
        assert found, (
            f"No kms:Decrypt statement with ViaService=dynamodb.{_REGION}.amazonaws.com "
            f"and ResourceAliases=[{_DMS_KMS_ALIAS!r}] on resource {expected_resource!r}"
        )

    def test_dms_kms_describe_key(self, template: dict) -> None:
        """kms:DescribeKey must accompany kms:Decrypt (same statement or separate)."""
        found = any(
            "kms:DescribeKey" in _actions_as_set(s)
            for s in _kms_stmts(template)
        )
        assert found, "No kms:DescribeKey statement found"

    def test_kms_resource_scoped_by_via_service_not_star(self, template: dict) -> None:
        """The KMS key/* wildcard must be scoped by kms:ViaService condition."""
        for stmt in _kms_stmts(template):
            for r in _resources_as_strings(stmt, template):
                if r.endswith(":key/*"):
                    conds = stmt.get("Condition", {})
                    via = conds.get("StringEquals", {}).get("kms:ViaService", "")
                    assert via, (
                        f"KMS resource {r!r} has no kms:ViaService condition — "
                        "wildcard key/* must always be scoped by ViaService"
                    )


# ---------------------------------------------------------------------------
# 8. Lambda function properties
# ---------------------------------------------------------------------------

class TestLambdaFunction:

    def test_lambda_runtime(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        assert p.get("Runtime") == "python3.13", (
            f"Runtime must be python3.13, got {p.get('Runtime')!r}"
        )

    def test_lambda_timeout_30s(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        assert p.get("Timeout") == 30, (
            f"Timeout must be 30 s, got {p.get('Timeout')!r}"
        )

    def test_lambda_handler(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        assert p.get("Handler") == "handler.handler"

    def test_lambda_no_reserved_concurrency(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        assert "ReservedConcurrentExecutions" not in p, (
            "Reserved concurrency must not be set (spec: not set)"
        )

    def test_lambda_logging_format_json(self, template: dict) -> None:
        """Lambda must use JSON logging format so structured logs reach CloudWatch."""
        p = _lambda_fn(template)["Properties"]
        log_cfg = p.get("LoggingConfig", {})
        assert log_cfg.get("LogFormat") == "JSON", (
            f"LoggingConfig.LogFormat must be 'JSON', got {log_cfg.get('LogFormat')!r}"
        )

    def test_lambda_application_log_level_info(self, template: dict) -> None:
        """Lambda application log level must be INFO so handler INFO lines appear."""
        p = _lambda_fn(template)["Properties"]
        log_cfg = p.get("LoggingConfig", {})
        assert log_cfg.get("ApplicationLogLevel") == "INFO", (
            f"LoggingConfig.ApplicationLogLevel must be 'INFO', "
            f"got {log_cfg.get('ApplicationLogLevel')!r}"
        )

    def test_lambda_env_keys_exact(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        actual = frozenset(p.get("Environment", {}).get("Variables", {}).keys())
        assert actual == _EXPECTED_ENV_KEYS, (
            f"Env key mismatch.\n"
            f"  Expected: {sorted(_EXPECTED_ENV_KEYS)}\n"
            f"  Actual:   {sorted(actual)}\n"
            f"  Extra:    {sorted(actual - _EXPECTED_ENV_KEYS)}\n"
            f"  Missing:  {sorted(_EXPECTED_ENV_KEYS - actual)}"
        )

    def test_lambda_env_dms_ro_table(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        env = p.get("Environment", {}).get("Variables", {})
        assert env.get("DMS_REPAIR_ORDERS_TABLE") == _DMS_RO_TABLE

    def test_lambda_env_dms_rooftops_table(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        env = p.get("Environment", {}).get("Variables", {})
        assert env.get("DMS_ROOFTOPS_TABLE") == _DMS_ROOFTOPS_TABLE

    def test_lambda_env_vehicles_table(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        env = p.get("Environment", {}).get("Variables", {})
        assert env.get("VEHICLES_TABLE") == _VEHICLES_TABLE

    def test_lambda_env_service_history_table(self, template: dict) -> None:
        p = _lambda_fn(template)["Properties"]
        env = p.get("Environment", {}).get("Variables", {})
        assert env.get("SERVICE_HISTORY_TABLE") == _SERVICE_HISTORY_TABLE

    def test_lambda_env_ledger_table(self, template: dict) -> None:
        """LEDGER_TABLE env var must resolve to the ledger table name."""
        p = _lambda_fn(template)["Properties"]
        env = p.get("Environment", {}).get("Variables", {})
        ledger_val = _resolve(env.get("LEDGER_TABLE"), template)
        assert _LEDGER_TABLE in str(ledger_val), (
            f"LEDGER_TABLE env resolves to {ledger_val!r}, expected to contain {_LEDGER_TABLE!r}"
        )

    def test_lambda_asset_excludes_tests_dir(self) -> None:
        """The staged Lambda asset must NOT contain a tests/ directory."""
        try:
            assembly = _synth_assembly()
        except Exception as exc:
            pytest.skip(f"Could not synthesise assembly: {exc}")

        stack = assembly.get_stack_by_name(_STACK_NAME)
        template = json.loads(json.dumps(stack.template))

        fn_resource = _lambda_fn(template)
        metadata = fn_resource.get("Metadata", {})
        asset_rel_path = metadata.get("aws:asset:path")
        if not asset_rel_path:
            pytest.fail("No aws:asset:path in Lambda metadata — _synth_assembly must pass context aws:cdk:enable-asset-metadata:True")

        asset_dir = Path(assembly.directory) / asset_rel_path
        if not asset_dir.is_dir():
            pytest.fail(f"Staged asset dir {asset_dir} does not exist")

        # Must have handler.py
        assert (asset_dir / "handler.py").exists(), (
            f"handler.py not found in staged asset dir {asset_dir}"
        )
        # Must NOT have tests/
        assert not (asset_dir / "tests").exists(), (
            f"tests/ directory was staged in the Lambda asset {asset_dir}; "
            "it must be excluded"
        )



# ---------------------------------------------------------------------------
# Security review cycle 1 suggestions (architect)
# ---------------------------------------------------------------------------

def test_rule_is_same_account_only(template: dict) -> None:
    rule = next(iter(_events_rules(template).values()))["Properties"]
    ep = rule["EventPattern"] if isinstance(rule["EventPattern"], dict) else json.loads(rule["EventPattern"])
    assert [_resolve(a) for a in ep.get("account", [])] == [_ACCOUNT]


def test_dead_letter_errors_alarm(template: dict) -> None:
    alarms = [r["Properties"] for r in _cw_alarms(template).values()
              if "dead-letter-errors" in str(r["Properties"].get("AlarmName", ""))]
    assert len(alarms) == 1
    p = alarms[0]
    assert p["MetricName"] == "DeadLetterErrors" and p["Namespace"] == "AWS/Lambda"
    assert p["Threshold"] == 1
    assert [_resolve(a) for a in p["AlarmActions"]] == [_TOPIC_ARN]
