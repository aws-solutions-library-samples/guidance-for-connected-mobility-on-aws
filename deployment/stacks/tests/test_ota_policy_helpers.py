# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Policy-scan helpers for the OTA writer-set and publisher-set tests, with their own tests.

SDV OTA v1a (spec 2026-12-10-sdv-ota-v1a, D26 C1.3 / S12, D28 S18, D29). The cross-stack
tests in ``test_ota_app_scan.py`` ask, over every synthesized CMS template, "which IAM
roles can perform action A on resource R?". Literal string comparison is not enough:
``dynamodb:*`` or ``dynamodb:Put*`` grants ``PutItem`` and a ``table/*`` resource reaches
``cms-<stage>-ota-campaigns``. So actions and resources are matched with IAM's glob rules
(``*`` any run, ``?`` one character; actions case-insensitive, resources case-sensitive).

The helpers here are pure (no synth), so their tests pass now (green). Mutation recorded
for the hand-back: replacing ``_glob_match`` in ``expand_actions`` with literal equality
makes ``test_dynamodb_star_grant_is_seen_by_the_scanner`` and
``test_expand_actions_expands_dynamodb_star`` fail. D31 (SF3 W1) mutation: a role holding
``ManagedPolicyArns: [{Ref: MP}]`` (MP grants ``dynamodb:*`` on ``*``) plus ``AmazonDynamoDBFullAccess``
was invisible (``roles_allowed`` returned ``{}``); it is now reported
(``test_reviewer_mutation_customer_mp_star_and_dynamodb_full_access_is_seen``).

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_policy_helpers.py -v
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

import pytest

# The seven IAM actions behind every DynamoDB data-plane write (D29, cycle 5).
DDB_WRITE_ACTIONS = (
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:PartiQLInsert",
    "dynamodb:PartiQLUpdate",
    "dynamodb:PartiQLDelete",
)
KAFKA_WRITE_ACTIONS = ("kafka-cluster:WriteData",)
# Topic administration on ota-control (D30, S18): deleting and recreating the compacted topic, or
# changing its cleanup/retention, drops halts as surely as writing it.
KAFKA_TOPIC_ADMIN_ACTIONS = (
    "kafka-cluster:CreateTopic",
    "kafka-cluster:AlterTopic",
    "kafka-cluster:DeleteTopic",
    "kafka-cluster:AlterTopicDynamicConfiguration",
)
# Kafka ACL administration (security cycle 2 W-A): MSK IAM authorizes CreateAcls/DeleteAcls with AlterCluster, so a
# holder can delete the ota-control SCRAM DENY ACL.
KAFKA_ACL_ADMIN_ACTIONS = ("kafka-cluster:AlterCluster",)
IOT_PUBLISH_ACTIONS = ("iot:Publish",)
KMS_SIGN_ACTIONS = ("kms:Sign",)
# Direct invocation of the OTA API function (security cycle 1 W3): service callers use its resource policy.
LAMBDA_INVOKE_ACTIONS = ("lambda:InvokeFunction", "lambda:InvokeAsync")

_PSEUDO = {"AWS::Region", "AWS::AccountId", "AWS::Partition", "AWS::URLSuffix",
           "AWS::StackName", "AWS::StackId"}


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _glob_regex(pattern: str, *, ignore_case: bool) -> re.Pattern:
    body = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.compile(f"^{body}$", (re.IGNORECASE if ignore_case else 0) | re.DOTALL)


def _glob_match(value: str, pattern: str, *, ignore_case: bool) -> bool:
    """IAM glob match: ``*`` any run (including ``:`` and ``/``), ``?`` one character."""
    return bool(_glob_regex(pattern, ignore_case=ignore_case).match(value))


def expand_actions(patterns: Iterable[str] | str, universe: Iterable[str]) -> set[str]:
    """Return the actions in *universe* that any IAM action pattern in *patterns* grants.

    ``*``, ``dynamodb:*``, ``dynamodb:*Item``, ``dynamodb:Update*``, ``dynamodb:PartiQL*``
    and any other glob are matched against each action, case-insensitively, as IAM does.
    """
    pats = _as_list(patterns)
    return {a for a in universe if any(_glob_match(a, p, ignore_case=True) for p in pats)}


def resource_matches(resource: str, patterns: Iterable[str] | str) -> bool:
    """True if a concrete ARN is matched by any resource pattern (policy variables = ``*``)."""
    return any(
        _glob_match(resource, re.sub(r"\$\{[^}]*\}", "*", p), ignore_case=False)
        for p in _as_list(patterns)
    )


# --------------------------------------------------------------------------------------
# Rendering CloudFormation intrinsics to resource patterns
# --------------------------------------------------------------------------------------

def _named(res: dict, prop: str, ctx: "TemplateCtx", logical: str):
    name = (res.get("Properties") or {}).get(prop)
    if name is None:
        # A generated name can never equal a fixed one; keep it unmatched, not "*".
        return f"<generated:{ctx.stack}/{logical}>"
    return ctx.render(name)


def kms_key_token(stack: str, logical: str) -> str:
    """Stand-in for a stack-created KMS key's id: unique per key, never equal to another key's."""
    return f"<kms-key:{stack}/{logical}>"


def managed_policy_token(stack: str, logical: str) -> str:
    """Stand-in for a stack-created customer-managed policy's ARN (what ``Ref`` returns)."""
    return f"<managed-policy:{stack}/{logical}>"


def kms_key_sample_arn(stack: str, logical: str, region: str, account: str) -> str:
    """A concrete ARN for a stack-created key, to match grants against (``*``, ``key/*``, its GetAtt)."""
    return f"arn:aws:kms:{region}:{account}:key/{kms_key_token(stack, logical)}"


class TemplateCtx:
    """Renders intrinsic values of one template to strings; unknown tokens become ``*``.

    ``*`` over-approximates (a grant whose target cannot be resolved is assumed to reach
    everything), so the scans fail closed rather than silently missing a grant.
    """

    def __init__(self, stack: str, template: dict, exports: dict[str, str] | None = None):
        self.stack = stack
        self.template = template
        self.resources = template.get("Resources", {}) or {}
        self.exports = exports or {}

    def _ref(self, logical: str) -> str:
        if logical in _PSEUDO:
            return "*"
        res = self.resources.get(logical)
        if res is None:
            return "*"  # a parameter
        rtype = res.get("Type", "")
        if rtype == "AWS::DynamoDB::Table" or rtype == "AWS::DynamoDB::GlobalTable":
            return _named(res, "TableName", self, logical)
        if rtype == "AWS::IAM::Role":
            return _named(res, "RoleName", self, logical)
        if rtype == "AWS::S3::Bucket":
            return _named(res, "BucketName", self, logical)
        if rtype == "AWS::KMS::Key":
            return kms_key_token(self.stack, logical)
        if rtype == "AWS::IoT::RoleAlias":
            return _named(res, "RoleAlias", self, logical)
        if rtype == "AWS::IAM::ManagedPolicy":
            return managed_policy_token(self.stack, logical)
        if rtype == "AWS::IAM::User":
            return _named(res, "UserName", self, logical)
        if rtype == "AWS::IAM::Group":
            return _named(res, "GroupName", self, logical)
        if rtype == "AWS::Lambda::Function":
            return _named(res, "FunctionName", self, logical)
        return "*"

    def _getatt(self, logical: str, attr: str) -> str:
        res = self.resources.get(logical)
        if res is None:
            return "*"
        rtype = res.get("Type", "")
        if rtype in ("AWS::DynamoDB::Table", "AWS::DynamoDB::GlobalTable"):
            name = _named(res, "TableName", self, logical)
            if attr == "Arn":
                return f"arn:*:dynamodb:*:*:table/{name}"
            if attr == "StreamArn":
                return f"arn:*:dynamodb:*:*:table/{name}/stream/*"
        if rtype == "AWS::S3::Bucket" and attr == "Arn":
            return f"arn:*:s3:::{_named(res, 'BucketName', self, logical)}"
        if rtype == "AWS::IAM::Role" and attr == "Arn":
            return f"arn:*:iam::*:role/{_named(res, 'RoleName', self, logical)}"
        if rtype == "AWS::KMS::Key" and attr == "Arn":
            return f"arn:*:kms:*:*:key/{kms_key_token(self.stack, logical)}"
        if rtype == "AWS::IoT::RoleAlias" and attr == "RoleAliasArn":
            return f"arn:*:iot:*:*:rolealias/{_named(res, 'RoleAlias', self, logical)}"
        if rtype == "AWS::Lambda::Function" and attr == "Arn":
            return f"arn:*:lambda:*:*:function:{_named(res, 'FunctionName', self, logical)}"
        return "*"

    def render(self, value) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float, bool)):
            return str(value)
        if isinstance(value, dict) and len(value) == 1:
            (fn, arg), = value.items()
            if fn == "Ref":
                return self._ref(arg)
            if fn == "Fn::GetAtt":
                logical, attr = (arg.split(".", 1) if isinstance(arg, str) else arg)
                return self._getatt(logical, self.render(attr))
            if fn == "Fn::Join":
                sep, parts = arg
                return self.render(sep).join(self.render(p) for p in _as_list(parts))
            if fn == "Fn::Sub":
                text, vars_ = (arg, {}) if isinstance(arg, str) else (arg[0], arg[1])

                def sub(m):
                    key = m.group(1)
                    if key in vars_:
                        return self.render(vars_[key])
                    if "." in key:
                        return self._getatt(*key.split(".", 1))
                    return self._ref(key)
                return re.sub(r"\$\{([^}!][^}]*)\}", sub, text)
            if fn == "Fn::ImportValue":
                return self.exports.get(self.render(arg), "*")
        return "*"


def export_map(templates: dict[str, dict]) -> dict[str, str]:
    """Export name -> rendered value, across every template."""
    out: dict[str, str] = {}
    for stack, tpl in templates.items():
        ctx = TemplateCtx(stack, tpl)
        for o in (tpl.get("Outputs") or {}).values():
            exp = o.get("Export")
            if exp and "Name" in exp:
                out[ctx.render(exp["Name"])] = ctx.render(o.get("Value"))
    return out


#: Reviewed AWS-managed policies (path/name -> the actions they grant, all on ``*``). Any other
#: AWS-managed ARN is treated as ``*`` on ``*`` (D31: unknown fails closed). Each list is a superset
#: of the policy's current version (AWS adds actions over time; a superset only over-reports).
#: Each entry cites the saved ``aws iam get-policy-version`` output it was checked against
#: (``fixtures/aws_managed_policies/<name>.json``, default version, read 2026-12-11);
#: ``test_allowlist_covers_every_fixture_allow_action`` keeps the two in step.
AWS_MANAGED_ALLOWLIST: dict[str, tuple[str, ...]] = {
    # fixtures/aws_managed_policies/AWSLambdaBasicExecutionRole.json, v1
    "service-role/AWSLambdaBasicExecutionRole": (
        "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"),
    # fixtures/aws_managed_policies/AWSLambdaVPCAccessExecutionRole.json, v3 (DescribeSecurityGroups and
    # DescribeVpcs are not in v3; kept, a superset only over-reports)
    "service-role/AWSLambdaVPCAccessExecutionRole": (
        "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
        "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets",
        "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
        "ec2:DescribeSecurityGroups", "ec2:DescribeVpcs"),
    # fixtures/aws_managed_policies/AmazonAPIGatewayPushToCloudWatchLogs.json, v1
    "service-role/AmazonAPIGatewayPushToCloudWatchLogs": (
        "logs:CreateLogGroup", "logs:CreateLogStream", "logs:DescribeLogGroups", "logs:DescribeLogStreams",
        "logs:PutLogEvents", "logs:GetLogEvents", "logs:FilterLogEvents"),
    # fixtures/aws_managed_policies/AmazonECSTaskExecutionRolePolicy.json, v1
    "service-role/AmazonECSTaskExecutionRolePolicy": (
        "ecr:GetAuthorizationToken", "ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer",
        "ecr:BatchGetImage", "logs:CreateLogStream", "logs:PutLogEvents"),
    # fixtures/aws_managed_policies/AmazonEC2ContainerServiceforEC2Role.json, v10 (TagResource is conditioned
    # and ListTagsForResource is resource-scoped in v10; both counted as ``*``, a superset only over-reports)
    "service-role/AmazonEC2ContainerServiceforEC2Role": (
        "ec2:DescribeTags", "ecs:CreateCluster", "ecs:DeregisterContainerInstance", "ecs:DiscoverPollEndpoint",
        "ecs:Poll", "ecs:RegisterContainerInstance", "ecs:StartTelemetrySession", "ecs:UpdateContainerInstancesState",
        "ecs:Submit*", "ecr:GetAuthorizationToken", "ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer",
        "ecr:BatchGetImage", "logs:CreateLogStream", "logs:PutLogEvents", "ecs:TagResource",
        "ecs:ListTagsForResource"),
}

_AWS_MANAGED_ARN = re.compile(r"^arn:[^:]*:iam::aws:policy/(.+)$")
_CUSTOMER_POLICY_NAME = re.compile(r"^arn:[^:]*:iam::[^:]*:policy/(?:.*/)?([^/]+)$")
_PRINCIPAL_TYPES = {"AWS::IAM::Role": "", "AWS::IAM::User": "user:", "AWS::IAM::Group": "group:"}
# Inline single-principal policy types (``AWS::IAM::RolePolicy`` etc.) -> (name property, key prefix).
_INLINE_TYPES = {"AWS::IAM::RolePolicy": ("RoleName", ""), "AWS::IAM::UserPolicy": ("UserName", "user:"),
                 "AWS::IAM::GroupPolicy": ("GroupName", "group:")}


def aws_managed_statement(arn: str) -> dict | None:
    """The statement an AWS-managed policy ARN stands for, or None if *arn* is not AWS-managed."""
    m = _AWS_MANAGED_ARN.match(arn)
    if not m:
        return None
    actions = AWS_MANAGED_ALLOWLIST.get(m.group(1))
    return {"Effect": "Allow", "Condition": None, "_managed_policy": arn,
            "Action": list(actions) if actions else ["*"], "Resource": ["*"]}


def role_statements(templates: dict[str, dict]) -> dict[str, list[dict]]:
    """Principal key -> every identity-policy statement attached to it, across all templates.

    Principals are roles, users and groups (D31). A role's key is its name when it has one
    (``RoleName``), else ``<generated:stack/logical>``; users and groups are keyed
    ``user:<name>`` / ``group:<name>`` so they always fall outside an allowed role set.
    Statements come from inline ``Policies``; from ``AWS::IAM::Policy`` / ``ManagedPolicy``
    ``Roles``/``Users``/``Groups`` lists; from ``AWS::IAM::RolePolicy``/``UserPolicy``/``GroupPolicy``;
    and from ``ManagedPolicyArns``. A ``ManagedPolicyArns`` entry that resolves (``Ref``, import
    or literal ARN by ``ManagedPolicyName``) to a customer-managed policy in any template
    contributes that policy's statements; an AWS-managed ARN contributes its allowlisted actions
    on ``*``, or ``*`` on ``*`` when not allowlisted; anything unresolved is ``*`` on ``*``.
    Each statement is returned with ``Action``/``NotAction``/``Resource``/``NotResource``
    rendered to strings.
    """
    exports = export_map(templates)
    ctxs = {stack: TemplateCtx(stack, tpl, exports) for stack, tpl in templates.items()}
    out: dict[str, list[dict]] = {}

    def rendered(ctx: TemplateCtx, doc) -> list[dict]:
        if not isinstance(doc, dict):
            return []
        sts = []
        for st in _as_list(doc.get("Statement")):
            r = {"Sid": st.get("Sid"), "Effect": st.get("Effect"), "Condition": st.get("Condition"), "_stack": ctx.stack}
            for k in ("Action", "NotAction", "Resource", "NotResource"):
                if k in st:
                    r[k] = [ctx.render(v) for v in _as_list(st[k])]
            sts.append(r)
        return sts

    # Customer-managed policies, by Ref token and by ManagedPolicyName.
    by_token: dict[str, list[dict]] = {}
    by_name: dict[str, list[dict]] = {}
    for stack, ctx in ctxs.items():
        for logical, res in ctx.resources.items():
            if res.get("Type") == "AWS::IAM::ManagedPolicy":
                props = res.get("Properties") or {}
                sts = rendered(ctx, props.get("PolicyDocument"))
                by_token[managed_policy_token(stack, logical)] = sts
                if props.get("ManagedPolicyName") is not None:
                    by_name[ctx.render(props["ManagedPolicyName"])] = sts

    def attached(arn: str) -> list[dict]:
        if arn in by_token:
            return by_token[arn]
        aws = aws_managed_statement(arn)
        if aws is not None:
            return [aws]
        m = _CUSTOMER_POLICY_NAME.match(arn)
        if m and m.group(1) in by_name:
            return by_name[m.group(1)]
        # Unresolvable (a parameter, an unknown import, a policy outside the app): fail closed.
        return [{"Effect": "Allow", "Condition": None, "_managed_policy": arn, "Action": ["*"], "Resource": ["*"]}]

    for stack, ctx in ctxs.items():
        def key_of(prefix: str, ref) -> str:
            if isinstance(ref, dict) and "Ref" in ref and ref["Ref"] in ctx.resources:
                return prefix + ctx._ref(ref["Ref"])
            return prefix + ctx.render(ref)

        def add(key: str, sts: list[dict]) -> None:
            out.setdefault(key, []).extend(sts)

        for logical, res in ctx.resources.items():
            rtype, props = res.get("Type"), res.get("Properties") or {}
            if rtype in _PRINCIPAL_TYPES:
                key = _PRINCIPAL_TYPES[rtype] + ctx._ref(logical)
                out.setdefault(key, [])
                for pol in _as_list(props.get("Policies")):
                    add(key, rendered(ctx, pol.get("PolicyDocument")))
                for arn in _as_list(props.get("ManagedPolicyArns")):
                    add(key, attached(ctx.render(arn)))
            elif rtype in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
                sts = rendered(ctx, props.get("PolicyDocument"))
                for prop, prefix in (("Roles", ""), ("Users", "user:"), ("Groups", "group:")):
                    for ref in _as_list(props.get(prop)):
                        add(key_of(prefix, ref), sts)
            elif rtype in _INLINE_TYPES:
                prop, prefix = _INLINE_TYPES[rtype]
                add(key_of(prefix, props.get(prop)), rendered(ctx, props.get("PolicyDocument")))
    return out


def _covers(st: dict, action: str, resource: str) -> bool:
    if "Action" in st:
        if not expand_actions(st["Action"], [action]):
            return False
    elif "NotAction" in st:
        if expand_actions(st["NotAction"], [action]):
            return False
    else:
        return False
    if "Resource" in st:
        return resource_matches(resource, st["Resource"])
    if "NotResource" in st:
        return not resource_matches(resource, st["NotResource"])
    return False


_LITERAL_KEY_ARN = re.compile(r"^arn:[^:*?]+:kms:[^:*?]*:[^:*?]*:key/[^*?<>]+$")


def roles_with_action_on_key(statements_by_role: dict[str, list[dict]], actions: Iterable[str],
                             key_sample_arn: str) -> dict[str, set[str]]:
    """Role key -> the *actions* it may use on the key behind *key_sample_arn*.

    A grant reaches the key if its resource pattern matches the sample ARN (``*``, ``key/*``,
    ``arn:*:kms:*:*:key/*``, the key's own ``Fn::GetAtt``/``Ref``), or if it names any literal key
    ARN: a hardcoded key id cannot be told apart from this key at synth time, so it fails closed.
    """
    out = roles_allowed(statements_by_role, actions, key_sample_arn)
    for role, stmts in statements_by_role.items():
        for st in stmts:
            if st["Effect"] != "Allow" or not any(_LITERAL_KEY_ARN.match(r) for r in st.get("Resource", [])):
                continue
            if "Action" in st:
                got = expand_actions(st["Action"], actions)
            elif "NotAction" in st:
                got = set(actions) - expand_actions(st["NotAction"], actions)
            else:
                got = set()
            if got:
                out.setdefault(role, set()).update(got)
    return out


def roles_allowed(statements_by_role: dict[str, list[dict]], actions: Iterable[str],
                  resource: str) -> dict[str, set[str]]:
    """Role key -> the *actions* it is allowed on *resource*.

    Allowed = some Allow statement covers it (conditions ignored: assume they can hold) and no
    unconditional Deny covers it (a conditional Deny may not apply, so it is not credited).
    """
    out: dict[str, set[str]] = {}
    for role, stmts in statements_by_role.items():
        for action in actions:
            allow = any(s["Effect"] == "Allow" and _covers(s, action, resource) for s in stmts)
            deny = any(s["Effect"] == "Deny" and not s.get("Condition") and _covers(s, action, resource)
                       for s in stmts)
            if allow and not deny:
                out.setdefault(role, set()).add(action)
    return out


# --------------------------------------------------------------------------------------
# Tests of the helpers (green now)
# --------------------------------------------------------------------------------------

_TABLE = "arn:aws:dynamodb:us-west-2:123456789012:table/cms-dev-ota-campaigns"


def test_expand_actions_expands_dynamodb_star():
    assert expand_actions("dynamodb:*", DDB_WRITE_ACTIONS) == set(DDB_WRITE_ACTIONS)


def test_expand_actions_expands_bare_star():
    assert expand_actions(["*"], DDB_WRITE_ACTIONS) == set(DDB_WRITE_ACTIONS)


def test_expand_actions_expands_star_item():
    assert expand_actions("dynamodb:*Item", DDB_WRITE_ACTIONS) == {
        "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"}


def test_expand_actions_expands_prefix_globs():
    assert expand_actions("dynamodb:Put*", DDB_WRITE_ACTIONS) == {"dynamodb:PutItem"}
    assert expand_actions("dynamodb:Update*", DDB_WRITE_ACTIONS) == {"dynamodb:UpdateItem"}
    assert expand_actions("dynamodb:PartiQL*", DDB_WRITE_ACTIONS) == {
        "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate", "dynamodb:PartiQLDelete"}


def test_expand_actions_question_mark_and_service_glob():
    assert expand_actions("dynamodb:Put?tem", DDB_WRITE_ACTIONS) == {"dynamodb:PutItem"}
    assert expand_actions("dynamo*:DeleteItem", DDB_WRITE_ACTIONS) == {"dynamodb:DeleteItem"}


def test_expand_actions_is_case_insensitive():
    assert expand_actions("DynamoDB:putitem", DDB_WRITE_ACTIONS) == {"dynamodb:PutItem"}
    assert expand_actions("KAFKA-CLUSTER:*", KAFKA_WRITE_ACTIONS) == {"kafka-cluster:WriteData"}


def test_expand_actions_ignores_reads_and_other_services():
    assert expand_actions(["dynamodb:GetItem", "dynamodb:Query", "s3:*", "dynamodb:Batch*Get*"],
                          DDB_WRITE_ACTIONS) == set()


def test_expand_actions_brackets_are_literal():
    assert expand_actions("dynamodb:[P]utItem", DDB_WRITE_ACTIONS) == set()


def test_resource_matches_table_star_and_policy_variables():
    assert resource_matches(_TABLE, "arn:aws:dynamodb:us-west-2:123456789012:table/*")
    assert resource_matches(_TABLE, "arn:*:dynamodb:*:*:table/${aws:username}")
    assert not resource_matches(_TABLE, "arn:aws:dynamodb:us-west-2:123456789012:table/cms-dev-ota-campaigns/index/*")
    assert not resource_matches(_TABLE, "arn:aws:dynamodb:us-west-2:123456789012:table/CMS-DEV-OTA-CAMPAIGNS")


def test_resource_star_reaches_offer_topic_through_slashes():
    offer = "arn:aws:iot:us-west-2:123456789012:topic/cms/fleetwise/vehicles/VIN1/ota/offer"
    assert resource_matches(offer, "arn:aws:iot:*:*:topic/*")
    assert resource_matches(offer, "arn:aws:iot:*:*:topic/cms/fleetwise/vehicles/*")
    assert not resource_matches(offer, "arn:aws:iot:*:*:topic/cms/fleetwise/vehicles/*/ota/status")


def _tpl(*statements, role_name="cms-dev-third-role-us-west-2") -> dict:
    return {"Resources": {
        "Role": {"Type": "AWS::IAM::Role", "Properties": {"RoleName": role_name}},
        "Pol": {"Type": "AWS::IAM::Policy", "Properties": {
            "Roles": [{"Ref": "Role"}],
            "PolicyDocument": {"Version": "2012-10-17", "Statement": list(statements)}}},
    }}


def _allow(action, resource):
    return {"Effect": "Allow", "Action": action, "Resource": resource}


def test_dynamodb_star_grant_is_seen_by_the_scanner():
    tpl = _tpl(_allow("dynamodb:*", {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"},
                                                        ":dynamodb:", {"Ref": "AWS::Region"}, ":",
                                                        {"Ref": "AWS::AccountId"}, ":table/*"]]}))
    found = roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, _TABLE)
    assert found == {"cms-dev-third-role-us-west-2": set(DDB_WRITE_ACTIONS)}


def test_partiql_update_on_table_star_is_seen():
    tpl = _tpl(_allow(["dynamodb:PartiQLUpdate"], "arn:aws:dynamodb:*:*:table/*"))
    assert roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, _TABLE) == {
        "cms-dev-third-role-us-west-2": {"dynamodb:PartiQLUpdate"}}


_SW_TABLES = ("arn:aws:dynamodb:us-west-2:123456789012:table/cms-dev-sw-bundles",
              "arn:aws:dynamodb:us-west-2:123456789012:table/cms-dev-sw-catalog")


@pytest.mark.parametrize("arn", _SW_TABLES)
@pytest.mark.parametrize("action,expected", [
    ("dynamodb:UpdateItem", {"dynamodb:UpdateItem"}),
    ("dynamodb:PartiQLUpdate", {"dynamodb:PartiQLUpdate"}),
    ("dynamodb:*", set(DDB_WRITE_ACTIONS)),
])
def test_w1_third_role_write_on_table_star_reaches_the_software_tables(arn, action, expected):
    # Security cycle 1 W1: the D29 mutations, against the bundles and catalog table ARNs.
    tpl = _tpl(_allow([action], "arn:aws:dynamodb:*:*:table/*"))
    assert roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, arn) == {
        "cms-dev-third-role-us-west-2": expected}


def test_unconditional_deny_removes_the_grant_and_conditional_deny_does_not():
    offer = "arn:aws:iot:us-west-2:123456789012:topic/cms/fleetwise/vehicles/VIN1/ota/offer"
    deny = {"Effect": "Deny", "Action": "iot:Publish", "Resource": "arn:aws:iot:*:*:topic/*/ota/offer"}
    allowed = _allow("iot:*", "*")
    assert roles_allowed(role_statements({"s": _tpl(allowed, deny)}), IOT_PUBLISH_ACTIONS, offer) == {}
    cond = dict(deny, Condition={"Bool": {"aws:SecureTransport": "false"}})
    assert roles_allowed(role_statements({"s": _tpl(allowed, cond)}), IOT_PUBLISH_ACTIONS, offer)


def test_not_action_allow_counts_as_a_grant():
    tpl = _tpl({"Effect": "Allow", "NotAction": "s3:*", "Resource": "*"})
    assert roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, _TABLE)


def test_getatt_of_a_named_table_resolves_and_unnamed_table_does_not_match():
    named = {"Resources": {
        "T": {"Type": "AWS::DynamoDB::Table", "Properties": {"TableName": "cms-dev-ota-campaigns"}},
        "U": {"Type": "AWS::DynamoDB::Table", "Properties": {}},
        "Role": {"Type": "AWS::IAM::Role", "Properties": {}},
        "Pol": {"Type": "AWS::IAM::Policy", "Properties": {"Roles": [{"Ref": "Role"}], "PolicyDocument": {
            "Statement": [_allow("dynamodb:UpdateItem", {"Fn::GetAtt": ["U", "Arn"]})]}}},
        "Pol2": {"Type": "AWS::IAM::Policy", "Properties": {"Roles": ["imported-role"], "PolicyDocument": {
            "Statement": [_allow("dynamodb:PutItem", {"Fn::GetAtt": ["T", "Arn"]})]}}},
    }}
    assert roles_allowed(role_statements({"s": named}), DDB_WRITE_ACTIONS, _TABLE) == {
        "imported-role": {"dynamodb:PutItem"}}


def test_import_value_resolves_through_exports_and_unknown_import_is_star():
    exporter = {"Resources": {}, "Outputs": {"O": {"Value": "arn:aws:dynamodb:*:*:table/other",
                                                   "Export": {"Name": "OtherArn"}}}}
    known = _tpl(_allow("dynamodb:PutItem", {"Fn::ImportValue": "OtherArn"}))
    assert roles_allowed(role_statements({"e": exporter, "s": known}), DDB_WRITE_ACTIONS, _TABLE) == {}
    unknown = _tpl(_allow("dynamodb:PutItem", {"Fn::ImportValue": "Missing"}))
    assert roles_allowed(role_statements({"s": unknown}), DDB_WRITE_ACTIONS, _TABLE)


_OTA_API_FN = "arn:aws:lambda:us-west-2:123456789012:function:cms-dev-ota-api"


def test_getatt_and_ref_of_a_named_function_resolve_and_unnamed_function_does_not_match():
    # Security cycle 1 W3: a Lambda GetAtt/Ref used to render "*", reaching every function.
    tpl = {"Resources": {
        "Api": {"Type": "AWS::Lambda::Function", "Properties": {"FunctionName": "cms-dev-ota-api"}},
        "Other": {"Type": "AWS::Lambda::Function", "Properties": {}},
        "Role": {"Type": "AWS::IAM::Role", "Properties": {"RoleName": "r-other"}},
        "Role2": {"Type": "AWS::IAM::Role", "Properties": {"RoleName": "r-api"}},
        "Pol": {"Type": "AWS::IAM::Policy", "Properties": {"Roles": [{"Ref": "Role"}], "PolicyDocument": {
            "Statement": [_allow("lambda:InvokeFunction", {"Fn::GetAtt": ["Other", "Arn"]})]}}},
        "Pol2": {"Type": "AWS::IAM::Policy", "Properties": {"Roles": [{"Ref": "Role2"}], "PolicyDocument": {
            "Statement": [_allow("lambda:InvokeFunction", {"Fn::GetAtt": ["Api", "Arn"]}),
                          _allow("lambda:InvokeAsync", {"Fn::Join": ["", [
                              "arn:aws:lambda:us-west-2:123456789012:function:", {"Ref": "Api"}]]})]}}},
    }}
    assert roles_allowed(role_statements({"s": tpl}), LAMBDA_INVOKE_ACTIONS, _OTA_API_FN) == {
        "r-api": set(LAMBDA_INVOKE_ACTIONS)}


def test_lambda_star_and_bare_star_expand_to_the_invoke_actions():
    assert expand_actions(["lambda:*"], LAMBDA_INVOKE_ACTIONS) == set(LAMBDA_INVOKE_ACTIONS)
    assert expand_actions(["*"], LAMBDA_INVOKE_ACTIONS) == set(LAMBDA_INVOKE_ACTIONS)
    assert expand_actions(["lambda:Invoke*"], LAMBDA_INVOKE_ACTIONS) == set(LAMBDA_INVOKE_ACTIONS)
    assert expand_actions(["lambda:GetFunction", "lambda:InvokeFunctionUrl"], LAMBDA_INVOKE_ACTIONS) == set()


# ---- S1 kms:Sign holders (D30) ----

_KEY_SAMPLE = kms_key_sample_arn("s", "Key", "us-west-2", "123456789012")
_API_ROLE = "cms-dev-ota-api-us-west-2"
_SYNC_ROLE = "cms-dev-ota-sync-us-west-2"


def _key_tpl(sync_resource=None) -> dict:
    """OtaStack-like template: the API role signs with the key; optionally the sync role does too."""
    res = {
        "Key": {"Type": "AWS::KMS::Key", "Properties": {"KeySpec": "ECC_NIST_P256", "KeyUsage": "SIGN_VERIFY"}},
        "Api": {"Type": "AWS::IAM::Role", "Properties": {"RoleName": _API_ROLE}},
        "Sync": {"Type": "AWS::IAM::Role", "Properties": {"RoleName": _SYNC_ROLE}},
        "ApiPol": {"Type": "AWS::IAM::Policy", "Properties": {"Roles": [{"Ref": "Api"}], "PolicyDocument": {
            "Statement": [_allow("kms:Sign", {"Fn::GetAtt": ["Key", "Arn"]})]}}},
    }
    if sync_resource is not None:
        res["SyncPol"] = {"Type": "AWS::IAM::Policy", "Properties": {"Roles": [{"Ref": "Sync"}], "PolicyDocument": {
            "Statement": [_allow(["kms:Sign"], sync_resource)]}}}
    return {"Resources": res}


def test_kms_sign_holders_only_api_role_when_unmutated():
    assert roles_with_action_on_key(role_statements({"s": _key_tpl()}), KMS_SIGN_ACTIONS, _KEY_SAMPLE) == {
        _API_ROLE: {"kms:Sign"}}


def test_kms_sign_on_the_key_arn_to_sync_role_is_seen():
    """Mutant (D30 S1): kms:Sign on the key's ARN granted to the sync role must be reported."""
    found = roles_with_action_on_key(role_statements({"s": _key_tpl({"Fn::GetAtt": ["Key", "Arn"]})}),
                                     KMS_SIGN_ACTIONS, _KEY_SAMPLE)
    assert found.get(_SYNC_ROLE) == {"kms:Sign"}


def test_kms_sign_on_star_key_star_join_and_literal_arn_is_seen():
    join = {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"}, ":kms:", {"Ref": "AWS::Region"}, ":",
                              {"Ref": "AWS::AccountId"}, ":key/", {"Ref": "Key"}]]}
    for resource in ("*", "arn:aws:kms:us-west-2:123456789012:key/*", join,
                     "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"):
        found = roles_with_action_on_key(role_statements({"s": _key_tpl(resource)}), KMS_SIGN_ACTIONS, _KEY_SAMPLE)
        assert found.get(_SYNC_ROLE) == {"kms:Sign"}, f"kms:Sign on {resource!r} not seen"


def test_kms_sign_on_another_stack_key_or_an_alias_is_not_this_key():
    other = {"Resources": {"Other": {"Type": "AWS::KMS::Key", "Properties": {}}}}
    tpl = _key_tpl({"Fn::GetAtt": ["Other", "Arn"]})
    tpl["Resources"].update(other["Resources"])
    found = roles_with_action_on_key(role_statements({"s": tpl}), KMS_SIGN_ACTIONS, _KEY_SAMPLE)
    assert _SYNC_ROLE not in found
    alias = _key_tpl("arn:aws:kms:us-west-2:123456789012:alias/ota")
    assert _SYNC_ROLE not in roles_with_action_on_key(role_statements({"s": alias}), KMS_SIGN_ACTIONS, _KEY_SAMPLE)


def test_getatt_role_alias_arn_resolves_to_alias_shape():
    tpl = {"Resources": {"Alias": {"Type": "AWS::IoT::RoleAlias", "Properties": {"RoleAlias": "cms-dev-ota-artifacts-reader"}}}}
    ctx = TemplateCtx("s", tpl)
    assert ctx.render({"Fn::GetAtt": ["Alias", "RoleAliasArn"]}) == "arn:*:iot:*:*:rolealias/cms-dev-ota-artifacts-reader"
    assert ctx.render({"Ref": "Alias"}) == "cms-dev-ota-artifacts-reader"


def test_topic_admin_actions_expand_from_globs():
    assert expand_actions("kafka-cluster:*Topic*", KAFKA_TOPIC_ADMIN_ACTIONS) == set(KAFKA_TOPIC_ADMIN_ACTIONS)
    assert expand_actions("kafka-cluster:AlterTopic", KAFKA_TOPIC_ADMIN_ACTIONS) == {"kafka-cluster:AlterTopic"}


# ---- ManagedPolicyArns, AWS-managed policies, users and groups (D31, SF3 W1) ----

_ROLE = "cms-dev-third-role-us-west-2"
_DDB_STAR_DOC = {"Statement": [_allow("dynamodb:*", "*")]}


def _mp_role_tpl(managed_policy_arns, *, extra=None) -> dict:
    res = {"Role": {"Type": "AWS::IAM::Role",
                    "Properties": {"RoleName": _ROLE, "ManagedPolicyArns": managed_policy_arns}}}
    res.update(extra or {})
    return {"Resources": res}


def test_managed_policy_attached_by_ref_in_managed_policy_arns_is_seen():
    """CDK ``Role(managed_policies=[mp])`` renders ``ManagedPolicyArns: [{Ref: MP}]``; MP has no ``Roles``."""
    tpl = _mp_role_tpl([{"Ref": "MP"}], extra={
        "MP": {"Type": "AWS::IAM::ManagedPolicy", "Properties": {"PolicyDocument": _DDB_STAR_DOC}}})
    assert roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, _TABLE) == {_ROLE: set(DDB_WRITE_ACTIONS)}


def test_managed_policy_attached_by_roles_list_is_seen():
    tpl = _mp_role_tpl([], extra={"MP": {"Type": "AWS::IAM::ManagedPolicy", "Properties": {
        "Roles": [{"Ref": "Role"}], "PolicyDocument": _DDB_STAR_DOC}}})
    assert roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, _TABLE) == {_ROLE: set(DDB_WRITE_ACTIONS)}


def test_managed_policy_in_another_template_via_import_or_literal_name_is_seen():
    exporter = {"Resources": {"MP": {"Type": "AWS::IAM::ManagedPolicy", "Properties": {
        "ManagedPolicyName": "cms-dev-shared-writes", "PolicyDocument": _DDB_STAR_DOC}}},
        "Outputs": {"O": {"Value": {"Ref": "MP"}, "Export": {"Name": "SharedWritesArn"}}}}
    imported = _mp_role_tpl([{"Fn::ImportValue": "SharedWritesArn"}])
    assert roles_allowed(role_statements({"e": exporter, "s": imported}), DDB_WRITE_ACTIONS, _TABLE) == {
        _ROLE: set(DDB_WRITE_ACTIONS)}
    literal = _mp_role_tpl(["arn:aws:iam::123456789012:policy/cms-dev-shared-writes"])
    assert roles_allowed(role_statements({"e": exporter, "s": literal}), DDB_WRITE_ACTIONS, _TABLE) == {
        _ROLE: set(DDB_WRITE_ACTIONS)}


def test_managed_policy_reads_only_are_not_writes():
    tpl = _mp_role_tpl([{"Ref": "MP"}], extra={"MP": {"Type": "AWS::IAM::ManagedPolicy", "Properties": {
        "PolicyDocument": {"Statement": [_allow(["dynamodb:GetItem", "dynamodb:Query"], "*")]}}}})
    assert roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, _TABLE) == {}


def test_unknown_aws_managed_policy_is_star_on_star():
    arn = {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"}, ":iam::aws:policy/AmazonDynamoDBFullAccess"]]}
    found = roles_allowed(role_statements({"s": _mp_role_tpl([arn])}), DDB_WRITE_ACTIONS + KMS_SIGN_ACTIONS, _TABLE)
    assert found == {_ROLE: set(DDB_WRITE_ACTIONS + KMS_SIGN_ACTIONS)}
    key = roles_with_action_on_key(role_statements({"s": _mp_role_tpl(
        ["arn:aws:iam::aws:policy/AWSKeyManagementServicePowerUser"])}), KMS_SIGN_ACTIONS, _KEY_SAMPLE)
    assert key == {_ROLE: {"kms:Sign"}}


def test_allowlisted_aws_managed_policies_grant_only_their_actions():
    arns = [{"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"},
                               ":iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"]]},
            "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"]
    sts = role_statements({"s": _mp_role_tpl(arns)})
    offer = "arn:aws:iot:us-west-2:123456789012:topic/cms/fleetwise/vehicles/VIN1/ota/offer"
    assert roles_allowed(sts, DDB_WRITE_ACTIONS, _TABLE) == {}
    assert roles_allowed(sts, IOT_PUBLISH_ACTIONS, offer) == {}
    assert roles_allowed(sts, ("logs:PutLogEvents",), "arn:aws:logs:*:*:log-group:x") == {_ROLE: {"logs:PutLogEvents"}}


_MANAGED_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "aws_managed_policies"


def _fixture_allow_actions(path: Path) -> set[str]:
    """Every Allow action in a saved ``get-policy-version`` output, all statements, conditions and resources
    ignored (the allowlist puts every action on ``*``, so ignoring them only over-reports)."""
    doc = json.loads(path.read_text())["PolicyVersion"]["Document"]
    out: set[str] = set()
    for st in _as_list(doc["Statement"]):
        assert "NotAction" not in st, f"{path.name}: NotAction cannot be allowlisted as a list of actions"
        if st["Effect"] == "Allow":
            out |= {a.lower() for a in _as_list(st["Action"])}
    return out


def test_allowlist_covers_every_fixture_allow_action():
    """Each allowlist entry is a superset of its saved policy version, and every saved policy has an entry."""
    fixtures = {p.stem: p for p in _MANAGED_FIXTURES.glob("*.json")}
    entries = {name.rsplit("/", 1)[-1]: name for name in AWS_MANAGED_ALLOWLIST}
    assert len(fixtures) == 5, sorted(fixtures)
    assert set(fixtures) == set(entries), (sorted(fixtures), sorted(entries))
    for stem, path in fixtures.items():
        listed = {a.lower() for a in AWS_MANAGED_ALLOWLIST[entries[stem]]}
        missing = _fixture_allow_actions(path) - listed
        assert not missing, f"{entries[stem]} allowlist lacks {sorted(missing)} granted by {path.name}"


def test_unresolvable_managed_policy_arn_fails_closed():
    for arn in ({"Ref": "PolicyArnParam"}, {"Fn::ImportValue": "Missing"},
                "arn:aws:iam::123456789012:policy/not-in-the-app"):
        found = roles_allowed(role_statements({"s": _mp_role_tpl([arn])}), DDB_WRITE_ACTIONS, _TABLE)
        assert found == {_ROLE: set(DDB_WRITE_ACTIONS)}, f"{arn!r} did not fail closed"


def test_reviewer_mutation_customer_mp_star_and_dynamodb_full_access_is_seen():
    """SF3 W1 mutation: a Ref'd MP with ``dynamodb:*`` plus ``AmazonDynamoDBFullAccess`` (returned {} before)."""
    tpl = _mp_role_tpl([{"Ref": "MP"}, "arn:aws:iam::aws:policy/AmazonDynamoDBFullAccess"], extra={
        "MP": {"Type": "AWS::IAM::ManagedPolicy", "Properties": {"PolicyDocument": _DDB_STAR_DOC}}})
    assert roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, _TABLE) == {_ROLE: set(DDB_WRITE_ACTIONS)}


def test_users_and_groups_are_scanned_and_keyed_apart_from_roles():
    tpl = {"Resources": {
        "U": {"Type": "AWS::IAM::User", "Properties": {"UserName": _ROLE, "Policies": [
            {"PolicyName": "p", "PolicyDocument": {"Statement": [_allow("dynamodb:PutItem", "*")]}}]}},
        "G": {"Type": "AWS::IAM::Group", "Properties": {
            "GroupName": "ops", "ManagedPolicyArns": ["arn:aws:iam::aws:policy/AdministratorAccess"]}},
        "U2": {"Type": "AWS::IAM::User", "Properties": {"UserName": "ci"}},
        "P": {"Type": "AWS::IAM::Policy", "Properties": {"Users": [{"Ref": "U2"}], "PolicyDocument": {
            "Statement": [_allow("dynamodb:DeleteItem", "arn:aws:dynamodb:*:*:table/*")]}}},
        "GP": {"Type": "AWS::IAM::GroupPolicy", "Properties": {"GroupName": "devs", "PolicyDocument": {
            "Statement": [_allow("dynamodb:UpdateItem", "*")]}}},
    }}
    found = roles_allowed(role_statements({"s": tpl}), DDB_WRITE_ACTIONS, _TABLE)
    assert found == {f"user:{_ROLE}": {"dynamodb:PutItem"}, "group:ops": set(DDB_WRITE_ACTIONS),
                     "user:ci": {"dynamodb:DeleteItem"}, "group:devs": {"dynamodb:UpdateItem"}}
