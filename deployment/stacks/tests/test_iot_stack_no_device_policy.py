#!/usr/bin/env python3
"""Guard: the IoT stack creates no IoT device policy.

Spec ``2026-10-01-cms-iot-device-policy-vin-binding`` T3.3. The stack used to
create ``cms-device-policy`` (``CMSDevicePolicy``): Connect on ``*`` and
publish/subscribe on every ``cms/*`` and ``$aws/rules/*`` topic, so any certificate
it was attached to could act as any vehicle. Device certificates now get
``CMS-Vehicle-IoT-Policy-Scoped``, which ``main_api`` creates and keeps current
from ``iot_device_policy.render_device_policy``. A CloudFormation-managed device
policy would be a second, drifting source of truth.

Pinned:
  * no ``AWS::IoT::Policy`` resource in the stack;
  * no output or export that names a device policy;
  * no Lambda environment variable that carries a device-policy name.

The fixture synthesises in a child interpreter started in ``deployment/`` (the
stack has a CWD-relative asset path; see ``test_iot_lifecycle_bundling.py``), so it
runs from any working directory.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
if str(_DEPLOYMENT) not in sys.path:
    sys.path.insert(0, str(_DEPLOYMENT))

pytest.importorskip("aws_cdk", reason="needs a CDK-enabled interpreter (use .venv/bin/python3)")

_STACK_ID = "cms-test-iot"

# jsii fixes the asset base directory when aws_cdk is first imported, so the synth
# runs in a child interpreter started in deployment/. That makes the guard run, not
# skip, from any working directory (review T3.3 cycle 1).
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


def test_premise_stack_synthesises_with_its_lambdas(template):
    fns = [r for r in template["Resources"].values() if r["Type"] == "AWS::Lambda::Function"]
    assert len(fns) >= 2, "IoT stack synthesised without its Lambdas; the fixture is wrong"


def test_no_iot_policy_resource(template):
    policies = {k: r for k, r in template["Resources"].items() if r["Type"] == "AWS::IoT::Policy"}
    assert not policies, f"IoT stack creates IoT policies: {sorted(policies)}"


def test_no_output_or_export_names_a_device_policy(template):
    for key, out in (template.get("Outputs") or {}).items():
        export = str((out.get("Export") or {}).get("Name", ""))
        assert "policy" not in key.lower() and "policy" not in export.lower(), (key, export)


def test_no_lambda_env_carries_a_device_policy_name(template):
    for key, res in template["Resources"].items():
        if res["Type"] != "AWS::Lambda::Function":
            continue
        env = ((res["Properties"].get("Environment") or {}).get("Variables")) or {}
        assert "IOT_POLICY_NAME" not in env, key
        assert "cms-device-policy" not in str(env), key
