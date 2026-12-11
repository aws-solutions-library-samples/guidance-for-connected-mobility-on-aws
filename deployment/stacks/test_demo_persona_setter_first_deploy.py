# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""DemoPersonaPasswordSetter (inline Lambda in ui_stack.py) on a first deploy.

Before 2026-12-10 the handler FAILED when the operator-created
`cms-<stage>-demo-persona-passwords` secret or the persona users did not exist,
which rolled back cms-<stage>-ui on every fresh deploy (G15 rehearsal finding 8,
issues/2026-12-10-clean-deploy-sources-primary-stage-env/). These tests run the
handler source extracted from ui_stack.py against fakes: it must skip (SUCCESS,
no Cognito call) when the secret was absent at synth or the user is not seeded,
and must still FAIL on any other error once the secret exists.
"""

import pathlib
import re
import sys
import types

import pytest

UI_STACK = pathlib.Path(__file__).resolve().parent / "ui_stack.py"


def _handler_source():
    text = UI_STACK.read_text()
    start = text.index('"DemoPersonaPasswordSetterFn"')
    m = re.search(r'Code\.from_inline\(\s*"""(.*?)"""', text[start:], re.S)
    return m.group(1)


class _ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def _run(monkeypatch, version_id, secret=None, cognito_error=None, secret_error=None):
    sent, calls = [], []
    cfn = types.SimpleNamespace(SUCCESS="SUCCESS", FAILED="FAILED",
                                send=lambda e, c, status, data, reason=None: sent.append((status, reason)))

    class SM:
        def get_secret_value(self, SecretId):
            calls.append("get_secret_value")
            if secret_error:
                raise _ClientError(secret_error)
            return {"SecretString": secret or '{"agent1@cms-fleet.io": "x"}'}

    class Cognito:
        def admin_set_user_password(self, **kw):
            calls.append("admin_set_user_password")
            if cognito_error:
                raise _ClientError(cognito_error)

    boto3 = types.SimpleNamespace(client=lambda name: SM() if name == "secretsmanager" else Cognito())
    monkeypatch.setitem(sys.modules, "cfnresponse", cfn)
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    ns = {}
    exec(_handler_source(), ns)
    ns["handler"]({"RequestType": "Create", "ResourceProperties": {
        "SecretArn": "arn:x", "UserPoolId": "p", "Username": "agent1@cms-fleet.io",
        "SecretVersionId": version_id}}, None)
    return sent, calls


def test_secret_absent_at_synth_skips_without_touching_cognito(monkeypatch):
    sent, calls = _run(monkeypatch, version_id="")
    assert sent == [("SUCCESS", None)]
    assert calls == []


def test_user_not_seeded_yet_skips(monkeypatch):
    sent, calls = _run(monkeypatch, version_id="v1", cognito_error="UserNotFoundException")
    assert sent[0][0] == "SUCCESS"


def test_secret_present_sets_the_password(monkeypatch):
    sent, calls = _run(monkeypatch, version_id="v1")
    assert sent[0][0] == "SUCCESS"
    assert "admin_set_user_password" in calls


@pytest.mark.parametrize("kw", [{"secret_error": "ResourceNotFoundException"},
                                {"cognito_error": "InvalidPasswordException"}])
def test_other_errors_still_fail_once_the_secret_exists(monkeypatch, kw):
    sent, _ = _run(monkeypatch, version_id="v1", **kw)
    assert sent[0][0] == "FAILED"
    assert "details redacted" in sent[0][1]
