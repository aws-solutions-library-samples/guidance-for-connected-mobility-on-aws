# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for Fleet Intelligence maker-track infrastructure (stage D, task 8.2).

Spec: 2026-10-05-fi-fleet-health-stage-d § G8-D1/D2/D3/D6 (task 8.2).

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_maker.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import pytest

_STAGE = "staging"
_ACCOUNT = "123456789012"
_PRIMARY_REGION = "us-west-2"
_ADP_REGION = "us-east-1"
_UI_STACK = f"cms-{_STAGE}-ui"
_NAMESPACE = "CMS/FleetIntelligence"
_TOPIC_NAME = f"{_UI_STACK}-security-operators"


@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_PRIMARY_REGION))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def ui_template_with_avx_context() -> dict:
    """Template synthesised with avxApiEndpoint in context (tests env var pick-up)."""
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={"avxApiEndpoint": "https://avx.example.invalid"})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_PRIMARY_REGION))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _resolve(node):
    if isinstance(node, dict):
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        if "Ref" in node:
            known = {"AWS::Partition": "aws", "AWS::AccountId": _ACCOUNT,
                     "AWS::Region": _PRIMARY_REGION, "AWS::URLSuffix": "amazonaws.com"}
            return known.get(node["Ref"], f"{{Ref:{node['Ref']}}}")
        if "Fn::GetAtt" in node:
            res_id, attr = node["Fn::GetAtt"]
            return f"{{GetAtt:{res_id}.{attr}}}"
        if "Fn::Select" in node:
            idx, arr = node["Fn::Select"]
            return _resolve(arr[idx])
        if "Fn::Split" in node:
            sep, val = node["Fn::Split"]
            return _resolve(val).split(sep)
        return {k: _resolve(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(p) for p in node]
    return node


def _as_set(node) -> set:
    resolved = _resolve(node)
    if isinstance(resolved, str):
        return {resolved}
    return set(resolved)


def _fi_policy_all_statements(template: dict) -> list[dict]:
    """Collect every Allow statement attached to the FI role (inline + managed)."""
    role_ids = {
        k for k, v in template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role" and k.startswith("FleetIntelligenceRole")
    }
    assert len(role_ids) == 1
    fi_role_id = next(iter(role_ids))
    inline_docs = [
        v["Properties"]["PolicyDocument"]
        for v in template["Resources"].values()
        if v["Type"] == "AWS::IAM::Policy"
        and any(fi_role_id in json.dumps(r) for r in v["Properties"].get("Roles", []))
    ]
    managed_docs = [
        v["Properties"]["PolicyDocument"]
        for v in template["Resources"].values()
        if v["Type"] == "AWS::IAM::ManagedPolicy"
        and any(fi_role_id in json.dumps(r) for r in v["Properties"].get("Roles", []))
    ]
    stmts: list[dict] = []
    for d in inline_docs + managed_docs:
        stmts.extend(d["Statement"])
    return stmts


def _sid(template: dict, sid: str) -> dict:
    stmts = _fi_policy_all_statements(template)
    matches = [s for s in stmts if s.get("Sid") == sid]
    assert len(matches) == 1, (
        f"expected one statement Sid={sid!r}, found {len(matches)}; "
        f"sids: {sorted(s.get('Sid') for s in stmts)}"
    )
    return matches[0]


def _fi_fn_env(template: dict) -> dict:
    fns = [
        v for k, v in _of_type(template, "AWS::Lambda::Function").items()
        if k.startswith("FleetIntelligenceFunction")
    ]
    assert len(fns) == 1
    return fns[0]["Properties"]["Environment"]["Variables"]


# ---------------------------------------------------------------------------
# Cognito ProductEngineerGroup
# ---------------------------------------------------------------------------

def test_product_engineer_group_exists(ui_template) -> None:
    """One AWS::Cognito::UserPoolGroup with GroupName=product-engineer.

    Mutation: change GroupName → equality fails.
    """
    groups = [
        v["Properties"] for v in _of_type(ui_template, "AWS::Cognito::UserPoolGroup").values()
        if v["Properties"].get("GroupName") == "product-engineer"
    ]
    assert len(groups) == 1, (
        f"expected one product-engineer group, found {len(groups)}"
    )


def test_product_engineer_group_retain_policies(ui_template) -> None:
    """DeletionPolicy=Retain + UpdateReplacePolicy=Retain (required for CFN import).

    Mutation: remove one RETAIN → policy check fails.
    """
    for k, v in _of_type(ui_template, "AWS::Cognito::UserPoolGroup").items():
        if v["Properties"].get("GroupName") != "product-engineer":
            continue
        dp = v.get("DeletionPolicy")
        urp = v.get("UpdateReplacePolicy")
        assert dp == "Retain", f"ProductEngineerGroup DeletionPolicy={dp!r}; expected Retain"
        assert urp == "Retain", f"ProductEngineerGroup UpdateReplacePolicy={urp!r}; expected Retain"


def test_product_engineer_group_user_pool_ref(ui_template) -> None:
    """UserPoolId is a Ref to the CMS user pool (not a hardcoded string).

    Mutation: replace Ref with a literal ARN → isinstance(Ref, str) check flips.
    """
    pool_ids = {
        k for k, v in template_resources(ui_template).items()
        if v["Type"] == "AWS::Cognito::UserPool"
    }
    for v in _of_type(ui_template, "AWS::Cognito::UserPoolGroup").values():
        if v["Properties"].get("GroupName") != "product-engineer":
            continue
        uid = v["Properties"]["UserPoolId"]
        # Must be a Ref to one of the pool logical IDs
        assert isinstance(uid, dict) and "Ref" in uid, (
            f"ProductEngineerGroup UserPoolId is not a Ref: {uid!r}"
        )
        assert uid["Ref"] in pool_ids, (
            f"ProductEngineerGroup UserPoolId Ref {uid['Ref']!r} not in pools {pool_ids}"
        )


def template_resources(template: dict) -> dict:
    return template["Resources"]


# ---------------------------------------------------------------------------
# Lambda env vars
# ---------------------------------------------------------------------------

_AVX_INVESTIGATIONS_TABLE = f"vsa-{_STAGE}-avx-investigations"
_DIGITAL_THREAD_TABLE = f"adp-{_STAGE}-digital-thread"


def test_fi_env_avx_investigations_table_name(ui_template) -> None:
    """AVX_INVESTIGATIONS_TABLE_NAME = vsa-staging-avx-investigations.

    Mutation: change to any other value → equality fails.
    """
    env = _fi_fn_env(ui_template)
    assert env.get("AVX_INVESTIGATIONS_TABLE_NAME") == _AVX_INVESTIGATIONS_TABLE, (
        f"AVX_INVESTIGATIONS_TABLE_NAME={env.get('AVX_INVESTIGATIONS_TABLE_NAME')!r}; "
        f"expected {_AVX_INVESTIGATIONS_TABLE!r}"
    )


def test_fi_env_digital_thread_table_name(ui_template) -> None:
    """DIGITAL_THREAD_TABLE_NAME = adp-staging-digital-thread.

    Mutation: change table name → equality fails.
    """
    env = _fi_fn_env(ui_template)
    assert env.get("DIGITAL_THREAD_TABLE_NAME") == _DIGITAL_THREAD_TABLE, (
        f"DIGITAL_THREAD_TABLE_NAME={env.get('DIGITAL_THREAD_TABLE_NAME')!r}; "
        f"expected {_DIGITAL_THREAD_TABLE!r}"
    )


_OTA_CAMPAIGNS_ISSUED_TABLE = f"adp-{_STAGE}-ota-campaigns-issued"


def test_fi_env_ota_campaigns_issued_table_name(ui_template) -> None:
    """OTA_CAMPAIGNS_ISSUED_TABLE_NAME = adp-staging-ota-campaigns-issued.

    Mutation: change table name → equality fails.
    """
    env = _fi_fn_env(ui_template)
    assert env.get("OTA_CAMPAIGNS_ISSUED_TABLE_NAME") == _OTA_CAMPAIGNS_ISSUED_TABLE, (
        f"OTA_CAMPAIGNS_ISSUED_TABLE_NAME={env.get('OTA_CAMPAIGNS_ISSUED_TABLE_NAME')!r}; "
        f"expected {_OTA_CAMPAIGNS_ISSUED_TABLE!r}"
    )


def test_fi_env_avx_api_endpoint_from_context(ui_template_with_avx_context) -> None:
    """AVX_API_ENDPOINT picks up avxApiEndpoint from context.

    Mutation: remove the try_get_context call → value stays empty instead.
    """
    env = _fi_fn_env(ui_template_with_avx_context)
    assert env.get("AVX_API_ENDPOINT") == "https://avx.example.invalid", (
        f"AVX_API_ENDPOINT={env.get('AVX_API_ENDPOINT')!r}; "
        "expected 'https://avx.example.invalid' (from context)"
    )


# ---------------------------------------------------------------------------
# FleetIntelligenceMakerPolicy IAM statements
# ---------------------------------------------------------------------------

_AVX_FINDINGS_TABLE = f"vsa-{_STAGE}-avx-findings"
_MAKER_POLICY_KEY = "FleetIntelligenceMakerPolicy"


def test_maker_policy_exists_and_attached_to_fi_role(ui_template) -> None:
    """One FleetIntelligenceMakerPolicy managed policy attached to the FI role only.

    Mutation: attach to a different role → role-id assertion fails.
    """
    role_ids = {
        k for k, v in ui_template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role" and k.startswith("FleetIntelligenceRole")
    }
    assert len(role_ids) == 1
    fi_role_id = next(iter(role_ids))
    policies = {
        k: v for k, v in ui_template["Resources"].items()
        if v["Type"] == "AWS::IAM::ManagedPolicy" and k.startswith(_MAKER_POLICY_KEY)
    }
    assert len(policies) == 1, f"expected one {_MAKER_POLICY_KEY}, got {sorted(policies)}"
    roles_raw = _resolve(next(iter(policies.values()))["Properties"].get("Roles", []))
    assert len(roles_raw) == 1 and fi_role_id in json.dumps(roles_raw), (
        f"{_MAKER_POLICY_KEY} not attached to FI role only; Roles={roles_raw!r}"
    )


def test_maker_by_finding_key_exact_actions(ui_template) -> None:
    """AvxFindingsByFindingKeyQuery: exactly Query — no GetItem, no Scan.

    Mutation: add GetItem → action-set check fails.
    """
    st = _sid(ui_template, "AvxFindingsByFindingKeyQuery")
    assert _as_set(st["Action"]) == {"dynamodb:Query"}, (
        f"AvxFindingsByFindingKeyQuery actions: {sorted(_as_set(st['Action']))}"
    )


def test_maker_by_finding_key_exact_resource(ui_template) -> None:
    """AvxFindingsByFindingKeyQuery: exactly …/index/by_finding_key, not the base table.

    Mutation: grant base table → resource check fails.
    """
    st = _sid(ui_template, "AvxFindingsByFindingKeyQuery")
    resources = _as_set(st["Resource"])
    expected = (
        f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table"
        f"/{_AVX_FINDINGS_TABLE}/index/by_finding_key"
    )
    assert resources == {expected}, (
        f"AvxFindingsByFindingKeyQuery resources: {sorted(resources)}"
    )


def test_maker_investigations_exact_actions(ui_template) -> None:
    """AvxInvestigationsGetItem: exactly GetItem — no Query, no Scan.

    Mutation: add Query → action-set check fails.
    """
    st = _sid(ui_template, "AvxInvestigationsGetItem")
    assert _as_set(st["Action"]) == {"dynamodb:GetItem"}, (
        f"AvxInvestigationsGetItem actions: {sorted(_as_set(st['Action']))}"
    )


def test_maker_investigations_exact_resource(ui_template) -> None:
    """AvxInvestigationsGetItem: exactly the AVX investigations table ARN (this region).

    Mutation: add /index/* suffix → resource check fails.
    """
    st = _sid(ui_template, "AvxInvestigationsGetItem")
    resources = _as_set(st["Resource"])
    expected = (
        f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table/{_AVX_INVESTIGATIONS_TABLE}"
    )
    assert resources == {expected}, (
        f"AvxInvestigationsGetItem resources: {sorted(resources)}"
    )


def test_no_investigations_beyond_getitem(ui_template) -> None:
    """No FI statement grants broader than GetItem on the AVX investigations table
    or anything that IAM would match as that table (wildcards in resource or action).

    Probes: base table, an index, and a stream ARN.
    Wildcard DynamoDB actions (dynamodb:*, dynamodb:Q*) count.

    Mutation b5: unnamed statement with dynamodb:Scan on table/vsa-staging-avx-invest*
    → the wildcard resource matches the base table via fnmatch → caught.
    """
    import re as _re  # noqa: PLC0415

    def _iam_match(pattern: str, value: str) -> bool:
        rx = "^" + _re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
        return bool(_re.match(rx, value))

    def _could_be_dynamodb(action: str) -> bool:
        """True if action is, or could cover, a DynamoDB action."""
        if action.lower().startswith("dynamodb:"):
            return True
        # Wildcard: does `action` as a pattern match a concrete DynamoDB action?
        return _iam_match(action, "dynamodb:GetItem") or _iam_match(action, "dynamodb:Scan")

    probes = [
        f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table/{_AVX_INVESTIGATIONS_TABLE}",
        f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table/{_AVX_INVESTIGATIONS_TABLE}/index/lock-index",
        f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table/{_AVX_INVESTIGATIONS_TABLE}/stream/2026-01-01T00:00:00.000",
    ]

    for st in _fi_policy_all_statements(ui_template):
        if st.get("Effect") != "Allow":
            continue
        raw_actions = [a for a in _as_set(st.get("Action", [])) if isinstance(a, str)]
        dynamodb_actions = [a for a in raw_actions if _could_be_dynamodb(a)]
        if not dynamodb_actions:
            continue
        resources = _as_set(st.get("Resource", []))
        for probe in probes:
            if not any(_iam_match(str(r), probe) for r in resources):
                continue
            for action in dynamodb_actions:
                assert action == "dynamodb:GetItem", (
                    f"Sid={st.get('Sid')!r} grants {action!r} (beyond GetItem) on "
                    f"a resource matching {probe!r}"
                )


def _reaches_prefix(pattern: str, prefix: str) -> bool:
    """True when an IAM pattern (`*` any run, `?` one character) matches SOME string that starts
    with `prefix`. Used to ask "can this resource/action pattern reach X?" without enumerating
    probes (security review G8 cycle 1 s1b-W1; general cycle 3 b-W1 showed probe lists miss
    wildcards)."""
    seen = set()
    stack = [(0, 0)]
    while stack:
        i, j = stack.pop()
        if j == len(prefix):
            return True
        if (i, j) in seen or i == len(pattern):
            continue
        seen.add((i, j))
        c = pattern[i]
        if c == "*":
            stack.append((i + 1, j))
            stack.append((i, j + 1))
        elif c == "?" or c == prefix[j]:
            stack.append((i + 1, j + 1))
    return False


# Every ADP resource the FI role can reach is read-only, whoever wrote the statement (security
# review G8 cycle 1 s1b-W1: an UNNAMED statement escaped every Sid-keyed test).
_ADP_READ_ACTIONS = {
    "dynamodb": {"dynamodb:Scan", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:BatchGetItem",
                 "dynamodb:DescribeTable"},
    "glue": {"glue:GetDatabase", "glue:GetDatabases", "glue:GetTable", "glue:GetTables",
             "glue:GetPartition", "glue:GetPartitions", "glue:BatchGetPartition"},
    "s3": {"s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"},
}
_ADP_RESOURCE_PREFIXES = {
    "dynamodb": f"arn:aws:dynamodb:{_ADP_REGION}:{_ACCOUNT}:table/adp-",
    "glue": f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:",
    # Every ADP bucket is named adp-<stage>-...: the lake, governance, Athena results (security
    # review G8 cycle 2 W2a). CMS's own buckets are cms-<stage>-..., so they never match.
    "s3": "arn:aws:s3:::adp-",
}
# Lake Formation grants govern ADP data and take Resource "*": the FI role may hold only this.
_LF_ALLOWED_ACTIONS = {"lakeformation:GetDataAccess"}
_PSEUDO = {"AWS::Partition": "aws", "AWS::AccountId": _ACCOUNT, "AWS::Region": _PRIMARY_REGION,
           "AWS::URLSuffix": "amazonaws.com"}


def _resolve_fail_closed(node, resources: dict):
    """Flatten a policy Resource for the read-only guard, failing CLOSED (security review G8
    cycle 2 W2c): a Ref to a resource in this template and a GetAtt stay as CMS-owned
    placeholders; a pseudo parameter resolves; anything the guard can't see through (a Ref to a
    Parameter, Fn::Sub, Fn::ImportValue, Fn::If, ...) becomes "*", which reaches every prefix."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return [_resolve_fail_closed(x, resources) for x in node]
    if isinstance(node, dict):
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            flat = [_resolve_fail_closed(x, resources) for x in parts]
            return sep.join(x if isinstance(x, str) else "*" for x in flat)
        if "Ref" in node:
            ref = node["Ref"]
            if ref in _PSEUDO:
                return _PSEUDO[ref]
            return f"{{Ref:{ref}}}" if ref in resources else "*"
        if "Fn::GetAtt" in node:
            res_id = node["Fn::GetAtt"][0]
            return f"{{GetAtt:{res_id}}}" if res_id in resources else "*"
        if "Fn::Select" in node or "Fn::Split" in node:
            out = _resolve(node)
            return out if isinstance(out, str) and "Fn::" not in out else "*"
    return "*"


def test_resolve_fail_closed_self_check() -> None:
    res = {"CostActionsTable": {}}
    assert _resolve_fail_closed({"Fn::Sub": "arn:aws:dynamodb:x:y:table/adp-z"}, res) == "*"
    assert _resolve_fail_closed({"Fn::ImportValue": "AdpTableArn"}, res) == "*"
    assert _resolve_fail_closed({"Ref": "SomeParameter"}, res) == "*"
    assert _resolve_fail_closed({"Fn::GetAtt": ["CostActionsTable", "Arn"]}, res) == "{GetAtt:CostActionsTable}"
    assert _resolve_fail_closed(
        {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"}, ":s3:::adp-x"]]}, res) == "arn:aws:s3:::adp-x"


def test_reaches_prefix_self_check() -> None:
    assert _reaches_prefix("*", "arn:aws:dynamodb:")
    assert _reaches_prefix("arn:aws:dynamodb:*:*:table/*", _ADP_RESOURCE_PREFIXES["dynamodb"])
    assert _reaches_prefix("dynamodb:*", "dynamodb:")
    assert _reaches_prefix("dynamo?b:Put*", "dynamodb:")
    assert not _reaches_prefix("cloudwatch:PutMetricData", "dynamodb:")
    assert not _reaches_prefix(
        f"arn:aws:dynamodb:{_PRIMARY_REGION}:{_ACCOUNT}:table/vsa-staging-avx-findings",
        _ADP_RESOURCE_PREFIXES["dynamodb"])


def test_fi_role_adp_resources_read_only(ui_template) -> None:
    """Walk EVERY Allow statement on the FI role, named or not: wherever a resource pattern can
    reach an ADP DynamoDB table, the ADP Glue catalog or the ADP lake bucket, every action that
    can apply to that service is in its exact read set (so `dynamodb:*` or an unnamed
    `dynamodb:PutItem` fails). NotAction/NotResource are refused outright.

    Mutation M-s1b-6: an unnamed Allow `dynamodb:PutItem` on adp-{stage}-ota-campaigns-issued.
    """
    checked = 0
    visited: set = set()
    template_resources = ui_template["Resources"]
    for st in _fi_policy_all_statements(ui_template):
        if st.get("Effect") != "Allow":
            continue
        assert "NotAction" not in st and "NotResource" not in st, st
        actions = _as_set(st.get("Action", []))
        for a in actions:
            if _reaches_prefix(str(a), "lakeformation:"):
                assert a in _LF_ALLOWED_ACTIONS, (
                    f"Sid={st.get('Sid')!r} grants {a!r}: the FI role may hold only "
                    f"{sorted(_LF_ALLOWED_ACTIONS)} in Lake Formation")
        raw = st.get("Resource", [])
        flat = _resolve_fail_closed(raw if isinstance(raw, list) else [raw], template_resources)
        for r in flat:
            for svc, prefix in _ADP_RESOURCE_PREFIXES.items():
                if not _reaches_prefix(str(r), prefix):
                    continue
                for a in actions:
                    if _reaches_prefix(str(a), f"{svc}:"):
                        checked += 1
                        visited.add(a)
                        assert a in _ADP_READ_ACTIONS[svc], (
                            f"Sid={st.get('Sid')!r} grants {a!r} on {r!r}: ADP {svc} resources "
                            f"are read-only for the FI role")
    # Anti-vacuity: the maker's own ADP reads were walked (security review G8 cycle 2 S2).
    assert checked >= 5, checked
    assert {"dynamodb:Scan", "s3:GetObject", "s3:ListBucket"} <= visited, sorted(visited)
    assert any(a.startswith("glue:Get") for a in visited), sorted(visited)


def test_no_fi_statement_on_avx_actions_base_table(ui_template) -> None:
    """Only FiAvxActionsGetItem (stage-E rebalancing, G7E-D8) may reference
    vsa-*-avx-actions; no other FI statement should silently reach that table.

    Mutation: add a second statement with that table → this test fails.
    """
    _ALLOWED_AVX_ACTIONS_SID = "FiAvxActionsGetItem"
    for st in _fi_policy_all_statements(ui_template):
        if st.get("Effect") != "Allow":
            continue
        if st.get("Sid") == _ALLOWED_AVX_ACTIONS_SID:
            continue   # this statement is the deliberate rebalancing grant
        for r in _as_set(st.get("Resource", [])):
            resolved = _resolve(r) if not isinstance(r, str) else r
            assert not (isinstance(resolved, str) and "avx-actions" in resolved), (
                f"Sid={st.get('Sid')!r} unexpectedly references avx-actions table: {resolved!r}"
            )


def test_maker_ota_campaigns_issued_scan_exact_action(ui_template) -> None:
    """OtaCampaignsIssuedScan: exactly dynamodb:Scan — no GetItem, no Query.

    Mutation: change to dynamodb:GetItem → action-set check fails.
    """
    st = _sid(ui_template, "OtaCampaignsIssuedScan")
    assert _as_set(st["Action"]) == {"dynamodb:Scan"}, (
        f"OtaCampaignsIssuedScan actions: {sorted(_as_set(st['Action']))}"
    )


def test_maker_ota_campaigns_issued_scan_exact_resource(ui_template) -> None:
    """OtaCampaignsIssuedScan: base DDB table in ADP region, no index.

    Mutation: add /index/* suffix → resource check fails.
    Mutation: use primary region instead of ADP region → resource check fails.
    """
    st = _sid(ui_template, "OtaCampaignsIssuedScan")
    resources = _as_set(st["Resource"])
    expected = (
        f"arn:aws:dynamodb:{_ADP_REGION}:{_ACCOUNT}:table/{_OTA_CAMPAIGNS_ISSUED_TABLE}"
    )
    assert resources == {expected}, (
        f"OtaCampaignsIssuedScan resources: {sorted(resources)}"
    )


def test_maker_engineering_glue_exact_actions(ui_template) -> None:
    """AdpEngineeringGlueRead: exactly the four Glue read actions — no Put/Create/Delete.

    Mutation: add GetDatabase wildcard → action set stays the same (doesn't help this test),
    add glue:CreateTable → action-set check fails.
    """
    st = _sid(ui_template, "AdpEngineeringGlueRead")
    assert _as_set(st["Action"]) == {
        "glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:GetPartitions",
    }, f"AdpEngineeringGlueRead actions: {sorted(_as_set(st['Action']))}"


_ENGINEERING_DB = f"adp_{_STAGE}_engineering"
_OTA_CAMPAIGNS_DB = f"adp_{_STAGE}_ota_campaigns"
_ENGINEERING_TABLES = frozenset({
    "fault_patterns", "quality_signals", "digital_thread",
    "vehicle_build_components",
    "fault_population_rates", "parameters",
    # FI stage D 9.3 (architect-authorized addition): the recall views' base table since
    # ADP 9.1; test_ui_stack_fi_recall_engineering.py pins the recall side.
    "recall_campaigns_issued",
})


def test_maker_engineering_glue_databases(ui_template) -> None:
    """AdpEngineeringGlueRead: catalog + engineering db + ota_campaigns db all present.

    Mutation: remove engineering database → assertion fails.
    """
    st = _sid(ui_template, "AdpEngineeringGlueRead")
    resources = _as_set(st["Resource"])
    catalog_arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:catalog"
    assert catalog_arn in resources, f"catalog ARN missing from AdpEngineeringGlueRead"
    assert f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/{_ENGINEERING_DB}" in resources, (
        f"engineering database missing; resources: {sorted(resources)}"
    )
    assert f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/{_OTA_CAMPAIGNS_DB}" in resources, (
        f"ota_campaigns database missing; resources: {sorted(resources)}"
    )


def test_maker_engineering_glue_exact_tables(ui_template) -> None:
    """AdpEngineeringGlueRead: exactly the engineering tables in _ENGINEERING_TABLES + ota_campaigns.ota_campaigns.

    Mutation: drop a table, or make one a glob (recall_campaigns_issued*) → found-set check fails.
    """
    st = _sid(ui_template, "AdpEngineeringGlueRead")
    resources = _as_set(st["Resource"])
    eng_prefix = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_ENGINEERING_DB}/"
    found_eng = {r.removeprefix(eng_prefix) for r in resources if r.startswith(eng_prefix)}
    assert found_eng == _ENGINEERING_TABLES, (
        f"engineering tables in AdpEngineeringGlueRead: {sorted(found_eng)}"
    )
    ota_table = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/{_OTA_CAMPAIGNS_DB}/ota_campaigns"
    assert ota_table in resources, (
        f"ota_campaigns.ota_campaigns missing from AdpEngineeringGlueRead"
    )


def test_maker_engineering_glue_no_wildcard_tables(ui_template) -> None:
    """No wildcard table/ ARN in AdpEngineeringGlueRead — named tables only.

    Mutation: replace named tables with table/{db}/* → wildcard-absent check fails.
    """
    st = _sid(ui_template, "AdpEngineeringGlueRead")
    for r in _as_set(st["Resource"]):
        assert not (
            r.startswith(f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/")
            and r.endswith("/*")
        ), f"wildcard table ARN in AdpEngineeringGlueRead: {r!r}"


_ADP_LAKE = f"adp-{_STAGE}-foundation-lake-{_ACCOUNT}-{_ADP_REGION}"
_MAKER_S3_PREFIXES = frozenset({
    "curated/engineering/",
    "config/engineering/",
    "curated/ota_campaigns/",
})


def test_maker_s3_read_exact_actions(ui_template) -> None:
    """AdpEngineeringS3Read: exactly s3:GetObject."""
    st = _sid(ui_template, "AdpEngineeringS3Read")
    assert _as_set(st["Action"]) == {"s3:GetObject"}, (
        f"AdpEngineeringS3Read actions: {sorted(_as_set(st['Action']))}"
    )


def test_maker_s3_read_exact_prefixes(ui_template) -> None:
    """AdpEngineeringS3Read: exactly the three prefixes.

    Mutation: add an extra prefix → exact-set check fails.
    """
    st = _sid(ui_template, "AdpEngineeringS3Read")
    lake_prefix = f"arn:aws:s3:::{_ADP_LAKE}/"
    found = frozenset(
        r.removeprefix(lake_prefix).rstrip("*")
        for r in _as_set(st["Resource"])
        if r.startswith(lake_prefix)
    )
    assert found == _MAKER_S3_PREFIXES, (
        f"AdpEngineeringS3Read prefixes: {sorted(found)!r}"
    )


def test_maker_s3_no_restricted_path(ui_template) -> None:
    """No AdpEngineeringS3Read resource contains 'restricted/'.

    Mutation: add restricted/ prefix → this test fails.
    """
    st = _sid(ui_template, "AdpEngineeringS3Read")
    for r in _as_set(st["Resource"]):
        assert "restricted/" not in str(r), (
            f"AdpEngineeringS3Read contains restricted/ path: {r!r}"
        )


def test_maker_s3_list_exact_actions(ui_template) -> None:
    """AdpEngineeringS3List: exactly s3:ListBucket."""
    st = _sid(ui_template, "AdpEngineeringS3List")
    assert _as_set(st["Action"]) == {"s3:ListBucket"}, (
        f"AdpEngineeringS3List actions: {sorted(_as_set(st['Action']))}"
    )


def test_maker_s3_list_prefix_condition_exact(ui_template) -> None:
    """AdpEngineeringS3List s3:prefix condition is exactly {p.rstrip('/'), p+'*'}
    for every maker prefix — no more, no less.

    Mutation b2: drops config/engineering* → found set != expected.
    Mutation b1: adds restricted/engineering* → found set != expected.
    """
    st = _sid(ui_template, "AdpEngineeringS3List")
    cond = st.get("Condition", {})
    prefixes = set(cond.get("StringLike", {}).get("s3:prefix", []))
    assert prefixes, "AdpEngineeringS3List has no s3:prefix condition"
    expected = frozenset(
        p
        for prefix in _MAKER_S3_PREFIXES
        for p in (prefix.rstrip("/"), f"{prefix}*")
    )
    assert prefixes == expected, (
        f"AdpEngineeringS3List s3:prefix condition mismatch:\n"
        f"  expected: {sorted(expected)}\n"
        f"  found:    {sorted(prefixes)}"
    )


def test_role_every_lake_getobject_prefix_has_matching_list_prefix(ui_template) -> None:
    """Every s3:GetObject resource on the ADP lake has a corresponding s3:ListBucket
    prefix in a List statement on the same bucket.

    Catches a GetObject grant whose table location is un-listable, which causes
    Athena to fail at query time even though all other guards pass.
    """
    import re as _re  # noqa: PLC0415

    def _iam_match(pattern: str, value: str) -> bool:
        rx = "^" + _re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
        return bool(_re.match(rx, value))

    lake_prefix = f"arn:aws:s3:::{_ADP_LAKE}/"
    all_stmts = _fi_policy_all_statements(ui_template)

    # Collect all prefixes covered by List statements on the lake bucket
    list_prefixes: set[str] = set()
    for st in all_stmts:
        if st.get("Effect") != "Allow":
            continue
        actions = _as_set(st.get("Action", []))
        if not any(_iam_match(a, "s3:ListBucket") for a in actions if isinstance(a, str)):
            continue
        resources = _as_set(st.get("Resource", []))
        if not any(str(r).endswith(f"/{_ADP_LAKE}") or str(r) == f"arn:aws:s3:::{_ADP_LAKE}"
                   for r in resources):
            continue
        cond = st.get("Condition", {})
        raw = cond.get("StringLike", {}).get("s3:prefix") or []
        if isinstance(raw, str):
            raw = [raw]
        list_prefixes.update(raw)

    # Every GetObject resource on the lake must be covered by a List prefix
    for st in all_stmts:
        if st.get("Effect") != "Allow":
            continue
        actions = _as_set(st.get("Action", []))
        if not any(_iam_match(a, "s3:GetObject") for a in actions if isinstance(a, str)):
            continue
        for r in _as_set(st.get("Resource", [])):
            r = str(r)
            if not r.startswith(lake_prefix):
                continue
            obj_prefix = r[len(lake_prefix):]  # e.g. "curated/engineering/*"
            # Strip trailing wildcard to get the folder path
            folder = obj_prefix.rstrip("*").rstrip("/") + "/"
            below = folder + "x/"
            assert (
                any(_iam_match(p, folder) or _iam_match(p, folder.rstrip("/")) for p in list_prefixes)
                and any(_iam_match(p, below) for p in list_prefixes)
            ), (
                f"Sid={st.get('Sid')!r}: GetObject covers lake/{obj_prefix!r} but "
                f"no List prefix covers {folder!r} or sub-path {below!r}; "
                f"list_prefixes={sorted(list_prefixes)}"
            )


def test_no_fi_maker_statement_resource_contains_restricted(ui_template) -> None:
    """No statement in FleetIntelligenceMakerPolicy references 'restricted/' in
    Resources OR in Condition values.

    Mutation b1: adds restricted/engineering* to AdpEngineeringS3List Condition
    → Condition-value check fails even though Resource is clean.
    """
    def _can_reach(pattern: str, prefix: str = "restricted/") -> bool:
        """True when the IAM StringLike pattern matches SOME string that starts with `prefix`
        (cycle 3 b-W1: a probe list missed `*/engineering/*` and `?estricted/engineering/*`).
        `*` matches any run of characters, `?` one character; once the prefix is consumed, any
        remaining pattern can match some suffix."""
        seen = set()
        stack = [(0, 0)]
        while stack:
            i, j = stack.pop()
            if j == len(prefix):
                return True
            if (i, j) in seen or i == len(pattern):
                continue
            seen.add((i, j))
            c = pattern[i]
            if c == "*":
                stack.append((i + 1, j))
                stack.append((i, j + 1))
            elif c == "?" or c == prefix[j]:
                stack.append((i + 1, j + 1))
        return False

    for _ok in ("curated/engineering/*", "config/fleet_health/*", "curated/fleet_fault_events"):
        assert not _can_reach(_ok), _ok
    for _bad in ("*", "*/engineering/*", "?estricted/engineering/*", "r*", "restricted/x/answer_key/x"):
        assert _can_reach(_bad), _bad

    policies = {
        k: v for k, v in ui_template["Resources"].items()
        if v["Type"] == "AWS::IAM::ManagedPolicy" and k.startswith(_MAKER_POLICY_KEY)
    }
    for v in policies.values():
        for st in v["Properties"]["PolicyDocument"]["Statement"]:
            for r in _as_set(st.get("Resource", [])):
                assert "restricted/" not in str(_resolve(r)), (
                    f"MakerPolicy Sid={st.get('Sid')!r} resource contains restricted/: {r!r}"
                )
            # Check all condition values with IAM wildcard matching
            for cond_op, cond_map in st.get("Condition", {}).items():
                for cond_key, cond_values in cond_map.items():
                    values = [cond_values] if isinstance(cond_values, str) else cond_values
                    for val in values:
                        assert "restricted" not in str(val) and not _can_reach(str(val)), (
                            f"MakerPolicy Sid={st.get('Sid')!r} Condition {cond_key}={val!r} "
                            f"can list/access restricted/ path (contains 'restricted' or can match a key under restricted/)"
                        )


# ---------------------------------------------------------------------------
# Population routes
# ---------------------------------------------------------------------------

def _build_path_map(template: dict) -> dict[str, str]:
    resources = _of_type(template, "AWS::ApiGateway::Resource")
    entries: dict[str, tuple[str, object]] = {
        k: (v["Properties"]["PathPart"], v["Properties"]["ParentId"])
        for k, v in resources.items()
    }

    def _path(rid: str) -> str:
        if rid not in entries:
            return ""
        part, parent = entries[rid]
        if isinstance(parent, dict) and "Fn::GetAtt" in parent:
            return f"/{part}"
        if isinstance(parent, dict) and "Ref" in parent:
            return f"{_path(parent['Ref'])}/{part}"
        return f"/{part}"

    return {rid: _path(rid) for rid in entries}


def _fi_methods(template: dict) -> list[tuple[str, str]]:
    path_map = _build_path_map(template)
    result: list[tuple[str, str]] = []
    for v in _of_type(template, "AWS::ApiGateway::Method").values():
        props = v["Properties"]
        if props.get("AuthorizationType") != "COGNITO_USER_POOLS":
            continue
        rid_ref = props.get("ResourceId", {})
        if isinstance(rid_ref, dict) and "Ref" in rid_ref:
            path = path_map.get(rid_ref["Ref"], "")
        else:
            continue
        if "/fleet-intelligence" in path:
            result.append((props["HttpMethod"], path))
    return result


_REQUIRED_POPULATION_ROUTES = {
    ("GET",  "/fleet-intelligence/population/patterns"),
    ("GET",  "/fleet-intelligence/population/patterns/{patternId}"),
    ("POST", "/fleet-intelligence/population/patterns/{patternId}/investigations"),
    ("GET",  "/fleet-intelligence/population/signals"),
    ("GET",  "/fleet-intelligence/population/health-rollup"),
    ("GET",  "/fleet-intelligence/population/threads"),
    ("GET",  "/fleet-intelligence/population/threads/{threadId}"),
    ("POST", "/fleet-intelligence/population/threads/{threadId}/issue"),
    ("GET",  "/fleet-intelligence/population/campaigns/software"),
    ("GET",  "/fleet-intelligence/population/investigations/{investigationId}"),
    ("POST", "/fleet-intelligence/population/investigations/{investigationId}/decision"),
    ("POST", "/fleet-intelligence/population/investigations/{investigationId}/decline"),
}


def test_required_population_routes_present_with_cognito(ui_template) -> None:
    """All 12 population routes exist with COGNITO authorization.

    Mutation: remove one _fi_method call → that route absent from found set.
    """
    actual = {
        (method, re.sub(r".*/fleet-intelligence", "/fleet-intelligence", path))
        for method, path in _fi_methods(ui_template)
    }
    still_missing = _REQUIRED_POPULATION_ROUTES - actual
    assert not still_missing, (
        "Required population routes missing COGNITO method:\n"
        + "\n".join(f"  {m} {p}" for m, p in sorted(still_missing))
    )


def test_population_routes_integrate_with_fi_lambda(ui_template) -> None:
    """Population routes integrate with the FleetIntelligenceFunction, not main_api.

    Mutation: point a route at a different lambda → this test fails.
    """
    fi_fn_ids = {
        k for k, v in _of_type(ui_template, "AWS::Lambda::Function").items()
        if k.startswith("FleetIntelligenceFunction")
    }
    assert fi_fn_ids, "no FleetIntelligenceFunction found"
    path_map = _build_path_map(ui_template)
    pop_resource_ids = {
        rid for rid, path in path_map.items()
        if "/fleet-intelligence/population" in path
    }
    for v in _of_type(ui_template, "AWS::ApiGateway::Method").values():
        props = v["Properties"]
        if props.get("AuthorizationType") != "COGNITO_USER_POOLS":
            continue
        rid_ref = props.get("ResourceId", {})
        if not (isinstance(rid_ref, dict) and rid_ref.get("Ref") in pop_resource_ids):
            continue
        integration = props.get("Integration", {})
        uri = json.dumps(_resolve(integration.get("Uri", "")))
        assert any(fi_id in uri for fi_id in fi_fn_ids), (
            f"Population route {props.get('HttpMethod')} does not integrate with FI lambda; "
            f"uri={uri!r}"
        )


# ---------------------------------------------------------------------------
# PopulationCacheRefreshRule
# ---------------------------------------------------------------------------

def _population_rule(template: dict) -> dict:
    rules = {
        k: v for k, v in _of_type(template, "AWS::Events::Rule").items()
        if k.startswith("PopulationCacheRefreshRule")
    }
    assert len(rules) == 1, (
        f"expected exactly one PopulationCacheRefreshRule, got {sorted(rules)}"
    )
    return next(iter(rules.values()))["Properties"]


def test_population_rule_schedule_expression(ui_template) -> None:
    """cron(52 * * * ? *) — minute 52 of every hour.

    Mutation: change minute → equality fails.
    """
    props = _population_rule(ui_template)
    assert props.get("ScheduleExpression") == "cron(52 * * * ? *)", (
        f"ScheduleExpression={props.get('ScheduleExpression')!r}"
    )


def test_population_rule_input_matches_index_constant(ui_template) -> None:
    """Target input == {{'fleetIntelligenceTask': 'refresh-population-cache'}}.

    Cross-boundary pin: read _REFRESH_POPULATION_TASK from index.py so a rename
    on one side alone fails this test.
    """
    import ast as _ast  # noqa: PLC0415

    src = (_DEPLOYMENT.parent / "services" / "fleet_intelligence" / "index.py").read_text()
    consts = {
        n.targets[0].id: n.value.value
        for n in _ast.parse(src).body
        if isinstance(n, _ast.Assign) and len(n.targets) == 1
        and isinstance(n.targets[0], _ast.Name)
        and isinstance(n.value, _ast.Constant)
    }
    task_value = consts.get("_REFRESH_POPULATION_TASK")
    assert task_value is not None, "_REFRESH_POPULATION_TASK not found in index.py"

    targets = _population_rule(ui_template).get("Targets", [])
    assert targets, "PopulationCacheRefreshRule has no targets"
    for tgt in targets:
        raw_input = tgt.get("Input")
        if raw_input is not None:
            parsed = json.loads(raw_input)
            assert parsed.get("fleetIntelligenceTask") == task_value, (
                f"fleetIntelligenceTask={parsed.get('fleetIntelligenceTask')!r}; "
                f"expected {task_value!r} (index._REFRESH_POPULATION_TASK)"
            )


def test_population_rule_max_retry_attempts_zero(ui_template) -> None:
    """MaximumRetryAttempts=0 — a failed refresh is not retried.

    Mutation: set to 2 (Lambda default) → this test fails.
    """
    targets = _population_rule(ui_template).get("Targets", [])
    assert targets, "PopulationCacheRefreshRule has no targets"
    for tgt in targets:
        retry = tgt.get("RetryPolicy", {}).get("MaximumRetryAttempts")
        assert retry == 0, f"MaximumRetryAttempts={retry!r}; expected 0"


# ---------------------------------------------------------------------------
# Population refresh alarms
# ---------------------------------------------------------------------------

_FAILING_ALARM = f"{_UI_STACK}-fi-population-refresh-failing"
_STALE_ALARM = f"{_UI_STACK}-fi-population-views-stale"
_PERIOD_S = 10800  # 3 hours


def _alarm_by_name(template: dict, name: str) -> dict:
    for v in _of_type(template, "AWS::CloudWatch::Alarm").values():
        if v["Properties"].get("AlarmName") == name:
            return v["Properties"]
    alarms = [
        v["Properties"].get("AlarmName")
        for v in _of_type(template, "AWS::CloudWatch::Alarm").values()
    ]
    assert False, f"Alarm {name!r} not found; present: {sorted(str(a) for a in alarms if a)}"


def _operator_topic_id(template: dict) -> str:
    topics = [
        k for k, v in _of_type(template, "AWS::SNS::Topic").items()
        if v["Properties"].get("TopicName") == _TOPIC_NAME
    ]
    assert len(topics) == 1, f"expected one {_TOPIC_NAME} topic, got {topics}"
    return topics[0]


def test_population_failing_alarm_metric(ui_template) -> None:
    """PopulationRefreshFailed, Sum, 10800 s, namespace CMS/FleetIntelligence, Stage=staging.

    Mutation: change MetricName → equality fails.
    """
    props = _alarm_by_name(ui_template, _FAILING_ALARM)
    assert props["Namespace"] == _NAMESPACE
    assert props["MetricName"] == "PopulationRefreshFailed"
    assert props.get("Statistic") == "Sum"
    assert props["Period"] == _PERIOD_S
    assert props["Dimensions"] == [{"Name": "Stage", "Value": _STAGE}]


def test_population_failing_alarm_evaluation(ui_template) -> None:
    """threshold=2, GreaterThanOrEqualToThreshold, notBreaching.

    Mutation: set threshold=1 → this test fails.
    """
    props = _alarm_by_name(ui_template, _FAILING_ALARM)
    assert props["Threshold"] == 2
    assert props["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert props["TreatMissingData"] == "notBreaching"
    assert props["EvaluationPeriods"] == 1


def test_population_stale_alarm_math_expression(ui_template) -> None:
    """Expression exactly FILL(m, 0), period 10800, threshold=1, LessThanThreshold, breaching.

    Mutation: remove FILL → expression check fails.
    """
    props = _alarm_by_name(ui_template, _STALE_ALARM)
    metrics = props.get("Metrics", [])
    assert metrics, f"{_STALE_ALARM} has no Metrics block (expected MathExpression)"
    exprs = [m for m in metrics if "Expression" in m]
    assert exprs, f"no expression entry in Metrics: {metrics}"
    assert exprs[0]["Expression"] == "FILL(m, 0)", (
        f"expression is {exprs[0]['Expression']!r}; expected 'FILL(m, 0)'"
    )
    src_period = next(
        (m["MetricStat"]["Period"] for m in metrics if "MetricStat" in m), None
    )
    assert src_period == _PERIOD_S, (
        f"stale alarm source metric period={src_period!r}; expected {_PERIOD_S}"
    )
    assert props["Threshold"] == 1
    assert props["ComparisonOperator"] == "LessThanThreshold"
    assert props["TreatMissingData"] == "breaching"


def test_population_stale_alarm_metric_names_match_index(ui_template) -> None:
    """m in FILL(m, 0) is PopulationRefreshSucceeded — cross-pinned to index constants.

    Mutation: use PopulationRefreshFailed instead → equality fails.
    """
    import ast as _ast  # noqa: PLC0415

    src = (_DEPLOYMENT.parent / "services" / "fleet_intelligence" / "index.py").read_text()
    consts = {
        n.targets[0].id: n.value.value
        for n in _ast.parse(src).body
        if isinstance(n, _ast.Assign) and len(n.targets) == 1
        and isinstance(n.targets[0], _ast.Name)
        and isinstance(n.value, _ast.Constant)
    }
    succeeded = consts.get("_METRIC_POPULATION_SUCCEEDED")
    failed = consts.get("_METRIC_POPULATION_FAILED")
    assert succeeded == "PopulationRefreshSucceeded", f"index._METRIC_POPULATION_SUCCEEDED={succeeded!r}"
    assert failed == "PopulationRefreshFailed", f"index._METRIC_POPULATION_FAILED={failed!r}"
    props = _alarm_by_name(ui_template, _STALE_ALARM)
    src_metrics = [m for m in props.get("Metrics", []) if "MetricStat" in m]
    assert src_metrics, "no MetricStat in stale alarm Metrics"
    mn = src_metrics[0]["MetricStat"]["Metric"]["MetricName"]
    assert mn == succeeded, f"stale alarm m={mn!r}; expected {succeeded!r}"


def test_population_alarms_have_alarm_and_ok_actions(ui_template) -> None:
    """Both population alarms notify (and clear via) the security operators topic.

    Mutation: remove the SNS action → AlarmActions != [Ref: topic] fails.
    """
    tid = _operator_topic_id(ui_template)
    for alarm_name in (_FAILING_ALARM, _STALE_ALARM):
        props = _alarm_by_name(ui_template, alarm_name)
        assert props.get("AlarmActions") == [{"Ref": tid}], (
            f"{alarm_name} AlarmActions={props.get('AlarmActions')!r}"
        )
        assert props.get("OKActions") == [{"Ref": tid}], (
            f"{alarm_name} OKActions={props.get('OKActions')!r}"
        )
