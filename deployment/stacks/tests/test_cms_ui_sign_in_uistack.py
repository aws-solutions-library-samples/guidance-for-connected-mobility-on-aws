# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The CMS UI's sign-in button settings in the synthesized ``cms-<stage>-ui`` runtimeConfig.json (prompt 366).

UIStack writes ``signInLabel`` always (default ``cms_ui_sign_in.DEFAULT_SIGN_IN_LABEL``) and ``identityProvider`` only
when set, and refuses a provider CMSUserPoolClient doesn't permit. The document is captured from
``Source.json_data("runtimeConfig.json", ...)``. Reuses ``test_ui_stack_resource_budget``'s context and boto3 fake.

Run (from ``deployment/``)::

    AWS_MAX_ATTEMPTS=1 ../.venv/bin/python -m pytest stacks/tests/test_cms_ui_sign_in_uistack.py -v
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

import test_ui_stack_resource_budget as budget  # noqa: E402

_FEDERATE_ENV = ("CLIENT_EXTRA_IDPS", "FEDERATE_CLIENT_ID", "FEDERATE_OIDC_SECRET_ID",
                 "FEDERATE_OIDC_SECRET_VERSION_ID", "FEDERATE_ISSUER")


def _runtime_config(env_overrides: dict | None = None, **kwargs) -> dict:
    """Build UIStack with *kwargs* and return the runtimeConfig.json document it hands to Source.json_data."""
    if not (budget._REPO / "modules/cms_ui/source/frontend/build").is_dir():
        pytest.skip("UI synth needs modules/cms_ui/source/frontend/build (yarn build)")
    from aws_cdk import App, Environment
    from aws_cdk import aws_s3_deployment as s3deploy
    from stacks.ui_stack import UIStack

    captured: dict = {}
    real = s3deploy.Source.json_data

    def _capture(name, data, *a, **kw):
        if name == "runtimeConfig.json":
            captured["doc"] = data
        return real(name, data, *a, **kw)

    saved = {k: os.environ.get(k) for k in (*budget._ENV, *_FEDERATE_ENV)}
    env = dict(budget._ENV if env_overrides is None else env_overrides)
    for key in _FEDERATE_ENV:
        if key not in env:
            os.environ.pop(key, None)
    os.environ.update(env)
    try:
        with mock.patch("boto3.client", budget._fake_boto3_client), \
                mock.patch.object(s3deploy.Source, "json_data", side_effect=_capture):
            app = App(context=dict(budget._CONTEXT))
            UIStack(app, budget._UI_STACK, env=Environment(account=budget._ACCOUNT, region=budget._REGION),
                    **kwargs)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return captured["doc"]


def test_default_label_names_no_provider_and_no_provider_key():
    from stacks import cms_ui_sign_in
    doc = _runtime_config()
    assert doc["signInLabel"] == cms_ui_sign_in.DEFAULT_SIGN_IN_LABEL
    assert "identityProvider" not in doc


def test_set_label_and_permitted_provider_are_written():
    doc = _runtime_config(ui_sign_in_label="Sign in with Example SSO", ui_identity_provider="AmazonFederate")
    assert doc["signInLabel"] == "Sign in with Example SSO"
    assert doc["identityProvider"] == "AmazonFederate"


def test_a_provider_the_client_does_not_permit_fails_synth():
    with pytest.raises(ValueError, match="CMS_UI_IDENTITY_PROVIDER='NotOnThePool'"):
        _runtime_config(ui_identity_provider="NotOnThePool")


def test_a_provider_on_a_stage_with_no_federated_provider_fails_synth():
    # Review p366 c1 W3: unlike the portal's check, no skip when the synth knows no federated provider; the value would
    # ship in runtimeConfig.json and the Hosted UI would refuse it.
    no_federate = {k: v for k, v in budget._ENV.items() if k not in _FEDERATE_ENV}
    no_federate["CLIENT_EXTRA_IDPS"] = "cognito-only"
    with pytest.raises(ValueError, match="CMS_UI_IDENTITY_PROVIDER='AmazonFederate'"):
        _runtime_config(env_overrides=no_federate, ui_identity_provider="AmazonFederate")


def test_a_malformed_label_fails_synth():
    with pytest.raises(ValueError, match="CMS_UI_SIGN_IN_LABEL"):
        _runtime_config(ui_sign_in_label="<script>")


def test_app_passes_both_settings_to_uistack():
    src = (_DEPLOYMENT / "app.py").read_text()
    assert "ui_sign_in_label=_ui_sign_in_label," in src
    assert "ui_identity_provider=_ui_identity_provider," in src
    assert "stage_file=_stage_env_values_cs(DEPLOYMENT_STAGE, cms_ui_sign_in.ENV_KEYS)" in src
