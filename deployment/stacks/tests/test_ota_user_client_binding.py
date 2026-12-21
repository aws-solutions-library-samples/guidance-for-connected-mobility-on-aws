# SPDX-License-Identifier: Apache-2.0
"""OTA API env ``OTA_USER_CLIENT_ID`` (security g7a c3 S1, prompt 255 item 1): the CS portal app client id, taken from
the UI stack's export, never a literal in code; an explicit ``user_client_id`` overrides it.

Mutation this file catches (prompt 255):
  M6  drop the env key, or hardcode a literal client id -> test_api_env_imports_the_ui_client_id

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_user_client_binding.py -v
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ota_stack as ota  # noqa: E402

_ACCOUNT = "123456789012"  # AWS documentation placeholder


def _api_env(**kwargs) -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    stack = ota.OtaStack(App(), ota.stack_name("staging"), stage="staging",
                         env=Environment(account=_ACCOUNT, region="us-west-2"), **kwargs)
    tpl = Template.from_stack(stack).to_json()
    (fn,) = [v for v in tpl["Resources"].values() if v["Type"] == "AWS::Lambda::Function"
             and v["Properties"].get("FunctionName") == ota.api_function_name("staging")]
    return fn["Properties"]["Environment"]["Variables"]


@pytest.fixture(scope="module")
def default_env() -> dict:
    return _api_env()


def test_api_env_imports_the_ui_client_id(default_env):
    assert default_env["OTA_USER_CLIENT_ID"] == {"Fn::ImportValue": ota.user_pool_client_id_export("staging")}


def test_export_name_matches_the_ui_stack_output():
    """OTA imports the export naming the CS portal's client (``ui_stack.cs_portal_client_id_export``, construct id
    ``cms-<stage>-ui``), the one ``make deploy-connected-services`` also reads (spec
    2026-12-14-cs-portal-federate-client), not CMSUserPoolClient's ``-user-pool-client-id``."""
    from stacks import ui_stack

    assert ota.user_pool_client_id_export("staging") == "cms-staging-ui-cs-portal-client-id"
    assert ota.user_pool_client_id_export("staging") == ui_stack.cs_portal_client_id_export("cms-staging-ui")
    src = (_DEPLOYMENT / "stacks" / "ui_stack.py").read_text()
    assert re.search(r'"CsPortalClientId",\s*value=\(self\.cs_portal_client or self\.user_pool_client\)'
                     r'\.user_pool_client_id,\s*export_name=cs_portal_client_id_export\(construct_id\)', src)
    src_mk = (_DEPLOYMENT / "Makefile").read_text()
    assert "resolve_cs_portal_client.py" in src_mk


def test_explicit_client_id_overrides_the_import():
    assert _api_env(user_client_id="explicitclient0001")["OTA_USER_CLIENT_ID"] == "explicitclient0001"


def test_runner_client_id_is_not_the_user_client_id(default_env):
    assert default_env["OTA_USER_CLIENT_ID"] != default_env["OTA_RUNNER_CLIENT_ID"]
