# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""StorageStack's daily vehicle attribute coverage job and OwnerTypeAmbiguous alarm
(spec 2026-12-17-platform-core-modules, D12, Design § 10 "Coverage").

Run (from the repo root):
    deployment/.venv/bin/python -m pytest -q deployment/stacks/tests/test_storage_vehicle_attribute_coverage.py

Mutants: widen the Scan statement without the dynamodb:Attributes condition -> test_scan_is_limited_to_the_projection
fails; drop the alarm action -> test_alarm_pages_the_stage_alarm_topic fails.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]
_REPO = _DEPLOYMENT.parent
for _d in (str(_DEPLOYMENT), str(_DEPLOYMENT / "tests")):
    if _d not in sys.path:
        sys.path.insert(0, _d)

pytest.importorskip("aws_cdk", reason="needs a CDK-enabled interpreter (use .venv/bin/python)")

_STAGE = "test"
_EXPECTED_PROJECTION = sorted([
    "attributes", "buildDate", "ecuHardware", "fleetId", "inServiceDate", "make", "market", "model",
    "modelManifestName", "modelManifestVersion", "plant", "silBench", "testVehicle", "trim", "vin", "year",
])


@pytest.fixture(scope="module")
def template() -> dict:
    from platform_writers.data_writers import build_storage

    return build_storage(_STAGE)


def _of_type(template: dict, kind: str) -> dict:
    return {k: r for k, r in template["Resources"].items() if r["Type"] == kind}


def _coverage_fn(template: dict) -> tuple[str, dict]:
    fns = [(k, r) for k, r in _of_type(template, "AWS::Lambda::Function").items()
           if k.startswith("VehicleAttributeCoverage")]
    assert len(fns) == 1, [k for k, _ in fns]
    return fns[0]


def _logical(template: dict, value) -> str:
    """The logical id a Ref / GetAtt (or a Fn::Join containing one) points at."""
    if isinstance(value, dict):
        if "Ref" in value:
            return value["Ref"]
        if "Fn::GetAtt" in value:
            return value["Fn::GetAtt"][0]
    raise AssertionError(f"not a resource reference: {value!r}")


def _flat(value) -> str:
    """An ARN as text: a plain string (concrete env) or the string parts of an Fn::Join."""
    if isinstance(value, str):
        return value
    return "".join(p if isinstance(p, str) else "" for p in value["Fn::Join"][1])


def _table_logical(template: dict, table_name_suffix: str) -> str:
    for k, r in _of_type(template, "AWS::DynamoDB::Table").items():
        if r["Properties"].get("TableName") == f"cms-{_STAGE}-storage-{table_name_suffix}":
            return k
    raise AssertionError(table_name_suffix)


def _statements(template: dict) -> dict:
    fn_id, fn = _coverage_fn(template)
    role_id = _logical(template, fn["Properties"]["Role"])
    out = {}
    for policy in _of_type(template, "AWS::IAM::Policy").values():
        if any(_logical(template, r) == role_id for r in policy["Properties"]["Roles"]):
            for st in policy["Properties"]["PolicyDocument"]["Statement"]:
                out[st.get("Sid", f"nosid-{len(out)}")] = st
    return out


def test_projection_matches_handler_and_catalogue() -> None:
    from stacks import _platform_keys
    from stacks.storage_stack import StorageStack

    projection = StorageStack.vehicle_attribute_coverage_projection(_platform_keys.load_contract())
    assert projection == _EXPECTED_PROJECTION
    service = _REPO / "services" / "vehicle_attribute_coverage"
    sys.path.insert(0, str(service))
    try:
        import handler as cov  # noqa: PLC0415
        assert cov.projected_attributes(cov.load_catalogue()) == projection
        assert cov.COVERAGE_KEY == {"metricKey": StorageStack.VEHICLE_ATTRIBUTE_COVERAGE_KEY}
    finally:
        sys.path.remove(str(service))


def test_coverage_key_matches_the_catalogue_route() -> None:
    from stacks.storage_stack import StorageStack

    src = (_REPO / "modules/cms_ui/source/handlers/main_api/vehicle_attribute_routes.py").read_text()
    key = next(ast.literal_eval(n.value) for n in ast.parse(src).body
               if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "COVERAGE_KEY" for t in n.targets))
    assert key == {"metricKey": StorageStack.VEHICLE_ATTRIBUTE_COVERAGE_KEY}


def test_function_bundles_the_service_and_env(template: dict) -> None:
    _fn_id, fn = _coverage_fn(template)
    props = fn["Properties"]
    assert props["Handler"] == "handler.handler"
    env = props["Environment"]["Variables"]
    assert env["MODEL_MANIFEST_TABLE_NAME"] == f"cms-{_STAGE}-model-manifest"
    assert env["DEPLOYMENT_STAGE"] == _STAGE
    assert _logical(template, env["VEHICLES_TABLE_NAME"]) == _table_logical(template, "vehicles")
    assert _logical(template, env["FLEETS_TABLE_NAME"]) == _table_logical(template, "fleets")
    assert _logical(template, env["DASHBOARD_METRICS_CACHE_TABLE"]) == _table_logical(
        template, "dashboard-metrics-cache")


def test_symlinks_into_shared_are_committed_shape() -> None:
    service = _REPO / "services" / "vehicle_attribute_coverage"
    assert (service / "cms_platform_runtime").is_symlink()
    assert (service / "cms_platform_runtime" / "vehicle_attributes.py").is_file()
    assert (service / "platform-contract.json").is_symlink()
    assert (service / "platform-contract.json").is_file()


def test_runs_once_a_day(template: dict) -> None:
    fn_id, _fn = _coverage_fn(template)
    rules = [r for r in _of_type(template, "AWS::Events::Rule").values()
             if any(_logical(template, t["Arn"]) == fn_id for t in r["Properties"].get("Targets", []))]
    assert len(rules) == 1
    assert rules[0]["Properties"]["ScheduleExpression"] == "cron(0 6 * * ? *)"
    assert rules[0]["Properties"].get("State", "ENABLED") == "ENABLED"


def test_scan_is_limited_to_the_projection(template: dict) -> None:
    st = _statements(template)["CoverageScanVehiclesProjected"]
    assert st["Effect"] == "Allow"
    assert st["Action"] == "dynamodb:Scan"
    assert _logical(template, st["Resource"]) == _table_logical(template, "vehicles")
    assert st["Condition"] == {
        # The projection plus the table key: DynamoDB counts vehicleId in a projected Scan's dynamodb:Attributes
        # (issue 2026-12-22-coverage-job-scan-denied-table-key, reproduced live: denied on page 1 without it).
        "ForAllValues:StringEquals": {"dynamodb:Attributes": sorted(_EXPECTED_PROJECTION + ["vehicleId"])},
        "StringEquals": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
        "Null": {"dynamodb:Attributes": "false"},
    }


def test_model_get_is_limited_to_model_rows(template: dict) -> None:
    st = _statements(template)["CoverageGetModelRows"]
    assert st["Action"] == "dynamodb:GetItem"
    assert _flat(st["Resource"]).endswith(f":table/cms-{_STAGE}-model-manifest")
    assert st["Condition"] == {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["MODEL#*"]}}


def test_fleet_get_is_the_fleets_table_only(template: dict) -> None:
    st = _statements(template)["CoverageGetFleetRows"]
    assert st["Action"] == "dynamodb:GetItem"
    assert _logical(template, st["Resource"]) == _table_logical(template, "fleets")
    assert "Condition" not in st


def test_put_is_limited_to_the_coverage_key(template: dict) -> None:
    st = _statements(template)["CoveragePutCoverageItem"]
    assert st["Action"] == "dynamodb:PutItem"
    assert _logical(template, st["Resource"]) == _table_logical(template, "dashboard-metrics-cache")
    assert st["Condition"] == {
        "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["vehicle-attributes-coverage"]}}


def test_role_has_no_other_data_access(template: dict) -> None:
    sts = _statements(template)
    data = {sid for sid, st in sts.items()
            if any(str(a).startswith("dynamodb:") for a in ([st["Action"]] if isinstance(st["Action"], str)
                                                            else st["Action"]))}
    assert data == {"CoverageScanVehiclesProjected", "CoverageGetModelRows", "CoverageGetFleetRows",
                    "CoveragePutCoverageItem"}


def test_alarm_pages_the_stage_alarm_topic(template: dict) -> None:
    alarms = [r["Properties"] for r in _of_type(template, "AWS::CloudWatch::Alarm").values()
              if r["Properties"].get("MetricName") == "OwnerTypeAmbiguous"]
    assert len(alarms) == 1
    a = alarms[0]
    assert a["Namespace"] == "Platform/VehicleAttributes"
    assert a["Dimensions"] == [{"Name": "stage", "Value": _STAGE}]
    assert a["Statistic"] == "Sum"
    assert a["Period"] == 86400
    assert a["Threshold"] == 0
    assert a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["TreatMissingData"] == "notBreaching"
    actions = a.get("AlarmActions", [])
    assert len(actions) == 1
    assert _flat(actions[0]).endswith(f":cms-{_STAGE}-simulation-alarms")
