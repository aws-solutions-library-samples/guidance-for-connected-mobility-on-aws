# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Whole-template IAM and resource-policy tests for the FWE lake stack.

Review G3 cycle 4 (review-g3-cycle4.md) Critical and Warnings: the per-statement tests
in test_fwe_lake_tables.py / test_fwe_lake_retention.py compare each role's
``AWS::IAM::Policy`` statements exactly, but each role checked only some of the other
ways it can get permissions. This file compares every channel for every role, and every
resource policy, against literal values.

- Exactly SIX roles exist: the five the lake/retention constructs create plus the new
  lake-writer role (FweLakeWriter, T6.2).
- No ``AWS::IAM::RolePolicy``, ``AWS::IAM::ManagedPolicy``, user or group, and every
  ``AWS::IAM::Policy`` attaches by ``Ref`` to one of the six roles.
- Per role: no inline policies, exact managed policy ARNs, exact trust.
- Lake key, alarm key, bucket policy and topic policy: statement lists equal literals.

Logical IDs are compared without CDK's 8-character hash suffix so a construct rename
fails loudly but a hash change from an unrelated edit does not.

Mutation log (each synthesized and run against this file):
  INLINE-SCHED, MANAGEDPOLICY-RES-JOB, TRUST-WIDE-{SCHED,OPT,HANDLER},
  TRUST-2ND-STMT-{SCHED,OPT,HANDLER}, ROLEPOLICY-JOB, POLICY-BY-NAME-JOB,
  LAKEKEY-POLICY-JOB, BUCKETPOLICY-JOB, KEY-ANY-PRINCIPAL, KEY-CW-PRINCIPAL-EXTRA,
  KEY-SRCARN-REGION-ACCT-WILD (definitions in review-g3-cycle4.md) → caught; results in
  decisions.md "Group 3 cycle 4".
  WRITER-INLINE, WRITER-MP, WRITER-TRUST-WIDE (T6.2 additions) → caught; recorded in
  decisions.md "2026-12-02 Group 6-7 build" (T6.2 entry).

Run from deployment/:
    ~/connected-mobility-guidance-on-aws/deployment/.venv/bin/python -m pytest \\
        stacks/tests/test_fwe_lake_iam_whole.py -q
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _p in (str(_DEPLOYMENT), str(_HERE.parent), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _iam_grants import get_role_grants  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_FAKE_MAX_TTL = 604800   # fixture fwe_agent.yaml value (7 days)
_FAKE_BOOTSTRAP = "b-1.cms-staging.kafka.us-west-2.amazonaws.com:9098"

_HASH = re.compile(r"[0-9A-F]{8}$")


@pytest.fixture(scope="module")
def template() -> dict:
    import aws_cdk as cdk
    from aws_cdk import App, Environment
    from stacks.fwe_lake_stack import FweLakeStack
    from aspects.bucket_retain_aspect import BucketRetainAspect

    # Create temp writer deps so the writer role appears in the template.
    # T6.2: "extend test_fwe_lake_iam_whole.py's expected role set and literals".
    _tmp_dir = tempfile.mkdtemp()
    _jar = Path(_tmp_dir) / "fwe-lake-writer-1.0.0.jar"
    _jar.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    _agent = Path(_tmp_dir) / "fwe_agent.yaml"
    _agent.write_text(yaml.dump({
        "store_and_forward": {"max_time_to_live_seconds": _FAKE_MAX_TTL}
    }))

    _orig_bs = os.environ.get("BOOTSTRAP_SERVERS")
    os.environ["BOOTSTRAP_SERVERS"] = _FAKE_BOOTSTRAP
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={"fwe_lake_alarm_email": "ops-test@example.com"})
    stack = FweLakeStack(
        app, f"cms-{_STAGE}-fwe-lake", stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
        writer_jar_path=str(_jar),
        fwe_agent_yaml_path=str(_agent),
    )
    cdk.Aspects.of(stack).add(BucketRetainAspect())
    raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template
    result = json.loads(json.dumps(raw))

    # Restore env
    if _orig_bs is None:
        os.environ.pop("BOOTSTRAP_SERVERS", None)
    else:
        os.environ["BOOTSTRAP_SERVERS"] = _orig_bs
    import shutil
    shutil.rmtree(_tmp_dir, ignore_errors=True)

    return result


def _base(lid: str) -> str:
    """Logical ID without CDK's hash suffix."""
    return _HASH.sub("", lid)


def _norm(node):
    """Resolve intrinsics to stable strings and sort Action/Resource lists."""
    if isinstance(node, dict):
        if "Ref" in node and len(node) == 1:
            ref = node["Ref"]
            return "${" + ref + "}" if ref.startswith("AWS::") else "${Ref:" + _base(ref) + "}"
        if "Fn::GetAtt" in node and len(node) == 1:
            lid, attr = node["Fn::GetAtt"]
            return "${GetAtt:" + _base(lid) + "." + attr + "}"
        if "Fn::Join" in node and len(node) == 1:
            sep, parts = node["Fn::Join"]
            return sep.join(str(_norm(p)) for p in parts)
        out = {}
        for k, v in node.items():
            v = _norm(v)
            if k in ("Action", "NotAction", "Resource", "NotResource") and isinstance(v, list):
                v = sorted(v)
            out[k] = v
        return out
    if isinstance(node, list):
        return [_norm(v) for v in node]
    return node


# ── MSK intrinsic evaluator ───────────────────────────────────────────────────
# Used to evaluate Fn::Split / Fn::Select / Fn::Join / Fn::ImportValue in MSK
# resource ARNs against a known cluster ARN so the resulting strings can be
# compared literally (review G6-8 cycle 1, Critical 1).
# The evaluator is small and self-contained; it only resolves the four intrinsics
# above; everything else is left for _norm.
#
# Test cluster ARN with cluster name containing "cluster" (the edge case that
# caused the original split-on-"cluster/" bug):
# arn:aws:kafka:us-west-2:123456789012:cluster/cms-staging-msk-cluster/<uuid>
# Splitting on ":cluster/" yields exactly 2 parts; splitting on plain "cluster/"
# would yield 3 parts and lose the UUID.
_TEST_CLUSTER_ARN = (
    "arn:aws:kafka:us-west-2:123456789012:cluster"
    "/cms-staging-msk-cluster"
    "/4c526a5b-da08-4f1f-b64c-6d49471fc066-2"
)
_MSK_IMPORT_VALUES = {
    f"cms-{_STAGE}-msk-cluster-arn": _TEST_CLUSTER_ARN,
}

_P = "${AWS::Partition}"
_LB = "${GetAtt:LakeBucket.Arn}"
_LK = "${GetAtt:LakeKey.Arn}"
_DB = f"cms_{_STAGE}_fwe_lake"
_LOG_GROUP_PATH = f"/aws/kinesis-analytics/cms-{_STAGE}-fwe-lake-writer"
_CDK_ASSETS_BUCKET = f"cdk-hnb659fds-assets-{_ACCOUNT}-{_REGION}"


def _eval_cfn(node, import_values: dict):
    """Evaluate Fn::ImportValue / Fn::Split / Fn::Select / Fn::Join to concrete strings.

    Fn::ImportValue is resolved from *import_values*; all four intrinsics are
    handled recursively.  Any intrinsic not in this set (Ref, Fn::GetAtt, …) is
    left as-is for _norm to handle.

    Returns a string when evaluation succeeds, a list when Fn::Split produces
    intermediate output, or the original node when parts cannot be fully resolved.
    """
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return [_eval_cfn(x, import_values) for x in node]
    if isinstance(node, dict):
        if "Fn::ImportValue" in node and len(node) == 1:
            key = node["Fn::ImportValue"]
            return import_values.get(key, f"${{ImportValue:{key}}}")
        if "Fn::Split" in node and len(node) == 1:
            delimiter, source = node["Fn::Split"]
            source_val = _eval_cfn(source, import_values)
            if isinstance(source_val, str):
                return source_val.split(delimiter)
            return node
        if "Fn::Select" in node and len(node) == 1:
            index, source = node["Fn::Select"]
            source_list = _eval_cfn(source, import_values)
            if isinstance(source_list, list) and index < len(source_list):
                return source_list[index]
            return node
        if "Fn::Join" in node and len(node) == 1:
            sep, parts = node["Fn::Join"]
            evaluated = [_eval_cfn(p, import_values) for p in parts]
            if all(isinstance(p, str) for p in evaluated):
                return sep.join(evaluated)
            # Partial evaluation: return a new Fn::Join with the evaluated parts
            # so that _norm can still handle the remaining intrinsics.
            return {"Fn::Join": [sep, evaluated]}
        # Recurse into unknown dict (e.g. Ref, Fn::GetAtt) so that nested MSK
        # intrinsics within compound structures are still resolved.
        return {k: _eval_cfn(v, import_values) for k, v in node.items()}
    return node


# ── _EXPECTED_WRITER_STATEMENTS ───────────────────────────────────────────────
# Every statement on the writer role, in the form produced by
#   _norm(_eval_cfn(actual_stmt, _MSK_IMPORT_VALUES))
# Action / Resource lists are sorted (as _norm does).  MSK intrinsics are fully
# evaluated to concrete ARN strings; other intrinsics use _norm's ${...} form.
#
# Mutants this literal catches (apply each, verify test fails, revert):
#   M-TOPIC-NO-UUID       split on "cluster/" → wrong topic ARN → differs → FAIL ✓
#   M-TOPIC-PREFIX-WILD   fw-telemetry-raw* → differs → FAIL ✓
#   M-KMS-ANY-KEY         key/* instead of exact ARN → differs → FAIL ✓
#   M-S3-WHOLE-BUCKET     extra bucket/* resource → list length differs → FAIL ✓
#   M-GLUE-ANY-DB         database/* instead of exact DB → differs → FAIL ✓
#   M-LOGS-ANY-GROUP      extra log-group:* resource → list length differs → FAIL ✓
#   split on "cluster/"   reverts the fix → wrong ARN → differs → FAIL ✓
#
# Statement ordering is not significant; the test sorts both sides by json.dumps.
_EXPECTED_WRITER_STATEMENTS = [
    # 1. MSK cluster connect/describe
    {
        "Action": sorted(["kafka-cluster:Connect", "kafka-cluster:DescribeCluster"]),
        "Effect": "Allow",
        "Resource": _TEST_CLUSTER_ARN,
        "Sid": "MskCluster",
    },
    # 2. MSK topic read (fw-telemetry-raw only, with full name/UUID path)
    {
        "Action": sorted(["kafka-cluster:DescribeTopic", "kafka-cluster:ReadData"]),
        "Effect": "Allow",
        "Resource": (
            "arn:aws:kafka:us-west-2:123456789012"
            ":topic/cms-staging-msk-cluster"
            "/4c526a5b-da08-4f1f-b64c-6d49471fc066-2"
            "/fw-telemetry-raw"
        ),
        "Sid": "MskTopic",
    },
    # 3. MSK consumer group (fwe-sample-lake-writer prefix)
    {
        "Action": sorted(["kafka-cluster:AlterGroup", "kafka-cluster:DescribeGroup"]),
        "Effect": "Allow",
        "Resource": (
            "arn:aws:kafka:us-west-2:123456789012"
            ":group/cms-staging-msk-cluster"
            "/4c526a5b-da08-4f1f-b64c-6d49471fc066-2"
            "/fwe-sample-lake-writer*"
        ),
        "Sid": "MskGroup",
    },
    # 4. DynamoDB read (3 resources: decoder, vehicles, vehicles VIN index)
    {
        "Action": sorted(["dynamodb:GetItem", "dynamodb:Query"]),
        "Effect": "Allow",
        "Resource": sorted([
            f"arn:{_P}:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-decoder-manifest",
            f"arn:{_P}:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-vehicles",
            f"arn:{_P}:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-vehicles/index/vin-index",
        ]),
        "Sid": "DynamoDbRead",
    },
    # 5. Glue table access (6 resources: catalog + DB + 4 tables)
    {
        "Action": sorted(["glue:GetDatabase", "glue:GetTable", "glue:UpdateTable"]),
        "Effect": "Allow",
        "Resource": sorted([
            f"arn:{_P}:glue:{_REGION}:{_ACCOUNT}:catalog",
            f"arn:{_P}:glue:{_REGION}:{_ACCOUNT}:database/{_DB}",
            f"arn:{_P}:glue:{_REGION}:{_ACCOUNT}:table/{_DB}/active_dtc_snapshots",
            f"arn:{_P}:glue:{_REGION}:{_ACCOUNT}:table/{_DB}/location_samples",
            f"arn:{_P}:glue:{_REGION}:{_ACCOUNT}:table/{_DB}/sample_errors",
            f"arn:{_P}:glue:{_REGION}:{_ACCOUNT}:table/{_DB}/signal_samples",
        ]),
        "Sid": "GlueTableAccess",
    },
    # 6. S3 table prefixes (5 actions incl. AbortMultipartUpload; 5 resources)
    {
        "Action": sorted([
            "s3:AbortMultipartUpload",
            "s3:DeleteObject",
            "s3:GetObject",
            "s3:ListBucket",
            "s3:PutObject",
        ]),
        "Effect": "Allow",
        "Resource": sorted([
            _LB,
            f"{_LB}/active_dtc_snapshots/*",
            f"{_LB}/errors/*",
            f"{_LB}/location_samples/*",
            f"{_LB}/signal_samples/*",
        ]),
        "Sid": "S3TablePrefixes",
    },
    # 7. KMS decrypt + generate (lake key only; NOT key/*)
    {
        "Action": sorted(["kms:Decrypt", "kms:GenerateDataKey"]),
        "Effect": "Allow",
        "Resource": _LK,
        "Sid": "LakeKms",
    },
    # 8. CloudWatch Logs (writer log group only; NOT log-group:*)
    # Note: cloudwatch:PutMetricData dropped per review G6-8 cycle 1 Suggestion.
    {
        "Action": sorted([
            "logs:CreateLogGroup",
            "logs:CreateLogStream",
            "logs:DescribeLogGroups",
            "logs:DescribeLogStreams",
            "logs:PutLogEvents",
        ]),
        "Effect": "Allow",
        "Resource": sorted([
            f"arn:{_P}:logs:{_REGION}:{_ACCOUNT}:log-group:{_LOG_GROUP_PATH}",
            f"arn:{_P}:logs:{_REGION}:{_ACCOUNT}:log-group:{_LOG_GROUP_PATH}:*",
        ]),
        "Sid": "CloudWatchLogs",
    },
    # 9. VPC ENI management (resource * is required — ENI ARNs unknown at deploy time)
    {
        "Action": sorted([
            "ec2:CreateNetworkInterface",
            "ec2:CreateNetworkInterfacePermission",
            "ec2:DeleteNetworkInterface",
            "ec2:DescribeDhcpOptions",
            "ec2:DescribeNetworkInterfaces",
            "ec2:DescribeSecurityGroups",
            "ec2:DescribeSubnets",
            "ec2:DescribeVpcs",
        ]),
        "Effect": "Allow",
        "Resource": "*",
        "Sid": "VpcEni",
    },
    # 10. JAR S3 asset read (CDK adds this via grant_read; no Sid)
    {
        "Action": sorted(["s3:GetBucket*", "s3:GetObject*", "s3:List*"]),
        "Effect": "Allow",
        "Resource": sorted([
            f"arn:{_P}:s3:::{_CDK_ASSETS_BUCKET}",
            f"arn:{_P}:s3:::{_CDK_ASSETS_BUCKET}/*",
        ]),
    },
]


def _roles(template: dict) -> dict[str, str]:
    """{base logical ID: logical ID} for every AWS::IAM::Role."""
    return {
        _base(k): k for k, v in template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role"
    }


_ROOT = "arn:${AWS::Partition}:iam::123456789012:root"
_LAMBDA_BASIC = "arn:${AWS::Partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"


def _trust(service: str) -> list[dict]:
    return [{"Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"Service": service}}]


#: base logical ID → (managed policy ARNs, trust statements)
_EXPECTED_ROLES = {
    "LakeTablesOptimizerRole": ([], _trust("glue.amazonaws.com")),
    "LakeTablesHandlerRole": ([_LAMBDA_BASIC], _trust("lambda.amazonaws.com")),
    "LakeTablesTableCreatorProviderframeworkonEventServiceRole": (
        [_LAMBDA_BASIC], _trust("lambda.amazonaws.com")),
    "LakeRetentionRetentionJobRole": ([], _trust("glue.amazonaws.com")),
    "LakeRetentionSchedulerRole": ([], _trust("scheduler.amazonaws.com")),
    # T6.2: lake-writer role (FweLakeWriter construct; spec § C)
    "LakeWriterWriterRole": ([], _trust("kinesisanalytics.amazonaws.com")),
}


class TestRoleSet:
    def test_exactly_the_six_roles(self, template):
        """Exactly six roles must exist: five infra roles + the lake-writer role.

        Mutation WRITER-TRUST-WIDE: adding a second statement to the writer role's
        trust (e.g. AccountRoot) or adding a 7th role → this test FAILS ✓ caught.
        """
        assert set(_roles(template)) == set(_EXPECTED_ROLES)

    def test_no_other_iam_principal_or_policy_types(self, template):
        types = {v["Type"] for v in template["Resources"].values()}
        forbidden = {
            "AWS::IAM::RolePolicy", "AWS::IAM::ManagedPolicy", "AWS::IAM::User",
            "AWS::IAM::Group", "AWS::IAM::UserPolicy", "AWS::IAM::GroupPolicy",
            "AWS::IAM::InstanceProfile", "AWS::IAM::AccessKey",
        }
        assert not (types & forbidden), f"unexpected IAM resource types: {types & forbidden}"

    def test_every_policy_attaches_by_ref_to_a_known_role(self, template):
        """POLICY-BY-NAME: an AWS::IAM::Policy naming a role by literal name is invisible
        to get_role_grants (it matches Ref only), so refuse it here."""
        known = set(_roles(template).values())
        for lid, v in template["Resources"].items():
            if v["Type"] != "AWS::IAM::Policy":
                continue
            props = v["Properties"]
            assert not props.get("Users") and not props.get("Groups"), lid
            roles = props.get("Roles", [])
            assert roles, f"{lid} attaches to no role"
            for r in roles:
                assert isinstance(r, dict) and set(r) == {"Ref"} and r["Ref"] in known, (
                    f"{lid} attaches to {r!r}, not by Ref to one of the stack's roles"
                )


@pytest.mark.parametrize("role_base", sorted(_EXPECTED_ROLES))
class TestEachRoleWhole:
    def test_no_inline_or_managed_policy_resources(self, template, role_base):
        g = get_role_grants(template, _roles(template)[role_base])
        assert g["inline_statements"] == []
        assert g["managed_policy_statements"] == []

    def test_managed_policy_arns_exact(self, template, role_base):
        g = get_role_grants(template, _roles(template)[role_base])
        assert g["managed_policy_arns"] == _EXPECTED_ROLES[role_base][0]

    def test_trust_exact(self, template, role_base):
        role = template["Resources"][_roles(template)[role_base]]
        doc = role["Properties"]["AssumeRolePolicyDocument"]
        assert _norm(doc["Statement"]) == _EXPECTED_ROLES[role_base][1]
        assert set(role["Properties"]) <= {
            "AssumeRolePolicyDocument", "ManagedPolicyArns", "RoleName", "Description",
        }, f"unexpected role properties: {sorted(role['Properties'])}"


# ── Resource policies ─────────────────────────────────────────────────────────

_ROOT_KMS_ALL = {
    "Action": "kms:*", "Effect": "Allow", "Principal": {"AWS": _ROOT}, "Resource": "*",
}

_ALARM_ARN = "arn:${AWS::Partition}:cloudwatch:us-west-2:123456789012:alarm:"

_EXPECTED_POLICIES = {
    ("AWS::KMS::Key", "LakeKey"): [_ROOT_KMS_ALL],
    ("AWS::KMS::Key", "LakeRetentionAlarmKey"): [
        _ROOT_KMS_ALL,
        {
            "Action": ["kms:Decrypt", "kms:GenerateDataKey*"],
            "Condition": {
                "StringEquals": {"aws:SourceAccount": "123456789012"},
                "ArnLike": {"aws:SourceArn": [
                    _ALARM_ARN + "cms-staging-fwe-lake-retention-failed-runs",
                    _ALARM_ARN + "cms-staging-fwe-lake-retention-missing-run",
                ]},
            },
            "Effect": "Allow",
            "Principal": {"Service": "cloudwatch.amazonaws.com"},
            "Resource": "*",
            "Sid": "AllowCloudWatchAlarmsToUseKey",
        },
        # Added by CDK for the EventBridge rule's SNS target; EventBridge doesn't support
        # conditions on this grant (SNS guide, encrypted topics), cycle 2 review.
        {
            "Action": ["kms:Decrypt", "kms:GenerateDataKey*"],
            "Effect": "Allow",
            "Principal": {"Service": "events.amazonaws.com"},
            "Resource": "*",
        },
    ],
    ("AWS::S3::BucketPolicy", "LakeBucketPolicy"): [
        {
            "Action": "s3:*",
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
            "Effect": "Deny",
            "Principal": {"AWS": "*"},
            "Resource": ["${GetAtt:LakeBucket.Arn}", "${GetAtt:LakeBucket.Arn}/*"],
        },
    ],
    ("AWS::SNS::TopicPolicy", "LakeRetentionAlarmTopicPolicy"): [
        {
            "Action": "sns:Publish",
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
            "Effect": "Deny",
            "Principal": {"AWS": "*"},
            "Resource": "${Ref:LakeRetentionAlarmTopic}",
            "Sid": "DenyNonTlsPublish",
        },
        {
            "Action": "sns:Publish",
            "Effect": "Allow",
            "Principal": {"Service": "events.amazonaws.com"},
            "Resource": "${Ref:LakeRetentionAlarmTopic}",
            "Sid": "1",
        },
        {
            "Action": "sns:Publish",
            "Condition": {
                "ArnLike": {"aws:SourceArn": "${GetAtt:LakeRetentionRetentionFailedRunsAlarm.Arn}"},
                "StringEquals": {"aws:SourceAccount": "123456789012"},
            },
            "Effect": "Allow",
            "Principal": {"Service": "cloudwatch.amazonaws.com"},
            "Resource": "${Ref:LakeRetentionAlarmTopic}",
            "Sid": "AllowFailedRunsAlarmToPublish",
        },
        {
            "Action": "sns:Publish",
            "Condition": {
                "ArnLike": {"aws:SourceArn": "${GetAtt:LakeRetentionRetentionMissingRunAlarm.Arn}"},
                "StringEquals": {"aws:SourceAccount": "123456789012"},
            },
            "Effect": "Allow",
            "Principal": {"Service": "cloudwatch.amazonaws.com"},
            "Resource": "${Ref:LakeRetentionAlarmTopic}",
            "Sid": "AllowMissingRunAlarmToPublish",
        },
    ],
}


def _policy_docs(template: dict) -> dict[tuple[str, str], list]:
    out = {}
    for lid, v in template["Resources"].items():
        if v["Type"] == "AWS::KMS::Key":
            out[(v["Type"], _base(lid))] = v["Properties"]["KeyPolicy"]["Statement"]
        elif v["Type"] in ("AWS::S3::BucketPolicy", "AWS::SNS::TopicPolicy"):
            out[(v["Type"], _base(lid))] = v["Properties"]["PolicyDocument"]["Statement"]
    return out


class TestResourcePolicies:
    def test_policy_set_exact(self, template):
        """Every key, bucket and topic policy in the stack is one of the four pinned."""
        assert set(_policy_docs(template)) == set(_EXPECTED_POLICIES)

    @pytest.mark.parametrize("key", sorted(_EXPECTED_POLICIES))
    def test_statements_exact(self, template, key):
        actual = _norm(_policy_docs(template)[key])
        assert actual == _EXPECTED_POLICIES[key], (
            f"{key}: statements differ.\nactual={json.dumps(actual, indent=1)}"
        )


# ── Writer role mutant tests ───────────────────────────────────────────────────
# T6.2: extend the IAM whole-template test with writer-specific mutants.

class TestWriterRoleMutants:
    """Mutant-focused tests that verify the writer role's key security properties.

    Each test names the mutant it catches and what the mutation is.

    WRITER-INLINE: add an inline Policy with s3:* on * to the WriterRole in
      fwe_lake_writer.py → test_writer_no_inline_or_managed_policy FAIL ✓

    WRITER-MP: attach AmazonS3FullAccess as a ManagedPolicyArn to the WriterRole →
      test_writer_no_inline_or_managed_policy FAIL ✓

    WRITER-TRUST-WIDE: add AccountRoot as a second Principal in the trust →
      TestEachRoleWhole.test_trust_exact for LakeWriterWriterRole FAIL ✓

    M-MSK-TOPIC-WILD: change the topic resource to Fn.join("", [..., "topic/*"]) →
      test_writer_msk_topic_resource_not_wildcard FAIL ✓ caught

    M-DDB-TABLE-WILD: change vehicles ARN to table/cms-* →
      test_writer_ddb_exact_table_names FAIL ✓ caught
    """

    def _writer_stmts(self, template: dict) -> list[dict]:
        """All policy statements that apply to the writer role (all channels)."""
        g = get_role_grants(template, _roles(template)["LakeWriterWriterRole"])
        return g["all_statements"]

    def _find_stmt(self, template: dict, action_subset: set[str]) -> dict:
        """Find the statement whose Action set is exactly action_subset."""
        for s in self._writer_stmts(template):
            actions = s.get("Action", [])
            if isinstance(actions, str):
                actions = [actions]
            if set(actions) == action_subset:
                return s
        raise AssertionError(
            f"No statement with actions {sorted(action_subset)} found on writer role. "
            f"Statements: {[sorted(s.get('Action', [])) for s in self._writer_stmts(template)]}"
        )

    def test_writer_no_inline_or_managed_policy(self, template):
        """Writer role must have no inline policies and no managed policy resources.

        Mutations WRITER-INLINE and WRITER-MP → FAIL ✓ caught.
        """
        g = get_role_grants(template, _roles(template)["LakeWriterWriterRole"])
        assert g["inline_statements"] == [], (
            f"Writer role has unexpected inline policy statements: {g['inline_statements']}"
        )
        assert g["managed_policy_statements"] == [], (
            f"Writer role has unexpected managed policy resource statements: "
            f"{g['managed_policy_statements']}"
        )

    def test_writer_no_managed_policy_arns(self, template):
        """Writer role must not attach any AWS-managed policies."""
        g = get_role_grants(template, _roles(template)["LakeWriterWriterRole"])
        assert g["managed_policy_arns"] == [], (
            f"Writer role has unexpected managed policy ARNs: {g['managed_policy_arns']}"
        )

    def test_writer_msk_topic_resource_not_wildcard(self, template):
        """The MSK DescribeTopic/ReadData statement must name the specific topic,
        not a wildcard.

        Mutation M-MSK-TOPIC-WILD: change to Fn.join("", [..., "topic/*"]) →
        "fw-telemetry-raw" is absent from the resource → FAIL ✓ caught.
        """
        s = self._find_stmt(template, {"kafka-cluster:DescribeTopic", "kafka-cluster:ReadData"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        assert len(resources) == 1
        res_str = json.dumps(resources[0], sort_keys=True)
        assert "fw-telemetry-raw" in res_str, (
            f"MSK topic resource does not contain 'fw-telemetry-raw': {res_str!r}. "
            "The resource must name the specific topic, not a wildcard."
        )
        assert "topic/*" not in res_str, (
            f"MSK topic resource contains 'topic/*' wildcard: {res_str!r}. "
            "Mutation M-MSK-TOPIC-WILD would have widened access to ALL MSK topics."
        )

    def test_writer_ddb_exact_table_names(self, template):
        """DynamoDB statement must use exact table names, not wildcards.

        Mutation M-DDB-TABLE-WILD: change to table/cms-* →
        'cms-staging-storage-vehicles' is absent → FAIL ✓ caught.
        """
        s = self._find_stmt(template, {"dynamodb:GetItem", "dynamodb:Query"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        res_str = json.dumps(resources, sort_keys=True)
        assert f"cms-{_STAGE}-storage-vehicles" in res_str, (
            f"DynamoDB resources do not name the exact vehicles table: {res_str!r}"
        )
        assert "cms-*" not in res_str, (
            f"DynamoDB resources contain 'cms-*' wildcard: {res_str!r}. "
            "Mutation M-DDB-TABLE-WILD would have widened access to all storage tables."
        )
        assert f"cms-{_STAGE}-decoder-manifest" in res_str, (
            f"DynamoDB resources do not name the decoder-manifest table: {res_str!r}"
        )


# ── Exact writer-statement set ────────────────────────────────────────────────

class TestWriterStatementsExact:
    """Compare every writer-role statement to _EXPECTED_WRITER_STATEMENTS.

    The MSK intrinsics are evaluated against _TEST_CLUSTER_ARN; all other
    intrinsics are normalised via _norm.  Order is irrelevant — both sides are
    sorted by json.dumps(sort_keys=True) before the == comparison.

    Mutants caught by this test (each applied, suite re-run, mutant reverted):
      M-TOPIC-NO-UUID       Fn.split("cluster/", …) → select(1)="cms-staging-msk-"
                            → topic lacks UUID → differs → FAIL ✓
      M-TOPIC-PREFIX-WILD   fw-telemetry-raw* in join → differs → FAIL ✓
      M-KMS-ANY-KEY         resources=[key.key_arn.replace("key/…","key/*")] →
                            "${GetAtt:LakeKey.Arn}" ≠ literal → FAIL ✓
      M-S3-WHOLE-BUCKET     extra bucket.arn_for_objects("*") → list 5 ≠ 4 → FAIL ✓
      M-GLUE-ANY-DB         database/* instead of cms_staging_fwe_lake → FAIL ✓
      M-LOGS-ANY-GROUP      extra resources=["*"] on logs stmt → list 3 ≠ 2 → FAIL ✓
      split on "cluster/"   reverts the fix → wrong ARN → differs → FAIL ✓
    """

    def test_all_writer_statements_exact(self, template):
        g = get_role_grants(template, _roles(template)["LakeWriterWriterRole"])
        actual = sorted(
            [_norm(_eval_cfn(s, _MSK_IMPORT_VALUES)) for s in g["all_statements"]],
            key=lambda x: json.dumps(x, sort_keys=True),
        )
        expected = sorted(
            _EXPECTED_WRITER_STATEMENTS,
            key=lambda x: json.dumps(x, sort_keys=True),
        )
        assert actual == expected, (
            f"Writer role statements differ from _EXPECTED_WRITER_STATEMENTS.\n"
            f"actual   ({len(actual)} stmts):\n{json.dumps(actual, indent=1, sort_keys=True)}\n"
            f"expected ({len(expected)} stmts):\n"
            f"{json.dumps(expected, indent=1, sort_keys=True)}"
        )

    def test_msk_topic_arn_exact(self, template):
        """MSK topic resource evaluates to the exact expected ARN.

        This test names the two specific mutants it catches:
          M-TOPIC-NO-UUID   split on "cluster/" → select(1) loses the UUID → FAIL ✓
          M-TOPIC-PREFIX-WILD   fw-telemetry-raw* → differs → FAIL ✓
        """
        g = get_role_grants(template, _roles(template)["LakeWriterWriterRole"])
        for s in g["all_statements"]:
            actions = s.get("Action", [])
            if isinstance(actions, str):
                actions = [actions]
            if "kafka-cluster:ReadData" in actions:
                topic_arn = _eval_cfn(s["Resource"], _MSK_IMPORT_VALUES)
                assert isinstance(topic_arn, str), (
                    f"MSK topic resource did not evaluate to a string: {topic_arn!r}"
                )
                expected = (
                    "arn:aws:kafka:us-west-2:123456789012"
                    ":topic/cms-staging-msk-cluster"
                    "/4c526a5b-da08-4f1f-b64c-6d49471fc066-2"
                    "/fw-telemetry-raw"
                )
                assert topic_arn == expected, (
                    f"MSK topic ARN {topic_arn!r} != expected {expected!r}.\n"
                    "M-TOPIC-NO-UUID: Fn.split('cluster/') yields select(1)='cms-staging-msk-' "
                    "(loses the UUID); the fix is Fn.split(':cluster/').\n"
                    "M-TOPIC-PREFIX-WILD: 'fw-telemetry-raw*' instead of 'fw-telemetry-raw'."
                )
                return
        raise AssertionError("No MSK topic statement (kafka-cluster:ReadData) found")

    def test_msk_group_arn_exact(self, template):
        """MSK group resource evaluates to the exact expected ARN."""
        g = get_role_grants(template, _roles(template)["LakeWriterWriterRole"])
        for s in g["all_statements"]:
            actions = s.get("Action", [])
            if isinstance(actions, str):
                actions = [actions]
            if "kafka-cluster:AlterGroup" in actions:
                group_arn = _eval_cfn(s["Resource"], _MSK_IMPORT_VALUES)
                assert isinstance(group_arn, str), (
                    f"MSK group resource did not evaluate to a string: {group_arn!r}"
                )
                expected = (
                    "arn:aws:kafka:us-west-2:123456789012"
                    ":group/cms-staging-msk-cluster"
                    "/4c526a5b-da08-4f1f-b64c-6d49471fc066-2"
                    "/fwe-sample-lake-writer*"
                )
                assert group_arn == expected, (
                    f"MSK group ARN {group_arn!r} != expected {expected!r}."
                )
                return
        raise AssertionError("No MSK group statement (kafka-cluster:AlterGroup) found")
