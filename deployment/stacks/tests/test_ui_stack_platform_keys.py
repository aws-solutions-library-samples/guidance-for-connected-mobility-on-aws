# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The UI stack's platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1, G3 T1).

  * the ui-analytics mirror (``analytics/*``) exists only when the UI stack is outside us-east-1;
  * ``auth/clients/cs-portal`` is the client the ``CsPortalClientId`` output exports, never the override;
  * ``auth/domain`` is ``none`` without ``COGNITO_DOMAIN_PREFIX`` and the Hosted UI domain with it.

Key completeness against the contract is in ``tests/test_platform_contract.py``.

Run (from ``deployment/``)::

    .venv/bin/python -m pytest stacks/tests/test_ui_stack_platform_keys.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT / "tests")):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "test"
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_OVERRIDE = "1override0000example0000ab"
_ROOT = f"/platform/{_STAGE}/"


def _synth(region: str, *, extra_env: dict | None = None, context: dict | None = None) -> dict:
    from aws_cdk import App, Environment

    from stacks.ui_stack import UIStack

    env = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true", "COGNITO_DOMAIN_PREFIX": "",
           **(extra_env or {})}
    with mock.patch.dict(os.environ, env):
        app = App(context=context or {})
        stack = UIStack(app, f"cms-{_STAGE}-ui", env=Environment(account=_ACCOUNT, region=region),
                        cs_portal_client_override=_OVERRIDE)
        from platform_writers.ui_writers import resolved_ui_template  # noqa: PLC0415

        return resolved_ui_template(stack)


def _params(template: dict) -> dict:
    """``{parameter name: Value}`` for the ``/platform/<stage>/`` SSM parameters."""
    out = {}
    for resource in template["Resources"].values():
        if resource["Type"] == "AWS::SSM::Parameter":
            name = resource["Properties"].get("Name")
            if isinstance(name, str) and name.startswith(_ROOT):
                out[name[len(_ROOT):]] = resource["Properties"]["Value"]
    return out


@pytest.fixture(scope="module")
def west() -> dict:
    return _synth("us-west-2")


@pytest.fixture(scope="module")
def east() -> dict:
    return _synth("us-east-1")


def test_mirror_written_outside_us_east_1(west):
    params = _params(west)
    assert params.get("analytics/workgroup") == f"cms-{_STAGE}-analytics"
    assert params.get("analytics/results-bucket") == f"cms-{_STAGE}-athena-results-{_ACCOUNT}-us-east-1"


def test_no_mirror_in_us_east_1(east):
    params = _params(east)
    assert "auth/user-pool-id" in params, "the UI stack's own keys must still be written"
    assert not [k for k in params if k.startswith("analytics/")], params


def test_cs_portal_key_is_the_exported_client_not_the_override(west):
    params = _params(west)
    exported = west["Outputs"]["CsPortalClientId"]["Value"]
    assert params["auth/clients/cs-portal"] == exported
    assert _OVERRIDE not in json.dumps(params["auth/clients/cs-portal"])


def test_cs_portal_key_is_the_portal_client_when_one_is_built():
    """With the portal origin and the Federate provider the portal has its own client; the key names it."""
    import test_ui_stack_resource_budget as budget  # noqa: PLC0415

    with mock.patch("boto3.client", budget._fake_boto3_client):
        template = _synth("us-west-2", extra_env={**budget._ENV, "DEPLOYMENT_STAGE": _STAGE},
                          context=dict(budget._CONTEXT))
    params = _params(template)
    exported = template["Outputs"]["CsPortalClientId"]["Value"]
    fleet_console = params["auth/clients/fleet-console"]
    assert params["auth/clients/cs-portal"] == exported
    assert params["auth/clients/cs-portal"] != fleet_console, "expected the portal's own client in this setup"
    assert _OVERRIDE not in json.dumps(params["auth/clients/cs-portal"])
    prefix = budget._ENV["COGNITO_DOMAIN_PREFIX"]
    assert params["auth/domain"] == f"{prefix}.auth.us-west-2.amazoncognito.com"


def test_domain_is_none_without_prefix(west):
    assert _params(west)["auth/domain"] == "none"


def test_groups_are_the_group_refs(west):
    params = _params(west)
    groups = {v["Properties"]["GroupName"]: k for k, v in west["Resources"].items()
              if v["Type"] == "AWS::Cognito::UserPoolGroup"}
    keyed = {k[len("groups/"):]: v for k, v in params.items() if k.startswith("groups/")}
    assert len(keyed) == 20
    for name, value in keyed.items():
        assert value == {"Ref": groups[name]}, name
