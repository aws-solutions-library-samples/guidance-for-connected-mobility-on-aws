# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""main_api may put only the vehicle-attributes-changed event, on the default bus (spec
2026-12-17-platform-core-modules, Design § 10 "Change events").

The fleet routes put one event after a fleet write. The role's grant is exactly one ``events:PutEvents`` statement
on the default bus with ``StringEquals`` on ``events:source`` and ``events:detail-type`` equal to the contract's
``vehicleAttributes.changeEvent``; nothing else on the role grants ``events:PutEvents`` or ``events:*``.

Synthetic identifiers only: the AWS-documentation account placeholder.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_main_api_attribute_event_grant.py -v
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

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)", allow_module_level=True)


def _synth() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App()
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _as_list(v):
    return v if isinstance(v, list) else [v]


@pytest.fixture(scope="module")
def statements():
    template = _synth()
    fns = [r["Properties"] for r in template["Resources"].values()
           if r.get("Type") == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "index.handler"
           and "FLEET_ENROLLMENT_TABLE_NAME" in ((r["Properties"].get("Environment") or {}).get("Variables") or {})]
    assert len(fns) == 1, f"expected one main_api Lambda, found {len(fns)}"
    role_id = fns[0]["Role"]["Fn::GetAtt"][0]
    role = template["Resources"][role_id]["Properties"]
    out = []
    for p in role.get("Policies") or []:
        out += p["PolicyDocument"]["Statement"]
    managed_refs = {m["Ref"] for m in role.get("ManagedPolicyArns") or [] if isinstance(m, dict) and "Ref" in m}
    for rid, r in template["Resources"].items():
        props = r.get("Properties", {})
        if r.get("Type") == "AWS::IAM::Policy" and {"Ref": role_id} in props.get("Roles", []):
            out += props["PolicyDocument"]["Statement"]
        if r.get("Type") == "AWS::IAM::ManagedPolicy" and (
                rid in managed_refs or {"Ref": role_id} in props.get("Roles", [])):
            out += props["PolicyDocument"]["Statement"]
    return out


def _contract_event() -> dict:
    from stacks._platform_keys import load_contract  # noqa: PLC0415
    return load_contract()["vehicleAttributes"]["changeEvent"]


def test_main_api_puts_only_the_change_event_on_the_default_bus(statements):
    events = [s for s in statements
              if any(a == "events:PutEvents" or a in ("events:*", "*") for a in _as_list(s.get("Action", [])))]
    assert len(events) == 1, events
    stmt = events[0]
    assert stmt.get("Sid") == "PutVehicleAttributesChangedEvent"
    assert stmt["Effect"] == "Allow" and "NotAction" not in stmt and "NotResource" not in stmt
    assert _as_list(stmt["Action"]) == ["events:PutEvents"]
    assert _as_list(stmt["Resource"]) == [f"arn:aws:events:{_REGION}:{_ACCOUNT}:event-bus/default"]
    change_event = _contract_event()
    assert stmt["Condition"] == {"StringEquals": {"events:source": change_event["source"],
                                                  "events:detail-type": change_event["detailType"]}}


def test_no_other_events_action_on_the_role(statements):
    for s in statements:
        for action in _as_list(s.get("Action", [])):
            assert not (action.startswith("events:") and action != "events:PutEvents"), s
