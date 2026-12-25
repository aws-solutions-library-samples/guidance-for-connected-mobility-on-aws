# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OtaStack's own event bus for ``ReleaseCandidatePublished`` (spec 2026-12-15-ota-rc-published-event).

Only the OTA API role may put events on it (SDV security p309 c1, 13c: a forged event starts a bench run).

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_rc_event_bus.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ota_stack as ota  # noqa: E402
from test_ota_stack_resources import _of_type, _synth  # noqa: E402


@pytest.fixture(scope="module")
def tpl() -> dict:
    return _synth()


def _one(tpl: dict, rtype: str) -> tuple[str, dict]:
    found = _of_type(tpl, rtype)
    assert len(found) == 1, f"expected one {rtype}, found {sorted(found)}"
    return next(iter(found.items()))


def _api_role_id(tpl: dict) -> str:
    return next(k for k, v in _of_type(tpl, "AWS::IAM::Role").items()
                if v["Properties"].get("RoleName") == ota.api_role_name("staging", "us-west-2"))


@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
def test_bus_name(stage):
    assert ota.ota_event_bus_name(stage) == f"cms-{stage}-ota-events"


def test_bus_is_named(tpl):
    _, bus = _one(tpl, "AWS::Events::EventBus")
    assert bus["Properties"]["Name"] == "cms-staging-ota-events"


def test_policy_denies_put_events_to_everyone_but_the_api_role(tpl):
    bus_id, _ = _one(tpl, "AWS::Events::EventBus")
    _, pol = _one(tpl, "AWS::Events::EventBusPolicy")
    props = pol["Properties"]
    assert props["EventBusName"] == {"Ref": bus_id}
    st = props["Statement"]
    assert st["Effect"] == "Deny"
    assert st["Principal"] in ({"AWS": "*"}, "*")
    assert st["Action"] in ("events:PutEvents", ["events:PutEvents"])
    assert st["Resource"] == {"Fn::GetAtt": [bus_id, "Arn"]}
    assert st["Condition"] == {"ArnNotEquals": {"aws:PrincipalArn": {"Fn::GetAtt": [_api_role_id(tpl), "Arn"]}}}


def test_bus_has_no_other_policy_statement(tpl):
    """An Allow for another principal or account next to the Deny would be dead (Deny wins) but misleading; a
    second Deny that names another role would open nothing. Keep exactly one statement."""
    assert len(_of_type(tpl, "AWS::Events::EventBusPolicy")) == 1
    _, bus = _one(tpl, "AWS::Events::EventBus")
    assert "Policy" not in bus["Properties"]


def _put_events_statements(tpl: dict) -> list[tuple[str, dict]]:
    out = []
    for pid, pol in _of_type(tpl, "AWS::IAM::Policy").items():
        for st in pol["Properties"]["PolicyDocument"]["Statement"]:
            actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            if any(a in ("events:PutEvents", "events:*", "*") for a in actions):
                out.append((json.dumps(pol["Properties"]["Roles"]), st))
    return out


def test_only_the_api_role_may_put_and_only_on_this_bus(tpl):
    bus_id, _ = _one(tpl, "AWS::Events::EventBus")
    hits = _put_events_statements(tpl)
    assert len(hits) == 1, hits
    roles, st = hits[0]
    assert _api_role_id(tpl) in roles
    assert st["Effect"] == "Allow"
    assert st["Action"] == "events:PutEvents"
    assert st["Resource"] == {"Fn::GetAtt": [bus_id, "Arn"]}


def test_api_function_names_the_bus(tpl):
    bus_id, _ = _one(tpl, "AWS::Events::EventBus")
    fn = next(v for v in _of_type(tpl, "AWS::Lambda::Function").values()
              if v["Properties"].get("FunctionName") == ota.api_function_name("staging"))
    assert fn["Properties"]["Environment"]["Variables"]["OTA_EVENT_BUS_NAME"] == {"Ref": bus_id}


def test_no_rule_on_the_bus_in_cms(tpl):
    """The consumer (the SDV SiL runner's rule) lives in the SDV stack; CMS only produces."""
    bus_id, _ = _one(tpl, "AWS::Events::EventBus")
    for rule in _of_type(tpl, "AWS::Events::Rule").values():
        assert rule["Properties"].get("EventBusName") != {"Ref": bus_id}
