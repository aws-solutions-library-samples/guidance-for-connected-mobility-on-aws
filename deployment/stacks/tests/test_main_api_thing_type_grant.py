#!/usr/bin/env python3
"""Guard: main_api's role may create and describe IoT thing types, and only thing types.

Issue ``2026-12-12-main-api-thing-type-grant-missing``. SDV OTA v1a D4 made vehicle
provisioning type each thing by its model: ``iot_device_policy.ensure_thing_type`` calls
``create_thing_type`` and ``describe_thing_type`` before ``create_thing``. The role had
neither action, and every unit test stubs the IoT client, so the first real vehicle
create after a deploy would have failed ``AccessDenied``.

Pinned on the synthesized ``cms-staging-ui`` template:

1. Every thing-type IoT call in main_api's non-test modules has an Allow for its action.
2. Those actions are granted only on ``arn:aws:iot:<region>:<account>:thingtype/*``,
   never on ``*`` (no Allow anywhere on the role grants them more widely).

Run:
    python3 -m pytest deployment/stacks/tests/test_main_api_thing_type_grant.py -v
"""
from __future__ import annotations

import fnmatch
import re

import pytest

import test_main_api_table_grant as base  # same synth and role-statement collection
from test_main_api_table_grant import synth, template  # noqa: F401  (module-scoped fixtures)

_THING_TYPE_ARN = f"arn:aws:iot:{base._REGION}:{base._ACCOUNT}:thingtype/*"
_POLICY_SRC = base._MAIN_API / "iot_device_policy.py"


def _camel(method: str) -> str:
    return "".join(part.capitalize() for part in method.split("_"))


def _thing_type_actions_called() -> set[str]:
    """IAM actions of every ``<receiver>.<x>_thing_type(`` call in main_api's non-test modules."""
    calls = set()
    for path in sorted(base._MAIN_API.glob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        calls |= set(re.findall(r"\.([a-z_]*thing_type[a-z_]*)\(", path.read_text(encoding="utf-8")))
    calls -= {"validate_thing_type_name", "ensure_thing_type"}  # main_api's own helpers, not IoT calls
    return {f"iot:{_camel(c)}" for c in calls}


@pytest.fixture(scope="module")
def statements(synth):
    return synth[1]


def _allows(statements):
    for s in statements:
        if s.get("Effect") != "Allow":
            continue
        actions = set(base._as_list(s.get("Action")))
        resources = [base._resolve(r) for r in base._as_list(s.get("Resource"))]
        yield actions, resources


def test_derivation_is_not_vacuous():
    assert _thing_type_actions_called() >= {"iot:CreateThingType", "iot:DescribeThingType"}


def test_every_thing_type_call_is_granted_on_thing_types(statements):
    granted = set()
    for actions, resources in _allows(statements):
        if _THING_TYPE_ARN in resources:
            granted |= actions
    missing = _thing_type_actions_called() - granted
    assert not missing, f"main_api calls these without a grant on {_THING_TYPE_ARN}: {sorted(missing)}"


def _covers(pattern: str, action: str) -> bool:
    """IAM action matching: case-insensitive, ``*`` and ``?`` as wildcards."""
    return fnmatch.fnmatchcase(action.lower(), pattern.lower())


def test_thing_type_actions_are_not_granted_more_widely(statements):
    wanted = _thing_type_actions_called()
    for s in statements:
        if s.get("Effect") != "Allow":
            continue
        assert "NotAction" not in s and "NotResource" not in s, f"Allow with NotAction/NotResource: {s}"
        actions = base._as_list(s.get("Action"))
        resources = [base._resolve(r) for r in base._as_list(s.get("Resource"))]
        hit = sorted(w for w in wanted if any(_covers(a, w) for a in actions))
        if hit:
            assert resources == [_THING_TYPE_ARN], (
                f"{hit} granted (via {actions}) on {resources}; only {_THING_TYPE_ARN} is allowed")


def test_role_cannot_alter_existing_thing_types(statements):
    """No Allow covers Update/Deprecate/Delete of a thing type (security review cycle 1 S1).

    ``ensure_thing_type`` refuses a deprecated type, so a role able to deprecate a model's type could block every
    new car of that model from being provisioned.
    """
    for s in statements:
        if s.get("Effect") != "Allow":
            continue
        actions = base._as_list(s.get("Action"))
        for forbidden in ("iot:UpdateThingType", "iot:DeprecateThingType", "iot:DeleteThingType"):
            assert not any(_covers(a, forbidden) for a in actions), f"{forbidden} allowed via {actions}"
