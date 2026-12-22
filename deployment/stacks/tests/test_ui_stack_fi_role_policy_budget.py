"""The Fleet Intelligence role's policies fit IAM's size limits (stage C 6.6 security review W2).

IAM caps all inline policies on a role at 10,240 characters together (whitespace excluded) and a
managed policy at 6,144. CDK only spills statements into a managed `OverflowPolicy` once one
inline document passes 10,000, and other stacks attach their own inline policies to this role:
ADP's FleetHealthStack adds `CmsFiThreadReadPolicy` (~313 characters). So a CDK synth can pass
while the deploy fails on the role's total. After stage C's merge the role's CDK policy is about
9,000 characters; this test makes the next grant fail at synth time instead of at deploy time.
Pattern: `test_main_api_table_grant.py::test_policies_fit_iams_size_limits`.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"

_INLINE_LIMIT = 10240
_MANAGED_LIMIT = 6144
# Inline policies other stacks attach to this role (name: whitespace-free size, rounded up).
_EXTERNAL_INLINE = {"CmsFiThreadReadPolicy (ADP platform-foundation fleet_health_stack.py)": 320}
_MARGIN = 300


@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "DRIVER_SELF_GUARD_ENABLED")}
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    try:
        app = App(context={})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _resolve(node):
    """Render intrinsics the way they'll read once deployed (over-estimating anything unknown)."""
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(str(_resolve(p)) for p in parts)
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    if node == {"Ref": "AWS::AccountId"}:
        return _ACCOUNT
    if node == {"Ref": "AWS::Region"}:
        return _REGION
    if isinstance(node, dict) and len(node) == 1 and next(iter(node)).startswith(("Fn::", "Ref")):
        return json.dumps(node)  # an ARN attribute etc.: longer than the real value
    if isinstance(node, dict):
        return {k: _resolve(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(v) for v in node]
    return node


def _size(doc) -> int:
    return len(json.dumps(_resolve(doc), separators=(",", ":")))


def _fi_role_id(template) -> str:
    ids = [lid for lid, r in template["Resources"].items()
           if r["Type"] == "AWS::IAM::Role" and lid.startswith("FleetIntelligenceRole")]
    assert len(ids) == 1, ids
    return ids[0]


def _inline_docs(template, role_id):
    role = template["Resources"][role_id]["Properties"]
    docs = [p["PolicyDocument"] for p in role.get("Policies") or []]
    docs += [r["Properties"]["PolicyDocument"] for r in template["Resources"].values()
             if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_id} in r["Properties"].get("Roles", [])]
    return docs


def _managed_docs(template, role_id):
    role = template["Resources"][role_id]["Properties"]
    attached = {json.dumps(a, sort_keys=True) for a in role.get("ManagedPolicyArns") or []}
    return [r["Properties"]["PolicyDocument"] for lid, r in template["Resources"].items()
            if r["Type"] == "AWS::IAM::ManagedPolicy"
            and ({"Ref": role_id} in r["Properties"].get("Roles", [])
                 or json.dumps({"Ref": lid}, sort_keys=True) in attached)]


def test_the_measure_is_not_vacuous(ui_template) -> None:
    role_id = _fi_role_id(ui_template)
    docs = _inline_docs(ui_template, role_id)
    assert docs, "no inline policy found on the FI role"
    # The stage C grants are in what's measured.
    sids = {s.get("Sid") for d in docs for s in d["Statement"]}
    assert {"DmsWarehouseS3Read", "DmsGlueMetadataRead"} <= sids, sids
    assert sum(_size(d) for d in docs) > 5000


def test_inline_policies_fit_with_the_other_stacks_policies(ui_template) -> None:
    role_id = _fi_role_id(ui_template)
    cdk_inline = sum(_size(d) for d in _inline_docs(ui_template, role_id))
    total = cdk_inline + sum(_EXTERNAL_INLINE.values())
    assert total <= _INLINE_LIMIT - _MARGIN, (
        f"FI role inline policies: CDK {cdk_inline} + other stacks {sum(_EXTERNAL_INLINE.values())} "
        f"= {total} > {_INLINE_LIMIT} - {_MARGIN}. Move statements into a named iam.ManagedPolicy."
    )


def test_managed_policies_fit(ui_template) -> None:
    role_id = _fi_role_id(ui_template)
    for doc in _managed_docs(ui_template, role_id):
        assert _size(doc) <= _MANAGED_LIMIT - _MARGIN, _size(doc)
