"""Test setup for services/command_center.

Puts the module folder and its ``_shared`` copies on ``sys.path`` so tests import the
modules flat, exactly as the Lambda does (asset root = ``services/command_center``).
Also blocks real AWS: any boto3 client or resource call made without a fake fails.
"""
from __future__ import annotations

import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.dirname(_HERE)
_REPO = os.path.abspath(os.path.join(_PKG, "..", ".."))
for p in (os.path.join(_PKG, "_shared"), _PKG, _HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

THRESHOLDS_PATH = os.path.join(_REPO, "deployment", "config", "command_center_thresholds.json")


@pytest.fixture(autouse=True)
def _no_real_aws(monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    yield


@pytest.fixture
def thresholds_doc():
    import json
    with open(THRESHOLDS_PATH, encoding="utf-8") as fh:
        return json.load(fh)


# CS portal client pin (prompt 302): the maker grants need an ID token whose ``aud`` is the CS portal client
# (env ``CS_PORTAL_CLIENT_ID``). Test events carry ``CS_TOKEN`` by default; the pin's own tests override it.
CS_TEST_CLIENT = "cs-portal-test-client"
CS_TOKEN = {"aud": CS_TEST_CLIENT, "token_use": "id"}


@pytest.fixture(autouse=True)
def _cs_portal_client_env(monkeypatch):
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", CS_TEST_CLIENT)
