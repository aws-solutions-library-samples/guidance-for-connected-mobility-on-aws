# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the FI Action Queue wiring on cms-{stage}-ui.

AVX spec `2026-10-02-fi-action-queue-stage-a`, Group 5. Asserted on the
synthesized template, never on source text:

1. `AVX_API_ENDPOINT` lands on the main_api Lambda from `-c avxApiEndpoint=`, and is
   empty (not a synth failure) when no context or env supplies it.
2. main_api's role can read AVX's four tables and the two by_fleet indexes the
   queue queries: the `MainApiAvxTablesRead` statement (managed `MainApiTablePolicy`) grants
   `dynamodb:Query`/`GetItem` on them by name (it granted `table/*` until
   issue 2026-10-05-main-api-table-grant). This test says which grant the queue
   would lose.
3. No CDK-managed API Gateway resource is named `actions` or `approval-rules`.
   The routes reach main_api through the root `/{proxy+}`, as the vehicle findings
   route does; a resource under `/api/v1/fleet-intelligence/` with those names,
   integrated with the Fleet Intelligence Lambda, would silently take them over.

Synthetic identifiers only: the AWS-documentation account placeholder.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_action_queue.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _dir in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_ENDPOINT = "https://abcdefghij.execute-api.us-west-2.amazonaws.com/staging/"

# Synth needs the frontend build asset, as test_standing_claims_pool.py does.
if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)", allow_module_level=True)


def _synth(context: dict | None = None, env_overrides: dict | None = None) -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true", "AVX_API_ENDPOINT": None}
    overrides.update(env_overrides or {})
    saved = {k: os.environ.get(k) for k in overrides}
    for key, value in overrides.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        app = App(context=context or {})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _main_api(template: dict) -> dict:
    found = [r["Properties"] for r in template["Resources"].values()
             if r.get("Type") == "AWS::Lambda::Function"
             and r["Properties"].get("Handler") == "index.handler"
             and "FLEET_ENROLLMENT_TABLE_NAME" in ((r["Properties"].get("Environment") or {}).get("Variables") or {})]
    assert len(found) == 1, f"expected one main_api Lambda, found {len(found)}"
    return found[0]


@pytest.fixture(scope="module")
def configured() -> dict:
    return _synth(context={"avxApiEndpoint": _ENDPOINT})


def test_endpoint_reaches_main_api_from_context(configured):
    assert _main_api(configured)["Environment"]["Variables"]["AVX_API_ENDPOINT"] == _ENDPOINT


def test_endpoint_absent_synthesizes_empty():
    assert _main_api(_synth())["Environment"]["Variables"]["AVX_API_ENDPOINT"] == ""


def _statements(template: dict) -> list[dict]:
    out = []
    for r in template["Resources"].values():
        props = r.get("Properties", {})
        if r.get("Type") == "AWS::IAM::Role":
            for p in props.get("Policies") or []:
                out.extend(p["PolicyDocument"]["Statement"])
        elif r.get("Type") == "AWS::IAM::Policy":
            out.extend(props["PolicyDocument"]["Statement"])
    return out


def _resolve(node):
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if isinstance(node, dict) and node == {"Ref": "AWS::Partition"}:
        return "aws"
    return json.dumps(node)


def test_main_api_role_reads_avx_tables_and_indexes(configured):
    role_ref = _main_api(configured)["Role"]
    role_id = role_ref["Fn::GetAtt"][0]
    role = configured["Resources"][role_id]
    statements = [s for p in role["Properties"].get("Policies") or [] for s in p["PolicyDocument"]["Statement"]]
    # The table grant is a customer-managed policy on the role (MainApiTablePolicy).
    for ref in role["Properties"].get("ManagedPolicyArns") or []:
        if isinstance(ref, dict) and "Ref" in ref:
            statements += configured["Resources"][ref["Ref"]]["Properties"]["PolicyDocument"]["Statement"]
    base = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/vsa-{_STAGE}-avx"
    wanted = {f"{base}-findings", f"{base}-actions", f"{base}-agent-runs", f"{base}-approval-rules",
              f"{base}-findings/index/by_fleet", f"{base}-actions/index/by_fleet"}
    covering = [s for s in statements if s.get("Effect") == "Allow"
                and {"dynamodb:Query", "dynamodb:GetItem"} <= set(s["Action"] if isinstance(s["Action"], list) else [s["Action"]])
                and wanted <= {_resolve(r) for r in (s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]])}]
    assert covering, (
        "main_api's role no longer grants Query/GetItem on every table and index the FI Action "
        "Queue reads: vsa-{stage}-avx-findings/actions (by_fleet GSIs), -agent-runs and "
        "-approval-rules"
    )


def test_no_cdk_resource_shadows_the_queue_routes(configured):
    parts = {r["Properties"].get("PathPart") for r in configured["Resources"].values()
             if r.get("Type") == "AWS::ApiGateway::Resource"}
    assert "fleet-intelligence" in parts, "premise: the FI resource subtree exists"
    assert "actions" not in parts and "approval-rules" not in parts, (
        "a CDK-managed resource named actions/approval-rules would take the FI Action Queue "
        "routes away from main_api's root /{proxy+}"
    )
