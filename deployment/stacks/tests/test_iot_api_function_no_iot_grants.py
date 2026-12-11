#!/usr/bin/env python3
"""Guard: the IoT API function's role holds no IoT action.

issues/2026-10-05-iot-api-function-iot-grants. ``IoTAPIFunction`` held ten IoT actions on
``*`` (``AttachPrincipalPolicy``, ``CreateKeysAndCertificate``, ``UpdateCertificate``,
``DeleteCertificate``, ``DeleteThing``, ...), so it could attach any policy to any
certificate. Its configured handler, ``index.lambda_handler``, calls none of them: it reads
the six IoT DynamoDB tables only.

Pinned:
  * the function's handler is ``index.lambda_handler`` (the premise of the next two);
  * no statement reaching its role grants an ``iot:`` action (or ``*``);
  * ``index.py`` creates no IoT client, so adding an IoT call fails here, next to the
    reason, rather than at runtime with AccessDenied;
  * the role still has its DynamoDB grants (the fixture finds the right role).

Synthesises in a child interpreter started in ``deployment/``, as
``test_iot_stack_no_device_policy.py`` does.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
_INDEX = _DEPLOYMENT.parent / "modules" / "cms_ui" / "source" / "handlers" / "iot_api" / "index.py"

import aws_cdk  # noqa: E402,F401  (fail, don't skip: a skip would pass vacuously)

_STACK_ID = "cms-test-iot"
_SYNTH = (
    "import json, sys\n"
    "from aws_cdk import App, assertions\n"
    "from stacks.iot_stack import IoTStack\n"
    f"stack = IoTStack(App(), {_STACK_ID!r})\n"
    "json.dump(assertions.Template.from_stack(stack).to_json(), sys.stdout)\n"
)


@pytest.fixture(scope="module")
def template() -> dict:
    proc = subprocess.run([sys.executable, "-c", _SYNTH], cwd=_DEPLOYMENT,
                          capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, f"IoT stack synth failed:\n{proc.stderr[-2000:]}"
    return json.loads(proc.stdout[proc.stdout.index("{"):])


def _api_function(template):
    fns = [(lid, r) for lid, r in template["Resources"].items()
           if r["Type"] == "AWS::Lambda::Function" and lid.startswith("IoTAPIFunction")]
    assert len(fns) == 1, [lid for lid, _ in fns]
    return fns[0][1]


def _role_statements(template, role_ref):
    assert "Fn::GetAtt" in role_ref, role_ref
    role_id = role_ref["Fn::GetAtt"][0]
    out = []
    for pol in template["Resources"][role_id].get("Properties", {}).get("Policies", []) or []:
        out.extend(pol["PolicyDocument"]["Statement"])
    for res in template["Resources"].values():
        if res["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy") and \
                {"Ref": role_id} in res["Properties"].get("Roles", []):
            out.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return out


def _actions(statements):
    acts = []
    for st in statements:
        a = st.get("Action", [])
        acts.extend(a if isinstance(a, list) else [a])
    return acts


def test_handler_is_index(template):
    assert _api_function(template)["Properties"]["Handler"] == "index.lambda_handler"


def test_role_has_no_iot_action(template):
    acts = _actions(_role_statements(template, _api_function(template)["Properties"]["Role"]))
    iot = [a for a in acts if a == "*" or str(a).lower().startswith("iot:")]
    assert iot == [], f"IoTAPIFunction's role grants IoT actions its handler never calls: {iot}"


def test_role_keeps_its_dynamodb_grants(template):
    acts = _actions(_role_statements(template, _api_function(template)["Properties"]["Role"]))
    assert any(str(a).startswith("dynamodb:") for a in acts), acts


def test_handler_source_creates_no_iot_client():
    src = _INDEX.read_text(encoding="utf-8")
    # Positional or keyword service name, any quote (review cycle 2, S6).
    assert re.search(r"client\(\s*(?:service_name\s*=\s*)?['\"]iot", src) is None, (
        "index.py now calls AWS IoT; grant exactly the actions it calls, scoped, in iot_stack.py")
    # app.py and utils.py in the same directory do call IoT; the handler must not import them.
    assert re.search(r"^\s*(?:import|from)\s+(?:app|utils)\b", src, re.M) is None
