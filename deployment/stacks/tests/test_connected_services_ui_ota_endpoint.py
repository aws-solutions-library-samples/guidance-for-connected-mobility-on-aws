# SPDX-License-Identifier: Apache-2.0
"""runtime-config.js carries ``otaApiEndpoint`` for the Software screens (SDV OTA v1a T7.2-T7.5).

* the context value reaches the deployed runtime-config.js verbatim; absent means ``""`` (screens say "not
  configured");
* a value that is not https://, or could end the JS string it is written into, is refused at synth.

Run (from ``deployment/``)::

    AWS_MAX_ATTEMPTS=1 .venv/bin/python -m pytest stacks/tests/test_connected_services_ui_ota_endpoint.py -v
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
if str(_DEPLOYMENT) not in sys.path:
    sys.path.insert(0, str(_DEPLOYMENT))

_STAGE = "staging"
_CONTEXT = {
    "connectedServicesUiCognitoUserPoolId": "us-west-2_EXAMPL",
    "connectedServicesUiCognitoClientId": "testclientid00000001",
    "connectedServicesUiCognitoDomain": "placeholder.example.invalid",
    "connectedServicesUiApiEndpoint": "https://api.example.invalid",
    "connectedServicesUiCallbackOrigin": "https://example.invalid",
}
_OTA = "https://ota.example.invalid/staging/api/v1/ota"


def _runtime_config(tmp_path: Path, ota_admin_group=None, **extra) -> str:
    from aws_cdk import App, Environment
    from stacks.connected_services_ui_stack import ConnectedServicesUiStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={**_CONTEXT, **extra}, outdir=str(tmp_path))
    ConnectedServicesUiStack(app, f"cms-{_STAGE}-connected-services-ui", stage=_STAGE,
                             ota_admin_group=ota_admin_group,
                             env=Environment(account="123456789012", region="us-west-2"))
    app.synth()
    found = [p for p in tmp_path.rglob("runtime-config.js")]
    assert len(found) == 1, found
    return found[0].read_text()


def test_endpoint_reaches_runtime_config(tmp_path):
    js = _runtime_config(tmp_path, connectedServicesUiOtaApiEndpoint=_OTA)
    assert f'"otaApiEndpoint": "{_OTA}",' in js


def test_absent_endpoint_is_empty(tmp_path):
    js = _runtime_config(tmp_path)
    assert '"otaApiEndpoint": "",' in js


@pytest.mark.parametrize("bad", ["http://ota.example.invalid", 'https://x.example.invalid";alert(1);"',
                                 "https://x.example.invalid'", "https://x.example.invalid\\", "https://x <y>",
                                 "ota.example.invalid"])
def test_bad_endpoint_refused(tmp_path, bad):
    with pytest.raises(Exception, match="connectedServicesUiOtaApiEndpoint"):
        _runtime_config(tmp_path, connectedServicesUiOtaApiEndpoint=bad)


# ── Security g7a c1 W1 / review g7a c3 W1: the OTA admin group the Software screens show admin actions for ──


def test_admin_group_reaches_runtime_config(tmp_path):
    js = _runtime_config(tmp_path, ota_admin_group="ota-admin")
    assert '"otaAdminGroup": "ota-admin",' in js


def test_absent_admin_group_is_platform_admin(tmp_path):
    js = _runtime_config(tmp_path)
    assert '"otaAdminGroup": "platform-admin",' in js


@pytest.mark.parametrize("bad", ['ota-admin";alert(1);"', "ota admin", "a,b", "x\\", "sw-release-manager",
                                 "ota-campaign-operator"])
def test_bad_admin_group_refused(tmp_path, bad):
    with pytest.raises(ValueError, match="otaAdminGroup"):
        _runtime_config(tmp_path, ota_admin_group=bad)


def test_context_key_no_longer_read(tmp_path):
    """One source only: the old portal-specific context key can't make the portal diverge from the OTA API."""
    js = _runtime_config(tmp_path, connectedServicesUiOtaAdminGroup="something-else")
    assert '"otaAdminGroup": "platform-admin",' in js


def test_app_passes_the_one_resolved_group_to_both_stacks():
    src = (_DEPLOYMENT / "app.py").read_text()
    resolved = src.index("_ota_admin_group = ota_stack_mod.resolve_admin_group(")
    cs = src.index("connected_services_ui_stack = ConnectedServicesUiStack(")
    assert resolved < cs
    assert src.count("\n        ota_admin_group=_ota_admin_group,\n") == 1   # ConnectedServicesUiStack(...)
    assert src.count("\n    admin_group=_ota_admin_group,\n") == 1           # OtaStack(...)
