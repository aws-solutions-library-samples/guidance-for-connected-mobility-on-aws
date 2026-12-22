# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OtaStack wiring for ``POST /sil/bench-car`` (issue 2026-12-16-ota-sil-bench-car-d8).

* the API function's LKS / commands env vars, with ``OTA_LKS_SETTINGS_JSON`` = ``lks.json`` ``settings``;
* the API asset carries exactly the commands Lambda's ``state_template_command`` closure at its root, and
  ``import state_template_command`` works from the staged asset plus the OTA deps layer only;
* the new API role statements: exact actions, exact table ARNs, ``dynamodb:LeadingKeys`` ``MRBS*`` where the
  key is a VIN, ``iot:Publish`` on the bench command topic only, no ``Resource: "*"``;
* the route is a method like ``/sil/campaign-status`` (Cognito authorizer, runner scope).

Run (from ``deployment/``)::

    .venv/bin/python -m pytest stacks/tests/test_ota_stack_sil_bench_car.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

import aws_cdk  # noqa: E402,F401  (fail, don't skip)

from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import role_statements  # noqa: E402

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_STAGE = "staging"
_REGION = "us-west-2"
_PY312 = shutil.which("python3.12") or "/opt/homebrew/bin/python3.12"


def _table(name: str) -> str:
    # The partition is a pseudo parameter; the helpers render it as ``*``.
    return f"arn:*:dynamodb:{_REGION}:{_ACCOUNT}:table/{name}"


_BENCH_KEYS = {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["MRBS*"]}}
_EXPECTED = {
    "SilBenchVehicleRegistryWrite": (
        {"dynamodb:PutItem", "dynamodb:DeleteItem"}, {_table(f"cms-{_STAGE}-storage-vehicles")}, _BENCH_KEYS),
    "SilBenchStateTemplatesRead": (
        {"dynamodb:GetItem"}, {_table(f"cms-{_STAGE}-state-templates")}, None),
    "SilBenchLksVehicleState": (
        {"dynamodb:GetItem", "dynamodb:UpdateItem"}, {_table(f"cms-{_STAGE}-lks-vehicle-state")}, _BENCH_KEYS),
    "SilBenchCommandRowWrite": (
        {"dynamodb:PutItem"}, {_table(f"cms-{_STAGE}-storage-commands")}, None),
    "SilBenchCommandPublish": (
        {"iot:Publish"},
        {f"arn:*:iot:{_REGION}:{_ACCOUNT}:topic/cms/commands/things/MRBS*/executions/*/request/protobuf"}, None),
}


@pytest.fixture(scope="module")
def tpl() -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    stack = ota.OtaStack(App(), ota.stack_name(_STAGE), stage=_STAGE,
                         env=Environment(account=_ACCOUNT, region=_REGION))
    return Template.from_stack(stack).to_json()


@pytest.fixture(scope="module")
def api_statements(tpl) -> list[dict]:
    roles = role_statements({ota.stack_name(_STAGE): tpl})
    name = ota.api_role_name(_STAGE, _REGION)
    assert name in roles, sorted(roles)
    return roles[name]


def _api_env(tpl: dict) -> dict:
    (fn,) = [r["Properties"] for r in tpl["Resources"].values()
             if r["Type"] == "AWS::Lambda::Function"
             and r["Properties"].get("Handler") == "services.ota.api.handler"]
    return fn["Environment"]["Variables"]


# ------------------------------------------------------------------ MUST 1: env


def test_api_env_names_the_lks_and_commands_tables(tpl):
    env = _api_env(tpl)
    assert env["OTA_LKS_STATE_TEMPLATES_TABLE"] == f"cms-{_STAGE}-state-templates"
    assert env["OTA_LKS_VEHICLE_STATE_TABLE"] == f"cms-{_STAGE}-lks-vehicle-state"
    assert env["OTA_COMMANDS_TABLE"] == f"cms-{_STAGE}-storage-commands"
    assert env["OTA_VEHICLES_TABLE"] == f"cms-{_STAGE}-storage-vehicles"


def test_api_env_lks_settings_are_lks_json_settings(tpl):
    with open(_DEPLOYMENT / "config" / "lks.json") as f:
        settings = json.load(f)["settings"]
    env = _api_env(tpl)
    assert env["OTA_LKS_SETTINGS_JSON"] == json.dumps(settings)
    assert json.loads(env["OTA_LKS_SETTINGS_JSON"]) == settings and settings


# ------------------------------------------------------------------ MUST 2: asset


def _staged_api(tpl) -> Path:
    # The fixture's synth staged it; the stack's code asset is this directory.
    return Path(ota._LAMBDA_BUILD_ROOT) / "api"


def test_api_asset_root_holds_exactly_the_state_template_command_closure(tpl):
    root = _staged_api(tpl)
    files = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and "services" not in p.parts}
    assert files == {"state_template_command.py", "command_request_pb2.py", "_shared/__init__.py",
                     "_shared/lks_items.py", "_shared/state_template_ids.py"}
    assert {p.name for p in root.iterdir()} == {"services", "_shared", "state_template_command.py",
                                                "command_request_pb2.py"}
    repo = _DEPLOYMENT.parent / "services"
    for asset_path, src in ota.API_ASSET_ROOT_FILES:
        assert (root / asset_path).read_bytes() == (repo / src).read_bytes(), asset_path


def test_api_asset_imports_state_template_command_with_only_asset_and_layer(tpl, tmp_path):
    if not Path(_PY312).is_file():
        pytest.fail("python3.12 (the Lambda runtime) is needed for the import gate")
    from stacks._ota_deps_layer import bundle_ota_deps_layer

    layer = Path(bundle_ota_deps_layer()) / "python"
    # A copy, so the import cannot write __pycache__ into the staged asset.
    asset = tmp_path / "api"
    shutil.copytree(_staged_api(tpl), asset)
    code = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]; "
            "import state_template_command, command_request_pb2; "
            "from _shared import lks_items, state_template_ids; "
            "assert state_template_command.__file__.startswith(sys.argv[1]), state_template_command.__file__; "
            "print('ok')")
    # -I -S: no PYTHONPATH, no user or site packages; only the stdlib, the asset and the layer.
    out = subprocess.run([_PY312, "-I", "-S", "-B", "-c", code, str(asset), str(layer)],
                         capture_output=True, text=True, cwd=tmp_path,
                         env={"PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION": "python", "PATH": os.environ["PATH"]})
    assert out.returncode == 0 and out.stdout.strip() == "ok", out.stderr


# ------------------------------------------------------------------ MUST 3: IAM


def _by_sid(api_statements) -> dict[str, dict]:
    return {s["Sid"]: s for s in api_statements if s.get("Sid")}


@pytest.mark.parametrize("sid", sorted(_EXPECTED))
def test_bench_statement_is_exact(api_statements, sid):
    st = _by_sid(api_statements).get(sid)
    assert st is not None, f"missing statement {sid}"
    actions, resources, condition = _EXPECTED[sid]
    assert st["Effect"] == "Allow"
    assert set(st["Action"]) == actions
    assert set(st["Resource"]) == resources
    assert "NotAction" not in st and "NotResource" not in st
    assert st["Condition"] == condition


def test_no_bench_statement_has_resource_star_or_wildcard_table(api_statements):
    for sid in _EXPECTED:
        st = _by_sid(api_statements)[sid]
        for r in st["Resource"]:
            assert r != "*"
            assert "/index/" not in r
            if ":dynamodb:" in r:
                assert "*" not in r.split(":table/", 1)[1], r


def test_vehicles_table_writes_are_bench_only(api_statements):
    """Outside the LeadingKeys-bound statement the API role writes nothing on the registry; its Scan is unchanged."""
    vehicles = _table(f"cms-{_STAGE}-storage-vehicles")
    on_vehicles = [s for s in api_statements if s["Effect"] == "Allow" and vehicles in s.get("Resource", [])]
    actions = sorted(sorted(s["Action"]) for s in on_vehicles)
    assert actions == [["dynamodb:DeleteItem", "dynamodb:PutItem"], ["dynamodb:Scan"]], actions


def test_lks_and_commands_tables_have_no_other_api_grants(api_statements):
    for name, sid in ((f"cms-{_STAGE}-state-templates", "SilBenchStateTemplatesRead"),
                      (f"cms-{_STAGE}-lks-vehicle-state", "SilBenchLksVehicleState"),
                      (f"cms-{_STAGE}-storage-commands", "SilBenchCommandRowWrite")):
        hits = [s.get("Sid") for s in api_statements
                if s["Effect"] == "Allow" and any(r.startswith(_table(name)) for r in s.get("Resource", []))]
        assert hits == [sid], (name, hits)


def test_command_topic_publish_is_the_only_api_iot_publish(api_statements):
    pubs = [s for s in api_statements if s["Effect"] == "Allow"
            and any(a in ("iot:Publish", "iot:*", "*") for a in s.get("Action", []))]
    assert [s.get("Sid") for s in pubs] == ["SilBenchCommandPublish"]


# ------------------------------------------------------------------ MUST 4: route


def _methods(tpl) -> dict[str, dict]:
    res = tpl["Resources"]
    paths: dict[str, str] = {}

    def path(lid: str) -> str:
        if lid not in paths:
            props = res[lid]["Properties"]
            parent = props["ParentId"]
            ppath = path(parent["Ref"]) if "Ref" in parent else ""
            paths[lid] = f"{ppath}/{props['PathPart']}"
        return paths[lid]

    out = {}
    for r in res.values():
        if r["Type"] == "AWS::ApiGateway::Method" and r["Properties"]["HttpMethod"] != "OPTIONS":
            rid = r["Properties"]["ResourceId"]
            p = path(rid["Ref"]) if "Ref" in rid else "/"
            out[f"{r['Properties']['HttpMethod']} {p}"] = r["Properties"]
    return out


def test_bench_car_route_matches_campaign_status(tpl):
    assert ("POST", "sil/bench-car") in ota.OTA_API_ROUTES
    methods = _methods(tpl)
    bench = methods["POST /api/v1/ota/sil/bench-car"]
    status = methods["POST /api/v1/ota/sil/campaign-status"]
    assert bench["AuthorizationType"] == "COGNITO_USER_POOLS"
    assert bench["AuthorizationScopes"] == [ota.OTA_RUNNER_SCOPE]
    for key in ("AuthorizationType", "AuthorizerId", "AuthorizationScopes", "Integration"):
        assert bench[key] == status[key], key
